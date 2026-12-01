"""Durable, registered, tenant-scoped campaign readiness workflows."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from config import settings
from services.database import (
    AccessAuditRecord,
    RecruitmentCampaignApprovalRecord,
    RecruitmentCampaignExecutionRecord,
    RecruitmentCampaignExecutionStepRecord,
    RecruitmentCampaignRecord,
    SessionLocal,
)
from services.lease_renewal import LeaseRenewal
from services.recruitment_campaign_service import RecruitmentCampaignService
from services.tenant_authorization import TenantContext
from utils.logger import bind_log_context

logger = logging.getLogger(__name__)

READINESS_WORKFLOW = "campaign_readiness"
READINESS_WORKFLOW_VERSION = 1
MAX_INPUT_BYTES = 4096
MAX_OUTPUT_BYTES = 4096
MAX_MANUAL_ATTEMPTS = 12


class WorkflowStepResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_key: str
    step_order: int
    dependencies: list[str]
    status: str
    attempt_count: int
    input_metadata: dict[str, Any]
    output: dict[str, Any] | None
    output_source: str | None
    failure_code: str | None
    failure_message: str | None
    started_at: datetime | None
    completed_at: datetime | None


class RecruitmentWorkflowResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    campaign_id: str
    organization_id: str
    workflow_type: str
    workflow_version: int
    requested_by_user_id: str
    status: str
    attempt_count: int
    max_attempts: int
    approval_reference: dict[str, Any]
    correlation_id: str
    failure_code: str | None
    failure_message: str | None
    available_at: datetime | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None
    steps: list[WorkflowStepResponse]


class RecruitmentWorkflowHistoryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RecruitmentWorkflowResponse]
    limit: int
    offset: int
    total: int


class WorkflowDefinitionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class WorkflowRetryableError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


WorkflowHandler = Callable[[dict[str, Any], dict[str, dict[str, Any]]], dict[str, Any]]
# Handlers run outside DB transactions and may rerun after a crash; side effects
# must use a stable idempotency key.


@dataclass(frozen=True)
class WorkflowStepDefinition:
    key: str
    order: int
    dependencies: tuple[str, ...]
    handler: WorkflowHandler


def _campaign_digest(campaign: dict[str, Any]) -> str:
    config = {
        "director_hiring_brief": campaign["director_hiring_brief"],
        "structured_requirements_json": campaign["structured_requirements_json"],
        "job_description": campaign["job_description"],
        "competency_rubric_json": campaign["competency_rubric_json"],
        "application_form_schema_json": campaign["application_form_schema_json"],
        "objective_json": campaign["objective_json"],
        "objective_version": campaign["objective_version"],
        "plan_version": campaign["plan_version"],
    }
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_campaign(
    campaign: dict[str, Any], _: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    if not campaign["id"] or not campaign["organization_id"]:
        raise WorkflowDefinitionError(
            "campaign_missing", "The campaign is unavailable for workflow execution."
        )
    current = (
        campaign["approval_state"] == "approved"
        and campaign["approved_objective_version"] == campaign["objective_version"]
        and campaign["approved_plan_version"] == campaign["plan_version"]
    )
    if not current:
        raise WorkflowDefinitionError(
            "approval_not_current",
            "The campaign no longer has current approval for this workflow.",
        )
    return {
        "campaign_id": campaign["id"],
        "organization_id": campaign["organization_id"],
        "objective_version": campaign["approved_objective_version"],
        "plan_version": campaign["approved_plan_version"],
    }


def _validate_configuration(
    campaign: dict[str, Any], _: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    try:
        requirements = json.loads(campaign["structured_requirements_json"] or "{}")
        rubric = json.loads(campaign["competency_rubric_json"] or "[]")
        form_schema = json.loads(campaign["application_form_schema_json"] or "{}")
        objective = json.loads(campaign["objective_json"] or "{}")
    except (json.JSONDecodeError, TypeError) as exc:
        raise WorkflowDefinitionError(
            "invalid_campaign_configuration",
            "The approved campaign configuration contains invalid structured data.",
        ) from exc

    if (
        not isinstance(requirements, dict)
        or not isinstance(rubric, list)
        or not isinstance(form_schema, dict)
        or not isinstance(objective, dict)
        or not isinstance(campaign["director_hiring_brief"], str)
        or not campaign["director_hiring_brief"].strip()
        or (
            campaign["job_description"] is not None
            and not isinstance(campaign["job_description"], str)
        )
    ):
        raise WorkflowDefinitionError(
            "invalid_campaign_configuration",
            "The approved campaign configuration has an invalid structure.",
        )

    try:
        objective_complete = RecruitmentCampaignService._objective_complete(
            _campaign_record_view(campaign)
        )
    except (ValueError, TypeError) as exc:
        raise WorkflowDefinitionError(
            "invalid_campaign_objective",
            "The approved campaign objective is invalid.",
        ) from exc
    if not objective_complete:
        raise WorkflowDefinitionError(
            "incomplete_campaign_objective",
            "The approved campaign objective is incomplete.",
        )
    return {
        "requirements_valid": True,
        "rubric_count": len(rubric),
        "application_form_fields": len(form_schema.get("properties", {}))
        if isinstance(form_schema.get("properties", {}), dict)
        else 0,
    }


def _campaign_record_view(campaign: dict[str, Any]) -> RecruitmentCampaignRecord:
    return RecruitmentCampaignRecord(
        id=campaign["id"],
        organization_id=campaign["organization_id"],
        owner_user_id=campaign["owner_user_id"],
        director_hiring_brief=campaign["director_hiring_brief"],
        structured_requirements_json=campaign["structured_requirements_json"],
        job_description=campaign["job_description"],
        competency_rubric_json=campaign["competency_rubric_json"],
        application_form_schema_json=campaign["application_form_schema_json"],
        objective_json=campaign["objective_json"],
    )


def _prepare_snapshot(
    campaign: dict[str, Any], outputs: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    approved_versions = outputs["validate_campaign"]
    return {
        "campaign_id": campaign["id"],
        "objective_version": approved_versions["objective_version"],
        "plan_version": approved_versions["plan_version"],
        "configuration_sha256": _campaign_digest(campaign),
    }


def _verify_downstream_readiness(
    campaign: dict[str, Any], outputs: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    snapshot = outputs["prepare_execution_snapshot"]
    if (
        snapshot["configuration_sha256"] != _campaign_digest(campaign)
        or snapshot["objective_version"] != campaign["objective_version"]
        or snapshot["plan_version"] != campaign["plan_version"]
    ):
        raise WorkflowDefinitionError(
            "campaign_changed_during_workflow",
            "The approved campaign changed while its readiness workflow was running.",
        )
    return {
        "ready": True,
        "external_provider_calls_required": False,
    }


def _complete_workflow(
    _: dict[str, Any], outputs: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    if not outputs.get("verify_downstream_readiness", {}).get("ready"):
        raise WorkflowDefinitionError(
            "downstream_not_ready",
            "Campaign readiness prerequisites were not satisfied.",
        )
    return {"outcome": "ready"}


WORKFLOW_DEFINITIONS: dict[str, tuple[WorkflowStepDefinition, ...]] = {}


def register_workflow(
    workflow_type: str, steps: tuple[WorkflowStepDefinition, ...]
) -> None:
    if workflow_type in WORKFLOW_DEFINITIONS:
        raise ValueError(f"Workflow {workflow_type!r} is already registered.")
    if not steps or len({step.key for step in steps}) != len(steps):
        raise ValueError("A workflow must have uniquely keyed steps.")
    completed: set[str] = set()
    for expected_order, step in enumerate(steps, start=1):
        if step.order != expected_order or not set(step.dependencies) <= completed:
            raise ValueError("Workflow steps must be ordered after their dependencies.")
        completed.add(step.key)
    WORKFLOW_DEFINITIONS[workflow_type] = steps


register_workflow(
    READINESS_WORKFLOW,
    (
        WorkflowStepDefinition("validate_campaign", 1, (), _validate_campaign),
        WorkflowStepDefinition(
            "validate_configuration",
            2,
            ("validate_campaign",),
            _validate_configuration,
        ),
        WorkflowStepDefinition(
            "prepare_execution_snapshot",
            3,
            ("validate_configuration",),
            _prepare_snapshot,
        ),
        WorkflowStepDefinition(
            "verify_downstream_readiness",
            4,
            ("prepare_execution_snapshot",),
            _verify_downstream_readiness,
        ),
        WorkflowStepDefinition(
            "complete_workflow",
            5,
            ("verify_downstream_readiness",),
            _complete_workflow,
        ),
    ),
)


_ALLOWED_TRANSITIONS = {
    "pending": {"running", "paused", "cancelled", "failed"},
    "running": {
        "running",
        "paused",
        "retryable_failure",
        "completed",
        "failed",
        "cancelled",
    },
    "paused": {"pending", "cancelled", "failed"},
    "retryable_failure": {
        "running",
        "pending",
        "paused",
        "failed",
        "cancelled",
    },
    "failed": {"pending", "cancelled"},
    "completed": set(),
    "cancelled": set(),
}


class RegisteredCampaignWorkflowMixin:
    @staticmethod
    def _workflow_require_role(context: TenantContext) -> None:
        if context.role not in {"recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Campaign workflow access denied",
            )

    @staticmethod
    def _workflow_audit(
        session: Session,
        run: RecruitmentCampaignExecutionRecord,
        context: TenantContext,
        action: str,
    ) -> None:
        session.add(
            AccessAuditRecord(
                actor_user_id=None if context.is_automated else context.actor_user_id,
                organization_id=run.organization_id,
                requested_organization_id=context.organization_id,
                action=action,
                resource_type="recruitment_campaign_workflow",
                resource_id=run.id,
                outcome="allowed",
                support_reason=context.support_reason,
            )
        )

    @staticmethod
    def _workflow_transition(
        run: RecruitmentCampaignExecutionRecord,
        new_status: str,
    ) -> bool:
        if run.status == new_status:
            return False
        if new_status not in _ALLOWED_TRANSITIONS.get(run.status, set()):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Workflow cannot transition from {run.status} to {new_status}.",
            )
        run.status = new_status
        return True

    @staticmethod
    def _workflow_safe_correlation_id(value: str | None) -> str:
        if value and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
            return value
        return str(uuid4())

    @classmethod
    def start_registered_workflow(
        cls,
        campaign_id: str,
        context: TenantContext,
        *,
        correlation_id: str | None = None,
    ) -> RecruitmentWorkflowResponse:
        cls._workflow_require_role(context)
        try:
            return cls._workflow_start_transaction(
                campaign_id, context, correlation_id=correlation_id
            )
        except IntegrityError:
            with SessionLocal() as session:
                campaign = RecruitmentCampaignService._load_campaign(
                    session,
                    campaign_id,
                    organization_id=context.organization_id,
                )
                if campaign is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Campaign not found",
                    ) from None
                RecruitmentCampaignService._assert_authorized(campaign, context)
                if not RecruitmentCampaignService.approval_is_current(campaign):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="A complete, current campaign approval is required.",
                    ) from None
                idempotency_key = (
                    f"{READINESS_WORKFLOW}:v{READINESS_WORKFLOW_VERSION}:"
                    f"{campaign.id}:{campaign.approved_objective_version}:"
                    f"{campaign.approved_plan_version}"
                )
                existing = session.execute(
                    select(RecruitmentCampaignExecutionRecord).where(
                        RecruitmentCampaignExecutionRecord.idempotency_key
                        == idempotency_key,
                        RecruitmentCampaignExecutionRecord.organization_id
                        == context.organization_id,
                    )
                ).scalar_one_or_none()
                if existing is None:
                    raise
                return cls._serialize_registered_workflow(session, existing)

    @classmethod
    def _workflow_start_transaction(
        cls,
        campaign_id: str,
        context: TenantContext,
        *,
        correlation_id: str | None,
    ) -> RecruitmentWorkflowResponse:
        version = READINESS_WORKFLOW_VERSION
        with SessionLocal.begin() as session:
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Campaign not found",
                )
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if not RecruitmentCampaignService.approval_is_current(campaign):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A complete, current campaign approval is required.",
                )
            approval = session.execute(
                select(RecruitmentCampaignApprovalRecord)
                .where(
                    RecruitmentCampaignApprovalRecord.organization_id
                    == campaign.organization_id,
                    RecruitmentCampaignApprovalRecord.campaign_id == campaign.id,
                    RecruitmentCampaignApprovalRecord.objective_version
                    == campaign.approved_objective_version,
                    RecruitmentCampaignApprovalRecord.plan_version
                    == campaign.approved_plan_version,
                    RecruitmentCampaignApprovalRecord.decision == "approved",
                )
                .order_by(RecruitmentCampaignApprovalRecord.decided_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if approval is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="A recorded approval decision is required.",
                )

            idempotency_key = (
                f"{READINESS_WORKFLOW}:v{version}:{campaign.id}:"
                f"{campaign.approved_objective_version}:"
                f"{campaign.approved_plan_version}"
            )
            existing = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.idempotency_key
                    == idempotency_key,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if existing is not None:
                return cls._serialize_registered_workflow(session, existing)

            now = datetime.now(UTC)
            approval_reference = {
                "approval_id": approval.id,
                "decision": approval.decision,
                "decided_by_user_id": approval.decided_by_user_id,
                "decided_at": approval.decided_at.isoformat(),
                "objective_version": approval.objective_version,
                "plan_version": approval.plan_version,
            }
            serialized_reference = json.dumps(
                approval_reference, sort_keys=True, separators=(",", ":")
            )
            run = RecruitmentCampaignExecutionRecord(
                campaign_id=campaign.id,
                organization_id=campaign.organization_id,
                requested_by_user_id=context.actor_user_id,
                workflow_type=READINESS_WORKFLOW,
                workflow_version=version,
                idempotency_key=idempotency_key,
                approval_reference_json=serialized_reference,
                correlation_id=cls._workflow_safe_correlation_id(correlation_id),
                status="pending",
                attempt_count=0,
                max_attempts=3,
                available_at=now,
                created_at=now,
                updated_at=now,
            )
            session.add(run)
            session.flush()
            input_metadata = {
                "campaign_id": campaign.id,
                "objective_version": campaign.approved_objective_version,
                "plan_version": campaign.approved_plan_version,
            }
            input_json = json.dumps(
                input_metadata, sort_keys=True, separators=(",", ":")
            )
            if len(input_json.encode("utf-8")) > MAX_INPUT_BYTES:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="Workflow input metadata exceeds the configured bound.",
                )
            for step in WORKFLOW_DEFINITIONS[READINESS_WORKFLOW]:
                session.add(
                    RecruitmentCampaignExecutionStepRecord(
                        execution_id=run.id,
                        step_key=step.key,
                        step_order=step.order,
                        dependencies_json=json.dumps(
                            step.dependencies, separators=(",", ":")
                        ),
                        status="pending",
                        attempt_count=0,
                        input_json=input_json,
                        created_at=now,
                        updated_at=now,
                    )
                )
            cls._workflow_audit(
                session,
                run,
                context,
                "campaign_workflow_requested",
            )
            session.flush()
            return cls._serialize_registered_workflow(session, run)

    @classmethod
    def get_registered_workflow(
        cls, campaign_id: str, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        cls._workflow_require_role(context)
        with SessionLocal() as session:
            run, _ = cls._load_authorized_workflow(
                session, campaign_id, workflow_id, context
            )
            return cls._serialize_registered_workflow(session, run)

    @classmethod
    def registered_workflow_history(
        cls,
        campaign_id: str,
        context: TenantContext,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> RecruitmentWorkflowHistoryResponse:
        cls._workflow_require_role(context)
        if not 1 <= limit <= 100 or offset < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Workflow history pagination is out of range.",
            )
        with SessionLocal() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session, campaign_id, organization_id=context.organization_id
            )
            if campaign is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Campaign not found",
                )
            RecruitmentCampaignService._assert_authorized(campaign, context)
            predicate = and_(
                RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                RecruitmentCampaignExecutionRecord.organization_id
                == context.organization_id,
                RecruitmentCampaignExecutionRecord.workflow_type
                == READINESS_WORKFLOW,
            )
            total = session.execute(
                select(func.count(RecruitmentCampaignExecutionRecord.id)).where(
                    predicate
                )
            ).scalar_one()
            runs = session.execute(
                select(RecruitmentCampaignExecutionRecord)
                .where(predicate)
                .order_by(
                    RecruitmentCampaignExecutionRecord.created_at.desc(),
                    RecruitmentCampaignExecutionRecord.id.desc(),
                )
                .offset(offset)
                .limit(limit)
            ).scalars()
            items = [
                cls._serialize_registered_workflow(session, run) for run in runs
            ]
            return RecruitmentWorkflowHistoryResponse(
                items=items, limit=limit, offset=offset, total=total
            )

    @classmethod
    def pause_registered_workflow(
        cls, campaign_id: str, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        return cls._control_registered_workflow(
            campaign_id, workflow_id, context, "pause"
        )

    @classmethod
    def resume_registered_workflow(
        cls, campaign_id: str, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        return cls._control_registered_workflow(
            campaign_id, workflow_id, context, "resume"
        )

    @classmethod
    def retry_registered_workflow(
        cls, campaign_id: str, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        return cls._control_registered_workflow(
            campaign_id, workflow_id, context, "retry"
        )

    @classmethod
    def cancel_registered_workflow(
        cls, campaign_id: str, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        return cls._control_registered_workflow(
            campaign_id, workflow_id, context, "cancel"
        )

    @classmethod
    def _control_registered_workflow(
        cls,
        campaign_id: str,
        workflow_id: str,
        context: TenantContext,
        operation: str,
    ) -> RecruitmentWorkflowResponse:
        cls._workflow_require_role(context)
        with SessionLocal.begin() as session:
            run, campaign = cls._load_authorized_workflow(
                session, campaign_id, workflow_id, context
            )
            next_status, action = cls._workflow_control_plan(
                operation, run, campaign
            )
            if next_status is None:
                if action is not None:
                    cls._workflow_audit(session, run, context, action)
                    session.flush()
                return cls._serialize_registered_workflow(session, run)
            return cls._apply_workflow_control(
                session, run, context, operation, next_status, action
            )

    @classmethod
    def _workflow_control_plan(
        cls,
        operation: str,
        run: RecruitmentCampaignExecutionRecord,
        campaign: RecruitmentCampaignRecord,
    ) -> tuple[str | None, str | None]:
        if operation == "pause":
            return cls._workflow_pause_plan(run)
        if operation == "resume":
            return cls._workflow_resume_plan(run, campaign)
        if operation == "retry":
            return cls._workflow_retry_plan(run, campaign)
        if operation == "cancel":
            return cls._workflow_cancel_plan(run)
        raise ValueError(f"Unknown workflow control operation: {operation}")

    @classmethod
    def _apply_workflow_control(
        cls,
        session: Session,
        run: RecruitmentCampaignExecutionRecord,
        context: TenantContext,
        operation: str,
        next_status: str,
        action: str,
    ) -> RecruitmentWorkflowResponse:
        previous_status = run.status
        previous_lease_token = run.lease_token
        if next_status not in _ALLOWED_TRANSITIONS.get(previous_status, set()):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Workflow cannot transition from {previous_status} to {next_status}.",
            )

        now = datetime.now(UTC)
        max_attempts = run.max_attempts
        if operation == "retry" and previous_status == "failed":
            max_attempts = min(max_attempts + 3, MAX_MANUAL_ATTEMPTS)
        control_update = update(RecruitmentCampaignExecutionRecord).where(
            RecruitmentCampaignExecutionRecord.id == run.id,
            RecruitmentCampaignExecutionRecord.organization_id
            == context.organization_id,
            RecruitmentCampaignExecutionRecord.workflow_type == READINESS_WORKFLOW,
            RecruitmentCampaignExecutionRecord.status == previous_status,
        )
        if previous_lease_token is None:
            control_update = control_update.where(
                RecruitmentCampaignExecutionRecord.lease_token.is_(None)
            )
        else:
            control_update = control_update.where(
                RecruitmentCampaignExecutionRecord.lease_token
                == previous_lease_token
            )
        changed = session.execute(
            control_update.values(
                status=next_status,
                max_attempts=max_attempts,
                lease_token=None,
                lease_expires_at=None,
                available_at=now if next_status == "pending" else None,
                failure_code=None if next_status == "pending" else run.failure_code,
                failure_message=(
                    None if next_status == "pending" else run.failure_message
                ),
                completed_at=None,
                updated_at=now,
            )
        )
        if changed.rowcount != 1:
            session.expire(run)
            session.refresh(run)
            if run.status == next_status:
                cls._workflow_audit(session, run, context, action)
                session.flush()
                return cls._serialize_registered_workflow(session, run)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workflow state changed; reload it before retrying this action.",
            )
        if operation == "retry":
            cls._reset_workflow_failed_steps(session, run)
        if next_status == "cancelled":
            session.execute(
                update(RecruitmentCampaignExecutionStepRecord)
                .where(
                    RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                    RecruitmentCampaignExecutionStepRecord.status.in_(
                        ("pending", "running", "retryable_failure", "failed")
                    ),
                )
                .values(
                    status="cancelled",
                    failure_code=None,
                    failure_message=None,
                    completed_at=None,
                    updated_at=now,
                )
            )
        session.expire(run)
        session.refresh(run)
        cls._workflow_audit(session, run, context, action)
        session.flush()
        return cls._serialize_registered_workflow(session, run)

    @staticmethod
    def _workflow_pause_plan(
        run: RecruitmentCampaignExecutionRecord,
    ) -> tuple[str | None, str | None]:
        if run.status == "paused":
            return None, "campaign_workflow_paused"
        if run.status in {"pending", "running", "retryable_failure"}:
            return "paused", "campaign_workflow_paused"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only active workflows can be paused.",
        )

    @staticmethod
    def _workflow_resume_plan(
        run: RecruitmentCampaignExecutionRecord,
        campaign: RecruitmentCampaignRecord,
    ) -> tuple[str | None, str | None]:
        if run.status == "pending":
            return None, "campaign_workflow_resumed"
        if run.status != "paused":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only paused workflows can be resumed.",
            )
        if not RecruitmentCampaignService.approval_is_current(campaign):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Current campaign approval is required to resume.",
            )
        return "pending", "campaign_workflow_resumed"

    @staticmethod
    def _workflow_retry_plan(
        run: RecruitmentCampaignExecutionRecord,
        campaign: RecruitmentCampaignRecord,
    ) -> tuple[str | None, str | None]:
        if run.status == "pending":
            return None, "campaign_workflow_retried"
        if run.status not in {"retryable_failure", "failed"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only failed workflows can be retried.",
            )
        if not RecruitmentCampaignService.approval_is_current(campaign):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Current campaign approval is required to retry.",
            )
        if run.status == "failed":
            if run.max_attempts >= MAX_MANUAL_ATTEMPTS:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The workflow retry limit has been reached.",
                )
        return "pending", "campaign_workflow_retried"

    @staticmethod
    def _workflow_cancel_plan(
        run: RecruitmentCampaignExecutionRecord,
    ) -> tuple[str | None, str | None]:
        if run.status == "cancelled":
            return None, "campaign_workflow_cancelled"
        if run.status == "completed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Completed workflows cannot be cancelled.",
            )
        return "cancelled", "campaign_workflow_cancelled"

    @staticmethod
    def _reset_workflow_failed_steps(
        session: Session, run: RecruitmentCampaignExecutionRecord
    ) -> None:
        failed_order = session.execute(
            select(RecruitmentCampaignExecutionStepRecord.step_order)
            .where(
                RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                RecruitmentCampaignExecutionStepRecord.status.in_(
                    ("retryable_failure", "failed", "needs_attention")
                ),
            )
            .order_by(RecruitmentCampaignExecutionStepRecord.step_order)
            .limit(1)
        ).scalar_one_or_none()
        if failed_order is None:
            failed_order = 1
        session.execute(
            update(RecruitmentCampaignExecutionStepRecord)
            .where(
                RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                RecruitmentCampaignExecutionStepRecord.step_order >= failed_order,
                RecruitmentCampaignExecutionStepRecord.status != "completed",
            )
            .values(
                status="pending",
                output_json=None,
                output_source=None,
                failure_code=None,
                failure_message=None,
                completed_at=None,
                updated_at=datetime.now(UTC),
            )
        )

    @classmethod
    def dispatch_registered_workflows_once(
        cls, limit: int
    ) -> list[RecruitmentWorkflowResponse]:
        responses: list[RecruitmentWorkflowResponse] = []
        for workflow_id in cls.discover_registered_workflows(limit):
            result = cls.run_registered_workflow_dispatched(workflow_id)
            if result is not None:
                responses.append(result)
        return responses

    @staticmethod
    def discover_registered_workflows(limit: int) -> list[str]:
        if limit < 1:
            return []
        now = datetime.now(UTC)
        eligible = or_(
            RecruitmentCampaignExecutionRecord.status == "pending",
            and_(
                RecruitmentCampaignExecutionRecord.status == "retryable_failure",
                RecruitmentCampaignExecutionRecord.available_at <= now,
            ),
            and_(
                RecruitmentCampaignExecutionRecord.status == "running",
                or_(
                    RecruitmentCampaignExecutionRecord.lease_expires_at.is_(None),
                    RecruitmentCampaignExecutionRecord.lease_expires_at <= now,
                ),
            ),
        )
        with SessionLocal() as session:
            return list(
                session.execute(
                    select(RecruitmentCampaignExecutionRecord.id)
                    .where(
                        RecruitmentCampaignExecutionRecord.workflow_type
                        == READINESS_WORKFLOW,
                        eligible,
                    )
                    .order_by(
                        RecruitmentCampaignExecutionRecord.available_at,
                        RecruitmentCampaignExecutionRecord.created_at,
                    )
                    .limit(limit)
                ).scalars()
            )

    @classmethod
    def run_registered_workflow_dispatched(
        cls, workflow_id: str
    ) -> RecruitmentWorkflowResponse | None:
        context = cls._workflow_worker_context(workflow_id)
        if context is None:
            return None
        with bind_log_context(
            request_id=cls._workflow_correlation_id(workflow_id),
            workflow_id=workflow_id,
        ):
            return cls._run_registered_workflow(workflow_id, context)

    @staticmethod
    def _workflow_correlation_id(workflow_id: str) -> str | None:
        with SessionLocal() as session:
            return session.execute(
                select(RecruitmentCampaignExecutionRecord.correlation_id).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                )
            ).scalar_one_or_none()

    @staticmethod
    def _workflow_worker_context(workflow_id: str) -> TenantContext | None:
        with SessionLocal() as session:
            row = session.execute(
                select(
                    RecruitmentCampaignExecutionRecord.organization_id,
                    RecruitmentCampaignExecutionRecord.requested_by_user_id,
                ).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                )
            ).one_or_none()
            if row is None:
                return None
            return TenantContext(
                actor_user_id=row.requested_by_user_id,
                organization_id=row.organization_id,
                role="org_admin",
                is_automated=True,
            )

    @classmethod
    def _run_registered_workflow(
        cls, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        lease_token = cls._claim_registered_workflow(workflow_id, context)
        if lease_token is None:
            return cls._get_registered_workflow_by_id(workflow_id, context)
        with LeaseRenewal(
            lambda: cls._renew_registered_workflow_lease(
                workflow_id, lease_token
            ),
            work_type="campaign_workflow",
            work_id=workflow_id,
        ):
            while True:
                prepared = cls._prepare_registered_workflow_step_or_fail(
                    workflow_id, lease_token, context
                )
                if prepared is None:
                    return cls._get_registered_workflow_by_id(
                        workflow_id, context
                    )
                if "failure" in prepared:
                    cls._fail_registered_workflow(
                        workflow_id,
                        prepared.get("step_id"),
                        lease_token,
                        context,
                        prepared["failure"].code,
                        str(prepared["failure"]),
                        retryable=False,
                    )
                    return cls._get_registered_workflow_by_id(workflow_id, context)
                try:
                    definition: WorkflowStepDefinition = prepared["definition"]
                    output = definition.handler(
                        prepared["campaign"], prepared["outputs"]
                    )
                    serialized = json.dumps(
                        output, sort_keys=True, separators=(",", ":")
                    )
                    if len(serialized.encode("utf-8")) > MAX_OUTPUT_BYTES:
                        raise WorkflowDefinitionError(
                            "step_output_too_large",
                            "A workflow step produced oversized metadata.",
                        )
                except (
                    WorkflowDefinitionError,
                    WorkflowRetryableError,
                    SQLAlchemyError,
                ) as exc:
                    if isinstance(exc, SQLAlchemyError):
                        logger.exception(
                            "Campaign workflow step encountered a database failure",
                            extra={
                                "workflow_id": workflow_id,
                                "step_key": definition.key,
                                "failure_type": type(exc).__name__,
                            },
                        )
                        failure_code = "database_unavailable"
                        failure_message = "A required database operation failed."
                        retryable = True
                    else:
                        failure_code = exc.code
                        failure_message = str(exc)
                        retryable = isinstance(exc, WorkflowRetryableError)
                    cls._fail_registered_workflow(
                        workflow_id,
                        prepared["step_id"],
                        lease_token,
                        context,
                        failure_code,
                        failure_message,
                        retryable=retryable,
                    )
                    return cls._get_registered_workflow_by_id(
                        workflow_id, context
                    )
                except Exception as exc:
                    logger.exception(
                        "Campaign workflow step failed unexpectedly",
                        extra={
                            "workflow_id": workflow_id,
                            "step_key": definition.key,
                            "failure_type": type(exc).__name__,
                        },
                    )
                    cls._fail_registered_workflow(
                        workflow_id,
                        prepared["step_id"],
                        lease_token,
                        context,
                        "step_execution_failed",
                        "The workflow step failed unexpectedly.",
                        retryable=False,
                    )
                    return cls._get_registered_workflow_by_id(workflow_id, context)
                if not cls._complete_registered_workflow_step(
                    workflow_id,
                    prepared["step_id"],
                    serialized,
                    lease_token,
                    context,
                ):
                    return cls._get_registered_workflow_by_id(workflow_id, context)

    @classmethod
    def _prepare_registered_workflow_step_or_fail(
        cls,
        workflow_id: str,
        lease_token: str,
        context: TenantContext,
    ) -> dict[str, Any] | None:
        try:
            return cls._prepare_registered_workflow_step(
                workflow_id, lease_token, context
            )
        except SQLAlchemyError:
            logger.exception(
                "Campaign workflow step preparation encountered a database failure",
                extra={"workflow_id": workflow_id},
            )
            raise
        except Exception as exc:
            logger.exception(
                "Campaign workflow state could not be prepared",
                extra={
                    "workflow_id": workflow_id,
                    "failure_type": type(exc).__name__,
                },
            )
            cls._fail_registered_workflow(
                workflow_id,
                None,
                lease_token,
                context,
                "workflow_state_invalid",
                "Persisted workflow state is invalid.",
                retryable=False,
            )
            return None

    @classmethod
    def _claim_registered_workflow(
        cls, workflow_id: str, context: TenantContext
    ) -> str | None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            run = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                )
            ).scalar_one_or_none()
            if run is None or not cls._workflow_claimable(run, now):
                return None
            if run.attempt_count >= run.max_attempts:
                failed = session.execute(
                    update(RecruitmentCampaignExecutionRecord)
                    .where(
                        *cls._workflow_claim_predicate(
                            run, workflow_id, context, now
                        )
                    )
                    .values(
                        status="failed",
                        failure_code="retry_limit_exceeded",
                        failure_message="The workflow retry limit was reached.",
                        lease_token=None,
                        lease_expires_at=None,
                        available_at=None,
                        updated_at=now,
                    )
                )
                if failed.rowcount != 1:
                    return None
                session.expire(run)
                session.refresh(run)
                cls._workflow_audit(
                    session,
                    run,
                    context,
                    "campaign_workflow_failed",
                )
                return None

            lease_token = str(uuid4())
            lease_seconds = max(settings.CAMPAIGN_WORKER_LEASE_SECONDS, 1)
            claimed = session.execute(
                update(RecruitmentCampaignExecutionRecord)
                .where(
                    *cls._workflow_claim_predicate(
                        run, workflow_id, context, now
                    )
                )
                .values(
                    status="running",
                    attempt_count=RecruitmentCampaignExecutionRecord.attempt_count + 1,
                    lease_token=lease_token,
                    lease_expires_at=now + timedelta(seconds=lease_seconds),
                    available_at=None,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                return None
            session.expire(run)
            session.refresh(run)
            cls._workflow_audit(
                session,
                run,
                context,
                "campaign_workflow_claimed",
            )
            return lease_token

    @staticmethod
    def _workflow_claimable(
        run: RecruitmentCampaignExecutionRecord, now: datetime
    ) -> bool:
        if run.status in {"paused", "completed", "failed", "cancelled"}:
            return False
        if run.status == "retryable_failure" and run.available_at is not None:
            available_at = run.available_at
            if available_at.tzinfo is None:
                available_at = available_at.replace(tzinfo=UTC)
            if available_at > now:
                return False
        if run.status == "running" and run.lease_expires_at is not None:
            lease_expiry = run.lease_expires_at
            if lease_expiry.tzinfo is None:
                lease_expiry = lease_expiry.replace(tzinfo=UTC)
            if lease_expiry > now:
                return False
        return True

    @staticmethod
    def _workflow_claim_predicate(
        run: RecruitmentCampaignExecutionRecord,
        workflow_id: str,
        context: TenantContext,
        now: datetime,
    ) -> list[Any]:
        conditions = [
            RecruitmentCampaignExecutionRecord.id == workflow_id,
            RecruitmentCampaignExecutionRecord.workflow_type == READINESS_WORKFLOW,
            RecruitmentCampaignExecutionRecord.organization_id
            == context.organization_id,
        ]
        if run.status == "running":
            conditions.extend(
                [
                    RecruitmentCampaignExecutionRecord.status == "running",
                    or_(
                        RecruitmentCampaignExecutionRecord.lease_expires_at.is_(None),
                        RecruitmentCampaignExecutionRecord.lease_expires_at <= now,
                    ),
                ]
            )
        elif run.status == "retryable_failure":
            conditions.extend(
                [
                    RecruitmentCampaignExecutionRecord.status == "retryable_failure",
                    or_(
                        RecruitmentCampaignExecutionRecord.available_at.is_(None),
                        RecruitmentCampaignExecutionRecord.available_at <= now,
                    ),
                ]
            )
        else:
            conditions.append(
                RecruitmentCampaignExecutionRecord.status == "pending"
            )
        return conditions

    @classmethod
    def _prepare_registered_workflow_step(
        cls,
        workflow_id: str,
        lease_token: str,
        context: TenantContext,
    ) -> dict[str, Any] | None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            fenced = session.execute(
                update(RecruitmentCampaignExecutionRecord)
                .where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
                .values(updated_at=now)
            )
            if fenced.rowcount != 1:
                return None
            run = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
            ).scalar_one_or_none()
            if run is None:
                return None
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == run.campaign_id,
                    RecruitmentCampaignRecord.organization_id == run.organization_id,
                )
            ).scalar_one_or_none()
            definition_list = WORKFLOW_DEFINITIONS.get(run.workflow_type)
            if not definition_list:
                raise RuntimeError("The persisted workflow type is not registered.")
            if campaign is None:
                return {
                    "failure": WorkflowDefinitionError(
                        "campaign_missing",
                        "The campaign no longer exists for this workflow.",
                    )
                }
            if not RecruitmentCampaignService.approval_is_current(campaign):
                return {
                    "failure": WorkflowDefinitionError(
                        "approval_not_current",
                        "Campaign approval is no longer current.",
                    )
                }
            steps, outputs = cls._registered_workflow_step_state(
                session, run, definition_list
            )
            return cls._select_registered_workflow_step(
                steps, outputs, definition_list, campaign, now
            )

    @staticmethod
    def _registered_workflow_step_state(
        session: Session,
        run: RecruitmentCampaignExecutionRecord,
        definitions: tuple[WorkflowStepDefinition, ...],
    ) -> tuple[
        dict[str, RecruitmentCampaignExecutionStepRecord],
        dict[str, dict[str, Any]],
    ]:
        steps = {
            step.step_key: step
            for step in session.execute(
                select(RecruitmentCampaignExecutionStepRecord).where(
                    RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                    RecruitmentCampaignExecutionStepRecord.step_order > 0,
                )
            ).scalars()
        }
        outputs: dict[str, dict[str, Any]] = {}
        for definition in definitions:
            row = steps.get(definition.key)
            if row is None:
                raise RuntimeError("A registered workflow step was not persisted.")
            if row.status == "completed":
                outputs[row.step_key] = (
                    {} if row.output_json is None else json.loads(row.output_json)
                )
        return steps, outputs

    @classmethod
    def _select_registered_workflow_step(
        cls,
        steps: dict[str, RecruitmentCampaignExecutionStepRecord],
        outputs: dict[str, dict[str, Any]],
        definitions: tuple[WorkflowStepDefinition, ...],
        campaign: RecruitmentCampaignRecord,
        now: datetime,
    ) -> dict[str, Any] | None:
        for definition in definitions:
            row = steps[definition.key]
            if row.status == "completed":
                continue
            persisted_dependencies = json.loads(row.dependencies_json or "[]")
            if persisted_dependencies != list(definition.dependencies):
                raise RuntimeError(
                    "Persisted workflow dependencies do not match the registry."
                )
            if any(dependency not in outputs for dependency in definition.dependencies):
                return {
                    "failure": WorkflowDefinitionError(
                        "workflow_dependency_incomplete",
                        "A workflow step dependency is incomplete.",
                    ),
                    "step_id": row.id,
                }
            if row.status in {"cancelled", "failed", "needs_attention", "skipped"}:
                return {
                    "failure": WorkflowDefinitionError(
                        "workflow_step_not_resumable",
                        "A terminal workflow step cannot be resumed.",
                    ),
                    "step_id": row.id,
                }
            row.status = "running"
            row.attempt_count += 1
            row.started_at = now
            row.completed_at = None
            row.failure_code = None
            row.failure_message = None
            row.updated_at = now
            return {
                "step_id": row.id,
                "definition": definition,
                "campaign": cls._registered_workflow_campaign_data(campaign),
                "outputs": outputs,
                "input_metadata": json.loads(row.input_json),
            }
        return None

    @staticmethod
    def _registered_workflow_campaign_data(
        campaign: RecruitmentCampaignRecord,
    ) -> dict[str, Any]:
        return {
            "id": campaign.id,
            "organization_id": campaign.organization_id,
            "owner_user_id": campaign.owner_user_id,
            "director_hiring_brief": campaign.director_hiring_brief,
            "structured_requirements_json": campaign.structured_requirements_json,
            "job_description": campaign.job_description,
            "competency_rubric_json": campaign.competency_rubric_json,
            "application_form_schema_json": campaign.application_form_schema_json,
            "objective_json": campaign.objective_json,
            "objective_version": campaign.objective_version,
            "plan_version": campaign.plan_version,
            "approved_objective_version": campaign.approved_objective_version,
            "approved_plan_version": campaign.approved_plan_version,
            "approval_state": campaign.approval_state,
        }

    @staticmethod
    def _renew_registered_workflow_lease(
        workflow_id: str, lease_token: str
    ) -> bool:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            result = session.execute(
                update(RecruitmentCampaignExecutionRecord)
                .where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
                .values(
                    lease_expires_at=now
                    + timedelta(
                        seconds=max(settings.CAMPAIGN_WORKER_LEASE_SECONDS, 1)
                    ),
                    updated_at=now,
                )
            )
            return result.rowcount == 1

    @classmethod
    def _complete_registered_workflow_step(
        cls,
        workflow_id: str,
        step_id: str,
        output_json: str,
        lease_token: str,
        context: TenantContext,
    ) -> bool:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            fenced = session.execute(
                update(RecruitmentCampaignExecutionRecord)
                .where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
                .values(updated_at=now)
            )
            if fenced.rowcount != 1:
                return False
            run = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
            ).scalar_one_or_none()
            if run is None:
                return False
            step = session.execute(
                select(RecruitmentCampaignExecutionStepRecord).where(
                    RecruitmentCampaignExecutionStepRecord.id == step_id,
                    RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                    RecruitmentCampaignExecutionStepRecord.status == "running",
                )
            ).scalar_one_or_none()
            if step is None:
                return False
            step.status = "completed"
            step.output_json = output_json
            step.output_source = "deterministic"
            step.failure_code = None
            step.failure_message = None
            step.completed_at = now
            step.updated_at = now
            session.flush()

            completed_count = session.execute(
                select(RecruitmentCampaignExecutionStepRecord.id).where(
                    RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                    RecruitmentCampaignExecutionStepRecord.step_order > 0,
                    RecruitmentCampaignExecutionStepRecord.status != "completed",
                )
            ).scalars().all()
            if not completed_count:
                campaign = session.execute(
                    select(RecruitmentCampaignRecord).where(
                        RecruitmentCampaignRecord.id == run.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == run.organization_id,
                    )
                ).scalar_one_or_none()
                if campaign is None or not RecruitmentCampaignService.approval_is_current(campaign):
                    step.status = "failed"
                    step.failure_code = "approval_not_current"
                    step.failure_message = "Campaign approval is no longer current."
                    step.completed_at = None
                    cls._workflow_transition(run, "failed")
                    run.failure_code = step.failure_code
                    run.failure_message = step.failure_message
                    run.completed_at = None
                    cls._workflow_audit(
                        session,
                        run,
                        context,
                        "campaign_workflow_failed",
                    )
                else:
                    cls._workflow_transition(run, "completed")
                    run.completed_at = now
                    run.failure_code = None
                    run.failure_message = None
                    cls._workflow_audit(
                        session,
                        run,
                        context,
                        "campaign_workflow_completed",
                    )
                run.lease_token = None
                run.lease_expires_at = None
                run.available_at = None
                run.updated_at = now
            session.flush()
            return True

    @classmethod
    def _fail_registered_workflow(
        cls,
        workflow_id: str,
        step_id: str | None,
        lease_token: str,
        context: TenantContext,
        failure_code: str,
        failure_message: str,
        *,
        retryable: bool,
    ) -> None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            fenced = session.execute(
                update(RecruitmentCampaignExecutionRecord)
                .where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
                .values(updated_at=now)
            )
            if fenced.rowcount != 1:
                return
            run = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.status == "running",
                    RecruitmentCampaignExecutionRecord.lease_token == lease_token,
                    RecruitmentCampaignExecutionRecord.lease_expires_at > now,
                )
            ).scalar_one_or_none()
            if run is None:
                return
            should_retry = retryable and run.attempt_count < run.max_attempts
            next_status = "retryable_failure" if should_retry else "failed"
            step = None
            if step_id is not None:
                step = session.execute(
                    select(RecruitmentCampaignExecutionStepRecord).where(
                        RecruitmentCampaignExecutionStepRecord.id == step_id,
                        RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                    )
                ).scalar_one_or_none()
            else:
                step = session.execute(
                    select(RecruitmentCampaignExecutionStepRecord)
                    .where(
                        RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                        RecruitmentCampaignExecutionStepRecord.step_order > 0,
                        RecruitmentCampaignExecutionStepRecord.status != "completed",
                    )
                    .order_by(RecruitmentCampaignExecutionStepRecord.step_order)
                    .limit(1)
                ).scalar_one_or_none()
            if step is not None:
                step.status = next_status
                step.failure_code = failure_code
                step.failure_message = failure_message
                step.completed_at = None
                step.updated_at = now
            cls._workflow_transition(run, next_status)
            run.failure_code = failure_code
            run.failure_message = failure_message
            run.lease_token = None
            run.lease_expires_at = None
            retry_delay = min(
                settings.CAMPAIGN_WORKER_RETRY_BASE_SECONDS
                * (2 ** max(0, run.attempt_count - 1)),
                settings.CAMPAIGN_WORKER_RETRY_MAX_SECONDS,
            )
            run.available_at = (
                now + timedelta(seconds=retry_delay) if should_retry else None
            )
            run.completed_at = None
            run.updated_at = now
            cls._workflow_audit(
                session,
                run,
                context,
                f"campaign_workflow_{next_status}",
            )
            logger.warning(
                "Campaign workflow step failed",
                extra={
                    "workflow_id": run.id,
                    "step_key": None if step is None else step.step_key,
                    "failure_code": failure_code,
                    "retryable": should_retry,
                },
            )

    @classmethod
    def _load_authorized_workflow(
        cls,
        session: Session,
        campaign_id: str,
        workflow_id: str,
        context: TenantContext,
    ) -> tuple[RecruitmentCampaignExecutionRecord, RecruitmentCampaignRecord]:
        campaign = RecruitmentCampaignService._load_campaign(
            session, campaign_id, organization_id=context.organization_id
        )
        if campaign is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Campaign not found",
            )
        RecruitmentCampaignService._assert_authorized(campaign, context)
        run = session.execute(
            select(RecruitmentCampaignExecutionRecord).where(
                RecruitmentCampaignExecutionRecord.id == workflow_id,
                RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                RecruitmentCampaignExecutionRecord.organization_id
                == context.organization_id,
                RecruitmentCampaignExecutionRecord.workflow_type == READINESS_WORKFLOW,
            )
        ).scalar_one_or_none()
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Workflow not found",
            )
        return run, campaign

    @classmethod
    def _get_registered_workflow_by_id(
        cls, workflow_id: str, context: TenantContext
    ) -> RecruitmentWorkflowResponse:
        with SessionLocal() as session:
            run = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.id == workflow_id,
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == READINESS_WORKFLOW,
                )
            ).scalar_one_or_none()
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Workflow not found",
                )
            campaign = RecruitmentCampaignService._load_campaign(
                session, run.campaign_id, organization_id=context.organization_id
            )
            if campaign is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Campaign not found",
                )
            RecruitmentCampaignService._assert_authorized(campaign, context)
            return cls._serialize_registered_workflow(session, run)

    @staticmethod
    def _workflow_json_dict(
        value: str | None, *, default: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if value is None:
            return {} if default is None else default
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("Persisted workflow metadata must be a JSON object.")
        return parsed

    @classmethod
    def _serialize_registered_workflow(
        cls, session: Session, run: RecruitmentCampaignExecutionRecord
    ) -> RecruitmentWorkflowResponse:
        steps = session.execute(
            select(RecruitmentCampaignExecutionStepRecord)
            .where(
                RecruitmentCampaignExecutionStepRecord.execution_id == run.id,
                RecruitmentCampaignExecutionStepRecord.step_order > 0,
            )
            .order_by(
                RecruitmentCampaignExecutionStepRecord.step_order,
                RecruitmentCampaignExecutionStepRecord.created_at,
            )
        ).scalars()
        approval_reference = cls._workflow_json_dict(run.approval_reference_json)
        step_responses = []
        for step in steps:
            dependencies = json.loads(step.dependencies_json or "[]")
            if not isinstance(dependencies, list):
                raise ValueError("Persisted workflow dependencies must be a JSON list.")
            step_responses.append(
                WorkflowStepResponse(
                    step_key=step.step_key,
                    step_order=step.step_order,
                    dependencies=dependencies,
                    status=step.status,
                    attempt_count=step.attempt_count,
                    input_metadata=cls._workflow_json_dict(step.input_json),
                    output=cls._workflow_json_dict(step.output_json)
                    if step.output_json is not None
                    else None,
                    output_source=step.output_source,
                    failure_code=step.failure_code,
                    failure_message=step.failure_message,
                    started_at=step.started_at,
                    completed_at=step.completed_at,
                )
            )
        return RecruitmentWorkflowResponse(
            id=run.id,
            campaign_id=run.campaign_id,
            organization_id=run.organization_id,
            workflow_type=run.workflow_type,
            workflow_version=run.workflow_version,
            requested_by_user_id=run.requested_by_user_id,
            status=run.status,
            attempt_count=run.attempt_count,
            max_attempts=run.max_attempts,
            approval_reference=approval_reference,
            correlation_id=run.correlation_id or "",
            failure_code=run.failure_code,
            failure_message=run.failure_message,
            available_at=run.available_at,
            created_at=run.created_at,
            updated_at=run.updated_at,
            completed_at=run.completed_at,
            steps=step_responses,
        )
