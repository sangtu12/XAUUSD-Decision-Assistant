import os
import sys
import unittest
from datetime import datetime

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from collector import broker_time
from collector.candle_builder import _naive_utc


class TestBarTimeUtc(unittest.TestCase):
    def test_broker_ny7_to_utc_winter_and_summer(self):
        # MT5 labels broker wall time as UTC
        ts = pd.Series(pd.to_datetime(["2026-12-08 11:15", "2026-07-01 10:00"]).tz_localize("UTC"))
        utc = broker_time.to_utc(ts, broker_time.NY_PLUS_7)
        self.assertEqual(str(utc[0]), "2026-12-08 09:15:00+00:00")  # NY+7 = UTC+2 in winter
        self.assertEqual(str(utc[1]), "2026-07-01 07:00:00+00:00")  # UTC+3 in summer

    def test_naive_utc_for_db(self):
        aware = pd.Timestamp("2026-12-08 09:15", tz="UTC")
        self.assertEqual(_naive_utc(aware), datetime(2026, 12, 8, 9, 15))
        self.assertEqual(_naive_utc(pd.Timestamp("2026-12-08 16:15", tz="Asia/Kuala_Lumpur")),
                         datetime(2026, 12, 8, 8, 15))
        self.assertEqual(_naive_utc(datetime(2026, 12, 8, 9, 15)), datetime(2026, 12, 8, 9, 15))

    def test_detect_model(self):
        self.assertEqual(broker_time.detect_model(2.0, datetime(2026, 12, 8, 9, 0)), broker_time.NY_PLUS_7)
        self.assertEqual(broker_time.detect_model(3.0, datetime(2026, 7, 1, 9, 0)), broker_time.NY_PLUS_7)
        self.assertEqual(broker_time.detect_model(0.0, datetime(2026, 12, 8, 9, 0)), "+0.0")


if __name__ == "__main__":
    unittest.main()
