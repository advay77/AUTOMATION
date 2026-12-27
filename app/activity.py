"""What the system is doing: live state, a readable activity log, and outside API usage.

The dashboard reads all three. Recording must never break or slow down a job, so a
failed write is only logged. Call these outside an open write transaction: SQLite
allows one writer at a time.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from app import db
from app.config import get_settings

log = logging.getLogger(__name__)

# Steps of the process, in order. Events and live state use these ids.
STEPS = ("find", "enrich", "score", "write", "approve", "send", "reply", "handoff")

_lock = threading.Lock()
_running: dict[int, dict] = {}     # thread id -> what that thread is doing
_last_runs: dict[str, dict] = {}   # job -> when it last finished, and whether it worked


@contextmanager
def track(job: str):
    """Wrap one job run. Whatever `doing` reports inside it shows as live until it ends."""
    key = threading.get_ident()
    with _lock:
        _running[key] = {"job": job}
    ok = False
    try:
        yield
        ok = True
    finally:
        with _lock:
            _running.pop(key, None)
            _last_runs[job] = {"at": db.now_iso(), "ok": ok}


def doing(step: str, text: str, done: int | None = None, total: int | None = None) -> None:
    """Report the current action. Ignored outside `track`, so nothing can get stuck on screen."""
    with _lock:
        entry = _running.get(threading.get_ident())
        if entry is not None:
            entry.update(step=step, text=text, done=done, total=total, since=db.now_iso())


def running() -> list[dict]:
    with _lock:
        return [dict(e) for e in _running.values() if "step" in e]


def last_runs() -> dict[str, dict]:
    with _lock:
        return {k: dict(v) for k, v in _last_runs.items()}


def _write(sql: str, params: tuple) -> None:
    try:
        with db.connect(timeout=3) as conn:
            conn.execute(sql, params)
    except sqlite3.Error as exc:
        log.warning("activity not recorded: %s", exc)


def event(step: str, text: str, level: str = "info") -> None:
    """level: info, good or warn."""
    _write("INSERT INTO events(step, text, level, created_at) VALUES (?, ?, ?, ?)",
           (step, text[:300], level, db.now_iso()))


def api_call(service: str, action: str, *, ok: bool = True, cost_inr: float = 0.0) -> None:
    _write("INSERT INTO api_calls(service, action, ok, cost_inr, created_at) VALUES (?, ?, ?, ?, ?)",
           (service, action, int(ok), cost_inr, db.now_iso()))


def serper_cost_inr() -> float:
    """Cost of the next Serper search: free until the one-time free searches are used up."""
    s = get_settings()
    with db.connect() as conn:
        used = conn.execute("SELECT COUNT(*) FROM api_calls WHERE service = 'serper' AND ok = 1").fetchone()[0]
    return 0.0 if used < s.serper_free_queries else round(s.serper_usd_per_1000 / 1000 * s.usd_to_inr, 4)


def prune(days: int = 30) -> None:
    """Keep the log small. Cost and usage rows stay, because totals are computed from them."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    _write("DELETE FROM events WHERE created_at < ?", (cutoff,))
