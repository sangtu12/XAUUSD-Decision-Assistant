"""Which strategies run live and in the dashboard backtest.

`ENABLED_STRATEGIES` (.env, comma separated, or "all") picks them by name.
The default runs only Confluence: its pre-registered rule (LIMIT, risk <= $5,
1.5R) was positive in all 6 quarters of 16 months of M5 history (+18.7R, PF 1.37,
not yet statistically significant). OrderBlockFVG looked good on 90 days but lost
over 180 days (-6.6R, out-of-sample failure); TrendFollowing, LiquiditySweepReversal
and BreakoutRetest failed the out-of-sample check as well.
"""
import logging
from typing import Iterable, List, Optional

from config.settings import settings
from engine.strategies.breakout_retest import BreakoutRetestStrategy
from engine.strategies.confluence import ConfluenceStrategy
from engine.strategies.liquidity_sweep import LiquiditySweepStrategy
from engine.strategies.order_block_fvg import OrderBlockFVGStrategy
from engine.strategies.trend_following import TrendFollowingStrategy

logger = logging.getLogger(__name__)

STRATEGY_INFO = {
    "TrendFollowing": ("Trend Following", "H4/H1 bias filter + M15 EMA 20/50 pullback + M5 trigger confirmation."),
    "LiquiditySweepReversal": ("Liquidity Sweep", "M15 Swing High/Low liquidity pool breach + M5 MSS/CHoCH reclaim."),
    "BreakoutRetest": ("Breakout & Retest", "H1 Key S/R displacement close + M15 retest rejection."),
    "OrderBlockFVG": ("Order Block + FVG", "M5 OB + FVG >= 0.5 ATR, limit di tepi OB, tanpa sesi overlap, target tetap 1R."),
    "Confluence": ("Confluence Sweep + MSS", "M5 sweep likuiditas -> MSS + displacement, limit 50% leg, skor konfluensi H4/H1/M15, target 1.5R."),
}

STRATEGY_FACTORIES = {
    "TrendFollowing": TrendFollowingStrategy,
    "LiquiditySweepReversal": LiquiditySweepStrategy,
    "BreakoutRetest": BreakoutRetestStrategy,
    "OrderBlockFVG": OrderBlockFVGStrategy,
    "Confluence": ConfluenceStrategy,
}


def parse_names(spec: Optional[str]) -> List[str]:
    """'all' -> every strategy; otherwise the comma separated known names.
    Unknown names are logged and ignored (case-insensitive match)."""
    if spec is None or spec.strip().lower() == "all":
        return list(STRATEGY_FACTORIES)
    by_lower = {k.lower(): k for k in STRATEGY_FACTORIES}
    names = []
    for raw in spec.split(","):
        key = raw.strip().lower()
        if not key:
            continue
        if key in by_lower:
            if by_lower[key] not in names:
                names.append(by_lower[key])
        else:
            logger.warning(f"Unknown strategy in ENABLED_STRATEGIES ignored: {raw.strip()}")
    return names


def build_strategies(names: Optional[Iterable[str]] = None) -> list:
    """Instantiate the given strategy names, or the ENABLED_STRATEGIES setting."""
    selected = list(names) if names is not None else parse_names(settings.ENABLED_STRATEGIES)
    if not selected:
        logger.warning("No valid strategy enabled; falling back to Confluence.")
        selected = ["Confluence"]
    return [STRATEGY_FACTORIES[n]() for n in selected]
