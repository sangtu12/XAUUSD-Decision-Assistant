import os
import sys
import re
import time
import subprocess
import logging

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from typing import Optional
from services.telegram_notifier import TelegramNotifier

logger = logging.getLogger(__name__)

def find_cloudflared() -> Optional[str]:
    candidates = [
        os.path.expanduser("~/cloudflared.exe"),
        os.path.join(os.environ.get("USERPROFILE", ""), "cloudflared.exe"),
        "cloudflared.exe",
        "cloudflared"
    ]
    for c in candidates:
        if os.path.isfile(c):
            return os.path.abspath(c)
    return None

def start_tunnel_and_notify():
    cf_path = find_cloudflared()
    if not cf_path:
        logger.warning("cloudflared executable not found.")
        return None

    log_path = os.path.join(os.environ.get("TEMP", os.getcwd()), "cloudflared.log")
    with open(log_path, "w") as log_file:
        pass

    log_handle = open(log_path, "w")
    proc = subprocess.Popen(
        [cf_path, "tunnel", "--url", "http://127.0.0.1:8000"],
        stdout=log_handle,
        stderr=subprocess.STDOUT
    )

    tunnel_url = None
    url_pattern = re.compile(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com")

    for _ in range(15):
        time.sleep(1.0)
        if os.path.exists(log_path):
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
                match = url_pattern.search(content)
                if match:
                    tunnel_url = match.group(0)
                    break

    if tunnel_url:
        print(f"\n[Cloudflare Tunnel Active]: {tunnel_url}\n")
        notifier = TelegramNotifier()
        msg = (
            f"🚀 <b>XAUUSD Decision Assistant Online</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📱 <b>Mobile Dashboard:</b>\n"
            f"{tunnel_url}\n\n"
            f"<i>Buka link di atas di Safari / Chrome HP kamu.</i>"
        )
        notifier.send_message_sync(msg)
    else:
        print("[Cloudflare Tunnel]: URL not detected in time. Check cloudflared.log.")

    return proc

if __name__ == "__main__":
    start_tunnel_and_notify()
