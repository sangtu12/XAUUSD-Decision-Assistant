import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
import pandas as pd

from config.settings import settings
from database.connection import SessionLocal
from database.models import Signal
from collector.mt5_client import MT5Client
from collector.data_quality import DataQualityService
from collector import broker_time
from collector.candle_builder import CandleNormalizer
from engine.feature_engine import FeatureEngine
from engine.regime_detector import RegimeDetector
from engine.strategies.registry import build_strategies
from engine.entry_planner import EntryPlanner
from engine.risk_engine import RiskEngine
from engine.session_filter import MarketSessionFilter
from services.signal_publisher import SignalPublisher
from services.signal_tracker import SignalTracker
from services.telegram_notifier import TelegramNotifier
from services.forward_tracker import ForwardMonitor
from services.health_monitor import HealthMonitor
from services.level_alert import LevelAlerter
from services.reconciliation import ReconciliationScheduler, format_reconciliation, run_reconciliation

logger = logging.getLogger(__name__)

class MonitoringEngine:
    def __init__(self):
        self.mt5 = MT5Client(
            path=settings.MT5_PATH,
            login=settings.MT5_LOGIN,
            password=settings.MT5_PASSWORD,
            server=settings.MT5_SERVER
        )
        self.data_quality = DataQualityService(
            max_spread_cents=float(settings.MAX_SPREAD_CENTS)
        )
        self.strategies = build_strategies()
        logger.info(f"Enabled strategies: {', '.join(s.name for s in self.strategies)}")
        self.notifier = TelegramNotifier()
        self.forward_monitor = ForwardMonitor(self.notifier)
        self.health = HealthMonitor(self.notifier)
        self.reconciler = ReconciliationScheduler(self.notifier)
        self.last_pulse_hour: Optional[int] = None
        self.level_alerter = LevelAlerter(self.notifier, cooldown_min=int(settings.LEVEL_ALERT_COOLDOWN_MIN))
        self.broker_model: Optional[str] = None
        self._broker_model_checked: Optional[datetime] = None
        self.is_running = False
        self.latest_state: Dict[str, Any] = {}

    async def run_single_iteration(self) -> Dict[str, Any]:
        """Runs one full cycle of Section 14.1 Monitoring Loop."""
        db = SessionLocal()
        try:
            # 1. MT5 connection check
            if not self.mt5.initialized:
                if not self.mt5.connect():
                    return {"status": "ERROR", "reason": "MT5_CONNECT_FAILED"}

            gold_symbol = self.mt5.find_gold_symbol(settings.MT5_SYMBOL)
            if not gold_symbol:
                # The terminal IPC link can drop (terminal restart, another process
                # calling shutdown). Force a fresh initialize on the next cycle.
                self._reset_mt5()
                return {"status": "ERROR", "reason": "GOLD_SYMBOL_NOT_FOUND_RECONNECTING"}

            # 2. Fetch live tick / market info
            market_info = self.mt5.get_symbol_info(gold_symbol)
            if market_info is None:
                self._reset_mt5()
                return {"status": "ERROR", "reason": "SYMBOL_INFO_UNAVAILABLE_RECONNECTING"}
            is_valid_tick, tick_err = self.data_quality.validate_tick(market_info)
            if not is_valid_tick:
                logger.warning(f"Tick invalid: {tick_err}")
                return {
                    "status": "WAIT_INVALID_DATA",
                    "reason": tick_err,
                    "symbol": gold_symbol,
                    "price": market_info.get("bid") if market_info else None,
                    "bid": market_info.get("bid") if market_info else None,
                    "ask": market_info.get("ask") if market_info else None,
                    "spread": market_info.get("spread") if market_info else None,
                    "spread_usd": round(market_info.get("ask", 0) - market_info.get("bid", 0), 2) if market_info else None,
                    "regime": "WAIT_RISK_GATE",
                    "volatility": "EVALUATING",
                    "published_signals": [],
                    "tracked_events": []
                }

            # Strategies see the real UTC clock (as in the backtest); bars stay in
            # broker time for them, exactly like the validated backtest frames.
            market_info["time_utc"] = datetime.now(timezone.utc)
            model = self._get_broker_model(gold_symbol)

            # 3. Fetch rates across M5, M15, H1, H4
            timeframe_dfs = {}
            for tf in settings.timeframes_list:
                # 300 bars so EMA200 and swing structure have enough history
                df = self.mt5.fetch_rates(gold_symbol, tf, count=300)
                is_valid_candles, candle_err = self.data_quality.validate_candles(df, tf)
                if not is_valid_candles:
                    logger.warning(f"Candles invalid on {tf}: {candle_err}")
                    continue
                # Persist to database
                # Persist with real UTC timestamps (MT5 gives broker server time)
                persist = df.tail(100).reset_index(drop=True).copy()
                persist["timestamp_utc"] = broker_time.to_utc(persist["timestamp_utc"], model)
                CandleNormalizer.process_and_persist(db, gold_symbol, tf, persist)
                # Compute features
                df_with_features = FeatureEngine.compute_all_features(df)
                timeframe_dfs[tf] = df_with_features

            if "M5" not in timeframe_dfs or "M15" not in timeframe_dfs:
                return {"status": "WAIT_INSUFFICIENT_TIMEFRAMES"}

            m5_last = timeframe_dfs["M5"]["timestamp_utc"].iloc[-1:]
            last_bar_utc = broker_time.to_utc(m5_last, model).iloc[0].to_pydatetime()

            # 4. Regime Detection
            regime = RegimeDetector.classify(timeframe_dfs["M15"])

            # 5. Track existing active signals first
            tracker = SignalTracker(db)
            tracked_events = tracker.update_all_signals(market_info)

            # 6. Evaluate Strategies
            publisher = SignalPublisher(db)
            published_signals = []
            published_directions = set()

            for strat in self.strategies:
                setups = strat.evaluate(timeframe_dfs, regime, market_info)
                for setup in setups:
                    # Choose entry type (Market vs Direct Limit)
                    entry_plan = EntryPlanner.choose_entry(setup, market_info)
                    if not entry_plan:
                        continue

                    # Risk Engine validation gate
                    is_risk_valid, risk_reason = RiskEngine.validate_plan(entry_plan, market_info, regime)
                    if not is_risk_valid:
                        logger.info(f"Setup rejected by Risk Engine: {risk_reason}")
                        continue

                    # Dynamic Risk & Recommended Lot Size Calculation
                    lot_info = self.mt5.calculate_lot_size(
                        symbol=gold_symbol,
                        entry_price=float(entry_plan.get("entry_price", 0.0)),
                        stop_loss=float(entry_plan.get("stop_loss", 0.0)),
                        side=setup.get("direction", "BUY"),
                        risk_pct=float(getattr(settings, "RISK_PER_TRADE_PERCENT", 1.0))
                    )
                    entry_plan["risk_info"] = lot_info

                    # Publish signal & store immutable snapshot
                    sig = await publisher.publish_signal(
                        setup_data=setup,
                        entry_plan=entry_plan,
                        features_snapshot=regime.get("evidence", {}),
                        regime_snapshot=regime,
                        market_data=market_info
                    )
                    if sig:
                        published_signals.append(str(sig.signal_id))
                        published_directions.add(setup.get("direction"))

            res = {
                "status": "SUCCESS",
                "symbol": gold_symbol,
                "price": market_info.get("bid"),
                "bid": market_info.get("bid"),
                "ask": market_info.get("ask"),
                "spread": market_info.get("spread"),
                "spread_usd": round(market_info.get("ask", 0) - market_info.get("bid", 0), 2),
                "regime": regime.get("trend_regime"),
                "volatility": regime.get("volatility_regime"),
                "broker_time_model": model,
                "last_bar_utc": last_bar_utc,
                "published_signals": published_signals,
                "tracked_events": tracked_events
            }
            self.latest_state = res

            # Informational level alerts (touch / double bottom + reversal candle)
            if settings.LEVEL_ALERTS_ENABLED:
                try:
                    self.level_alerter.on_cycle(timeframe_dfs["M5"], published_directions)
                except Exception as e:
                    logger.warning(f"Level alert check failed: {e}")

            # Legacy hourly Market Pulse (off by default, replaced by level alerts)
            if settings.MARKET_PULSE_ENABLED:
                self._check_and_send_pulse(db, market_info, regime, timeframe_dfs.get("M15"), published_signals)

            # Forward test: status-change alerts + daily summary (throttled to 5 min)
            try:
                self.forward_monitor.check(db)
            except Exception as e:
                db.rollback()
                logger.warning(f"Forward test check failed: {e}")

            return res
        finally:
            db.close()

    def _get_broker_model(self, symbol: str) -> str:
        """Broker clock convention (e.g. NY+7), re-checked hourly. A stale tick
        (market closed) keeps the last known model."""
        now = datetime.now(timezone.utc)
        if self.broker_model is None or self._broker_model_checked is None                 or (now - self._broker_model_checked).total_seconds() >= 3600:
            offset = self.mt5.server_utc_offset_hours(symbol)
            if offset is not None or self.broker_model is None:
                model = broker_time.detect_model(offset, now)
                if model != self.broker_model:
                    logger.info(f"Broker time model: {model} (server offset {offset}h)")
                self.broker_model = model
            self._broker_model_checked = now
        return self.broker_model

    def _reset_mt5(self):
        try:
            self.mt5.disconnect()
        except Exception as e:
            logger.debug(f"MT5 disconnect during reset failed: {e}")
        self.mt5.initialized = False
        self.latest_state = {}

    def _check_and_send_pulse(
        self,
        db,
        market_info: Dict[str, Any],
        regime: Dict[str, Any],
        df_m15: Any,
        published_signals: List[str]
    ):
        try:
            now_hour = datetime.utcnow().hour
            if self.last_pulse_hour == now_hour:
                return

            active_count = db.query(Signal).filter(
                Signal.status.in_(["PUBLISHED", "WAITING_FOR_ENTRY", "MONITORING"])
            ).count()

            if active_count > 0 or len(published_signals) > 0:
                self.last_pulse_hour = now_hour
                return

            self.last_pulse_hour = now_hour

            session_name, _, _ = MarketSessionFilter.get_session()
            price = market_info.get("bid", 0.0)

            rsi_val = "N/A"
            ema20_val = "N/A"
            ema50_val = "N/A"
            range_low = "N/A"
            range_high = "N/A"

            if df_m15 is not None and len(df_m15) > 0:
                last_row = df_m15.iloc[-1]
                if "rsi_14" in last_row and not pd.isna(last_row["rsi_14"]):
                    rsi_val = f"{float(last_row['rsi_14']):.1f}"
                if "ema_20" in last_row and not pd.isna(last_row["ema_20"]):
                    ema20_val = f"{float(last_row['ema_20']):.2f}"
                if "ema_50" in last_row and not pd.isna(last_row["ema_50"]):
                    ema50_val = f"{float(last_row['ema_50']):.2f}"
                recent_bars = df_m15.tail(24)
                range_low = f"{recent_bars['low'].min():.2f}"
                range_high = f"{recent_bars['high'].max():.2f}"

            reg_trend = regime.get("trend_regime", "RANGING")
            note = "Likuiditas konsolidasi. Menunggu sweep swing level atau breakout valid."
            if reg_trend == "BEARISH_TREND":
                note = "Struktur Bearish, namun belum ada pullback ideal ke EMA 20/50."
            elif reg_trend == "BULLISH_TREND":
                note = "Struktur Bullish, namun belum ada pullback ideal ke EMA 20/50."

            pulse_data = {
                "session": session_name,
                "regime": reg_trend,
                "price": str(price),
                "rsi": rsi_val,
                "ema20": ema20_val,
                "ema50": ema50_val,
                "range_low": range_low,
                "range_high": range_high,
                "note": note
            }

            text = self.notifier.format_market_pulse(pulse_data)
            self.notifier.send_message_sync(text)
            logger.info("Dispatched Hourly Market Pulse to Telegram.")
        except Exception as e:
            logger.warning(f"Failed to dispatch market pulse: {e}")

    async def start(self, poll_interval_sec: int = 5):
        """Continuously loop and monitor market."""
        self.is_running = True
        logger.info("Starting XAUUSD Autonomous Monitoring Engine...")
        while self.is_running:
            try:
                res = await self.run_single_iteration()
                self._record_health(res)
                await self._weekly_reconciliation()
                logger.info(f"Monitoring cycle: {res.get('status')} | Price: {res.get('price')} | Regime: {res.get('regime')}"
                            + (f" | Reason: {res.get('reason')}" if res.get('reason') else ""))
            except Exception as e:
                logger.error(f"Error in monitoring loop: {e}", exc_info=True)
                self._record_health({"status": "ERROR", "reason": f"LOOP_EXCEPTION: {e}"[:200]})
            await asyncio.sleep(poll_interval_sec)

    async def _weekly_reconciliation(self):
        """Saturday live-vs-backtest check (market closed, so the loop can pause)."""
        db = SessionLocal()
        try:
            week = self.reconciler.due(db)
        except Exception as e:
            logger.warning(f"Reconciliation schedule check failed: {e}")
            week = None
        finally:
            db.close()
        if not week:
            return
        self.health.busy = f"RECONCILIATION {week}"
        try:
            rep, err = await asyncio.to_thread(self._run_reconciliation_sync)
            db = SessionLocal()
            try:
                self.reconciler.record(db, week, rep, err)
            finally:
                db.close()
            if rep is not None:
                self.notifier.send_message_sync(format_reconciliation(rep))
                logger.info(f"Weekly reconciliation {week}: {rep['summary']}")
            else:
                logger.warning(f"Weekly reconciliation {week} failed: {err}")
        finally:
            self.health.busy = None

    def _run_reconciliation_sync(self):
        db = SessionLocal()
        try:
            return run_reconciliation(db, self.mt5, days=7), None
        except Exception as e:
            db.rollback()
            return None, str(e)[:300]
        finally:
            db.close()

    def _record_health(self, res: Dict[str, Any]):
        db = SessionLocal()
        try:
            self.health.on_cycle(db, res)
        except Exception as e:
            db.rollback()
            logger.warning(f"Health record failed: {e}")
        finally:
            db.close()

    def stop(self):
        self.is_running = False
        self.mt5.disconnect()
        logger.info("Monitoring engine stopped.")
