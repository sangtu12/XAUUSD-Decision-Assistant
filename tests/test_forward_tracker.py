import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(t, c, **kw):  # lets the Postgres models run on in-memory SQLite
    return "JSON"


from database.models import Base, NotificationLog, Signal, SignalEvaluation, StrategySetup
from services.forward_tracker import (ForwardMonitor, compute_forward_stats, format_summary,
                                      trade_metrics, verdict)

OB_BASE = {"trades": 51, "win_rate_pct": 58.8, "profit_factor": 1.38, "net_r": 8.3,
           "avg_r": 0.163, "max_drawdown_r": 3.28}
START = datetime(2026, 12, 8)


class TestForwardMetrics(unittest.TestCase):
    def test_metrics_drawdown_and_streak(self):
        m = trade_metrics([1, 1, -1, -1, -1, 1, -1, -1])
        self.assertEqual(m["trades"], 8)
        self.assertEqual(m["wins"], 3)
        self.assertEqual(m["net_r"], -2)
        self.assertEqual(m["profit_factor"], 0.6)
        self.assertEqual(m["max_drawdown_r"], 4)      # peak +2 -> low -2
        self.assertEqual(m["current_drawdown_r"], 4)
        self.assertEqual(m["loss_streak"], 2)
        self.assertEqual(m["max_loss_streak"], 3)

    def test_no_losses_gives_null_pf(self):
        self.assertIsNone(trade_metrics([1, 1])["profit_factor"])
        self.assertIsNone(trade_metrics([])["profit_factor"])

    def test_collecting_below_min_trades(self):
        v = verdict(trade_metrics([1, -1, 1]), OB_BASE)
        self.assertEqual(v["status"], "COLLECTING")
        self.assertAlmostEqual(v["expected_net_r"], 0.49)

    def test_on_track(self):
        rs = [1, 1, -1] * 8  # 24 trades, WR 66%, PF 2
        self.assertEqual(verdict(trade_metrics(rs), OB_BASE)["status"], "ON_TRACK")

    def test_watch_on_pf_below_one_after_20(self):
        rs = [1, -1, -1] * 7  # 21 trades, PF 0.5, streak 2
        v = verdict(trade_metrics(rs), {**OB_BASE, "max_drawdown_r": 100})
        self.assertEqual(v["status"], "WATCH")
        self.assertTrue(any("PF" in r for r in v["reasons"]))

    def test_stop_on_drawdown_even_while_collecting(self):
        v = verdict(trade_metrics([-1] * 7), OB_BASE)  # 7R > max(2 x 3.28, 6)
        self.assertEqual(v["status"], "STOP")

    def test_loss_streak_six_is_watch(self):
        v = verdict(trade_metrics([1] * 6 + [-1] * 6), {**OB_BASE, "max_drawdown_r": 100})
        self.assertEqual(v["status"], "WATCH")


class TestForwardDb(unittest.TestCase):
    def setUp(self):
        eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng)()
        self.patches = [
            patch("services.forward_tracker.settings.FORWARD_TEST_START", START.isoformat()),
            patch("services.forward_tracker.settings.ENABLED_STRATEGIES", "OrderBlockFVG"),
            patch("services.forward_tracker.settings.FORWARD_SUMMARY_HOUR_UTC", 22),
            patch("services.forward_tracker.settings.FORWARD_DAILY_SUMMARY", True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.db.close()

    def _signal(self, strategy, status, r=None, outcome=None, published=None, minutes=0):
        published = published or START + timedelta(hours=1, minutes=minutes)
        setup = StrategySetup(setup_id=uuid.uuid4(), strategy_name=strategy, direction="BUY",
                              fingerprint=str(uuid.uuid4()), status="VALIDATED")
        sig = Signal(signal_id=uuid.uuid4(), setup_id=setup.setup_id, entry_type="BUY_LIMIT", side="BUY",
                     reference_price=Decimal("3500"), entry_price=Decimal("3500"), stop_loss=Decimal("3495"),
                     take_profit=Decimal("3505"), risk_reward=Decimal("1"), status=status,
                     published_at=published, closed_at=published + timedelta(minutes=30) if outcome else None)
        self.db.add_all([setup, sig])
        if outcome:
            self.db.add(SignalEvaluation(signal_id=sig.signal_id, setup_validity="VALID_SETUP",
                                         trade_outcome=outcome, r_multiple=Decimal(str(r))))
        self.db.commit()

    def test_stats_split_trades_pending_missed_and_ignore_old_signals(self):
        self._signal("OrderBlockFVG", "TP_HIT", 1.0, "TP_HIT", minutes=0)
        self._signal("OrderBlockFVG", "SL_HIT", -1.0, "SL_HIT", minutes=10)
        self._signal("OrderBlockFVG", "TP_HIT", 1.0, "TP_HIT", minutes=20)
        self._signal("OrderBlockFVG", "EXPIRED", 0.0, "EXPIRED", minutes=30)
        self._signal("OrderBlockFVG", "WAITING_FOR_ENTRY", minutes=40)
        self._signal("OrderBlockFVG", "MONITORING", minutes=50)
        self._signal("OrderBlockFVG", "SL_HIT", -1.0, "SL_HIT", published=START - timedelta(days=1))  # before start
        self._signal("BreakoutRetest", "SL_HIT", -1.0, "SL_HIT", minutes=5)  # disabled but has data

        stats = compute_forward_stats(self.db)
        by = {s["strategy"]: s for s in stats["strategies"]}
        ob = by["OrderBlockFVG"]
        self.assertEqual(ob["live"]["trades"], 3)
        self.assertEqual(ob["live"]["net_r"], 1.0)
        self.assertEqual((ob["pending"], ob["open"], ob["missed"]), (1, 1, 1))
        self.assertEqual(ob["fill_rate_pct"], 80.0)  # 3 closed + 1 open of 5 that could fill
        self.assertEqual(ob["status"], "COLLECTING")
        self.assertFalse(by["BreakoutRetest"]["enabled"])
        self.assertEqual(stats["total"]["trades"], 4)
        self.assertIn("OrderBlockFVG", format_summary(stats))

    def test_monitor_alerts_once_and_sends_daily_summary_once(self):
        notifier = MagicMock()
        mon = ForwardMonitor(notifier)
        for k in range(7):
            self._signal("OrderBlockFVG", "SL_HIT", -1.0, "SL_HIT", minutes=k)
        now = datetime(2026, 12, 9, 22, 5)  # Wednesday, after summary hour

        sent = mon.check(self.db, now=now, force=True)
        self.assertIn("STATUS:OrderBlockFVG:STOP", sent)
        self.assertIn("DAILY", sent)
        self.assertEqual(notifier.send_message_sync.call_count, 2)

        # Same state again (e.g. after a restart): nothing new
        sent = ForwardMonitor(notifier).check(self.db, now=now + timedelta(minutes=10), force=True)
        self.assertEqual(sent, [])
        self.assertEqual(self.db.query(NotificationLog).count(), 2)

    def test_first_check_records_quiet_status_without_message(self):
        notifier = MagicMock()
        sent = ForwardMonitor(notifier).check(self.db, now=datetime(2026, 12, 9, 10, 0), force=True)
        self.assertEqual(sent, [])
        notifier.send_message_sync.assert_not_called()

    def test_no_daily_summary_on_weekend(self):
        notifier = MagicMock()
        sent = ForwardMonitor(notifier).check(self.db, now=datetime(2026, 12, 12, 23, 0), force=True)  # Saturday
        self.assertNotIn("DAILY", sent)


if __name__ == "__main__":
    unittest.main()
