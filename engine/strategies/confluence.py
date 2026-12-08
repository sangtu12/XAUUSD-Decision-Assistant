"""Multi-timeframe confluence strategy with an M5 entry trigger.

Trigger (M5, the smallest timeframe used):
  1. Liquidity sweep: an M5 bar trades beyond the lowest low (BUY) / highest
     high (SELL) of the previous `sweep_lookback` bars and that extreme is then
     reclaimed.
  2. Market structure shift (MSS / CHoCH): within `max_mss_bars` after the
     sweep, an M5 bar CLOSES beyond the short-term high (BUY) / low (SELL) that
     led into the sweep. The signal is evaluated on that bar only.
  3. Displacement: the move after the sweep has a body >= 1 ATR or leaves an FVG.

Stop: beyond the sweep extreme + 0.1 ATR + spread.
Entry: LIMIT at 50% of the sweep -> MSS leg (default) or MARKET on the next bar.

Confluence factors (each 0/1, summed into `score`; all recorded in meta):
  h4_bias     H4 close on the trade side of its EMA50
  h1_bias     H1 close on the trade side of its EMA50
  m15_trend   M15 regime not against the trade (no counter-trend)
  discount    entry in the discount (BUY) / premium (SELL) half of the last 24 H1 bars
  key_level   the sweep took a key liquidity level: previous broker-day high/low,
              Asian range high/low or the last H1 swing (within 0.3 ATR-M15)
  killzone    trigger inside the London (08-11) or New York (08-11) local morning
  strong_disp displacement body >= 1.5 ATR or FVG >= 0.5 ATR
  norm_vol    volatility regime NORMAL

A setup is emitted when score >= `min_score`. Thresholds and exits must be
chosen by walk-forward validation, not by a single backtest period.
"""
import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from config.settings import settings
from engine.strategies.base import BaseStrategy

logger = logging.getLogger(__name__)

LONDON = ZoneInfo("Europe/London")
NEW_YORK = ZoneInfo("America/New_York")
FACTORS = ("h4_bias", "h1_bias", "m15_trend", "discount", "key_level", "killzone", "strong_disp", "norm_vol")


class ConfluenceStrategy(BaseStrategy):
    def __init__(
        self,
        min_score: int = 0,
        entry_modes: Sequence[str] = ("LIMIT",),
        target_r: Optional[float] = 1.5,
        sweep_lookback: int = 20,
        max_mss_bars: int = 6,
        mode_fingerprints: bool = False,
    ):
        super().__init__(name="Confluence", version="0.1")
        if set(entry_modes) - {"LIMIT", "MARKET"}:
            raise ValueError(f"Invalid entry modes: {entry_modes}")
        self.min_score = min_score
        self.entry_modes = tuple(entry_modes)
        self.target_r = target_r
        self.sweep_lookback = sweep_lookback
        self.max_mss_bars = max_mss_bars
        self.mode_fingerprints = mode_fingerprints

    # ------------------------------------------------------------------ main
    def evaluate(self, timeframe_dfs: Dict[str, pd.DataFrame], regime: Dict[str, Any],
                 symbol_info: Dict[str, Any]) -> List[Dict[str, Any]]:
        m5 = timeframe_dfs.get("M5")
        m15 = timeframe_dfs.get("M15")
        if m5 is None or m15 is None or len(m5) < self.sweep_lookback + self.max_mss_bars + 20 or len(m15) < 30:
            return []
        closed = m5.iloc[:-1]
        o = closed["open"].to_numpy(dtype=float)
        h = closed["high"].to_numpy(dtype=float)
        l = closed["low"].to_numpy(dtype=float)
        c = closed["close"].to_numpy(dtype=float)
        atr = float(closed["atr_14"].iloc[-1]) if "atr_14" in closed else float(np.mean(h[-14:] - l[-14:]))
        if not atr or np.isnan(atr):
            return []
        bid = float(symbol_info.get("bid", c[-1]))
        ask = float(symbol_info.get("ask", bid))
        spread = max(ask - bid, 0.0)
        now_utc = symbol_info.get("time_utc") or datetime.now(timezone.utc)

        out = []
        for direction in ("BUY", "SELL"):
            trig = self._trigger(direction, o, h, l, c, atr)
            if trig is None:
                continue
            setup = self._build(direction, trig, closed, timeframe_dfs, regime, atr, bid, ask, spread, now_utc)
            out.extend(setup)
        return out

    # --------------------------------------------------------------- trigger
    def _trigger(self, direction, o, h, l, c, atr) -> Optional[Dict[str, Any]]:
        """Sweep -> MSS on the last closed bar. Returns sweep/leg details or None."""
        last = len(c) - 1
        buy = direction == "BUY"
        for s in range(last - 1, max(last - self.max_mss_bars, self.sweep_lookback + 6) - 1, -1):
            window = slice(s - self.sweep_lookback, s)
            if buy:
                liq = float(l[window].min())
                if l[s] >= liq:
                    continue
                ref = float(h[s - 6:s].max())          # short-term high that led into the sweep
                ext = float(l[s:last + 1].min())        # sweep extreme (may extend after s)
                broke_now = c[last] > ref
                broke_before = bool((c[s:last] > ref).any())
                reclaimed = bool((c[s:last + 1] > liq).any())
            else:
                liq = float(h[window].max())
                if h[s] <= liq:
                    continue
                ref = float(l[s - 6:s].min())
                ext = float(h[s:last + 1].max())
                broke_now = c[last] < ref
                broke_before = bool((c[s:last] < ref).any())
                reclaimed = bool((c[s:last + 1] < liq).any())
            if not (broke_now and not broke_before and reclaimed):
                continue
            # The sweep extreme must not be beaten after the sweep bar region (still the low/high of the leg)
            body = np.abs(c[s:last + 1] - o[s:last + 1])
            max_body = float(body.max()) / atr
            fvg = 0.0
            for k in range(s + 2, last + 1):
                gap = (l[k] - h[k - 2]) if buy else (l[k - 2] - h[k])
                fvg = max(fvg, gap)
            if max_body < 1.0 and fvg <= 0:
                return None  # no displacement
            leg_end = float(h[s:last + 1].max()) if buy else float(l[s:last + 1].min())
            return {"sweep_idx": s, "liq": liq, "ext": ext, "ref": ref, "leg_end": leg_end,
                    "body_atr": round(max_body, 2), "fvg_atr": round(fvg / atr, 2), "bars": last - s}
        return None

    # ----------------------------------------------------------------- build
    def _build(self, direction, trig, closed, tfs, regime, atr, bid, ask, spread, now_utc):
        buy = direction == "BUY"
        sign = 1 if buy else -1
        sl = trig["ext"] - sign * (0.1 * atr + spread)
        limit_entry = round((trig["ext"] + trig["leg_end"]) / 2.0, 2)
        factors = self._factors(direction, trig, closed, tfs, regime, limit_entry, now_utc)
        score = sum(1 for f in FACTORS if factors.get(f))
        if score < self.min_score:
            return []
        max_risk = float(settings.MAX_STOP_DISTANCE_POINTS) / 100.0
        meta = dict(factors, score=score, body_atr=trig["body_atr"], fvg_atr=trig["fvg_atr"],
                    mss_bars=trig["bars"], regime=regime.get("trend_regime"),
                    volatility=regime.get("volatility_regime"))
        t = str(closed["timestamp_utc"].iloc[-1])[:16]
        base_fp = f"CONF_{direction}_{t}"
        rationale = (f"M5 sweep {'low' if buy else 'high'} {trig['liq']:.2f} -> MSS "
                     f"{'above' if buy else 'below'} {trig['ref']:.2f}; skor konfluensi {score}/{len(FACTORS)} "
                     f"({', '.join(f for f in FACTORS if factors.get(f)) or '-'}).")
        setups = []
        for mode in self.entry_modes:
            if mode == "MARKET":
                entry = ask if buy else bid
            else:
                entry = limit_entry
                if (buy and entry >= ask) or (not buy and entry <= bid):
                    continue
            entry, sl_r = round(entry, 2), round(sl, 2)
            risk = (entry - sl_r) * sign
            if risk <= 0 or risk > max_risk:
                continue
            tr = self.target_r or 2.0
            # Round the target away from entry so RR never falls below tr by a cent
            raw_tp = entry + sign * risk * tr
            tp = (math.ceil(raw_tp * 100 - 1e-6) if buy else math.floor(raw_tp * 100 + 1e-6)) / 100.0
            plan = {
                "entry_type": "MARKET" if mode == "MARKET" else ("BUY_LIMIT" if buy else "SELL_LIMIT"),
                "reference_price": entry,
                "entry_price": round(entry, 2),
                "stop_loss": round(sl, 2),
                "take_profit": tp,
                "take_profit_2": None,
                "take_profit_3": None,
                "risk_reward": tr,
                "min_risk_reward": tr,
                "invalidation_price": round(sl, 2),
            }
            if mode == "LIMIT":
                # Pending order counts as played out once price runs 2R away without filling
                plan["cancel_before_fill_price"] = round(entry + sign * risk * max(2.0, tr), 2)
            setups.append({
                "strategy": self.name,
                "direction": direction,
                "fingerprint": base_fp + (f"_{mode}" if self.mode_fingerprints else ""),
                "confluence_score": score,
                "meta": dict(meta, mode=mode, risk_usd=round(risk, 2)),
                "market_plan": plan if mode == "MARKET" else None,
                "limit_plan": plan if mode == "LIMIT" else None,
                "rationale": rationale + (" Entry: market." if mode == "MARKET" else " Entry: limit 50% leg."),
            })
            if not self.mode_fingerprints:
                break
        return setups

    # --------------------------------------------------------------- factors
    def _factors(self, direction, trig, closed, tfs, regime, entry, now_utc) -> Dict[str, Any]:
        buy = direction == "BUY"
        f: Dict[str, Any] = {}

        def bias(df):
            if df is None or len(df) < 52:
                return None
            row = df.iloc[-2]
            ema = row.get("ema_50")
            if ema is None or pd.isna(ema):
                return None
            return (row["close"] > ema) == buy

        f["h4_bias"] = bool(bias(tfs.get("H4")))
        f["h1_bias"] = bool(bias(tfs.get("H1")))
        trend = regime.get("trend_regime")
        f["m15_trend"] = not ((buy and trend == "BEARISH_TREND") or (not buy and trend == "BULLISH_TREND"))
        f["norm_vol"] = regime.get("volatility_regime") == "NORMAL"
        f["strong_disp"] = trig["body_atr"] >= 1.5 or trig["fvg_atr"] >= 0.5

        h1 = tfs.get("H1")
        f["discount"] = False
        if h1 is not None and len(h1) > 25:
            rng = h1.iloc[-25:-1]
            mid = (float(rng["high"].max()) + float(rng["low"].min())) / 2.0
            f["discount"] = entry <= mid if buy else entry >= mid

        f["key_level"], f["key_level_name"] = self._key_level(direction, trig, tfs)
        f["killzone"], f["session_local"] = self._killzone(now_utc)
        return f

    @staticmethod
    def _key_level(direction, trig, tfs):
        """Did the sweep take a key liquidity level (within 0.3 ATR-M15)?"""
        buy = direction == "BUY"
        m15, h1 = tfs.get("M15"), tfs.get("H1")
        tol = 0.3 * float(m15["atr_14"].iloc[-2]) if m15 is not None and "atr_14" in m15 else 1.0
        levels = {}
        if h1 is not None and len(h1) > 30:
            hc = h1.iloc[:-1]
            day = pd.to_datetime(hc["timestamp_utc"]).dt.date
            today = day.iloc[-1]
            prev = hc[day < today]
            if len(prev):
                pday = prev[pd.to_datetime(prev["timestamp_utc"]).dt.date == pd.to_datetime(prev["timestamp_utc"]).dt.date.iloc[-1]]
                levels["PDL" if buy else "PDH"] = float(pday["low"].min()) if buy else float(pday["high"].max())
            asia = hc[(day == today) & (pd.to_datetime(hc["timestamp_utc"]).dt.hour < 9)]
            if len(asia) >= 3:
                levels["ASIA_LOW" if buy else "ASIA_HIGH"] = float(asia["low"].min()) if buy else float(asia["high"].max())
            # last confirmed H1 fractal swing (2 bars each side)
            hl = hc["low"].to_numpy(float) if buy else hc["high"].to_numpy(float)
            for i in range(len(hl) - 3, 2, -1):
                win = hl[i - 2:i + 3]
                if (buy and hl[i] == win.min()) or (not buy and hl[i] == win.max()):
                    levels["H1_SWING"] = float(hl[i])
                    break
        ext = trig["ext"]
        for name, lvl in levels.items():
            # swept through the level (beyond it) but not far past it
            taken = (ext <= lvl + tol) if buy else (ext >= lvl - tol)
            near = abs(ext - lvl) <= 3 * tol
            if taken and near:
                return True, name
        return False, None

    @staticmethod
    def _killzone(now_utc):
        t = pd.Timestamp(now_utc)
        if t.tzinfo is None:
            t = t.tz_localize("UTC")
        lon = t.tz_convert(LONDON)
        ny = t.tz_convert(NEW_YORK)
        if 8 <= lon.hour < 11:
            return True, "LONDON_KZ"
        if 8 <= ny.hour < 11:
            return True, "NY_KZ"
        return False, None
