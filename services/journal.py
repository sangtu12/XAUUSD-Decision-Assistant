"""Trade journal: every published signal with its reasoning, lifecycle and
excursions, for reviewing signal quality beyond the R total.

MFE / MAE (in R of the initial risk) come from the persisted M5 bars between
the fill and the close (bar resolution, so the fill bar counts whole). MFE also
takes the tracker's live tick maximum (`max_r_multiple`) when that is higher.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from engine.session_filter import MarketSessionFilter
from database.models import MarketBar, Signal, SignalEvent, SignalRevision, StrategySetup

FILL_EVENTS = ("FILLED_SIMULATED", "FILLED_MARKET")
CLOSED_OUTCOMES = ("TP_HIT", "SL_HIT", "BREAKEVEN")


def _f(v) -> Optional[float]:
    return float(v) if v is not None else None


def initial_stop(db: Session, sig: Signal) -> float:
    """The stop at publication (stop_loss moves with breakeven/trailing)."""
    first = (db.query(SignalRevision)
             .filter(SignalRevision.signal_id == sig.signal_id, SignalRevision.old_sl.isnot(None))
             .order_by(SignalRevision.revision_id.asc()).first())
    return float(first.old_sl if first else sig.stop_loss)


def excursions(bars: List[MarketBar], side: str, entry: float, risk: float):
    """(MFE_R, MAE_R) over the given bars. MAE is <= 0."""
    if not bars or risk <= 0:
        return None, None
    hi = max(float(b.high) for b in bars)
    lo = min(float(b.low) for b in bars)
    if side == "BUY":
        fav, adv = hi - entry, lo - entry
    else:
        fav, adv = entry - lo, entry - hi
    return round(max(fav, 0.0) / risk, 2), round(min(adv, 0.0) / risk, 2)


def _bars(db: Session, start: datetime, end: datetime) -> List[MarketBar]:
    # a bar stamped at its open covers [t, t+5m): include the bar the fill happened in
    return (db.query(MarketBar)
            .filter(MarketBar.timeframe == "M5",
                    MarketBar.timestamp_utc >= start - timedelta(minutes=5),
                    MarketBar.timestamp_utc < end)
            .order_by(MarketBar.timestamp_utc.asc()).all())


def build_entry(db: Session, sig: Signal, strategy: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.utcnow()
    snap = sig.snapshot.snapshot_data if sig.snapshot else {}
    setup = snap.get("setup") or {}
    events = sorted(sig.events, key=lambda e: (e.timestamp_utc, e.event_id))
    fill = next((e for e in events if e.event_type in FILL_EVENTS), None)

    entry = float(sig.entry_price)
    sl0 = initial_stop(db, sig)
    risk = abs(entry - sl0)
    ev = sig.evaluation
    r = _f(ev.r_multiple) if ev is not None and ev.trade_outcome in CLOSED_OUTCOMES else None

    mfe = mae = None
    if fill is not None:
        end = sig.closed_at or now
        mfe, mae = excursions(_bars(db, fill.timestamp_utc, end), sig.side, entry, risk)
        live_max = _f(sig.max_r_multiple)
        if live_max is not None and (mfe is None or live_max > mfe):
            mfe = round(live_max, 2)

    duration = None
    if fill is not None:
        duration = round(((sig.closed_at or now) - fill.timestamp_utc).total_seconds() / 60.0)

    return {
        "signal_id": str(sig.signal_id),
        "strategy": strategy,
        "side": sig.side,
        "entry_type": sig.entry_type,
        "status": sig.status,
        "outcome": ev.trade_outcome if ev is not None else None,
        "validity": ev.setup_validity if ev is not None else None,
        "notes": ev.notes if ev is not None else None,
        "r_multiple": r,
        "published_at": sig.published_at.isoformat() if sig.published_at else None,
        "filled_at": fill.timestamp_utc.isoformat() if fill is not None else None,
        "closed_at": sig.closed_at.isoformat() if sig.closed_at else None,
        "duration_min": duration,
        "entry_price": entry,
        "initial_stop": sl0,
        "final_stop": float(sig.stop_loss),
        "take_profit": _f(sig.take_profit),
        "take_profit_2": _f(sig.take_profit_2),
        "take_profit_3": _f(sig.take_profit_3),
        "risk_usd": round(risk, 2),
        "risk_reward": _f(sig.risk_reward),
        "mfe_r": mfe,
        "mae_r": mae,
        "rationale": setup.get("rationale"),
        "confluence_score": setup.get("confluence_score"),
        "meta": setup.get("meta") or {},
        "session": MarketSessionFilter.get_session(sig.published_at.replace(tzinfo=timezone.utc))[0]
        if sig.published_at else None,
        "regime": (snap.get("regime") or {}).get("trend_regime"),
        "volatility": (snap.get("regime") or {}).get("volatility_regime"),
        "events": [{"type": e.event_type, "time": e.timestamp_utc.isoformat(),
                    "price": _f(e.price_at_event)} for e in events],
    }


def summarize(entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    closed = [e for e in entries if e["r_multiple"] is not None]
    wins = [e for e in closed if e["r_multiple"] > 0]
    losses = [e for e in closed if e["r_multiple"] < 0]

    def avg(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 2) if xs else None

    return {
        "signals": len(entries),
        "closed": len(closed),
        "open": sum(1 for e in entries if e["status"] == "MONITORING"),
        "missed": sum(1 for e in entries if e["status"] == "EXPIRED"),
        "win_rate": round(100.0 * len(wins) / len(closed), 1) if closed else None,
        "net_r": round(sum(e["r_multiple"] for e in closed), 2),
        "avg_mae_winners": avg(e["mae_r"] for e in wins),
        "avg_mfe_losers": avg(e["mfe_r"] for e in losses),
        # losers that were at least +1R in profit first: exit management candidates
        "losers_after_1r": sum(1 for e in losses if (e["mfe_r"] or 0) >= 1.0),
        "avg_duration_min": avg(e["duration_min"] for e in closed),
    }


def build_journal(db: Session, limit: int = 100, strategy: Optional[str] = None,
                  since: Optional[datetime] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    q = (db.query(Signal, StrategySetup.strategy_name)
         .join(StrategySetup, Signal.setup_id == StrategySetup.setup_id))
    if strategy:
        q = q.filter(StrategySetup.strategy_name == strategy)
    if since:
        q = q.filter(Signal.published_at >= since)
    rows = q.order_by(Signal.published_at.desc()).limit(limit).all()
    entries = [build_entry(db, sig, name, now) for sig, name in rows]
    return {"summary": summarize(entries), "entries": entries}
