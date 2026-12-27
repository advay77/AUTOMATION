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


def test_business_list_and_details(client):
    with db.connect() as conn:
        lead_id = db.insert_lead(conn, source="serper", domain="cafe.in", business_name="Cafe", email="a@cafe.in")
        conn.execute("UPDATE leads SET fit_score = 80, fit_reasons = 'old site', state = 'qualified'")
        conn.execute("INSERT INTO messages(lead_id, channel, direction, kind, subject, body, status, created_at) "
                     "VALUES (?, 'email', 'out', 'first', 'Hi', 'Hello', 'pending_approval', ?)", (lead_id, db.now_iso()))
    auth = {"Authorization": "Bearer secret"}
    for path in ("/api/leads", f"/api/leads/{lead_id}", "/api/messages"):
        assert client.get(path).status_code == 401
    assert client.get("/api/leads", headers=auth).json()[0]["email"] == "a@cafe.in"
    detail = client.get(f"/api/leads/{lead_id}", headers=auth).json()
    assert detail["reasons"] == "old site" and detail["messages"][0]["body"] == "Hello"
    assert client.get("/api/leads/999", headers=auth).status_code == 404
    assert client.get("/api/messages", headers=auth).json()[0]["status"] == "pending_approval"
    counts = {f["id"]: f["count"] for f in client.get("/api/dashboard", headers=auth).json()["funnel"]}
    assert counts == {"find": 1, "enrich": 1, "score": 1, "write": 1, "send": 0, "reply": 0, "handoff": 0}


def test_usage_counts_tokens_and_searches():
    activity.api_call("serper", "search")
    activity.api_call("serper", "search", ok=False)
    with db.connect() as conn:
        db.log_llm_call(conn, workflow="score", model="gemini-3.5-flash-lite", input_tokens=900, output_tokens=100,
                        cost_inr=0, lead_id=None)
    snap = dashboard.snapshot()
    assert snap["usage"]["searches"] == 1
    assert (snap["usage"]["gemini"]["calls"], snap["usage"]["gemini"]["tokens_in"]) == (1, 900)
    assert sum(m["calls"] for m in snap["cost"]["minutes"]) == 2
    assert sum(d["calls"] for d in snap["cost"]["days"]) == 2


def test_home_page_numbers():
    with db.connect() as conn:
        for i, (score, state, kind) in enumerate(((90, "qualified", "Dentist"), (70, "contacted", "Dentist"),
                                                  (40, "rejected", "Cafe"), (0, "rejected", None))):
            lead_id = db.insert_lead(conn, source="serper", domain=f"b{i}.in", business_name=f"B{i}",
                                     email=f"a@b{i}.in", category=kind)
            conn.execute("UPDATE leads SET fit_score = ?, state = ? WHERE id = ?", (score, state, lead_id))
            if state == "contacted":
                for step in ("first", "followup1"):
                    conn.execute("INSERT INTO messages(lead_id, channel, direction, kind, body, status, sent_at, created_at) "
                                 "VALUES (?, 'email', 'out', ?, 'x', 'sent', ?, ?)",
                                 (lead_id, step, db.now_iso(), db.now_iso()))
    snap = dashboard.snapshot()
    today = {k: v[-1] for k, v in snap["series"]["today"].items()}
    assert today == {k: v[-1] for k, v in snap["series"]["per_day"].items()}
    assert (today["found"], today["good"], today["reached"], today["emails"]) == (4, 2, 1, 2)
    assert len(snap["series"]["times"]) == len(snap["series"]["today"]["found"]) <= 26
    assert snap["confidence"]["score"] == 80
    assert [b["count"] for b in snap["confidence"]["bands"]] == [1, 1, 1, 1]
    assert [b["name"] for b in snap["best"]] == ["B0", "B1"]
    assert snap["types"] == [{"name": "Dentist", "count": 2}]


def test_missing_setup_shows_as_needs(monkeypatch):
    monkeypatch.setenv("FACTS_PATH", "missing.yaml")
    monkeypatch.setenv("MAILBOXES", "")
    monkeypatch.setenv("BULK_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    from app.config import get_settings
    get_settings.cache_clear()
    snap = dashboard.snapshot()
    team = {t["id"]: t["status"] for t in snap["team"]}
    assert (team["write"], team["send"]) == ("Needs your details", "Needs an inbox")
    assert "Send your details" in [t["title"] for t in snap["todo"]]
