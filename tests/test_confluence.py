import math
import os
import sys
import unittest
from datetime import datetime, timezone

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.feature_engine import FeatureEngine
from engine.strategies.confluence import ConfluenceStrategy, FACTORS


def _frame(rows, start="2026-06-01 06:00", freq="5min"):
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    df.insert(0, "timestamp_utc", pd.date_range(start, periods=len(df), freq=freq))
    return FeatureEngine.compute_all_features(df)


def _range(n=60, base=3700.0):
    rows, prev = [], base
    for k in range(n):
        c = base + 1.5 * math.sin(k * 2 * math.pi / 12)
        rows.append((prev, max(prev, c) + 0.3, min(prev, c) - 0.3, c))
        prev = c
    return rows


def _htf(freq, n=80, base=3690.0, step=0.4):
    rows = [(base + k * step, base + k * step + 1.0, base + k * step - 0.6, base + k * step + 0.5) for k in range(n)]
    return _frame(rows, start="2026-05-25 00:00", freq=freq)


# Bullish sweep of the range low (~3698.2) then a displacement close above the recent high
SWEEP_UP = [
    (3699.0, 3699.2, 3697.0, 3698.6),   # sweep below the 20-bar low, close back inside
    (3698.6, 3700.2, 3698.4, 3700.0),
    (3700.0, 3703.6, 3699.9, 3703.4),   # MSS: closes above the short-term high, big body
]
FORMING = [(3703.4, 3703.6, 3703.2, 3703.5)]
REGIME = {"trend_regime": "BULLISH_TREND", "volatility_regime": "NORMAL"}
LONDON_KZ = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)   # 09:00 London (BST)


class TestConfluence(unittest.TestCase):
    def _eval(self, rows, **kw):
        dfs = {"M5": _frame(rows), "M15": _htf("15min"), "H1": _htf("1h"), "H4": _htf("4h")}
        market = {"bid": 3703.5, "ask": 3703.8, "time_utc": LONDON_KZ}
        return ConfluenceStrategy(**kw).evaluate(dfs, REGIME, market)

    def test_sweep_then_mss_gives_buy_limit_at_half_leg(self):
        setups = self._eval(_range() + SWEEP_UP + FORMING)
        self.assertEqual(len(setups), 1)
        s = setups[0]
        self.assertEqual(s["direction"], "BUY")
        plan = s["limit_plan"]
        self.assertAlmostEqual(plan["entry_price"], round((3697.0 + 3703.6) / 2, 2))
        self.assertLess(plan["stop_loss"], 3697.0)
        risk = plan["entry_price"] - plan["stop_loss"]
        self.assertAlmostEqual(plan["take_profit"], round(plan["entry_price"] + 1.5 * risk, 2), places=2)
        self.assertEqual(plan["min_risk_reward"], 1.5)
        meta = s["meta"]
        for f in FACTORS:
            self.assertIn(f, meta)
        self.assertTrue(meta["killzone"])
        self.assertTrue(meta["h1_bias"] and meta["h4_bias"])
        self.assertEqual(meta["score"], sum(1 for f in FACTORS if meta[f]))

    def test_no_signal_without_sweep(self):
        self.assertEqual(self._eval(_range() + FORMING), [])

    def test_trigger_fires_only_on_the_mss_bar(self):
        after = [(3703.4, 3704.0, 3703.0, 3703.8)]
        self.assertEqual(self._eval(_range() + SWEEP_UP + after + FORMING), [])

    def test_min_score_filters(self):
        self.assertEqual(self._eval(_range() + SWEEP_UP + FORMING, min_score=len(FACTORS) + 1), [])

    def test_market_mode_and_mode_fingerprints(self):
        from unittest.mock import patch
        from decimal import Decimal
        # Market risk here is ~$7: allowed only with a wider stop cap
        with patch("engine.strategies.confluence.settings.MAX_STOP_DISTANCE_POINTS", Decimal("1000")):
            setups = self._eval(_range() + SWEEP_UP + FORMING, entry_modes=("LIMIT", "MARKET"), mode_fingerprints=True)
        self.assertEqual(sorted(s["meta"]["mode"] for s in setups), ["LIMIT", "MARKET"])
        self.assertEqual(len({s["fingerprint"] for s in setups}), 2)
        # With the default $5 cap the market variant is rejected
        setups = self._eval(_range() + SWEEP_UP + FORMING, entry_modes=("LIMIT", "MARKET"), mode_fingerprints=True)
        self.assertEqual([s["meta"]["mode"] for s in setups], ["LIMIT"])


if __name__ == "__main__":
    unittest.main()
