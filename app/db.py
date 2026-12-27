"""SQLite storage. One file, no server, free.

Every job opens its own short connection (WAL mode), so the scheduler threads
and the web server can share the database safely.
"""

from __future__ import annotations

import secrets
import sqlite3
import string
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    business_name TEXT,
    website TEXT,
    domain TEXT UNIQUE,
    phone TEXT,
    city TEXT,
    category TEXT,
    snippet TEXT,
    site_text TEXT,
    raw_json TEXT,
    state TEXT NOT NULL DEFAULT 'new',
    fit_score INTEGER,
    fit_reasons TEXT,
    personal_hook TEXT,
    ref_code TEXT UNIQUE NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leads_state ON leads(state);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    email TEXT UNIQUE,
    email_source TEXT,
    wa_number TEXT UNIQUE,
    name TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    channel TEXT NOT NULL,
    interest_score INTEGER NOT NULL DEFAULT 0,
    ai_reply_count INTEGER NOT NULL DEFAULT 0,
    last_inbound_at TEXT,
    mode TEXT NOT NULL DEFAULT 'ai',
    mailbox TEXT,
    UNIQUE (lead_id, channel)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    channel TEXT NOT NULL,
    direction TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject TEXT,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    mailbox TEXT,
    provider_msg_id TEXT UNIQUE,
    thread_root_id TEXT,
    intent TEXT,
    score_after INTEGER,
    scheduled_for TEXT,
    sent_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_status ON messages(status);
CREATE INDEX IF NOT EXISTS idx_messages_lead ON messages(lead_id);

CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    telegram_msg_id INTEGER,
    decision TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS suppression (
    id INTEGER PRIMARY KEY,
    email TEXT,
    domain TEXT,
    wa_number TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_supp_email ON suppression(email);
CREATE INDEX IF NOT EXISTS idx_supp_domain ON suppression(domain);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY,
    workflow TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_inr REAL NOT NULL,
    lead_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_created ON llm_calls(created_at);

CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY,
    service TEXT NOT NULL,
    action TEXT NOT NULL,
    ok INTEGER NOT NULL,
    cost_inr REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_created ON api_calls(created_at);
CREATE INDEX IF NOT EXISTS idx_api_service ON api_calls(service);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    step TEXT NOT NULL,
    text TEXT NOT NULL,
    level TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

# Lead states
NEW = "new"
ENRICHED = "enriched"
DEAD = "dead"
QUALIFIED = "qualified"
REJECTED = "rejected"
DRAFTED = "drafted"          # first email waiting for your approval
READY = "ready"              # approved, waiting for a send slot
CONTACTED = "contacted"
NO_RESPONSE = "no_response"
IN_CONVERSATION = "in_conversation"
HANDED_OFF = "handed_off"
STOPPED = "stopped"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_ref_code() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(6))


@contextmanager
def connect(path: str | None = None, timeout: float = 30) -> Iterator[sqlite3.Connection]:
    db_path = path or get_settings().db_path
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: str | None = None) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        defaults = {
            "approval_mode": get_settings().approval_mode_default,
            "paused": "0",
        }
        for key, value in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (key, value))


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def is_suppressed(conn: sqlite3.Connection, *, email: str | None = None, domain: str | None = None,
                  wa_number: str | None = None) -> bool:
    clauses, params = [], []
    if email:
        clauses.append("lower(email) = lower(?)")
        params.append(email)
    if domain:
        clauses.append("lower(domain) = lower(?)")
        params.append(domain)
    if wa_number:
        clauses.append("wa_number = ?")
        params.append(wa_number)
    if not clauses:
        return False
    row = conn.execute(f"SELECT 1 FROM suppression WHERE {' OR '.join(clauses)} LIMIT 1", params).fetchone()
    return row is not None


def suppress(conn: sqlite3.Connection, *, reason: str, email: str | None = None, domain: str | None = None,
             wa_number: str | None = None) -> None:
    conn.execute(
        "INSERT INTO suppression(email, domain, wa_number, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (email, domain, wa_number, reason, now_iso()),
    )


def insert_lead(conn: sqlite3.Connection, *, source: str, domain: str | None, business_name: str | None,
                website: str | None = None, phone: str | None = None, city: str | None = None,
                category: str | None = None, snippet: str | None = None, raw_json: str | None = None,
                email: str | None = None) -> int | None:
    """Insert a lead unless its domain is known or suppressed. Returns the new id or None."""
    if domain and is_suppressed(conn, domain=domain):
        return None
    if domain and conn.execute("SELECT 1 FROM leads WHERE domain = ?", (domain,)).fetchone():
        return None
    ts = now_iso()
    for _ in range(5):
        try:
            cur = conn.execute(
                """INSERT INTO leads(source, business_name, website, domain, phone, city, category, snippet,
                   raw_json, state, ref_code, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (source, business_name, website, domain, phone, city, category, snippet, raw_json, NEW,
                 new_ref_code(), ts, ts),
            )
            break
        except sqlite3.IntegrityError as exc:
            if "ref_code" in str(exc):
                continue
            return None
    else:
        return None
    lead_id = cur.lastrowid
    if email and not is_suppressed(conn, email=email):
        add_contact_email(conn, lead_id, email, "listing")
    return lead_id


def add_contact_email(conn: sqlite3.Connection, lead_id: int, email: str, source: str) -> bool:
    try:
        conn.execute(
            "INSERT INTO contacts(lead_id, email, email_source, created_at) VALUES (?, ?, ?, ?)",
            (lead_id, email.lower(), source, now_iso()),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def set_lead_state(conn: sqlite3.Connection, lead_id: int, state: str) -> None:
    conn.execute("UPDATE leads SET state = ?, updated_at = ? WHERE id = ?", (state, now_iso(), lead_id))


def get_or_create_conversation(conn: sqlite3.Connection, lead_id: int, channel: str,
                               mailbox: str | None = None) -> sqlite3.Row:
    conn.execute(
        "INSERT OR IGNORE INTO conversations(lead_id, channel, mailbox) VALUES (?, ?, ?)",
        (lead_id, channel, mailbox),
    )
    return conn.execute(
        "SELECT * FROM conversations WHERE lead_id = ? AND channel = ?", (lead_id, channel)
    ).fetchone()


def log_llm_call(conn: sqlite3.Connection, *, workflow: str, model: str, input_tokens: int,
                 output_tokens: int, cost_inr: float, lead_id: int | None) -> None:
    conn.execute(
        """INSERT INTO llm_calls(workflow, model, input_tokens, output_tokens, cost_inr, lead_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (workflow, model, input_tokens, output_tokens, cost_inr, lead_id, now_iso()),
    )
