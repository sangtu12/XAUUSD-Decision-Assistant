"""Broker server time -> real UTC.

MT5 bar timestamps are the broker's server clock, not UTC. Most gold brokers run
"New York + 7h" (UTC+2 in northern winter, UTC+3 in summer) so the daily candle
closes at 17:00 New York. When the live offset matches that convention the DST
shifts are applied per bar; otherwise a fixed offset is used.
"""
from datetime import datetime, timezone
from typing import Optional

import pandas as pd
from zoneinfo import ZoneInfo

NEW_YORK_TZ = ZoneInfo("America/New_York")
NY_PLUS_7 = "NY+7"


def detect_model(server_offset_hours: Optional[float], now_utc: Optional[datetime] = None) -> str:
    """Return NY_PLUS_7 when the broker follows New York + 7h, otherwise the fixed
    offset as a string such as "+2.0". None (offset unknown, e.g. stale weekend
    tick) falls back to NY_PLUS_7, the common convention for gold brokers."""
    if server_offset_hours is None:
        return NY_PLUS_7
    now_utc = now_utc or datetime.now(timezone.utc)
    ny_offset = now_utc.astimezone(NEW_YORK_TZ).utcoffset().total_seconds() / 3600.0
    if abs(server_offset_hours - (ny_offset + 7.0)) < 0.25:
        return NY_PLUS_7
    return f"{server_offset_hours:+.1f}"


def to_utc(ts: pd.Series, model: str) -> pd.Series:
    """Convert broker timestamps (tz-naive or labelled UTC) to tz-aware UTC."""
    naive = ts.dt.tz_localize(None) if ts.dt.tz is not None else ts
    if model == NY_PLUS_7:
        ny_local = (naive - pd.Timedelta(hours=7)).dt.tz_localize(
            NEW_YORK_TZ, ambiguous=False, nonexistent="shift_forward"
        )
        return ny_local.dt.tz_convert("UTC")
    return (naive - pd.Timedelta(hours=float(model))).dt.tz_localize("UTC")
