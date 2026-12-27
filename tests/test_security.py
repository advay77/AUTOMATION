"""Protections that matter once the app is on the public internet."""

import logging

import httpx
import pytest

from app import enrich, main, whatsapp
from tests.test_dashboard import client  # noqa: F401  (fixture)

WRONG = {"Authorization": "Bearer wrong"}
RIGHT = {"Authorization": "Bearer secret"}


@pytest.fixture(autouse=True)
def no_old_failures():
    main._failed_logins.clear()


def test_wrong_passwords_are_blocked_per_address(client):  # noqa: F811
    for _ in range(main.MAX_FAILED_LOGINS):
        assert client.get("/api/dashboard", headers=WRONG).status_code == 401
    assert client.get("/api/dashboard", headers=RIGHT).status_code == 429
    assert client.get("/api/dashboard", headers={**RIGHT, "CF-Connecting-IP": "203.0.113.9"}).status_code == 200


def test_odd_characters_are_refused_not_a_crash(client, monkeypatch):  # noqa: F811
    assert client.get("/api/dashboard", headers={"Authorization": b"Bearer \xe9"}).status_code == 401
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "wa_app_secret", "s")
    assert whatsapp.verify_signature(b"{}", "sha256=\xe9") is False


def test_api_description_is_hidden_and_headers_are_set(client):  # noqa: F811
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    policy = client.get("/").headers["content-security-policy"]
    assert policy.count("'sha256-") == main.PAGE.count("<script>") and "frame-ancestors 'none'" in policy
    assert client.get("/api/leads", headers=RIGHT).headers["cache-control"] == "no-store"


def test_huge_webhook_is_refused(client):  # noqa: F811
    assert client.post("/webhooks/whatsapp", content=b"x" * (main.MAX_WEBHOOK_BYTES + 1)).status_code == 413


def test_tokens_in_urls_are_not_logged():
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/", "http://localhost/", "http://169.254.169.254/latest/meta-data/", "http://10.0.0.5/",
    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://2130706433/", "file:///etc/passwd", "http://", "not a url"])
def test_private_addresses_are_never_fetched(url, monkeypatch):
    def no_request(*_args, **_kwargs):
        raise AssertionError("a request was made")
    monkeypatch.setattr(httpx.Client, "stream", no_request)
    assert enrich.fetch(url) is None


def test_redirect_to_a_private_address_is_not_followed(monkeypatch):
    class Stream:
        def get_extra_info(self, _):
            return ("93.184.215.14", 443)
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/"}, extensions={"network_stream": Stream()})
    real = httpx.Client
    monkeypatch.setattr(enrich, "_public_url", lambda u: u.host == "shop.example")
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    assert enrich.fetch("https://shop.example/") is None
    assert asked == ["https://shop.example/"]
