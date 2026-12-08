import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector.news_filter import NewsFilter
from engine.risk_engine import RiskEngine

FEED = [
    {"title": "CPI m/m", "country": "USD", "date": "2026-12-10T08:30:00-05:00", "impact": "High"},
    {"title": "FOMC Statement", "country": "USD", "date": "2026-12-09T14:00:00-05:00", "impact": "High"},
    {"title": "Retail Sales m/m", "country": "USD", "date": "2026-12-08T08:30:00-05:00", "impact": "Medium"},
    {"title": "ECB Rate", "country": "EUR", "date": "2026-12-08T13:15:00+00:00", "impact": "High"},
]


class TestNewsFilter(unittest.TestCase):
    def setUp(self):
        # Offline: no feed fetch, no DB load; inject the parsed feed
        self._saved = (NewsFilter._events, NewsFilter._covered_weeks, NewsFilter._last_attempt_utc,
                       NewsFilter._last_success_utc, NewsFilter._db_loaded)
        now = datetime.utcnow()
        NewsFilter._events, NewsFilter._covered_weeks = [], set()
        NewsFilter._last_attempt_utc = NewsFilter._last_success_utc = now
        NewsFilter._db_loaded = True
        NewsFilter._merge(NewsFilter.parse_feed(FEED))
        NewsFilter._covered_weeks.add((2026, 50))

    def tearDown(self):
        (NewsFilter._events, NewsFilter._covered_weeks, NewsFilter._last_attempt_utc,
         NewsFilter._last_success_utc, NewsFilter._db_loaded) = self._saved

    def test_parse_keeps_only_high_impact_usd_in_utc(self):
        self.assertEqual(NewsFilter._events, [
            (datetime(2026, 12, 9, 19, 0), "FOMC Statement"),
            (datetime(2026, 12, 10, 13, 30), "CPI m/m"),
        ])

    def test_blackout_window_before_and_after(self):
        cpi = datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc)
        for minutes, blocked in ((-31, False), (-30, True), (0, True), (30, True), (31, False)):
            t = cpi + timedelta(minutes=minutes)
            ok, reason = NewsFilter.is_news_blackout(check_time=t)
            self.assertEqual(ok, blocked, f"{minutes} min: {reason}")
            if blocked:
                self.assertIn("CPI m/m", reason)

    def test_medium_impact_and_other_currency_do_not_block(self):
        ok, _ = NewsFilter.is_news_blackout(check_time=datetime(2026, 12, 8, 13, 30))
        self.assertFalse(ok)
        ok, _ = NewsFilter.is_news_blackout(check_time=datetime(2026, 12, 8, 13, 15))
        self.assertFalse(ok)

    def test_nfp_rule_only_when_week_not_covered(self):
        first_friday = datetime(2027, 1, 1, 13, 0)  # week without calendar data
        ok, reason = NewsFilter.is_news_blackout(check_time=first_friday)
        self.assertTrue(ok)
        self.assertIn("NFP", reason)
        covered_friday = datetime(2026, 12, 4, 13, 0)  # first Friday, week 49 covered, no event
        NewsFilter._covered_weeks.add((2026, 49))
        ok, _ = NewsFilter.is_news_blackout(check_time=covered_friday)
        self.assertFalse(ok)

    def test_risk_engine_blocks_plan_during_fomc(self):
        plan = {"entry_price": 3500.20, "stop_loss": 3497.0, "take_profit": 3510.0}
        market = {"bid": 3500.0, "ask": 3500.20}
        with patch("engine.session_filter.MarketSessionFilter.get_session", return_value=("NEW_YORK", True, "NY")):
            ok, reason = RiskEngine.validate_plan(plan, market, {"volatility_regime": "NORMAL"},
                                                  at_time=datetime(2026, 12, 9, 19, 10, tzinfo=timezone.utc))
        self.assertFalse(ok)
        self.assertIn("BLOCKED_BY_NEWS_GATE", reason)
        self.assertIn("FOMC", reason)

    def test_upcoming_lists_events_ahead(self):
        evs = NewsFilter.upcoming(now=datetime(2026, 12, 9, 0, 0), hours=48)
        self.assertEqual([t for _, t in evs], ["FOMC Statement", "CPI m/m"])


if __name__ == "__main__":
    unittest.main()
