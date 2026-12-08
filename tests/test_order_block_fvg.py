import math
import os
from datetime import datetime, timezone
import sys
import unittest

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.feature_engine import FeatureEngine
from engine.strategies.order_block_fvg import OrderBlockFVGStrategy
from engine.entry_planner import EntryPlanner


def _frame(rows, start="2026-06-01 08:00", freq="5min"):
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    df.insert(0, "timestamp_utc", pd.date_range(start, periods=len(df), freq=freq, tz="UTC"))
    return FeatureEngine.compute_all_features(df)


def _oscillation(n=70, base=3700.0):
    rows = []
    prev = base
    for k in range(n):
        c = base + math.sin(k * 2 * math.pi / 10)
        rows.append((prev, max(prev, c) + 0.3, min(prev, c) - 0.3, c))
        prev = c
    return rows


# Bullish order block (bearish candle) -> displacement with FVG -> shallow retrace
BULLISH_SEQUENCE = [
    (3700.5, 3700.8, 3699.2, 3699.5),  # OB
    (3699.6, 3704.2, 3699.5, 3704.0),  # displacement
    (3704.0, 3708.3, 3703.8, 3708.0),  # FVG candle: low 3703.8 > OB high 3700.8
    (3708.0, 3708.5, 3706.5, 3707.0),
    (3707.0, 3707.2, 3705.8, 3706.5),
]
FORMING = [(3706.5, 3706.6, 3706.2, 3706.4)]


def _m15():
    rows = [(3690 + k * 0.5, 3690.8 + k * 0.5, 3689.7 + k * 0.5, 3690.5 + k * 0.5) for k in range(60)]
    return _frame(rows, start="2026-06-01 00:00", freq="15min")


class TestOrderBlockFVG(unittest.TestCase):
    regime = {"trend_regime": "BULLISH_TREND", "volatility_regime": "NORMAL"}
    london = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)    # 10:00 London (BST)
    overlap = datetime(2026, 6, 1, 13, 0, tzinfo=timezone.utc)   # 09:00 New York
    market = {"bid": 3706.4, "ask": 3706.7, "time_utc": london}

    def _evaluate(self, m5_rows, market=None, **kwargs):
        dfs = {"M5": _frame(m5_rows), "M15": _m15()}
        market = dict(market or self.market)
        market.setdefault("time_utc", self.london)
        return OrderBlockFVGStrategy(**kwargs).evaluate(dfs, self.regime, market)

    def test_detects_bullish_ob_with_fvg_and_bos(self):
        df = _frame(_oscillation() + BULLISH_SEQUENCE)
        obs = [o for o in FeatureEngine.detect_order_blocks(df) if o["direction"] == "BUY"]
        self.assertTrue(obs)
        ob = obs[-1]
        self.assertAlmostEqual(ob["ob_high"], 3700.8)
        self.assertAlmostEqual(ob["ob_low"], 3699.2)
        self.assertAlmostEqual(ob["fvg_bottom"], 3700.8)
        self.assertAlmostEqual(ob["fvg_top"], 3703.8)
        self.assertFalse(ob["invalidated"])
        self.assertFalse(ob["mitigated"])

    def test_fresh_ob_gives_buy_limit_at_proximal_edge(self):
        setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + FORMING, target_r=None)
        self.assertEqual(len(setups), 1)
        s = setups[0]
        self.assertEqual(s["direction"], "BUY")
        self.assertIsNone(s["market_plan"])
        limit = s["limit_plan"]
        self.assertEqual(limit["entry_price"], 3700.8)
        self.assertLess(limit["stop_loss"], 3699.2)
        # TP1 is the displacement high (liquidity) since it is beyond 2R
        self.assertEqual(limit["take_profit"], 3708.5)
        self.assertGreater(limit["take_profit_2"], limit["take_profit"])
        self.assertGreater(limit["take_profit_3"], limit["take_profit_2"])
        self.assertGreaterEqual(limit["risk_reward"], 2.0)

        plan = EntryPlanner.choose_entry(s, self.market)
        self.assertEqual(plan["selected_type"], "BUY_LIMIT")

    def test_first_retest_with_rejection_gives_market_entry(self):
        tap = [(3701.0, 3702.0, 3700.5, 3701.6)]  # taps OB high 3700.8, closes bullish above it
        forming = [(3701.6, 3701.9, 3701.5, 3701.7)]
        setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + tap + forming,
                                market={"bid": 3701.7, "ask": 3702.0},
                                entry_modes=("LIMIT", "MARKET"))
        self.assertEqual(len(setups), 1)
        self.assertIsNotNone(setups[0]["market_plan"])
        self.assertIsNone(setups[0]["limit_plan"])
        self.assertEqual(setups[0]["market_plan"]["entry_price"], 3702.0)

    def test_market_entry_skipped_when_price_ran_beyond_stop_cap(self):
        tap = [(3701.0, 3702.0, 3700.5, 3701.6)]
        setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + tap + FORMING,
                                market={"bid": 3706.4, "ask": 3706.7},  # risk ~8 > $5 cap
                                entry_modes=("LIMIT", "MARKET"))
        self.assertEqual(setups, [])

    def test_close_through_ob_invalidates_setup(self):
        breakdown = [(3701.0, 3701.2, 3697.5, 3698.0)]  # closes below OB low 3699.2
        setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + breakdown + FORMING)
        self.assertEqual([s for s in setups if s["direction"] == "BUY"], [])

    def test_counter_trend_without_htf_alignment_is_skipped(self):
        self.regime = {"trend_regime": "BEARISH_TREND", "volatility_regime": "NORMAL"}
        try:
            setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + FORMING)
        finally:
            self.regime = TestOrderBlockFVG.regime
        self.assertEqual(setups, [])

    def test_default_is_limit_only(self):
        tap = [(3701.0, 3702.0, 3700.5, 3701.6)]
        forming = [(3701.6, 3701.9, 3701.5, 3701.7)]
        setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + tap + forming,
                                market={"bid": 3701.7, "ask": 3702.0})
        self.assertEqual(setups, [])

    def test_overlap_session_is_excluded_by_default(self):
        rows = _oscillation() + BULLISH_SEQUENCE + FORMING
        market = dict(self.market, time_utc=self.overlap)
        self.assertEqual(self._evaluate(rows, market=market), [])
        self.assertEqual(len(self._evaluate(rows, market=market, excluded_sessions=())), 1)

    def test_small_fvg_below_threshold_is_skipped(self):
        rows = _oscillation() + BULLISH_SEQUENCE + FORMING
        self.assertEqual(self._evaluate(rows, min_fvg_atr=5.0), [])

    def test_default_exit_is_fixed_1r_and_passes_risk_gate(self):
        from engine.risk_engine import RiskEngine
        setups = self._evaluate(_oscillation() + BULLISH_SEQUENCE + FORMING)
        self.assertEqual(len(setups), 1)
        limit = setups[0]["limit_plan"]
        risk = limit["entry_price"] - limit["stop_loss"]
        self.assertAlmostEqual(limit["take_profit"], round(limit["entry_price"] + risk, 2))
        self.assertIsNone(limit["take_profit_2"])
        self.assertIsNone(limit["take_profit_3"])
        self.assertEqual(limit["risk_reward"], 1.0)
        self.assertEqual(limit["min_risk_reward"], 1.0)
        # Pending order is cancelled at the liquidity target, not at the 1R TP
        self.assertEqual(limit["cancel_before_fill_price"], 3708.5)

        plan = EntryPlanner.choose_entry(setups[0], self.market)
        regime = {"trend_regime": "BULLISH_TREND", "volatility_regime": "NORMAL"}
        ok, reason = RiskEngine.validate_plan(plan, self.market, regime, at_time=self.london,
                                              check_session=False, check_news=False)
        self.assertTrue(ok, reason)
        # Without the strategy's declared minimum the global 1.5 RR gate rejects it
        plan.pop("min_risk_reward")
        ok, reason = RiskEngine.validate_plan(plan, self.market, regime, at_time=self.london,
                                              check_session=False, check_news=False)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("RISK_REWARD_BELOW_MINIMUM"))


if __name__ == "__main__":
    unittest.main()
