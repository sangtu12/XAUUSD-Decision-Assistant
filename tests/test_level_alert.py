import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.level_alert import LevelAlerter, detect, format_level_alert

N = 82  # last row = forming bar, last closed = N - 2


def _frame(special):
    """Flat bars at 105 (range 104.5-105.5, ATR 1); `special` maps index -> (o, h, l, c)."""
    rows = []
    t0 = datetime(2026, 12, 9, 6, 0)
    for i in range(N):
        o, h, l, c = special.get(i, (105.0, 105.5, 104.5, 105.0))
        rows.append({"timestamp_utc": t0 + timedelta(minutes=5 * i), "open": o, "high": h,
                     "low": l, "close": c, "atr_14": 1.0})
    return pd.DataFrame(rows)


LAST = N - 2
BEAR_PREV = (101.5, 101.6, 100.8, 101.0)
BULL_ENGULF = (100.9, 101.9, 99.9, 101.8)


class _Notifier:
    def __init__(self):
        self.sent = []

    def send_message_sync(self, text):
        self.sent.append(text)
        return True


class LevelAlertTests(unittest.TestCase):
    def test_touch_of_4h_low_with_engulfing(self):
        df = _frame({LAST - 6: (101.0, 101.2, 100.0, 101.0), LAST - 1: BEAR_PREV, LAST: BULL_ENGULF})
        evs = detect(df)
        assert [(e["direction"], e["pattern"], e["candle"]) for e in evs] == [("BUY", "TOUCH_REV", "ENGULF")]
        assert evs[0]["level"] == 100.0 and evs[0]["swept"] is True


    def test_double_bottom_wins_over_touch(self):
        df = _frame({30: (101.0, 101.2, 100.0, 101.0), LAST - 1: BEAR_PREV, LAST: BULL_ENGULF})
        evs = detect(df)
        assert len(evs) == 1 and evs[0]["pattern"] == "DOUBLE_BOTTOM"
        assert evs[0]["first"] == 100.0 and evs[0]["second"] == 99.9 and evs[0]["neckline"] == 105.5


    def test_no_reversal_candle_no_alert(self):
        weak = (101.0, 101.1, 99.9, 100.2)    # bearish, short lower wick: not a reversal candle
        df = _frame({LAST - 6: (101.0, 101.2, 100.0, 101.0), LAST - 1: BEAR_PREV, LAST: weak})
        assert detect(df) == []


    def test_double_top_mirror(self):
        df = _frame({30: (109.0, 110.0, 108.8, 109.0),
                     LAST - 1: (108.5, 109.2, 108.4, 109.0),     # bullish
                     LAST: (109.1, 110.1, 108.2, 108.3)})         # bearish engulfing, high 110.1
        evs = detect(df)
        assert [(e["direction"], e["pattern"]) for e in evs] == [("SELL", "DOUBLE_TOP")]
        assert "Double top" in format_level_alert(evs[0], "LONDON", datetime(2026, 12, 9, 9, tzinfo=timezone.utc))


    def test_alerter_dedup_cooldown_and_published_side(self):
        df = _frame({LAST - 6: (101.0, 101.2, 100.0, 101.0), LAST - 1: BEAR_PREV, LAST: BULL_ENGULF})
        n = _Notifier()
        a = LevelAlerter(n, cooldown_min=60, session_only=False)
        now = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
        assert len(a.on_cycle(df, now=now)) == 1
        assert "BELUM SINYAL" in n.sent[0]
        assert a.on_cycle(df, now=now) == []                        # same closed bar
        shifted = df.copy()
        shifted["timestamp_utc"] = shifted["timestamp_utc"] + timedelta(minutes=5)
        assert a.on_cycle(shifted, now=now + timedelta(minutes=5)) == []   # same level, in cooldown
        later = df.copy()
        later["timestamp_utc"] = later["timestamp_utc"] + timedelta(minutes=70)
        assert len(a.on_cycle(later, now=now + timedelta(minutes=70))) == 1
        b = LevelAlerter(_Notifier(), session_only=False)
        assert b.on_cycle(df, published_directions={"BUY"}, now=now) == []


if __name__ == "__main__":
    unittest.main()
