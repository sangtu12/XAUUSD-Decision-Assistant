import logging
import asyncio
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from fastapi import FastAPI, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import desc

from config.settings import settings
from database.connection import get_db, init_db
from database.models import Signal, SignalSnapshot, SignalEvent, SignalEvaluation, MarketBar
from engine.monitoring_loop import MonitoringEngine
from engine.backtest_engine import HistoricalBacktestEngine
from engine.backtest_data import load_mt5_history, utc_converter
from engine.strategies.registry import build_strategies, parse_names

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("api")

app = FastAPI(
    title="XAUUSD Trading Decision Assistant API",
    version="0.3",
    description="Backend API and Realtime Stream for XAUUSD Decision Support System"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
import os

# Mount static files and root dashboard
static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

@app.get("/")
def serve_dashboard():
    index_path = os.path.join(static_dir, "index.html")
    if os.path.exists(index_path):
        return FileResponse(index_path)
    return {"message": "XAUUSD Trading Decision Assistant API Active. Access /docs for Swagger."}

# Shared Monitoring Engine
monitoring_engine = MonitoringEngine()

# WebSocket Connection Manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: Dict[str, Any]):
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                self.disconnect(connection)

manager = ConnectionManager()

@app.on_event("startup")
async def on_startup():
    init_db()
    logger.info("Database initialized.")
    # Launch continuous background monitoring loop (5-sec interval)
    asyncio.create_task(monitoring_engine.start(poll_interval_sec=5))

@app.on_event("shutdown")
def on_shutdown():
    monitoring_engine.stop()

LOOP_STALL_SEC = 120


@app.get("/api/health")
def health_check():
    """Liveness for the watchdog: 503 when the monitoring loop has not finished
    a cycle for LOOP_STALL_SEC (hung or crashed loop)."""
    h = monitoring_engine.health.status()
    stalled = h["loop_age_sec"] > LOOP_STALL_SEC
    body = {
        "status": "stalled" if stalled else "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "mt5_initialized": monitoring_engine.mt5.initialized,
        "monitoring": h,
    }
    if stalled:
        return JSONResponse(status_code=503, content=body)
    return body


@app.get("/api/reconcile")
def get_reconciliation(days: int = 7, notify: bool = False, db: Session = Depends(get_db)):
    """Replay the last `days` (max 14) through the backtest and match its orders
    with the signals live actually published."""
    from services.reconciliation import format_reconciliation, run_reconciliation
    mt5 = monitoring_engine.mt5
    if not mt5.initialized:
        mt5.connect()
    try:
        rep = run_reconciliation(db, mt5, days=days)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    if notify:
        monitoring_engine.notifier.send_message_sync(format_reconciliation(rep))
    return rep


@app.get("/api/system/uptime")
def get_uptime(db: Session = Depends(get_db)):
    """Monitoring uptime during market hours since the forward test start."""
    from services.forward_tracker import forward_start
    from services.health_monitor import uptime_report
    rep = uptime_report(db, forward_start())
    rep["current"] = monitoring_engine.health.status()
    return rep

@app.get("/api/market/overview")
async def get_market_overview():
    if monitoring_engine.latest_state:
        return monitoring_engine.latest_state
    return await monitoring_engine.run_single_iteration()

@app.get("/api/market/candles")
def get_candles(timeframe: str = "M5", count: int = 100, db: Session = Depends(get_db)):
    bars = db.query(MarketBar).filter(
        MarketBar.timeframe == timeframe.upper()
    ).order_by(MarketBar.timestamp_utc.desc()).limit(count).all()
    bars.reverse()
    
    return [
        {
            "time": int(b.timestamp_utc.replace(tzinfo=timezone.utc).timestamp()),
            "open": float(b.open),
            "high": float(b.high),
            "low": float(b.low),
            "close": float(b.close),
            "volume": b.tick_volume,
            "is_complete": b.is_complete
        }
        for b in bars
    ]

@app.get("/api/signals/active")
def get_active_signals(db: Session = Depends(get_db)):
    signals = db.query(Signal).filter(
        Signal.status.in_(["PUBLISHED", "WAITING_FOR_ENTRY", "MONITORING"])
    ).order_by(desc(Signal.published_at)).all()

    return [
        {
            "signal_id": str(s.signal_id),
            "entry_type": s.entry_type,
            "side": s.side,
            "reference_price": float(s.reference_price),
            "entry_price": float(s.entry_price),
            "stop_loss": float(s.stop_loss),
            "take_profit": float(s.take_profit),
            "take_profit_2": float(s.take_profit_2) if s.take_profit_2 is not None else None,
            "take_profit_3": float(s.take_profit_3) if s.take_profit_3 is not None else None,
            "risk_reward": float(s.risk_reward),
            "is_breakeven_set": s.is_breakeven_set,
            "max_r_multiple": float(s.max_r_multiple) if s.max_r_multiple is not None else 0.0,
            "status": s.status,
            "published_at": s.published_at.isoformat() if s.published_at else None
        }
        for s in signals
    ]

@app.get("/api/signals/history")
def get_signal_history(limit: int = 50, db: Session = Depends(get_db)):
    signals = db.query(Signal).order_by(desc(Signal.published_at)).limit(limit).all()
    res = []
    for s in signals:
        eval_data = None
        if s.evaluation:
            eval_data = {
                "setup_validity": s.evaluation.setup_validity,
                "trade_outcome": s.evaluation.trade_outcome,
                "r_multiple": float(s.evaluation.r_multiple) if s.evaluation.r_multiple is not None else None,
                "notes": s.evaluation.notes,
                "evaluated_at": s.evaluation.evaluated_at.isoformat() if s.evaluation.evaluated_at else None
            }
        res.append({
            "signal_id": str(s.signal_id),
            "entry_type": s.entry_type,
            "side": s.side,
            "entry_price": float(s.entry_price),
            "stop_loss": float(s.stop_loss),
            "take_profit": float(s.take_profit),
            "take_profit_2": float(s.take_profit_2) if s.take_profit_2 is not None else None,
            "take_profit_3": float(s.take_profit_3) if s.take_profit_3 is not None else None,
            "risk_reward": float(s.risk_reward),
            "is_breakeven_set": s.is_breakeven_set,
            "max_r_multiple": float(s.max_r_multiple) if s.max_r_multiple is not None else 0.0,
            "status": s.status,
            "published_at": s.published_at.isoformat() if s.published_at else None,
            "closed_at": s.closed_at.isoformat() if s.closed_at else None,
            "evaluation": eval_data
        })
    return res

@app.get("/api/journal")
def get_journal(limit: int = 100, strategy: Optional[str] = None, forward_only: bool = False,
                db: Session = Depends(get_db)):
    """Trade journal: reasoning, lifecycle, MFE/MAE per signal plus a summary."""
    from services.forward_tracker import forward_start
    from services.journal import build_journal
    since = forward_start() if forward_only else None
    return build_journal(db, limit=max(1, min(limit, 500)), strategy=strategy or None, since=since)


@app.get("/api/forward/stats")
def forward_stats(db: Session = Depends(get_db)):
    """Live (forward test) results per strategy vs the 90-day backtest baseline."""
    from services.forward_tracker import compute_forward_stats
    return compute_forward_stats(db)

@app.post("/api/forward/summary")
def send_forward_summary(db: Session = Depends(get_db)):
    """Send the forward test summary to Telegram now."""
    from services.forward_tracker import compute_forward_stats, format_summary
    text = format_summary(compute_forward_stats(db))
    delivered = monitoring_engine.notifier.send_message_sync(text)
    return {"delivered": delivered}

@app.get("/api/strategies")
def list_strategies():
    """All known strategies and whether the live loop runs them (ENABLED_STRATEGIES)."""
    from engine.strategies.registry import STRATEGY_FACTORIES, STRATEGY_INFO
    enabled = {s.name for s in monitoring_engine.strategies}
    return [{"name": n, "label": STRATEGY_INFO[n][0], "description": STRATEGY_INFO[n][1], "enabled": n in enabled}
            for n in STRATEGY_FACTORIES]

@app.get("/api/news/upcoming")
def upcoming_news(hours: int = 72):
    """High-impact USD events from now (incl. ones still inside the post-event
    blackout) to `hours` ahead, plus whether trading is blocked right now."""
    from collector.news_filter import NewsFilter
    NewsFilter.refresh()
    blocked, reason = NewsFilter.is_news_blackout()
    return {
        "blackout_active": blocked,
        "reason": reason,
        "window_minutes": {"before": settings.NEWS_BLACKOUT_BEFORE_MIN, "after": settings.NEWS_BLACKOUT_AFTER_MIN},
        "feed_ok": NewsFilter.week_covered(),
        "last_feed_sync_utc": NewsFilter._last_success_utc.isoformat() if NewsFilter._last_success_utc else None,
        "events": [{"time_utc": t.strftime("%Y-%m-%dT%H:%M:00Z"), "title": title}
                   for t, title in NewsFilter.upcoming(hours=max(1, min(hours, 168)))],
    }

@app.get("/api/backtest/run")
def run_backtest_endpoint(
    days: int = 7,
    bars_count: Optional[int] = None,
    session_gate: bool = True,
    news_gate: bool = True,
    slippage_usd: float = 0.10,
    initial_balance_usd: float = 10000.0,
    strategies: Optional[str] = None,
):
    """Realistic historical backtest over MT5 history (see engine/backtest_engine.py).

    `days` of M5 decisions are simulated after a warm-up period. `bars_count` is the
    legacy parameter (M5 bars) and is converted to days when given.
    `strategies` is "all" or comma separated names; default = the live ENABLED_STRATEGIES.
    """
    if bars_count:
        days = max(1, -(-bars_count // 288))
    days = max(1, min(days, 365))

    mt5 = monitoring_engine.mt5
    if not mt5.initialized:
        mt5.connect()
    sym = mt5.find_gold_symbol(settings.MT5_SYMBOL)
    if not sym:
        raise HTTPException(status_code=503, detail="MT5 gold symbol unavailable for backtest.")

    timeframe_dfs, meta = load_mt5_history(mt5, sym, days)
    if "M5" not in timeframe_dfs or meta["start_time"] is None:
        raise HTTPException(status_code=400, detail="Insufficient M5 historical data retrieved.")

    names = parse_names(strategies) if strategies else None
    result = HistoricalBacktestEngine(build_strategies(names)).run_backtest(
        timeframe_dfs=timeframe_dfs,
        initial_balance_usd=initial_balance_usd,
        risk_per_trade_pct=float(settings.RISK_PER_TRADE_PERCENT),
        slippage_usd=slippage_usd,
        apply_session_gate=session_gate,
        apply_news_gate=news_gate,
        to_utc=utc_converter(meta["broker_time_model"]),
        start_time=meta["start_time"],
    )
    meta["start_time"] = str(meta["start_time"])
    result["history"] = meta
    return result

@app.get("/api/signals/{signal_id}")
def get_signal_detail(signal_id: str, db: Session = Depends(get_db)):
    signal = db.query(Signal).filter(Signal.signal_id == signal_id).first()
    if not signal:
        raise HTTPException(status_code=404, detail="Signal not found")

    snapshot = signal.snapshot.snapshot_data if signal.snapshot else None
    events = [
        {
            "event_type": e.event_type,
            "price": float(e.price_at_event) if e.price_at_event else None,
            "timestamp": e.timestamp_utc.isoformat(),
            "payload": e.payload
        }
        for e in signal.events
    ]
    return {
        "signal_id": str(signal.signal_id),
        "status": signal.status,
        "entry_type": signal.entry_type,
        "side": signal.side,
        "entry_price": float(signal.entry_price),
        "stop_loss": float(signal.stop_loss),
        "take_profit": float(signal.take_profit),
        "risk_reward": float(signal.risk_reward),
        "snapshot": snapshot,
        "events": events
    }

@app.get("/api/analytics")
def get_analytics(db: Session = Depends(get_db)):
    total_signals = db.query(Signal).count()
    tp_hits = db.query(Signal).filter(Signal.status == "TP_HIT").count()
    sl_hits = db.query(Signal).filter(Signal.status == "SL_HIT").count()
    expired = db.query(Signal).filter(Signal.status == "EXPIRED").count()
    filled = db.query(Signal).filter(Signal.status.in_(["MONITORING", "TP_HIT", "SL_HIT", "BREAKEVEN"])).count()

    win_rate = (tp_hits / (tp_hits + sl_hits) * 100.0) if (tp_hits + sl_hits) > 0 else 0.0

    return {
        "total_signals": total_signals,
        "tp_hits": tp_hits,
        "sl_hits": sl_hits,
        "expired": expired,
        "filled_signals": filled,
        "win_rate_percentage": round(win_rate, 2),
    }

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            # Send live ping or receive client messages
            data = await websocket.receive_text()
            await websocket.send_json({"echo": data, "timestamp": datetime.utcnow().isoformat()})
    except WebSocketDisconnect:
        manager.disconnect(websocket)
