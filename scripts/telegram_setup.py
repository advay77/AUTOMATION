"""Connect your Telegram: python scripts/telegram_setup.py

Put the token from @BotFather in .env as TELEGRAM_BOT_TOKEN first. This prints a link; open it
and press Start. The link holds a one-time code, so nobody else can connect to your bot.
Stop the app first if it is already running with this token.
"""

import re
import secrets
import sys
import time
from pathlib import Path

import httpx

ENV = Path(__file__).resolve().parent.parent / ".env"
WAIT_SECONDS = 540


def setting(name: str) -> str:
    found = re.search(rf"(?m)^{name}=(.*)$", ENV.read_text(encoding="utf-8-sig"))
    return found[1].strip().strip("\"'") if found else ""


def save(name: str, value: str) -> None:
    text = ENV.read_text(encoding="utf-8-sig")
    text, n = re.subn(rf"(?m)^{name}=.*$", f"{name}={value}", text)
    if not n:
        text = text.rstrip("\n") + f"\n{name}={value}\n"
    ENV.write_text(text, encoding="utf-8", newline="\n")


def call(token: str, method: str, **payload):
    try:
        data = httpx.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=40).json()
    except (httpx.HTTPError, ValueError) as exc:
        sys.exit(f"Could not reach Telegram ({type(exc).__name__}).")  # never print the URL: it holds the token
    if not data.get("ok"):
        sys.exit(f"Telegram said no: {data.get('description')}")
    return data["result"]


def main() -> None:
    token = setting("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN is empty in .env. Paste the token from @BotFather there and save.")
    bot = call(token, "getMe")["username"]
    code = secrets.token_urlsafe(12)
    print(f"Open this link and press Start: https://t.me/{bot}?start={code}", flush=True)
    offset, deadline = 0, time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        for update in call(token, "getUpdates", offset=offset, timeout=25, allowed_updates=["message"]):
            offset = update["update_id"] + 1
            msg = update.get("message") or {}
            if msg.get("text") == f"/start {code}" and msg["chat"]["type"] == "private":
                save("TELEGRAM_CHAT_ID", str(msg["chat"]["id"]))
                call(token, "getUpdates", offset=offset, timeout=0)
                call(token, "sendMessage", chat_id=msg["chat"]["id"],
                     text="Connected. Drafts and hot leads will come here. Send /status any time.")
                print("Connected. Restart the app to start using it.")
                return
    sys.exit("Nobody pressed Start in time. Run this again.")


if __name__ == "__main__":
    main()
