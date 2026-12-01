from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_core import PydanticCustomError
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from services.candidate_screening import IncompatibleRubricError, assess_candidate_cv
from services.database import (
    CAMPAIGN_LIFECYCLE_WORKFLOW,
    AccessAuditRecord,
    CandidateAvailabilityRequestRecord,
    CandidateCommunicationEventRecord,
    CandidateCommunicationRecord,
    CandidateCVDocumentRecord,
    CandidateRecord,
    CandidateScreeningRecord,
    InterviewAssessmentRecord,
    InterviewCriterionAssessmentRecord,
    InterviewRecord,
    InterviewScheduleRecord,
    InterviewScheduleReservationRecord,
    InterviewTurnRecord,
    RecruitmentApplicationRecord,
    RecruitmentCampaignApprovalRecord,
    RecruitmentCampaignExecutionRecord,
    RecruitmentCampaignExecutionStepRecord,
    RecruitmentCampaignHiringOutcomeRecord,
    RecruitmentCampaignRecord,
    SessionLocal,
)
from services.tenant_authorization import TenantContext

logger = logging.getLogger(__name__)

CANCELLATION_PHASES = (
    "applications",
    "cv_documents",
    "interviews",
    "communications",
    "availability",
    "schedules",
    "executions",
    "execution_steps",
)
CANCELLATION_MAX_FAILURES = 5
CANCELLATION_RETRY_BASE_SECONDS = 5
CANCELLATION_RETRY_MAX_SECONDS = 300

WORKFLOW_STATES = (
    "brief_created",
    "requirements_defined",
    "job_description_ready",
    "rubric_ready",
    "application_form_ready",
    "pending_approval",
    "approved",
    "rejected",
)
APPROVAL_STATES = ("draft", "pending_review", "approved", "rejected")

WORKFLOW_TRANSITIONS = {
    "brief_created": {"requirements_defined"},
    "requirements_defined": {"job_description_ready"},
    "job_description_ready": {"rubric_ready"},
    "rubric_ready": {"application_form_ready"},
    "application_form_ready": {"pending_approval"},
    "pending_approval": {"approved", "rejected"},
    "approved": set(),
    "rejected": set(),
}
APPROVAL_TRANSITIONS = {
    "draft": {"pending_review"},
    "pending_review": {"approved", "rejected"},
    "approved": set(),
    "rejected": set(),
}


class CampaignCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    director_hiring_brief: str = Field(min_length=10, max_length=20000)
    structured_requirements: dict[str, Any] = Field(default_factory=dict)
    job_description: str | None = None
    competency_rubric: list[dict[str, Any]] = Field(default_factory=list)
    application_form_schema: dict[str, Any] = Field(default_factory=dict)
    objective: CampaignObjective | None = None


class CampaignUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    director_hiring_brief: str | None = None
    structured_requirements: dict[str, Any] | None = None
    job_description: str | None = None
    competency_rubric: list[dict[str, Any]] | None = None
    application_form_schema: dict[str, Any] | None = None
    approval_reason: str | None = None


class CampaignClarification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=5, max_length=1000)
    answer: str | None = Field(default=None, max_length=2000)

    @field_validator("question", "answer")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Clarification text cannot be blank")
        return cleaned


class CampaignObjective(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = Field(default=1, ge=1, le=1)
    requested_role: str | None = Field(default=None, min_length=1, max_length=256)
    seniority: str | None = Field(default=None, min_length=1, max_length=128)
    target_headcount: int | None = Field(default=None, ge=1, le=500)
    deadline: date | None = Field(
        default=None,
        description="Inclusive final calendar date in timezone_name.",
    )
    timezone_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="IANA timezone used to interpret the deadline date.",
    )
    required_qualifications: list[str] | None = None
    success_criteria: list[str] | None = None
    clarifications: list[CampaignClarification] = Field(default_factory=list)

    @field_validator("requested_role", "seniority", "timezone_name")
    @classmethod
    def normalize_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Value cannot be blank")
        return normalized

    @field_validator("timezone_name")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except ZoneInfoNotFoundError:
                raise PydanticCustomError(
                    "invalid_timezone",
                    "timezone_name must be a valid IANA timezone",
                ) from None
        return value

    @field_validator("required_qualifications", "success_criteria")
    @classmethod
    def normalize_criteria(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        normalized = [value.strip() for value in values]
        if any(not value for value in normalized):
            raise ValueError("Criteria cannot contain blank entries")
        if len(set(normalized)) != len(normalized):
            raise ValueError("Criteria entries must be unique")
        if len(normalized) > 100 or any(len(value) > 1000 for value in normalized):
            raise ValueError("Criteria exceed supported limits")
        return normalized

    @field_validator("clarifications")
    @classmethod
    def clarification_ids_are_unique(
        cls, values: list[CampaignClarification]
    ) -> list[CampaignClarification]:
        identifiers = [item.id for item in values]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("Clarification identifiers must be unique")
        return values

    def missing_fields(self) -> list[str]:
        missing: list[str] = []
        for field_name, value in (
            ("requested_role", self.requested_role),
            ("seniority", self.seniority),
            ("target_headcount", self.target_headcount),
            ("deadline", self.deadline),
            ("timezone_name", self.timezone_name),
            ("required_qualifications", self.required_qualifications),
            ("success_criteria", self.success_criteria),
        ):
            if value is None or (field_name == "success_criteria" and not value):
                missing.append(field_name)
        return missing

    def unresolved_questions(self) -> list[str]:
        questions = [
            clarification.question
            for clarification in self.clarifications
            if clarification.answer is None
        ]
        questions.extend(
            f"Clarify {field_name.replace('_', ' ')}."
            for field_name in self.missing_fields()
        )
        return questions

    def is_complete(self, screening_criteria: list[dict[str, Any]]) -> bool:
        if self.unresolved_questions():
            return False
        try:
            assess_candidate_cv(screening_criteria, "")
        except IncompatibleRubricError:
            return False
        return True


class CampaignObjectiveUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    objective: CampaignObjective


class CampaignClarificationResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    answer: str = Field(min_length=1, max_length=2000)

    @field_validator("answer")
    @classmethod
    def answer_not_blank(cls, value: str) -> str:
        answer = value.strip()
        if not answer:
            raise ValueError("answer cannot be blank")
        return answer


CampaignCreate.model_rebuild()


class CampaignHiringOutcomeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: str = Field(pattern=r"^(hired|rejected|withdrawn)$")
    criteria_satisfied: bool = False
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    reason: str = Field(min_length=10, max_length=2000)

    @field_validator("reason")
    @classmethod
    def reason_not_blank(cls, value: str) -> str:
        reason = value.strip()
        if not reason:
            raise ValueError("reason cannot be blank")
        return reason


class CampaignHiringOutcomeResponse(BaseModel):
    id: str
    campaign_id: str
    application_id: str
    outcome: str
    criteria_satisfied: bool
    objective_version: int
    plan_version: int
    decided_by_user_id: str
    decided_at: datetime
    reason: str


class CampaignLifecycleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["pause", "resume", "cancel"]
    idempotency_key: str = Field(
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
    )
    reason: str | None = Field(default=None, max_length=2000)


class CampaignWorkCounts(BaseModel):
    pending: int = 0
    in_progress: int = 0
    awaiting_human_approval: int = 0
    completed: int = 0
    rejected_or_withdrawn: int = 0
    retryable_failures: int = 0
    attention_needed: int = 0


class CampaignApplicationWorkflow(BaseModel):
    application_id: str
    stage: str
    next_action: str | None
    work_status: str
    handoffs: dict[str, Any]


class CampaignAnalytics(BaseModel):
    application_count: int
    application_status_counts: dict[str, int]
    screening_status_counts: dict[str, int]
    interview_count: int
    interview_status_counts: dict[str, int]
    completed_interviews: int
    interview_completion_rate: float | None
    interview_completion_denominator: int
    evaluation_complete_interviews: int
    evaluation_completion_rate: float | None
    evaluation_completion_denominator: int
    hiring_outcome_counts: dict[str, int]


def _campaign_applications(session, campaign: RecruitmentCampaignRecord):
    applications = list(
        session.execute(
            select(RecruitmentApplicationRecord).where(
                RecruitmentApplicationRecord.organization_id
                == campaign.organization_id,
                RecruitmentApplicationRecord.campaign_id == campaign.id,
                or_(
                    RecruitmentApplicationRecord.failure_code.is_(None),
                    RecruitmentApplicationRecord.failure_code
                    != "candidate_data_erased",
                ),
            )
        ).scalars()
    )
    application_ids = [item.id for item in applications]
    application_status_counts: dict[str, int] = {}
    screening_status_counts = {
        "unavailable": 0,
        "awaiting_review": 0,
        "reviewed": 0,
    }
    for application in applications:
        application_status_counts[application.status] = (
            application_status_counts.get(application.status, 0) + 1
        )

    screenings = []
    if application_ids:
        screenings = list(
            session.execute(
                select(CandidateScreeningRecord).where(
                    CandidateScreeningRecord.organization_id
                    == campaign.organization_id,
                    CandidateScreeningRecord.application_id.in_(application_ids),
                )
            ).scalars()
        )
    screening_by_application = {item.application_id: item for item in screenings}
    for application in applications:
        if application.id not in screening_by_application:
            bucket = "unavailable"
        elif application.review_status == "reviewed":
            bucket = "reviewed"
        else:
            bucket = "awaiting_review"
        screening_status_counts[bucket] += 1
    return applications, application_status_counts, screening_status_counts


def _campaign_interview_analytics(
    session,
    campaign: RecruitmentCampaignRecord,
    application_ids: list[str],
):
    interviews = []
    if application_ids:
        interviews = list(
            session.execute(
                select(InterviewRecord).where(
                    InterviewRecord.organization_id == campaign.organization_id,
                    InterviewRecord.campaign_id == campaign.id,
                    InterviewRecord.application_id.in_(application_ids),
                )
            ).scalars()
        )
    interview_ids = [item.id for item in interviews]
    interview_status_counts: dict[str, int] = {}
    completed_interviews = 0
    evaluated_interviews = 0
    if interview_ids:
        turns = list(
            session.execute(
                select(InterviewTurnRecord).where(
                    InterviewTurnRecord.interview_id.in_(interview_ids)
                )
            ).scalars()
        )
        competency_assessments = list(
            session.execute(
                select(InterviewAssessmentRecord).where(
                    InterviewAssessmentRecord.interview_id.in_(interview_ids)
                )
            ).scalars()
        )
        criterion_assessments = list(
            session.execute(
                select(InterviewCriterionAssessmentRecord).where(
                    InterviewCriterionAssessmentRecord.interview_id.in_(interview_ids)
                )
            ).scalars()
        )
        turns_by_interview: dict[str, list[InterviewTurnRecord]] = {}
        assessed_turns_by_interview: dict[str, set[str]] = {}
        for turn in turns:
            turns_by_interview.setdefault(turn.interview_id, []).append(turn)
        for assessment in (*competency_assessments, *criterion_assessments):
            assessed_turns_by_interview.setdefault(
                assessment.interview_id, set()
            ).add(assessment.turn_id)

        for interview in interviews:
            state = json.loads(interview.state_json)
            if state.get("personal_data_erased"):
                continue
            status = state.get("status", "unknown")
            interview_status_counts[status] = (
                interview_status_counts.get(status, 0) + 1
            )
            interview_turns = turns_by_interview.get(interview.id, [])
            completed_turn_ids = {
                turn.id for turn in interview_turns if turn.status == "completed"
            }
            interview_completed = _interview_fully_completed(status, interview_turns)
            if interview_completed:
                completed_interviews += 1
                if completed_turn_ids.issubset(
                    assessed_turns_by_interview.get(interview.id, set())
                ):
                    evaluated_interviews += 1

    return (
        interview_status_counts,
        completed_interviews,
        evaluated_interviews,
    )


def _interview_fully_completed(status: str, turns: list[InterviewTurnRecord]) -> bool:
    return (
        status == "completed"
        and bool(turns)
        and all(turn.status == "completed" for turn in turns)
    )


def _campaign_outcome_counts(
    session,
    campaign: RecruitmentCampaignRecord,
    application_ids: list[str],
) -> dict[str, int]:
    outcomes: dict[str, int] = {}
    if application_ids:
        outcome_rows = session.execute(
            select(RecruitmentCampaignHiringOutcomeRecord).where(
                RecruitmentCampaignHiringOutcomeRecord.organization_id
                == campaign.organization_id,
                RecruitmentCampaignHiringOutcomeRecord.campaign_id == campaign.id,
                RecruitmentCampaignHiringOutcomeRecord.application_id.in_(
                    application_ids
                ),
            )
        ).scalars()
        for item in outcome_rows:
            outcomes[item.outcome] = outcomes.get(item.outcome, 0) + 1
    return outcomes


def _campaign_analytics(session, campaign: RecruitmentCampaignRecord) -> CampaignAnalytics:
    applications, application_status_counts, screening_status_counts = (
        _campaign_applications(session, campaign)
    )
    application_ids = [item.id for item in applications]
    (
        interview_status_counts,
        completed_interviews,
        evaluated_interviews,
    ) = _campaign_interview_analytics(session, campaign, application_ids)
    interview_count = sum(interview_status_counts.values())

    return CampaignAnalytics(
        application_count=len(applications),
        application_status_counts=application_status_counts,
        screening_status_counts=screening_status_counts,
        interview_count=interview_count,
        interview_status_counts=interview_status_counts,
        completed_interviews=completed_interviews,
        interview_completion_rate=(
            round(completed_interviews / interview_count, 4)
            if interview_count
            else None
        ),
        interview_completion_denominator=interview_count,
        evaluation_complete_interviews=evaluated_interviews,
        evaluation_completion_rate=(
            round(evaluated_interviews / interview_count, 4)
            if interview_count
            else None
        ),
        evaluation_completion_denominator=interview_count,
        hiring_outcome_counts=_campaign_outcome_counts(
            session, campaign, application_ids
        ),
    )


class CampaignProgressResponse(BaseModel):
    campaign_id: str
    objective_status: str
    objective_version: int
    plan_version: int
    target_headcount: int | None
    hired_outcomes: int
    qualifying_hires: int
    rejected_outcomes: int
    withdrawn_outcomes: int
    remaining_hires: int | None
    work_counts: CampaignWorkCounts
    analytics: CampaignAnalytics
    unresolved_questions: list[str]
    application_workflows: list[CampaignApplicationWorkflow] = Field(
        default_factory=list
    )


class CampaignResponse(BaseModel):
    id: str
    organization_id: str
    owner_user_id: str
    director_hiring_brief: str
    structured_requirements: dict[str, Any]
    job_description: str | None = None
    competency_rubric: list[dict[str, Any]]
    application_form_schema: dict[str, Any]
    objective: CampaignObjective
    objective_version: int
    plan_version: int
    approved_objective_version: int | None
    approved_plan_version: int | None
    unresolved_questions: list[str]
    objective_complete: bool
    approval_state: str
    workflow_state: str
    approval_reason: str | None = None
    approval_decided_by_user_id: str | None = None
    approval_decided_at: datetime | None = None
    lifecycle_state: str = "active"
    lifecycle_reason: str | None = None
    lifecycle_changed_by_user_id: str | None = None
    lifecycle_changed_at: datetime | None = None
    cancellation_propagation_status: str | None = None
    cancellation_propagation_phase: str | None = None
    cancellation_propagation_error_code: str | None = None
    cancellation_propagation_updated_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class CandidateCampaignResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    job_description: str
    created_at: datetime


class RecruitmentCampaignService:
    CANCELLATION_BATCH_SIZE = 100

    @classmethod
    def transition_lifecycle(
        cls,
        campaign_id: str,
        context: TenantContext,
        payload: CampaignLifecycleRequest,
    ) -> CampaignResponse:
        if context.role not in {"recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(
                status_code=403,
                detail="Only recruiters or organization administrators can change campaign lifecycle",
            )
        now = datetime.now(UTC)
        reason = (
            " ".join(payload.reason.split())
            if payload.reason is not None
            else None
        )
        request_hash = hashlib.sha256(
            json.dumps(
                {"action": payload.action, "reason": reason},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        with SessionLocal.begin() as session:
            campaign = cls._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
                for_update=True,
            )
            if campaign is None:
                raise HTTPException(status_code=404, detail="Campaign not found")
            cls._assert_authorized(campaign, context)
            if (
                campaign.lifecycle_idempotency_key is not None
                and campaign.lifecycle_idempotency_key == payload.idempotency_key
                and campaign.lifecycle_request_hash != request_hash
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Lifecycle idempotency key was used for a different action",
                )
            if (
                campaign.lifecycle_idempotency_key == payload.idempotency_key
                and campaign.lifecycle_request_hash == request_hash
            ):
                if (
                    payload.action == "cancel"
                    and campaign.cancellation_propagation_status == "failed"
                ):
                    cls._requeue_cancellation_propagation(
                        session, campaign, context, now
                    )
                return cls.serialize(campaign)
            current = campaign.lifecycle_state
            target = {
                "pause": "paused",
                "resume": "active",
                "cancel": "cancelled",
            }[payload.action]
            if payload.action == "resume":
                allowed = current in {"paused"} and campaign.approval_state == "approved"
            elif payload.action == "pause":
                allowed = current == "active" and campaign.approval_state == "approved"
            else:
                allowed = current in {"active", "paused"} and campaign.approval_state in {
                    "approved",
                    "pending_review",
                }
            if current == target:
                if (
                    payload.action == "cancel"
                    and campaign.cancellation_propagation_status == "failed"
                    and campaign.lifecycle_request_hash == request_hash
                ):
                    campaign.lifecycle_idempotency_key = payload.idempotency_key
                    campaign.lifecycle_request_hash = request_hash
                    cls._requeue_cancellation_propagation(
                        session, campaign, context, now
                    )
                return cls.serialize(campaign)
            if not allowed:
                raise HTTPException(
                    status_code=409,
                    detail=f"Campaign cannot transition from {current} to {target}",
                )
            changed = session.execute(
                update(RecruitmentCampaignRecord)
                .where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignRecord.lifecycle_state == current,
                    RecruitmentCampaignRecord.approval_state
                    == campaign.approval_state,
                )
                .values(
                    lifecycle_state=target,
                    lifecycle_reason=reason,
                    lifecycle_changed_by_user_id=context.actor_user_id,
                    lifecycle_changed_at=now,
                    lifecycle_idempotency_key=payload.idempotency_key,
                    lifecycle_request_hash=request_hash,
                    updated_at=now,
                )
            )
            if changed.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Campaign lifecycle changed concurrently",
                )
            campaign.lifecycle_state = target
            campaign.lifecycle_reason = reason
            campaign.lifecycle_changed_by_user_id = context.actor_user_id
            campaign.lifecycle_changed_at = now
            campaign.lifecycle_idempotency_key = payload.idempotency_key
            campaign.lifecycle_request_hash = request_hash
            campaign.updated_at = now
            if target == "cancelled":
                campaign.approval_state = "rejected"
                campaign.workflow_state = "rejected"
                campaign.approval_reason = reason or "Campaign cancelled"
                campaign.approval_decided_by_user_id = context.actor_user_id
                campaign.approval_decided_at = now
                campaign.cancellation_propagation_status = "pending"
                campaign.cancellation_propagation_phase = CANCELLATION_PHASES[0]
                campaign.cancellation_propagation_cursor = None
                campaign.cancellation_propagation_attempt_count = 0
                campaign.cancellation_propagation_lease_token = None
                campaign.cancellation_propagation_lease_expires_at = None
                campaign.cancellation_propagation_available_at = now
                campaign.cancellation_propagation_error_code = None
                campaign.cancellation_propagation_completed_at = None
                campaign.cancellation_propagation_updated_at = now
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action=f"campaign_lifecycle_{payload.action}",
                    resource_type="recruitment_campaign",
                    resource_id=campaign.id,
                    outcome="allowed",
                    support_reason=reason,
                )
            )
            return cls.serialize(campaign)

    @classmethod
    def process_cancellation_once(
        cls, *, limit: int = 1, now: datetime | None = None
    ) -> int:
        if not 1 <= limit <= 100:
            raise ValueError("Cancellation batch limit must be between 1 and 100")
        instant = now or datetime.now(UTC)
        eligible = or_(
            and_(
                RecruitmentCampaignRecord.cancellation_propagation_status == "pending",
                or_(
                    RecruitmentCampaignRecord.cancellation_propagation_available_at.is_(None),
                    RecruitmentCampaignRecord.cancellation_propagation_available_at
                    <= instant,
                ),
            ),
            and_(
                RecruitmentCampaignRecord.cancellation_propagation_status
                == "processing",
                RecruitmentCampaignRecord.cancellation_propagation_lease_expires_at
                <= instant,
            ),
        )
        with SessionLocal() as session:
            campaign_ids = list(
                session.execute(
                    select(RecruitmentCampaignRecord.id)
                    .where(
                        RecruitmentCampaignRecord.lifecycle_state == "cancelled",
                        eligible,
                    )
                    .order_by(
                        RecruitmentCampaignRecord.cancellation_propagation_updated_at,
                        RecruitmentCampaignRecord.id,
                    )
                    .limit(limit)
                ).scalars()
            )

        processed = 0
        for campaign_id in campaign_ids:
            lease_token = str(uuid4())
            with SessionLocal.begin() as session:
                claimed = session.execute(
                    update(RecruitmentCampaignRecord)
                    .where(
                        RecruitmentCampaignRecord.id == campaign_id,
                        RecruitmentCampaignRecord.lifecycle_state == "cancelled",
                        eligible,
                    )
                    .values(
                        cancellation_propagation_status="processing",
                        cancellation_propagation_lease_token=lease_token,
                        cancellation_propagation_lease_expires_at=instant
                        + timedelta(seconds=60),
                        cancellation_propagation_updated_at=instant,
                    )
                )
                claimed_count = claimed.rowcount
            if claimed_count != 1:
                continue
            try:
                cls._process_cancellation_batch(campaign_id, lease_token, instant)
            except SQLAlchemyError as exc:
                cls._record_cancellation_failure(campaign_id, lease_token, instant)
                logger.error(
                    "Campaign cancellation propagation batch failed",
                    extra={
                        "campaign_id": campaign_id,
                        "failure_type": type(exc).__name__,
                    },
                )
            processed += 1
        return processed

    @classmethod
    def _process_cancellation_batch(
        cls, campaign_id: str, lease_token: str, now: datetime
    ) -> None:
        with SessionLocal.begin() as session:
            campaign = session.execute(
                select(RecruitmentCampaignRecord)
                .where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.lifecycle_state == "cancelled",
                    RecruitmentCampaignRecord.cancellation_propagation_status
                    == "processing",
                    RecruitmentCampaignRecord.cancellation_propagation_lease_token
                    == lease_token,
                    RecruitmentCampaignRecord.cancellation_propagation_lease_expires_at
                    > now,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if campaign is None:
                return

            phase = campaign.cancellation_propagation_phase
            if phase not in CANCELLATION_PHASES:
                raise RuntimeError("Campaign cancellation propagation phase is invalid")
            handlers = {
                "applications": cls._cancel_applications_page,
                "cv_documents": cls._cancel_cv_documents_page,
                "interviews": cls._cancel_interviews_page,
                "communications": cls._cancel_communications_page,
                "availability": cls._cancel_availability_page,
                "schedules": cls._cancel_schedules_page,
                "executions": cls._cancel_executions_page,
                "execution_steps": cls._cancel_execution_steps_page,
            }
            cursor, phase_complete, wait_until = handlers[phase](
                session,
                campaign,
                campaign.cancellation_propagation_cursor,
                now,
            )
            if phase_complete:
                next_phase = CANCELLATION_PHASES.index(phase) + 1
                campaign.cancellation_propagation_cursor = None
                if next_phase == len(CANCELLATION_PHASES):
                    campaign.cancellation_propagation_status = "completed"
                    campaign.cancellation_propagation_phase = "completed"
                    campaign.cancellation_propagation_available_at = None
                    campaign.cancellation_propagation_completed_at = now
                else:
                    campaign.cancellation_propagation_status = "pending"
                    campaign.cancellation_propagation_phase = CANCELLATION_PHASES[
                        next_phase
                    ]
                    campaign.cancellation_propagation_available_at = now
            else:
                campaign.cancellation_propagation_status = "pending"
                campaign.cancellation_propagation_cursor = cursor
                campaign.cancellation_propagation_available_at = wait_until or now
            campaign.cancellation_propagation_attempt_count = 0
            campaign.cancellation_propagation_error_code = None
            campaign.cancellation_propagation_lease_token = None
            campaign.cancellation_propagation_lease_expires_at = None
            campaign.cancellation_propagation_updated_at = now

    @classmethod
    def _record_cancellation_failure(
        cls, campaign_id: str, lease_token: str, now: datetime
    ) -> None:
        with SessionLocal.begin() as session:
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.cancellation_propagation_status
                    == "processing",
                    RecruitmentCampaignRecord.cancellation_propagation_lease_token
                    == lease_token,
                )
            ).scalar_one_or_none()
            if campaign is None:
                return
            attempt = campaign.cancellation_propagation_attempt_count + 1
            campaign.cancellation_propagation_attempt_count = attempt
            campaign.cancellation_propagation_error_code = "database_error"
            campaign.cancellation_propagation_status = (
                "failed" if attempt >= CANCELLATION_MAX_FAILURES else "pending"
            )
            if campaign.cancellation_propagation_status == "pending":
                delay = min(
                    CANCELLATION_RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
                    CANCELLATION_RETRY_MAX_SECONDS,
                )
                campaign.cancellation_propagation_available_at = now + timedelta(
                    seconds=delay
                )
            else:
                campaign.cancellation_propagation_available_at = None
            campaign.cancellation_propagation_lease_token = None
            campaign.cancellation_propagation_lease_expires_at = None
            campaign.cancellation_propagation_updated_at = now

    @staticmethod
    def _requeue_cancellation_propagation(
        session,
        campaign: RecruitmentCampaignRecord,
        context: TenantContext,
        now: datetime,
    ) -> None:
        campaign.cancellation_propagation_status = "pending"
        campaign.cancellation_propagation_attempt_count = 0
        campaign.cancellation_propagation_available_at = now
        campaign.cancellation_propagation_error_code = None
        campaign.cancellation_propagation_lease_token = None
        campaign.cancellation_propagation_lease_expires_at = None
        campaign.cancellation_propagation_updated_at = now
        session.add(
            AccessAuditRecord(
                actor_user_id=context.actor_user_id,
                organization_id=context.organization_id,
                requested_organization_id=context.organization_id,
                action="campaign_cancellation_propagation_retried",
                resource_type="recruitment_campaign",
                resource_id=campaign.id,
                outcome="allowed",
                support_reason=context.support_reason,
            )
        )

    @classmethod
    def _campaign_page(cls, session, model, campaign, cursor: str | None):
        query = select(model).where(
            model.organization_id == campaign.organization_id,
            model.campaign_id == campaign.id,
        )
        if cursor is not None:
            query = query.where(model.id > cursor)
        return list(
            session.execute(
                query.order_by(model.id)
                .limit(cls.CANCELLATION_BATCH_SIZE)
                .with_for_update()
            ).scalars()
        )

    @classmethod
    def _cancel_applications_page(cls, session, campaign, cursor, now):
        rows = cls._campaign_page(
            session, RecruitmentApplicationRecord, campaign, cursor
        )
        if not rows:
            return cursor, True, None
        outcome_application_ids = set(
            session.execute(
                select(RecruitmentCampaignHiringOutcomeRecord.application_id).where(
                    RecruitmentCampaignHiringOutcomeRecord.organization_id
                    == campaign.organization_id,
                    RecruitmentCampaignHiringOutcomeRecord.campaign_id
                    == campaign.id,
                    RecruitmentCampaignHiringOutcomeRecord.application_id.in_(
                        [row.id for row in rows]
                    ),
                )
            ).scalars()
        )
        for application in rows:
            if (
                application.id in outcome_application_ids
                or application.status in {"withdrawn", "cancelled"}
            ):
                continue
            if application.status in {
                "pending",
                "running",
                "retryable_failure",
                "needs_review",
                "needs_attention",
                "failed",
            }:
                application.status = "cancelled"
                application.available_at = None
                application.lease_token = None
                application.lease_expires_at = None
                application.failure_code = "campaign_cancelled"
                application.failure_message = campaign.lifecycle_reason
                application.updated_at = now
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_cv_documents_page(cls, session, campaign, cursor, now):
        application_ids = select(RecruitmentApplicationRecord.id).where(
            RecruitmentApplicationRecord.organization_id == campaign.organization_id,
            RecruitmentApplicationRecord.campaign_id == campaign.id,
        )
        query = select(CandidateCVDocumentRecord).where(
            CandidateCVDocumentRecord.organization_id == campaign.organization_id,
            CandidateCVDocumentRecord.application_id.in_(application_ids),
        )
        if cursor is not None:
            query = query.where(CandidateCVDocumentRecord.id > cursor)
        rows = list(
            session.execute(
                query.order_by(CandidateCVDocumentRecord.id).limit(
                    cls.CANCELLATION_BATCH_SIZE
                )
            ).scalars()
        )
        if not rows:
            return cursor, True, None
        for document in rows:
            if document.parse_status in {
                "pending",
                "queued",
                "processing",
                "ocr_required",
                "partially_processed",
            }:
                document.parse_status = "cancelled"
                document.parse_error_code = "campaign_cancelled"
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_interviews_page(cls, session, campaign, cursor, now):
        rows = cls._campaign_page(session, InterviewRecord, campaign, cursor)
        if not rows:
            return cursor, True, None
        for interview in rows:
            try:
                state = json.loads(interview.state_json)
            except (TypeError, json.JSONDecodeError):
                state = {}
            if isinstance(state, dict) and state.get("status") == "active":
                state["status"] = "cancelled"
                state["evaluation_status"] = "stale"
                interview.evaluation_status = "stale"
                interview.state_json = json.dumps(state)
                interview.updated_at = now
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_communications_page(cls, session, campaign, cursor, now):
        rows = cls._campaign_page(
            session, CandidateCommunicationRecord, campaign, cursor
        )
        if not rows:
            return cursor, True, None
        last_id = cursor
        for communication in rows:
            if communication.status == "sending":
                lease_expires_at = communication.lease_expires_at
                if lease_expires_at is not None:
                    if lease_expires_at.tzinfo is None:
                        lease_expires_at = lease_expires_at.replace(tzinfo=UTC)
                    if lease_expires_at > now:
                        return last_id, False, lease_expires_at
                communication.status = "needs_attention"
                communication.delivery_status = "unknown"
                communication.failure_code = "delivery_outcome_unknown"
                communication.available_at = None
                communication.lease_token = None
                communication.lease_expires_at = None
                communication.updated_at = now
            elif communication.status not in {
                "sent",
                "delivered",
                "simulated",
                "cancelled",
                "rejected",
            } and not (
                communication.status == "needs_attention"
                and communication.delivery_status == "unknown"
            ):
                communication.status = "cancelled"
                communication.delivery_status = None
                communication.available_at = None
                communication.lease_token = None
                communication.lease_expires_at = None
                communication.updated_at = now
            last_id = communication.id
        return last_id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_availability_page(cls, session, campaign, cursor, now):
        rows = cls._campaign_page(
            session, CandidateAvailabilityRequestRecord, campaign, cursor
        )
        if not rows:
            return cursor, True, None
        for availability in rows:
            if availability.status in {"pending_response", "responded", "reviewed"}:
                availability.status = "cancelled"
                availability.updated_at = now
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_schedules_page(cls, session, campaign, cursor, now):
        rows = cls._campaign_page(session, InterviewScheduleRecord, campaign, cursor)
        if not rows:
            return cursor, True, None
        for schedule in rows:
            completed_state = session.execute(
                select(InterviewRecord.state_json).where(
                    InterviewRecord.organization_id == campaign.organization_id,
                    InterviewRecord.schedule_id == schedule.id,
                )
            ).scalar_one_or_none()
            if completed_state is not None:
                try:
                    state = json.loads(completed_state)
                    if isinstance(state, dict) and state.get("status") == "completed":
                        continue
                except (TypeError, json.JSONDecodeError):
                    pass
            if schedule.status in {
                "proposed",
                "pending_confirmation",
                "reschedule_pending",
                "confirmed_internal",
            }:
                schedule.status = "cancelled"
                schedule.cancellation_reason = "campaign_cancelled"
                schedule.reservation_token = None
                schedule.version += 1
                schedule.updated_at = now
                session.execute(
                    delete(InterviewScheduleReservationRecord).where(
                        InterviewScheduleReservationRecord.organization_id
                        == campaign.organization_id,
                        InterviewScheduleReservationRecord.schedule_id == schedule.id,
                    )
                )
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_executions_page(cls, session, campaign, cursor, now):
        rows = cls._campaign_page(
            session, RecruitmentCampaignExecutionRecord, campaign, cursor
        )
        if not rows:
            return cursor, True, None
        for execution in rows:
            if execution.status not in {"completed", "cancelled"}:
                execution.status = "cancelled"
                execution.failure_code = "campaign_cancelled"
                execution.failure_message = campaign.lifecycle_reason
                execution.completed_at = now
                execution.available_at = None
                execution.lease_token = None
                execution.lease_expires_at = None
                execution.updated_at = now
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @classmethod
    def _cancel_execution_steps_page(cls, session, campaign, cursor, now):
        execution_ids = select(RecruitmentCampaignExecutionRecord.id).where(
            RecruitmentCampaignExecutionRecord.organization_id
            == campaign.organization_id,
            RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
        )
        query = select(RecruitmentCampaignExecutionStepRecord).where(
            RecruitmentCampaignExecutionStepRecord.execution_id.in_(execution_ids)
        )
        if cursor is not None:
            query = query.where(RecruitmentCampaignExecutionStepRecord.id > cursor)
        rows = list(
            session.execute(
                query.order_by(RecruitmentCampaignExecutionStepRecord.id).limit(
                    cls.CANCELLATION_BATCH_SIZE
                )
            ).scalars()
        )
        if not rows:
            return cursor, True, None
        for step in rows:
            if step.status not in {"completed", "failed", "cancelled", "skipped"}:
                step.status = "cancelled"
                step.failure_code = "campaign_cancelled"
                step.failure_message = campaign.lifecycle_reason
                step.completed_at = now
                step.updated_at = now
        return rows[-1].id, len(rows) < cls.CANCELLATION_BATCH_SIZE, None

    @staticmethod
    def _audit_approval(
        session,
        campaign: RecruitmentCampaignRecord,
        context: TenantContext,
        decision: str,
    ) -> None:
        session.add(
            AccessAuditRecord(
                actor_user_id=context.actor_user_id,
                organization_id=campaign.organization_id,
                requested_organization_id=campaign.organization_id,
                action=f"campaign_{decision}",
                resource_type="recruitment_campaign",
                resource_id=campaign.id,
                outcome="allowed",
                support_reason=context.support_reason,
            )
        )

    @staticmethod
    def create_campaign(
        organization_id: str,
        owner_user_id: str,
        payload: CampaignCreate,
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            record = RecruitmentCampaignRecord(
                organization_id=organization_id,
                owner_user_id=owner_user_id,
                director_hiring_brief=payload.director_hiring_brief,
                structured_requirements_json=json.dumps(payload.structured_requirements or {}),
                job_description=payload.job_description,
                competency_rubric_json=json.dumps(payload.competency_rubric or []),
                application_form_schema_json=json.dumps(payload.application_form_schema or {}),
                objective_json=(payload.objective or CampaignObjective()).model_dump_json(),
                objective_version=1,
                plan_version=1,
                approval_state="draft",
                workflow_state="brief_created",
            )
            session.add(record)
            session.flush()
            return record

    @staticmethod
    def _load_campaign(
        session,
        campaign_id: str,
        organization_id: str | None = None,
        *,
        for_update: bool = False,
    ):
        query = select(RecruitmentCampaignRecord).where(RecruitmentCampaignRecord.id == campaign_id)
        if organization_id is not None:
            query = query.where(RecruitmentCampaignRecord.organization_id == organization_id)
        if for_update:
            query = query.with_for_update()
        return session.execute(query).scalar_one_or_none()

    @staticmethod
    def _normalize_approval_reason(reason: str | None) -> str | None:
        if reason is None:
            return None
        cleaned = reason.strip()
        return cleaned or None

    @staticmethod
    def _objective(campaign: RecruitmentCampaignRecord) -> CampaignObjective:
        return CampaignObjective.model_validate_json(campaign.objective_json or "{}")

    @classmethod
    def _objective_complete(cls, campaign: RecruitmentCampaignRecord) -> bool:
        return cls._objective(campaign).is_complete(
            json.loads(campaign.competency_rubric_json or "[]")
        )

    @staticmethod
    def approval_is_current(campaign: RecruitmentCampaignRecord) -> bool:
        return (
            campaign.approval_state == "approved"
            and campaign.lifecycle_state == "active"
            and campaign.approved_objective_version == campaign.objective_version
            and campaign.approved_plan_version == campaign.plan_version
        )

    @staticmethod
    def _bump_plan_version(campaign: RecruitmentCampaignRecord) -> None:
        campaign.plan_version += 1

    @staticmethod
    def _mark_linked_evaluations_stale(
        session,
        campaign: RecruitmentCampaignRecord,
    ) -> None:
        interviews = session.execute(
            select(InterviewRecord).where(
                InterviewRecord.organization_id == campaign.organization_id,
                InterviewRecord.campaign_id == campaign.id,
            )
        ).scalars().all()
        for interview in interviews:
            interview.evaluation_status = "stale"
            try:
                state = json.loads(interview.state_json)
            except (TypeError, json.JSONDecodeError):
                state = {}
            if not isinstance(state, dict):
                state = {}
            state["evaluation_status"] = "stale"
            interview.state_json = json.dumps(state)

    @staticmethod
    def _record_approval_decision(
        session,
        campaign: RecruitmentCampaignRecord,
        context: TenantContext,
        decision: str,
        reason: str | None,
        decided_at: datetime,
    ) -> None:
        session.add(
            RecruitmentCampaignApprovalRecord(
                id=str(uuid4()),
                organization_id=campaign.organization_id,
                campaign_id=campaign.id,
                objective_version=campaign.objective_version,
                plan_version=campaign.plan_version,
                decision=decision,
                decided_by_user_id=context.actor_user_id,
                decided_at=decided_at,
                reason=reason,
            )
        )

    @staticmethod
    def _assert_authorized(
        campaign: RecruitmentCampaignRecord,
        context: TenantContext,
        *,
        allow_owner_only: bool = False,
    ) -> None:
        if context.is_platform_admin:
            return
        if context.role == "org_admin" and campaign.organization_id == context.organization_id:
            return
        if context.role == "recruiter" and campaign.organization_id == context.organization_id:
            if allow_owner_only:
                if campaign.owner_user_id != context.actor_user_id:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Campaign access denied")
            return
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")

    @staticmethod
    def get_campaign(campaign_id: str, context: TenantContext) -> RecruitmentCampaignRecord:
        with SessionLocal() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            return campaign

    @staticmethod
    def list_campaigns(context: TenantContext) -> list[RecruitmentCampaignRecord]:
        with SessionLocal() as session:
            query = select(RecruitmentCampaignRecord).where(
                RecruitmentCampaignRecord.organization_id == context.organization_id,
            )
            if context.role == "recruiter":
                query = query.where(RecruitmentCampaignRecord.owner_user_id == context.actor_user_id)
            campaigns = session.execute(query.order_by(RecruitmentCampaignRecord.created_at.desc())).scalars().all()
            return list(campaigns)

    @staticmethod
    def list_candidate_campaigns(
        context: TenantContext,
    ) -> list[CandidateCampaignResponse]:
        if context.role != "candidate":
            raise HTTPException(status_code=403, detail="Candidate access required")
        with SessionLocal() as session:
            campaigns = session.execute(
                select(RecruitmentCampaignRecord)
                .where(
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignRecord.approval_state == "approved",
                    RecruitmentCampaignRecord.job_description.is_not(None),
                )
                .order_by(RecruitmentCampaignRecord.created_at.desc())
            ).scalars()
            return [
                CandidateCampaignResponse(
                    id=campaign.id,
                    job_description=campaign.job_description or "",
                    created_at=campaign.created_at,
                )
                for campaign in campaigns
                if RecruitmentCampaignService.approval_is_current(campaign)
            ]

    @staticmethod
    def update_campaign(
        campaign_id: str,
        context: TenantContext,
        payload: CampaignUpdate,
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if campaign.approval_state != "draft":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Campaign plans cannot be edited after they are submitted for approval",
                )

            changed = False
            if payload.director_hiring_brief is not None:
                changed = changed or campaign.director_hiring_brief != payload.director_hiring_brief
                campaign.director_hiring_brief = payload.director_hiring_brief
            if payload.structured_requirements is not None:
                changed = changed or campaign.structured_requirements_json != json.dumps(payload.structured_requirements)
                campaign.structured_requirements_json = json.dumps(payload.structured_requirements)
            if payload.job_description is not None:
                changed = changed or campaign.job_description != payload.job_description
                campaign.job_description = payload.job_description
            if payload.competency_rubric is not None:
                changed = changed or campaign.competency_rubric_json != json.dumps(payload.competency_rubric)
                campaign.competency_rubric_json = json.dumps(payload.competency_rubric)
            if payload.application_form_schema is not None:
                changed = changed or campaign.application_form_schema_json != json.dumps(payload.application_form_schema)
                campaign.application_form_schema_json = json.dumps(payload.application_form_schema)
            if payload.approval_reason is not None:
                campaign.approval_reason = RecruitmentCampaignService._normalize_approval_reason(payload.approval_reason)
            if changed:
                RecruitmentCampaignService._bump_plan_version(campaign)
            campaign.updated_at = datetime.now(UTC)
            return campaign

    @classmethod
    def update_objective(
        cls,
        campaign_id: str,
        context: TenantContext,
        payload: CampaignObjectiveUpdate,
        *,
        audit_action: str = "campaign_objective_updated",
    ) -> RecruitmentCampaignRecord:
        objective_json = payload.objective.model_dump_json()
        request_hash = hashlib.sha256(objective_json.encode("utf-8")).hexdigest()
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            campaign = cls._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
                for_update=True,
            )
            if campaign is None:
                raise HTTPException(status_code=404, detail="Campaign not found")
            cls._assert_authorized(campaign, context)
            if (
                campaign.objective_update_idempotency_key == payload.idempotency_key
            ):
                if campaign.objective_update_request_hash != request_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency key was used for a different objective update",
                    )
                return campaign
            if campaign.objective_version != payload.expected_version:
                raise HTTPException(
                    status_code=409,
                    detail="Campaign objective version is stale",
                )
            if campaign.approval_state == "pending_review":
                raise HTTPException(
                    status_code=409,
                    detail="Withdraw the pending approval request before changing the objective",
                )

            was_approved = campaign.approval_state == "approved"
            values: dict[str, Any] = {
                "objective_json": objective_json,
                "objective_version": campaign.objective_version + 1,
                "objective_update_idempotency_key": payload.idempotency_key,
                "objective_update_request_hash": request_hash,
                "updated_at": now,
            }
            if was_approved or campaign.approval_state == "rejected":
                values.update(
                    approval_state="draft",
                    workflow_state="brief_created",
                    approval_reason=None,
                    approval_decided_by_user_id=None,
                    approval_decided_at=None,
                    approved_objective_version=None,
                    approved_plan_version=None,
                )
            changed = session.execute(
                update(RecruitmentCampaignRecord)
                .where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignRecord.objective_version
                    == payload.expected_version,
                )
                .values(**values)
            )
            if changed.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Campaign objective changed concurrently",
                )
            cls._mark_linked_evaluations_stale(session, campaign)
            if was_approved:
                session.execute(
                    update(RecruitmentCampaignExecutionRecord)
                    .where(
                        RecruitmentCampaignExecutionRecord.campaign_id
                        == campaign_id,
                        RecruitmentCampaignExecutionRecord.organization_id
                        == context.organization_id,
                        RecruitmentCampaignExecutionRecord.workflow_type
                        == CAMPAIGN_LIFECYCLE_WORKFLOW,
                        RecruitmentCampaignExecutionRecord.status.in_(
                            ("pending", "running", "retryable_failure", "waiting_for_approval")
                        ),
                    )
                    .values(
                        status="needs_attention",
                        failure_code="objective_changed_requires_reapproval",
                        failure_message=(
                            "The campaign objective changed; review and approve the "
                            "updated plan before execution."
                        ),
                        lease_token=None,
                        lease_expires_at=None,
                        available_at=None,
                        updated_at=now,
                    )
                )
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=campaign.organization_id,
                    requested_organization_id=campaign.organization_id,
                    action=audit_action,
                    resource_type="recruitment_campaign",
                    resource_id=campaign.id,
                    outcome="allowed",
                    support_reason=context.support_reason,
                )
            )
            session.flush()
            session.refresh(campaign)
            return campaign

    @classmethod
    def resolve_clarification(
        cls,
        campaign_id: str,
        clarification_id: str,
        context: TenantContext,
        payload: CampaignClarificationResolution,
    ) -> RecruitmentCampaignRecord:
        campaign = cls.get_campaign(campaign_id, context)
        if campaign.objective_update_idempotency_key == payload.idempotency_key:
            current_objective = cls._objective(campaign)
            resolved = next(
                (
                    item
                    for item in current_objective.clarifications
                    if item.id == clarification_id
                ),
                None,
            )
            current_hash = hashlib.sha256(
                current_objective.model_dump_json().encode("utf-8")
            ).hexdigest()
            if (
                resolved is not None
                and resolved.answer == payload.answer
                and campaign.objective_update_request_hash == current_hash
            ):
                return campaign
            raise HTTPException(
                status_code=409,
                detail="Idempotency key was used for a different clarification update",
            )
        if campaign.objective_version != payload.expected_version:
            raise HTTPException(status_code=409, detail="Campaign objective version is stale")
        objective = cls._objective(campaign)
        clarification = next(
            (item for item in objective.clarifications if item.id == clarification_id),
            None,
        )
        if clarification is None:
            raise HTTPException(status_code=404, detail="Clarification not found")
        if clarification.answer is not None:
            if clarification.answer == payload.answer:
                return campaign
            raise HTTPException(status_code=409, detail="Clarification is already resolved")
        objective.clarifications = [
            item.model_copy(update={"answer": payload.answer})
            if item.id == clarification_id
            else item
            for item in objective.clarifications
        ]
        return cls.update_objective(
            campaign_id,
            context,
            CampaignObjectiveUpdate(
                expected_version=payload.expected_version,
                idempotency_key=payload.idempotency_key,
                objective=objective,
            ),
            audit_action="campaign_objective_clarification_resolved",
        )

    @classmethod
    def get_objective(
        cls, campaign_id: str, context: TenantContext
    ) -> tuple[CampaignObjective, int, list[str]]:
        campaign = cls.get_campaign(campaign_id, context)
        objective = cls._objective(campaign)
        return objective, campaign.objective_version, objective.unresolved_questions()

    @staticmethod
    def set_requirements(
        campaign_id: str,
        context: TenantContext,
        structured_requirements: dict[str, Any],
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if campaign.workflow_state != "brief_created":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Requirements can only be set while the brief is open")
            serialized = json.dumps(structured_requirements)
            if campaign.structured_requirements_json != serialized:
                campaign.structured_requirements_json = serialized
                RecruitmentCampaignService._bump_plan_version(campaign)
            campaign.workflow_state = "requirements_defined"
            campaign.updated_at = datetime.now(UTC)
            return campaign

    @staticmethod
    def set_job_description(
        campaign_id: str,
        context: TenantContext,
        job_description: str,
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if campaign.workflow_state != "requirements_defined":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Job description can only be added after requirements are defined")
            if campaign.job_description != job_description:
                campaign.job_description = job_description
                RecruitmentCampaignService._bump_plan_version(campaign)
            campaign.workflow_state = "job_description_ready"
            campaign.updated_at = datetime.now(UTC)
            return campaign

    @staticmethod
    def set_competency_rubric(
        campaign_id: str,
        context: TenantContext,
        competency_rubric: list[dict[str, Any]],
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if campaign.workflow_state != "job_description_ready":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Competency rubric can only be added after the job description is ready")
            serialized = json.dumps(competency_rubric)
            if campaign.competency_rubric_json != serialized:
                campaign.competency_rubric_json = serialized
                RecruitmentCampaignService._bump_plan_version(campaign)
                RecruitmentCampaignService._mark_linked_evaluations_stale(
                    session,
                    campaign,
                )
            campaign.workflow_state = "rubric_ready"
            campaign.updated_at = datetime.now(UTC)
            return campaign

    @staticmethod
    def set_application_form_schema(
        campaign_id: str,
        context: TenantContext,
        application_form_schema: dict[str, Any],
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if campaign.workflow_state != "rubric_ready":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Application form schema can only be added after the rubric is ready")
            serialized = json.dumps(application_form_schema)
            if campaign.application_form_schema_json != serialized:
                campaign.application_form_schema_json = serialized
                RecruitmentCampaignService._bump_plan_version(campaign)
            campaign.workflow_state = "application_form_ready"
            campaign.updated_at = datetime.now(UTC)
            return campaign

    @staticmethod
    def submit_for_approval(
        campaign_id: str,
        context: TenantContext,
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if campaign.workflow_state != "application_form_ready":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Campaign must be ready for approval before submission")
            if not RecruitmentCampaignService._objective_complete(campaign):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "message": "Campaign objective and screening criteria are incomplete",
                        "unresolved_questions": RecruitmentCampaignService._objective(
                            campaign
                        ).unresolved_questions(),
                    },
                )
            campaign.approval_state = "pending_review"
            campaign.workflow_state = "pending_approval"
            campaign.approval_reason = None
            campaign.updated_at = datetime.now(UTC)
            RecruitmentCampaignService._audit_approval(
                session, campaign, context, "submitted_for_approval"
            )
            return campaign

    @staticmethod
    def approve(
        campaign_id: str,
        context: TenantContext,
        approval_reason: str | None = None,
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if context.role not in {"org_admin", "platform_admin"}:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only organization administrators can approve campaigns")
            if campaign.workflow_state != "pending_approval":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Campaign must be pending approval before it can be approved")
            if not RecruitmentCampaignService._objective_complete(campaign):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Campaign objective and screening criteria must be complete before approval",
                )
            campaign.approval_state = "approved"
            campaign.workflow_state = "approved"
            campaign.approval_reason = RecruitmentCampaignService._normalize_approval_reason(approval_reason)
            campaign.approval_decided_by_user_id = context.actor_user_id
            campaign.approval_decided_at = datetime.now(UTC)
            campaign.approved_objective_version = campaign.objective_version
            campaign.approved_plan_version = campaign.plan_version
            campaign.updated_at = campaign.approval_decided_at
            execution = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                    RecruitmentCampaignExecutionRecord.status == "waiting_for_approval",
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == CAMPAIGN_LIFECYCLE_WORKFLOW,
                )
            ).scalar_one_or_none()
            if execution is not None:
                execution.status = "pending"
                execution.updated_at = campaign.approval_decided_at
            RecruitmentCampaignService._audit_approval(
                session, campaign, context, "approved"
            )
            RecruitmentCampaignService._record_approval_decision(
                session,
                campaign,
                context,
                "approved",
                campaign.approval_reason,
                campaign.approval_decided_at,
            )
            return campaign

    @staticmethod
    def reject(
        campaign_id: str,
        context: TenantContext,
        approval_reason: str | None = None,
    ) -> RecruitmentCampaignRecord:
        with SessionLocal.begin() as session:
            campaign = RecruitmentCampaignService._load_campaign(
                session,
                campaign_id,
                organization_id=context.organization_id,
            )
            if campaign is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if context.role not in {"org_admin", "platform_admin"}:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only organization administrators can reject campaigns")
            if campaign.workflow_state != "pending_approval":
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Campaign must be pending approval before it can be rejected")
            campaign.approval_state = "rejected"
            campaign.workflow_state = "rejected"
            campaign.approval_reason = RecruitmentCampaignService._normalize_approval_reason(approval_reason)
            campaign.approval_decided_by_user_id = context.actor_user_id
            campaign.approval_decided_at = datetime.now(UTC)
            campaign.approved_objective_version = None
            campaign.approved_plan_version = None
            campaign.updated_at = campaign.approval_decided_at
            execution = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                    RecruitmentCampaignExecutionRecord.status == "waiting_for_approval",
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == CAMPAIGN_LIFECYCLE_WORKFLOW,
                )
            ).scalar_one_or_none()
            if execution is not None:
                execution.status = "needs_attention"
                execution.failure_code = "plan_rejected"
                execution.failure_message = (
                    "The generated plan was rejected; revise the campaign before starting "
                    "a new execution."
                )
                execution.updated_at = campaign.approval_decided_at
            RecruitmentCampaignService._audit_approval(
                session, campaign, context, "rejected"
            )
            RecruitmentCampaignService._record_approval_decision(
                session,
                campaign,
                context,
                "rejected",
                campaign.approval_reason,
                campaign.approval_decided_at,
            )
            return campaign

    @classmethod
    def record_hiring_outcome(
        cls,
        campaign_id: str,
        application_id: str,
        context: TenantContext,
        payload: CampaignHiringOutcomeRequest,
    ) -> CampaignHiringOutcomeResponse:
        if payload.outcome == "hired" and context.role not in {
            "org_admin",
            "platform_admin",
        }:
            raise HTTPException(
                status_code=403,
                detail="Only an organization administrator can confirm a hire",
            )
        cls._require_outcome_role(context)
        request_data = payload.model_dump(mode="json", exclude={"idempotency_key"})
        request_hash = hashlib.sha256(
            json.dumps(request_data, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        now = datetime.now(UTC)
        try:
            with SessionLocal.begin() as session:
                campaign = cls._load_campaign(
                    session,
                    campaign_id,
                    organization_id=context.organization_id,
                    for_update=True,
                )
                if campaign is None:
                    raise HTTPException(status_code=404, detail="Campaign not found")
                cls._assert_authorized(campaign, context)
                prior = session.execute(
                    select(RecruitmentCampaignHiringOutcomeRecord).where(
                        RecruitmentCampaignHiringOutcomeRecord.organization_id
                        == context.organization_id,
                        RecruitmentCampaignHiringOutcomeRecord.idempotency_key
                        == payload.idempotency_key,
                    )
                ).scalar_one_or_none()
                if prior is not None:
                    if (
                        prior.request_hash != request_hash
                        or prior.campaign_id != campaign_id
                        or prior.application_id != application_id
                    ):
                        raise HTTPException(
                            status_code=409,
                            detail="Idempotency key was used for a different hiring outcome",
                        )
                    return cls._serialize_outcome(prior)
                if not cls.approval_is_current(campaign) or not cls._objective_complete(
                    campaign
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="A current approved campaign objective is required",
                    )
                application = session.execute(
                    select(RecruitmentApplicationRecord).where(
                        RecruitmentApplicationRecord.id == application_id,
                        RecruitmentApplicationRecord.campaign_id == campaign_id,
                        RecruitmentApplicationRecord.organization_id
                        == context.organization_id,
                    ).with_for_update()
                ).scalar_one_or_none()
                if application is None:
                    raise HTTPException(status_code=404, detail="Application not found")
                if application.review_status != "reviewed":
                    raise HTTPException(
                        status_code=409,
                        detail="Application screening must be reviewed before recording an outcome",
                    )
                if application.status in {"withdrawn", "cancelled"}:
                    raise HTTPException(
                        status_code=409,
                        detail="A withdrawn or cancelled application cannot receive a hiring outcome",
                    )
                existing_application_outcome = session.execute(
                    select(RecruitmentCampaignHiringOutcomeRecord).where(
                        RecruitmentCampaignHiringOutcomeRecord.organization_id
                        == context.organization_id,
                        RecruitmentCampaignHiringOutcomeRecord.campaign_id
                        == campaign_id,
                        RecruitmentCampaignHiringOutcomeRecord.application_id
                        == application_id,
                    )
                ).scalar_one_or_none()
                if existing_application_outcome is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="A hiring outcome already exists for this application",
                    )
                if payload.outcome in {"hired", "rejected"}:
                    interview = session.execute(
                        select(InterviewRecord).where(
                            InterviewRecord.organization_id
                            == context.organization_id,
                            InterviewRecord.application_id == application_id,
                        )
                    ).scalar_one_or_none()
                    if payload.outcome == "hired" and interview is None:
                        raise HTTPException(
                            status_code=409,
                            detail="A completed interview is required before a hire outcome",
                        )
                    if interview is not None:
                        interview_state = json.loads(interview.state_json)
                        if (
                            not isinstance(interview_state, dict)
                            or interview_state.get("status") != "completed"
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail="A completed interview is required before an interview outcome",
                            )
                        completed_turns = session.execute(
                            select(InterviewTurnRecord.id).where(
                                InterviewTurnRecord.interview_id == interview.id,
                                InterviewTurnRecord.status != "completed",
                            ).limit(1)
                        ).scalar_one_or_none()
                        if completed_turns is not None:
                            raise HTTPException(
                                status_code=409,
                                detail="Every interview turn must be completed before an interview outcome",
                            )
                        if interview.evaluation_status != "finalized":
                            raise HTTPException(
                                status_code=409,
                                detail="Finalized interview evaluation is required before an interview outcome",
                            )
                        if (
                            interview.objective_version
                            != campaign.approved_objective_version
                            or interview.plan_version
                            != campaign.approved_plan_version
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail="Interview evaluation is stale relative to the campaign",
                            )
                record = RecruitmentCampaignHiringOutcomeRecord(
                    id=str(uuid4()),
                    organization_id=campaign.organization_id,
                    campaign_id=campaign.id,
                    application_id=application.id,
                    objective_version=campaign.objective_version,
                    plan_version=campaign.plan_version,
                    outcome=payload.outcome,
                    criteria_satisfied=payload.criteria_satisfied,
                    idempotency_key=payload.idempotency_key,
                    request_hash=request_hash,
                    reason=payload.reason,
                    decided_by_user_id=context.actor_user_id,
                    decided_at=now,
                )
                session.add(record)
                session.flush()
                candidate = session.execute(
                    select(CandidateRecord).where(
                        CandidateRecord.organization_id == context.organization_id,
                        CandidateRecord.id == application.candidate_id,
                    )
                ).scalar_one_or_none()
                if candidate is not None and payload.outcome in {"hired", "rejected"}:
                    communication_key = f"outcome:{record.id}"
                    existing = session.execute(
                        select(CandidateCommunicationRecord).where(
                            CandidateCommunicationRecord.organization_id
                            == context.organization_id,
                            CandidateCommunicationRecord.idempotency_key
                            == communication_key,
                        )
                    ).scalar_one_or_none()
                    if existing is None:
                        from string import Template

                        reference = f"campaign-{campaign.id[:8]}"
                        values = {
                            "candidate_name": candidate.name,
                            "campaign_reference": reference,
                        }
                        if payload.outcome == "hired":
                            template_type = "interview_completion"
                            subject_template = "Application update - ${campaign_reference}"
                            body_template = (
                                "Hello ${candidate_name},\\n\\n"
                                "We are pleased to confirm that you have been selected for "
                                "${campaign_reference}.\\n"
                            )
                        else:
                            template_type = "rejection_notification"
                            subject_template = "Application status - ${campaign_reference}"
                            body_template = (
                                "Hello ${candidate_name},\\n\\n"
                                "The recruitment team has completed the review of "
                                "${campaign_reference}. Please contact the team if you "
                                "have questions.\\n"
                            )
                        communication = CandidateCommunicationRecord(
                            id=str(uuid4()),
                            organization_id=context.organization_id,
                            campaign_id=campaign.id,
                            application_id=application.id,
                            idempotency_key=communication_key,
                            request_hash=record.request_hash,
                            template_type=template_type,
                            template_version="outcome-v1",
                            template_snapshot_json=json.dumps(
                                {
                                    "subject_template": subject_template,
                                    "body_template": body_template,
                                    "variables": ["candidate_name", "campaign_reference"],
                                    "outcome_id": record.id,
                                },
                                sort_keys=True,
                            ),
                            recipient_email=candidate.email,
                            subject=Template(subject_template).substitute(values).strip(),
                            body=Template(body_template).substitute(values).strip(),
                            status="draft",
                            created_by_user_id=context.actor_user_id,
                            attempt_count=0,
                            max_attempts=3,
                            created_at=now,
                            updated_at=now,
                        )
                        session.add(communication)
                        session.flush()
                        session.add(
                            CandidateCommunicationEventRecord(
                                id=str(uuid4()),
                                organization_id=context.organization_id,
                                communication_id=communication.id,
                                actor_user_id=context.actor_user_id,
                                event_type="communication_draft_created",
                                outcome="created",
                                details_json=json.dumps(
                                    {
                                        "from_status": None,
                                        "to_status": "draft",
                                        "outcome_id": record.id,
                                    },
                                    sort_keys=True,
                                ),
                                created_at=now,
                            )
                        )
                for communication in session.execute(
                    select(CandidateCommunicationRecord).where(
                        CandidateCommunicationRecord.organization_id
                        == context.organization_id,
                        CandidateCommunicationRecord.application_id
                        == application_id,
                    )
                ).scalars():
                    if communication.idempotency_key.startswith("outcome:"):
                        continue
                    if communication.status not in {
                        "sent",
                        "delivered",
                        "simulated",
                        "cancelled",
                        "rejected",
                    }:
                        communication.status = "cancelled"
                        communication.delivery_status = None
                        communication.available_at = None
                        communication.lease_token = None
                        communication.lease_expires_at = None
                        communication.updated_at = now
                for schedule in session.execute(
                    select(InterviewScheduleRecord).where(
                        InterviewScheduleRecord.organization_id
                        == context.organization_id,
                        InterviewScheduleRecord.application_id
                        == application_id,
                    )
                ).scalars():
                    if schedule.status in {
                        "proposed",
                        "pending_confirmation",
                        "reschedule_pending",
                    }:
                        schedule.status = "cancelled"
                        schedule.cancellation_reason = (
                            f"application_outcome_{payload.outcome}"
                        )
                        schedule.reservation_token = None
                        schedule.version += 1
                        schedule.updated_at = now
                session.add(
                    AccessAuditRecord(
                        actor_user_id=context.actor_user_id,
                        organization_id=campaign.organization_id,
                        requested_organization_id=campaign.organization_id,
                        action=f"campaign_candidate_{payload.outcome}",
                        resource_type="recruitment_application",
                        resource_id=application.id,
                        outcome="allowed",
                        support_reason=context.support_reason,
                    )
                )
                cls._update_application_outcome_step(
                    session,
                    campaign,
                    application,
                    record,
                    now,
                )
                cls._complete_execution_if_target_achieved(
                    session, campaign, context, now
                )
                return cls._serialize_outcome(record)
        except IntegrityError as exc:
            raise HTTPException(
                status_code=409,
                detail="A hiring outcome already exists for this application or idempotency key",
            ) from exc

    @classmethod
    def _complete_execution_if_target_achieved(
        cls,
        session,
        campaign: RecruitmentCampaignRecord,
        context: TenantContext,
        now: datetime,
    ) -> None:
        if not cls.target_is_achieved(session, campaign, now=now):
            return
        if campaign.lifecycle_state not in {"cancelled"}:
            campaign.lifecycle_state = "completed"
            campaign.lifecycle_changed_at = now
            campaign.updated_at = now
        execution = session.execute(
            select(RecruitmentCampaignExecutionRecord).where(
                RecruitmentCampaignExecutionRecord.organization_id
                == campaign.organization_id,
                RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                RecruitmentCampaignExecutionRecord.workflow_type
                == CAMPAIGN_LIFECYCLE_WORKFLOW,
            )
        ).scalar_one_or_none()
        if execution is None or execution.status == "completed":
            return
        execution.status = "completed"
        execution.completed_at = now
        execution.lease_token = None
        execution.lease_expires_at = None
        execution.available_at = None
        execution.failure_code = None
        execution.failure_message = None
        execution.updated_at = now
        session.add(
            AccessAuditRecord(
                actor_user_id=context.actor_user_id,
                organization_id=campaign.organization_id,
                requested_organization_id=campaign.organization_id,
                action="campaign_hiring_target_achieved",
                resource_type="recruitment_campaign_execution",
                resource_id=execution.id,
                outcome="allowed",
                support_reason=context.support_reason,
            )
        )

    @staticmethod
    def _update_application_outcome_step(
        session,
        campaign: RecruitmentCampaignRecord,
        application: RecruitmentApplicationRecord,
        outcome: RecruitmentCampaignHiringOutcomeRecord,
        now: datetime,
    ) -> None:
        execution = session.execute(
            select(RecruitmentCampaignExecutionRecord).where(
                RecruitmentCampaignExecutionRecord.organization_id
                == campaign.organization_id,
                RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                RecruitmentCampaignExecutionRecord.workflow_type
                == CAMPAIGN_LIFECYCLE_WORKFLOW,
            )
        ).scalar_one_or_none()
        if execution is None:
            return
        step = session.execute(
            select(RecruitmentCampaignExecutionStepRecord).where(
                RecruitmentCampaignExecutionStepRecord.execution_id == execution.id,
                RecruitmentCampaignExecutionStepRecord.step_key
                == f"application:{application.id}",
            )
        ).scalar_one_or_none()
        output = {} if step is None or not step.output_json else json.loads(step.output_json)
        output.update(
            {
                "application_id": application.id,
                "stage": outcome.outcome,
                "next_action": None,
                "hiring_outcome_id": outcome.id,
                "hiring_outcome": outcome.outcome,
                "criteria_satisfied": outcome.criteria_satisfied,
                "waiting_on": None,
                "blocking_reason": None,
            }
        )
        if step is None:
            step = RecruitmentCampaignExecutionStepRecord(
                execution_id=execution.id,
                step_key=f"application:{application.id}",
                status="completed",
                attempt_count=0,
                input_json="{}",
                output_json=json.dumps(output, sort_keys=True, separators=(",", ":")),
                created_at=now,
                updated_at=now,
            )
            session.add(step)
        else:
            step.status = "completed"
            step.output_json = json.dumps(output, sort_keys=True, separators=(",", ":"))
            step.updated_at = now

    @staticmethod
    def _require_outcome_role(context: TenantContext) -> None:
        if context.role not in {"recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(status_code=403, detail="Hiring outcome access denied")

    @staticmethod
    def _serialize_outcome(
        record: RecruitmentCampaignHiringOutcomeRecord,
    ) -> CampaignHiringOutcomeResponse:
        return CampaignHiringOutcomeResponse(
            id=record.id,
            campaign_id=record.campaign_id,
            application_id=record.application_id,
            outcome=record.outcome,
            criteria_satisfied=record.criteria_satisfied,
            objective_version=record.objective_version,
            plan_version=record.plan_version,
            decided_by_user_id=record.decided_by_user_id,
            decided_at=record.decided_at,
            reason=record.reason,
        )

    @staticmethod
    def _add_progress_status(
        counts: CampaignWorkCounts,
        status_value: str,
        *,
        reviewed: bool = False,
    ) -> None:
        if status_value in {
            "pending",
            "draft",
            "proposed",
            "approved",
            "pending_response",
            "awaiting_progress",
        }:
            counts.pending += 1
        elif status_value in {"running", "sending", "reschedule_pending"}:
            counts.in_progress += 1
        elif status_value in {
            "waiting_for_approval",
            "needs_review",
            "awaiting_approval",
            "responded",
            "pending_confirmation",
        }:
            if reviewed:
                counts.completed += 1
            else:
                counts.awaiting_human_approval += 1
        elif status_value in {
            "completed",
            "sent",
            "simulated",
            "reviewed",
            "confirmed_internal",
            "cancelled",
            "expired",
        }:
            counts.completed += 1
        elif status_value == "retryable_failure":
            counts.retryable_failures += 1
        elif status_value in {"needs_attention", "failed"}:
            counts.attention_needed += 1

    @classmethod
    def _campaign_work_counts(cls, session, campaign) -> CampaignWorkCounts:
        counts = CampaignWorkCounts()
        if campaign.approval_state == "pending_review":
            counts.awaiting_human_approval += 1

        for execution_status in session.execute(
            select(RecruitmentCampaignExecutionRecord.status).where(
                RecruitmentCampaignExecutionRecord.organization_id
                == campaign.organization_id,
                RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                RecruitmentCampaignExecutionRecord.workflow_type
                == CAMPAIGN_LIFECYCLE_WORKFLOW,
            )
        ).scalars():
            cls._add_progress_status(counts, execution_status)

        outcome_by_application = {
            item.application_id: item
            for item in session.execute(
                select(RecruitmentCampaignHiringOutcomeRecord).where(
                    RecruitmentCampaignHiringOutcomeRecord.organization_id
                    == campaign.organization_id,
                    RecruitmentCampaignHiringOutcomeRecord.campaign_id
                    == campaign.id,
                )
            ).scalars()
        }
        for application_id, application_status, review_status in session.execute(
            select(
                RecruitmentApplicationRecord.id,
                RecruitmentApplicationRecord.status,
                RecruitmentApplicationRecord.review_status,
            ).where(
                RecruitmentApplicationRecord.organization_id
                == campaign.organization_id,
                RecruitmentApplicationRecord.campaign_id == campaign.id,
            )
        ):
            outcome = outcome_by_application.get(application_id)
            if outcome is not None:
                if outcome.outcome == "hired":
                    counts.completed += 1
                else:
                    counts.rejected_or_withdrawn += 1
                continue
            cls._add_progress_status(
                counts,
                application_status,
                reviewed=review_status == "reviewed"
                and application_status == "needs_review",
            )

        for model, status_column in (
            (CandidateCommunicationRecord, CandidateCommunicationRecord.status),
            (CandidateAvailabilityRequestRecord, CandidateAvailabilityRequestRecord.status),
            (InterviewScheduleRecord, InterviewScheduleRecord.status),
        ):
            for item_status in session.execute(
                select(status_column).where(
                    model.organization_id == campaign.organization_id,
                    model.campaign_id == campaign.id,
                )
            ).scalars():
                cls._add_progress_status(counts, item_status)
        return counts

    @staticmethod
    def _qualifying_hire_count(
        objective: CampaignObjective,
        campaign: RecruitmentCampaignRecord,
        outcomes: list[RecruitmentCampaignHiringOutcomeRecord],
    ) -> int:
        if objective.deadline is None or objective.timezone_name is None:
            return 0
        count = 0
        for outcome in outcomes:
            decided_at = outcome.decided_at
            if decided_at.tzinfo is None:
                decided_at = decided_at.replace(tzinfo=UTC)
            if (
                outcome.outcome == "hired"
                and outcome.criteria_satisfied
                and outcome.objective_version == campaign.approved_objective_version
                and outcome.plan_version == campaign.approved_plan_version
                and decided_at.astimezone(
                    ZoneInfo(objective.timezone_name)
                ).date()
                <= objective.deadline
            ):
                count += 1
        return count

    @classmethod
    def _objective_progress_status(
        cls,
        objective: CampaignObjective,
        campaign: RecruitmentCampaignRecord,
        qualifying_hires: int,
        instant: datetime,
    ) -> str:
        if not cls._objective_complete(campaign):
            return "incomplete"
        target_achieved = (
            objective.target_headcount is not None
            and qualifying_hires >= objective.target_headcount
        )
        if target_achieved and campaign.lifecycle_state == "completed":
            return "target_achieved"
        if not cls.approval_is_current(campaign):
            return "awaiting_approval"
        if target_achieved:
            return "target_achieved"
        if objective.deadline is not None and objective.timezone_name is not None:
            local_today = instant.astimezone(ZoneInfo(objective.timezone_name)).date()
            if objective.deadline < local_today:
                return "deadline_passed"
        return "active"

    @classmethod
    def target_is_achieved(
        cls,
        session,
        campaign: RecruitmentCampaignRecord,
        *,
        now: datetime | None = None,
    ) -> bool:
        instant = now or datetime.now(UTC)
        objective = cls._objective(campaign)
        outcomes = list(
            session.execute(
                select(RecruitmentCampaignHiringOutcomeRecord).where(
                    RecruitmentCampaignHiringOutcomeRecord.organization_id
                    == campaign.organization_id,
                    RecruitmentCampaignHiringOutcomeRecord.campaign_id
                    == campaign.id,
                )
            ).scalars()
        )
        qualifying_hires = cls._qualifying_hire_count(objective, campaign, outcomes)
        return (
            cls._objective_progress_status(
                objective, campaign, qualifying_hires, instant
            )
            == "target_achieved"
        )

    @classmethod
    def get_progress(
        cls,
        campaign_id: str,
        context: TenantContext,
        *,
        now: datetime | None = None,
    ) -> CampaignProgressResponse:
        instant = now or datetime.now(UTC)
        with SessionLocal() as session:
            campaign = cls._load_campaign(
                session, campaign_id, organization_id=context.organization_id
            )
            if campaign is None:
                raise HTTPException(status_code=404, detail="Campaign not found")
            cls._assert_authorized(campaign, context)
            objective = cls._objective(campaign)
            outcomes = list(
                session.execute(
                    select(RecruitmentCampaignHiringOutcomeRecord).where(
                        RecruitmentCampaignHiringOutcomeRecord.organization_id
                        == campaign.organization_id,
                        RecruitmentCampaignHiringOutcomeRecord.campaign_id
                        == campaign.id,
                    )
                ).scalars()
            )
            counts = cls._campaign_work_counts(session, campaign)
            qualifying_hires = cls._qualifying_hire_count(
                objective, campaign, outcomes
            )
            objective_status = cls._objective_progress_status(
                objective, campaign, qualifying_hires, instant
            )

            hired = sum(item.outcome == "hired" for item in outcomes)
            rejected = sum(item.outcome == "rejected" for item in outcomes)
            withdrawn = sum(item.outcome == "withdrawn" for item in outcomes)
            remaining = (
                None
                if objective.target_headcount is None
                else max(0, objective.target_headcount - qualifying_hires)
            )
            return CampaignProgressResponse(
                campaign_id=campaign.id,
                objective_status=objective_status,
                objective_version=campaign.objective_version,
                plan_version=campaign.plan_version,
                target_headcount=objective.target_headcount,
                hired_outcomes=hired,
                qualifying_hires=qualifying_hires,
                rejected_outcomes=rejected,
                withdrawn_outcomes=withdrawn,
                remaining_hires=remaining,
                work_counts=counts,
                analytics=_campaign_analytics(session, campaign),
                unresolved_questions=objective.unresolved_questions(),
                application_workflows=cls._application_workflows(session, campaign),
            )

    @staticmethod
    def _application_workflows(
        session, campaign: RecruitmentCampaignRecord
    ) -> list[CampaignApplicationWorkflow]:
        execution_id = session.execute(
            select(RecruitmentCampaignExecutionRecord.id).where(
                RecruitmentCampaignExecutionRecord.organization_id
                == campaign.organization_id,
                RecruitmentCampaignExecutionRecord.campaign_id == campaign.id,
                RecruitmentCampaignExecutionRecord.workflow_type
                == CAMPAIGN_LIFECYCLE_WORKFLOW,
            )
        ).scalar_one_or_none()
        if execution_id is None:
            return []
        steps = session.execute(
            select(RecruitmentCampaignExecutionStepRecord)
            .where(
                RecruitmentCampaignExecutionStepRecord.execution_id == execution_id,
                RecruitmentCampaignExecutionStepRecord.step_key.like("application:%"),
                RecruitmentCampaignExecutionStepRecord.output_json.is_not(None),
            )
            .order_by(RecruitmentCampaignExecutionStepRecord.step_key)
        ).scalars()
        workflows: list[CampaignApplicationWorkflow] = []
        for step in steps:
            output = json.loads(step.output_json or "{}")
            application_id = output.get("application_id")
            stage = output.get("stage")
            if not isinstance(application_id, str) or not isinstance(stage, str):
                continue
            handoffs = {
                key: value
                for key, value in output.items()
                if key not in {"application_id", "stage", "next_action"}
            }
            workflows.append(
                CampaignApplicationWorkflow(
                    application_id=application_id,
                    stage=stage,
                    next_action=output.get("next_action"),
                    work_status=step.status,
                    handoffs=handoffs,
                )
            )
        return workflows

    @staticmethod
    def serialize(record: RecruitmentCampaignRecord) -> CampaignResponse:
        objective = RecruitmentCampaignService._objective(record)
        rubric = json.loads(record.competency_rubric_json or "[]")
        return CampaignResponse(
            id=record.id,
            organization_id=record.organization_id,
            owner_user_id=record.owner_user_id,
            director_hiring_brief=record.director_hiring_brief,
            structured_requirements=json.loads(record.structured_requirements_json or "{}"),
            job_description=record.job_description,
            competency_rubric=rubric,
            application_form_schema=json.loads(record.application_form_schema_json or "{}"),
            objective=objective,
            objective_version=record.objective_version,
            plan_version=record.plan_version,
            approved_objective_version=record.approved_objective_version,
            approved_plan_version=record.approved_plan_version,
            unresolved_questions=objective.unresolved_questions(),
            objective_complete=objective.is_complete(rubric),
            approval_state=record.approval_state,
            workflow_state=record.workflow_state,
            approval_reason=record.approval_reason,
            approval_decided_by_user_id=record.approval_decided_by_user_id,
            approval_decided_at=record.approval_decided_at,
            lifecycle_state=record.lifecycle_state,
            lifecycle_reason=record.lifecycle_reason,
            lifecycle_changed_by_user_id=record.lifecycle_changed_by_user_id,
            lifecycle_changed_at=record.lifecycle_changed_at,
            cancellation_propagation_status=record.cancellation_propagation_status,
            cancellation_propagation_phase=record.cancellation_propagation_phase,
            cancellation_propagation_error_code=record.cancellation_propagation_error_code,
            cancellation_propagation_updated_at=record.cancellation_propagation_updated_at,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )
