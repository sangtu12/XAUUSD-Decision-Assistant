import logging
from datetime import datetime
from typing import Dict, Any, Tuple, Optional
from config.settings import settings
from collector.news_filter import NewsFilter
from engine.session_filter import MarketSessionFilter

logger = logging.getLogger(__name__)

class RiskEngine:
    @staticmethod
    def validate_plan(
        plan: Dict[str, Any],
        market: Dict[str, Any],
        regime: Dict[str, Any],
        at_time: Optional[datetime] = None,
        check_session: bool = True,
        check_news: bool = True
    ) -> Tuple[bool, str]:
        """Validate an entry plan according to Section 14.4 of the Blueprint.
        Returns (is_valid, reason).

        `at_time` (UTC) evaluates the time-based gates at a historical moment
        (backtesting); None means now. `check_session` / `check_news` let a
        backtest switch those gates off explicitly.
        """
        bid = market.get("bid", 0.0)
        ask = market.get("ask", 0.0)
        spread_cents = (ask - bid) * 100.0

        # 1. Spread Check
        if spread_cents > float(settings.MAX_SPREAD_CENTS):
            return False, f"SPREAD_EXCEEDS_MAX: {round(spread_cents, 1)} > {settings.MAX_SPREAD_CENTS}"

        # 2. Stop Loss & Take Profit presence
        entry = plan.get("entry_price")
        sl = plan.get("stop_loss")
        tp = plan.get("take_profit")
        if not entry or not sl or not tp:
            return False, "MISSING_ENTRY_SL_OR_TP"

        # 3. Risk and Reward distance
        risk_dist = abs(entry - sl)
        reward_dist = abs(tp - entry)
        if risk_dist <= 0:
            return False, "RISK_DISTANCE_ZERO_OR_NEGATIVE"

        # 4. Minimum Risk:Reward ratio
        # A strategy with a backtested fixed-target exit may declare its own
        # minimum (e.g. OrderBlockFVG 1R); everything else uses the global one.
        rr = reward_dist / risk_dist
        min_rr = float(plan.get("min_risk_reward") or settings.MIN_RISK_REWARD)
        if rr < min_rr - 1e-6:
            return False, f"RISK_REWARD_BELOW_MINIMUM: {round(rr, 2)} < {min_rr:g}"

        # 5. Maximum Stop Distance
        if risk_dist > (float(settings.MAX_STOP_DISTANCE_POINTS) / 100.0):
            return False, f"SL_DISTANCE_TOO_WIDE: {round(risk_dist, 2)}"

        # 6. Volatility Gate
        volatility = regime.get("volatility_regime", "NORMAL")
        if volatility == "EXTREME" and not settings.ALLOW_EXTREME_VOLATILITY:
            return False, "BLOCKED_BY_EXTREME_VOLATILITY_GATE"

        # 7. High-Impact Economic News Gate
        is_news_blackout, news_reason = NewsFilter.is_news_blackout(check_time=at_time) if check_news else (False, None)
        if is_news_blackout:
            return False, f"BLOCKED_BY_NEWS_GATE: {news_reason}"

        # 8. Market Session Filter Gate (London & New York Sessions)
        if check_session and getattr(settings, "SESSION_FILTER_ENABLED", True):
            session_name, is_session_active, session_desc = MarketSessionFilter.get_session(at_time)
            if not is_session_active:
                return False, f"BLOCKED_BY_SESSION_GATE: {session_name} - {session_desc}"

        return True, "RISK_VALID"
