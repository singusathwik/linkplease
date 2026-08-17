import hmac
import hashlib
import json
import uuid
import logging
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any, List

from fastapi import FastAPI, Request, Response, HTTPException, status, Header
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import httpx

from app.config import settings
from app.db import db
from app.worker import worker_engine
from app.rate_limiter import rate_limiter

logger = logging.getLogger("linkplease.api")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: start background workers
    await worker_engine.start()
    yield
    # Shutdown: stop background workers
    await worker_engine.stop()

app = FastAPI(
    title="LinkPlease DM Automation API",
    version="1.0.0",
    description="Automated Instagram DM response system for creators with rate limiting, delivery reconciliation, and deduplication.",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ----------------- Models -----------------
class RuleCreateRequest(BaseModel):
    keyword: str = Field(..., min_length=1, description="Keyword to match in comments (case-insensitive substring)")
    dm_message: str = Field(..., min_length=1, description="DM message text to send to the commenter")

class RuleResponse(BaseModel):
    rule_id: str
    keyword: str
    dm_message: str

class StatsResponse(BaseModel):
    sent: int
    failed: int
    queued: int
    duplicates_blocked: int

class ApplyRequestModel(BaseModel):
    name: str
    email: str
    phone: str
    linkedin_url: str
    whatsapp: Optional[str] = None

class KeygenRequestModel(BaseModel):
    email: str

class ConfigUpdateRequest(BaseModel):
    api_key: Optional[str] = None
    pseudogram_url: Optional[str] = None
    verify_signature: Optional[bool] = None

class SimulateRequestModel(BaseModel):
    webhook_url: str
    count: int = 500
    duration_seconds: int = 10

# ----------------- Required API Contract Routes -----------------

@app.post("/rules", response_model=RuleResponse, status_code=status.HTTP_201_CREATED)
async def create_rule(payload: RuleCreateRequest):
    """
    POST /rules
    Creates a new keyword rule.
    Matches case-insensitively anywhere in comment text.
    """
    rule_id = f"rule_{uuid.uuid4().hex[:8]}"
    created = db.create_rule(
        rule_id=rule_id,
        keyword=payload.keyword.strip(),
        dm_message=payload.dm_message.strip()
    )
    return created


@app.post("/webhook", status_code=status.HTTP_200_OK)
async def receive_webhook(request: Request):
    """
    POST /webhook
    Receives comment events from PseudoGram.
    Must return 200 within 5 seconds.
    Verifies HMAC-SHA256 signature from 'X-PseudoGram-Signature' header.
    """
    # 1. Read raw body for HMAC verification
    raw_body = await request.body()

    # 2. Verify signature if enabled and API_KEY is set
    if settings.VERIFY_SIGNATURE and settings.API_KEY:
        signature_header = request.headers.get("X-PseudoGram-Signature") or request.headers.get("x-pseudogram-signature")
        if not signature_header:
            logger.warning("Webhook rejected: Missing X-PseudoGram-Signature header.")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing signature header")

        expected_sig = hmac.new(
            settings.API_KEY.encode("utf-8"),
            raw_body,
            hashlib.sha256
        ).hexdigest()

        # Handle 'sha256=<hex>' or raw hex
        provided_sig = signature_header
        if provided_sig.startswith("sha256="):
            provided_sig = provided_sig[7:]

        if not hmac.compare_digest(provided_sig.strip(), expected_sig.strip()):
            logger.warning("Webhook rejected: Invalid signature.")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    # 3. Parse JSON
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as e:
        logger.error(f"Failed to parse webhook JSON body: {e}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")

    # 4. Ingest and persist event to database immediately
    result_status, details = db.process_incoming_event(payload)
    logger.info(f"Webhook event processed: {result_status} ({details})")

    # Return 200 immediately
    return {"status": "ok", "result": result_status, "detail": details}


@app.get("/stats", response_model=StatsResponse)
async def get_stats():
    """
    GET /stats
    Reports live accurate stats:
    - sent: DMs confirmed delivered
    - failed: gave up after retries
    - queued: waiting to send or waiting on retry/reconciliation
    - duplicates_blocked: DMs correctly chosen not to send
    """
    return db.get_stats()


# ----------------- Additional Management & UI Endpoints -----------------

@app.get("/api/rules", response_model=List[RuleResponse])
async def list_rules():
    return db.get_rules()

@app.delete("/api/rules/{rule_id}")
async def delete_rule(rule_id: str):
    success = db.delete_rule(rule_id)
    if not success:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"deleted": True, "rule_id": rule_id}

@app.get("/api/events")
async def get_events(limit: int = 50):
    return db.get_recent_events(limit=limit)

@app.get("/api/queue")
async def get_queue(limit: int = 50):
    return db.get_recent_queue(limit=limit)

@app.get("/api/config")
async def get_config():
    return {
        "pseudogram_url": settings.PSEUDOGRAM_API_URL,
        "api_key_set": bool(settings.API_KEY),
        "api_key": settings.API_KEY,
        "verify_signature": settings.VERIFY_SIGNATURE,
        "rate_limit_calls": settings.RATE_LIMIT_CALLS,
        "rate_limit_period": settings.RATE_LIMIT_PERIOD,
        "rate_limiter_status": rate_limiter.get_status()
    }

@app.post("/api/config")
async def update_config(payload: ConfigUpdateRequest):
    if payload.api_key is not None:
        val = payload.api_key.strip()
        if val and "..." not in val:
            settings.API_KEY = val
            _save_env_key(val)
        elif val == "":
            settings.API_KEY = ""
            _save_env_key("")
    if payload.pseudogram_url is not None:
        settings.PSEUDOGRAM_API_URL = payload.pseudogram_url.strip().rstrip("/")
    if payload.verify_signature is not None:
        settings.VERIFY_SIGNATURE = payload.verify_signature
    return {"status": "updated", "config": await get_config()}

def _save_env_key(key: str):
    try:
        with open(".env", "w", encoding="utf-8") as f:
            f.write(f"PSEUDOGRAM_API_KEY={key}\nAPI_KEY={key}\nPSEUDOGRAM_API_URL={settings.PSEUDOGRAM_API_URL}\nVERIFY_SIGNATURE={str(settings.VERIFY_SIGNATURE).lower()}\n")
    except Exception as e:
        logger.warning(f"Could not persist to .env: {e}")


@app.post("/api/apply")
async def apply_to_pseudogram(payload: ApplyRequestModel):
    """Helper proxy to apply for API key at PseudoGram API."""
    url = f"{settings.PSEUDOGRAM_API_URL}/v1/apply"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.post(url, json=payload.dict(exclude_none=True))
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/keygen")
async def get_pseudogram_key(payload: KeygenRequestModel):
    """Helper proxy to fetch API key from PseudoGram API."""
    url = f"{settings.PSEUDOGRAM_API_URL}/v1/keygen"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.post(url, json=payload.dict())
            if resp.status_code == 200:
                data = resp.json()
                if "api_key" in data:
                    settings.API_KEY = data["api_key"]
                    _save_env_key(data["api_key"])
                return data
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/simulate/start")
async def start_simulation(payload: SimulateRequestModel):
    """Helper proxy to trigger a simulation run on PseudoGram API."""
    url = f"{settings.PSEUDOGRAM_API_URL}/v1/simulate/start"
    headers = {}
    if settings.API_KEY:
        headers["X-API-Key"] = settings.API_KEY
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.post(url, json=payload.dict(), headers=headers)
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/simulate/{run_id}/truth")
async def get_simulation_truth(run_id: str):
    """Helper proxy to fetch simulation truth data and compare with our stats."""
    url = f"{settings.PSEUDOGRAM_API_URL}/v1/simulate/{run_id}/truth"
    headers = {}
    if settings.API_KEY:
        headers["X-API-Key"] = settings.API_KEY
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                truth_data = resp.json()
                current_stats = db.get_stats()
                return {
                    "run_id": run_id,
                    "truth": truth_data,
                    "our_stats": current_stats
                }
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

@app.get("/health")
async def health():
    return {"status": "healthy", "service": "LinkPlease DM Engine"}

# Serve frontend dashboard
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
async def serve_index():
    return FileResponse("static/index.html")
