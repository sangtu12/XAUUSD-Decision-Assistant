"""Forward test: live results per strategy compared with the backtest baseline.

Only signals published at or after FORWARD_TEST_START count, so results from
older rule versions do not mix in. A trade is a signal with a closing
evaluation (TP_HIT, SL_HIT, BREAKEVEN); expired/cancelled limits are counted
separately as missed fills.

Verdicts per strategy:
  COLLECTING - fewer than MIN_TRADES closed trades (stop rules still apply)
  ON_TRACK   - nothing below expectations
  WATCH      - performance clearly below the backtest; review the setups
  STOP       - drawdown or losses beyond what the backtest makes plausible;
               stop trading the strategy and re-test it
"""
import logging
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from config.settings import settings
from database.models import Signal, SignalEvaluation, StrategySetup

logger = logging.getLogger(__name__)

# 90-day MT5 backtest, live exit policy, 2026-09-08 .. 2026-12-07.
# Update these after re-running the backtest with new rules.
BACKTEST_BASELINE: Dict[str, Dict[str, float]] = {
    "OrderBlockFVG": {"trades": 51, "win_rate_pct": 58.8, "profit_factor": 1.38,
                      "net_r": 8.3, "avg_r": 0.163, "max_drawdown_r": 3.28, "period_days": 90},
    "LiquiditySweepReversal": {"trades": 11, "win_rate_pct": 27.3, "profit_factor": 0.19,
                               "net_r": -6.6, "avg_r": -0.6, "max_drawdown_r": 8.12, "period_days": 90},
    "BreakoutRetest": {"trades": 7, "win_rate_pct": 42.9, "profit_factor": 0.38,
                       "net_r": -2.5, "avg_r": -0.357, "max_drawdown_r": 4.04, "period_days": 90},
    # LIMIT, any score, risk <= $5, 1.5R; 2025-08-15 .. 2026-12-03 (16 months, pre-registered rule)
    # LIMIT, risk <= $5, TP 1.5R with the live tracker's breakeven at +1.2R
    # (without breakeven: WR 48.0%, PF 1.37, +18.7R, DD 5.9R)
    "Confluence": {"trades": 95, "win_rate_pct": 51.6, "profit_factor": 1.44,
                   "net_r": 20.5, "avg_r": 0.216, "max_drawdown_r": 5.2, "period_days": 475},
    "TrendFollowing": {"trades": 3, "win_rate_pct": 33.3, "profit_factor": 0.02,
                       "net_r": -2.0, "avg_r": -0.667, "max_drawdown_r": 2.06, "period_days": 90},
}

MIN_TRADES = 10
CLOSED_OUTCOMES = ("TP_HIT", "SL_HIT", "BREAKEVEN")
STATUS_RANK = {"COLLECTING": 0, "ON_TRACK": 0, "WATCH": 1, "STOP": 2}


def forward_start() -> datetime:
    try:
        return datetime.fromisoformat(str(settings.FORWARD_TEST_START))
    except ValueError:
        logger.warning(f"Invalid FORWARD_TEST_START {settings.FORWARD_TEST_START!r}; using all signals.")
        return datetime(1970, 1, 1)


def trade_metrics(rs: List[float]) -> Dict[str, Any]:
    """Metrics of closed trades in chronological order (R multiples)."""
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    equity = peak = max_dd = 0.0
    streak = max_streak = 0
    for r in rs:
        equity += r
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
        if r < 0:
            streak += 1
            max_streak = max(max_streak, streak)
        elif r > 0:
            streak = 0
    n = len(rs)
    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": n - len(wins) - len(losses),
        "win_rate_pct": round(len(wins) / n * 100.0, 1) if n else 0.0,
        # None when there is no loss yet (JSON has no infinity); shown as "∞" when there are wins
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "net_r": round(sum(rs), 2),
        "avg_r": round(sum(rs) / n, 3) if n else 0.0,
        "max_drawdown_r": round(max_dd, 2),
        "current_drawdown_r": round(peak - equity, 2),
        "loss_streak": streak,
        "max_loss_streak": max_streak,
    }


def verdict(m: Dict[str, Any], base: Optional[Dict[str, float]]) -> Dict[str, Any]:
    n = m["trades"]
    reasons: List[str] = []
    status = "ON_TRACK"
    pf = m["profit_factor"]

    def raise_to(new: str, why: str):
        nonlocal status
        reasons.append(why)
        if STATUS_RANK[new] > STATUS_RANK[status]:
            status = new

    if base:
        dd_limit = max(2.0 * base["max_drawdown_r"], 6.0)
        if m["max_drawdown_r"] >= dd_limit:
            raise_to("STOP", f"Drawdown {m['max_drawdown_r']}R >= batas {dd_limit:g}R (2x backtest)")
        elif m["current_drawdown_r"] >= 0.75 * dd_limit:
            raise_to("WATCH", f"Drawdown berjalan {m['current_drawdown_r']}R mendekati batas {dd_limit:g}R")
        p = base["win_rate_pct"] / 100.0
        if n >= 20 and 0 < p < 1:
            floor = p - 2 * math.sqrt(p * (1 - p) / n)
            if m["win_rate_pct"] / 100.0 < floor:
                raise_to("WATCH", f"Win rate {m['win_rate_pct']}% di bawah batas wajar {floor * 100:.0f}% (backtest {base['win_rate_pct']}%)")
    if m["loss_streak"] >= 6:
        raise_to("WATCH", f"{m['loss_streak']} loss beruntun")
    if n >= 40 and pf is not None and pf < 1:
        raise_to("STOP", f"PF {pf} < 1 setelah {n} trade")
    elif n >= 20 and pf is not None and pf < 1:
        raise_to("WATCH", f"PF {pf} < 1 setelah {n} trade")

    if n < MIN_TRADES and status == "ON_TRACK":
        status = "COLLECTING"
        reasons.append(f"Baru {n}/{MIN_TRADES} trade, belum cukup untuk dinilai")
    expected = round(base["avg_r"] * n, 2) if base else None
    return {"status": status, "reasons": reasons, "expected_net_r": expected}


def compute_forward_stats(db: Session, since: Optional[datetime] = None) -> Dict[str, Any]:
    since = since or forward_start()
    rows = (
        db.query(Signal, StrategySetup.strategy_name, SignalEvaluation)
        .join(StrategySetup, Signal.setup_id == StrategySetup.setup_id)
        .outerjoin(SignalEvaluation, SignalEvaluation.signal_id == Signal.signal_id)
        .filter(Signal.published_at >= since)
        .order_by(Signal.closed_at.asc().nullslast(), Signal.published_at.asc())
        .all()
    )
    per: Dict[str, Dict[str, Any]] = {}
    for sig, name, ev in rows:
        d = per.setdefault(name, {"published": 0, "open": 0, "pending": 0, "missed": 0, "rs": []})
        d["published"] += 1
        if sig.status == "MONITORING":
            d["open"] += 1
        elif sig.status in ("PUBLISHED", "WAITING_FOR_ENTRY"):
            d["pending"] += 1
        elif sig.status == "EXPIRED":
            d["missed"] += 1
        elif ev is not None and ev.trade_outcome in CLOSED_OUTCOMES and ev.r_multiple is not None:
            d["rs"].append(float(ev.r_multiple))

    enabled = set(n.strip() for n in str(settings.ENABLED_STRATEGIES).split(",")) if \
        str(settings.ENABLED_STRATEGIES).strip().lower() != "all" else set(BACKTEST_BASELINE)
    names = sorted(set(per) | {n for n in BACKTEST_BASELINE if n in enabled})
    strategies = []
    all_rs: List[float] = []
    for name in names:
        d = per.get(name, {"published": 0, "open": 0, "pending": 0, "missed": 0, "rs": []})
        m = trade_metrics(d["rs"])
        base = BACKTEST_BASELINE.get(name)
        all_rs.extend(d["rs"])
        filled = m["trades"] + d["open"]
        strategies.append({
            "strategy": name,
            "enabled": name in enabled,
            "published": d["published"],
            "pending": d["pending"],
            "open": d["open"],
            "missed": d["missed"],
            "fill_rate_pct": round(filled / (filled + d["missed"]) * 100.0, 1) if (filled + d["missed"]) else None,
            "live": m,
            "backtest": base,
            **verdict(m, base),
        })

    days = max((datetime.utcnow() - since).total_seconds() / 86400.0, 0.0)
    return {
        "since_utc": since.isoformat(),
        "days": round(days, 1),
        "total": trade_metrics(all_rs),
        "strategies": strategies,
    }


def _fmt_pf(m: Dict[str, Any]) -> str:
    pf = m["profit_factor"]
    if pf is None:
        return "∞" if m["wins"] else "-"
    return f"{pf:.2f}"


STATUS_ICON = {"COLLECTING": "⏳", "ON_TRACK": "✅", "WATCH": "⚠️", "STOP": "🛑"}


def format_summary(stats: Dict[str, Any], title: str = "Ringkasan Forward Test") -> str:
    lines = [f"📊 <b>{title}</b>", f"Sejak {stats['since_utc'][:10]} ({stats['days']:g} hari)"]
    for s in stats["strategies"]:
        if not s["enabled"] and not s["published"]:
            continue
        m, b = s["live"], s["backtest"] or {}
        lines.append("")
        lines.append(f"{STATUS_ICON[s['status']]} <b>{s['strategy']}</b> — {s['status']}")
        lines.append(f"Live: {m['trades']} trade | WR {m['win_rate_pct']}% | PF {_fmt_pf(m)} | "
                     f"{m['net_r']:+.2f}R | DD {m['max_drawdown_r']}R")
        if b:
            exp = s["expected_net_r"]
            lines.append(f"Backtest: WR {b['win_rate_pct']}% | PF {b['profit_factor']} | "
                         f"harapan {exp:+.2f}R untuk {m['trades']} trade")
        extra = f"Open {s['open']} | Pending {s['pending']} | Tidak terisi {s['missed']}"
        lines.append(extra)
        for r in s["reasons"]:
            lines.append(f"• {r}")
    return "\n".join(lines)


def format_status_alert(s: Dict[str, Any], previous: Optional[str]) -> str:
    m = s["live"]
    action = ("Hentikan sementara strategi ini dan uji ulang sebelum lanjut."
              if s["status"] == "STOP" else "Tinjau setup terakhir; pertimbangkan lot lebih kecil.")
    reasons = "\n".join(f"• {r}" for r in s["reasons"])
    return (f"{STATUS_ICON[s['status']]} <b>Forward Test: {s['strategy']} → {s['status']}</b>"
            f"{f' (sebelumnya {previous})' if previous else ''}\n"
            f"Live: {m['trades']} trade | WR {m['win_rate_pct']}% | PF {_fmt_pf(m)} | "
            f"{m['net_r']:+.2f}R | DD {m['max_drawdown_r']}R\n{reasons}\n\n{action}")


class ForwardMonitor:
    """Runs from the monitoring loop: status-change alerts and a daily summary
    on Telegram. Sent notifications are recorded in `notifications` (channel
    FORWARD_STATUS / FORWARD_DAILY) so a restart does not resend them."""

    CHECK_EVERY_SEC = 300

    def __init__(self, notifier):
        self.notifier = notifier
        self._last_check: Optional[datetime] = None

    def check(self, db: Session, now: Optional[datetime] = None, force: bool = False) -> List[str]:
        now = now or datetime.utcnow()
        if not force and self._last_check and (now - self._last_check).total_seconds() < self.CHECK_EVERY_SEC:
            return []
        self._last_check = now
        sent: List[str] = []
        stats = compute_forward_stats(db)

        for s in stats["strategies"]:
            if not s["enabled"]:
                continue
            previous = self._last_status(db, s["strategy"])
            if previous is not None and STATUS_RANK[s["status"]] == STATUS_RANK[previous]:
                continue
            if previous is None and STATUS_RANK[s["status"]] == 0:
                self._log(db, "FORWARD_STATUS", {"strategy": s["strategy"], "status": s["status"]}, now)
                continue
            if STATUS_RANK[s["status"]] > STATUS_RANK.get(previous or "ON_TRACK", 0):
                text = format_status_alert(s, previous)
            else:
                text = (f"✅ <b>Forward Test: {s['strategy']} kembali {s['status']}</b> "
                        f"(sebelumnya {previous}).")
            self.notifier.send_message_sync(text)
            self._log(db, "FORWARD_STATUS", {"strategy": s["strategy"], "status": s["status"]}, now)
            sent.append(f"STATUS:{s['strategy']}:{s['status']}")

        hour = int(settings.FORWARD_SUMMARY_HOUR_UTC)
        today = now.date().isoformat()
        if settings.FORWARD_DAILY_SUMMARY and now.weekday() < 5 and now.hour >= hour \
                and not self._sent_daily(db, today):
            self.notifier.send_message_sync(format_summary(stats, title=f"Ringkasan Harian Forward Test {today}"))
            self._log(db, "FORWARD_DAILY", {"date": today}, now)
            sent.append("DAILY")
        return sent

    @staticmethod
    def _recent(db: Session, channel: str, limit: int = 200):
        from database.models import NotificationLog
        return (db.query(NotificationLog).filter(NotificationLog.channel == channel)
                .order_by(NotificationLog.id.desc()).limit(limit).all())

    def _last_status(self, db: Session, strategy: str) -> Optional[str]:
        for row in self._recent(db, "FORWARD_STATUS"):
            if (row.payload or {}).get("strategy") == strategy:
                return row.payload.get("status")
        return None

    def _sent_daily(self, db: Session, day: str) -> bool:
        return any((row.payload or {}).get("date") == day for row in self._recent(db, "FORWARD_DAILY", 10))

    @staticmethod
    def _log(db: Session, channel: str, payload: Dict[str, Any], now: datetime) -> None:
        from database.models import NotificationLog
        try:
            db.add(NotificationLog(channel=channel, delivery_status="SENT", payload=payload, sent_at=now))
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning(f"Could not record forward notification: {e}")
