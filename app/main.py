"""FastAPI app: health check, WhatsApp webhook, small admin API. The scheduler runs in-process."""

from __future__ import annotations

import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse

from app import conversation, dashboard, db, jobs, notify, whatsapp
from app.config import get_settings

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        jobs.start()
    yield
    jobs.stop()


app = FastAPI(title="AI outreach", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


# ---------- dashboard ----------

@app.get("/", include_in_schema=False)
def dashboard_page() -> FileResponse:
    # The page holds no data. It asks for the password and sends it to /api/dashboard.
    return FileResponse(Path(__file__).parent / "static" / "dashboard.html",
                        headers={"Cache-Control": "no-cache", "X-Robots-Tag": "noindex", "X-Frame-Options": "DENY"})


@app.get("/api/dashboard")
def dashboard_data(authorization: str | None = Header(default=None)) -> dict:
    _check_admin(authorization)
    return dashboard.snapshot()


@app.get("/api/leads")
def dashboard_leads(authorization: str | None = Header(default=None)) -> list[dict]:
    _check_admin(authorization)
    return dashboard.leads()


@app.get("/api/leads/{lead_id}")
def dashboard_lead(lead_id: int, authorization: str | None = Header(default=None)) -> dict:
    _check_admin(authorization)
    found = dashboard.lead(lead_id)
    if found is None:
        raise HTTPException(status_code=404, detail="no such business")
    return found


@app.get("/api/messages")
def dashboard_messages(authorization: str | None = Header(default=None)) -> list[dict]:
    _check_admin(authorization)
    return dashboard.conversations()


# ---------- WhatsApp ----------

@app.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def whatsapp_verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
                    challenge: str = Query("", alias="hub.challenge")) -> str:
    expected = get_settings().wa_verify_token
    if mode == "subscribe" and expected and hmac.compare_digest(token, expected):
        return challenge
    raise HTTPException(status_code=403)


@app.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request, background: BackgroundTasks,
                           x_hub_signature_256: str | None = Header(default=None)) -> dict:
    body = await request.body()
    if not whatsapp.verify_signature(body, x_hub_signature_256):
        raise HTTPException(status_code=401)
    payload = json.loads(body or b"{}")
    for item in whatsapp.extract_messages(payload):
        background.add_task(conversation.handle_whatsapp_message, item)
    return {"ok": True}  # Meta needs a fast 200; the work runs after the response


# ---------- admin ----------

def _check_admin(authorization: str | None) -> None:
    token = get_settings().admin_token
    if not token:
        raise HTTPException(status_code=404)
    if not authorization or not hmac.compare_digest(authorization, f"Bearer {token}"):
        raise HTTPException(status_code=401)


@app.get("/admin/status", response_class=PlainTextResponse)
def admin_status(authorization: str | None = Header(default=None)) -> str:
    _check_admin(authorization)
    return notify.status_text()


@app.post("/admin/run/{job}")
def admin_run(job: str, authorization: str | None = Header(default=None)) -> dict:
    _check_admin(authorization)
    try:
        jobs.run_now(job)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"jobs: {', '.join(jobs.JOBS)}")
    return {"started": job}
