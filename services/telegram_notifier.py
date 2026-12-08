import logging
import html
from typing import Optional, Dict, Any
import httpx
from config.settings import settings

logger = logging.getLogger(__name__)

# httpx logs every request URL at INFO, and Telegram Bot API URLs embed the bot
# token (/bot<TOKEN>/sendMessage). Keep those loggers at WARNING so the token
# never reaches logs or the console.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

class TelegramNotifier:
    def __init__(self, token: Optional[str] = None, chat_id: Optional[str] = None):
        self.token = token or settings.TELEGRAM_BOT_TOKEN
        self.chat_id = chat_id or settings.TELEGRAM_CHAT_ID

    def _redact(self, err: Exception) -> str:
        """Error text with the bot token masked (curl timeouts echo the full URL)."""
        msg = str(err)
        return msg.replace(self.token, "<TOKEN>") if self.token else msg

    async def send_message(self, text: str) -> bool:
        if not self.token or not self.chat_id:
            logger.info(f"[Mock Telegram Dispatch] (Tokens not set in .env):\n{text}")
            return False

        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML"
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(url, json=payload)
                if res.status_code == 200:
                    logger.info("Telegram notification delivered successfully.")
                    return True
                else:
                    logger.error(f"Telegram API error {res.status_code}: {res.text}")
        except Exception as e:
            logger.warning(f"HTTPX async error sending Telegram notification, using sync fallback: {self._redact(e)}")

        return self.send_message_sync(text)

    def send_message_sync(self, text: str) -> bool:
        if not self.token or not self.chat_id:
            logger.info(f"[Mock Telegram Dispatch Sync]:\n{text}")
            return False

        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML"
        }
        try:
            with httpx.Client(timeout=8.0) as client:
                res = client.post(url, json=payload)
                if res.status_code == 200:
                    return True
                logger.error(f"Telegram sync error {res.status_code}: {res.text}")
        except Exception as e:
            logger.warning(f"HTTPX sync client failed: {self._redact(e)}")

        # Fallback to curl.exe
        try:
            import subprocess
            cmd = [
                "curl.exe", "-s", "-X", "POST", url,
                "-d", f"chat_id={self.chat_id}",
                "-d", f"text={text}",
                "-d", "parse_mode=HTML"
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
            return '"ok":true' in res.stdout
        except Exception as ex:
            logger.error(f"Telegram curl fallback failed: {self._redact(ex)}")
            return False

    @staticmethod
    def format_signal_message(signal_data: Dict[str, Any]) -> str:
        order_type = signal_data.get("entry_type", "MARKET")
        side = signal_data.get("side", "BUY")
        icon = "🟢" if side == "BUY" else "🔴"
        tp1 = signal_data.get("take_profit", "0.0")
        tp2 = signal_data.get("take_profit_2")
        tp3 = signal_data.get("take_profit_3")
        strat = html.escape(str(signal_data.get("strategy_name", "Rule-Based")))
        rationale = html.escape(str(signal_data.get("rationale", "N/A")))

        try:
            rr_label = f"1:{float(signal_data.get('risk_reward')):g}"
        except (TypeError, ValueError):
            rr_label = "1:2"
        tp_text = f"🏁 <b>TP 1 ({rr_label})</b>: <code>{tp1}</code>"
        if not tp2 and not tp3:
            tp_text += " <i>(tutup penuh)</i>"
        if tp2:
            tp_text += f"\n🏁 <b>TP 2 (1:3.5)</b>: <code>{tp2}</code>"
        if tp3:
            tp_text += f"\n🚀 <b>TP 3 Runner (1:5+)</b>: <code>{tp3}</code>"

        session_line = ""
        session = signal_data.get("session")
        if session:
            session_line = f"🌐 <b>Session</b>: <code>{html.escape(session)}</code>\n"

        lot_line = ""
        lot_info = signal_data.get("lot_info")
        if lot_info:
            rec_lot = lot_info.get("recommended_lot", 0.01)
            risk_pct = lot_info.get("risk_percent", 1.0)
            risk_amt = lot_info.get("risk_amount", 0.0)
            curr = lot_info.get("currency", "USD")
            lot_line = (
                f"💰 <b>Risk ({risk_pct}%)</b>: <code>{risk_amt:,.2f} {curr}</code>\n"
                f"📦 <b>Recommended Lot</b>: <code>{rec_lot} Lot</code>\n"
            )

        msg = (
            f"<b>{icon} XAUUSD SIGNAL: {order_type} {side}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 <b>Strategy</b>: <code>{strat}</code>\n"
            f"{session_line}"
            f"📍 <b>Entry</b>: <code>{signal_data.get('entry_price', '0.0')}</code>\n"
            f"🛑 <b>Stop Loss</b>: <code>{signal_data.get('stop_loss', '0.0')}</code>\n"
            f"{tp_text}\n"
            f"⚖️ <b>Risk/Reward</b>: <code>1:{signal_data.get('risk_reward', '2.0')}</code>\n"
            f"{lot_line}"
            f"🛡️ <b>Breakeven</b>: Auto-trail saat mencapai +1.2R\n"
            f"📊 <b>Spread</b>: <code>{signal_data.get('spread', 'N/A')}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"💡 <b>Rationale</b>: {rationale}\n"
            f"⏳ <b>Expiry</b>: Dynamic (Premise broken or max lifetime cap)"
        )
        return msg

    @staticmethod
    def format_lifecycle_event(event_type: str, signal_info: Dict[str, Any]) -> str:
        side = signal_info.get("side", "BUY")
        icon = "🟢" if side == "BUY" else "🔴"
        entry = signal_info.get("entry_price", "0.0")
        price = signal_info.get("price", "0.0")
        r_mult = signal_info.get("r_mult", "0.0")
        notes = html.escape(str(signal_info.get("notes", "")))

        if event_type == "BREAKEVEN":
            header = "🛡️ <b>XAUUSD: BREAKEVEN ACTIVATED</b>"
            detail = f"Position protected at entry <code>{price}</code> (+1.2R reached). Risk-free trade."
        elif event_type == "TRAILING":
            header = "📈 <b>XAUUSD: TRAILING STOP UPDATED</b>"
            detail = f"Trailing stop locked profit at <code>{price}</code>."
        elif event_type == "TP_HIT":
            header = "🎯 <b>XAUUSD: TAKE PROFIT HIT!</b>"
            detail = f"Target reached at <code>{price}</code> (+{r_mult}R captured).\n{notes}"
        elif event_type == "TP_PARTIAL":
            header = "✅ <b>XAUUSD: INTERMEDIATE TARGET REACHED</b>"
            detail = f"Level <code>{price}</code> reached (+{r_mult}R). Consider partial close.\n{notes}"
        elif event_type == "SL_HIT":
            header = "🛑 <b>XAUUSD: STOP LOSS HIT</b>"
            detail = f"Exited at <code>{price}</code> (-1.0R).\n{notes}"
        elif event_type == "FILLED":
            header = f"⚡ <b>XAUUSD: LIMIT ORDER FILLED</b>"
            detail = f"{order_type if (order_type := signal_info.get('entry_type')) else ''} {side} active at <code>{price}</code>."
        else:
            header = f"ℹ️ <b>XAUUSD SIGNAL UPDATE: {event_type}</b>"
            detail = f"Current price: <code>{price}</code>. {notes}"

        return (
            f"{header}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"{icon} <b>Side</b>: {side} | <b>Entry</b>: <code>{entry}</code>\n"
            f"{detail}"
        )

    @staticmethod
    def format_market_pulse(pulse_data: Dict[str, Any]) -> str:
        session = html.escape(str(pulse_data.get("session", "N/A")))
        regime = html.escape(str(pulse_data.get("regime", "RANGING")))
        price = pulse_data.get("price", "0.0")
        rsi = pulse_data.get("rsi", "N/A")
        ema20 = pulse_data.get("ema20", "N/A")
        ema50 = pulse_data.get("ema50", "N/A")
        range_low = pulse_data.get("range_low", "N/A")
        range_high = pulse_data.get("range_high", "N/A")
        note = html.escape(str(pulse_data.get("note", "Likuiditas konsolidasi. Menunggu sweep swing level atau breakout valid.")))

        return (
            f"☕ <b>XAUUSD MARKET PULSE</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 <b>Session</b>: <code>{session}</code>\n"
            f"📊 <b>Regime</b>: <code>{regime} (No Trade Zone)</code>\n"
            f"📍 <b>Price</b>: <code>{price}</code> (Range: {range_low} - {range_high})\n"
            f"📈 <b>M15 Indicators</b>: RSI <code>{rsi}</code> | EMA20 <code>{ema20}</code> / EMA50 <code>{ema50}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"💡 <b>Status</b>: {note}"
        )
