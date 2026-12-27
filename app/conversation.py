"""Conversation brain: one inbound message -> scored, classified, and routed by the policy gate."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from app import activity, db, llm, mailer, notify, whatsapp
from app.config import get_settings
from app.facts import get_facts
from app.policy import Action, GateInput, GateRules, decide
from app.schemas import ConversationTurn

log = logging.getLogger(__name__)


def brain_system() -> str:
    facts = get_facts()
    return (
        f"You reply on behalf of {facts.owner_name or 'the owner'} ({facts.business_name or 'a freelancer'}) "
        "to a small business that answered a cold email or messaged on WhatsApp. Goals: be helpful, brief and "
        "human; learn what they need; move warm leads toward a call with the owner.\n"
        "Rules:\n"
        "- Never state prices, quotes, budgets, timelines, discounts or guarantees. If asked, set intent to "
        "price_or_budget (or wants_call) and leave reply empty: the owner answers those.\n"
        "- If they ask whether you are a bot or AI, set intent asks_if_bot and leave reply empty.\n"
        "- If they say stop, unsubscribe or not interested, set that intent and leave reply empty.\n"
        "- Only claim what the facts sheet says; list the ids you used in claims_used. Set makes_commitment "
        "true if the reply promises anything not in the sheet.\n"
        "- Keep replies under 80 words, no signature, match their language and tone.\n"
        "- interest_score: 0 = cold, 50 = ready to talk with the owner, 100 = ready to buy.\n\n"
        "Facts sheet:\n" + facts.as_prompt_text()
    )


def transcript(conn: sqlite3.Connection, lead_id: int) -> str:
    lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
    rows = conn.execute(
        "SELECT direction, channel, subject, body, status FROM messages WHERE lead_id = ? AND kind != 'bounce' "
        "AND status IN ('sent', 'received', 'processed') ORDER BY id", (lead_id,)).fetchall()
    lines = [
        f"Lead: {lead['business_name'] or '-'} ({lead['website'] or lead['domain'] or '-'}), city {lead['city'] or '-'}",
        f"Why they fit: {lead['fit_reasons'] or '-'}",
        "",
        "Conversation so far (oldest first):",
    ]
    for r in rows:
        who = "US" if r["direction"] == "out" else "THEM"
        lines.append(f"[{who} via {r['channel']}] {r['body']}")
    return "\n".join(lines)


def stop_lead(lead_id: int, *, reason: str) -> None:
    with db.connect() as conn:
        contact = conn.execute("SELECT email, wa_number FROM contacts WHERE lead_id = ?", (lead_id,)).fetchall()
        for c in contact:
            db.suppress(conn, reason=reason, email=c["email"], wa_number=c["wa_number"])
        conn.execute("UPDATE messages SET status = 'cancelled' WHERE lead_id = ? AND status IN "
                     "('queued','scheduled','held','pending_approval')", (lead_id,))
        conn.execute("UPDATE conversations SET mode = 'stopped' WHERE lead_id = ?", (lead_id,))
        db.set_lead_state(conn, lead_id, db.STOPPED)
        name = conn.execute("SELECT business_name, domain FROM leads WHERE id = ?", (lead_id,)).fetchone()
    activity.event("reply", f"{name['business_name'] or name['domain']} will not be contacted again ({reason})")
    notify.tg_send(f"Stopped for good ({reason}): {name['business_name'] or name['domain']}")


def handle_inbound(*, lead_id: int, channel: str, text: str, provider_msg_id: str, subject: str | None = None,
                   wa_number: str | None = None) -> None:
    ts = db.now_iso()
    with db.connect() as conn:
        lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if lead is None or lead["state"] == db.STOPPED:
            return
        try:
            cur = conn.execute(
                """INSERT INTO messages(lead_id, channel, direction, kind, subject, body, status, provider_msg_id,
                   created_at) VALUES (?, ?, 'in', 'reply', ?, ?, 'received', ?, ?)""",
                (lead_id, channel, subject, text, provider_msg_id, ts),
            )
        except sqlite3.IntegrityError:
            return  # duplicate webhook or second poll
        inbound_id = cur.lastrowid
        conv = db.get_or_create_conversation(conn, lead_id, channel)
        conn.execute("UPDATE conversations SET last_inbound_at = ? WHERE id = ?", (ts, conv["id"]))
        conn.execute("UPDATE messages SET status = 'cancelled' WHERE lead_id = ? AND status IN ('scheduled','held')",
                     (lead_id,))
        if wa_number:
            conn.execute("UPDATE contacts SET wa_number = ? WHERE lead_id = ? AND wa_number IS NULL", (wa_number, lead_id))
    activity.event("reply", f"{lead['business_name'] or lead['domain']} replied on {channel}", "good")
    process_inbound(inbound_id)


def process_inbound(inbound_id: int) -> None:
    s = get_settings()
    with db.connect() as conn:
        msg = conn.execute("SELECT * FROM messages WHERE id = ?", (inbound_id,)).fetchone()
        if msg is None or msg["status"] != "received":
            return
        lead_id, channel = msg["lead_id"], msg["channel"]
        lead = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        conv = db.get_or_create_conversation(conn, lead_id, channel)
        name = lead["business_name"] or lead["domain"]
        yours = conv["mode"] != "ai" or lead["state"] in (db.HANDED_OFF, db.STOPPED)
        if yours:
            conn.execute("UPDATE messages SET status = 'processed' WHERE id = ?", (inbound_id,))
        else:
            db.set_lead_state(conn, lead_id, db.IN_CONVERSATION)
            history = transcript(conn, lead_id)
            approval_mode = db.get_setting(conn, "approval_mode")
            ai_replies = conv["ai_reply_count"]
    if yours:
        if lead["state"] != db.STOPPED:
            notify.tg_send(f"New message from {name} (yours to answer, {channel}):\n\n{msg['body'][:1500]}")
        return

    activity.doing("reply", f"Reading the message from {name} and thinking of a reply")
    try:
        turn = llm.parse(schema=ConversationTurn, system=brain_system(), user=history, workflow="conversation",
                         lead_id=lead_id, max_tokens=3000)
    except llm.LLMNotConfigured as exc:
        # No AI to answer with: give the lead to the owner instead of leaving them waiting.
        with db.connect() as conn:
            conn.execute("UPDATE messages SET status = 'processed' WHERE id = ?", (inbound_id,))
            conn.execute("UPDATE conversations SET mode = 'human' WHERE lead_id = ?", (lead_id,))
            db.set_lead_state(conn, lead_id, db.HANDED_OFF)
        activity.event("handoff", f"{name} replied and is yours to answer ({exc})", "warn")
        notify.alert_owner(f"{name} replied, please answer", f"{exc}, so the AI cannot reply.\n\n{msg['body'][:1500]}")
        return
    except llm.LLMError as exc:
        log.warning("brain failed for message %s: %s (will retry)", inbound_id, exc)
        return  # stays 'received'; retry_unprocessed picks it up

    channel_open = True
    if channel == "whatsapp":
        with db.connect() as conn:
            last = conn.execute("SELECT last_inbound_at FROM conversations WHERE lead_id = ? AND channel = ?",
                                (lead_id, channel)).fetchone()
        channel_open = whatsapp.window_open(last["last_inbound_at"] if last else None)

    decision = decide(
        GateInput(
            intent=turn.intent, interest_score=turn.interest_score, ai_reply_count=ai_replies, reply=turn.reply,
            makes_commitment=turn.makes_commitment, claims_used=tuple(turn.claims_used),
            known_claim_ids=get_facts().claim_ids, approval_mode=approval_mode, channel_open=channel_open,
        ),
        GateRules(handoff_score=s.handoff_score, max_ai_replies=s.max_ai_replies),
    )
    log.info("lead %s: %s (%s)", lead_id, decision.action.value, decision.reason)

    with db.connect() as conn:
        conn.execute("UPDATE messages SET status = 'processed', intent = ?, score_after = ? WHERE id = ?",
                     (turn.intent.value, turn.interest_score, inbound_id))
        conn.execute("UPDATE conversations SET interest_score = ? WHERE lead_id = ? AND channel = ?",
                     (turn.interest_score, lead_id, channel))

    if decision.action == Action.STOP:
        stop_lead(lead_id, reason=turn.intent.value)
        return
    if decision.action == Action.HANDOFF:
        with db.connect() as conn:
            conn.execute("UPDATE conversations SET mode = 'human' WHERE lead_id = ?", (lead_id,))
            db.set_lead_state(conn, lead_id, db.HANDED_OFF)
            contact = conn.execute("SELECT email, wa_number FROM contacts WHERE lead_id = ?", (lead_id,)).fetchone()
        activity.event("handoff", f"{name} is a hot lead, handed to you ({decision.reason})", "good")
        suggestion = f"\n\nSuggested reply:\n{turn.reply}" if turn.reply.strip() else ""
        notify.alert_owner(
            f"Hot lead: {name} (score {turn.interest_score})",
            f"Why: {decision.reason}\nChannel: {channel}\nEmail: {contact['email'] if contact else '-'}\n"
            f"WhatsApp: {contact['wa_number'] if contact and contact['wa_number'] else '-'}\n\n"
            f"{turn.summary_for_owner}\n\nTheir message:\n{msg['body'][:1500]}{suggestion}",
        )
        return
    if decision.action == Action.WAIT:
        return

    reply_subject = None
    if channel == "email":
        base = msg["subject"] or ""
        reply_subject = base if base.lower().startswith("re:") else f"Re: {base}".strip()
    status = "queued" if decision.action == Action.SEND else "pending_approval"
    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO messages(lead_id, channel, direction, kind, subject, body, status, created_at)
               VALUES (?, ?, 'out', 'reply', ?, ?, ?, ?)""",
            (lead_id, channel, reply_subject, turn.reply.strip(), status, db.now_iso()),
        )
        reply_id = cur.lastrowid
    activity.event("reply", f"Wrote a reply to {name}, " + ("sending it" if status == "queued" else "waiting for your OK"))
    if status == "pending_approval":
        notify.request_approval(reply_id, title=f"Reply to {name} (score {turn.interest_score})",
                                note=decision.reason if decision.reason != "manual mode" else "")


def run_reply_sends() -> int:
    """Send queued replies (AI or owner-approved) on their channel. Not limited by the cold-send window."""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM messages WHERE status = 'queued' AND kind = 'reply' AND direction = 'out' "
                            "ORDER BY id LIMIT 20").fetchall()
    sent = 0
    for msg in rows:
        with db.connect() as conn:
            if not conn.execute("UPDATE messages SET status = 'sending' WHERE id = ? AND status = 'queued'",
                                (msg["id"],)).rowcount:
                continue
            contact = conn.execute("SELECT * FROM contacts WHERE lead_id = ?", (msg["lead_id"],)).fetchone()
            conv = conn.execute("SELECT * FROM conversations WHERE lead_id = ? AND channel = ?",
                                (msg["lead_id"], msg["channel"])).fetchone()
            lead = conn.execute("SELECT business_name, domain FROM leads WHERE id = ?", (msg["lead_id"],)).fetchone()
        name = lead["business_name"] or lead["domain"]
        activity.doing("reply", f"Sending a reply to {name} on {msg['channel']}")
        try:
            if msg["channel"] == "whatsapp":
                if not (conv and whatsapp.window_open(conv["last_inbound_at"])):
                    raise RuntimeError("WhatsApp 24-hour window closed")
                provider_id = whatsapp.send_text(contact["wa_number"], msg["body"])
            else:
                provider_id = mailer.send_reply_email(msg)
        except Exception as exc:
            log.warning("reply %s failed: %s", msg["id"], exc)
            with db.connect() as conn:
                conn.execute("UPDATE messages SET status = 'failed' WHERE id = ?", (msg["id"],))
            activity.event("reply", f"The reply to {name} could not be sent", "warn")
            notify.tg_send(f"Reply #{msg['id']} could not be sent: {exc}. Answer this lead yourself.")
            continue
        with db.connect() as conn:
            conn.execute("UPDATE messages SET status = 'sent', sent_at = ?, provider_msg_id = ? WHERE id = ?",
                         (db.now_iso(), provider_id, msg["id"]))
            conn.execute("UPDATE conversations SET ai_reply_count = ai_reply_count + 1 WHERE lead_id = ? AND channel = ?",
                         (msg["lead_id"], msg["channel"]))
        activity.event("reply", f"Sent a reply to {name}", "good")
        sent += 1
    return sent


def retry_unprocessed(min_age_minutes: int = 5) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=min_age_minutes)).isoformat(timespec="seconds")
    with db.connect() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM messages WHERE direction = 'in' AND status = 'received' AND created_at < ? LIMIT 10",
            (cutoff,))]
    for inbound_id in ids:
        process_inbound(inbound_id)
    return len(ids)


def handle_whatsapp_message(item: dict) -> None:
    with activity.track("whatsapp"):
        _handle_whatsapp_message(item)


def _handle_whatsapp_message(item: dict) -> None:
    """Match a WhatsApp sender to a lead (by number, else by the ref code in the wa.me text)."""
    number, text = item["from"], item["text"]
    with db.connect() as conn:
        if db.is_suppressed(conn, wa_number=number):
            return
        row = conn.execute("SELECT lead_id FROM contacts WHERE wa_number = ?", (number,)).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT id AS lead_id FROM leads WHERE instr(upper(?), ref_code) > 0 LIMIT 1", (text,)).fetchone()
    if row is None:
        notify.tg_send(f"WhatsApp from an unknown number +{number} ({item.get('name') or 'no name'}):\n\n{text[:1500]}")
        return
    handle_inbound(lead_id=row["lead_id"], channel="whatsapp", text=text, provider_msg_id=item["id"],
                   wa_number=number)
