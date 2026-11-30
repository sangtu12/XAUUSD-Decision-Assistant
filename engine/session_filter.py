import logging
from datetime import datetime, timezone
from typing import Tuple, Optional

logger = logging.getLogger(__name__)

class MarketSessionFilter:
    """Manages Forex & Gold market session boundaries (UTC).
    London: 07:00 - 12:00 UTC (14:00 - 19:00 WIB)
    London/NY Overlap: 12:00 - 16:00 UTC (19:00 - 23:00 WIB) -> Peak volume
    New York: 16:00 - 21:00 UTC (23:00 - 04:00 WIB)
    Asian / Off-Hours: 21:00 - 07:00 UTC -> Low liquidity, prone to false breaks
    """

    @staticmethod
    def get_session(utc_dt: Optional[datetime] = None) -> Tuple[str, bool, str]:
        now = utc_dt or datetime.now(timezone.utc)
        hour = now.hour + (now.minute / 60.0)

        if 7.0 <= hour < 12.0:
            return "LONDON", True, "Sesi London (Likuiditas Institusional Eropa)"
        elif 12.0 <= hour < 16.0:
            return "LONDON_NY_OVERLAP", True, "Prime Time Overlap London-NY (Volume & Likuiditas Tertinggi)"
        elif 16.0 <= hour < 21.0:
            return "NEW_YORK", True, "Sesi New York (Likuiditas Amerika)"
        else:
            return "ASIAN_OFF_HOURS", False, "Sesi Asia / Low Liquidity (Fluktuasi tipis & rawan false breakout)"
