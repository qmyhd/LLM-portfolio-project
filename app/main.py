"""
FastAPI application for LLM Portfolio Journal.

Provides REST API endpoints for:
- Portfolio summary and positions
- Order history with notification status
- Stock profiles, ideas, and OHLCV data
- Symbol search and watchlist management
- SnapTrade webhook handling
- AI-powered stock chat analysis

Security:
- API key authentication on all endpoints except /health and webhooks
- CORS restricted to allowed frontend origins
- Bind to 127.0.0.1 (Nginx handles public traffic with SSL)
"""

# Bootstrap AWS secrets FIRST, before any other src imports
from src.env_bootstrap import bootstrap_env

bootstrap_env()

import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timezone

from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.auth import assert_auth_configured, is_development, require_api_key
from app import warm
from app.access import enforce_access
from app.auth import auth_validation_error_handler
from app.auth import router as auth_router
from app.compression import LEVEL, MINIMUM_SIZE, JsonGZipMiddleware
from app.routes import (
    activities,
    chat,
    connections,
    credibility,
    ideas,
    orders,
    people,
    portfolio,
    profiles,
    search,
    sentiment,
    stocks,
    trade_review,
    trade_story,
    trades,
    users,
    videos,
    vitals,
    watchlist,
    webhook,
)
from app.routes import (
    analysis as analysis_routes,
)
from app.routes import (
    openbb as openbb_routes,
)

# Conditionally import debug routes
_debug_enabled = os.getenv("DEBUG_ENDPOINTS") == "1"
if _debug_enabled:
    from app.routes import debug as debug_routes

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown lifecycle."""
    logger.info("Starting LLM Portfolio Journal API...")
    # Fail closed: stop here if auth is on but API_SECRET_KEY is missing.
    assert_auth_configured()

    # Startup: verify database connection
    try:
        from src.db import healthcheck

        if healthcheck():
            logger.info("Database connection verified")
        else:
            logger.warning("Database health check failed")
    except Exception as e:
        logger.error(f"Database initialization error: {e}")

    # Check yfinance availability (non-blocking)
    try:
        from src.market_data_service import is_available as yf_available

        if yf_available():
            logger.info("yfinance market data service available")
        else:
            logger.warning("yfinance not available — supplementary market data disabled")
    except Exception:
        logger.warning("yfinance module not loaded")

    # Check OpenBB availability (non-blocking)
    try:
        from src.openbb_service import is_available as obb_available

        if obb_available():
            logger.info("OpenBB Platform SDK available (FMP + SEC providers)")
        else:
            logger.warning("OpenBB not available — fundamental data disabled")
    except Exception:
        logger.warning("OpenBB module not loaded")

    warm.start()  # in the background: the server is up meanwhile

    yield

    # Shutdown
    logger.info("Shutting down LLM Portfolio Journal API...")


# Interactive API docs are served only when ENVIRONMENT=development is set
# explicitly. On the live server they are off in the app itself, and nginx
# (nginx/snippets/api_hardening.conf) also returns 404 for them.
_docs_enabled = is_development()

# Create FastAPI app
app = FastAPI(
    title="LLM Portfolio Journal API",
    description="REST API for portfolio analytics, trading ideas, and market data",
    version="1.0.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
    lifespan=lifespan,
)

# CORS configuration - allow frontend origins.
# NOTE: the app's browser traffic goes through Next.js server-side proxies, so
# CORS is mostly belt-and-suspenders. The regex allows this project's Vercel
# preview deployments, which are always of the form
#   llm-portfolio-frontend-<hash>-qmyhds-projects.vercel.app
# The trailing `-qmyhds-projects` is the team slug — only this Vercel team can
# produce it, so an attacker cannot register a matching *.vercel.app host.
# We deliberately DO NOT use a bare `...vercel.app` regex: combined with
# allow_credentials=True that would trust any attacker-registered project on
# the shared vercel.app domain.
ALLOWED_ORIGINS = [
    "http://localhost:3000",  # Local Next.js dev
    "http://127.0.0.1:3000",
    "https://llm-portfolio-frontend.vercel.app",  # Production Vercel
    "https://llmportfolio.app",  # Custom domain
    "https://www.llmportfolio.app",
]
ALLOWED_ORIGIN_REGEX = (
    r"https://llm-portfolio-frontend-[a-z0-9-]+-qmyhds-projects\.vercel\.app"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)
app.add_middleware(JsonGZipMiddleware, minimum_size=MINIMUM_SIZE, compresslevel=LEVEL)


# Include routers with API key authentication
# Protected routes - require API key
app.include_router(
    portfolio.router,
    prefix="/portfolio",
    tags=["Portfolio"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    orders.router,
    prefix="/orders",
    tags=["Orders"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    trade_story.router,
    prefix="/stocks",
    tags=["Trade Story"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    vitals.router,
    prefix="/stocks",
    tags=["Vitals"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    trade_review.router,
    tags=["Trade Review"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
# trade_story is mounted before stocks so /stocks/{ticker}/story is matched first
app.include_router(
    stocks.router,
    prefix="/stocks",
    tags=["Stocks"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    analysis_routes.router,
    tags=["Analysis"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    search.router,
    prefix="/search",
    tags=["Search"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    watchlist.router,
    prefix="/watchlist",
    tags=["Watchlist"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    chat.router,
    prefix="/stocks",
    tags=["Chat"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    activities.router,
    prefix="/activities",
    tags=["Activities"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)

app.include_router(
    sentiment.router,
    prefix="/sentiment",
    tags=["Sentiment"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    openbb_routes.router,
    prefix="/stocks",
    tags=["OpenBB Insights"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    ideas.router,
    prefix="/ideas",
    tags=["Ideas"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    connections.router,
    prefix="/connections",
    tags=["Connections"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    trades.router,
    tags=["Trades"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    profiles.router,
    tags=["Profiles"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    people.router,
    tags=["People"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    credibility.router,
    tags=["Credibility"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    videos.router,
    tags=["Video Research"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
app.include_router(
    users.router,
    prefix="/users",
    tags=["Users"],
    dependencies=[Depends(require_api_key), Depends(enforce_access)],
)
# Auth tracking — called server-side by the Next.js frontend during sign-in,
# so it carries the same API key as every other route. Not a public endpoint.
app.include_router(
    auth_router,
    prefix="/auth",
    tags=["Auth"],
    dependencies=[Depends(require_api_key)],
)

# Webhook routes - protected by signature verification, NOT API key
app.include_router(webhook.router, prefix="/webhook", tags=["Webhooks"])

# Debug routes -- disabled by default, require DEBUG_ENDPOINTS=1
if _debug_enabled:
    app.include_router(
        debug_routes.router,
        prefix="/debug",
        tags=["Debug"],
        dependencies=[Depends(require_api_key), Depends(enforce_access)],
    )
    logger.warning("Debug endpoints are ENABLED -- disable in production")


@app.get("/", include_in_schema=False)
async def root():
    """Root endpoint. Points at the docs only where they are enabled."""
    body = {"message": "LLM Portfolio Journal API"}
    if _docs_enabled:
        body["docs"] = "/docs"
    return body


@app.get("/health", tags=["Health"])
async def health_check():
    """
    Health check endpoint for monitoring and load balancers.

    Returns:
        status: "healthy" or "degraded"
        timestamp: Current UTC timestamp
        database: Database connection status
        version: API version
    """
    db_healthy = False
    try:
        from src.db import healthcheck

        db_healthy = await run_in_threadpool(healthcheck)
    except Exception as e:
        logger.warning(f"Health check database error: {e}")

    status = "healthy" if db_healthy else "degraded"

    return {
        "status": status,
        "timestamp": datetime.now(UTC).isoformat(),
        "database": "connected" if db_healthy else "disconnected",
        "version": "1.0.0",
    }


# /auth/* validation errors must not echo request input (it may hold a password).
app.add_exception_handler(RequestValidationError, auth_validation_error_handler)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Global exception handler for unhandled errors."""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "error": "Internal server error",
            "message": str(exc) if app.debug else "An unexpected error occurred",
            "status": 500,
        },
    )


if __name__ == "__main__":
    import uvicorn

    # Bind to 127.0.0.1 - Nginx handles public traffic with SSL
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
