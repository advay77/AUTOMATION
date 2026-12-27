import hashlib
import hmac
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx

from app import db, enrich, mailer, whatsapp
from app.discovery import domain_of, overpass_query


def test_insert_lead_dedupes_domain_and_respects_suppression():
    with db.connect() as conn:
        first = db.insert_lead(conn, source="osm", domain="shop.in", business_name="Shop")
        dup = db.insert_lead(conn, source="serper", domain="shop.in", business_name="Shop again")
        db.suppress(conn, reason="manual", domain="blocked.in")
        blocked = db.insert_lead(conn, source="osm", domain="blocked.in", business_name="Blocked")
    assert first and dup is None and blocked is None


def test_ref_codes_are_unique_and_six_chars():
    with db.connect() as conn:
        ids = [db.insert_lead(conn, source="osm", domain=f"d{i}.in", business_name="x") for i in range(30)]
        codes = {r["ref_code"] for r in conn.execute("SELECT ref_code FROM leads")}
    assert all(ids) and len(codes) == 30 and all(len(c) == 6 for c in codes)


def test_domain_of():
    assert domain_of("https://www.Example.co.in/contact") == "example.co.in"
    assert domain_of("example.com") == "example.com"
    assert domain_of(None) is None


def test_overpass_query_shapes():
    q = overpass_query('Ind"ore', [("craft", "*"), ("shop", "clothes")], 10)
    assert 'nwr["craft"]["name"]' in q and 'nwr["shop"="clothes"]' in q
    assert '"Indore"' in q and "out center tags 10" in q


def test_osm_waits_when_busy_and_shares_the_daily_limit(monkeypatch):
    from app import discovery
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "osm_areas", "A;B")
    monkeypatch.setattr(get_settings(), "osm_new_per_run", 4)
    monkeypatch.setattr(discovery.time, "sleep", lambda _: None)
    calls = []

    def post(url, data, **_):
        calls.append(data)
        request = httpx.Request("POST", url)
        if len(calls) == 1:
            return httpx.Response(429, request=request)
        area = "a" if '"A"' in data["data"] else "b"
        shops = [{"tags": {"name": "S", "shop": "clothes", "email": f"{area}{i}@gmail.com"}} for i in range(5)]
        return httpx.Response(200, request=request, json={"elements": shops})
    monkeypatch.setattr(discovery.httpx, "post", post)
    assert discovery.run_osm() == 4 and len(calls) == 3
    assert discovery.run_osm() == 4  # carries on with the ones not added yet
    assert discovery.run_osm() == 2
    assert discovery.run_osm() == 0  # nobody is added twice


def test_extract_and_pick_email():
    html = """<html><body><a href="mailto:Info@Shop.in?subject=hi">mail</a>
              Call or write owner@gmail.com, logo@shop.in.png</body></html>"""
    emails = enrich.extract_emails(html)
    assert "info@shop.in" in emails and "owner@gmail.com" in emails
    assert not any(e.endswith(".png") for e in emails)
    assert enrich.pick_email(emails, "shop.in") == "info@shop.in"
    assert enrich.pick_email(["owner@gmail.com"], "shop.in") == "owner@gmail.com"


def test_cap_ramp(monkeypatch):
    monkeypatch.setenv("WARMUP_START_DATE", "2026-12-31")
    from app.config import get_settings
    get_settings.cache_clear()
    assert mailer.cap_for(date(2026, 12, 30)) == 0
    assert mailer.cap_for(date(2026, 12, 31)) == 5
    assert mailer.cap_for(date(2027, 1, 3)) == 11
    assert mailer.cap_for(date(2027, 3, 1)) == 25


def test_send_window():
    tz = ZoneInfo("Asia/Kolkata")
    assert mailer.in_send_window(datetime(2027, 1, 4, 11, 0, tzinfo=tz))       # Monday 11:00
    assert not mailer.in_send_window(datetime(2027, 1, 4, 19, 0, tzinfo=tz))   # after hours
    assert not mailer.in_send_window(datetime(2027, 1, 2, 11, 0, tzinfo=tz))   # Saturday


def test_whatsapp_signature(monkeypatch):
    monkeypatch.setenv("WA_APP_SECRET", "s3cret")
    from app.config import get_settings
    get_settings.cache_clear()
    body = b'{"entry":[]}'
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert whatsapp.verify_signature(body, good)
    assert not whatsapp.verify_signature(body, "sha256=bad")
    assert not whatsapp.verify_signature(body, None)


def test_whatsapp_extract():
    payload = {"entry": [{"changes": [{"value": {
        "contacts": [{"wa_id": "919800000000", "profile": {"name": "Ravi"}}],
        "messages": [{"from": "919800000000", "id": "wamid.1", "type": "text", "text": {"body": "Hi, ref ABC123"}}],
    }}]}]}
    items = whatsapp.extract_messages(payload)
    assert items == [{"from": "919800000000", "text": "Hi, ref ABC123", "id": "wamid.1", "name": "Ravi"}]
