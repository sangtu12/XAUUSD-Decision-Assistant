import os
import sys
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.reconciliation import ReconciliationScheduler, compare, format_reconciliation

UTC = timezone.utc
T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)


def live(fp, minutes, direction="BUY", outcome="TP_HIT", entry=3700.0, r=1.5):
    return {"signal_id": fp, "strategy": "Confluence", "fingerprint": fp, "direction": direction,
            "entry_type": "BUY_LIMIT", "time": T0 + timedelta(minutes=minutes, seconds=4),
            "entry": entry, "sl": 3695.0, "tp1": 3707.5, "outcome": outcome, "r": r}


def order(fp, minutes, direction="BUY", entry=3700.0):
    return {"strategy": "Confluence", "fingerprint": fp, "direction": direction, "entry_type": "BUY_LIMIT",
            "entry": entry, "sl": 3695.0, "tp1": 3707.5, "signal_time": T0 + timedelta(minutes=minutes)}


class TestCompare(unittest.TestCase):
    def test_fingerprint_match_and_outcomes(self):
        trades = [{"strategy": "Confluence", "fingerprint": "A", "outcome": "TP_HIT", "r_achieved": 1.5}]
        rep = compare([live("A", 0)], [order("A", 0)], trades, [], T0 - timedelta(days=1))
        s = rep["summary"]
        self.assertEqual(s["matched"], 1)
        self.assertEqual(s["parity_pct"], 100.0)
        self.assertEqual(s["outcome_agreement_pct"], 100.0)
        m = rep["matched"][0]
        self.assertTrue(m["same_fingerprint"])
        self.assertEqual(m["delay_sec"], 4)
        self.assertEqual(m["bt_r"], 1.5)

    def test_time_window_fallback_and_entry_diff(self):
        rep = compare([live("live-fp", 3, entry=3700.3, outcome="NOT_FILLED", r=None)],
                      [order("bt-fp", 0)], [], [], T0 - timedelta(days=1))
        m = rep["matched"][0]
        self.assertFalse(m["same_fingerprint"])
        self.assertEqual(m["entry_diff"], 0.3)
        self.assertEqual(m["bt_outcome"], "NOT_FILLED")
        self.assertTrue(m["outcome_agrees"])

    def test_unmatched_classification(self):
        gaps = [{"from_utc": (T0 + timedelta(hours=1)).isoformat(),
                 "to_utc": (T0 + timedelta(hours=2)).isoformat(), "market_minutes": 60}]
        orders = [order("X", 90),                 # inside downtime
                  order("Y", -24 * 60 * 3),       # before tracking began
                  order("Z", 300, "SELL")]        # unexplained
        rep = compare([live("L", 600, "SELL")], orders, [], gaps, T0 - timedelta(days=1))
        s = rep["summary"]
        self.assertEqual(s["matched"], 0)
        self.assertEqual(s["live_only"], 1)
        self.assertEqual(s["backtest_only_app_down"], 1)
        self.assertEqual(s["backtest_only_not_tracked"], 1)
        self.assertEqual(s["backtest_only_unexplained"], 1)
        self.assertEqual(s["parity_pct"], 0.0)  # 0 / (0 + 1 live_only + 1 unexplained)
        text = format_reconciliation(dict(rep, window={"days": 7, "strategies": ["Confluence"]}))
        self.assertIn("Hanya di live: 1", text)
        self.assertIn("aplikasi mati: 1", text)

    def test_direction_must_match(self):
        rep = compare([live("L", 1, "SELL")], [order("B", 0, "BUY")], [], [], T0 - timedelta(days=1))
        self.assertEqual(rep["summary"]["matched"], 0)

    def test_empty(self):
        rep = compare([], [], [], [], None)
        self.assertIsNone(rep["summary"]["parity_pct"])


class TestScheduler(unittest.TestCase):
    def test_only_saturday_after_hour(self):
        sch = ReconciliationScheduler(notifier=None)
        db = unittest.mock.MagicMock()
        db.query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        self.assertIsNone(sch.due(db, datetime(2026, 12, 11, 12, 0, tzinfo=UTC)))  # Friday
        sch._last_check = None
        self.assertIsNone(sch.due(db, datetime(2026, 12, 12, 1, 0, tzinfo=UTC)))  # Saturday, too early
        sch._last_check = None
        self.assertEqual(sch.due(db, datetime(2026, 12, 12, 3, 0, tzinfo=UTC)), "2026-W50")


if __name__ == "__main__":
    import unittest.mock  # noqa: F401
    unittest.main()
