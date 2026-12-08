import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(t, c, **kw):
    return "JSON"


from database.models import (Base, MarketBar, Signal, SignalEvaluation, SignalEvent, SignalRevision,
                             SignalSnapshot, StrategySetup)
from services.journal import build_journal, excursions

T0 = datetime(2026, 12, 8, 9, 0)  # 09:00 UTC = London


class TestExcursions(unittest.TestCase):
    def test_buy_and_sell(self):
        bars = [MarketBar(high=Decimal("3506"), low=Decimal("3497")), MarketBar(high=Decimal("3503"), low=Decimal("3499"))]
        self.assertEqual(excursions(bars, "BUY", 3500.0, 5.0), (1.2, -0.6))
        self.assertEqual(excursions(bars, "SELL", 3500.0, 5.0), (0.6, -1.2))
        self.assertEqual(excursions([], "BUY", 3500.0, 5.0), (None, None))


class TestJournal(unittest.TestCase):
    def setUp(self):
        eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(eng)
        self.db = sessionmaker(bind=eng)()
        for k in range(12):  # M5 bars 09:00 -> 10:00
            hi, lo = (3507, 3499) if k == 2 else (3503, 3498)
            self.db.add(MarketBar(symbol="XAUUSD", timeframe="M5", timestamp_utc=T0 + timedelta(minutes=5 * k),
                                  open=3500, high=hi, low=lo, close=3500))
        # a bar long after the close must not count
        self.db.add(MarketBar(symbol="XAUUSD", timeframe="M5", timestamp_utc=T0 + timedelta(hours=3),
                              open=3500, high=3600, low=3400, close=3500))
        self.db.commit()

    def _signal(self, status, outcome=None, r=None, fill=True, be=False):
        setup = StrategySetup(setup_id=uuid.uuid4(), strategy_name="Confluence", direction="BUY",
                              fingerprint=str(uuid.uuid4()), status="VALIDATED")
        sig = Signal(signal_id=uuid.uuid4(), setup_id=setup.setup_id, entry_type="BUY_LIMIT", side="BUY",
                     reference_price=Decimal("3500"), entry_price=Decimal("3500"),
                     stop_loss=Decimal("3500.2") if be else Decimal("3495"),
                     take_profit=Decimal("3507.5"), risk_reward=Decimal("1.5"), status=status,
                     max_r_multiple=Decimal("0.9"), published_at=T0,
                     closed_at=T0 + timedelta(minutes=40) if outcome else None)
        self.db.add_all([setup, sig])
        self.db.add(SignalSnapshot(signal_id=sig.signal_id, snapshot_data={
            "setup": {"rationale": "Sweep PDL lalu MSS", "confluence_score": 4, "meta": {"score": 4}},
            "regime": {"trend_regime": "BULLISH", "volatility_regime": "NORMAL"}}))
        if fill:
            self.db.add(SignalEvent(signal_id=sig.signal_id, event_type="FILLED_SIMULATED",
                                    timestamp_utc=T0 + timedelta(minutes=7), price_at_event=Decimal("3500")))
        if be:
            self.db.add(SignalRevision(signal_id=sig.signal_id, old_sl=Decimal("3495"), new_sl=Decimal("3500.2"),
                                       reason="BE"))
        if outcome:
            self.db.add(SignalEvaluation(signal_id=sig.signal_id, setup_validity="VALID_SETUP",
                                         trade_outcome=outcome, r_multiple=Decimal(str(r))))
        self.db.commit()
        return sig

    def test_closed_trade_entry(self):
        self._signal("TP_HIT", "TP_HIT", 1.5, be=True)
        j = build_journal(self.db)
        e = j["entries"][0]
        self.assertEqual(e["strategy"], "Confluence")
        self.assertEqual(e["initial_stop"], 3495.0)      # from the first revision, not the BE stop
        self.assertEqual(e["risk_usd"], 5.0)
        self.assertEqual(e["mfe_r"], 1.4)                # bar high 3507 -> +7 / 5
        self.assertEqual(e["mae_r"], -0.4)               # low 3498 -> -2 / 5
        self.assertEqual(e["duration_min"], 33)
        self.assertEqual(e["rationale"], "Sweep PDL lalu MSS")
        self.assertEqual(e["session"], "LONDON")
        self.assertEqual(e["regime"], "BULLISH")
        self.assertEqual(j["summary"]["win_rate"], 100.0)
        self.assertEqual(j["summary"]["net_r"], 1.5)

    def test_unfilled_has_no_excursion_and_loser_stats(self):
        self._signal("EXPIRED", fill=False)
        self._signal("SL_HIT", "SL_HIT", -1.0)
        j = build_journal(self.db)
        s = j["summary"]
        self.assertEqual(s["signals"], 2)
        self.assertEqual(s["closed"], 1)
        self.assertEqual(s["missed"], 1)
        self.assertEqual(s["avg_mfe_losers"], 1.4)
        self.assertEqual(s["losers_after_1r"], 1)
        expired = [e for e in j["entries"] if e["status"] == "EXPIRED"][0]
        self.assertIsNone(expired["mfe_r"])
        self.assertIsNone(expired["r_multiple"])


if __name__ == "__main__":
    unittest.main()
