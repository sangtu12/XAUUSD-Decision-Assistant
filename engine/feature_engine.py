import logging
from typing import Dict, Any, List, Optional
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

class FeatureEngine:
    @staticmethod
    def calculate_ema(series: pd.Series, period: int) -> pd.Series:
        return series.ewm(span=period, adjust=False).mean()

    @staticmethod
    def calculate_rsi(series: pd.Series, period: int = 14) -> pd.Series:
        delta = series.diff()
        gain = (delta.where(delta > 0, 0.0)).rolling(window=period).mean()
        loss = (-delta.where(delta < 0, 0.0)).rolling(window=period).mean()
        rs = gain / (loss + 1e-9)
        return 100 - (100 / (1 + rs))

    @staticmethod
    def calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
        high_low = df["high"] - df["low"]
        high_close = (df["high"] - df["close"].shift()).abs()
        low_close = (df["low"] - df["close"].shift()).abs()
        tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
        return tr.rolling(window=period).mean()

    @classmethod
    def detect_swings(cls, df: pd.DataFrame, lookback: int = 3) -> Dict[str, Any]:
        """Detect Swing Highs and Swing Lows using fractal lookback.
        A bar at index i is a Swing High if high[i] > high[i-k..i-1] and high[i] > high[i+1..i+k].
        """
        swing_highs = []
        swing_lows = []
        highs = df["high"].values
        lows = df["low"].values
        times = df["timestamp_utc"].astype(str).to_numpy()
        n = len(df)

        for i in range(lookback, n - lookback):
            # Check high
            if all(highs[i] > highs[i - k] for k in range(1, lookback + 1)) and \
               all(highs[i] >= highs[i + k] for k in range(1, lookback + 1)):
                swing_highs.append({"index": i, "price": float(highs[i]), "time": str(times[i])})

            # Check low
            if all(lows[i] < lows[i - k] for k in range(1, lookback + 1)) and \
               all(lows[i] <= lows[i + k] for k in range(1, lookback + 1)):
                swing_lows.append({"index": i, "price": float(lows[i]), "time": str(times[i])})

        return {"swing_highs": swing_highs, "swing_lows": swing_lows}

    @classmethod
    def detect_fvg(cls, df: pd.DataFrame, min_gap_cents: float = 0.5) -> List[Dict[str, Any]]:
        """Fair Value Gap (FVG):
        Bullish FVG: Low of candle i > High of candle i-2. Gap = Low[i] - High[i-2]
        Bearish FVG: High of candle i < Low of candle i-2. Gap = Low[i-2] - High[i]
        """
        fvgs = []
        lows = df["low"].values
        highs = df["high"].values
        times = df["timestamp_utc"].astype(str).to_numpy()

        for i in range(2, len(df)):
            # Bullish FVG
            if lows[i] > highs[i - 2]:
                gap = lows[i] - highs[i - 2]
                if gap >= min_gap_cents:
                    fvgs.append({
                        "type": "BULLISH_FVG",
                        "top": float(lows[i]),
                        "bottom": float(highs[i - 2]),
                        "gap": float(gap),
                        "time": str(times[i])
                    })
            # Bearish FVG
            elif highs[i] < lows[i - 2]:
                gap = lows[i - 2] - highs[i]
                if gap >= min_gap_cents:
                    fvgs.append({
                        "type": "BEARISH_FVG",
                        "top": float(lows[i - 2]),
                        "bottom": float(highs[i]),
                        "gap": float(gap),
                        "time": str(times[i])
                    })
        return fvgs

    @classmethod
    def detect_order_blocks(
        cls,
        df: pd.DataFrame,
        lookback_bars: int = 48,
        min_fvg_atr: float = 0.25,
        min_gap_usd: float = 0.5,
        swing_lookback: int = 3
    ) -> List[Dict[str, Any]]:
        """Order Blocks confirmed by a displacement leg that leaves a Fair Value Gap
        and breaks market structure (BOS).

        `df` must contain CLOSED bars only and an `atr_14` column.

        Bullish OB: the last bearish candle before a bullish displacement whose
        3-candle FVG (low[i] > high[i-2]) is at least `min_fvg_atr` x ATR, and whose
        leg closes above the most recent swing high formed before the OB.
        Bearish OB mirrors it.

        Each OB reports whether it was invalidated (a later close beyond its distal
        edge), mitigated (price traded back into it after the FVG formed) and the
        index of the first touch, so strategies can tell a fresh POI from a used one.
        """
        n = len(df)
        if n < 20 or "atr_14" not in df.columns:
            return []

        opens = df["open"].values.astype(float)
        highs = df["high"].values.astype(float)
        lows = df["low"].values.astype(float)
        closes = df["close"].values.astype(float)
        atrs = df["atr_14"].values.astype(float)
        times = df["timestamp_utc"].astype(str).to_numpy()

        swings = cls.detect_swings(df, lookback=swing_lookback)
        swing_highs = swings["swing_highs"]
        swing_lows = swings["swing_lows"]

        obs: List[Dict[str, Any]] = []
        seen_ob_idx = set()
        start = max(8, n - lookback_bars)

        for i in range(start, n):
            atr = atrs[i] if not np.isnan(atrs[i]) else np.nanmean(atrs[max(0, i - 14):i + 1])
            if not atr or np.isnan(atr):
                continue
            min_gap = max(min_gap_usd, atr * min_fvg_atr)

            for direction in ("BUY", "SELL"):
                if direction == "BUY":
                    gap = lows[i] - highs[i - 2]
                    if gap < min_gap:
                        continue
                    fvg_top, fvg_bottom = lows[i], highs[i - 2]
                    # Last bearish candle before the displacement leg
                    ob_idx = next((j for j in range(i - 2, max(i - 7, 0), -1) if closes[j] < opens[j]), None)
                else:
                    gap = lows[i - 2] - highs[i]
                    if gap < min_gap:
                        continue
                    fvg_top, fvg_bottom = lows[i - 2], highs[i]
                    ob_idx = next((j for j in range(i - 2, max(i - 7, 0), -1) if closes[j] > opens[j]), None)

                if ob_idx is None or (direction, ob_idx) in seen_ob_idx:
                    continue

                # Break of structure: the leg closes beyond the last swing formed
                # (and confirmed) before the order block.
                leg_end = min(i + 3, n - 1)
                leg_closes = closes[ob_idx + 1:leg_end + 1]
                if direction == "BUY":
                    prior = [s for s in swing_highs if s["index"] + swing_lookback < ob_idx + 1]
                    if not prior or leg_closes.max() <= prior[-1]["price"]:
                        continue
                    bos_level = prior[-1]["price"]
                else:
                    prior = [s for s in swing_lows if s["index"] + swing_lookback < ob_idx + 1]
                    if not prior or leg_closes.min() >= prior[-1]["price"]:
                        continue
                    bos_level = prior[-1]["price"]

                ob_high, ob_low = highs[ob_idx], lows[ob_idx]
                ob_open = opens[ob_idx]

                invalidated = False
                first_touch_idx = None
                fvg_filled = False
                for k in range(i + 1, n):
                    if direction == "BUY":
                        if closes[k] < ob_low:
                            invalidated = True
                            break
                        if first_touch_idx is None and lows[k] <= ob_high:
                            first_touch_idx = k
                        if lows[k] <= fvg_bottom:
                            fvg_filled = True
                    else:
                        if closes[k] > ob_high:
                            invalidated = True
                            break
                        if first_touch_idx is None and highs[k] >= ob_low:
                            first_touch_idx = k
                        if highs[k] >= fvg_top:
                            fvg_filled = True

                seen_ob_idx.add((direction, ob_idx))
                obs.append({
                    "direction": direction,
                    "ob_index": int(ob_idx),
                    "ob_time": str(times[ob_idx]),
                    "ob_high": float(ob_high),
                    "ob_low": float(ob_low),
                    "ob_open": float(ob_open),
                    "fvg_top": float(fvg_top),
                    "fvg_bottom": float(fvg_bottom),
                    "fvg_gap": float(gap),
                    "fvg_index": int(i),
                    "bos_level": float(bos_level),
                    "atr": float(atr),
                    "invalidated": invalidated,
                    "mitigated": first_touch_idx is not None,
                    "first_touch_index": first_touch_idx,
                    "fvg_filled": fvg_filled,
                })

        return obs

    @classmethod
    def compute_all_features(cls, df: pd.DataFrame) -> pd.DataFrame:
        """Compute TA, swings, FVG, and append as columns/metadata."""
        res = df.copy()
        res["ema_20"] = cls.calculate_ema(res["close"], 20)
        res["ema_50"] = cls.calculate_ema(res["close"], 50)
        res["ema_200"] = cls.calculate_ema(res["close"], 200)
        res["rsi_14"] = cls.calculate_rsi(res["close"], 14)
        res["atr_14"] = cls.calculate_atr(res, 14)
        return res
