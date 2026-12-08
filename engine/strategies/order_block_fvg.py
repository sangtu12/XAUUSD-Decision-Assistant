import logging
from typing import Dict, Any, List, Optional, Sequence
from datetime import datetime, timezone
import pandas as pd

from config.settings import settings
from engine.session_filter import MarketSessionFilter
from engine.strategies.base import BaseStrategy
from engine.feature_engine import FeatureEngine

logger = logging.getLogger(__name__)

ENTRY_MODES = ("LIMIT", "LIMIT_MID", "MARKET")
HTF_FILTERS = ("any", "both", "h1", "trend", "none")


class OrderBlockFVGStrategy(BaseStrategy):
    """Smart-money Order Block + Fair Value Gap continuation on M5.

    Base requirements:
      1. M5 displacement leg that leaves an FVG >= `min_fvg_atr` x ATR and breaks
         structure (BOS).
      2. The order block (last opposite candle before the leg) is not invalidated
         and is at most `max_age_bars` old.
      3. Higher-timeframe agreement per `htf_filter`:
           any   - H1 bias (close vs EMA50) OR M15 trend regime (default)
           both  - H1 bias AND M15 trend regime
           h1    - H1 bias only
           trend - M15 trend regime only
           none  - no HTF requirement
      4. Stop distance fits the risk engine's MAX_STOP_DISTANCE.
    5. The signal is not created in a session listed in `excluded_sessions`
       (default: the London/New York overlap, the weakest session in the 90-day
       backtest). The time comes from `symbol_info["time_utc"]` when given
       (backtests), else the wall clock.
    Optional filters: `require_discount` (BUY below / SELL above the M15 range
    midpoint) and `require_sweep` (the OB took out the previous 20-bar low/high).

    Entry modes (`entry_modes`):
      LIMIT     - fresh OB: pending limit at the OB proximal edge
      LIMIT_MID - fresh OB: pending limit at the OB midpoint (mean threshold)
      MARKET    - first revisit: the last closed M5 bar tapped the OB and closed back
                  outside it in the trade direction (rejection)

    Exit (`target_r`): with a number (default 1.0) the setup is a single fixed
    target at entry +/- target_r x risk, without TP2/TP3, so the tracker closes
    the whole position there (no breakeven/trailing runner). The plan carries
    `min_risk_reward = target_r` so the risk engine accepts it. A pending limit
    is still cancelled only when price reaches the liquidity target (leg extreme
    or 2R, `cancel_before_fill_price`), not the nearer 1R take profit, which is
    often already behind price when the order is placed. The 90-day
    backtest showed the runner exit (BE 1.2R, trail, TP3) losing on these same
    entries while a fixed 1R was positive in both halves. `target_r=None`
    restores the TP1 liquidity / 3.5R / 5R ladder.

    Every setup carries `meta` (mode, HTF flags, zone, sweep, displacement size,
    age...) so backtests can study which conditions actually carry an edge.
    `mode_fingerprints=True` gives each entry mode its own fingerprint so all
    modes of one OB can be recorded side by side (research only).
    """

    def __init__(
        self,
        entry_modes: Sequence[str] = ("LIMIT",),
        htf_filter: str = "any",
        min_fvg_atr: float = 0.5,
        max_age_bars: int = 48,
        require_discount: bool = False,
        require_sweep: bool = False,
        mode_fingerprints: bool = False,
        excluded_sessions: Sequence[str] = ("LONDON_NY_OVERLAP",),
        target_r: Optional[float] = 1.0,
    ):
        super().__init__(name="OrderBlockFVG", version="0.3")
        unknown = set(entry_modes) - set(ENTRY_MODES)
        if unknown or htf_filter not in HTF_FILTERS:
            raise ValueError(f"Invalid OrderBlockFVG config: modes={entry_modes}, htf={htf_filter}")
        self.entry_modes = tuple(entry_modes)
        self.htf_filter = htf_filter
        self.min_fvg_atr = min_fvg_atr
        self.max_age_bars = max_age_bars
        self.require_discount = require_discount
        self.require_sweep = require_sweep
        self.mode_fingerprints = mode_fingerprints
        self.excluded_sessions = tuple(excluded_sessions)
        if target_r is not None and target_r <= 0:
            raise ValueError(f"target_r must be positive, got {target_r}")
        self.target_r = target_r

    def evaluate(
        self,
        timeframe_dfs: Dict[str, pd.DataFrame],
        regime: Dict[str, Any],
        symbol_info: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        candidates: List[Dict[str, Any]] = []
        df_m5 = timeframe_dfs.get("M5")
        df_m15 = timeframe_dfs.get("M15")
        df_h1 = timeframe_dfs.get("H1")
        if df_m5 is None or df_m15 is None or len(df_m5) < 60 or len(df_m15) < 30:
            return candidates
        if self.excluded_sessions:
            session_name, _, _ = MarketSessionFilter.get_session(
                symbol_info.get("time_utc") or datetime.now(timezone.utc))
            if session_name in self.excluded_sessions:
                return candidates

        closed_m5 = df_m5.iloc[:-1].reset_index(drop=True)  # drop the forming bar
        obs = FeatureEngine.detect_order_blocks(closed_m5, lookback_bars=self.max_age_bars,
                                                min_fvg_atr=self.min_fvg_atr)
        if not obs:
            return candidates

        bid = float(symbol_info.get("bid", closed_m5.iloc[-1]["close"]))
        ask = float(symbol_info.get("ask", bid))
        spread = max(ask - bid, 0.0)
        max_risk = float(settings.MAX_STOP_DISTANCE_POINTS) / 100.0
        last_idx = len(closed_m5) - 1
        lows = closed_m5["low"].to_numpy(dtype=float)
        highs = closed_m5["high"].to_numpy(dtype=float)

        h1_bias = self._h1_bias(df_h1)
        trend = regime.get("trend_regime", "TRANSITION")
        m15_closed = df_m15.iloc[:-1].tail(48)
        m15_mid = (float(m15_closed["high"].max()) + float(m15_closed["low"].min())) / 2.0
        h1_mid = None
        if df_h1 is not None and len(df_h1) > 25:
            h1_closed = df_h1.iloc[:-1].tail(24)
            h1_mid = (float(h1_closed["high"].max()) + float(h1_closed["low"].min())) / 2.0

        for direction in ("BUY", "SELL"):
            # Most recent valid OB in this direction
            pool = [o for o in obs if o["direction"] == direction and not o["invalidated"]]
            if not pool:
                continue
            ob = pool[-1]

            h1_ok = h1_bias == direction
            trend_ok = (direction == "BUY" and trend == "BULLISH_TREND") or \
                       (direction == "SELL" and trend == "BEARISH_TREND")
            if not self._htf_pass(h1_ok, trend_ok):
                continue

            levels = self._build_levels(ob, direction, spread, max_risk)
            if levels is None:
                continue
            proximal, sl = levels

            in_discount = (direction == "BUY" and proximal <= m15_mid) or (direction == "SELL" and proximal >= m15_mid)
            if self.require_discount and not in_discount:
                continue
            swept = self._swept(ob, direction, lows, highs)
            if self.require_sweep and not swept:
                continue

            atr = ob["atr"] or 1.0
            meta = {
                "h1_aligned": h1_ok,
                "trend_aligned": trend_ok,
                "discount": in_discount,
                "h1_discount": None if h1_mid is None else
                    ((direction == "BUY" and proximal <= h1_mid) or (direction == "SELL" and proximal >= h1_mid)),
                "swept_liquidity": swept,
                "fvg_atr": round(ob["fvg_gap"] / atr, 2),
                "ob_size_atr": round((ob["ob_high"] - ob["ob_low"]) / atr, 2),
                "age_bars": last_idx - ob["ob_index"],
                "fvg_filled": ob["fvg_filled"],
                "regime": trend,
                "volatility": regime.get("volatility_regime"),
            }

            confluences = ["BOS + FVG displacement"]
            if h1_ok:
                confluences.append("H1 bias")
            if trend_ok:
                confluences.append("M15 trend")
            if in_discount:
                confluences.append("discount zone" if direction == "BUY" else "premium zone")
            if swept:
                confluences.append("liquidity sweep")
            if not ob["fvg_filled"]:
                confluences.append("FVG belum terisi")

            # Liquidity target: extreme of the displacement leg (the high/low the
            # retracement started from), used as TP1 when it is beyond 2R.
            leg = closed_m5.iloc[ob["ob_index"] + 1:]
            leg_extreme = float(leg["high"].max()) if direction == "BUY" else float(leg["low"].min())
            meta["leg_atr"] = round(abs(leg_extreme - proximal) / atr, 2)

            for mode in self._modes_for(ob, direction, proximal, sl, bid, ask, last_idx, closed_m5, max_risk):
                entry = proximal if mode != "LIMIT_MID" else round((ob["ob_high"] + ob["ob_low"]) / 2.0, 2)
                candidate = self._candidate(ob, direction, mode, entry, sl, bid, ask, confluences,
                                            leg_extreme, dict(meta, mode=mode))
                if candidate:
                    candidates.append(candidate)
                if not self.mode_fingerprints:
                    break  # one signal per OB, like the original behaviour

        return candidates

    def _htf_pass(self, h1_ok: bool, trend_ok: bool) -> bool:
        return {
            "any": h1_ok or trend_ok,
            "both": h1_ok and trend_ok,
            "h1": h1_ok,
            "trend": trend_ok,
            "none": True,
        }[self.htf_filter]

    def _modes_for(self, ob, direction, proximal, sl, bid, ask, last_idx, closed_m5, max_risk) -> List[str]:
        modes: List[str] = []
        if not ob["mitigated"]:
            mid = (ob["ob_high"] + ob["ob_low"]) / 2.0
            for mode, level in (("LIMIT", proximal), ("LIMIT_MID", mid)):
                # Price must still be on the right side of the level for a limit order
                if mode in self.entry_modes and ((direction == "BUY" and ask > level) or (direction == "SELL" and bid < level)):
                    modes.append(mode)
        elif "MARKET" in self.entry_modes and ob["first_touch_index"] == last_idx \
                and self._rejection(closed_m5.iloc[-1], ob, direction):
            live = ask if direction == "BUY" else bid
            if 0 < abs(live - sl) <= max_risk:
                modes.append("MARKET")
        return modes

    @staticmethod
    def _swept(ob: Dict[str, Any], direction: str, lows, highs, lookback: int = 20) -> bool:
        """The OB area ran the stops beyond the previous `lookback` bars' extreme."""
        i = ob["ob_index"]
        start = max(0, i - 2 - lookback)
        if i - 2 <= start:
            return False
        if direction == "BUY":
            return float(lows[max(0, i - 2):i + 1].min()) < float(lows[start:i - 2].min())
        return float(highs[max(0, i - 2):i + 1].max()) > float(highs[start:i - 2].max())

    @staticmethod
    def _h1_bias(df_h1: Optional[pd.DataFrame]) -> Optional[str]:
        if df_h1 is None or len(df_h1) < 50:
            return None
        last = df_h1.iloc[-2]
        ema50 = last.get("ema_50")
        if ema50 is None or pd.isna(ema50):
            return None
        return "BUY" if last["close"] > ema50 else "SELL"

    @staticmethod
    def _build_levels(ob: Dict[str, Any], direction: str, spread: float, max_risk: float):
        """Entry at the OB proximal edge, stop beyond the distal edge.
        When the full candle is too wide for the stop cap, refine to the body
        (open -> wick) as the proximal line."""
        buffer = ob["atr"] * 0.1 + spread
        if direction == "BUY":
            sl = ob["ob_low"] - buffer
            for entry in (ob["ob_high"], ob["ob_open"]):
                if 0 < entry - sl <= max_risk:
                    return round(entry, 2), round(sl, 2)
        else:
            sl = ob["ob_high"] + buffer
            for entry in (ob["ob_low"], ob["ob_open"]):
                if 0 < sl - entry <= max_risk:
                    return round(entry, 2), round(sl, 2)
        return None

    @staticmethod
    def _rejection(bar: pd.Series, ob: Dict[str, Any], direction: str) -> bool:
        o, c = float(bar["open"]), float(bar["close"])
        if direction == "BUY":
            return c > o and c > ob["ob_high"]
        return c < o and c < ob["ob_low"]

    def _candidate(self, ob, direction, mode, entry, sl, bid, ask, confluences, leg_extreme,
                   meta) -> Optional[Dict[str, Any]]:
        sign = 1 if direction == "BUY" else -1
        zone = f"{ob['ob_low']:.2f}-{ob['ob_high']:.2f}"
        fvg = f"{ob['fvg_bottom']:.2f}-{ob['fvg_top']:.2f}"
        rationale = (
            f"M5 {'Bullish' if direction == 'BUY' else 'Bearish'} Order Block {zone} + FVG {fvg}, "
            f"BOS {ob['bos_level']:.2f}. Konfluensi: {', '.join(confluences)}."
        )

        def targets(base: float, risk: float):
            """TP1 = leg extreme (liquidity) or 2R, whichever is further;
            TP2/TP3 keep the 3.5R / 5R ladder but always stay beyond the previous target."""
            if self.target_r is not None:
                return round(base + sign * risk * self.target_r, 2), None, None
            pick = max if direction == "BUY" else min
            tp1 = pick(base + sign * risk * 2.0, leg_extreme)
            tp2 = pick(base + sign * risk * 3.5, tp1 + sign * risk * 1.0)
            tp3 = pick(base + sign * risk * 5.0, tp2 + sign * risk * 1.5)
            return round(tp1, 2), round(tp2, 2), round(tp3, 2)

        fingerprint = f"OBFVG_{direction}_{ob['ob_time'][:16]}"
        if self.mode_fingerprints:
            fingerprint += f"_{mode}"
        setup = {
            "strategy": self.name,
            "direction": direction,
            "fingerprint": fingerprint,
            "confluence_score": len(confluences),
            "meta": meta,
            "poi": {
                "ob_high": ob["ob_high"], "ob_low": ob["ob_low"],
                "fvg_top": ob["fvg_top"], "fvg_bottom": ob["fvg_bottom"],
                "bos_level": ob["bos_level"], "ob_time": ob["ob_time"],
            },
            "market_plan": None,
            "limit_plan": None,
        }

        if mode == "MARKET":
            price = ask if direction == "BUY" else bid
            risk = abs(price - sl)
            if risk <= 0:
                return None
            tp1, tp2, tp3 = targets(price, risk)
            setup["market_plan"] = {
                "entry_type": "MARKET",
                "reference_price": price,
                "entry_price": price,
                "stop_loss": sl,
                "take_profit": tp1,
                "take_profit_2": tp2,
                "take_profit_3": tp3,
                "risk_reward": round(abs(tp1 - price) / risk, 2),
                "invalidation_price": sl,
            }
            self._exit_profile(setup["market_plan"])
            setup["rationale"] = rationale + " Entry: rejection pada retest pertama."
        else:
            risk = abs(entry - sl)
            if risk <= 0:
                return None
            tp1, tp2, tp3 = targets(entry, risk)
            pick = max if direction == "BUY" else min
            cancel_level = round(pick(entry + sign * risk * 2.0, leg_extreme), 2)
            setup["limit_plan"] = {
                "entry_type": "BUY_LIMIT" if direction == "BUY" else "SELL_LIMIT",
                "entry_price": entry,
                "stop_loss": sl,
                "take_profit": tp1,
                "take_profit_2": tp2,
                "take_profit_3": tp3,
                "risk_reward": round(abs(tp1 - entry) / risk, 2),
                "invalidation_price": sl,
            }
            self._exit_profile(setup["limit_plan"])
            setup["limit_plan"]["cancel_before_fill_price"] = cancel_level
            where = "tepi proximal OB" if mode == "LIMIT" else "50% OB (mean threshold)"
            setup["rationale"] = rationale + f" Entry: limit di {where} (belum dimitigasi)."
        if self.target_r is not None:
            setup["rationale"] += f" Exit: target tetap {self.target_r:g}R, tutup penuh di TP."
        return setup

    def _exit_profile(self, plan: Dict[str, Any]) -> None:
        if self.target_r is not None:
            plan["min_risk_reward"] = self.target_r
