"""Read-only numbers for the dashboard page: live work, process steps, API cost, leads."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from app import activity, db, jobs, llm, mailer
from app.config import get_settings

demo = False  # set by scripts/demo.py only, so the page can say the data is made up

# Claude workflow -> (step, plain name)
WORKFLOWS = {
    "discovery_queries": ("find", "Thinking of searches"),
    "score": ("score", "Scoring businesses"),
    "draft": ("write", "Writing emails"),
    "conversation": ("reply", "Replying to people"),
}
SERVICES = {
    "gemini": "Gemini AI",
    "claude": "Claude AI",
    "serper": "Google search (Serper)",
    "openstreetmap": "OpenStreetMap",
    "websites": "Reading websites",
    "hunter": "Hunter email finder",
    "email": "Sending email",
    "telegram": "Telegram",
    "whatsapp": "WhatsApp",
}
STEP_JOB = {"find": "discovery", "enrich": "pipeline", "score": "pipeline", "write": "pipeline",
            "send": "cold_sends", "reply": "inbox"}
COLD = "kind IN ('first','followup1','followup2')"

# Everything that costs money, as one list: (created_at, what, cost_inr)
SPEND = ("SELECT created_at, workflow AS what, cost_inr FROM llm_calls WHERE cost_inr > 0 "
         "UNION ALL SELECT created_at, service, cost_inr FROM api_calls WHERE cost_inr > 0")
# Every successful AI call and Google search, the two things that have a credit limit
USE = ("SELECT created_at, workflow AS what, cost_inr FROM llm_calls "
       "UNION ALL SELECT created_at, service, cost_inr FROM api_calls WHERE service = 'serper' AND ok = 1")


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _spend_label(what: str) -> str:
    return WORKFLOWS[what][1] if what in WORKFLOWS else SERVICES.get(what, what)


def _buckets(conn, starts: list[datetime], key) -> list[dict]:
    """Cost and calls per bucket. `key` turns a UTC minute into the bucket it belongs to."""
    parts: dict = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    for r in conn.execute(f"SELECT substr(created_at, 1, 16) m, what, SUM(cost_inr) c, COUNT(*) n FROM ({USE}) "
                          "WHERE created_at >= ? GROUP BY m, what", (_utc(starts[0]),)):
        cell = parts[key(datetime.fromisoformat(r["m"]).replace(tzinfo=timezone.utc))][_spend_label(r["what"])]
        cell[0] += r["c"]
        cell[1] += r["n"]
    return [{"start": _utc(s), "cost": sum(v[0] for v in parts[key(s)].values()),
             "calls": sum(v[1] for v in parts[key(s)].values()),
             "parts": {k: {"cost": v[0], "calls": v[1]} for k, v in parts[key(s)].items()}} for s in starts]


def _minute_buckets(conn, now: datetime) -> list[dict]:
    this_minute = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return _buckets(conn, [this_minute - timedelta(minutes=59 - i) for i in range(60)], lambda t: t)


def _day_buckets(conn, now: datetime, days: int = 14) -> list[dict]:
    starts = [datetime.combine(now.date() - timedelta(days=days - 1 - i), time.min, tzinfo=now.tzinfo)
              for i in range(days)]
    return _buckets(conn, starts, lambda t: t.astimezone(now.tzinfo).date())


def _cost(conn, now: datetime, day: str, month: str) -> dict:
    def spent(since: str = "") -> float:
        return conn.execute(f"SELECT COALESCE(SUM(cost_inr), 0) FROM ({SPEND}) WHERE created_at >= ?",
                            (since,)).fetchone()[0]

    minutes = _minute_buckets(conn, now)
    today = spent(day)
    first = conn.execute(f"SELECT MIN(created_at) FROM ({SPEND})").fetchone()[0]
    pace = None  # only shown once there is a full day to judge from
    if first:
        age = (now - datetime.fromisoformat(first)).total_seconds() / 86400
        if age >= 1:
            window = min(age, 7)
            pace = spent(_utc(now - timedelta(days=window))) / window * 30
    minutes_today = max((now - datetime.fromisoformat(day)).total_seconds() / 60, 1)
    return {
        "this_minute": minutes[-1]["cost"], "last_hour": sum(m["cost"] for m in minutes),
        "per_minute_today": today / minutes_today, "today": today, "month": spent(month), "total": spent(),
        "month_pace": pace, "minutes": minutes, "days": _day_buckets(conn, now),
    }


def _work(conn, day: str) -> list[dict]:
    """Claude cost split by the kind of work it did."""
    rows = {r["workflow"]: r for r in conn.execute(
        """SELECT workflow, COUNT(*) calls, SUM(input_tokens + output_tokens) tokens, SUM(cost_inr) total,
                  SUM(CASE WHEN created_at >= ? THEN cost_inr ELSE 0 END) today
           FROM llm_calls GROUP BY workflow""", (day,))}
    out = []
    for key, (_, name) in WORKFLOWS.items():
        r = rows.get(key)
        out.append({"name": name, "calls": r["calls"] if r else 0, "tokens": r["tokens"] if r else 0,
                    "today": r["today"] if r else 0, "total": r["total"] if r else 0})
    return out


def _apis(conn, day: str, month: str) -> list[dict]:
    s = get_settings()
    rows = {r["service"]: dict(r) for r in conn.execute(
        """SELECT service, COUNT(*) calls, SUM(created_at >= ?) today, SUM(created_at >= ?) month,
                  SUM(ok = 0) failed, SUM(cost_inr) cost FROM api_calls GROUP BY service""", (day, month))}
    empty = {"calls": 0, "today": 0, "month": 0, "failed": 0, "cost": 0}
    for ai, match in (("gemini", "LIKE"), ("claude", "NOT LIKE")):
        good = conn.execute(f"SELECT COUNT(*) calls, COALESCE(SUM(created_at >= ?), 0) today, "
                            f"COALESCE(SUM(cost_inr), 0) cost FROM llm_calls WHERE model {match} 'gemini%'",
                            (day,)).fetchone()
        bad = rows.get(ai, empty)  # api_calls only holds the failed AI calls
        rows[ai] = {**empty, "calls": good["calls"] + bad["calls"], "today": good["today"] + bad["today"],
                    "failed": bad["failed"], "cost": good["cost"]}
    boxes = len(s.mailbox_list())
    ready = {
        "gemini": llm.configured("gemini"), "claude": llm.configured("claude"),
        "serper": bool(s.serper_api_key), "openstreetmap": bool(s.osm_enabled and s.osm_area_list()),
        "websites": True, "hunter": bool(s.hunter_api_key), "email": boxes > 0,
        "telegram": bool(s.telegram_bot_token and s.telegram_chat_id),
        "whatsapp": bool(s.wa_phone_number_id and s.wa_access_token),
    }
    out = []
    for key, name in SERVICES.items():
        r = {**empty, **rows.get(key, {})}
        free = ""
        if key == "serper":
            free = f"{max(s.serper_free_queries - (r['calls'] - r['failed']), 0):,} free searches left"
        elif key in ("gemini", "claude") and ready[key]:
            jobs_done = [n for n, p in (("searches, scoring, emails", s.bulk_provider), ("replies", s.chat_provider))
                         if p == key]
            free = f"Does {' and '.join(jobs_done)}" if jobs_done else "Connected, not used"
            if key == "gemini" and not (s.gemini_price_in_per_mtok or s.gemini_price_out_per_mtok):
                free += ". Free tier"
        out.append({"name": name, "ready": demo or ready[key], "calls": r["calls"], "today": r["today"],
                    "failed": r["failed"], "cost": r["cost"], "note": free})
    return out


def _steps(conn, now: datetime, day: str, month: str) -> list[dict]:
    s = get_settings()

    def n(sql: str, *params) -> int:
        return conn.execute(sql, params).fetchone()[0]

    def state(*names: str) -> int:
        return n(f"SELECT COUNT(*) FROM leads WHERE state IN ({','.join('?' * len(names))})", *names)

    def pair(sql: str, column: str) -> tuple[int, int]:
        """(all time, today)"""
        return n(sql), n(f"{sql} AND {column} >= ?", day)

    cap = mailer.cap_for(now.date()) * len(s.mailbox_list()) if demo or now.weekday() < 5 else 0
    sent = pair(f"SELECT COUNT(*) FROM messages WHERE direction='out' AND status='sent' AND {COLD}", "sent_at")
    auto = db.get_setting(conn, "approval_mode") == "auto"
    data = {
        "find": ("Find businesses", "found", *pair("SELECT COUNT(*) FROM leads WHERE 1=1", "created_at"), 0, ""),
        "enrich": ("Find their email", "emails found",
                   *pair("SELECT COUNT(DISTINCT lead_id) FROM contacts WHERE email IS NOT NULL", "created_at"),
                   state(db.NEW), f"{state(db.DEAD)} had no email"),
        "score": ("Check the fit", "scored",
                  n("SELECT COUNT(*) FROM leads WHERE fit_score IS NOT NULL"),
                  n("SELECT COUNT(DISTINCT lead_id) FROM llm_calls WHERE workflow='score' AND created_at >= ?", day),
                  state(db.ENRICHED),
                  f"{n('SELECT COUNT(*) FROM leads WHERE fit_score >= ?', s.fit_threshold)} scored {s.fit_threshold} or more"),
        "write": ("Write the email", "written",
                  *pair("SELECT COUNT(*) FROM messages WHERE direction='out' AND kind='first'", "created_at"),
                  state(db.QUALIFIED), ""),
        "approve": ("You approve", "approved",
                    *pair("SELECT COUNT(*) FROM approvals WHERE decision IN ('approved','edited')", "decided_at"),
                    n("SELECT COUNT(*) FROM messages WHERE status='pending_approval'"),
                    "Auto mode is on" if auto else "On Telegram"),
        "send": ("Send the email", "sent", *sent,
                 n("SELECT COUNT(*) FROM messages WHERE status='queued' AND kind='first'"),
                 f"Limit today: {cap}"),
        "reply": ("Talk to replies", "replies received",
                  *pair("SELECT COUNT(*) FROM messages WHERE direction='in' AND kind='reply'", "created_at"),
                  n("SELECT COUNT(*) FROM messages WHERE (direction='in' AND status='received' AND kind='reply') "
                    "OR (direction='out' AND kind='reply' AND status='queued')"),
                  f"{state(db.IN_CONVERSATION)} chats open"),
        "handoff": ("Hand over to you", "hot leads",
                    *pair("SELECT COUNT(*) FROM leads WHERE state='handed_off'", "updated_at"), 0, ""),
    }
    runs = jobs.next_runs()
    live = {r["step"] for r in activity.running()}
    return [{"id": key, "name": name, "unit": unit, "total": total, "today": today, "waiting": waiting, "note": note,
             "next_run": runs.get(STEP_JOB.get(key, "")), "live": key in live}
            for key, (name, unit, total, today, waiting, note) in data.items()]


def _funnel(conn) -> list[dict]:
    """How many businesses got at least this far."""
    s = get_settings()

    def n(sql: str, *params) -> int:
        return conn.execute(sql, params).fetchone()[0]

    msgs = "SELECT COUNT(DISTINCT lead_id) FROM messages WHERE "
    return [
        {"id": "find", "name": "Found", "count": n("SELECT COUNT(*) FROM leads"),
         "waiting": n("SELECT COUNT(*) FROM leads WHERE state = 'new'"), "wait": "still to look up"},
        {"id": "enrich", "name": "Email found",
         "count": n("SELECT COUNT(DISTINCT lead_id) FROM contacts WHERE email IS NOT NULL"),
         "waiting": n("SELECT COUNT(*) FROM leads WHERE state = 'enriched'"), "wait": "to score"},
        {"id": "score", "name": "Good fit",
         "count": n("SELECT COUNT(*) FROM leads WHERE fit_score >= ? AND state != 'rejected'", s.fit_threshold),
         "waiting": n("SELECT COUNT(*) FROM leads WHERE state = 'qualified'"), "wait": "need an email written"},
        {"id": "write", "name": "Email written", "count": n(msgs + "direction='out' AND kind='first'"),
         "waiting": n("SELECT COUNT(*) FROM messages WHERE kind='first' AND status='pending_approval'"),
         "wait": "need your OK"},
        {"id": "send", "name": "Email sent",
         "count": n(msgs + "direction='out' AND kind='first' AND status='sent'"),
         "waiting": n("SELECT COUNT(*) FROM messages WHERE kind='first' AND status='queued'"), "wait": "ready to send"},
        {"id": "reply", "name": "Replied", "count": n(msgs + "direction='in' AND kind='reply'"),
         "waiting": 0, "wait": ""},
        {"id": "handoff", "name": "Hot lead", "count": n("SELECT COUNT(*) FROM leads WHERE state = 'handed_off'"),
         "waiting": 0, "wait": ""},
    ]


def _todo(conn) -> list[str]:
    """What only the owner can do, most urgent first."""
    if demo:
        return []
    s = get_settings()
    out = []
    if not llm.configured(s.bulk_provider):
        out.append(f"Add your {s.bulk_provider.capitalize()} key, so businesses can be scored")
    if not Path(s.facts_path).exists():
        out.append("Add your details in facts.yaml, so emails can be written")
    waiting = conn.execute("SELECT COUNT(*) FROM messages WHERE status = 'pending_approval'").fetchone()[0]
    if waiting:
        out.append(f"Approve {waiting} waiting {'email' if waiting == 1 else 'emails'} on Telegram")
    if not (s.telegram_bot_token and s.telegram_chat_id):
        out.append("Connect Telegram, so you can approve emails")
    if not s.mailbox_list():
        out.append("Add your email inboxes, so emails can be sent")
    elif not llm.configured(s.chat_provider):
        out.append(f"Add your {s.chat_provider.capitalize()} key, so replies can be answered")
    return out


def _usage(conn) -> dict:
    s = get_settings()
    tokens = {r["ai"]: dict(r) for r in conn.execute(
        """SELECT CASE WHEN model LIKE 'gemini%' THEN 'gemini' ELSE 'claude' END ai, COUNT(*) calls,
                  SUM(input_tokens) tokens_in, SUM(output_tokens) tokens_out, SUM(cost_inr) cost
           FROM llm_calls GROUP BY ai""")}
    empty = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0}
    searches = conn.execute("SELECT COUNT(*) FROM api_calls WHERE service='serper' AND ok = 1").fetchone()[0]
    return {"gemini": tokens.get("gemini", empty), "claude": tokens.get("claude", empty),
            "gemini_free": not (s.gemini_price_in_per_mtok or s.gemini_price_out_per_mtok),
            "searches": searches, "searches_free": s.serper_free_queries}


def leads() -> list[dict]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT l.id, l.business_name name, l.domain, l.city, l.fit_score score, l.state,
                      (SELECT email FROM contacts c WHERE c.lead_id = l.id AND email IS NOT NULL LIMIT 1) email
               FROM leads l ORDER BY l.fit_score IS NULL, l.fit_score DESC, l.id DESC LIMIT 1000""")]


def lead(lead_id: int) -> dict | None:
    with db.connect() as conn:
        row = conn.execute(
            """SELECT id, business_name name, domain, website, phone, city, category, snippet, source, state,
                      fit_score score, fit_reasons reasons, personal_hook hook, created_at FROM leads WHERE id = ?""",
            (lead_id,)).fetchone()
        if row is None:
            return None
        contact = conn.execute("SELECT email, email_source FROM contacts WHERE lead_id = ? AND email IS NOT NULL LIMIT 1",
                               (lead_id,)).fetchone()
        return {**dict(row), "email": contact["email"] if contact else None,
                "messages": [dict(m) for m in conn.execute(
                    "SELECT direction, channel, kind, subject, body, status, scheduled_for, "
                    "COALESCE(sent_at, created_at) at FROM messages WHERE lead_id = ? ORDER BY id", (lead_id,))]}


def conversations() -> list[dict]:
    """Every business we wrote to or heard from, latest first, with its newest message."""
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT l.id, l.business_name name, l.domain, l.state, m.direction, m.subject, m.body, m.status,
                      COALESCE(m.sent_at, m.created_at) at
               FROM leads l JOIN messages m ON m.id = (
                   SELECT id FROM messages WHERE lead_id = l.id AND status NOT IN ('held', 'scheduled', 'cancelled')
                   ORDER BY id DESC LIMIT 1)
               ORDER BY at DESC, m.id DESC LIMIT 300""")]


def snapshot() -> dict:
    now = mailer.local_now()
    day = mailer.local_day_start_utc(now)
    month = _utc(datetime.combine(now.date().replace(day=1), time.min, tzinfo=now.tzinfo))
    week = _utc(now - timedelta(days=7))
    names = {"discovery": "Find new businesses", "pipeline": "Find emails, score, write", "cold_sends": "Send emails",
             "inbox": "Check inbox", "replies": "Send replies", "evening": "Daily report", "backup": "Backup"}
    runs, last = jobs.next_runs(), activity.last_runs()
    with db.connect() as conn:
        sent = conn.execute(f"SELECT COUNT(*) FROM messages WHERE direction='out' AND status='sent' AND {COLD} "
                            "AND sent_at >= ?", (week,)).fetchone()[0]
        bounced = conn.execute("SELECT COUNT(*) FROM messages WHERE kind='bounce' AND created_at >= ?",
                               (week,)).fetchone()[0]
        return {
            "now": _utc(now), "timezone": get_settings().timezone, "demo": demo,
            "scheduler": demo or bool(runs), "paused": db.get_setting(conn, "paused") == "1",
            "mode": db.get_setting(conn, "approval_mode"),
            "ai_missing": "" if demo or llm.configured(get_settings().bulk_provider)
                          else get_settings().bulk_provider.capitalize(),
            "running": activity.running(),
            "steps": _steps(conn, now, day, month),
            "cost": _cost(conn, now, day, month),
            "work": _work(conn, day), "usage": _usage(conn), "funnel": _funnel(conn), "todo": _todo(conn),
            "apis": _apis(conn, day, month),
            "events": [dict(r) for r in conn.execute(
                "SELECT step, text, level, created_at FROM events ORDER BY id DESC LIMIT 60")],
            "schedule": [{"name": names[k], "next": runs.get(k), "last": last.get(k)} for k in names],
            "bounce": {"sent": sent, "bounced": bounced},
        }
