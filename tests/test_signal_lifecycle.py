import unittest
import sys
import os
import asyncio
from datetime import datetime
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(t, c, **kw):  # Postgres models on in-memory SQLite
    return "JSON"


from database.models import Base, Signal, StrategySetup, SignalEvent, SignalEvaluation

# Never touch the real database: these tests publish and close signals, which
# would otherwise appear in the journal and the forward-test statistics.
_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(_engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
from services.signal_publisher import SignalPublisher
from services.signal_tracker import SignalTracker

from unittest.mock import AsyncMock, MagicMock, patch

class TestSignalLifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = SessionLocal()
        self.publisher = SignalPublisher(self.db)
        self.publisher.notifier.send_message = AsyncMock(return_value=True)
        self.tracker = SignalTracker(self.db)
        self.tracker.notifier.send_message_sync = MagicMock(return_value=True)
        # The live news calendar must not decide these tests
        self.news = patch("services.signal_tracker.NewsFilter.is_news_blackout", return_value=(False, None))
        self.news.start()

    def tearDown(self):
        self.news.stop()
        self.db.close()

    async def test_limit_fill_and_tp(self):
        setup_data = {
            "strategy": "LiquiditySweep",
            "direction": "BUY",
            "fingerprint": f"TEST_LIFECYCLE_BUY_{datetime.utcnow().timestamp()}",
            "rationale": "Test limit fill and take profit"
        }
        entry_plan = {
            "selected_type": "BUY_LIMIT",
            "entry_price": 3500.0,
            "stop_loss": 3490.0,
            "take_profit": 3520.0,
            "risk_reward": 2.0,
            "reference_price": 3505.0
        }
        market_data = {"bid": 3504.80, "ask": 3505.00, "spread": 20}

        sig = await self.publisher.publish_signal(
            setup_data=setup_data,
            entry_plan=entry_plan,
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data=market_data
        )
        self.assertIsNotNone(sig)
        self.assertEqual(sig.status, "WAITING_FOR_ENTRY")

        # 1. Price drops and touches entry (ask <= 3500.0) -> FILLED
        events = self.tracker.update_all_signals({"bid": 3499.80, "ask": 3500.00})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "MONITORING")

        # 2. Price rises and hits TP (bid >= 3520.0) -> TP_HIT
        events = self.tracker.update_all_signals({"bid": 3520.50, "ask": 3520.80})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "TP_HIT")

        # Check evaluation recorded
        eval_record = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertIsNotNone(eval_record)
        self.assertEqual(eval_record.trade_outcome, "TP_HIT")
        self.assertEqual(float(eval_record.r_multiple), 2.0)

    async def test_limit_target_reached_before_entry_expired(self):
        setup_data = {
            "strategy": "BreakoutRetest",
            "direction": "BUY",
            "fingerprint": f"TEST_EXPIRED_TP_{datetime.utcnow().timestamp()}",
            "rationale": "Test expired when TP hit before fill"
        }
        entry_plan = {
            "selected_type": "BUY_LIMIT",
            "entry_price": 3500.0,
            "stop_loss": 3490.0,
            "take_profit": 3520.0,
            "risk_reward": 2.0,
            "reference_price": 3505.0
        }
        market_data = {"bid": 3504.80, "ask": 3505.00, "spread": 20}

        sig = await self.publisher.publish_signal(
            setup_data=setup_data,
            entry_plan=entry_plan,
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data=market_data
        )
        self.assertEqual(sig.status, "WAITING_FOR_ENTRY")

        # Price rockets to TP directly without dropping to entry
        events = self.tracker.update_all_signals({"bid": 3521.00, "ask": 3521.30})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "EXPIRED")

        eval_record = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertIsNotNone(eval_record)
        self.assertEqual(eval_record.trade_outcome, "EXPIRED")

    async def test_fixed_1r_limit_uses_cancel_level_before_fill(self):
        """OB 1R plan: price above the 1R TP but below the liquidity cancel level
        keeps the limit pending; it then fills and closes in full at 1R."""
        sig = await self.publisher.publish_signal(
            setup_data={
                "strategy": "OrderBlockFVG",
                "direction": "BUY",
                "fingerprint": f"TEST_OB_1R_{datetime.utcnow().timestamp()}",
                "rationale": "Test 1R target with separate cancel level",
            },
            entry_plan={
                "selected_type": "BUY_LIMIT",
                "entry_price": 3500.0,
                "stop_loss": 3495.0,
                "take_profit": 3505.0,
                "risk_reward": 1.0,
                "min_risk_reward": 1.0,
                "cancel_before_fill_price": 3512.0,
                "reference_price": 3508.0,
            },
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data={"bid": 3507.80, "ask": 3508.00, "spread": 20},
        )
        self.assertEqual(sig.status, "WAITING_FOR_ENTRY")

        self.tracker.update_all_signals({"bid": 3508.50, "ask": 3508.70})  # above TP, below cancel
        self.db.refresh(sig)
        self.assertEqual(sig.status, "WAITING_FOR_ENTRY")

        self.tracker.update_all_signals({"bid": 3499.80, "ask": 3500.00})  # fill
        self.db.refresh(sig)
        self.assertEqual(sig.status, "MONITORING")

        self.tracker.update_all_signals({"bid": 3505.10, "ask": 3505.30})  # 1R
        self.db.refresh(sig)
        self.assertEqual(sig.status, "TP_HIT")
        ev = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertEqual(float(ev.r_multiple), 1.0)
        self.assertFalse(sig.is_breakeven_set)

    async def test_fixed_1r_limit_cancelled_at_cancel_level(self):
        sig = await self.publisher.publish_signal(
            setup_data={
                "strategy": "OrderBlockFVG",
                "direction": "SELL",
                "fingerprint": f"TEST_OB_1R_CANCEL_{datetime.utcnow().timestamp()}",
                "rationale": "Test cancel level",
            },
            entry_plan={
                "selected_type": "SELL_LIMIT",
                "entry_price": 3500.0,
                "stop_loss": 3505.0,
                "take_profit": 3495.0,
                "risk_reward": 1.0,
                "min_risk_reward": 1.0,
                "cancel_before_fill_price": 3488.0,
                "reference_price": 3493.0,
            },
            features_snapshot={},
            regime_snapshot={"trend_regime": "BEARISH", "volatility_regime": "NORMAL"},
            market_data={"bid": 3492.80, "ask": 3493.00, "spread": 20},
        )
        self.tracker.update_all_signals({"bid": 3487.50, "ask": 3487.70})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "EXPIRED")

    async def test_pending_limit_cancelled_on_news_blackout(self):
        sig = await self.publisher.publish_signal(
            setup_data={
                "strategy": "OrderBlockFVG",
                "direction": "BUY",
                "fingerprint": f"TEST_NEWS_CANCEL_{datetime.utcnow().timestamp()}",
                "rationale": "Test news cancel",
            },
            entry_plan={
                "selected_type": "BUY_LIMIT",
                "entry_price": 3500.0,
                "stop_loss": 3495.0,
                "take_profit": 3505.0,
                "risk_reward": 1.0,
                "reference_price": 3503.0,
            },
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data={"bid": 3502.80, "ask": 3503.00, "spread": 20},
        )
        self.assertEqual(sig.status, "WAITING_FOR_ENTRY")
        with patch("services.signal_tracker.NewsFilter.is_news_blackout",
                   return_value=(True, "HIGH_IMPACT_NEWS_EVENT: CPI m/m")):
            # Even a touch of the entry must not fill during the blackout
            self.tracker.update_all_signals({"bid": 3499.80, "ask": 3500.00})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "EXPIRED")
        ev = self.db.query(SignalEvent).filter(SignalEvent.signal_id == sig.signal_id,
                                               SignalEvent.event_type == "EXPIRED_NEWS_BLACKOUT").first()
        self.assertIsNotNone(ev)

    async def test_unfilled_limit_expires_after_lifetime(self):
        from datetime import timedelta
        sig = await self.publisher.publish_signal(
            setup_data={
                "strategy": "OrderBlockFVG",
                "direction": "BUY",
                "fingerprint": f"TEST_LIMIT_LIFETIME_{datetime.utcnow().timestamp()}",
                "rationale": "Test pending limit lifetime"
            },
            entry_plan={
                "selected_type": "BUY_LIMIT",
                "entry_price": 3500.0,
                "stop_loss": 3496.0,
                "take_profit": 3512.0,
                "risk_reward": 3.0,
                "reference_price": 3505.0
            },
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data={"bid": 3504.80, "ask": 3505.00, "spread": 20}
        )
        self.assertIsNotNone(sig.expires_at)

        # Still within lifetime and untouched -> keeps waiting
        self.tracker.update_all_signals({"bid": 3504.0, "ask": 3504.3})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "WAITING_FOR_ENTRY")

        # Past lifetime -> expired
        later = sig.expires_at + timedelta(seconds=1)
        self.tracker.update_all_signals({"bid": 3504.0, "ask": 3504.3}, current_time=later)
        self.db.refresh(sig)
        self.assertEqual(sig.status, "EXPIRED")
        eval_record = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertEqual(eval_record.trade_outcome, "EXPIRED")

    async def test_auto_breakeven_protection(self):
        setup_data = {
            "strategy": "TrendFollowing",
            "direction": "BUY",
            "fingerprint": f"TEST_BE_{datetime.utcnow().timestamp()}",
            "rationale": "Test auto breakeven activation"
        }
        entry_plan = {
            "selected_type": "MARKET",
            "entry_price": 3500.0,
            "stop_loss": 3490.0, # risk = 10.0
            "take_profit": 3520.0,
            "take_profit_3": 3550.0, # 1:5+ runner
            "risk_reward": 2.0,
            "reference_price": 3500.0
        }
        market_data = {"bid": 3500.00, "ask": 3500.30, "spread": 30}

        sig = await self.publisher.publish_signal(
            setup_data=setup_data,
            entry_plan=entry_plan,
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data=market_data
        )
        self.assertEqual(sig.status, "PUBLISHED")

        # Initial tracker cycle transitions MARKET order to MONITORING and simulates fill
        self.tracker.update_all_signals({"bid": 3500.00, "ask": 3500.30})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "MONITORING")

        # Price rises to +1.3R (3513.0) -> Triggers Breakeven
        self.tracker.update_all_signals({"bid": 3513.00, "ask": 3513.30})
        self.db.refresh(sig)
        self.assertTrue(sig.is_breakeven_set)
        self.assertGreaterEqual(sig.stop_loss, Decimal("3500.0"))

        # Price reverses back to Breakeven level -> Protected exit
        self.tracker.update_all_signals({"bid": 3499.50, "ask": 3499.80})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "BREAKEVEN")

        eval_record = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertIsNotNone(eval_record)
        self.assertEqual(eval_record.trade_outcome, "BREAKEVEN")
        self.assertEqual(eval_record.setup_validity, "VALID_SETUP")

    async def test_runner_trailing_exit_uses_actual_stop_r(self):
        setup_data = {
            "strategy": "TrendFollowing",
            "direction": "BUY",
            "fingerprint": f"TEST_TRAIL_{datetime.utcnow().timestamp()}",
            "rationale": "Test trailing exit R and TP1 milestone"
        }
        entry_plan = {
            "selected_type": "MARKET",
            "entry_price": 3500.0,
            "stop_loss": 3490.0,  # risk = 10.0
            "take_profit": 3520.0,
            "take_profit_2": 3535.0,
            "take_profit_3": 3550.0,
            "risk_reward": 2.0,
            "reference_price": 3500.0
        }
        sig = await self.publisher.publish_signal(
            setup_data=setup_data,
            entry_plan=entry_plan,
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data={"bid": 3500.00, "ask": 3500.30, "spread": 30}
        )
        self.tracker.update_all_signals({"bid": 3500.00, "ask": 3500.30})

        # +3.1R: breakeven + trailing lock at +1.5R (3515), TP1 milestone recorded
        events = self.tracker.update_all_signals({"bid": 3531.00, "ask": 3531.30})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "MONITORING")
        self.assertEqual(sig.stop_loss, Decimal("3515.0"))
        self.assertIn("TP1_REACHED", [e["status"] for e in events])
        self.assertEqual(float(sig.max_r_multiple), 3.1)

        # Same price again: max R must not inflate after SL moved, TP1 not re-recorded
        events = self.tracker.update_all_signals({"bid": 3531.00, "ask": 3531.30})
        self.db.refresh(sig)
        self.assertEqual(float(sig.max_r_multiple), 3.1)
        self.assertNotIn("TP1_REACHED", [e["status"] for e in events])

        # Pullback hits trailing stop -> exit at actual +1.5R
        self.tracker.update_all_signals({"bid": 3514.00, "ask": 3514.30})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "TP_HIT")
        eval_record = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertEqual(float(eval_record.r_multiple), 1.5)

    async def test_invalid_setup_immediate_sl(self):
        setup_data = {
            "strategy": "LiquiditySweep",
            "direction": "BUY",
            "fingerprint": f"TEST_INVALID_{datetime.utcnow().timestamp()}",
            "rationale": "Test immediate SL invalid setup"
        }
        entry_plan = {
            "selected_type": "MARKET",
            "entry_price": 3500.0,
            "stop_loss": 3490.0,
            "take_profit": 3520.0,
            "risk_reward": 2.0
        }
        market_data = {"bid": 3500.00, "ask": 3500.30, "spread": 30}

        sig = await self.publisher.publish_signal(
            setup_data=setup_data,
            entry_plan=entry_plan,
            features_snapshot={},
            regime_snapshot={"trend_regime": "BULLISH", "volatility_regime": "NORMAL"},
            market_data=market_data
        )
        self.assertEqual(sig.status, "PUBLISHED")
        # First cycle transitions MARKET order to MONITORING
        self.tracker.update_all_signals({"bid": 3500.00, "ask": 3500.30})

        # Price immediately crashes to SL without moving in profit
        self.tracker.update_all_signals({"bid": 3489.00, "ask": 3489.30})
        self.db.refresh(sig)
        self.assertEqual(sig.status, "SL_HIT")

        eval_record = self.db.query(SignalEvaluation).filter(SignalEvaluation.signal_id == sig.signal_id).first()
        self.assertIsNotNone(eval_record)
        self.assertEqual(eval_record.setup_validity, "INVALID_SETUP")
        self.assertEqual(float(eval_record.r_multiple), -1.0)

if __name__ == "__main__":
    unittest.main()
