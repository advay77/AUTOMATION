"""End-to-end flow with the model, SMTP and Telegram faked out."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import conversation, db, llm, mailer, notify, outreach
from app.schemas import ConversationTurn, EmailDraft, FitScore, Intent


@pytest.fixture
def sent_mail(monkeypatch):
    outbox = []

    def fake_send(*, mailbox, to, subject, body, in_reply_to=None, unsubscribe_token=None):
        outbox.append({"mailbox": mailbox, "to": to, "subject": subject, "body": body, "in_reply_to": in_reply_to})
        return f"<msg{len(outbox)}@send.test>"

    monkeypatch.setattr(mailer, "send_email", fake_send)
    monkeypatch.setattr(mailer, "local_now", lambda: datetime(2027, 1, 4, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
    monkeypatch.setenv("WARMUP_START_DATE", "2026-12-31")
    from app.config import get_settings
    get_settings.cache_clear()
    return outbox


@pytest.fixture
def alerts(monkeypatch):
    seen = []
    monkeypatch.setattr(notify, "tg_send", lambda text, buttons=None, force_reply=False: seen.append(text) or 1)
    return seen


def fake_llm(monkeypatch, turn: ConversationTurn | None = None):
    def parse(*, schema, **_):
        if schema is FitScore:
            return FitScore(business_name="", business_type="cafe", fit_score=80, reasons=["old site"], personal_hook="Your menu page is a PDF", disqualify=False)
        if schema is EmailDraft:
            return EmailDraft(subject="Quick idea for your menu", body="Hi, saw your menu is a PDF.",
                              followup_1="Just checking in.", followup_2="Last note from me.", claims_used=["svc-web"])
        return turn
    monkeypatch.setattr(llm, "parse", parse)


def make_enriched_lead() -> int:
    with db.connect() as conn:
        lead_id = db.insert_lead(conn, source="osm", domain="cafe.in", business_name="Cafe",
                                 website="https://cafe.in", email="owner@cafe.in")
        db.set_lead_state(conn, lead_id, db.ENRICHED)
    return lead_id


def turn(intent=Intent.question, score=20, reply="Sure, what does your site need most?"):
    return ConversationTurn(intent=intent, interest_score=score, score_reason="r", reply=reply,
                            makes_commitment=False, claims_used=["svc-web"], summary_for_owner="s")


def lead_state(lead_id):
    with db.connect() as conn:
        return conn.execute("SELECT state FROM leads WHERE id = ?", (lead_id,)).fetchone()["state"]


def contacted_lead(monkeypatch, sent_mail):
    fake_llm(monkeypatch)
    lead_id = make_enriched_lead()
    outreach.run_scoring()
    outreach.run_drafting()
    with db.connect() as conn:
        first_id = conn.execute("SELECT id FROM messages WHERE kind = 'first'").fetchone()["id"]
    notify.approve(first_id)
    assert mailer.run_cold_sends() == 1
    return lead_id


def test_full_flow_to_handoff(monkeypatch, sent_mail, alerts):
    lead_id = contacted_lead(monkeypatch, sent_mail)
    assert lead_state(lead_id) == db.CONTACTED
    assert sent_mail[0]["to"] == "owner@cafe.in"
    assert "Reply \"stop\"" in sent_mail[0]["body"]
    with db.connect() as conn:
        scheduled = conn.execute("SELECT COUNT(*) n FROM messages WHERE status = 'scheduled'").fetchone()["n"]
    assert scheduled == 2

    # Lead replies: follow-ups cancelled, reply drafted for approval (manual mode)
    fake_llm(monkeypatch, turn())
    conversation.handle_inbound(lead_id=lead_id, channel="email", text="Tell me more", provider_msg_id="<in1@x>",
                                subject="Re: Quick idea for your menu")
    with db.connect() as conn:
        reply = conn.execute("SELECT * FROM messages WHERE kind = 'reply' AND direction = 'out'").fetchone()
        scheduled = conn.execute("SELECT COUNT(*) n FROM messages WHERE status = 'scheduled'").fetchone()["n"]
    assert reply["status"] == "pending_approval" and scheduled == 0
    assert lead_state(lead_id) == db.IN_CONVERSATION

    # Duplicate delivery of the same inbound message is ignored
    conversation.handle_inbound(lead_id=lead_id, channel="email", text="Tell me more", provider_msg_id="<in1@x>")
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) n FROM messages WHERE direction = 'in'").fetchone()["n"] == 1

    # Owner approves; reply goes out in-thread from the same inbox
    notify.approve(reply["id"])
    assert conversation.run_reply_sends() == 1
    assert sent_mail[-1]["in_reply_to"] == "<in1@x>"
    assert sent_mail[-1]["mailbox"] == sent_mail[0]["mailbox"]

    # Price question: handed off, owner alerted, nothing sent
    fake_llm(monkeypatch, turn(intent=Intent.price_or_budget, score=40, reply=""))
    before = len(sent_mail)
    conversation.handle_inbound(lead_id=lead_id, channel="email", text="How much?", provider_msg_id="<in2@x>")
    assert lead_state(lead_id) == db.HANDED_OFF
    assert len(sent_mail) == before
    assert any("Hot lead" in a for a in alerts)


def test_unsubscribe_stops_and_suppresses(monkeypatch, sent_mail, alerts):
    lead_id = contacted_lead(monkeypatch, sent_mail)
    fake_llm(monkeypatch, turn(intent=Intent.unsubscribe, score=0, reply=""))
    conversation.handle_inbound(lead_id=lead_id, channel="email", text="stop", provider_msg_id="<in9@x>")
    assert lead_state(lead_id) == db.STOPPED
    with db.connect() as conn:
        assert db.is_suppressed(conn, email="owner@cafe.in")
        live = conn.execute("SELECT COUNT(*) n FROM messages WHERE status IN ('scheduled','queued')").fetchone()["n"]
    assert live == 0


def test_reject_first_email(monkeypatch, sent_mail, alerts):
    fake_llm(monkeypatch)
    lead_id = make_enriched_lead()
    outreach.run_scoring()
    outreach.run_drafting()
    with db.connect() as conn:
        first_id = conn.execute("SELECT id FROM messages WHERE kind = 'first'").fetchone()["id"]
    notify.reject(first_id)
    assert lead_state(lead_id) == db.REJECTED
    assert mailer.run_cold_sends() == 0


def test_bounce_guard_pauses(monkeypatch, alerts):
    with db.connect() as conn:
        lead_id = db.insert_lead(conn, source="osm", domain="x.in", business_name="X")
        ts = db.now_iso()
        for i in range(20):
            conn.execute("INSERT INTO messages(lead_id, channel, direction, kind, body, status, sent_at, created_at) "
                         "VALUES (?, 'email', 'out', 'first', 'b', 'sent', ?, ?)", (lead_id, ts, ts))
        conn.execute("INSERT INTO messages(lead_id, channel, direction, kind, body, status, created_at) "
                     "VALUES (?, 'email', 'in', 'bounce', 'b', 'received', ?)", (lead_id, ts))
    assert mailer.bounce_guard() is not None
    with db.connect() as conn:
        assert db.get_setting(conn, "paused") == "1"


def test_api_health_and_whatsapp_verify(monkeypatch):
    monkeypatch.setenv("WA_VERIFY_TOKEN", "tok")
    from app.config import get_settings
    get_settings.cache_clear()
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as client:
        assert client.get("/health").json() == {"ok": True}
        ok = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "tok",
                                                      "hub.challenge": "42"})
        assert ok.status_code == 200 and ok.text == "42"
        assert client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "no",
                                                        "hub.challenge": "42"}).status_code == 403
        assert client.post("/webhooks/whatsapp", content=b"{}").status_code == 401


def test_no_drafts_without_a_real_facts_sheet(monkeypatch, sent_mail, alerts):
    fake_llm(monkeypatch)
    lead_id = make_enriched_lead()
    outreach.run_scoring()
    monkeypatch.setenv("FACTS_PATH", "no-such-facts.yaml")
    from app.config import get_settings
    get_settings.cache_clear()
    assert outreach.run_drafting() == 0
    assert lead_state(lead_id) == db.QUALIFIED
