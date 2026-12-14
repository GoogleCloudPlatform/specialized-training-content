import asyncio
import json
import logging
import math
import os
import time
from collections import OrderedDict, deque
from typing import Optional

import vertexai
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from pydantic import BaseModel, Field
from vertexai import agent_engines

logger = logging.getLogger(__name__)

# Load environment variables from .env file if present
load_dotenv()

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
IAP_AUDIENCE = os.getenv("IAP_AUDIENCE", "").strip()
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
MAX_MESSAGE_LENGTH = int(os.getenv("MAX_MESSAGE_LENGTH", "4000"))
RATE_LIMIT_REQUESTS = int(os.getenv("RATE_LIMIT_REQUESTS", "20"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
MAX_TRACKED_SESSIONS = 10000
MAX_RATE_LIMIT_KEYS = 10000


def _parse_allowed_origins(raw: str) -> list[str]:
    """Parse ALLOWED_ORIGINS into an explicit origin list, rejecting wildcards."""
    origins = []
    for origin in raw.split(","):
        cleaned = origin.strip()
        if not cleaned:
            continue
        if cleaned == "*":
            logger.warning("Ignoring wildcard '*' in ALLOWED_ORIGINS; explicit origins are required.")
            continue
        origins.append(cleaned)
    return origins


ALLOWED_ORIGINS = _parse_allowed_origins(os.getenv("ALLOWED_ORIGINS", ""))

# Initialize FastAPI app
app = FastAPI(title="Agent Runtime Agent Proxy")

# Add CORS middleware with explicit allowed origins only (never '*' with credentials)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=bool(ALLOWED_ORIGINS),
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Attach baseline HTTP security headers and prevent caching of API responses."""
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "object-src 'none'; base-uri 'self'",
    )
    if request.url.path.startswith("/api/"):
        if response.headers.get("Content-Type", "").startswith("text/event-stream"):
            response.headers["Cache-Control"] = "no-cache, no-store"
        else:
            response.headers["Cache-Control"] = "no-store"
    return response


class SlidingWindowRateLimiter:
    """In-memory per-key sliding-window rate limiter.

    # TODO(security): For multi-instance Cloud Run deployments, enforce global
    # rate limits via Cloud Armor or Memorystore (Redis).
    """

    def __init__(self, max_requests: int, window_seconds: int, max_keys: int = MAX_RATE_LIMIT_KEYS):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def check(self, key: str, now: Optional[float] = None) -> None:
        current = time.monotonic() if now is None else now
        cutoff = current - self.window_seconds
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self.max_keys:
                self._buckets.popitem(last=False)
            bucket = deque()
            self._buckets[key] = bucket
        else:
            self._buckets.move_to_end(key)

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= self.max_requests:
            retry_after = max(1, math.ceil(bucket[0] + self.window_seconds - current))
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(current)


_rate_limiter = SlidingWindowRateLimiter(
    max_requests=RATE_LIMIT_REQUESTS,
    window_seconds=RATE_LIMIT_WINDOW_SECONDS,
)
_session_owners: OrderedDict[str, str] = OrderedDict()


def _record_session_owner(session_id: str, user_id: str) -> None:
    """Track verified session ownership in a bounded LRU map."""
    if session_id in _session_owners:
        _session_owners.move_to_end(session_id)
    elif len(_session_owners) >= MAX_TRACKED_SESSIONS:
        _session_owners.popitem(last=False)
    _session_owners[session_id] = user_id


def _enforce_rate_limits(request: Request, authenticated_user_id: str) -> None:
    """Apply rate limits per verified user and per client IP."""
    _rate_limiter.check(f"user:{authenticated_user_id}")
    client_host = request.client.host if getattr(request, "client", None) and request.client.host else "unknown"
    _rate_limiter.check(f"ip:{client_host}")


def verify_authenticated_user(request: Request) -> str:
    """Verify IAP JWT assertion or Google OAuth ID token and return verified sub claim."""
    iap_jwt = request.headers.get("X-Goog-IAP-JWT-Assertion", "").strip()
    if iap_jwt:
        if not IAP_AUDIENCE:
            raise HTTPException(status_code=401, detail="IAP authentication is not configured.")
        try:
            claims = id_token.verify_token(
                iap_jwt,
                google_requests.Request(),
                audience=IAP_AUDIENCE,
                certs_url=IAP_CERTS_URL,
            )
        except Exception as exc:
            logger.warning("IAP JWT verification failed: %s", type(exc).__name__)
            raise HTTPException(status_code=401, detail="Invalid IAP assertion.") from exc

        if claims.get("iss") != "https://cloud.google.com/iap":
            raise HTTPException(status_code=401, detail="Invalid IAP token issuer.")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise HTTPException(status_code=401, detail="IAP token missing subject.")
        return sub.strip()

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        bearer_token = auth_header[len("Bearer "):].strip()
        if not bearer_token or not GOOGLE_OAUTH_CLIENT_ID:
            raise HTTPException(status_code=401, detail="Bearer authentication is not configured.")
        try:
            claims = id_token.verify_oauth2_token(
                bearer_token,
                google_requests.Request(),
                audience=GOOGLE_OAUTH_CLIENT_ID,
            )
        except Exception as exc:
            logger.warning("Bearer ID token verification failed: %s", type(exc).__name__)
            raise HTTPException(status_code=401, detail="Invalid authentication token.") from exc

        if "email" in claims and claims.get("email_verified") is not True:
            raise HTTPException(status_code=401, detail="Authenticated account email is not verified.")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise HTTPException(status_code=401, detail="Token missing subject.")
        return sub.strip()

    raise HTTPException(status_code=401, detail="Authentication required.")

# Initialize Vertex AI SDK
GOOGLE_CLOUD_PROJECT = os.getenv("GOOGLE_CLOUD_PROJECT", "")
GOOGLE_CLOUD_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
GOOGLE_CLOUD_STAGING_BUCKET = os.getenv("GOOGLE_CLOUD_STAGING_BUCKET", "")
AGENT_RESOURCE_NAME = os.getenv("AGENT_RESOURCE_NAME", "")
if not GOOGLE_CLOUD_PROJECT:
    raise ValueError("GOOGLE_CLOUD_PROJECT environment variable is not set.")
if not GOOGLE_CLOUD_STAGING_BUCKET:
    raise ValueError("GOOGLE_CLOUD_STAGING_BUCKET environment variable is not set.")
if not AGENT_RESOURCE_NAME:
    raise ValueError("AGENT_RESOURCE_NAME environment variable is not set.")
                     
vertexai.init(
    project=GOOGLE_CLOUD_PROJECT,
    location=GOOGLE_CLOUD_LOCATION,
    staging_bucket=GOOGLE_CLOUD_STAGING_BUCKET
)

# Get the remote agent
remote_agent = agent_engines.get(resource_name=AGENT_RESOURCE_NAME)


# Request/Response models
class CreateSessionRequest(BaseModel):
    pass


class CreateSessionResponse(BaseModel):
    session_id: str
    user_id: str


class QueryRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    message: str = Field(..., min_length=1, max_length=MAX_MESSAGE_LENGTH)


# API Endpoints
@app.post("/api/sessions", response_model=CreateSessionResponse)
async def create_session(
    http_request: Request,
    request: Optional[CreateSessionRequest] = None,
    authenticated_user_id: str = Depends(verify_authenticated_user),
):
    """Create a new agent session for the verified authenticated user."""
    _enforce_rate_limits(http_request, authenticated_user_id)
    try:
        session = await remote_agent.async_create_session(user_id=authenticated_user_id)
        _record_session_owner(session["id"], authenticated_user_id)
        return CreateSessionResponse(
            session_id=session["id"],
            user_id=authenticated_user_id,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to create session for user %s", authenticated_user_id)
        raise HTTPException(status_code=500, detail="Failed to create session.")


@app.post("/api/query")
async def query_agent(
    http_request: Request,
    request: QueryRequest,
    authenticated_user_id: str = Depends(verify_authenticated_user),
):
    """Send a query to the agent and stream the response."""
    _enforce_rate_limits(http_request, authenticated_user_id)

    owner = _session_owners.get(request.session_id)
    if owner is not None and owner != authenticated_user_id:
        raise HTTPException(status_code=403, detail="Access denied to session.")

    async def event_generator():
        try:
            event_count = 0
            async for event in remote_agent.async_stream_query(
                user_id=authenticated_user_id,
                session_id=request.session_id,
                message=request.message,
            ):
                event_count += 1
                logger.debug("Event #%d received: %s", event_count, type(event).__name__)

                # Unpack event data
                event_type = type(event).__name__

                # Extract relevant data based on event type
                event_data = {"type": event_type}

                # Handle dict events
                if isinstance(event, dict):
                    event_data.update(event)
                # Handle object events with attributes
                elif hasattr(event, '__dict__'):
                    # Get all non-private attributes
                    attrs = {k: v for k, v in event.__dict__.items() if not k.startswith('_')}
                    event_data.update(attrs)
                # Extract text content if available
                if hasattr(event, 'text'):
                    event_data['text'] = event.text
                elif hasattr(event, 'content'):
                    event_data['content'] = event.content

                yield f"data: {json.dumps(event_data, default=str)}\n\n"

            yield f"data: {json.dumps({'is_final': True})}\n\n"
            logger.debug("Total events received: %d", event_count)
        except Exception:
            logger.exception("Error while streaming query for user %s", authenticated_user_id)
            error_data = {
                "type": "error",
                "message": "An error occurred while processing the request.",
            }
            yield f"data: {json.dumps(error_data)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
        },
    )


@app.get("/api/health")
async def health_check():
    """Health check endpoint for Cloud Run."""
    return {"status": "healthy", "service": "cloudrun-proxy"}


# Serve the index.html at root
@app.get("/")
async def read_root():
    """Serve the main index.html file."""
    return FileResponse("dist/index.html")


# Mount static files when built frontend assets are present
if os.path.isdir("dist"):
    app.mount("/", StaticFiles(directory="dist", html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run(app, host="0.0.0.0", port=port)
