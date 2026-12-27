"""The scheduler: APScheduler inside the same process as the web server.

Why this and not cron, Celery or n8n: it is free, needs no extra service, survives
restarts with the app (Docker restart policy), and every job is idempotent because
state lives in SQLite. Run exactly ONE app process, or jobs would run twice.

Schedule (times in TIMEZONE, default Asia/Kolkata):
- 07:00 daily          discovery (OpenStreetMap + Serper)
- every 30 min         pipeline: enrich -> score -> draft
- every 10 min         cold sends (only inside the send window, weekdays)
- every 3 min          read inboxes (replies, bounces, unsubscribes)
- every 1 min          send queued replies; retry messages the AI could not process
- every 5 s            Telegram updates (approvals, commands)
- 21:00 daily          no-response sweep, bounce guard, daily digest
- 03:00 daily          SQLite backup (keeps 7 days)
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler

from app import activity, conversation, db, discovery, enrich, mailer, notify, outreach
from app.config import get_settings

log = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_last_error_alert: dict[str, float] = {}


def _guarded(name: str, fn):
    """Run a job, log failures, and ping Telegram at most once an hour per job."""
    def wrapper():
        try:
            with activity.track(name):
                fn()
        except Exception as exc:
            log.exception("job %s failed", name)
            activity.event("system", f"Job '{name}' failed: {type(exc).__name__}", "warn")
            now = time.monotonic()
            if now - _last_error_alert.get(name, -3600) >= 3600:
                _last_error_alert[name] = now
                notify.tg_send(f"Job '{name}' failed: {type(exc).__name__}: {str(exc)[:300]}")
    wrapper.__name__ = f"job_{name}"
    return wrapper


def pipeline() -> None:
    enrich.run_enrich()
    outreach.run_scoring()
    outreach.run_drafting()


def replies() -> None:
    conversation.retry_unprocessed()
    conversation.run_reply_sends()


def evening() -> None:
    mailer.sweep_no_response()
    mailer.bounce_guard()
    notify.tg_send(daily_digest())


def daily_digest() -> str:
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    with db.connect() as conn:
        def count(sql: str) -> int:
            return conn.execute(sql, (since,)).fetchone()[0]
        new_leads = count("SELECT COUNT(*) FROM leads WHERE created_at >= ?")
        sent = count("SELECT COUNT(*) FROM messages WHERE direction='out' AND status='sent' AND sent_at >= ?")
        replies_in = count("SELECT COUNT(*) FROM messages WHERE direction='in' AND kind='reply' AND created_at >= ?")
        bounces = count("SELECT COUNT(*) FROM messages WHERE kind='bounce' AND created_at >= ?")
        hot = count("SELECT COUNT(*) FROM leads WHERE state='handed_off' AND updated_at >= ?")
        spend = conn.execute("SELECT COALESCE(SUM(cost_inr),0) FROM llm_calls WHERE created_at >= ?", (since,)).fetchone()[0]
    return (
        "Daily digest (last 24 h)\n"
        f"New leads: {new_leads}\nEmails sent: {sent}\nReplies: {replies_in}\nBounces: {bounces}\n"
        f"Handed off to you: {hot}\nAI spend: Rs {spend:.2f}\n\n" + notify.status_text()
    )


def backup() -> None:
    activity.prune()
    s = get_settings()
    folder = Path(s.backup_dir)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"outreach-{datetime.now().strftime('%Y%m%d')}.db"
    src = sqlite3.connect(s.db_path)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    for old in sorted(folder.glob("outreach-*.db"))[:-7]:
        old.unlink()


JOBS = {
    "discovery": discovery.run_discovery,
    "pipeline": pipeline,
    "cold_sends": mailer.run_cold_sends,
    "inbox": mailer.poll_inbox,
    "replies": replies,
    "telegram": notify.poll_telegram,
    "evening": evening,
    "backup": backup,
}


def start() -> BackgroundScheduler:
    global _scheduler
    s = get_settings()
    sched = BackgroundScheduler(timezone=s.timezone, job_defaults={"coalesce": True, "max_instances": 1,
                                                                   "misfire_grace_time": 300})
    sched.add_job(_guarded("discovery", JOBS["discovery"]), "cron", hour=7, minute=0, id="discovery", name="discovery")
    sched.add_job(_guarded("pipeline", JOBS["pipeline"]), "interval", minutes=30, id="pipeline", name="pipeline",
                  next_run_time=datetime.now() + timedelta(seconds=30))
    sched.add_job(_guarded("cold_sends", JOBS["cold_sends"]), "interval", minutes=10, id="cold_sends", name="cold_sends")
    sched.add_job(_guarded("inbox", JOBS["inbox"]), "interval", minutes=3, id="inbox", name="inbox")
    sched.add_job(_guarded("replies", JOBS["replies"]), "interval", minutes=1, id="replies", name="replies")
    if s.telegram_bot_token:
        sched.add_job(_guarded("telegram", JOBS["telegram"]), "interval", seconds=5, id="telegram", name="telegram")
    sched.add_job(_guarded("evening", JOBS["evening"]), "cron", hour=21, minute=0, id="evening", name="evening")
    sched.add_job(_guarded("backup", JOBS["backup"]), "cron", hour=3, minute=0, id="backup", name="backup")
    sched.start()
    _scheduler = sched
    log.info("scheduler started with %d jobs", len(sched.get_jobs()))
    return sched


def stop() -> None:
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)


def next_runs() -> dict[str, str]:
    """Next start of every scheduled job, as UTC ISO strings."""
    if _scheduler is None or not _scheduler.running:
        return {}
    return {j.id: j.next_run_time.astimezone(timezone.utc).isoformat(timespec="seconds")
            for j in _scheduler.get_jobs() if j.next_run_time}


def run_now(name: str) -> None:
    """Run one job in a background thread (used by /admin/run and the /discover command)."""
    if name not in JOBS:
        raise KeyError(name)
    threading.Thread(target=_guarded(name, JOBS[name]), daemon=True).start()
