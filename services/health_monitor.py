"""Uptime of the monitoring loop, downtime detection and Telegram alerts.

A cycle is healthy when it finished with status SUCCESS and the newest M5 bar
is fresh. Healthy cycles extend the current `UptimeSegment`; a gap between
segments is downtime (process not running, PC asleep, MT5 disconnected, feed
frozen). Only gold market hours count: the market is closed from Friday 17:00
to Sunday 18:00 New York and daily 17:00-18:00 New York. Exchange holidays are
not modelled, so a holiday can raise one stale-feed alert.

Alerts (Telegram, each once per outage):
  - no healthy cycle for HEALTH_ALERT_MINUTES market minutes while running
  - recovered, with how long the market was unwatched
  - started again after the process itself was down (gap since the last
    segment of the previous run)
"""
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from config.settings import settings
from database.models import UptimeSegment

logger = logging.getLogger(__name__)

NEW_YORK_TZ = ZoneInfo("America/New_York")
WIB = ZoneInfo("Asia/Jakarta")
DB_WRITE_EVERY_SEC = 60


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _naive(t: datetime) -> datetime:
    return _aware(t).astimezone(timezone.utc).replace(tzinfo=None)


def _open_intervals(d: date):
    """Gold trading intervals of one New York calendar day (NY local)."""
    wd = d.weekday()  # Mon=0 .. Sun=6
    day = lambda h: datetime.combine(d, time(h), tzinfo=NEW_YORK_TZ)
    end = datetime.combine(d + timedelta(days=1), time(0), tzinfo=NEW_YORK_TZ)
    if wd == 5:  # Saturday
        return []
    if wd == 6:  # Sunday: opens 18:00
        return [(day(18), end)]
    if wd == 4:  # Friday: closes 17:00
        return [(day(0), day(17))]
    return [(day(0), day(17)), (day(18), end)]


def market_minutes(start: datetime, end: datetime) -> float:
    """Minutes of gold market hours inside [start, end)."""
    start, end = _aware(start), _aware(end)
    if end <= start:
        return 0.0
    total = 0.0
    d = start.astimezone(NEW_YORK_TZ).date()
    last = end.astimezone(NEW_YORK_TZ).date()
    while d <= last:
        for a, b in _open_intervals(d):
            lo, hi = max(a, start), min(b, end)
            if hi > lo:
                total += (hi - lo).total_seconds() / 60.0
        d += timedelta(days=1)
    return total


def is_market_open(t: datetime) -> bool:
    t = _aware(t)
    return market_minutes(t, t + timedelta(seconds=1)) > 0


def fmt_wib(t: datetime) -> str:
    return _aware(t).astimezone(WIB).strftime("%d %b %H:%M WIB")


def fmt_minutes(m: float) -> str:
    m = int(round(m))
    return f"{m // 60} jam {m % 60} menit" if m >= 60 else f"{m} menit"


class HealthMonitor:
    def __init__(self, notifier=None, started_at: Optional[datetime] = None):
        self.notifier = notifier
        self.started_at = started_at or datetime.now(timezone.utc)
        self.segment_id: Optional[int] = None
        self.last_ok: Optional[datetime] = None
        self.last_cycle_at: Optional[datetime] = None
        self.last_status: Optional[str] = None
        self.last_reason: Optional[str] = None
        self.outage_alerted = False
        self._last_db_write: Optional[datetime] = None
        self._first_ok_of_process = True
        self.busy: Optional[str] = None  # long maintenance job running inside the loop

    # ------------------------------------------------------------------ state
    def is_healthy_result(self, res: Dict[str, Any], now: datetime) -> (bool, Optional[str]):
        status = res.get("status")
        if status != "SUCCESS":
            return False, res.get("reason") or status or "UNKNOWN"
        bar = res.get("last_bar_utc")
        if bar is not None:
            age = (now - _aware(bar)).total_seconds() / 60.0
            if age > settings.HEALTH_STALE_BAR_MINUTES:
                return False, f"STALE_FEED: bar M5 terakhir {int(age)} menit lalu"
        return True, None

    def status(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        ref = self.last_cycle_at or self.started_at
        if self.busy:
            ref = now  # the loop is intentionally occupied, not stalled
        return {
            "healthy": self.last_ok is not None and market_minutes(self.last_ok, now) < settings.HEALTH_ALERT_MINUTES,
            "market_open": is_market_open(now),
            "last_ok_utc": self.last_ok.isoformat() if self.last_ok else None,
            "last_cycle_utc": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "loop_age_sec": round((now - ref).total_seconds(), 1),
            "last_status": self.last_status,
            "last_reason": self.last_reason,
            "busy": self.busy,
            "outage_alerted": self.outage_alerted,
            "process_started_utc": self.started_at.isoformat(),
        }

    # ---------------------------------------------------------------- cycle
    def on_cycle(self, db: Session, res: Dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
        """Record one loop cycle. Returns the alert text sent, if any."""
        now = now or datetime.now(timezone.utc)
        self.last_cycle_at = now
        self.last_status = res.get("status")
        ok, reason = self.is_healthy_result(res, now)
        self.last_reason = reason
        if ok:
            return self._on_ok(db, now)
        return self._on_bad(db, now, reason)

    def _on_ok(self, db: Session, now: datetime) -> Optional[str]:
        msg = None
        if self.segment_id is None:
            prev = db.query(UptimeSegment).order_by(UptimeSegment.last_ok_at.desc()).first()
            seg = UptimeSegment(first_ok_at=_naive(now), last_ok_at=_naive(now))
            db.add(seg)
            db.commit()
            self.segment_id = seg.id
            self._last_db_write = now
            if prev is not None:
                gap = market_minutes(prev.last_ok_at, now)
                if gap >= settings.HEALTH_ALERT_MINUTES:
                    if self._first_ok_of_process and not self.outage_alerted:
                        msg = (f"🔄 <b>Aplikasi aktif kembali</b>\n"
                               f"Sempat tidak berjalan dari {fmt_wib(prev.last_ok_at)} sampai {fmt_wib(now)}.\n"
                               f"Jam pasar yang tidak terpantau: <b>{fmt_minutes(gap)}</b>. "
                               f"Sinyal di periode itu tidak terkirim.")
                    else:
                        msg = (f"✅ <b>Monitoring pulih</b>\n"
                               f"Tidak terpantau sejak {fmt_wib(prev.last_ok_at)} "
                               f"(<b>{fmt_minutes(gap)}</b> jam pasar).")
            self._first_ok_of_process = False
            self.outage_alerted = False
        elif self._last_db_write is None or (now - self._last_db_write).total_seconds() >= DB_WRITE_EVERY_SEC:
            seg = db.get(UptimeSegment, self.segment_id)
            if seg is not None:
                seg.last_ok_at = _naive(now)
                db.commit()
            self._last_db_write = now
        self.last_ok = now
        if msg:
            self._send(msg)
        return msg

    def _on_bad(self, db: Session, now: datetime, reason: str) -> Optional[str]:
        since = self.last_ok or self.started_at
        down = market_minutes(since, now)
        if down < settings.HEALTH_ALERT_MINUTES or self.outage_alerted:
            return None
        # Outage: close the segment at the last healthy cycle; the next healthy
        # cycle opens a new one and reports the gap.
        if self.segment_id is not None:
            seg = db.get(UptimeSegment, self.segment_id)
            if seg is not None:
                seg.last_ok_at = _naive(self.last_ok or now)
                seg.end_reason = (reason or "")[:128]
                db.commit()
            self.segment_id = None
        self.outage_alerted = True
        msg = (f"⚠️ <b>Gangguan monitoring XAUUSD</b>\n"
               f"Tidak ada siklus sehat sejak {fmt_wib(since)} ({fmt_minutes(down)} jam pasar).\n"
               f"Penyebab: <code>{reason}</code>\n"
               f"Sinyal tidak dipantau sampai pulih.")
        self._send(msg)
        return msg

    def _send(self, text: str):
        if not settings.HEALTH_ALERTS_ENABLED or self.notifier is None:
            return
        try:
            self.notifier.send_message_sync(text)
        except Exception as e:
            logger.warning(f"Health alert not sent: {e}")


def uptime_report(db: Session, since: datetime, now: Optional[datetime] = None,
                  min_gap_minutes: Optional[float] = None) -> Dict[str, Any]:
    """Downtime gaps (market minutes) and uptime % between `since` and now."""
    now = now or datetime.now(timezone.utc)
    min_gap = settings.HEALTH_ALERT_MINUTES if min_gap_minutes is None else min_gap_minutes
    first = db.query(UptimeSegment).order_by(UptimeSegment.first_ok_at.asc()).first()
    if first is None:
        return {"since_utc": _aware(since).isoformat(), "tracking_since_utc": None, "market_minutes": 0,
                "downtime_minutes": 0, "uptime_pct": None, "gaps": []}
    since = max(_aware(since), _aware(first.first_ok_at))  # nothing is known before tracking began
    segs = (db.query(UptimeSegment)
            .filter(UptimeSegment.last_ok_at >= _naive(since))
            .order_by(UptimeSegment.first_ok_at.asc()).all())
    gaps: List[Dict[str, Any]] = []
    cursor = _aware(since)
    for s in segs:
        a, b = cursor, _aware(s.first_ok_at)
        m = market_minutes(a, b)
        if m >= min_gap:
            gaps.append({"from_utc": a.isoformat(), "to_utc": b.isoformat(), "market_minutes": round(m)})
        cursor = max(cursor, _aware(s.last_ok_at))
    tail = market_minutes(cursor, now)
    if tail >= min_gap:
        gaps.append({"from_utc": cursor.isoformat(), "to_utc": None, "market_minutes": round(tail), "ongoing": True})
    total = market_minutes(since, now)
    down = sum(g["market_minutes"] for g in gaps)
    return {
        "since_utc": _aware(since).isoformat(),
        "tracking_since_utc": _aware(first.first_ok_at).isoformat(),
        "market_minutes": round(total),
        "downtime_minutes": round(down),
        "uptime_pct": round(100.0 * (1 - down / total), 2) if total > 0 else None,
        "gaps": list(reversed(gaps)),
    }
