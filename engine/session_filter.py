import logging
from datetime import date, datetime, timezone, time
from typing import Tuple, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

LONDON_TZ = ZoneInfo("Europe/London")
NEW_YORK_TZ = ZoneInfo("America/New_York")


def _local_to_utc(local_date: date, tz: ZoneInfo, local_time: time) -> datetime:
    """UTC instant of `local_time` in `tz` on `local_date`."""
    return datetime.combine(local_date, local_time, tzinfo=tz).astimezone(timezone.utc)


class MarketSessionFilter:
    """Manages Forex & Gold market session boundaries, DST-aware.

    Boundaries are defined in local exchange time and converted to UTC, so they
    shift automatically when London (BST) or New York (EDT) change clocks:
    London:            08:00 London  -> 08:00 New York  (summer 07-12 UTC, winter 08-13 UTC)
    London/NY Overlap: 08:00 New York -> 17:00 London   (summer 12-16 UTC, winter 13-17 UTC) -> Peak volume
    New York:          17:00 London  -> 17:00 New York  (summer 16-21 UTC, winter 17-22 UTC)
    Asian / Off-Hours: the rest -> Low liquidity, prone to false breaks
    """

    @staticmethod
    def get_session(utc_dt: Optional[datetime] = None) -> Tuple[str, bool, str]:
        now = utc_dt or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        # All sessions fall within one London calendar day (08:00 -> 22:00 London),
        # so every boundary is anchored to the London date.
        day = now.astimezone(LONDON_TZ).date()
        london_open = _local_to_utc(day, LONDON_TZ, time(8, 0))
        london_close = _local_to_utc(day, LONDON_TZ, time(17, 0))
        ny_open = _local_to_utc(day, NEW_YORK_TZ, time(8, 0))
        ny_close = _local_to_utc(day, NEW_YORK_TZ, time(17, 0))

        if london_open <= now < ny_open:
            return "LONDON", True, "Sesi London (Likuiditas Institusional Eropa)"
        elif ny_open <= now < london_close:
            return "LONDON_NY_OVERLAP", True, "Prime Time Overlap London-NY (Volume & Likuiditas Tertinggi)"
        elif london_close <= now < ny_close:
            return "NEW_YORK", True, "Sesi New York (Likuiditas Amerika)"
        else:
            return "ASIAN_OFF_HOURS", False, "Sesi Asia / Low Liquidity (Fluktuasi tipis & rawan false breakout)"
