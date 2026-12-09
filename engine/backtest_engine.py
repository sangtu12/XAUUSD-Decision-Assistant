"""Event-driven historical backtest that mirrors the live pipeline.

Two stages:
  1. generate_signals(): at the close of every M5 bar, rebuild exactly what the
     live monitoring loop would see, run the same strategies, EntryPlanner and
     RiskEngine gates, and record every order that would have been published.
  2. simulate(): execute that order list bar by bar under an ExitPolicy.
Entries do not depend on exit management, so one (slow) signal pass can be
replayed under many exit policies in seconds.

No lookahead:
  * Strategies only receive closed bars plus a synthetic "forming" bar.
  * The forming M15/H1/H4 bar is rebuilt from the M5 bars that have closed so
    far, never from the final OHLC of that higher-timeframe bar.
  * An order created at the close of bar i is first processed on bar i+1.

Execution model (pessimistic where the bar is ambiguous):
  * MT5 bars are bid prices; ask = bid + that bar's spread.
  * Market orders fill at the signal price plus slippage.
  * Limit orders fill when ask (BUY) / bid (SELL) touches the limit, expire
    `limit_lifetime_bars` x 5 minutes after the signal (wall clock, as live), and
    are cancelled if TP1 trades before the fill.
  * If a bar reaches both the stop and a target, the stop is assumed first.
  * Breakeven / trailing / partial moves react to a bar's extreme from the next
    bar on.
  * Stop exits pay slippage; gaps through the stop fill at the open.
"""
import logging
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from config.settings import settings
from collector.news_filter import NewsFilter
from engine.entry_planner import EntryPlanner
from engine.feature_engine import FeatureEngine
from engine.regime_detector import RegimeDetector
from engine.risk_engine import RiskEngine
from engine.session_filter import MarketSessionFilter
from engine.strategies.registry import build_strategies

logger = logging.getLogger(__name__)

TF_MINUTES = {"M5": 5, "M15": 15, "H1": 60, "H4": 240}
OHLC = ["open", "high", "low", "close"]

# Lifecycle rules shared with services/signal_tracker.py
BREAKEVEN_TRIGGER_R = 1.2
TRAILING_STEPS = ((3.0, 1.5), (4.5, 3.0))  # (reached R, lock R)
INVALID_SETUP_MAX_R = 0.3
TRAIL_PROFIT_MIN_R = 1.0
WIN_OUTCOMES = ("TP_HIT", "TP3_HIT", "TRAIL_EXIT", "PARTIAL_TP")


@dataclass(frozen=True)
class ExitPolicy:
    """How an open position is managed and closed.

    target:           "tp1" | "tp2" | "tp3" (falls back to TP1 when absent) | "r" (fixed R)
    target_r:         R multiple for target="r"
    partial_fraction: share of the position closed at TP1 when the final target is beyond TP1
    breakeven_r:      move the stop to entry + spread at this R (None = never)
    be_after_partial: move the stop to breakeven as soon as the partial is taken
    trailing:         lock +1.5R at +3R and +3R at +4.5R
    """
    name: str = "live"
    target: str = "tp3"
    target_r: Optional[float] = None
    partial_fraction: float = 0.0
    breakeven_r: Optional[float] = BREAKEVEN_TRIGGER_R
    be_after_partial: bool = True
    trailing: bool = True


LIVE_POLICY = ExitPolicy()


class _Frame:
    """Feature-enriched timeframe with fast lookup of closed bars at a time T."""

    def __init__(self, df: pd.DataFrame, minutes: int):
        df = df.sort_values("timestamp_utc").reset_index(drop=True)
        self.df = FeatureEngine.compute_all_features(df)
        self.open_ts = self.df["timestamp_utc"].to_numpy(dtype="datetime64[ns]")
        self.close_ts = self.open_ts + np.timedelta64(minutes, "m")
        self.columns = list(self.df.columns)

    def closed_count(self, t: np.datetime64) -> int:
        return int(np.searchsorted(self.close_ts, t, side="right"))


class HistoricalBacktestEngine:
    def __init__(self, strategies: Optional[List[Any]] = None):
        # Default: the same strategies the live loop runs (ENABLED_STRATEGIES)
        self.strategies = strategies or build_strategies()

    def run_backtest(
        self,
        timeframe_dfs: Dict[str, pd.DataFrame],
        initial_balance_usd: float = 10000.0,
        risk_per_trade_pct: float = 1.0,
        enable_breakeven: bool = True,
        enable_trailing_runner: bool = True,
        point: float = 0.01,
        slippage_usd: float = 0.10,
        limit_lifetime_bars: Optional[int] = None,
        apply_session_gate: bool = True,
        apply_news_gate: bool = True,
        to_utc: Optional[Callable[[pd.Series], pd.Series]] = None,
        start_time: Optional[pd.Timestamp] = None,
        window_bars: int = 300,
        default_spread_points: float = 35.0,
        exit_policy: Optional[ExitPolicy] = None,
    ) -> Dict[str, Any]:
        """Generate signals and simulate them in one go.

        `timeframe_dfs` holds raw OHLC frames (M5 required) with `timestamp_utc`
        in broker time; `to_utc` converts those timestamps to real UTC for the
        session/news gates and reporting (identity when None). Bars before
        `start_time` are used for indicator warm-up only. Without `exit_policy`
        the live management is used, adjusted by the two enable_* flags.
        """
        signals = self.generate_signals(
            timeframe_dfs, point=point, apply_session_gate=apply_session_gate,
            apply_news_gate=apply_news_gate, to_utc=to_utc, start_time=start_time,
            window_bars=window_bars, default_spread_points=default_spread_points)
        if "error" in signals:
            return signals
        policy = exit_policy or replace(
            LIVE_POLICY,
            breakeven_r=LIVE_POLICY.breakeven_r if enable_breakeven else None,
            trailing=enable_trailing_runner)
        return self.simulate(signals, policy, initial_balance_usd, risk_per_trade_pct,
                             slippage_usd, limit_lifetime_bars)

    # ------------------------------------------------------------ stage 1: signals
    def generate_signals(
        self,
        timeframe_dfs: Dict[str, pd.DataFrame],
        point: float = 0.01,
        apply_session_gate: bool = True,
        apply_news_gate: bool = True,
        to_utc: Optional[Callable[[pd.Series], pd.Series]] = None,
        start_time: Optional[pd.Timestamp] = None,
        window_bars: int = 300,
        default_spread_points: float = 35.0,
    ) -> Dict[str, Any]:
        """Replay the live decision pipeline over history and return every order it
        would have published, plus the M5 price path needed to simulate them."""
        if timeframe_dfs.get("M5") is None or len(timeframe_dfs["M5"]) < 60:
            return {"error": "INSUFFICIENT_M5_DATA"}

        frames = {tf: _Frame(df, TF_MINUTES[tf]) for tf, df in timeframe_dfs.items()
                  if df is not None and len(df) > 0 and tf in TF_MINUTES}
        m5 = frames["M5"]
        n = len(m5.df)
        o, h, l, c = (m5.df[col].to_numpy(dtype=float) for col in OHLC)
        spread_pts = m5.df["spread"].to_numpy(dtype=float) if "spread" in m5.df else np.full(n, default_spread_points)
        spread = np.where(np.isnan(spread_pts), default_spread_points, spread_pts) * point

        utc_series = to_utc(m5.df["timestamp_utc"]) if to_utc else _as_utc(m5.df["timestamp_utc"])
        m5_utc_close = list((utc_series + pd.Timedelta(minutes=5)).dt.to_pydatetime())

        start_idx = 60
        if start_time is not None:
            start_idx = max(start_idx, int(np.searchsorted(m5.open_ts, np.datetime64(_naive(start_time), "ns"))))

        gates: Counter = Counter()
        fingerprints: set = set()
        orders: List[Dict[str, Any]] = []
        for i in range(start_idx, n - 1):
            self._decide(frames, i, o[i + 1], spread[i], m5_utc_close[i], window_bars,
                         apply_session_gate, apply_news_gate, gates, fingerprints, orders)

        return {
            "orders": orders,
            "gates": gates,
            "bars": {"open": o, "high": h, "low": l, "close": c, "spread": spread, "utc_close": m5_utc_close},
            "start_idx": start_idx,
            "data": {
                "m5_bars_simulated": max(n - start_idx, 0),
                "start_utc": str(utc_series.iloc[start_idx]) if start_idx < n else None,
                "end_utc": str(utc_series.iloc[-1]),
            },
            "gates_applied": {"session": apply_session_gate, "news": apply_news_gate},
        }

    def _decide(self, frames, i, next_open, spr, t_utc, window_bars,
                apply_session_gate, apply_news_gate, gates, fingerprints, orders):
        session_name, session_active, _ = MarketSessionFilter.get_session(t_utc)
        if apply_session_gate and settings.SESSION_FILTER_ENABLED and not session_active:
            gates["SKIPPED_OFF_SESSION_BARS"] += 1
            return

        m5 = frames["M5"]
        t_close = m5.close_ts[i]
        bid, ask = float(next_open), float(next_open) + spr
        market = {"bid": bid, "ask": ask, "spread": round(spr * 100), "time_utc": t_utc}

        views = {"M5": _with_forming(m5, i + 1, window_bars, m5.open_ts[i + 1], next_open, None)}
        for tf, fr in frames.items():
            if tf == "M5":
                continue
            k = fr.closed_count(t_close)
            if k < 30:
                continue
            views[tf] = _with_forming(fr, k, window_bars, _forming_open(fr, k, t_close), next_open, (m5, i, t_close))
        if "M15" not in views:
            return

        regime = RegimeDetector.classify(views["M15"])
        for strat in self.strategies:
            try:
                setups = strat.evaluate(views, regime, market)
            except Exception as e:  # a strategy bug must not kill the run
                gates[f"STRATEGY_ERROR_{strat.name}"] += 1
                logger.debug(f"Strategy {strat.name} failed at bar {i}: {e}")
                continue
            for setup in setups:
                gates["CANDIDATES"] += 1
                plan = EntryPlanner.choose_entry(deepcopy(setup), market)
                if not plan:
                    gates["NO_VALID_ENTRY"] += 1
                    continue
                ok, reason = RiskEngine.validate_plan(plan, market, regime, at_time=t_utc,
                                                      check_session=apply_session_gate,
                                                      check_news=apply_news_gate)
                if not ok:
                    gates[reason.split(":")[0]] += 1
                    continue
                fp = setup.get("fingerprint")
                if fp in fingerprints:
                    gates["DUPLICATE"] += 1
                    continue
                fingerprints.add(fp)
                gates["PUBLISHED"] += 1
                orders.append({
                    "strategy": setup.get("strategy"),
                    "fingerprint": fp,
                    "direction": setup.get("direction"),
                    "entry_type": plan["selected_type"],
                    "entry": float(plan["entry_price"]),
                    "sl": float(plan["stop_loss"]),
                    "tp1": float(plan["take_profit"]),
                    "tp2": _f(plan.get("take_profit_2")),
                    "tp3": _f(plan.get("take_profit_3")),
                    "cancel_level": _f(plan.get("cancel_before_fill_price")),
                    "created_idx": i,
                    "signal_time": t_utc,
                    "session": session_name,
                    "confluence_score": setup.get("confluence_score"),
                    "meta": setup.get("meta") or {},
                })

    # --------------------------------------------------------- stage 2: execution
    def simulate(
        self,
        signals: Dict[str, Any],
        exit_policy: ExitPolicy = LIVE_POLICY,
        initial_balance_usd: float = 10000.0,
        risk_per_trade_pct: float = 1.0,
        slippage_usd: float = 0.10,
        limit_lifetime_bars: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Execute a signal set bar by bar under one exit policy."""
        lifetime = int(limit_lifetime_bars or settings.DEFAULT_MAX_LIFETIME_BARS_M5)
        b = signals["bars"]
        n = len(b["open"])
        by_bar: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for od in signals["orders"]:
            by_bar[od["created_idx"]].append(od)

        state = _State(initial_balance_usd, risk_per_trade_pct, exit_policy)
        news = bool(signals.get("gates_applied", {}).get("news", False))
        for i in range(signals["start_idx"], n):
            bar = _Bar(i, b["open"][i], b["high"][i], b["low"][i], b["close"][i], b["spread"][i], b["utc_close"][i])
            self._process_orders(state, bar, slippage_usd, lifetime, news)
            self._process_trades(state, bar, slippage_usd)
            for od in by_bar.get(i, ()):
                if od["entry_type"] == "MARKET":
                    sign = 1 if od["direction"] == "BUY" else -1
                    state.open_trade(od, fill=od["entry"] + sign * slippage_usd, fill_idx=i,
                                     fill_time=od["signal_time"])
                else:
                    state.counts["limit_orders"] += 1
                    state.pending.append(od)

        state.gates = signals["gates"]
        applied = signals.get("gates_applied", {})
        return _report(state, initial_balance_usd, signals["data"], {
            "execution": "pessimistic intrabar (stop before target), bid bars + per-bar spread",
            "exit_policy": asdict(exit_policy),
            "slippage_usd": slippage_usd,
            "limit_lifetime_bars": lifetime,
            "session_gate": applied.get("session", True),
            "news_gate": ("high-impact USD calendar where stored, NFP rule fallback (same as live RiskEngine)"
                          if applied.get("news", True) else False),
            "risk_per_trade_pct": risk_per_trade_pct,
        })

    @staticmethod
    def _process_orders(state, bar, slippage, lifetime, news=False):
        still = []
        # Like SignalTracker: pending limits are cancelled when a news blackout starts
        if news and state.pending and NewsFilter.is_news_blackout(check_time=bar.time_utc - timedelta(minutes=5))[0]:
            state.counts["limit_cancelled_news"] += len(state.pending)
            state.pending = []
            return
        for od in state.pending:
            # Wall-clock lifetime like the live Signal.expires_at (bars stop counting over weekends)
            if bar.time_utc - timedelta(minutes=5) >= od["signal_time"] + timedelta(minutes=5 * lifetime):
                state.counts["limit_expired_lifetime"] += 1
                continue
            buy = od["direction"] == "BUY"
            touched = (bar.low + bar.spread <= od["entry"]) if buy else (bar.high >= od["entry"])
            if touched:
                fill = min(od["entry"], bar.open + bar.spread) if buy else max(od["entry"], bar.open)
                state.counts["limit_filled"] += 1
                tr = state.open_trade(od, fill=fill, fill_idx=bar.idx, fill_time=bar.time_utc)
                # Same-bar stop check (pessimistic); targets wait for the next bar
                if tr and ((buy and bar.low <= tr["stop"]) or (not buy and bar.high + bar.spread >= tr["stop"])):
                    state.close_trade(tr, tr["stop"] - (slippage if buy else -slippage), bar, "STOP")
                continue
            cancel = od.get("cancel_level") or od["tp1"]  # same rule as SignalTracker
            tp_first = (bar.high >= cancel) if buy else (bar.low + bar.spread <= cancel)
            if tp_first:
                state.counts["limit_expired_tp_first"] += 1
                continue
            still.append(od)
        state.pending = still

    @staticmethod
    def _process_trades(state, bar, slippage):
        pol = state.policy
        for tr in list(state.trades_open):
            if tr["fill_idx"] == bar.idx:
                continue  # filled on this bar; already stop-checked
            buy = tr["direction"] == "BUY"
            sign = 1 if buy else -1
            risk = tr["risk"]
            if buy:
                adverse_hit = bar.low <= tr["stop"]
                exit_px = min(tr["stop"], bar.open) - slippage
                best = bar.high
            else:
                adverse_hit = bar.high + bar.spread >= tr["stop"]
                exit_px = max(tr["stop"], bar.open + bar.spread) + slippage
                best = bar.low + bar.spread

            if adverse_hit:
                state.close_trade(tr, exit_px, bar, "STOP")
                continue

            def reached(level):
                return level is not None and ((buy and best >= level) or (not buy and best <= level))

            tr["max_r"] = max(tr["max_r"], sign * (best - tr["fill"]) / risk)
            for key in ("tp1", "tp2"):
                if reached(tr[key]):
                    tr[f"{key}_reached"] = True

            if reached(tr["target"]):
                state.close_trade(tr, tr["target"], bar, "TARGET")
                continue

            if tr["partial_open"] and reached(tr["tp1"]):
                frac = state.policy.partial_fraction
                tr["realized_r"] += frac * sign * (tr["tp1"] - tr["fill"]) / risk
                tr["remaining"] -= frac
                tr["partial_open"] = False
                if pol.be_after_partial:
                    tr["stop"] = _better(tr["stop"], tr["fill"] + sign * bar.spread, buy)
                    tr["be_set"] = True

            # Stop management for the next bar
            if pol.breakeven_r is not None and not tr["be_set"] and tr["max_r"] >= pol.breakeven_r:
                tr["stop"] = _better(tr["stop"], tr["fill"] + sign * bar.spread, buy)
                tr["be_set"] = True
            if pol.trailing:
                for reach, lock in TRAILING_STEPS:
                    if tr["max_r"] >= reach:
                        tr["stop"] = _better(tr["stop"], tr["fill"] + sign * risk * lock, buy)


# ---------------------------------------------------------------------- helpers
class _Bar:
    __slots__ = ("idx", "open", "high", "low", "close", "spread", "time_utc")

    def __init__(self, idx, o, h, l, c, spread, time_utc):
        self.idx, self.open, self.high, self.low, self.close = idx, o, h, l, c
        self.spread, self.time_utc = spread, time_utc


class _State:
    def __init__(self, balance, risk_pct, policy: ExitPolicy = LIVE_POLICY):
        self.equity = balance
        self.peak = balance
        self.max_dd_pct = 0.0
        self.cum_r = 0.0
        self.peak_r = 0.0
        self.max_dd_r = 0.0
        self.risk_pct = risk_pct
        self.policy = policy
        self.pending: List[Dict[str, Any]] = []
        self.trades_open: List[Dict[str, Any]] = []
        self.trades_closed: List[Dict[str, Any]] = []
        self.gates: Counter = Counter()
        self.counts: Counter = Counter()

    def _target(self, order, fill, risk):
        pol, sign = self.policy, (1 if order["direction"] == "BUY" else -1)
        if pol.target == "r":
            return fill + sign * risk * float(pol.target_r)
        if pol.target == "tp1":
            return order["tp1"]
        if pol.target == "tp2":
            return order["tp2"] if order["tp2"] is not None else order["tp1"]
        return order["tp3"] if order["tp3"] is not None else order["tp1"]

    def open_trade(self, order, fill, fill_idx, fill_time):
        risk = abs(fill - order["sl"])
        if risk <= 0:
            return None
        sign = 1 if order["direction"] == "BUY" else -1
        target = self._target(order, fill, risk)
        tr = dict(order)
        tr.update({
            "fill": fill, "fill_idx": fill_idx, "fill_time": fill_time, "risk": risk,
            "stop": order["sl"], "max_r": 0.0, "be_set": False, "target": target,
            "tp1_reached": False, "tp2_reached": False,
            "realized_r": 0.0, "remaining": 1.0,
            # A partial at TP1 only makes sense when the final target lies beyond it
            "partial_open": self.policy.partial_fraction > 0 and sign * (target - order["tp1"]) > 0,
            "risk_usd": self.equity * self.risk_pct / 100.0,
        })
        self.trades_open.append(tr)
        return tr

    def close_trade(self, tr, exit_px, bar, kind):
        buy = tr["direction"] == "BUY"
        leg_r = ((exit_px - tr["fill"]) if buy else (tr["fill"] - exit_px)) / tr["risk"]
        r = tr["realized_r"] + tr["remaining"] * leg_r
        if kind == "TARGET":
            outcome = "TP3_HIT" if tr["target"] == tr.get("tp3") else "TP_HIT"
        elif tr["remaining"] < 1.0:
            outcome = "PARTIAL_TP"
        elif not tr["be_set"]:
            outcome = "SL_HIT"
        elif leg_r >= TRAIL_PROFIT_MIN_R:
            outcome = "TRAIL_EXIT"
        else:
            outcome = "BREAKEVEN"
        validity = "INVALID_SETUP" if outcome == "SL_HIT" and tr["max_r"] < INVALID_SETUP_MAX_R else "VALID_SETUP"

        pnl = tr["risk_usd"] * r
        self.equity += pnl
        self.peak = max(self.peak, self.equity)
        self.max_dd_pct = max(self.max_dd_pct, (self.peak - self.equity) / self.peak * 100.0)
        self.cum_r += r
        self.peak_r = max(self.peak_r, self.cum_r)
        self.max_dd_r = max(self.max_dd_r, self.peak_r - self.cum_r)

        self.trades_open.remove(tr)
        self.trades_closed.append({
            "trade_num": len(self.trades_closed) + 1,
            "strategy": tr["strategy"],
            "direction": tr["direction"],
            "entry_type": tr["entry_type"],
            "session": tr["session"],
            "confluence_score": tr.get("confluence_score"),
            "meta": tr.get("meta") or {},
            "signal_time": str(tr["signal_time"]),
            "entry_time": str(tr["fill_time"]),
            "exit_time": str(bar.time_utc),
            "bars_held": bar.idx - tr["fill_idx"],
            "entry_price": round(float(tr["fill"]), 2),
            "stop_loss": round(float(tr["sl"]), 2),
            "exit_price": round(float(exit_px), 2),
            "outcome": outcome,
            "validity": validity,
            "max_r": round(float(tr["max_r"]), 2),
            "tp1_reached": tr["tp1_reached"],
            "r_achieved": round(float(r), 2),
            "pnl_usd": round(float(pnl), 2),
            "equity": round(float(self.equity), 2),
        })


def _stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(trades)
    if total == 0:
        return {"trades": 0, "win_rate_pct": 0.0, "net_r": 0.0, "avg_r": 0.0, "profit_factor": 0.0}
    rs = [t["r_achieved"] for t in trades]
    wins = [t for t in trades if t["outcome"] in WIN_OUTCOMES]
    gp = sum(r for r in rs if r > 0)
    gl = abs(sum(r for r in rs if r < 0))
    return {
        "trades": total,
        "win_rate_pct": round(len(wins) / total * 100.0, 2),
        "net_r": round(sum(rs), 2),
        "avg_r": round(sum(rs) / total, 3),
        "profit_factor": round(gp / gl, 2) if gl > 0 else (round(gp, 2) if gp > 0 else 0.0),
    }


def _report(state: _State, balance: float, data_info: Dict[str, Any], assumptions: Dict[str, Any]) -> Dict[str, Any]:
    trades = state.trades_closed
    overall = _stats(trades)
    groups: Dict[str, Dict[str, List]] = {"strategy": defaultdict(list), "session": defaultdict(list),
                                          "direction": defaultdict(list), "entry_type": defaultdict(list)}
    for t in trades:
        for key in groups:
            groups[key][t[key]].append(t)

    limits = state.counts["limit_orders"]
    return {
        # Keys consumed by the dashboard
        "total_trades": overall["trades"],
        "win_rate_pct": overall["win_rate_pct"],
        "tp_hits": sum(1 for t in trades if t["outcome"] in WIN_OUTCOMES),
        "sl_hits": sum(1 for t in trades if t["outcome"] == "SL_HIT"),
        "breakeven_count": sum(1 for t in trades if t["outcome"] == "BREAKEVEN"),
        "valid_setups_pct": round(sum(1 for t in trades if t["validity"] == "VALID_SETUP") / len(trades) * 100.0, 2) if trades else 0.0,
        "profit_factor": overall["profit_factor"],
        "net_r": overall["net_r"],
        "avg_r_per_trade": overall["avg_r"],
        "max_drawdown_pct": round(state.max_dd_pct, 2),
        "max_drawdown_r": round(state.max_dd_r, 2),
        "final_equity_usd": round(state.equity, 2),
        "return_pct": round((state.equity - balance) / balance * 100.0, 2),
        "recent_trades": trades[-50:],
        # Breakdowns
        "by_strategy": {k: _stats(v) for k, v in groups["strategy"].items()},
        "by_session": {k: _stats(v) for k, v in groups["session"].items()},
        "by_direction": {k: _stats(v) for k, v in groups["direction"].items()},
        "by_entry_type": {k: _stats(v) for k, v in groups["entry_type"].items()},
        "orders": {
            "limit_orders": limits,
            "limit_filled": state.counts["limit_filled"],
            "limit_fill_rate_pct": round(state.counts["limit_filled"] / limits * 100.0, 2) if limits else 0.0,
            "limit_expired_lifetime": state.counts["limit_expired_lifetime"],
            "limit_expired_tp_first": state.counts["limit_expired_tp_first"],
            "limit_cancelled_news": state.counts["limit_cancelled_news"],
            "pending_at_end": len(state.pending),
            "open_trades_at_end": len(state.trades_open),
        },
        "gate_stats": dict(state.gates.most_common()),
        "data": data_info,
        "assumptions": assumptions,
    }


def _with_forming(fr: _Frame, k: int, window: int, forming_open, next_open: float, m5_ctx) -> pd.DataFrame:
    """Closed bars [k-window, k) plus a synthetic forming bar."""
    closed = fr.df.iloc[max(0, k - window):k]
    if m5_ctx is None:
        fo = fh = fl = fc = next_open  # a new M5 bar that has just opened
    else:
        m5, i, t_close = m5_ctx
        lo = int(np.searchsorted(m5.open_ts, forming_open, side="left"))
        if lo <= i:
            seg = m5.df.iloc[lo:i + 1]
            fo, fh, fl, fc = float(seg["open"].iloc[0]), float(seg["high"].max()), float(seg["low"].min()), float(seg["close"].iloc[-1])
        else:
            fo = fh = fl = fc = next_open
    row = {col: np.nan for col in fr.columns}
    row.update({"timestamp_utc": pd.Timestamp(forming_open).tz_localize(fr.df["timestamp_utc"].dt.tz)
                if fr.df["timestamp_utc"].dt.tz is not None else pd.Timestamp(forming_open),
                "open": fo, "high": fh, "low": fl, "close": fc})
    return pd.concat([closed, pd.DataFrame([row], columns=fr.columns)], ignore_index=True)


def _forming_open(fr: _Frame, k: int, t_close: np.datetime64) -> np.datetime64:
    """Open time of the higher-timeframe bar in progress at time t_close."""
    if k < len(fr.open_ts) and fr.open_ts[k] <= t_close:
        return fr.open_ts[k]
    return t_close


def _as_utc(ts: pd.Series) -> pd.Series:
    return ts.dt.tz_convert("UTC") if ts.dt.tz is not None else ts.dt.tz_localize("UTC")


def _naive(t) -> datetime:
    t = pd.Timestamp(t)
    return (t.tz_convert(None) if t.tzinfo else t).to_pydatetime()


def _better(current: float, candidate: float, buy: bool) -> float:
    return max(current, candidate) if buy else min(current, candidate)


def _f(v) -> Optional[float]:
    return None if v is None else float(v)
