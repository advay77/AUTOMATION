"""FastAPI app: health check, WhatsApp webhook, small admin API. The scheduler runs in-process."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from app import conversation, dashboard, db, jobs, notify, whatsapp
from app.config import get_settings

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs full URLs at INFO, and the Telegram bot token is part of its URL.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("app")

PAGE = (Path(__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")
MAX_WEBHOOK_BYTES = 1_000_000
MAX_FAILED_LOGINS = 10
FAILED_LOGIN_WINDOW = 15 * 60
_failed_logins: dict[str, list[float]] = {}


def _content_policy(page: str) -> str:
    """Only the scripts that are in our own page may run, so injected ones cannot read the password."""
    hashes = " ".join("'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
                      for s in re.findall(r"<script>(.*?)</script>", page, re.S))
    return (f"default-src 'none'; script-src {hashes}; style-src 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


CONTENT_POLICY = _content_policy(PAGE)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        jobs.start()
    yield
    jobs.stop()


app = FastAPI(title="AI outreach", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Robots-Tag"] = "noindex"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Strict-Transport-Security"] = "max-age=31536000"
    response.headers["Content-Security-Policy"] = CONTENT_POLICY
    response.headers["Cache-Control"] = "no-cache" if request.url.path == "/" else "no-store"
    return response


@app.get("/health")
def health() -> dict:
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


# ---------- dashboard ----------

@app.get("/", include_in_schema=False)
def dashboard_page() -> HTMLResponse:
    # The page holds no data. It asks for the password and sends it to /api/dashboard.
    return HTMLResponse(PAGE)


@app.get("/api/dashboard")
def dashboard_data(request: Request, authorization: str | None = Header(default=None)) -> dict:
    _check_admin(request, authorization)
    return dashboard.snapshot()


@app.get("/api/leads")
def dashboard_leads(request: Request, authorization: str | None = Header(default=None)) -> list[dict]:
    _check_admin(request, authorization)
    return dashboard.leads()


@app.get("/api/leads/{lead_id}")
def dashboard_lead(request: Request, lead_id: int, authorization: str | None = Header(default=None)) -> dict:
    _check_admin(request, authorization)
    found = dashboard.lead(lead_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such business")
    return found


@app.get("/api/messages")
def dashboard_messages(request: Request, authorization: str | None = Header(default=None)) -> list[dict]:
    _check_admin(request, authorization)
    return dashboard.conversations()


# ---------- WhatsApp ----------

@app.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def whatsapp_verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
                    challenge: str = Query("", alias="hub.challenge")) -> str:
    expected = get_settings().wa_verify_token
    if mode == "subscribe" and expected and hmac.compare_digest(token.encode(), expected.encode()):
        return challenge
    raise HTTPException(status_code=403)


@app.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request, background: BackgroundTasks,
                           x_hub_signature_256: str | None = Header(default=None)) -> dict:
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_WEBHOOK_BYTES:
            raise HTTPException(status_code=413)
    if not whatsapp.verify_signature(body, x_hub_signature_256):
        raise HTTPException(status_code=401)
    payload = json.loads(body or b"{}")
    for item in whatsapp.extract_messages(payload):
        background.add_task(conversation.handle_whatsapp_message, item)
    return {"ok": True}  # Meta needs a fast 200; the work runs after the response


# ---------- admin ----------

def _visitor(request: Request) -> str:
    # Behind the Cloudflare Tunnel every request comes from the tunnel; Cloudflare sets the real address.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


def _check_admin(request: Request, authorization: str | None) -> None:
    token = get_settings().admin_token
    if not token:
        raise HTTPException(status_code=404)
    who, now = _visitor(request), time.monotonic()
    recent = [t for t in _failed_logins.get(who, []) if now - t < FAILED_LOGIN_WINDOW]
    if len(recent) >= MAX_FAILED_LOGINS:
        raise HTTPException(status_code=429, detail="too many wrong passwords, try again in 15 minutes")
    if not authorization or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        if authorization:
            if len(_failed_logins) > 5000:  # keep memory bounded under an attack from many addresses
                _failed_logins.clear()
            _failed_logins[who] = [*recent, now]
            log.warning("wrong dashboard password from %s", who)
        raise HTTPException(status_code=401)
    _failed_logins.pop(who, None)


@app.get("/admin/status", response_class=PlainTextResponse)
def admin_status(request: Request, authorization: str | None = Header(default=None)) -> str:
    _check_admin(request, authorization)
    return notify.status_text()


@app.post("/admin/run/{job}")
def admin_run(request: Request, job: str, authorization: str | None = Header(default=None)) -> dict:
    _check_admin(request, authorization)
    try:
        jobs.run_now(job)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"jobs: {', '.join(jobs.JOBS)}")
    return {"started": job}
