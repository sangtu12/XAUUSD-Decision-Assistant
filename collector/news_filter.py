import logging
from datetime import datetime, timezone, timedelta
from typing import Tuple, Optional, Dict, Any, List
import httpx
from sqlalchemy.orm import Session
from database.models import FundamentalEvent

logger = logging.getLogger(__name__)

class NewsFilter:
    """Detects high-impact economic news events (CPI, NFP, FOMC, Fed Rate)
    and enforces pre/post event trading blackouts on XAUUSD.
    """
    _last_sync_utc: Optional[datetime] = None

    @classmethod
    def sync_calendar(cls, db: Session, force: bool = False) -> int:
        """Syncs high-impact USD economic events from ForexFactory weekly feed with graceful fallback."""
        now = datetime.utcnow()
        if not force and cls._last_sync_utc and (now - cls._last_sync_utc).total_seconds() < 3600:
            return 0  # Cache for 1 hour

        url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        try:
            with httpx.Client(timeout=6.0, headers=headers) as client:
                res = client.get(url)
                if res.status_code != 200:
                    cls._last_sync_utc = now
                    return 0
                events_data = res.json()
        except Exception as e:
            logger.debug(f"ForexFactory calendar feed unavailable ({e}), continuing with rule-based calendar.")
            cls._last_sync_utc = now
            return 0

        synced_count = 0
        for item in events_data:
            country = item.get("country", "")
            impact = item.get("impact", "")
            if country == "USD" and impact in ["High", "HIGH"]:
                title = item.get("title", "")
                raw_date = item.get("date", "")
                if not raw_date:
                    continue
                try:
                    dt = datetime.fromisoformat(raw_date).astimezone(timezone.utc).replace(tzinfo=None)
                except Exception:
                    continue

                existing = db.query(FundamentalEvent).filter(
                    FundamentalEvent.title == title,
                    FundamentalEvent.timestamp_utc == dt
                ).first()

                if not existing:
                    ev = FundamentalEvent(
                        title=title[:128],
                        currency="USD",
                        impact="HIGH",
                        timestamp_utc=dt,
                        forecast=str(item.get("forecast", ""))[:32],
                        previous=str(item.get("previous", ""))[:32],
                        source="ForexFactory"
                    )
                    db.add(ev)
                    synced_count += 1

        if synced_count > 0:
            try:
                db.commit()
                logger.info(f"Synced {synced_count} high-impact USD events into database.")
            except Exception as ex:
                db.rollback()
                logger.warning(f"Error saving fundamental events: {ex}")

        cls._last_sync_utc = now
        return synced_count

    @classmethod
    def is_news_blackout(
        cls,
        db: Optional[Session] = None,
        check_time: Optional[datetime] = None,
        blackout_minutes: int = 30
    ) -> Tuple[bool, Optional[str]]:
        now = check_time or datetime.utcnow()
        window = timedelta(minutes=blackout_minutes)

        # 1. Sync & check database fundamental_events table if DB session is provided
        if db:
            try:
                cls.sync_calendar(db)
                start_window = now - window
                end_window = now + window
                active_event = db.query(FundamentalEvent).filter(
                    FundamentalEvent.impact == "HIGH",
                    FundamentalEvent.timestamp_utc >= start_window,
                    FundamentalEvent.timestamp_utc <= end_window
                ).first()

                if active_event:
                    return True, f"HIGH_IMPACT_NEWS_EVENT: {active_event.title} ({active_event.timestamp_utc.strftime('%H:%M UTC')})"
            except Exception as e:
                logger.error(f"Error querying fundamental events: {e}")

        # 2. Rule-based recurring High-Impact Windows (UTC)
        # NFP: First Friday of the month between 12:00 and 14:00 UTC
        if now.weekday() == 4 and 1 <= now.day <= 7:
            if 12 <= now.hour <= 14:
                return True, "HIGH_IMPACT_NEWS: US Non-Farm Payrolls (NFP) Release Window"

        return False, None
