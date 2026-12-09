"""Live vs backtest parity check.

Replays a recent window of MT5 history through the same backtest pipeline that
produced the baseline (same strategies, gates and live exit rules) and matches
its orders with the signals the live app actually published.

Matching: same strategy and setup fingerprint (the fingerprint is built from the
setup's bar time and level, so it is identical in both paths); otherwise same
strategy and direction within MATCH_WINDOW_MIN.

Unmatched backtest orders inside a recorded downtime gap are explained
(APP_DOWN) or, before uptime tracking began, NOT_TRACKED. Everything else
unmatched counts against parity:

    parity % = matched / (matched + live_only + unexplained backtest_only)

High parity means the live engine runs the strategy that was validated, so the
backtest statistics are a fair yardstick for the forward test.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from config.settings import settings
from database.models import Signal, StrategySetup, UptimeSegment
from services.journal import initial_stop

logger = logging.getLogger(__name__)

MATCH_WINDOW_MIN = 15
LIVE_OUTCOME = {"TP_HIT": "TP_HIT", "SL_HIT": "SL_HIT", "BREAKEVEN": "BREAKEVEN", "EXPIRED": "NOT_FILLED",
                "MONITORING": "OPEN", "WAITING_FOR_ENTRY": "PENDING", "PUBLISHED": "PENDING"}
WIN = {"TP_HIT", "TP3_HIT"}


def _aware(t) -> Optional[datetime]:
    if t is None:
        return None
    if hasattr(t, "to_pydatetime"):
        t = t.to_pydatetime()
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _bt_outcome(trade: Optional[Dict[str, Any]]) -> str:
    if trade is None:
        return "NOT_FILLED"
    out = trade.get("outcome") or "OPEN"
    return "TP_HIT" if out in WIN else out


def _live_rows(db: Session, since: datetime, until: datetime, strategies: List[str]) -> List[Dict[str, Any]]:
    q = (db.query(Signal, StrategySetup)
         .join(StrategySetup, Signal.setup_id == StrategySetup.setup_id)
         .filter(Signal.published_at >= since.astimezone(timezone.utc).replace(tzinfo=None),
                 Signal.published_at < until.astimezone(timezone.utc).replace(tzinfo=None)))
    if strategies:
        q = q.filter(StrategySetup.strategy_name.in_(strategies))
    rows = []
    for sig, st in q.order_by(Signal.published_at.asc()).all():
        ev = sig.evaluation
        rows.append({
            "signal_id": str(sig.signal_id),
            "strategy": st.strategy_name,
            "fingerprint": st.fingerprint,
            "direction": sig.side,
            "entry_type": sig.entry_type,
            "time": _aware(sig.published_at),
            "entry": float(sig.entry_price),
            "sl": initial_stop(db, sig),
            "tp1": float(sig.take_profit),
            "outcome": LIVE_OUTCOME.get(sig.status, sig.status),
            "r": float(ev.r_multiple) if ev is not None and ev.r_multiple is not None
            and ev.trade_outcome in ("TP_HIT", "SL_HIT", "BREAKEVEN") else None,
        })
    return rows


def compare(live: List[Dict[str, Any]], orders: List[Dict[str, Any]], trades: List[Dict[str, Any]],
            gaps: List[Dict[str, Any]], tracking_since: Optional[datetime]) -> Dict[str, Any]:
    """Match live signals with backtest orders. Pure function (tested offline)."""
    trade_by_fp = {(t.get("strategy"), t.get("fingerprint")): t for t in trades if t.get("fingerprint")}
    bt = [dict(o, time=_aware(o["signal_time"])) for o in orders]
    used_live, used_bt = set(), set()
    pairs = []

    def pair(li, bi):
        used_live.add(li)
        used_bt.add(bi)
        pairs.append((live[li], bt[bi]))

    by_fp = {(o["strategy"], o.get("fingerprint")): k for k, o in enumerate(bt) if o.get("fingerprint")}
    for li, l in enumerate(live):
        bi = by_fp.get((l["strategy"], l["fingerprint"]))
        if bi is not None and bi not in used_bt:
            pair(li, bi)
    for li, l in enumerate(live):
        if li in used_live:
            continue
        best, best_dt = None, None
        for bi, o in enumerate(bt):
            if bi in used_bt or o["strategy"] != l["strategy"] or o["direction"] != l["direction"]:
                continue
            dt = abs((o["time"] - l["time"]).total_seconds()) / 60.0
            if dt <= MATCH_WINDOW_MIN and (best_dt is None or dt < best_dt):
                best, best_dt = bi, dt
        if best is not None:
            pair(li, best)

    matched = []
    for l, o in pairs:
        t = trade_by_fp.get((o["strategy"], o.get("fingerprint")))
        bt_out = _bt_outcome(t)
        matched.append({
            "strategy": l["strategy"],
            "direction": l["direction"],
            "live_time": l["time"].isoformat(),
            "bt_time": o["time"].isoformat(),
            "delay_sec": round((l["time"] - o["time"]).total_seconds()),
            "same_fingerprint": l["fingerprint"] == o.get("fingerprint"),
            "same_entry_type": l["entry_type"] == o["entry_type"],
            "entry_diff": round(l["entry"] - o["entry"], 2),
            "sl_diff": round(l["sl"] - o["sl"], 2) if l["sl"] is not None else None,
            "tp_diff": round(l["tp1"] - o["tp1"], 2),
            "live_outcome": l["outcome"],
            "bt_outcome": bt_out,
            "live_r": l["r"],
            "bt_r": round(t["r_achieved"], 2) if t is not None and t.get("r_achieved") is not None else None,
            "outcome_agrees": l["outcome"] == bt_out,
        })

    def explain(t: datetime) -> str:
        if tracking_since is None or t < tracking_since:
            return "NOT_TRACKED"
        for g in gaps:
            a = _aware(datetime.fromisoformat(g["from_utc"]))
            b = _aware(datetime.fromisoformat(g["to_utc"])) if g.get("to_utc") else None
            if a <= t and (b is None or t <= b + timedelta(minutes=5)):
                return "APP_DOWN"
        return "UNEXPLAINED"

    bt_only = [{"strategy": o["strategy"], "direction": o["direction"], "time": o["time"].isoformat(),
                "entry_type": o["entry_type"], "entry": o["entry"], "fingerprint": o.get("fingerprint"),
                "bt_outcome": _bt_outcome(trade_by_fp.get((o["strategy"], o.get("fingerprint")))),
                "reason": explain(o["time"])}
               for k, o in enumerate(bt) if k not in used_bt]
    live_only = [{"strategy": l["strategy"], "direction": l["direction"], "time": l["time"].isoformat(),
                  "entry_type": l["entry_type"], "entry": l["entry"], "fingerprint": l["fingerprint"],
                  "live_outcome": l["outcome"]}
                 for k, l in enumerate(live) if k not in used_live]

    unexplained = sum(1 for o in bt_only if o["reason"] == "UNEXPLAINED")
    denom = len(matched) + len(live_only) + unexplained
    closed_both = [m for m in matched if m["live_outcome"] in ("TP_HIT", "SL_HIT", "BREAKEVEN", "NOT_FILLED")
                   and m["bt_outcome"] in ("TP_HIT", "SL_HIT", "BREAKEVEN", "NOT_FILLED")]
    entry_diffs = [abs(m["entry_diff"]) for m in matched]
    return {
        "summary": {
            "live_signals": len(live),
            "backtest_orders": len(bt),
            "matched": len(matched),
            "live_only": len(live_only),
            "backtest_only": len(bt_only),
            "backtest_only_app_down": sum(1 for o in bt_only if o["reason"] == "APP_DOWN"),
            "backtest_only_not_tracked": sum(1 for o in bt_only if o["reason"] == "NOT_TRACKED"),
            "backtest_only_unexplained": unexplained,
            "parity_pct": round(100.0 * len(matched) / denom, 1) if denom else None,
            "avg_abs_entry_diff": round(sum(entry_diffs) / len(entry_diffs), 2) if entry_diffs else None,
            "outcome_agreement_pct": round(100.0 * sum(m["outcome_agrees"] for m in closed_both) / len(closed_both), 1)
            if closed_both else None,
            "outcomes_compared": len(closed_both),
        },
        "matched": matched,
        "live_only": live_only,
        "backtest_only": bt_only,
    }


def run_reconciliation(db: Session, mt5_client, days: int = 7, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Replay the last `days` and compare with live signals (needs MT5)."""
    from engine.backtest_data import load_mt5_history, utc_converter
    from engine.backtest_engine import LIVE_POLICY, HistoricalBacktestEngine
    from engine.strategies.registry import build_strategies
    from services.health_monitor import uptime_report

    now = now or datetime.now(timezone.utc)
    days = max(1, min(int(days), 14))
    since = now - timedelta(days=days)
    # Signals of the last 30 minutes may still be settling on either side
    until = now - timedelta(minutes=30)

    sym = mt5_client.find_gold_symbol(settings.MT5_SYMBOL)
    if not sym:
        raise RuntimeError("MT5 gold symbol unavailable")
    dfs, meta = load_mt5_history(mt5_client, sym, days + 1)
    if "M5" not in dfs or meta.get("start_time") is None:
        raise RuntimeError("Insufficient M5 history")

    strategies = build_strategies()
    names = [s.name for s in strategies]
    eng = HistoricalBacktestEngine(strategies)
    sig = eng.generate_signals(dfs, to_utc=utc_converter(meta["broker_time_model"]), start_time=meta["start_time"])
    rep = eng.simulate(sig, LIVE_POLICY, risk_per_trade_pct=float(settings.RISK_PER_TRADE_PERCENT))
    orders = [o for o in sig["orders"] if since <= _aware(o["signal_time"]) < until]
    trades = rep.get("recent_trades") or []

    up = uptime_report(db, since, now=now, min_gap_minutes=1)
    first_seg = db.query(UptimeSegment).order_by(UptimeSegment.first_ok_at.asc()).first()
    tracking = _aware(first_seg.first_ok_at) if first_seg is not None else None

    out = compare(_live_rows(db, since, until, names), orders, trades, up.get("gaps", []), tracking)
    out["window"] = {"since_utc": since.isoformat(), "until_utc": until.isoformat(), "days": days,
                     "strategies": names, "broker_time_model": meta["broker_time_model"],
                     "exit_policy": "live (BE +1.2R, trailing +3R/+4.5R)"}
    out["uptime"] = {k: up.get(k) for k in ("uptime_pct", "downtime_minutes", "tracking_since_utc")}
    return out


def format_reconciliation(rep: Dict[str, Any]) -> str:
    s = rep["summary"]
    w = rep.get("window", {})
    parity = "-" if s["parity_pct"] is None else f"{s['parity_pct']}%"
    agree = "-" if s["outcome_agreement_pct"] is None else f"{s['outcome_agreement_pct']}% dari {s['outcomes_compared']}"
    lines = [
        f"🔍 <b>Cek Live vs Backtest ({w.get('days', '?')} hari)</b>",
        f"Strategi: {', '.join(w.get('strategies', []))}",
        f"Sinyal live: {s['live_signals']} · order backtest: {s['backtest_orders']} · cocok: {s['matched']}",
        f"<b>Kesesuaian: {parity}</b> · hasil sama: {agree}",
    ]
    if s["avg_abs_entry_diff"] is not None:
        lines.append(f"Selisih entry rata-rata: ${s['avg_abs_entry_diff']}")
    if s["live_only"]:
        lines.append(f"⚠️ Hanya di live: {s['live_only']}")
    if s["backtest_only_unexplained"]:
        lines.append(f"⚠️ Hanya di backtest (tanpa penjelasan): {s['backtest_only_unexplained']}")
    if s["backtest_only_app_down"]:
        lines.append(f"⏸️ Terlewat karena aplikasi mati: {s['backtest_only_app_down']}")
    if s["backtest_only_not_tracked"]:
        lines.append(f"ℹ️ Sebelum pelacakan uptime: {s['backtest_only_not_tracked']}")
    if s["parity_pct"] is not None and s["parity_pct"] < 80:
        lines.append("Kesesuaian di bawah 80%: cek perbedaan sebelum memakai angka backtest sebagai patokan.")
    return "\n".join(lines)


class ReconciliationScheduler:
    """Weekly run on Saturday (market closed), recorded in `notifications`
    (channel RECONCILE_WEEKLY) so it runs once per ISO week."""

    RUN_WEEKDAY = 5  # Saturday
    RUN_HOUR_UTC = 2

    def __init__(self, notifier):
        self.notifier = notifier
        self._last_check: Optional[datetime] = None

    def due(self, db: Session, now: Optional[datetime] = None) -> Optional[str]:
        now = now or datetime.now(timezone.utc)
        if self._last_check and (now - self._last_check).total_seconds() < 600:
            return None
        self._last_check = now
        if now.weekday() != self.RUN_WEEKDAY or now.hour < self.RUN_HOUR_UTC:
            return None
        week = "%d-W%02d" % now.isocalendar()[:2]
        from database.models import NotificationLog
        rows = (db.query(NotificationLog).filter(NotificationLog.channel == "RECONCILE_WEEKLY")
                .order_by(NotificationLog.id.desc()).limit(10).all())
        if any((r.payload or {}).get("week") == week for r in rows):
            return None
        return week

    def record(self, db: Session, week: str, rep: Optional[Dict[str, Any]], error: Optional[str] = None):
        from database.models import NotificationLog
        payload = {"week": week, "summary": (rep or {}).get("summary"), "error": error}
        db.add(NotificationLog(channel="RECONCILE_WEEKLY", delivery_status="SENT" if not error else "FAILED",
                               payload=payload, sent_at=datetime.utcnow()))
        db.commit()
