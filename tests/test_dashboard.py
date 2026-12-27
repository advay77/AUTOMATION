"""Dashboard: password, live state, and cost totals."""

from datetime import datetime, timedelta, timezone

import pytest

from app import activity, dashboard, db, jobs, llm


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "secret")
    from app.config import get_settings
    get_settings.cache_clear()
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


def add_llm(workflow, cost, when=None):
    with db.connect() as conn:
        conn.execute("INSERT INTO llm_calls(workflow, model, input_tokens, output_tokens, cost_inr, created_at) "
                     "VALUES (?, 'm', 100, 50, ?, ?)", (workflow, cost, when or db.now_iso()))


def test_page_is_open_but_data_needs_password(client):
    assert "AI outreach" in client.get("/").text
    assert client.get("/api/dashboard").status_code == 401
    assert client.get("/api/dashboard", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/dashboard", headers={"Authorization": "Bearer secret"}).status_code == 200


def test_no_password_set_means_no_data(client, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "")
    from app.config import get_settings
    get_settings.cache_clear()
    assert client.get("/api/dashboard", headers={"Authorization": "Bearer "}).status_code == 404


def test_costs_add_up_across_claude_and_other_apis():
    now = datetime.now(timezone.utc)
    add_llm("score", 0.5)
    add_llm("draft", 0.25, (now - timedelta(minutes=5)).isoformat(timespec="seconds"))
    add_llm("score", 2.0, (now - timedelta(days=3)).isoformat(timespec="seconds"))
    activity.api_call("serper", "search", cost_inr=0.09)
    snap = dashboard.snapshot()
    cost = snap["cost"]
    assert cost["total"] == pytest.approx(2.84)
    assert cost["last_hour"] == pytest.approx(0.84)
    assert sum(d["cost"] for d in cost["days"]) == pytest.approx(2.84)
    assert len(cost["minutes"]) == 60 and len(cost["days"]) == 14
    assert sum(a["cost"] for a in snap["apis"]) == pytest.approx(cost["total"])
    assert sum(w["total"] for w in snap["work"]) == pytest.approx(2.75)
    assert cost["month_pace"] == pytest.approx(2.84 / 3 * 30, rel=0.01)


def test_live_state_shows_during_a_job_and_clears_after():
    seen = []

    def job():
        activity.doing("score", "Checking Cafe", 1, 4)
        seen.append(dashboard.snapshot())

    jobs._guarded("pipeline", job)()
    assert seen[0]["running"][0]["text"] == "Checking Cafe"
    assert [s["id"] for s in seen[0]["steps"] if s["live"]] == ["score"]
    assert dashboard.snapshot()["running"] == []


def test_failed_job_clears_and_is_logged():
    def job():
        activity.doing("find", "Searching")
        raise ValueError("boom")

    jobs._guarded("discovery", job)()
    snap = dashboard.snapshot()
    assert snap["running"] == []
    assert snap["events"][0]["level"] == "warn"
    assert activity.last_runs()["discovery"]["ok"] is False


def test_serper_costs_money_only_after_free_searches(monkeypatch):
    monkeypatch.setenv("SERPER_FREE_QUERIES", "1")
    from app.config import get_settings
    get_settings.cache_clear()
    assert activity.serper_cost_inr() == 0
    activity.api_call("serper", "search")
    assert activity.serper_cost_inr() == pytest.approx(0.09)


def test_chat_model_has_its_own_price(monkeypatch):
    monkeypatch.setenv("CHAT_PRICE_IN_PER_MTOK", "2")
    from app.config import get_settings
    get_settings.cache_clear()
    assert llm.cost_inr(1_000_000, 0) == pytest.approx(9)
    assert llm.cost_inr(1_000_000, 0, chat=True) == pytest.approx(180)


def test_recording_failure_does_not_break_a_job(monkeypatch):
    import sqlite3

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "connect", locked)
    activity.event("find", "x")
    activity.api_call("serper", "search")
