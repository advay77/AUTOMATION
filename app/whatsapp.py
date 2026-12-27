"""Meta WhatsApp Cloud API, used directly (no middleman fees).

Inbound: the webhook (POST /webhooks/whatsapp) sends lead messages here.
Outbound: free-form text only inside the 24-hour window after the lead's last message.
The bot never starts a WhatsApp chat: leads arrive by replying or tapping the wa.me link.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime, timedelta, timezone

import httpx

from app import activity
from app.config import get_settings

log = logging.getLogger(__name__)

WINDOW = timedelta(hours=24)


def verify_signature(body: bytes, header: str | None) -> bool:
    secret = get_settings().wa_app_secret
    if not secret:
        return False
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header.removeprefix("sha256=").encode())


def extract_messages(payload: dict) -> list[dict]:
    """Text messages from a webhook payload: [{from, text, id, name}]."""
    out = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                if m.get("type") == "text":
                    text = m.get("text", {}).get("body", "")
                elif m.get("type") == "button":
                    text = m.get("button", {}).get("text", "")
                else:
                    text = f"[{m.get('type')} message]"
                out.append({"from": m.get("from"), "text": text, "id": m.get("id"),
                            "name": names.get(m.get("from"))})
    return out


def window_open(last_inbound_at: str | None) -> bool:
    if not last_inbound_at:
        return False
    return datetime.now(timezone.utc) - datetime.fromisoformat(last_inbound_at) < WINDOW


def send_text(to: str, text: str) -> str:
    s = get_settings()
    resp = httpx.post(
        f"https://graph.facebook.com/{s.wa_graph_version}/{s.wa_phone_number_id}/messages",
        headers={"Authorization": f"Bearer {s.wa_access_token}"},
        json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text[:4000]}},
        timeout=20,
    )
    activity.api_call("whatsapp", "send", ok=resp.is_success)
    resp.raise_for_status()
    return resp.json()["messages"][0]["id"]
