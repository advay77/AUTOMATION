"""Telegram bot (free): approvals, alerts and owner commands.

Uses long polling (getUpdates), so the bot works without a public URL.
Only messages from TELEGRAM_CHAT_ID are accepted.
"""

from __future__ import annotations

import logging

import httpx

from app import activity, db
from app.config import get_settings

log = logging.getLogger(__name__)

TG_LIMIT = 3900


def _api(method: str, payload: dict, timeout: float = 20) -> dict | None:
    token = get_settings().telegram_bot_token
    if not token:
        return None
    try:
        resp = httpx.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=timeout)
        data = resp.json()
        if not data.get("ok"):
            log.warning("telegram %s failed: %s", method, data.get("description"))
            return None
        return data
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("telegram %s error: %s", method, exc)
        return None


def tg_send(text: str, buttons: list[list[dict]] | None = None, force_reply: bool = False) -> int | None:
    chat_id = get_settings().telegram_chat_id
    if not chat_id:
        log.info("telegram not configured; message was: %s", text[:200])
        return None
    payload: dict = {"chat_id": chat_id, "text": text[:TG_LIMIT], "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    elif force_reply:
        payload["reply_markup"] = {"force_reply": True}
    data = _api("sendMessage", payload)
    activity.api_call("telegram", "send", ok=data is not None)
    return data["result"]["message_id"] if data else None


def alert_owner(subject: str, text: str) -> None:
    """Hot-lead and handoff alerts: Telegram, plus email to OWNER_EMAIL when set."""
    tg_send(f"{subject}\n\n{text}")
    s = get_settings()
    if s.owner_email and s.mailbox_list():
        from app import mailer  # local import: mailer imports notify
        try:
            mailer.send_plain(s.owner_email, subject, text)
        except Exception as exc:  # alert email is best effort; Telegram already went out
            log.warning("owner alert email failed: %s", exc)


def request_approval(message_id: int, *, title: str, note: str = "") -> None:
    with db.connect() as conn:
        msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if msg is None:
            return
        followups = conn.execute(
            "SELECT body FROM messages WHERE lead_id = ? AND kind LIKE 'followup%' AND status = 'held' ORDER BY kind",
            (msg["lead_id"],),
        ).fetchall() if msg["kind"] == "first" else []
    parts = [f"Draft #{message_id} · {title}", f"Channel: {msg['channel']}"]
    if note:
        parts.append(f"Check: {note}")
    if msg["subject"]:
        parts.append(f"Subject: {msg['subject']}")
    parts.append("")
    parts.append(msg["body"])
    for i, f in enumerate(followups, start=1):
        parts.append(f"\n--- Follow-up {i} ---\n{f['body']}")
    buttons = [[
        {"text": "Approve", "callback_data": f"ap:{message_id}"},
        {"text": "Edit", "callback_data": f"ed:{message_id}"},
        {"text": "Reject", "callback_data": f"rj:{message_id}"},
    ]]
    tg_msg_id = tg_send("\n".join(parts), buttons=buttons)
    with db.connect() as conn:
        conn.execute("INSERT INTO approvals(message_id, telegram_msg_id, created_at) VALUES (?, ?, ?)",
                     (message_id, tg_msg_id, db.now_iso()))


# ---------- decisions ----------

def approve(message_id: int, new_body: str | None = None) -> str:
    with db.connect() as conn:
        msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if msg is None or msg["status"] != "pending_approval":
            return f"Draft #{message_id} is no longer waiting."
        body = msg["body"]
        if new_body is not None:
            body = new_body.strip()
            if msg["kind"] == "first":
                from app.outreach import email_footer  # local import: outreach imports notify
                lead = dict(conn.execute("SELECT * FROM leads WHERE id = ?", (msg["lead_id"],)).fetchone())
                body = f"{body}\n\n{email_footer(lead)}"
        conn.execute("UPDATE messages SET status = 'queued', body = ? WHERE id = ?", (body, message_id))
        if msg["kind"] == "first":
            db.set_lead_state(conn, msg["lead_id"], db.READY)
        conn.execute("UPDATE approvals SET decision = ?, decided_at = ? WHERE message_id = ? AND decision IS NULL",
                     ("edited" if new_body is not None else "approved", db.now_iso(), message_id))
    activity.event("approve", f"You {'edited and ' if new_body is not None else ''}approved draft #{message_id}", "good")
    return f"Draft #{message_id} {'edited and ' if new_body is not None else ''}approved."


def reject(message_id: int) -> str:
    with db.connect() as conn:
        msg = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if msg is None or msg["status"] != "pending_approval":
            return f"Draft #{message_id} is no longer waiting."
        conn.execute("UPDATE messages SET status = 'rejected' WHERE id = ?", (message_id,))
        if msg["kind"] == "first":
            conn.execute("UPDATE messages SET status = 'cancelled' WHERE lead_id = ? AND status = 'held'",
                         (msg["lead_id"],))
            db.set_lead_state(conn, msg["lead_id"], db.REJECTED)
        else:
            conn.execute("UPDATE conversations SET mode = 'human' WHERE lead_id = ?", (msg["lead_id"],))
            db.set_lead_state(conn, msg["lead_id"], db.HANDED_OFF)
        conn.execute("UPDATE approvals SET decision = 'rejected', decided_at = ? WHERE message_id = ? AND decision IS NULL",
                     (db.now_iso(), message_id))
    activity.event("approve", f"You rejected draft #{message_id}")
    suffix = "" if msg["kind"] == "first" else " The lead is now yours to answer."
    return f"Draft #{message_id} rejected.{suffix}"


# ---------- commands ----------

HELP = (
    "/status - counts and spend\n/auto - send AI replies without approval\n/manual - approve every reply\n"
    "/pause - stop all cold sends\n/resume - restart cold sends\n/discover - find leads now"
)


def status_text() -> str:
    with db.connect() as conn:
        states = conn.execute("SELECT state, COUNT(*) n FROM leads GROUP BY state ORDER BY n DESC").fetchall()
        spend = conn.execute(
            "SELECT COALESCE(SUM(cost_inr), 0) s FROM llm_calls WHERE created_at >= date('now', '-30 days')"
        ).fetchone()["s"]
        mode = db.get_setting(conn, "approval_mode")
        paused = db.get_setting(conn, "paused") == "1"
        waiting = conn.execute("SELECT COUNT(*) n FROM messages WHERE status = 'pending_approval'").fetchone()["n"]
    lines = [f"Mode: {mode}{' · PAUSED' if paused else ''}", f"Drafts waiting: {waiting}",
             f"AI spend, last 30 days: Rs {spend:.2f}", "", "Leads by state:"]
    lines += [f"  {r['state']}: {r['n']}" for r in states] or ["  none yet"]
    return "\n".join(lines)


def _handle_command(text: str) -> str:
    cmd = text.strip().split()[0].lower().split("@")[0]
    with db.connect() as conn:
        if cmd == "/auto":
            db.set_setting(conn, "approval_mode", "auto")
            return "Auto mode on: safe replies go out without approval."
        if cmd == "/manual":
            db.set_setting(conn, "approval_mode", "manual")
            return "Manual mode on: every draft comes here first."
        if cmd == "/pause":
            db.set_setting(conn, "paused", "1")
            return "Cold sends paused."
        if cmd == "/resume":
            db.set_setting(conn, "paused", "0")
            return "Cold sends resumed."
    if cmd == "/status":
        return status_text()
    if cmd == "/discover":
        from app import jobs  # local import to avoid a cycle
        jobs.run_now("discovery")
        return "Discovery started."
    return HELP


def poll_telegram() -> int:
    s = get_settings()
    if not s.telegram_bot_token:
        return 0
    with db.connect() as conn:
        offset = int(db.get_setting(conn, "tg_offset", "0") or 0)
    data = _api("getUpdates", {"offset": offset, "timeout": 0, "allowed_updates": ["message", "callback_query"]})
    if not data:
        return 0
    handled = 0
    for update in data["result"]:
        offset = max(offset, update["update_id"] + 1)
        try:
            _handle_update(update, s.telegram_chat_id)
            handled += 1
        except Exception:
            log.exception("telegram update failed")
    with db.connect() as conn:
        db.set_setting(conn, "tg_offset", str(offset))
    return handled


def _handle_update(update: dict, owner_chat: str) -> None:
    if "callback_query" in update:
        cq = update["callback_query"]
        if str(cq["message"]["chat"]["id"]) != str(owner_chat):
            return
        action, _, raw_id = cq.get("data", "").partition(":")
        if not raw_id.isdigit():
            return
        message_id = int(raw_id)
        _api("answerCallbackQuery", {"callback_query_id": cq["id"]})
        if action == "ap":
            tg_send(approve(message_id))
        elif action == "rj":
            tg_send(reject(message_id))
        elif action == "ed":
            prompt_id = tg_send(f"Reply to this message with the new text for draft #{message_id}.", force_reply=True)
            if prompt_id:
                with db.connect() as conn:
                    db.set_setting(conn, f"edit:{prompt_id}", str(message_id))
        return

    msg = update.get("message")
    if not msg or str(msg["chat"]["id"]) != str(owner_chat):
        return
    text = msg.get("text", "")
    reply_to = msg.get("reply_to_message")
    if reply_to:
        with db.connect() as conn:
            target = db.get_setting(conn, f"edit:{reply_to['message_id']}")
        if target:
            tg_send(approve(int(target), new_body=text))
            with db.connect() as conn:
                conn.execute("DELETE FROM settings WHERE key = ?", (f"edit:{reply_to['message_id']}",))
            return
    if text.startswith("/"):
        tg_send(_handle_command(text))
