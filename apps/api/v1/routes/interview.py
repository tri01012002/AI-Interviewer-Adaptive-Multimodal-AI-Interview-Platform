"""Interview API routes."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from apps.api.middleware.rate_limit import interview_answer_rate_limit
from evaluation.service import CriterionAssessmentStatus
from services.interview_service import (
    CampaignInterviewNotReadyError,
    InterviewConflictError,
    InterviewEvaluationError,
    InterviewForbiddenError,
    InterviewNotFoundError,
    InterviewProcessingError,
    InterviewService,
    InterviewUnavailableError,
)
from services.interview_views import interview_view_for_role
from services.report_service import ReportService
from services.support_access_audit import (
    DuplicateAuditRequest,
    MandatoryAuditUnavailable,
    audit_request_id,
    persist_required_audit,
)
from services.tenant_authorization import TenantContext, tenant_context
from utils import metrics

router = APIRouter()

service = InterviewService()
report_service = ReportService()


def _record_lifecycle_failure(operation: str, category: str) -> None:
    metrics.inc(
        "interview_lifecycle_failures_total",
        {"operation": operation, "category": category},
    )


class InterviewStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str = Field(..., min_length=1)
    position: str = Field(..., min_length=1)
    mode: str = "text"


class CampaignInterviewStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule_id: str = Field(..., min_length=1)
    mode: str = "text"


class InterviewAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str = Field(..., min_length=1)
    answer: str = Field(..., min_length=1, max_length=12000)


class InterviewAssessmentOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed_status: CriterionAssessmentStatus
    reason: str = Field(..., min_length=1, max_length=2000)


class InterviewEvaluationFinalizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=2000)


@router.post("/interview/start", tags=["Interview"])
async def start_interview(
    payload: InterviewStartRequest,
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    if context.role in {"org_admin", "platform_admin"}:
        raise HTTPException(status_code=404, detail="Candidate not found")
    try:
        state = service.start_interview(
            payload.candidate_id,
            payload.position,
            payload.mode,
            context.actor_user_id,
            context.role,
            context.organization_id,
        )
    except InterviewNotFoundError as exc:
        _record_lifecycle_failure("start", "not_found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Candidate not found") from exc
    return interview_view_for_role(state, context.role)


@router.post(
    "/interview/campaigns/{campaign_id}/applications/{application_id}/start",
    tags=["Interview"],
)
async def start_campaign_interview(
    campaign_id: str,
    application_id: str,
    payload: CampaignInterviewStartRequest,
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    try:
        state = service.start_campaign_interview(
            campaign_id=campaign_id,
            application_id=application_id,
            schedule_id=payload.schedule_id,
            mode=payload.mode,
            owner_user_id=context.actor_user_id,
            owner_role=context.role,
            organization_id=context.organization_id,
        )
    except CampaignInterviewNotReadyError as exc:
        _record_lifecycle_failure("start_campaign", "conflict")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except InterviewNotFoundError as exc:
        _record_lifecycle_failure("start_campaign", "not_found")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Application not found",
        ) from exc
    return interview_view_for_role(state, context.role)


@router.post(
    "/interview/{interview_id}/answer",
    tags=["Interview"],
    dependencies=[Depends(interview_answer_rate_limit)],
)
async def submit_answer(
    interview_id: str,
    payload: InterviewAnswerRequest,
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    try:
        state = service.submit_answer(
            interview_id,
            payload.answer,
            payload.turn_id,
            context.actor_user_id,
            context.role,
            context.organization_id,
        )
    except InterviewEvaluationError as exc:
        _record_lifecycle_failure("answer", "evaluation")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Answer evaluation is temporarily unavailable; retry with the same turn_id.",
        ) from exc
    except InterviewForbiddenError as exc:
        _record_lifecycle_failure("answer", "forbidden")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (InterviewConflictError, InterviewProcessingError) as exc:
        _record_lifecycle_failure("answer", "conflict")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InterviewUnavailableError as exc:
        _record_lifecycle_failure("answer", "unavailable")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except InterviewNotFoundError as exc:
        _record_lifecycle_failure("answer", "not_found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Interview not found") from exc
    return interview_view_for_role(state, context.role)


@router.get("/interview/{interview_id}", tags=["Interview"])
async def get_interview(
    interview_id: str,
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    state = service.get_interview(
        interview_id,
        context.actor_user_id,
        context.role,
        context.organization_id,
    )
    if state is None:
        _record_lifecycle_failure("get", "not_found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Interview not found")
    return interview_view_for_role(state, context.role)


@router.post(
    "/interview/{interview_id}/evaluation/assessments/{assessment_id}/override",
    tags=["Interview"],
)
async def override_interview_assessment(
    interview_id: str,
    assessment_id: str,
    payload: InterviewAssessmentOverrideRequest,
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    try:
        return service.override_criterion_assessment(
            interview_id=interview_id,
            assessment_id=assessment_id,
            reviewed_status=payload.reviewed_status.value,
            reason=payload.reason,
            user_id=context.actor_user_id,
            role=context.role,
            organization_id=context.organization_id,
        )
    except InterviewForbiddenError as exc:
        _record_lifecycle_failure("override", "forbidden")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InterviewConflictError as exc:
        _record_lifecycle_failure("override", "conflict")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InterviewNotFoundError as exc:
        _record_lifecycle_failure("override", "not_found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assessment not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post(
    "/interview/{interview_id}/evaluation/finalize",
    tags=["Interview"],
)
async def finalize_interview_evaluation(
    interview_id: str,
    payload: InterviewEvaluationFinalizeRequest,
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    try:
        return service.finalize_evaluation(
            interview_id=interview_id,
            reason=payload.reason,
            user_id=context.actor_user_id,
            role=context.role,
            organization_id=context.organization_id,
        )
    except InterviewForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InterviewConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InterviewNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Interview not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/interviews", tags=["Interview"])
async def list_interviews(
    context: TenantContext = Depends(tenant_context),
) -> list[dict[str, Any]]:
    return [
        interview_view_for_role(state, context.role)
        for state in service.list_interviews(
            context.actor_user_id, context.role, context.organization_id
        )
    ]


@router.post("/interview/{interview_id}/report", tags=["Interview"])
async def export_report(
    request: Request,
    interview_id: str,
    format: Literal["json", "txt"] = "json",
    context: TenantContext = Depends(tenant_context),
) -> dict[str, Any]:
    if not getattr(request.state, "mandatory_audit_request_id", None):
        try:
            request_id = audit_request_id(
                request,
                context.actor_user_id,
                context.organization_id,
            )
            persist_required_audit(
                request_id=request_id,
                actor_user_id=context.actor_user_id,
                organization_id=context.organization_id,
                requested_organization_id=context.organization_id,
                action="report_export_attempt",
                resource_type="interview",
                resource_id=interview_id,
                support_reason=context.support_reason,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Idempotency-Key") from exc
        except DuplicateAuditRequest as exc:
            raise HTTPException(
                status_code=409,
                detail="This protected request was already attempted",
            ) from exc
        except MandatoryAuditUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail="Required access audit is temporarily unavailable",
            ) from exc

    state = service.get_interview(
        interview_id,
        context.actor_user_id,
        context.role,
        context.organization_id,
    )
    if state is None:
        _record_lifecycle_failure("report", "not_found")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Interview not found")
    report = report_service.build_report(
        state.get("candidate_id", "unknown"),
        interview_id,
        organization_id=context.organization_id,
    )
    report_path = report_service.write_report(report, format)
    return {
        "interview_id": interview_id,
        "report_file": Path(report_path).name,
        "format": format,
        "report": report,
    }
