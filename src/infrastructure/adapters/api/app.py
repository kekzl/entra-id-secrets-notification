"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI, HTTPException, Request, Security, status
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader

from .models import (
    CheckResponse,
    ErrorResponse,
    HealthResponse,
    ReportResponse,
    StatisticsResponse,
    ThresholdsResponse,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Coroutine

    from ....application.use_cases.check_expiring_credentials import CheckResult
    from ....domain.entities import ExpirationReport

logger = logging.getLogger(__name__)


def _report_to_response(report: ExpirationReport) -> ReportResponse:
    """Convert domain report to API response (no credential details)."""
    return ReportResponse(
        generated_at=report.generated_at,
        notification_level=report.notification_level.value,
        summary=report.get_summary(),
        statistics=StatisticsResponse(
            total_applications=report.affected_applications_count,
            total_credentials=report.total_count,
            expired_count=report.expired_count,
            critical_count=report.critical_count,
            warning_count=report.warning_count,
            healthy_count=report.healthy_count,
        ),
        thresholds=ThresholdsResponse(
            critical_days=report.thresholds.critical,
            warning_days=report.thresholds.warning,
            info_days=report.thresholds.info,
        ),
        requires_notification=report.requires_notification,
    )


class ApiState:
    """Shared state for API endpoints."""

    def __init__(
        self,
        check_func: Callable[[], Coroutine[None, None, CheckResult]],
        version: str = "1.1.0",
    ) -> None:
        """Initialize API state."""
        self.check_func = check_func
        self.version = version
        self.last_report: ExpirationReport | None = None
        self.last_check_at: datetime | None = None
        self.check_lock = asyncio.Lock()


def create_app(
    check_func: Callable[[], Coroutine[None, None, CheckResult]],
    api_key: str,
    version: str = "1.1.0",
) -> FastAPI:
    """
    Create FastAPI application.

    Args:
        check_func: Async function to execute credential check.
        api_key: Key that clients must send as X-API-Key (all routes except /health).
        version: Application version string.

    Returns:
        Configured FastAPI application.
    """
    if not api_key:
        msg = "api_key must not be empty"
        raise ValueError(msg)

    state = ApiState(check_func=check_func, version=version)
    key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

    async def require_api_key(key: str | None = Security(key_header)) -> None:
        if key is None or not secrets.compare_digest(key.encode(), api_key.encode()):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing API key",
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        """Application lifespan handler."""
        logger.info("API server starting...")
        yield
        logger.info("API server shutting down...")

    app = FastAPI(
        title="Entra ID Secrets Notification API",
        description="Monitor Entra ID application secrets and certificates for expiration. "
        "This API provides health checks, summary reports, and on-demand credential checks. "
        "**No credential details are exposed through this API.**",
        version=version,
        lifespan=lifespan,
        responses={
            500: {"model": ErrorResponse, "description": "Internal server error"},
        },
    )

    @app.get(
        "/health",
        response_model=HealthResponse,
        tags=["Health"],
        summary="Health check",
        description="Check if the service is healthy and running.",
    )
    async def health_check() -> HealthResponse:
        return HealthResponse(
            status="healthy",
            version=state.version,
            timestamp=datetime.now(UTC),
        )

    @app.get(
        "/api/v1/report",
        dependencies=[Depends(require_api_key)],
        response_model=ReportResponse,
        tags=["Reports"],
        summary="Get latest report",
        description="Get the latest credential expiration report summary. "
        "Does not include any credential details for security.",
        responses={
            401: {"model": ErrorResponse, "description": "Invalid or missing API key"},
            404: {"model": ErrorResponse, "description": "No report available"},
        },
    )
    async def get_report() -> ReportResponse:
        if state.last_report is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No report available. Trigger a check first using POST /api/v1/check",
            )
        return _report_to_response(state.last_report)

    @app.post(
        "/api/v1/check",
        dependencies=[Depends(require_api_key)],
        response_model=CheckResponse,
        tags=["Operations"],
        summary="Trigger credential check",
        description="Trigger an on-demand credential expiration check. "
        "This will scan all Entra ID applications and optionally send notifications.",
        responses={
            401: {"model": ErrorResponse, "description": "Invalid or missing API key"},
            409: {"model": ErrorResponse, "description": "A check is already running"},
            500: {"model": ErrorResponse, "description": "Check failed"},
        },
    )
    async def trigger_check() -> CheckResponse:
        if state.check_lock.locked():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A check is already running",
            )
        try:
            logger.info("API: Triggering credential check...")
            async with state.check_lock:
                result = await state.check_func()

            # Store the report for future queries
            state.last_report = result.report
            state.last_check_at = datetime.now(UTC)

            msg = (
                "Check completed successfully" if result.success else "Check completed with errors"
            )
            return CheckResponse(
                success=result.success,
                message=msg,
                report=_report_to_response(result.report),
                notifications_sent=result.notifications_sent,
                notifications_failed=result.notifications_failed,
                dry_run=result.dry_run,
            )

        except Exception as e:
            logger.exception("API: Credential check failed")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Credential check failed, see server log",
            ) from e

    @app.exception_handler(Exception)
    async def global_exception_handler(
        request: Request,  # noqa: ARG001
        exc: Exception,  # noqa: ARG001
    ) -> JSONResponse:
        """Handle uncaught exceptions."""
        logger.exception("Unhandled exception in API")
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error": "Internal server error", "detail": None},
        )

    return app
