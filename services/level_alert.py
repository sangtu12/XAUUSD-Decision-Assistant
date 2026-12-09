"""Informational Telegram alerts when price reacts at a recent level.

These are NOT trade signals. Researched over 16 months of M5 history (Aug 2025 -
Dec 2026) with the live gates, the patterns below lost money as stand-alone
entries (touch + reversal candle: 465 trades, PF ~0.85-0.89; double bottom/top +
reversal candle: 151 trades, PF ~0.75-0.80). They are only a heads-up that a
Confluence setup (sweep -> MSS + displacement) may form next.

Detected on the last CLOSED M5 bar (BUY side; SELL mirrored):
  DOUBLE_BOTTOM  second bottom within 0.35 ATR of the first, >= 5 bars apart,
                 neckline >= 1 ATR above, reversal candle on the second bottom.
  TOUCH_REV      the bar touches the lowest low of the previous 4 hours
                 (bars -48..-4) within +0.2 / -0.6 ATR, closes back above it and
                 is a reversal candle (bullish engulfing or pin bar).
"""
import html
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from engine.session_filter import MarketSessionFilter
from services.health_monitor import fmt_wib

logger = logging.getLogger(__name__)

LOOKBACK_BARS = 48          # 4 hours of M5
DB_WINDOW_BARS = 60
DB_TOLERANCE_ATR = 0.35
DB_MIN_DEPTH_ATR = 1.0
DB_MIN_GAP_BARS = 5

CANDLE_NAMES = {
    ("ENGULF", True): "bullish engulfing",
    ("ENGULF", False): "bearish engulfing",
    ("PIN", True): "pin bar (ekor bawah panjang)",
    ("PIN", False): "pin bar (ekor atas panjang)",
}


def reversal_candle(o, h, l, c, i: int, buy: bool, atr: float) -> Optional[str]:
    """'ENGULF', 'PIN' or None for bar i."""
    body = abs(c[i] - o[i])
    rng = h[i] - l[i]
    if rng <= 0 or i < 1:
        return None
    if buy:
        engulf = c[i] > o[i] and c[i - 1] < o[i - 1] and c[i] >= o[i - 1] and o[i] <= c[i - 1]
        wick = min(o[i], c[i]) - l[i]
        pin = wick >= 2 * body and wick >= 0.5 * atr and (c[i] - l[i]) / rng >= 0.6
    else:
        engulf = c[i] < o[i] and c[i - 1] > o[i - 1] and c[i] <= o[i - 1] and o[i] >= c[i - 1]
        wick = h[i] - max(o[i], c[i])
        pin = wick >= 2 * body and wick >= 0.5 * atr and (h[i] - c[i]) / rng >= 0.6
    if engulf:
        return "ENGULF"
    if pin:
        return "PIN"
    return None


def detect(m5: pd.DataFrame) -> List[Dict[str, Any]]:
    """Patterns on the last closed bar of an M5 frame whose last row is the forming bar.
    At most one event per direction (double bottom/top wins over a plain touch)."""
    if m5 is None or len(m5) < DB_WINDOW_BARS + 3:
        return []
    closed = m5.iloc[:-1]
    o, h, l, c = (closed[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    atr = float(closed["atr_14"].iloc[-1]) if "atr_14" in closed else float(np.mean(h[-14:] - l[-14:]))
    if not atr or np.isnan(atr):
        return []
    last = len(c) - 1
    bar_time = closed["timestamp_utc"].iloc[-1]
    events = []
    for buy in (True, False):
        s = 1 if buy else -1
        x = l if buy else h
        ext_of = (lambda a: float(a.min())) if buy else (lambda a: float(a.max()))
        arg_of = (lambda a: int(a.argmin())) if buy else (lambda a: int(a.argmax()))
        candle = reversal_candle(o, h, l, c, last, buy, atr)
        if not candle:
            continue
        base = {"direction": "BUY" if buy else "SELL", "candle": candle, "close": float(c[last]),
                "atr": atr, "bar_time": bar_time}

        # Double bottom / top with the reversal candle on the second bottom
        a0 = last - DB_WINDOW_BARS
        b1 = a0 + arg_of(x[a0:last - 9])
        b1v = float(x[b1])
        seg = x[b1 + DB_MIN_GAP_BARS:last + 1]
        if len(seg):
            b2 = b1 + DB_MIN_GAP_BARS + arg_of(seg)
            b2v = float(x[b2])
            if abs(b2v - b1v) <= DB_TOLERANCE_ATR * atr and b2 >= last - 1 and (c[last] - b2v) * s > 0:
                between = (h if buy else l)[b1:b2 + 1]
                neck = float(between.max()) if buy else float(between.min())
                inner = max(b1v, b2v) if buy else min(b1v, b2v)
                if (neck - inner) * s >= DB_MIN_DEPTH_ATR * atr:
                    events.append(dict(base, pattern="DOUBLE_BOTTOM" if buy else "DOUBLE_TOP",
                                       level=ext_of(np.array([b1v, b2v])), first=b1v, second=b2v,
                                       neckline=neck, bars_apart=int(b2 - b1)))
                    continue

        # Touch of the 4-hour low / high with a reversal candle
        level = ext_of(x[last - LOOKBACK_BARS:last - 3])
        dist = (x[last] - level) * s
        if -0.6 * atr <= dist <= 0.2 * atr and (c[last] - level) * s > 0:
            events.append(dict(base, pattern="TOUCH_REV", level=level, extreme=float(x[last]),
                               swept=bool(dist < 0)))
    return events


def format_level_alert(ev: Dict[str, Any], session: str, now: datetime) -> str:
    buy = ev["direction"] == "BUY"
    side = "🟢 Potensi BUY" if buy else "🔴 Potensi SELL"
    candle = CANDLE_NAMES.get((ev["candle"], buy), ev["candle"])
    if ev["pattern"] in ("DOUBLE_BOTTOM", "DOUBLE_TOP"):
        name = "Double bottom" if buy else "Double top"
        what = (f"{name}: <code>{ev['first']:.2f}</code> lalu <code>{ev['second']:.2f}</code> "
                f"({ev['bars_apart'] * 5} menit), neckline <code>{ev['neckline']:.2f}</code>")
        confirm = f"close M5 {'di atas' if buy else 'di bawah'} neckline {ev['neckline']:.2f}"
    else:
        lvl = "low" if buy else "high"
        act = "disapu sedikit" if ev.get("swept") else "disentuh"
        what = f"{lvl.capitalize()} 4 jam terakhir <code>{ev['level']:.2f}</code> {act}, harga kembali"
        confirm = "break struktur kecil + candle dorongan kuat"
    return (
        f"👀 <b>XAUUSD ALERT LEVEL — BELUM SINYAL</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"{side}\n"
        f"📍 {what}\n"
        f"🕯 Candle M5: {html.escape(candle)} (close <code>{ev['close']:.2f}</code>)\n"
        f"🌐 Sesi: <code>{html.escape(session)}</code> · {fmt_wib(now)}\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ Bukan sinyal entry. Di backtest 16 bulan pola ini sendirian rugi (WR ~40-47%). "
        f"Tunggu konfirmasi: {confirm}. Sinyal resmi akan dikirim terpisah jika Confluence terpenuhi."
    )


class LevelAlerter:
    """Sends at most one alert per direction per closed M5 bar, with a per-level cooldown."""

    def __init__(self, notifier, cooldown_min: int = 60, session_only: bool = True):
        self.notifier = notifier
        self.cooldown_sec = cooldown_min * 60
        self.session_only = session_only
        self.last_bar = None
        self.recent: Dict[str, tuple] = {}   # direction -> (level, sent_at)

    def on_cycle(self, m5: pd.DataFrame, published_directions=(), now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        now = now or datetime.now(timezone.utc)
        if m5 is None or len(m5) < 2:
            return []
        bar = m5["timestamp_utc"].iloc[-2]
        if bar == self.last_bar:
            return []
        self.last_bar = bar
        session, active, _ = MarketSessionFilter.get_session(now)
        if self.session_only and not active:
            return []
        sent = []
        for ev in detect(m5):
            d = ev["direction"]
            if d in published_directions:
                continue  # a real signal already went out on this side
            prev = self.recent.get(d)
            if prev and (now - prev[1]).total_seconds() < self.cooldown_sec \
                    and abs(prev[0] - ev["level"]) <= 0.5 * ev["atr"]:
                continue
            try:
                self.notifier.send_message_sync(format_level_alert(ev, session, now))
            except Exception as e:
                logger.warning(f"Level alert send failed: {e}")
                continue
            self.recent[d] = (ev["level"], now)
            sent.append(ev)
            logger.info(f"Level alert {ev['pattern']} {d} at {ev['level']:.2f}")
        return sent
