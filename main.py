import logging
import os
import secrets
import ssl
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from checkmk import get_problems, validate_config

logging.basicConfig(level=logging.ERROR)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_config()
    # TLS verification is off by default: this dashboard targets internal
    # Checkmk instances that commonly use self-signed certificates.
    # CMK_TLS_VERIFY=true verifies against the OS trust store;
    # CMK_CA_BUNDLE verifies against that CA file instead.
    ca_bundle = os.getenv("CMK_CA_BUNDLE")
    tls_verify: bool | ssl.SSLContext = (
        ssl.create_default_context(cafile=ca_bundle)
        if ca_bundle
        else os.getenv("CMK_TLS_VERIFY", "").lower() == "true"
    )
    async with httpx2.AsyncClient(verify=tls_verify, timeout=10) as client:
        app.state.http_client = client
        yield


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

STATIC_DIR = Path(__file__).parent / "static"

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# --- Basic auth (optional) ---
# Only active when both DASHBOARD_USER and DASHBOARD_PASSWORD are set in .env.

_AUTH_USER     = os.getenv("DASHBOARD_USER", "")
_AUTH_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
_auth_enabled  = bool(_AUTH_USER and _AUTH_PASSWORD)

_security = HTTPBasic(auto_error=False)

def _require_auth(credentials: HTTPBasicCredentials | None = Depends(_security)):
    if not _auth_enabled:
        return
    # `&` (not `and`) so both comparisons always run — avoids leaking, via timing,
    # whether the username alone matched.
    ok = credentials is not None and (
        secrets.compare_digest(credentials.username.encode(), _AUTH_USER.encode())
        & secrets.compare_digest(credentials.password.encode(), _AUTH_PASSWORD.encode())
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            headers={"WWW-Authenticate": 'Basic realm="Monitoring Dashboard"'},
        )


# --- Routes ---

@app.get("/")
async def root(_: None = Depends(_require_auth)):
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/config")
async def config(_: None = Depends(_require_auth)):
    """Returns non-sensitive config to the frontend."""
    logo_file = os.getenv("DASHBOARD_LOGO", "")
    return {
        "title":         os.getenv("DASHBOARD_TITLE", "Monitoring Dashboard"),
        "site":          os.getenv("CMK_SITE", ""),
        "support_email": os.getenv("SUPPORT_EMAIL", ""),
        "support_phone": os.getenv("SUPPORT_PHONE", ""),
        "logo":          f"/static/{logo_file}" if logo_file else "",
    }


@app.get("/api/problems")
async def problems(request: Request, _: None = Depends(_require_auth)):
    """
    Fetches non-OK services via the Checkmk REST API.

    Security note: this endpoint does not forward any user input to Checkmk.
    All parameters are hardcoded in checkmk.py.
    The app makes read-only GET requests to Checkmk only.
    """
    try:
        data = await get_problems(request.app.state.http_client)
        return data
    except Exception as e:
        logger.exception("Failed to fetch problems from Checkmk: %s", e)
        raise HTTPException(status_code=500, detail="Could not connect to Checkmk.")
