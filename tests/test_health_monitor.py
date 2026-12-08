import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(t, c, **kw):
    return "JSON"


from database.models import Base, UptimeSegment
from services.health_monitor import HealthMonitor, is_market_open, market_minutes, uptime_report

UTC = timezone.utc
# Tue 8 Dec 2026, 10:00 UTC = 05:00 New York (EST), market open
T0 = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
OK = {"status": "SUCCESS"}


class TestMarketHours(unittest.TestCase):
    def test_weekday_daily_break_and_weekend(self):
        self.assertTrue(is_market_open(T0))
        # 22:30 UTC = 17:30 New York: daily break
        self.assertFalse(is_market_open(datetime(2026, 12, 8, 22, 30, tzinfo=UTC)))
        # Saturday
        self.assertFalse(is_market_open(datetime(2026, 12, 12, 12, 0, tzinfo=UTC)))
        # Sunday 23:30 UTC = 18:30 New York: open
        self.assertTrue(is_market_open(datetime(2026, 12, 13, 23, 30, tzinfo=UTC)))

    def test_weekend_gap_counts_almost_nothing(self):
        fri = datetime(2026, 12, 11, 21, 55, tzinfo=UTC)   # 16:55 NY
        sun = datetime(2026, 12, 13, 23, 5, tzinfo=UTC)    # 18:05 NY
        self.assertAlmostEqual(market_minutes(fri, sun), 10.0)
        self.assertAlmostEqual(market_minutes(T0, T0 + timedelta(hours=1)), 60.0)
        # across the daily break 16:30 -> 18:30 NY = 60 open minutes
        self.assertAlmostEqual(market_minutes(datetime(2026, 12, 8, 21, 30, tzinfo=UTC),
                                              datetime(2026, 12, 8, 23, 30, tzinfo=UTC)), 60.0)


class TestHealthMonitor(unittest.TestCase):
    def setUp(self):
        eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng)()
        self.notifier = MagicMock()

    def _mon(self, start=T0):
        return HealthMonitor(self.notifier, started_at=start)

    def test_outage_alert_once_then_recovery(self):
        m = self._mon()
        self.assertIsNone(m.on_cycle(self.db, OK, T0))
        self.assertEqual(self.db.query(UptimeSegment).count(), 1)
        bad = {"status": "ERROR", "reason": "MT5_CONNECT_FAILED"}
        self.assertIsNone(m.on_cycle(self.db, bad, T0 + timedelta(minutes=2)))
        alert = m.on_cycle(self.db, bad, T0 + timedelta(minutes=4))
        self.assertIn("Gangguan", alert)
        self.assertIn("MT5_CONNECT_FAILED", alert)
        self.assertIsNone(m.on_cycle(self.db, bad, T0 + timedelta(minutes=9)))  # no repeat
        rec = m.on_cycle(self.db, OK, T0 + timedelta(minutes=20))
        self.assertIn("pulih", rec)
        self.assertIn("20 menit", rec)
        self.assertEqual(self.notifier.send_message_sync.call_count, 2)
        self.assertEqual(self.db.query(UptimeSegment).count(), 2)
        rep = uptime_report(self.db, T0 - timedelta(hours=1), now=T0 + timedelta(minutes=20))
        self.assertEqual(rep["downtime_minutes"], 20)
        self.assertEqual(len(rep["gaps"]), 1)

    def test_stale_feed_is_unhealthy(self):
        m = self._mon()
        m.on_cycle(self.db, OK, T0)
        stale = {"status": "SUCCESS", "last_bar_utc": T0 - timedelta(minutes=30)}
        m.on_cycle(self.db, stale, T0 + timedelta(minutes=1))
        alert = m.on_cycle(self.db, stale, T0 + timedelta(minutes=5))
        self.assertIn("STALE_FEED", alert)

    def test_closed_market_no_alert(self):
        sat = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
        m = self._mon(sat)
        bad = {"status": "WAIT_INVALID_DATA", "reason": "STALE_TICK"}
        for k in range(0, 600, 5):
            self.assertIsNone(m.on_cycle(self.db, bad, sat + timedelta(minutes=k)))
        self.notifier.send_message_sync.assert_not_called()

    def test_restart_reports_process_downtime(self):
        first = self._mon()
        first.on_cycle(self.db, OK, T0)
        first.on_cycle(self.db, OK, T0 + timedelta(minutes=5))
        # process dies; a new one starts 45 minutes later
        later = T0 + timedelta(minutes=50)
        second = self._mon(later)
        msg = second.on_cycle(self.db, OK, later)
        self.assertIn("aktif kembali", msg)
        self.assertIn("45 menit", msg)

    def test_short_restart_is_silent(self):
        first = self._mon()
        first.on_cycle(self.db, OK, T0)
        second = self._mon(T0 + timedelta(minutes=1))
        self.assertIsNone(second.on_cycle(self.db, OK, T0 + timedelta(minutes=2)))
        self.notifier.send_message_sync.assert_not_called()

    def test_report_starts_at_tracking_start(self):
        m = self._mon()
        m.on_cycle(self.db, OK, T0)
        rep = uptime_report(self.db, T0 - timedelta(days=2), now=T0 + timedelta(seconds=30))
        self.assertEqual(rep["downtime_minutes"], 0)
        self.assertEqual(rep["gaps"], [])


if __name__ == "__main__":
    unittest.main()
