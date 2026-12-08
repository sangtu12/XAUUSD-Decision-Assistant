"""Loads MT5 history for the backtest and describes how much was actually available."""
from typing import Any, Dict, Tuple

import pandas as pd

from collector import broker_time
from engine.backtest_engine import TF_MINUTES

WARMUP_BARS = 300  # matches the live loop's 300-bar window


def load_mt5_history(mt5_client, symbol: str, days: int) -> Tuple[Dict[str, pd.DataFrame], Dict[str, Any]]:
    """Fetch M5/M15/H1/H4 covering `days` of simulation plus warm-up.

    MT5 caps every request at the terminal's 'Max bars in chart' setting; when
    that cap cuts the requested span the metadata says so (`truncated`).
    """
    cap = mt5_client.max_history_bars()
    trading_minutes_per_day = 24 * 60
    dfs: Dict[str, pd.DataFrame] = {}
    requested: Dict[str, int] = {}
    for tf, minutes in TF_MINUTES.items():
        want = days * trading_minutes_per_day // minutes + WARMUP_BARS
        requested[tf] = want
        count = min(want, cap) if cap else want
        df = mt5_client.fetch_rates(symbol, tf, count=count)
        if df is not None and len(df) > 0:
            dfs[tf] = df

    offset = mt5_client.server_utc_offset_hours(symbol)
    model = broker_time.detect_model(offset)

    meta: Dict[str, Any] = {
        "symbol": symbol,
        "requested_days": days,
        "terminal_max_bars": cap + 1 if cap else None,
        "broker_time_model": model,
        "server_offset_hours": offset,
        "start_time": None,
        "simulated_days": 0.0,
        "truncated": False,
    }
    m5 = dfs.get("M5")
    if m5 is None or len(m5) <= WARMUP_BARS // 5:
        return dfs, meta

    end = m5["timestamp_utc"].iloc[-1]
    wanted_start = end - pd.Timedelta(days=days)
    # Keep enough M5 bars before the start for M5 indicators (EMA50/ATR) to settle
    earliest_ok = m5["timestamp_utc"].iloc[min(60, len(m5) - 1)]
    start = max(wanted_start, earliest_ok)
    meta["start_time"] = start
    meta["simulated_days"] = round((end - start).total_seconds() / 86400.0, 2)
    meta["truncated"] = bool(start > wanted_start)
    meta["bars_loaded"] = {tf: len(df) for tf, df in dfs.items()}
    meta["bars_requested"] = requested
    return dfs, meta


def utc_converter(model: str):
    return lambda ts: broker_time.to_utc(ts, model)
