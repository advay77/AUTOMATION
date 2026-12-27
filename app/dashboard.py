"""Read-only numbers for the dashboard page: live work, process steps, API cost, leads."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone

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


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _spend_label(what: str) -> str:
    return WORKFLOWS[what][1] if what in WORKFLOWS else SERVICES.get(what, what)


def _minute_buckets(conn, now: datetime) -> list[dict]:
    this_minute = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    first = this_minute - timedelta(minutes=59)
    parts: dict[str, dict] = defaultdict(dict)
    for r in conn.execute(f"SELECT substr(created_at, 1, 16) m, what, SUM(cost_inr) c FROM ({SPEND}) "
                          "WHERE created_at >= ? GROUP BY m, what", (_utc(first),)):
        parts[r["m"]][_spend_label(r["what"])] = r["c"]
    out = []
    for i in range(60):
        start = first + timedelta(minutes=i)
        p = parts.get(start.isoformat()[:16], {})
        out.append({"start": _utc(start), "cost": sum(p.values()), "parts": p})
    return out


def _day_buckets(conn, now: datetime, days: int = 14) -> list[dict]:
    first_day = now.date() - timedelta(days=days - 1)
    since = datetime.combine(first_day, time.min, tzinfo=now.tzinfo)
    parts: dict = defaultdict(lambda: defaultdict(float))
    for r in conn.execute(f"SELECT substr(created_at, 1, 16) m, what, SUM(cost_inr) c FROM ({SPEND}) "
                          "WHERE created_at >= ? GROUP BY m, what", (_utc(since),)):
        local = datetime.fromisoformat(r["m"]).replace(tzinfo=timezone.utc).astimezone(now.tzinfo)
        parts[local.date()][_spend_label(r["what"])] += r["c"]
    out = []
    for i in range(days):
        day = first_day + timedelta(days=i)
        p = dict(parts.get(day, {}))
        out.append({"start": _utc(datetime.combine(day, time.min, tzinfo=now.tzinfo)), "cost": sum(p.values()),
                    "parts": p})
    return out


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
            "work": _work(conn, day),
            "apis": _apis(conn, day, month),
            "events": [dict(r) for r in conn.execute(
                "SELECT step, text, level, created_at FROM events ORDER BY id DESC LIMIT 60")],
            "leads": [dict(r) for r in conn.execute(
                "SELECT l.business_name name, l.domain, l.city, l.fit_score score, l.state, l.updated_at, "
                "(SELECT ROUND(SUM(c.cost_inr), 4) FROM llm_calls c WHERE c.lead_id = l.id) cost "
                "FROM leads l ORDER BY l.updated_at DESC, l.id DESC LIMIT 25")],
            "schedule": [{"name": names[k], "next": runs.get(k), "last": last.get(k)} for k in names],
            "bounce": {"sent": sent, "bounced": bounced},
        }
