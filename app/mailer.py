"""Email sending (SMTP) and reply reading (IMAP) through your own mailboxes. Free.

- Daily cap per inbox ramps from WARMUP_START_PER_INBOX by WARMUP_STEP_PER_DAY up to
  MAX_PER_INBOX_PER_DAY, counted from WARMUP_START_DATE.
- Follow-ups go out on FOLLOWUP_DAYS in the same thread, from the same inbox, and are
  cancelled as soon as the lead replies.
- IMAP reading never changes flags: your inbox looks the same; processed ids are remembered.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import smtplib
import ssl
from datetime import date, datetime, time, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from app import activity, db, notify
from app.config import get_settings

log = logging.getLogger(__name__)

COLD_KINDS = ("first", "followup1", "followup2")


# ---------- caps and windows ----------

def local_now() -> datetime:
    return datetime.now(ZoneInfo(get_settings().timezone))


def cap_for(day: date) -> int:
    s = get_settings()
    if not s.warmup_start_date:
        return s.warmup_start_per_inbox
    start = date.fromisoformat(s.warmup_start_date)
    if day < start:
        return 0
    days = (day - start).days
    return min(s.max_per_inbox_per_day, s.warmup_start_per_inbox + days * s.warmup_step_per_day)


def in_send_window(now: datetime) -> bool:
    s = get_settings()
    return now.weekday() < 5 and s.send_window_start_hour <= now.hour < s.send_window_end_hour


def local_day_start_utc(now: datetime) -> str:
    start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds")


def sent_today(conn, mailbox: str, now: datetime) -> int:
    row = conn.execute(
        f"""SELECT COUNT(*) n FROM messages WHERE mailbox = ? AND status = 'sent' AND direction = 'out'
            AND kind IN ({','.join('?' * len(COLD_KINDS))}) AND sent_at >= ?""",
        (mailbox, *COLD_KINDS, local_day_start_utc(now)),
    ).fetchone()
    return row["n"]


# ---------- SMTP ----------

def _password_for(mailbox: str) -> str:
    for address, password in get_settings().mailbox_list():
        if address.lower() == mailbox.lower():
            return password
    raise RuntimeError(f"mailbox {mailbox} is not configured")


def send_email(*, mailbox: str, to: str, subject: str, body: str, in_reply_to: str | None = None,
               unsubscribe_token: str | None = None) -> str:
    s = get_settings()
    msg = EmailMessage()
    msg["From"] = formataddr((s.sender_name, mailbox)) if s.sender_name else mailbox
    msg["To"] = to
    msg["Subject"] = subject
    msg_id = make_msgid(domain=mailbox.split("@", 1)[1])
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    if unsubscribe_token:
        msg["List-Unsubscribe"] = f"<mailto:{mailbox}?subject={unsubscribe_token}>"
    msg.set_content(body)
    context = ssl.create_default_context()
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(mailbox, _password_for(mailbox))
            smtp.send_message(msg)
    except (smtplib.SMTPException, OSError):
        activity.api_call("email", "send", ok=False)
        raise
    activity.api_call("email", "send")
    return msg_id


def send_plain(to: str, subject: str, body: str) -> str:
    """Owner alerts, sent from the first configured mailbox."""
    mailbox = get_settings().mailbox_list()[0][0]
    return send_email(mailbox=mailbox, to=to, subject=subject, body=body)


def unsubscribe_token(ref_code: str) -> str:
    return f"unsubscribe-{ref_code}"


def _contact_email(conn, lead_id: int) -> str | None:
    row = conn.execute("SELECT email FROM contacts WHERE lead_id = ? AND email IS NOT NULL ORDER BY id LIMIT 1",
                       (lead_id,)).fetchone()
    return row["email"] if row else None


def _next_cold_message(conn, mailbox: str, now_utc: str):
    """A due follow-up from this inbox first, then a fresh first email."""
    followup = conn.execute(
        """SELECT m.* FROM messages m JOIN leads l ON l.id = m.lead_id
           WHERE m.status = 'scheduled' AND m.mailbox = ? AND m.scheduled_for <= ? AND l.state = ?
           ORDER BY m.scheduled_for LIMIT 1""",
        (mailbox, now_utc, db.CONTACTED),
    ).fetchone()
    if followup:
        return followup
    return conn.execute(
        """SELECT m.* FROM messages m JOIN leads l ON l.id = m.lead_id
           WHERE m.status = 'queued' AND m.kind = 'first' AND l.state = ?
           ORDER BY l.fit_score DESC, m.id LIMIT 1""",
        (db.READY,),
    ).fetchone()


def run_cold_sends() -> int:
    s = get_settings()
    now = local_now()
    if not in_send_window(now):
        return 0
    with db.connect() as conn:
        if db.get_setting(conn, "paused") == "1":
            return 0
    sent = 0
    for mailbox, _ in s.mailbox_list():
        with db.connect() as conn:
            budget = min(cap_for(now.date()) - sent_today(conn, mailbox, now), s.sends_per_inbox_per_tick)
        for _ in range(max(budget, 0)):
            now_utc = db.now_iso()
            with db.connect() as conn:
                msg = _next_cold_message(conn, mailbox, now_utc)
                if msg is None:
                    break
                lead = conn.execute("SELECT * FROM leads WHERE id = ?", (msg["lead_id"],)).fetchone()
                to = _contact_email(conn, msg["lead_id"])
                if not to or db.is_suppressed(conn, email=to, domain=lead["domain"]):
                    conn.execute("UPDATE messages SET status = 'cancelled' WHERE lead_id = ? AND status IN "
                                 "('queued','scheduled','held')", (msg["lead_id"],))
                    db.set_lead_state(conn, msg["lead_id"], db.STOPPED)
                    continue
                root = msg["thread_root_id"]
                # Claim the row so a parallel run cannot send it twice.
                claimed = conn.execute("UPDATE messages SET status = 'sending' WHERE id = ? AND status = ?",
                                       (msg["id"], msg["status"])).rowcount
            if not claimed:
                continue
            name = lead["business_name"] or lead["domain"]
            label = "first email" if msg["kind"] == "first" else "follow-up"
            activity.doing("send", f"Sending the {label} to {name}")
            try:
                provider_id = send_email(mailbox=mailbox, to=to, subject=msg["subject"], body=msg["body"],
                                         in_reply_to=root, unsubscribe_token=unsubscribe_token(lead["ref_code"]))
            except (smtplib.SMTPException, OSError) as exc:
                log.warning("send failed for message %s: %s", msg["id"], exc)
                with db.connect() as conn:
                    conn.execute("UPDATE messages SET status = ? WHERE id = ?", (msg["status"], msg["id"]))
                activity.event("send", f"Could not send to {name}, will try again", "warn")
                break  # stop this inbox for this tick
            with db.connect() as conn:
                ts = db.now_iso()
                conn.execute(
                    "UPDATE messages SET status = 'sent', sent_at = ?, mailbox = ?, provider_msg_id = ?, "
                    "thread_root_id = ? WHERE id = ?",
                    (ts, mailbox, provider_id, root or provider_id, msg["id"]),
                )
                if msg["kind"] == "first":
                    db.set_lead_state(conn, msg["lead_id"], db.CONTACTED)
                    db.get_or_create_conversation(conn, msg["lead_id"], "email", mailbox)
                    base = datetime.now(timezone.utc)
                    for i, days in enumerate(s.followup_day_list(), start=1):
                        conn.execute(
                            "UPDATE messages SET status = 'scheduled', mailbox = ?, thread_root_id = ?, "
                            "scheduled_for = ? WHERE lead_id = ? AND kind = ? AND status = 'held'",
                            (mailbox, provider_id, (base + timedelta(days=days)).isoformat(timespec="seconds"),
                             msg["lead_id"], f"followup{i}"),
                        )
            activity.event("send", f"Sent the {label} to {name}", "good")
            sent += 1
    if sent:
        log.info("cold sends: %d", sent)
    return sent


def send_reply_email(msg) -> str:
    """Send an approved AI or owner reply in the lead's existing email thread."""
    with db.connect() as conn:
        conv = conn.execute("SELECT * FROM conversations WHERE lead_id = ? AND channel = 'email'",
                            (msg["lead_id"],)).fetchone()
        last_in = conn.execute(
            "SELECT provider_msg_id, subject FROM messages WHERE lead_id = ? AND channel = 'email' AND direction = 'in' "
            "AND kind = 'reply' ORDER BY id DESC LIMIT 1", (msg["lead_id"],)).fetchone()
        to = _contact_email(conn, msg["lead_id"])
    mailbox = (conv and conv["mailbox"]) or get_settings().mailbox_list()[0][0]
    if not to:
        raise RuntimeError("lead has no email")
    return send_email(mailbox=mailbox, to=to, subject=msg["subject"] or "Re: your message", body=msg["body"],
                      in_reply_to=last_in["provider_msg_id"] if last_in else None)


# ---------- IMAP ----------

def _plain_text(message: email.message.EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    content = part.get_content()
    if part.get_content_subtype() == "html":
        content = BeautifulSoup(content, "html.parser").get_text("\n")
    lines = [line for line in content.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()[:4000]


def _failed_recipient(message: email.message.EmailMessage) -> str | None:
    header = message.get("X-Failed-Recipients")
    if header:
        return header.split(",")[0].strip().lower()
    for part in message.walk():
        if part.get_content_type() == "message/delivery-status":
            for block in part.get_payload():
                final = block.get("Final-Recipient") if hasattr(block, "get") else None
                if final:
                    return final.split(";")[-1].strip().lower()
    return None


def _is_bounce(message: email.message.EmailMessage) -> bool:
    if message.get_content_type() == "multipart/report":
        return True
    sender = parseaddr(message.get("From", ""))[1].lower()
    return sender.split("@", 1)[0] in ("mailer-daemon", "postmaster")


def _already_seen(conn, message_id: str) -> bool:
    conn.execute("CREATE TABLE IF NOT EXISTS imap_seen (message_id TEXT PRIMARY KEY, seen_at TEXT)")
    if conn.execute("SELECT 1 FROM imap_seen WHERE message_id = ?", (message_id,)).fetchone():
        return True
    return conn.execute("SELECT 1 FROM messages WHERE provider_msg_id = ?", (message_id,)).fetchone() is not None


def _mark_seen(conn, message_id: str) -> None:
    conn.execute("INSERT OR IGNORE INTO imap_seen(message_id, seen_at) VALUES (?, ?)", (message_id, db.now_iso()))


def handle_bounce(recipient: str, message_id: str) -> None:
    with db.connect() as conn:
        contact = conn.execute("SELECT lead_id FROM contacts WHERE email = ?", (recipient,)).fetchone()
        db.suppress(conn, reason="bounce", email=recipient)
        if contact:
            conn.execute(
                """INSERT OR IGNORE INTO messages(lead_id, channel, direction, kind, body, status, provider_msg_id,
                   created_at) VALUES (?, 'email', 'in', 'bounce', ?, 'received', ?, ?)""",
                (contact["lead_id"], f"bounce for {recipient}", message_id, db.now_iso()),
            )
            conn.execute("UPDATE messages SET status = 'cancelled' WHERE lead_id = ? AND status IN "
                         "('queued','scheduled','held')", (contact["lead_id"],))
            db.set_lead_state(conn, contact["lead_id"], db.STOPPED)
    activity.event("send", f"Email to {recipient} bounced, address blocked", "warn")


def poll_inbox() -> int:
    from app import conversation  # local import: conversation imports mailer
    s = get_settings()
    handled = 0
    since = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%d-%b-%Y")
    for mailbox, password in s.mailbox_list():
        activity.doing("reply", f"Checking the inbox {mailbox} for replies")
        try:
            imap = imaplib.IMAP4_SSL(s.imap_host, s.imap_port)
            imap.login(mailbox, password)
            imap.select("INBOX", readonly=True)
            _, data = imap.search(None, "SINCE", since)
            ids = data[0].split() if data and data[0] else []
            for num in ids:
                _, parts = imap.fetch(num, "(BODY.PEEK[])")
                raw = next((p[1] for p in parts if isinstance(p, tuple)), None)
                if not raw:
                    continue
                message = email.message_from_bytes(raw, policy=email.policy.default)
                message_id = (message.get("Message-ID") or "").strip()
                if not message_id:
                    continue
                with db.connect() as conn:
                    if _already_seen(conn, message_id):
                        continue
                    _mark_seen(conn, message_id)
                if _is_bounce(message):
                    recipient = _failed_recipient(message)
                    if recipient:
                        handle_bounce(recipient, message_id)
                        handled += 1
                    continue
                sender = parseaddr(message.get("From", ""))[1].lower()
                with db.connect() as conn:
                    contact = conn.execute(
                        "SELECT c.lead_id, l.ref_code FROM contacts c JOIN leads l ON l.id = c.lead_id WHERE c.email = ?",
                        (sender,)).fetchone()
                if not contact:
                    continue
                subject = str(message.get("Subject", ""))
                if unsubscribe_token(contact["ref_code"]) in subject:
                    conversation.stop_lead(contact["lead_id"], reason="unsubscribe")
                    handled += 1
                    continue
                conversation.handle_inbound(
                    lead_id=contact["lead_id"], channel="email", text=_plain_text(message),
                    provider_msg_id=message_id, subject=subject,
                )
                handled += 1
            imap.logout()
        except (imaplib.IMAP4.error, OSError) as exc:
            log.warning("IMAP poll failed for %s: %s", mailbox, exc)
            activity.event("reply", f"Could not open the inbox {mailbox}", "warn")
    return handled


# ---------- daily housekeeping ----------

def sweep_no_response(days_after_last: int = 4) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days_after_last)).isoformat(timespec="seconds")
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT l.id FROM leads l WHERE l.state = ?
               AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.lead_id = l.id AND m.status IN ('scheduled','queued'))
               AND (SELECT MAX(sent_at) FROM messages m WHERE m.lead_id = l.id AND m.direction = 'out') < ?""",
            (db.CONTACTED, cutoff),
        ).fetchall()
        for r in rows:
            db.set_lead_state(conn, r["id"], db.NO_RESPONSE)
    return len(rows)


def bounce_guard() -> str | None:
    """Pause cold sends when the 7-day bounce rate passes BOUNCE_PAUSE_RATE."""
    s = get_settings()
    note = None
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    with db.connect() as conn:
        sent = conn.execute("SELECT COUNT(*) n FROM messages WHERE direction='out' AND status='sent' AND kind IN "
                            "('first','followup1','followup2') AND sent_at >= ?", (since,)).fetchone()["n"]
        bounced = conn.execute("SELECT COUNT(*) n FROM messages WHERE kind='bounce' AND created_at >= ?",
                               (since,)).fetchone()["n"]
        if sent >= s.bounce_min_sample and bounced / sent > s.bounce_pause_rate:
            db.set_setting(conn, "paused", "1")
            note = f"Cold sends paused: {bounced} bounces out of {sent} sends in 7 days. Fix the list, then /resume."
    if note:  # after the transaction, so the send can be recorded
        activity.event("send", note, "warn")
        notify.tg_send(note)
    return note
