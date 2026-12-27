"""Gemini for bulk work, with the network faked."""

import json

import httpx
import pytest

from app import conversation, dashboard, db, gemini, llm, notify, outreach
from app.config import get_settings
from app.schemas import ConversationTurn, FitScore

ANSWER = {"business_name": "Cafe", "business_type": "Cafe", "fit_score": 80, "reasons": ["old site"], "personal_hook": "PDF menu", "disqualify": False}


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_REQUESTS_PER_MINUTE", "60000")
    get_settings.cache_clear()
    monkeypatch.setattr(gemini.time, "sleep", lambda _s: None)
    calls, replies = [], []

    def post(url, *, json, headers, timeout):
        calls.append({"url": url, "json": json, "headers": headers})
        return replies.pop(0) if len(replies) > 1 else replies[0]

    monkeypatch.setattr(gemini.httpx, "post", post)
    return calls, replies


def ok(answer=ANSWER, finish="STOP"):
    return httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}, "finishReason": finish}],
        "usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 90, "thoughtsTokenCount": 10}})


def score(user="Business: Cafe"):
    return llm.parse(schema=FitScore, system="s", user=user, workflow="score")


def lead():
    with db.connect() as conn:
        lead_id = db.insert_lead(conn, source="osm", domain="cafe.in", business_name="Cafe", email="a@cafe.in")
        db.set_lead_state(conn, lead_id, db.ENRICHED)
    return lead_id


def test_typed_answer_is_free_and_counted(api):
    calls, replies = api
    replies.append(ok())
    assert score().fit_score == 80
    assert calls[0]["headers"]["x-goog-api-key"] == "test-key" and "test-key" not in calls[0]["url"]
    row = dashboard.snapshot()["apis"][0]
    assert (row["name"], row["calls"], row["cost"], row["ready"]) == ("Gemini AI", 1, 0, True)


def test_contact_details_are_removed(api):
    calls, replies = api
    replies.append(ok())
    score("Call +91 98765 43210 or (0731) 255-1234, write to ravi@cafe.in. Open since 2015, score 60.")
    sent = calls[0]["json"]["contents"][0]["parts"][0]["text"]
    assert sent == "Call [phone] or [phone], write to [email]. Open since 2015, score 60."


def test_limit_reached_stops_the_batch_and_keeps_leads(api):
    calls, replies = api
    replies.append(httpx.Response(429, json={"error": {"message": "quota"}}))
    first = lead()
    with db.connect() as conn:
        second = db.insert_lead(conn, source="osm", domain="b.in", business_name="B", email="a@b.in")
        db.set_lead_state(conn, second, db.ENRICHED)
    assert outreach.run_scoring() == 0
    assert len(calls) == 1
    with db.connect() as conn:
        assert {r["state"] for r in conn.execute("SELECT state FROM leads")} == {db.ENRICHED}
    assert first != second


def test_server_error_is_retried(api):
    calls, replies = api
    replies.extend([httpx.Response(503), ok()])
    assert score().fit_score == 80
    assert len(calls) == 2


@pytest.mark.parametrize("reply", [ok(finish="MAX_TOKENS"), ok({"fit_score": "x"}), httpx.Response(200, json={})])
def test_bad_answers_raise(api, reply):
    api[1].append(reply)
    with pytest.raises(llm.LLMError):
        score()


def test_replies_do_not_go_to_gemini(api):
    calls, _ = api
    with pytest.raises(llm.LLMNotConfigured):
        llm.parse(schema=ConversationTurn, system="s", user="private", workflow="conversation")
    assert calls == []


def test_reply_without_claude_key_goes_to_owner(api, monkeypatch):
    alerts = []
    monkeypatch.setattr(notify, "tg_send", lambda text, **_: alerts.append(text))
    lead_id = lead()
    conversation.handle_inbound(lead_id=lead_id, channel="email", text="Tell me more", provider_msg_id="<1@x>")
    with db.connect() as conn:
        assert conn.execute("SELECT state FROM leads WHERE id = ?", (lead_id,)).fetchone()["state"] == db.HANDED_OFF
    assert "Tell me more" in alerts[0]
    assert conversation.retry_unprocessed(min_age_minutes=-1) == 0
