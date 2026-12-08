import logging
from datetime import datetime, timezone, timedelta
from typing import Tuple, Optional, List, Dict, Any

import httpx
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import FundamentalEvent

logger = logging.getLogger(__name__)

FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
REFRESH_SECONDS = 3600
RETRY_SECONDS = 300        # after a failed fetch
HISTORY_DAYS = 400         # DB events kept in memory (backtests over past weeks)


class NewsFilter:
    """High-impact USD news blackout for XAUUSD (CPI, NFP, FOMC, rate decision...).

    Events come from the ForexFactory weekly feed, refreshed hourly into an
    in-memory cache and persisted to `fundamental_events`, so the risk engine can
    check them without a DB session and backtests can use every week stored so far.
    Window: NEWS_BLACKOUT_BEFORE_MIN before to NEWS_BLACKOUT_AFTER_MIN after an event.
    When no calendar data covers a time (feed down, older history), the rule-based
    NFP window (first Friday of the month 12:00-14:00 UTC) is the fallback.
    """
    _events: List[Tuple[datetime, str]] = []   # (naive UTC time, title), sorted
    _covered_weeks: set = set()                 # ISO (year, week) with calendar data
    _last_attempt_utc: Optional[datetime] = None
    _last_success_utc: Optional[datetime] = None
    _db_loaded: bool = False

    # ------------------------------------------------------------------ sync
    @classmethod
    def refresh(cls, force: bool = False, db: Optional[Session] = None) -> int:
        """Fetch the weekly feed (hourly; 5 min retry after a failure).
        Returns the number of high-impact USD events in the feed (0 when skipped)."""
        now = datetime.utcnow()
        if not cls._db_loaded:
            cls._load_from_db(db)
        if not force and cls._last_attempt_utc:
            wait = REFRESH_SECONDS if cls._last_success_utc == cls._last_attempt_utc else RETRY_SECONDS
            if (now - cls._last_attempt_utc).total_seconds() < wait:
                return 0
        cls._last_attempt_utc = now

        try:
            with httpx.Client(timeout=6.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
                res = client.get(FEED_URL)
            if res.status_code != 200:
                logger.warning(f"News calendar feed HTTP {res.status_code}; using stored events "
                               f"(NFP rule for weeks without data), retry in {RETRY_SECONDS // 60} min.")
                return 0
            items = res.json()
        except Exception as e:
            logger.warning(f"News calendar feed unavailable ({type(e).__name__}); using stored events "
                           f"(NFP rule for weeks without data), retry in {RETRY_SECONDS // 60} min.")
            return 0

        events = cls.parse_feed(items)
        cls._merge(events)
        # The feed lists the whole week even when it has no high-impact USD event
        for item in items:
            dt = cls._parse_time(item.get("date"))
            if dt:
                cls._covered_weeks.add(tuple(dt.isocalendar()[:2]))
        cls._last_success_utc = now
        cls._persist(events, db)
        return len(events)

    @classmethod
    def sync_calendar(cls, db: Session, force: bool = False) -> int:
        """Backwards compatible name for refresh()."""
        return cls.refresh(force=force, db=db)

    @staticmethod
    def _parse_time(raw: Optional[str]) -> Optional[datetime]:
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw).astimezone(timezone.utc).replace(tzinfo=None)
        except Exception:
            return None

    @classmethod
    def parse_feed(cls, items: List[Dict[str, Any]]) -> List[Tuple[datetime, str]]:
        out = []
        for item in items or []:
            if item.get("country") != "USD" or str(item.get("impact", "")).upper() != "HIGH":
                continue
            dt = cls._parse_time(item.get("date"))
            if dt:
                out.append((dt, str(item.get("title", ""))[:128]))
        return out

    @classmethod
    def _merge(cls, events: List[Tuple[datetime, str]]) -> None:
        cls._events = sorted(set(cls._events) | set(events))

    @classmethod
    def _load_from_db(cls, db: Optional[Session]) -> None:
        cls._db_loaded = True
        own = db is None
        try:
            if own:
                from database.connection import SessionLocal
                db = SessionLocal()
            since = datetime.utcnow() - timedelta(days=HISTORY_DAYS)
            rows = db.query(FundamentalEvent).filter(
                FundamentalEvent.impact == "HIGH",
                FundamentalEvent.currency == "USD",
                FundamentalEvent.timestamp_utc >= since,
            ).all()
            cls._merge([(r.timestamp_utc, r.title) for r in rows])
            for r in rows:
                cls._covered_weeks.add(tuple(r.timestamp_utc.isocalendar()[:2]))
        except Exception as e:
            logger.debug(f"Could not load stored news events: {e}")
        finally:
            if own and db is not None:
                db.close()

    @classmethod
    def _persist(cls, events: List[Tuple[datetime, str]], db: Optional[Session]) -> None:
        if not events:
            return
        own = db is None
        try:
            if own:
                from database.connection import SessionLocal
                db = SessionLocal()
            added = 0
            for dt, title in events:
                exists = db.query(FundamentalEvent.id).filter(
                    FundamentalEvent.title == title, FundamentalEvent.timestamp_utc == dt).first()
                if not exists:
                    db.add(FundamentalEvent(title=title, currency="USD", impact="HIGH",
                                            timestamp_utc=dt, source="ForexFactory"))
                    added += 1
            if added:
                db.commit()
                logger.info(f"Synced {added} new high-impact USD events.")
        except Exception as e:
            if db is not None:
                db.rollback()
            logger.warning(f"Error saving fundamental events: {e}")
        finally:
            if own and db is not None:
                db.close()

    # ---------------------------------------------------------------- checks
    @classmethod
    def upcoming(cls, now: Optional[datetime] = None, hours: int = 48) -> List[Tuple[datetime, str]]:
        now = cls._naive_utc(now)
        end = now + timedelta(hours=hours)
        return [e for e in cls._events if now - timedelta(minutes=int(settings.NEWS_BLACKOUT_AFTER_MIN)) <= e[0] <= end]

    @classmethod
    def week_covered(cls, t: Optional[datetime] = None) -> bool:
        """True when calendar data (feed or stored) covers the week of `t`."""
        return tuple(cls._naive_utc(t).isocalendar()[:2]) in cls._covered_weeks

    @staticmethod
    def _naive_utc(t: Optional[datetime]) -> datetime:
        if t is None:
            return datetime.utcnow()
        if t.tzinfo is not None:
            return t.astimezone(timezone.utc).replace(tzinfo=None)
        return t

    @classmethod
    def is_news_blackout(
        cls,
        db: Optional[Session] = None,
        check_time: Optional[datetime] = None,
        blackout_minutes: Optional[int] = None,
    ) -> Tuple[bool, Optional[str]]:
        if not settings.NEWS_FILTER_ENABLED:
            return False, None
        now = cls._naive_utc(check_time)
        cls.refresh(db=db)

        before = timedelta(minutes=blackout_minutes if blackout_minutes is not None else int(settings.NEWS_BLACKOUT_BEFORE_MIN))
        after = timedelta(minutes=blackout_minutes if blackout_minutes is not None else int(settings.NEWS_BLACKOUT_AFTER_MIN))
        # An event at E blocks [E - before, E + after]
        for ev_time, title in cls._events:
            if ev_time - before <= now <= ev_time + after:
                return True, f"HIGH_IMPACT_NEWS_EVENT: {title} ({ev_time.strftime('%Y-%m-%d %H:%M')} UTC)"

        # Fallback when the calendar does not cover this week: NFP window
        if not cls.week_covered(now):
            if now.weekday() == 4 and 1 <= now.day <= 7 and 12 <= now.hour <= 14:
                return True, "HIGH_IMPACT_NEWS: US Non-Farm Payrolls (NFP) Release Window"

        return False, None
