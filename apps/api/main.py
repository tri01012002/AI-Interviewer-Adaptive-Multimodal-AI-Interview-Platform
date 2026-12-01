"""
AI Interviewer - Main FastAPI Application
"""

import hmac
import time
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.requests import Request

from apps.api.middleware.request_context import REQUEST_ID_HEADER, RequestContextMiddleware
from config import settings
from config.production import validate_production_configuration
from infrastructure.redis_store import RedisClient
from services.database import engine, init_db
from services.support_access_audit import audit_platform_support_access
from services.user_store import UserStore
from utils import get_logger, metrics, setup_logging

# Initialize logging
setup_logging()
logger = get_logger(__name__)


def ensure_dev_admin_bootstrap() -> None:
    """Create the expected local dev/test admin if bootstrapping is enabled."""
    if settings.ENVIRONMENT not in {"development", "test"} or not settings.ENABLE_DEV_ADMIN_BOOTSTRAP:
        return
    if not settings.BOOTSTRAP_ADMIN_EMAIL or not settings.BOOTSTRAP_ADMIN_PASSWORD:
        raise RuntimeError("Development admin bootstrap requires explicit credentials")
    UserStore.ensure_default_admin(settings.BOOTSTRAP_ADMIN_EMAIL, settings.BOOTSTRAP_ADMIN_PASSWORD)


def validate_production_security() -> None:
    validate_production_configuration(settings)
    if settings.ENVIRONMENT == "production" and settings.API_WORKERS != 1:
        raise RuntimeError(
            "Production supports one API worker per container; scale with API replicas"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan context manager"""

    # Startup
    validate_production_security()
    if settings.ENVIRONMENT in {"development", "test"}:
        init_db()
        ensure_dev_admin_bootstrap()
    logger.info(
        "Starting AI Interviewer",
        extra={
            "environment": settings.ENVIRONMENT,
            "version": settings.APP_VERSION,
        },
    )
    app.state.redis_client = RedisClient(
        settings.REDIS_URL,
        namespace="ai",
        socket_timeout=settings.REDIS_TIMEOUT_SECONDS,
    )

    yield

    # Shutdown
    if hasattr(app.state, "redis_client"):
        app.state.redis_client.close()
    logger.info("Shutting down AI Interviewer")


# Create FastAPI app
app = FastAPI(
    title=settings.APP_NAME,
    description="Adaptive Multimodal AI Interview Platform",
    version=settings.APP_VERSION,
    lifespan=lifespan,
    debug=settings.DEBUG,
)

from apps.api.v1.routes.recruitment_campaigns import router as recruitment_campaigns_router
from apps.api.v1.routes.rag_documents import router as rag_documents_router

app.include_router(recruitment_campaigns_router, prefix="/api/v1")
app.include_router(rag_documents_router, prefix="/api/v1")

# ==========================================
# Middleware
# ==========================================

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=settings.CORS_ALLOW_METHODS,
    allow_headers=settings.CORS_ALLOW_HEADERS,
    expose_headers=[REQUEST_ID_HEADER, "Retry-After"],
)

# Gzip compression
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def platform_support_audit_middleware(request: Request, call_next):
    return await audit_platform_support_access(request, call_next)


# Request correlation IDs. Added last so it is the outermost user middleware:
# CORS, gzip, the support-access audit and every route log with request_id.
app.add_middleware(RequestContextMiddleware)

# ==========================================
# Exception Handlers
# ==========================================


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    """Handle validation errors"""
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "detail": exc.errors(),
            "status_code": 422,
        },
    )


# ==========================================
# Health Check Endpoints
# ==========================================


@app.get("/health", tags=["Health"])
async def health_check():
    """Health check endpoint"""
    return {
        "status": "ok",
        "timestamp": datetime.utcnow().isoformat(),
        "version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
    }


@app.get("/health/live", tags=["Health"])
async def health_live():
    """Liveness probe: process level health only."""
    return {"alive": True, "service": settings.APP_NAME}


@app.get("/health/ready", tags=["Health"])
async def health_ready():
    """Readiness probe for required runtime dependencies."""
    ready = True
    checks: dict[str, bool | str] = {"database": True, "redis": True}
    database_started = time.perf_counter()
    try:
        from sqlalchemy import text

        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        ready = False
        checks["database"] = False
        logger.warning(
            "Database readiness check failed",
            extra={"failure_type": type(exc).__name__},
        )
    _record_dependency("database", bool(checks["database"]), database_started)

    redis_started = time.perf_counter()
    try:
        app.state.redis_client.ping()
    except Exception as exc:
        ready = False
        checks["redis"] = False
        logger.warning(
            "Redis readiness check failed",
            extra={"failure_type": type(exc).__name__},
        )
    _record_dependency("redis", bool(checks["redis"]), redis_started)

    return JSONResponse(
        status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"ready": ready, "checks": checks},
    )


@app.get("/health/worker/ready", tags=["Health"])
async def health_worker_ready():
    """Readiness probe for the separate campaign worker process."""
    started = time.perf_counter()
    try:
        from services.recruitment_campaign_worker import worker_status

        ready = bool(worker_status()["ready"])
    except Exception as exc:
        ready = False
        logger.warning(
            "Campaign worker readiness check failed",
            extra={"failure_type": type(exc).__name__},
        )
    _record_dependency("campaign_worker", ready, started)
    return JSONResponse(
        status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"ready": ready, "checks": {"campaign_worker": ready}},
    )


def _record_dependency(dependency: str, up: bool, started: float) -> None:
    labels = {"dependency": dependency}
    metrics.set_gauge("dependency_up", 1.0 if up else 0.0, labels)
    metrics.observe("dependency_check_duration_seconds", time.perf_counter() - started, labels)


@app.get("/metrics", include_in_schema=False)
async def metrics_endpoint(request: Request):
    """Prometheus text exposition of the dedicated application registry.

    * 404 when metrics are disabled or ``prometheus_client`` is unavailable;
    * if ``METRICS_BEARER_TOKEN`` is set, requires ``Authorization: Bearer <token>``
      (constant-time comparison) and answers 401 otherwise;
    * in production without a configured token the endpoint answers 404, so
      metrics are never exposed unauthenticated there.
    """
    if not metrics.metrics_enabled():
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Not Found"})
    expected = settings.METRICS_BEARER_TOKEN.get_secret_value() if settings.METRICS_BEARER_TOKEN else ""
    if not expected:
        if settings.ENVIRONMENT == "production":
            return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": "Not Found"})
    else:
        header = request.headers.get("authorization", "")
        scheme, _, provided = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            provided.strip().encode("utf-8"), expected.encode("utf-8")
        ):
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Not authenticated"},
                headers={"WWW-Authenticate": "Bearer"},
            )
    return Response(content=metrics.render_latest(), media_type=metrics.CONTENT_TYPE_LATEST)


@app.get("/readiness", tags=["Health"])
async def readiness_check():
    """Backward-compatible readiness alias."""
    return await health_ready()


@app.get("/liveness", tags=["Health"])
async def liveness_check():
    """Backward-compatible liveness alias."""
    return await health_live()


# ==========================================
# API Routes (to be implemented)
# ==========================================

from apps.api.v1.routes.account_linking import router as account_linking_router
from apps.api.v1.routes.auth import router as auth_router
from apps.api.v1.routes.candidate import router as candidate_router
from apps.api.v1.routes.interview import router as interview_router
from apps.api.v1.routes.organizations import router as organizations_router
from apps.api.websocket.interview import router as websocket_router

app.include_router(auth_router, prefix=settings.API_PREFIX)
app.include_router(account_linking_router, prefix=settings.API_PREFIX)
app.include_router(candidate_router, prefix=settings.API_PREFIX)
app.include_router(interview_router, prefix=settings.API_PREFIX)
app.include_router(organizations_router, prefix=settings.API_PREFIX)
app.include_router(websocket_router)

app.mount("/web", StaticFiles(directory="apps/web/src"), name="web")

# ==========================================
# WebSocket Routes (to be implemented)
# ==========================================

# TODO: Implement WebSocket endpoints for real-time interviews


# ==========================================
# Startup/Shutdown Events
# ==========================================


@app.on_event("startup")
async def startup_event():
    """Application startup event"""
    logger.info("Application startup complete")


@app.on_event("shutdown")
async def shutdown_event():
    """Application shutdown event"""
    logger.info("Application shutdown complete")


# ==========================================
# Root Endpoints
# ==========================================


@app.get("/", tags=["Root"])
async def root():
    """Root endpoint"""
    return {
        "message": "Welcome to AI Interviewer",
        "docs": "/docs",
        "health": "/health",
        "version": settings.APP_VERSION,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=settings.DEBUG,
        log_level=settings.LOG_LEVEL.lower(),
    )
