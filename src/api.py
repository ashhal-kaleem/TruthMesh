"""
api.py — TruthMesh FastAPI Backend (v3 — production-ready)
──────────────────────────────────────────────────────────

Architecture:
  POST /auth/register   — create account, return JWT
  POST /auth/login      — verify credentials, return JWT
  GET  /me/history      — authenticated user's past claims (paginated)
  GET  /                — health check
  POST /check_claim     — text + optional image → FactCheckResponse (auth optional)

Every successfully fact-checked claim is persisted to PostgreSQL.
Anonymous requests are stored without a user_id.
The RAG vector store is initialised once at startup via `create_vector_store()`.
"""

import base64
import logging
import os
import threading
import time
from collections import defaultdict, deque
import filetype
from contextlib import asynccontextmanager
from typing import List, Optional

log = logging.getLogger(__name__)

# ── Load .env BEFORE any src.* import ────────────────────────────────────────
# database.py and auth.py both read DATABASE_URL / JWT_SECRET_KEY at module
# level (import time).  dotenv must populate os.environ first, otherwise those
# modules capture the hard-coded defaults (sqlite / insecure dev secret).
from dotenv import load_dotenv
load_dotenv()
# ─────────────────────────────────────────────────────────────────────────────

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile, File, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    require_current_user,
    verify_password,
)
from src.database import (
    ClaimRecord,
    EvidenceCitationRecord,
    User,
    get_db,
    init_db,
)
from src.main_agent import TruthMesh, _is_quota_error

# ── Lifespan ──────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup — create DB tables and warm up agent
    init_db()
    yield
    # Shutdown — nothing required

app = FastAPI(
    title="TruthMesh API",
    description="Fact-checking pipeline — 2-call architecture, multimodal, RAG, auth.",
    version="3.0.0",
    lifespan=lifespan,
)

# ── CORS ──────────────────────────────────────────────────────────────────────
_allowed_origins = [
    origin.strip() 
    for origin in os.getenv("CORS_ORIGINS", "").split(",") 
    if origin.strip()
]
if not _allowed_origins:
    _allowed_origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    # Browsers reject credentialed responses for a wildcard origin; auth here
    # is a Bearer header (not cookies), so credentials are only enabled for
    # an explicit origin list.
    allow_credentials=_allowed_origins != ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Rate limiting (Step 4B) ───────────────────────────────────────────────────
# In-memory sliding windows, no extra dependency. This suits the single
# free Render instance: counters reset on restart and are not shared
# across instances. Limits are env-tunable; tests raise them via conftest.

_rate_lock = threading.Lock()
_rate_hits: dict = defaultdict(deque)


def _rate_limit(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _client_ip(request: Request) -> str:
    # Behind Render's proxy the socket peer is the proxy, so the real
    # client is the first X-Forwarded-For entry — but that header is
    # spoofable when not behind a trusted proxy, hence the opt-in flag
    # (set in render.yaml, unset locally).
    if os.getenv("TRUST_PROXY_HEADERS", "").lower() in ("1", "true", "yes"):
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded.strip():
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _enforce_rate_limit(key: str, limit: int, window_seconds: int) -> None:
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits[key]
        while hits and hits[0] <= now - window_seconds:
            hits.popleft()
        if len(hits) >= limit:
            retry_after = max(1, int(hits[0] + window_seconds - now) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now)


def _reset_rate_limits() -> None:
    """Test helper: clear all sliding windows."""
    with _rate_lock:
        _rate_hits.clear()

# ── Agent (built lazily on first /check_claim) ────────────────────────────────
# Building it at import time meant a missing GOOGLE_API_KEY or an unreachable
# pgvector database took the whole API down, including the health check.
_agent: Optional[TruthMesh] = None
_agent_lock = threading.Lock()


def get_agent() -> TruthMesh:
    """Return the shared agent, constructing it on first use.

    Raises HTTP 503 (not an import-time crash) when the pipeline cannot be
    initialised, e.g. GOOGLE_API_KEY is unset or the vector store is down.
    """
    global _agent
    if _agent is None:
        with _agent_lock:
            if _agent is None:
                try:
                    # Production checks live claims: no benchmark date cap on evidence.
                    _agent = TruthMesh(dataset="live")
                except Exception as exc:
                    log.exception("TruthMesh agent initialisation failed")
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="Fact-checking service is not configured or unavailable.",
                    ) from exc
    return _agent


# ── Request / Response schemas ────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    @field_validator("username")
    @classmethod
    def _strip_username(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("username must be at least 3 characters")
        return value

    @field_validator("password")
    @classmethod
    def _password_within_bcrypt_limit(cls, value: str) -> str:
        # bcrypt only uses the first 72 bytes; reject longer passwords
        # instead of silently truncating them.
        if len(value.encode("utf-8")) > 72:
            raise ValueError("password must be at most 72 bytes")
        return value


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class EvidenceCitation(BaseModel):
    url: str
    title: str
    excerpt: str
    credibility_score: str
    bias_label: str


class FactCheckResponse(BaseModel):
    claim: str
    verdict: str = Field(description="SUPPORT | REFUTE | UNCERTAIN")
    confidence: float = Field(description="0.0 – 1.0, derived from evidence credibility")
    reasoning: str
    evidence_citations: List[EvidenceCitation] = Field(default_factory=list)
    image_analyzed: bool
    past_context_used: bool


class ClaimHistoryItem(BaseModel):
    id: int
    claim_text: str
    verdict: str
    confidence: float
    reasoning: str
    image_analyzed: bool
    past_context_used: bool
    created_at: str
    citations: List[EvidenceCitation] = Field(default_factory=list)


# ── Helpers ───────────────────────────────────────────────────────────────────

# Single credibility vocabulary (High/Medium/Low/Unknown) plus the raw
# media-bias dataset wording, so older stored records still score sanely.
_CREDIBILITY_SCORE_MAP = {
    "high": 1.0,
    "very high": 1.0,
    "very_high": 1.0,
    "high credibility": 1.0,
    "medium": 0.6,
    "mostly": 0.75,
    "mostly factual": 0.75,
    "mostly_factual": 0.75,
    "medium credibility": 0.6,
    "mixed": 0.45,
    "mixed credibility": 0.45,
    "low": 0.2,
    "low credibility": 0.2,
    "verylow": 0.1,
    "very low": 0.1,
    "very_low": 0.1,
    "unknown": 0.4,
}


def _compute_confidence(verdict: str, evidence: dict) -> float:
    scores: List[float] = []
    for subclaim in evidence.get("subclaims_with_query_evidence", []):
        for qe in subclaim.get("queries_with_evidence", []):
            for item in qe.get("evidence", []):
                raw = item.get("credibility_score", "Unknown").lower()
                scores.append(_CREDIBILITY_SCORE_MAP.get(raw, 0.4))
    base = sum(scores) / len(scores) if scores else 0.5
    if verdict == "UNCERTAIN":
        return round(min(base, 0.55), 3)
    return round(base, 3)


def _extract_citations(evidence: dict) -> List[EvidenceCitation]:
    seen: set = set()
    citations: List[EvidenceCitation] = []
    for subclaim in evidence.get("subclaims_with_query_evidence", []):
        for qe in subclaim.get("queries_with_evidence", []):
            for item in qe.get("evidence", []):
                url = item.get("url", "")
                if url in seen:
                    continue
                seen.add(url)
                citations.append(EvidenceCitation(
                    url=url,
                    title=item.get("title", ""),
                    excerpt=item.get("excerpt", ""),
                    credibility_score=item.get("credibility_score", "Unknown"),
                    bias_label=item.get("bias_label", "Unknown"),
                ))
    return citations


def _save_claim_to_db(
    db: Session,
    *,
    user_id: Optional[int],
    claim: str,
    verdict: str,
    confidence: float,
    reasoning: str,
    image_analyzed: bool,
    past_context_used: bool,
    citations: List[EvidenceCitation],
) -> ClaimRecord:
    record = ClaimRecord(
        user_id=user_id,
        claim_text=claim,
        verdict=verdict,
        confidence=confidence,
        reasoning=reasoning,
        image_analyzed=image_analyzed,
        past_context_used=past_context_used,
    )
    db.add(record)
    db.flush()   # get record.id without committing

    for cite in citations:
        db.add(EvidenceCitationRecord(
            claim_id=record.id,
            url=cite.url,
            title=cite.title,
            excerpt=cite.excerpt,
            credibility_score=cite.credibility_score,
            bias_label=cite.bias_label,
        ))

    db.commit()
    db.refresh(record)
    return record


# ── Auth endpoints ─────────────────────────────────────────────────────────────

@app.post("/auth/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
def register(req: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    """Register a new user account and return a JWT."""
    _enforce_rate_limit(
        f"auth:{_client_ip(request)}",
        _rate_limit("RATE_LIMIT_AUTH_PER_15MIN", 10), 15 * 60,
    )
    if db.query(User).filter(User.username == req.username).first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{req.username}' is already taken",
        )
    if db.query(User).filter(User.email == str(req.email).lower()).first():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        )
    user = User(
        username=req.username,
        email=str(req.email).lower(),
        hashed_password=hash_password(req.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # Lost a race with a concurrent registration of the same
        # username/email — that is a conflict, not a 500.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username or email is already taken",
        )
    db.refresh(user)
    token = create_access_token(user.id, user.username)
    return TokenResponse(access_token=token)


@app.post("/auth/login", response_model=TokenResponse)
def login(req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    """Authenticate and return a JWT."""
    _enforce_rate_limit(
        f"auth:{_client_ip(request)}",
        _rate_limit("RATE_LIMIT_AUTH_PER_15MIN", 10), 15 * 60,
    )
    user = db.query(User).filter(User.username == req.username).first()
    if not user or not verify_password(req.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )
    token = create_access_token(user.id, user.username)
    return TokenResponse(access_token=token)


# ── History endpoint ──────────────────────────────────────────────────────────

@app.get("/me/history", response_model=List[ClaimHistoryItem])
def my_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_current_user),
):
    """Return the authenticated user's claim history, newest first (paginated)."""
    user_id = int(current_user["sub"])
    offset = (page - 1) * page_size
    records = (
        db.query(ClaimRecord)
        .filter(ClaimRecord.user_id == user_id)
        .order_by(ClaimRecord.created_at.desc())
        .offset(offset)
        .limit(page_size)
        .all()
    )
    return [
        ClaimHistoryItem(
            id=r.id,
            claim_text=r.claim_text,
            verdict=r.verdict,
            confidence=r.confidence,
            reasoning=r.reasoning,
            image_analyzed=r.image_analyzed,
            past_context_used=r.past_context_used,
            created_at=r.created_at.isoformat(),
            citations=[
                EvidenceCitation(
                    url=c.url,
                    title=c.title,
                    excerpt=c.excerpt,
                    credibility_score=c.credibility_score,
                    bias_label=c.bias_label,
                )
                for c in r.citations
            ],
        )
        for r in records
    ]


@app.get("/me/history/{claim_id}", response_model=ClaimHistoryItem)
def get_history_item(
    claim_id: int,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_current_user),
):
    """Return a single claim history record by ID for the authenticated user."""
    user_id = int(current_user["sub"])
    record = (
        db.query(ClaimRecord)
        .filter(ClaimRecord.id == claim_id, ClaimRecord.user_id == user_id)
        .first()
    )
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Claim record {claim_id} not found",
        )
    return ClaimHistoryItem(
        id=record.id,
        claim_text=record.claim_text,
        verdict=record.verdict,
        confidence=record.confidence,
        reasoning=record.reasoning,
        image_analyzed=record.image_analyzed,
        past_context_used=record.past_context_used,
        created_at=record.created_at.isoformat(),
        citations=[
            EvidenceCitation(
                url=c.url,
                title=c.title,
                excerpt=c.excerpt,
                credibility_score=c.credibility_score,
                bias_label=c.bias_label,
            )
            for c in record.citations
        ],
    )


# ── Health check ──────────────────────────────────────────────────────────────

@app.get("/")
def health_check():
    return {
        "status": "ok",
        "message": "TruthMesh API is running.",
        "version": "3.0.0",
    }


# ── Fact-check endpoint ───────────────────────────────────────────────────────

_MAX_CLAIM_CHARS = 5000
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


@app.post("/check_claim", response_model=FactCheckResponse)
def check_claim(
    request: Request,
    claim: str = Form(...),
    image: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user: Optional[dict] = Depends(get_current_user),
):
    """
    Fact-check a text claim, optionally accompanied by an image.

    Authentication is **optional** — anonymous requests are stored without
    a user_id and are not accessible via /me/history.
    """
    # Quota guard first: a rate-limited request never reaches the
    # Gemini/Serper pipeline.
    if current_user:
        _enforce_rate_limit(
            f"claim:user:{current_user['sub']}",
            _rate_limit("RATE_LIMIT_USER_PER_HOUR", 20), 3600,
        )
    else:
        _enforce_rate_limit(
            f"claim:ip:{_client_ip(request)}",
            _rate_limit("RATE_LIMIT_ANON_PER_HOUR", 5), 3600,
        )

    claim = claim.strip()
    if not claim:
        raise HTTPException(
            status_code=422,
            detail="Claim must not be empty.",
        )
    if len(claim) > _MAX_CLAIM_CHARS:
        raise HTTPException(
            status_code=413,
            detail=f"Claim too long. Maximum length is {_MAX_CLAIM_CHARS} characters.",
        )

    # ── Handle optional image ─────────────────────────────────────────────────
    image_base64: Optional[str] = None
    if image is not None and image.filename:
        # Read in chunks and stop at the limit, so an oversized upload is
        # never loaded into memory in full before being rejected.
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = image.file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_IMAGE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail="Image file too large. Maximum size is 5 MB.",
                )
            chunks.append(chunk)
        content = b"".join(chunks)

        # Validate actual MIME type from magic bytes, allow-listed formats only
        kind = filetype.guess(content)
        if kind is None or kind.mime not in _ALLOWED_IMAGE_MIMES:
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="Invalid image file. Use JPEG, PNG, WEBP or GIF.",
            )

        encoded = base64.b64encode(content).decode("utf-8")
        image_base64 = f"data:{kind.mime};base64,{encoded}"

    # ── Run the 2-call pipeline ───────────────────────────────────────────────
    try:
        raw: dict = get_agent().process_claim(
            claim=claim, image=image_base64, verbose=False,
            user_id=int(current_user["sub"]) if current_user else None,
        )
    except HTTPException:
        raise
    except Exception as exc:
        # Provider quota/availability failures are a 503 the client can retry;
        # anything else is logged server-side and reported generically so
        # internal error details never leak to the caller.
        log.exception("check_claim pipeline failed")
        if _is_quota_error(exc):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The verification service is temporarily unavailable "
                       "(provider quota or rate limit). Please try again shortly.",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The verification service failed to process this claim. "
                   "Please try again shortly.",
        ) from exc

    verdict: str = str(raw.get("label", "UNCERTAIN")).upper()
    if verdict not in ("SUPPORT", "REFUTE", "UNCERTAIN"):
        verdict = "UNCERTAIN"
    reasoning: str = raw.get("explanation", "")
    evidence_dict: dict = raw.get("evidence") or {}
    past_claims: list = raw.get("past_claims", [])

    citations = _extract_citations(evidence_dict)
    confidence = _compute_confidence(verdict, evidence_dict)

    # ── Persist to DB ─────────────────────────────────────────────────────────
    user_id = int(current_user["sub"]) if current_user else None
    _save_claim_to_db(
        db,
        user_id=user_id,
        claim=claim,
        verdict=verdict,
        confidence=confidence,
        reasoning=reasoning,
        image_analyzed=image_base64 is not None,
        past_context_used=bool(past_claims),
        citations=citations,
    )

    return FactCheckResponse(
        claim=claim,
        verdict=verdict,
        confidence=confidence,
        reasoning=reasoning,
        evidence_citations=citations,
        image_analyzed=image_base64 is not None,
        past_context_used=bool(past_claims),
    )
