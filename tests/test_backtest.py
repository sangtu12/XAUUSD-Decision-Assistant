import os
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import broker_time
from engine.backtest_engine import HistoricalBacktestEngine
from engine.strategies.base import BaseStrategy

START = pd.Timestamp("2026-06-02 00:00", tz="UTC")  # a Tuesday
BASE = 3700.0


def flat_m5(n=600, start=START, times=None):
    ts = times if times is not None else pd.date_range(start, periods=n, freq="5min")
    return pd.DataFrame({
        "timestamp_utc": ts,
        "open": BASE, "high": BASE + 0.5, "low": BASE - 0.5, "close": BASE,
        "tick_volume": 100, "spread": 30,
    })


def resample(m5: pd.DataFrame, rule: str) -> pd.DataFrame:
    g = m5.set_index("timestamp_utc").resample(rule, label="left", closed="left")
    out = pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(),
                        "low": g["low"].min(), "close": g["close"].last(), "spread": g["spread"].last()})
    return out.dropna().reset_index()


def set_bar(m5, idx, **ohlc):
    for k, v in ohlc.items():
        m5.loc[idx, k] = v


def frames(m5):
    return {"M5": m5, "M15": resample(m5, "15min"), "H1": resample(m5, "1h")}


class FakeStrategy(BaseStrategy):
    """Emits one fixed setup when the last closed M5 bar is `at`."""

    def __init__(self, at, setup):
        super().__init__(name="Fake")
        self.at, self.setup = at, setup

    def evaluate(self, timeframe_dfs, regime, symbol_info):
        last_closed = timeframe_dfs["M5"].iloc[-2]["timestamp_utc"]
        return [deepcopy(self.setup)] if last_closed == self.at else []


class SpyStrategy(BaseStrategy):
    def __init__(self):
        super().__init__(name="Spy")
        self.seen = []

    def evaluate(self, timeframe_dfs, regime, symbol_info):
        self.seen.append({tf: df.copy() for tf, df in timeframe_dfs.items()})
        return []


def limit_setup(direction="BUY", entry=3699.0, sl=3697.0, tp1=3703.0, tp2=3706.0, tp3=3709.0):
    return {
        "strategy": "Fake", "direction": direction, "fingerprint": f"FAKE_{direction}",
        "market_plan": None,
        "limit_plan": {"entry_type": f"{direction}_LIMIT", "entry_price": entry, "stop_loss": sl,
                       "take_profit": tp1, "take_profit_2": tp2, "take_profit_3": tp3, "risk_reward": 2.0},
    }


def run(m5, strategy, **kw):
    kw.setdefault("apply_session_gate", False)
    kw.setdefault("apply_news_gate", False)
    return HistoricalBacktestEngine(strategies=[strategy]).run_backtest(frames(m5), **kw)


class TestBacktestEngine(unittest.TestCase):
    D = 400  # decision bar index

    def at(self, m5):
        return m5.loc[self.D, "timestamp_utc"]

    def test_limit_fill_then_runner_target(self):
        m5 = flat_m5()
        set_bar(m5, self.D + 2, low=3698.5)    # ask 3698.8 touches the 3699 limit
        set_bar(m5, self.D + 3, high=3710.0)   # TP3 3709
        res = run(m5, FakeStrategy(self.at(m5), limit_setup()))
        self.assertEqual(res["total_trades"], 1)
        t = res["recent_trades"][0]
        self.assertEqual(t["outcome"], "TP3_HIT")
        self.assertEqual(t["entry_price"], 3699.0)
        self.assertAlmostEqual(t["r_achieved"], 5.0)
        self.assertEqual(res["orders"]["limit_fill_rate_pct"], 100.0)

    def test_bar_hitting_stop_and_target_counts_as_stop(self):
        m5 = flat_m5()
        set_bar(m5, self.D + 2, low=3698.5)
        set_bar(m5, self.D + 3, high=3710.0, low=3696.0)  # both TP3 and SL inside one bar
        res = run(m5, FakeStrategy(self.at(m5), limit_setup()))
        t = res["recent_trades"][0]
        self.assertEqual(t["outcome"], "SL_HIT")
        self.assertLess(t["r_achieved"], -1.0)  # stop slippage makes it slightly worse than -1R

    def test_target_before_fill_cancels_limit(self):
        m5 = flat_m5()
        set_bar(m5, self.D + 2, high=3704.0)  # TP1 3703 trades, entry never touched
        res = run(m5, FakeStrategy(self.at(m5), limit_setup()))
        self.assertEqual(res["total_trades"], 0)
        self.assertEqual(res["orders"]["limit_expired_tp_first"], 1)

    def test_limit_lifetime_is_wall_clock_across_market_gap(self):
        times = list(pd.date_range(START, periods=self.D + 3, freq="5min"))
        gap_start = times[-1] + pd.Timedelta(days=2)  # weekend-like gap after the signal
        times += list(pd.date_range(gap_start, periods=100, freq="5min"))
        m5 = flat_m5(times=pd.DatetimeIndex(times))
        set_bar(m5, self.D + 5, low=3698.0)  # would fill, but the order is already stale
        res = run(m5, FakeStrategy(self.at(m5), limit_setup()))
        self.assertEqual(res["total_trades"], 0)
        self.assertEqual(res["orders"]["limit_expired_lifetime"], 1)

    def test_breakeven_exit_after_1_2R(self):
        m5 = flat_m5()
        set_bar(m5, self.D + 2, low=3698.5)
        set_bar(m5, self.D + 3, high=3701.6)  # +1.3R from 3699 with 2.0 risk
        set_bar(m5, self.D + 4, low=3698.0)   # back through entry -> breakeven stop
        res = run(m5, FakeStrategy(self.at(m5), limit_setup()))
        t = res["recent_trades"][0]
        self.assertEqual(t["outcome"], "BREAKEVEN")
        self.assertGreater(t["r_achieved"], -0.1)

    def test_strategies_never_see_future_higher_timeframe_data(self):
        m5 = flat_m5()
        spike_idx = self.D + 6  # later in the same hour as the decision bar
        set_bar(m5, spike_idx, high=3800.0)
        self.assertEqual(m5.loc[spike_idx, "timestamp_utc"].floor("1h"), self.at(m5).floor("1h"))
        spy = SpyStrategy()
        run(m5, spy)
        decision_views = [v for v in spy.seen if v["M5"].iloc[-2]["timestamp_utc"] == self.at(m5)]
        self.assertEqual(len(decision_views), 1)
        view = decision_views[0]
        for tf in ("M15", "H1"):
            self.assertLess(view[tf]["high"].max(), 3800.0, f"{tf} leaked a future high")
        forming = view["M5"].iloc[-1]
        self.assertEqual(forming["open"], forming["high"])  # just-opened bar, no future range

    def test_session_gate_skips_off_hours(self):
        m5 = flat_m5()
        res = run(m5, SpyStrategy(), apply_session_gate=True)
        self.assertGreater(res["gate_stats"].get("SKIPPED_OFF_SESSION_BARS", 0), 0)

    def test_report_keeps_dashboard_keys(self):
        res = run(flat_m5(), SpyStrategy())
        for key in ("total_trades", "win_rate_pct", "profit_factor", "net_r", "max_drawdown_pct",
                    "return_pct", "tp_hits", "sl_hits", "breakeven_count", "recent_trades",
                    "by_strategy", "orders", "gate_stats"):
            self.assertIn(key, res)


class TestExitPolicies(unittest.TestCase):
    """Same signal (BUY limit 3699, SL 3697 = 2.0 risk, TP1 3703 = 2R, TP3 3709 = 5R)
    replayed under different exit policies."""
    D = 400

    def setUp(self):
        self.m5 = flat_m5()
        set_bar(self.m5, self.D + 2, low=3698.5)   # fill
        set_bar(self.m5, self.D + 3, high=3703.5)  # +2.25R: TP1 trades
        set_bar(self.m5, self.D + 4, low=3698.0)   # reversal back through entry
        at = self.m5.loc[self.D, "timestamp_utc"]
        self.engine = HistoricalBacktestEngine(strategies=[FakeStrategy(at, limit_setup())])
        self.signals = self.engine.generate_signals(frames(self.m5), apply_session_gate=False, apply_news_gate=False)

    def _trade(self, policy):
        res = self.engine.simulate(self.signals, policy)
        self.assertEqual(res["total_trades"], 1)
        return res["recent_trades"][0]

    def test_live_policy_gives_back_tp1_to_breakeven(self):
        from engine.backtest_engine import LIVE_POLICY
        t = self._trade(LIVE_POLICY)
        self.assertEqual(t["outcome"], "BREAKEVEN")
        self.assertTrue(t["tp1_reached"])

    def test_tp1_target_books_2r(self):
        from engine.backtest_engine import ExitPolicy
        t = self._trade(ExitPolicy(name="tp1", target="tp1"))
        self.assertEqual(t["outcome"], "TP_HIT")
        self.assertAlmostEqual(t["r_achieved"], 2.0)

    def test_fixed_r_target(self):
        from engine.backtest_engine import ExitPolicy
        t = self._trade(ExitPolicy(name="1.5R", target="r", target_r=1.5))
        self.assertAlmostEqual(t["r_achieved"], 1.5)

    def test_half_partial_at_tp1_then_breakeven(self):
        from engine.backtest_engine import ExitPolicy
        t = self._trade(ExitPolicy(name="partial", target="tp3", partial_fraction=0.5))
        self.assertEqual(t["outcome"], "PARTIAL_TP")
        # 0.5 x 2R booked + 0.5 x (breakeven exit: +spread - slippage)
        self.assertAlmostEqual(t["r_achieved"], 1.0 + 0.5 * ((0.30 - 0.10) / 2.0), places=2)

    def test_signals_are_reusable_across_policies(self):
        from engine.backtest_engine import ExitPolicy, LIVE_POLICY
        a = self.engine.simulate(self.signals, LIVE_POLICY)
        b = self.engine.simulate(self.signals, ExitPolicy(target="tp1"))
        c = self.engine.simulate(self.signals, LIVE_POLICY)
        self.assertEqual(a["recent_trades"], c["recent_trades"])
        self.assertNotEqual(a["net_r"], b["net_r"])


class TestBrokerTime(unittest.TestCase):
    def test_ny_plus_7_handles_dst(self):
        self.assertEqual(broker_time.detect_model(2.0, datetime(2026, 12, 7, 6, 0)), broker_time.NY_PLUS_7)
        ts = pd.Series(pd.to_datetime(["2026-12-07 08:20", "2026-07-01 10:00"]).tz_localize("UTC"))
        utc = broker_time.to_utc(ts, broker_time.NY_PLUS_7)
        self.assertEqual(str(utc.iloc[0]), "2026-12-07 06:20:00+00:00")  # winter UTC+2
        self.assertEqual(str(utc.iloc[1]), "2026-07-01 07:00:00+00:00")  # summer UTC+3

    def test_fixed_offset_fallback(self):
        model = broker_time.detect_model(0.0, datetime(2026, 12, 7, 6, 0))
        self.assertEqual(model, "+0.0")
        ts = pd.Series(pd.to_datetime(["2026-12-07 08:20"]))
        self.assertEqual(str(broker_time.to_utc(ts, model).iloc[0]), "2026-12-07 08:20:00+00:00")


if __name__ == "__main__":
    unittest.main()
