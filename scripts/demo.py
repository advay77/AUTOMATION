"""Try the dashboard without keys: python scripts/demo.py, then open http://127.0.0.1:8010

Runs the real pipeline code against made-up businesses in a throwaway database. Claude,
Google, email and Telegram are replaced with local fakes, so it costs nothing and
nothing is sent. The page is marked as demo data. Password: demo
"""

import os
import random
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.update({
    "DB_PATH": str(Path(tempfile.mkdtemp(prefix="outreach-demo-")) / "demo.db"),
    "FACTS_PATH": str(ROOT / "facts.example.yaml"), "DISABLE_SCHEDULER": "1", "ADMIN_TOKEN": "demo",
    "MAILBOXES": "hello@demo.example:x,team@demo.example:x", "ANTHROPIC_API_KEY": "demo", "BULK_PROVIDER": "claude", "SERPER_API_KEY": "demo",
    "HUNTER_API_KEY": "", "TELEGRAM_BOT_TOKEN": "demo", "TELEGRAM_CHAT_ID": "1", "OWNER_EMAIL": "",
    "WA_ACCESS_TOKEN": "", "OSM_ENABLED": "false", "WARMUP_START_DATE": "", "SERPER_QUERIES_PER_RUN": "3",
})

import uvicorn  # noqa: E402

from app.config import Settings  # noqa: E402

Settings.model_config["env_file"] = None  # never read the real .env

from app import conversation, dashboard, db, discovery, enrich, jobs, llm, mailer, notify  # noqa: E402
from app.main import app  # noqa: E402
from app.schemas import ConversationTurn, EmailDraft, FitScore, Intent, SearchQueries  # noqa: E402

KINDS = ["Dental Care", "Bakery", "Realty", "Fitness", "Interiors", "Boutique", "Clinic", "Cafe"]
FIRST = ["Blue Lotus", "Sunrise", "Green Leaf", "Silver Oak", "Riverside", "Golden Gate", "Maple", "Orchid"]
CITIES = ["Indore", "Bhopal", "Ujjain"]
rng = random.Random()
serial = 0


def nap(low: float, high: float) -> None:
    time.sleep(rng.uniform(low, high))


class FakeMessages:
    def parse(self, *, output_format, **_):
        nap(1.2, 3)
        if output_format is SearchQueries:
            out = SearchQueries(queries=[f"{rng.choice(KINDS).lower()} in {rng.choice(CITIES)}" for _ in range(3)])
        elif output_format is FitScore:
            score = rng.randint(35, 95)
            out = FitScore(business_name="", business_type=rng.choice(KINDS), fit_score=score, reasons=["old website"], personal_hook="No online booking", disqualify=False)
        elif output_format is EmailDraft:
            out = EmailDraft(subject="Quick idea for your website", body="Hi, a small idea for you.",
                             followup_1="Checking in.", followup_2="Last note.", claims_used=[])
        else:
            hot = rng.random() < 0.35
            out = ConversationTurn(intent=Intent.wants_call if hot else Intent.question,
                                   interest_score=70 if hot else 25, score_reason="demo",
                                   reply="" if hot else "Happy to help. What matters most to you?",
                                   makes_commitment=False, claims_used=[], summary_for_owner="Demo")
        usage = SimpleNamespace(input_tokens=rng.randint(1500, 3500), output_tokens=rng.randint(200, 700))
        return SimpleNamespace(usage=usage, stop_reason="end_turn", parsed_output=out)


def fake_search(_query):
    global serial
    nap(1, 2)
    results = []
    for _ in range(rng.randint(2, 4)):
        serial += 1
        name = f"{rng.choice(FIRST)} {rng.choice(KINDS)}"
        results.append({"title": name, "link": f"https://{name.lower().replace(' ', '-')}-{serial}.example"})
    return results


def fake_enrich(lead):
    from app import activity
    nap(0.8, 2)
    activity.api_call("websites", "page")
    email = f"hello@{lead['domain']}" if rng.random() < 0.8 else None
    return email, "website" if email else None, "Demo website text"


def fake_send(*, mailbox, **_):
    from app import activity
    nap(1, 2)
    activity.api_call("email", "send")
    return f"<{time.time_ns()}@demo.example>"


def backfill() -> None:
    """Two weeks of past cost, so the daily chart has something to show."""
    now = datetime.now(timezone.utc)
    with db.connect() as conn:
        for day in range(1, 14):
            for _ in range(rng.randint(40, 110)):
                tokens_in, tokens_out = rng.randint(1500, 3500), rng.randint(200, 700)
                conn.execute(
                    "INSERT INTO llm_calls(workflow, model, input_tokens, output_tokens, cost_inr, created_at) "
                    "VALUES (?, 'claude-haiku-5-5', ?, ?, ?, ?)",
                    (rng.choices(["score", "draft", "conversation", "discovery_queries"], [60, 25, 12, 3])[0],
                     tokens_in, tokens_out, llm.cost_inr(tokens_in, tokens_out),
                     (now - timedelta(days=day, minutes=rng.randint(0, 600))).isoformat(timespec="seconds")))


def simulate() -> None:
    while True:
        for job in ("discovery", "pipeline"):
            jobs._guarded(job, jobs.JOBS[job])()
        with db.connect() as conn:
            waiting = [r["id"] for r in conn.execute("SELECT id FROM messages WHERE status = 'pending_approval'")]
        for message_id in waiting[:-1]:
            nap(0.5, 1.5)
            notify.approve(message_id)
        for job in ("cold_sends", "replies"):
            jobs._guarded(job, jobs.JOBS[job])()
        with db.connect() as conn:
            contacted = [r["id"] for r in conn.execute("SELECT id FROM leads WHERE state = 'contacted'")]
        for lead_id in rng.sample(contacted, min(2, len(contacted))):
            jobs._guarded("inbox", lambda lead_id=lead_id: conversation.handle_inbound(
                lead_id=lead_id, channel="email", text="Tell me more", provider_msg_id=f"<{time.time_ns()}@x>",
                subject="Re: Quick idea"))()
        nap(4, 8)


if __name__ == "__main__":
    dashboard.demo = True
    llm._client = SimpleNamespace(messages=FakeMessages())
    discovery.serper_search, enrich.enrich_lead, mailer.send_email = fake_search, fake_enrich, fake_send
    mailer.in_send_window = lambda _now: True
    notify._api = lambda *_a, **_k: {"ok": True, "result": {"message_id": 1}}
    db.init_db()
    backfill()
    threading.Thread(target=simulate, daemon=True).start()
    print("Demo dashboard: http://127.0.0.1:8010  password: demo")
    uvicorn.run(app, host="127.0.0.1", port=8010, log_level="warning")
