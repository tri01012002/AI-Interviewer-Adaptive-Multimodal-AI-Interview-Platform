"""Tenant-scoped candidate intake, durable processing, and human review."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal
from uuid import uuid4

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.exc import IntegrityError

from config import settings
from services.candidate_cv_parser import (
    PARSER_VERSION,
    CVDocumentError,
    OCRRequiredCVDocumentError,
    parse_candidate_cv,
    validate_cv_upload,
)
from services.candidate_cv_storage import CandidateCVStorage
from services.candidate_data_deletion import erased_candidate_email
from services.candidate_screening import (
    CandidateScreeningResult,
    IncompatibleRubricError,
    assess_candidate_cv,
    screening_input_fingerprint,
)
from services.cv_ocr import create_configured_ocr_provider
from services.database import (
    CAMPAIGN_LIFECYCLE_WORKFLOW,
    CAMPAIGN_WORKER_CONTROL_ID,
    AccessAuditRecord,
    CandidateAvailabilityRequestRecord,
    CandidateCommunicationRecord,
    CandidateCriterionAssessmentRecord,
    CandidateCVDocumentRecord,
    CandidateRecord,
    CandidateScreeningRecord,
    InterviewRecord,
    InterviewScheduleRecord,
    InterviewScheduleReservationRecord,
    RecruitmentApplicationRecord,
    RecruitmentCampaignExecutionRecord,
    RecruitmentCampaignExecutionStepRecord,
    RecruitmentCampaignHiringOutcomeRecord,
    RecruitmentCampaignRecord,
    RecruitmentCampaignWorkerControlRecord,
    SessionLocal,
)
from services.recruitment_campaign_service import RecruitmentCampaignService
from services.tenant_authorization import TenantContext

logger = logging.getLogger(__name__)
MAX_APPLICATION_ATTEMPTS = 3


class ApplicationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    campaign_id: str
    status: str
    attempt_count: int
    failure_code: str | None
    failure_message: str | None
    review_status: str
    created_at: datetime
    updated_at: datetime
    document: dict[str, Any] | None = None
    parsed_cv: dict[str, Any] | None = None
    screening: dict[str, Any] | None = None


class CriterionReview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=120)
    status: Literal["confirmed", "needs_correction"]
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def correction_requires_reason(self):
        if self.status == "needs_correction" and not (self.note or "").strip():
            raise ValueError("A correction reason is required")
        return self


class ApplicationReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    criteria: list[CriterionReview] = Field(min_length=1, max_length=100)


class ApplicationWithdrawalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class CampaignApplicationListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    candidate_name: str
    candidate_email: str
    application: ApplicationResponse


class CandidateApplicationListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    campaign_id: str
    job_description: str | None
    application: ApplicationResponse


class CandidateApplicationService:
    @staticmethod
    def _cv_media_type(extension: str) -> str:
        return {
            ".pdf": "application/pdf",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".txt": "text/plain",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
        }[extension]

    @classmethod
    def submit_cv(
        cls,
        campaign_id: str,
        context: TenantContext,
        filename: str,
        media_type: str | None,
        content: bytes,
    ) -> ApplicationResponse:
        if context.role != "candidate":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the authenticated candidate may submit their CV",
            )
        if len(content) > settings.CV_MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail={"code": "cv_too_large", "message": "CV exceeds the maximum upload size"},
            )
        existing = cls._authorized_submission_target(campaign_id, context)
        try:
            extension = validate_cv_upload(filename, media_type, content)
        except CVDocumentError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        digest = sha256(content).hexdigest()

        if existing is not None:
            prior = cls._existing_candidate_application(
                campaign_id, context.organization_id, existing.id
            )
            if prior is not None:
                with SessionLocal() as session:
                    documents = session.execute(
                        select(CandidateCVDocumentRecord).where(
                            CandidateCVDocumentRecord.application_id == prior.id,
                            CandidateCVDocumentRecord.organization_id
                            == context.organization_id,
                        )
                    ).scalars().all()
                    if any(document.sha256 == digest for document in documents):
                        return cls._serialize(session, prior)
                storage_key = CandidateCVStorage.write(content, extension)
                now = datetime.now(UTC)
                try:
                    with SessionLocal.begin() as session:
                        cls._load_submission_target(
                            session, campaign_id, context, for_update=True
                        )
                        application = session.execute(
                            select(RecruitmentApplicationRecord).where(
                                RecruitmentApplicationRecord.id == prior.id,
                                RecruitmentApplicationRecord.organization_id
                                == context.organization_id,
                            ).with_for_update()
                        ).scalar_one()
                        prior_documents = session.execute(
                            select(CandidateCVDocumentRecord).where(
                                CandidateCVDocumentRecord.application_id == prior.id,
                                CandidateCVDocumentRecord.organization_id
                                == context.organization_id,
                            )
                        ).scalars().all()
                        next_version = (
                            max(
                                (document.document_version for document in prior_documents),
                                default=0,
                            )
                            + 1
                        )
                        session.add(
                            CandidateCVDocumentRecord(
                                id=str(uuid4()),
                                organization_id=context.organization_id,
                                application_id=prior.id,
                                storage_key=storage_key,
                                file_extension=extension,
                                media_type=cls._cv_media_type(extension),
                                byte_size=len(content),
                                sha256=digest,
                                parse_status="pending",
                                document_version=next_version,
                                is_active=False,
                                queued_at=now,
                                created_at=now,
                            )
                        )
                        application.status = "pending"
                        application.attempt_count = 0
                        application.review_status = "pending"
                        application.reviewed_by_user_id = None
                        application.reviewed_at = None
                        application.failure_code = None
                        application.failure_message = None
                        application.available_at = now
                        application.lease_token = None
                        application.lease_expires_at = None
                        application.updated_at = now
                        session.flush()
                        response = cls._serialize(session, application)
                    logger.info(
                        "New candidate CV version accepted for processing",
                        extra={
                            "application_id": prior.id,
                            "document_version": next_version,
                            "campaign_id": campaign_id,
                            "organization_id": context.organization_id,
                        },
                    )
                    return response
                except Exception:
                    CandidateCVStorage.delete(storage_key)
                    raise

        storage_key = CandidateCVStorage.write(content, extension)
        stored = False
        application_id = str(uuid4())
        now = datetime.now(UTC)
        try:
            with SessionLocal.begin() as session:
                campaign, candidate = cls._load_submission_target(
                    session, campaign_id, context, for_update=True
                )
                session.add(
                    RecruitmentApplicationRecord(
                        id=application_id,
                        organization_id=context.organization_id,
                        campaign_id=campaign.id,
                        candidate_id=candidate.id,
                        status="pending",
                        attempt_count=0,
                        max_attempts=MAX_APPLICATION_ATTEMPTS,
                        review_status="pending",
                        created_at=now,
                        updated_at=now,
                    )
                )
                # The models declare no relationship(), so the unit of work does
                # not order these INSERTs; PostgreSQL enforces the CV document's
                # foreign key to the application, SQLite does not.
                session.flush()
                session.add(
                    CandidateCVDocumentRecord(
                        id=str(uuid4()),
                        organization_id=context.organization_id,
                        application_id=application_id,
                        storage_key=storage_key,
                        file_extension=extension,
                        media_type=(
                            "application/pdf"
                            if extension == ".pdf"
                            else (
                                "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                                if extension == ".docx"
                                else (
                                    "text/plain"
                                    if extension == ".txt"
                                    else (
                                        "image/png"
                                        if extension == ".png"
                                        else "image/jpeg"
                                    )
                                )
                            )
                        ),
                        byte_size=len(content),
                        sha256=digest,
                        parse_status="pending",
                        document_version=1,
                        is_active=True,
                        created_at=now,
                    )
                )
                session.add(
                    AccessAuditRecord(
                        actor_user_id=context.actor_user_id,
                        organization_id=context.organization_id,
                        requested_organization_id=context.organization_id,
                        action="candidate_cv_submitted",
                        resource_type="recruitment_application",
                        resource_id=application_id,
                        outcome="allowed",
                        support_reason=context.support_reason,
                    )
                )
                session.flush()
                application = session.get(RecruitmentApplicationRecord, application_id)
                assert application is not None
                response = cls._serialize(session, application)
            stored = True
            logger.info(
                "Candidate CV accepted for processing",
                extra={
                    "application_id": application_id,
                    "campaign_id": campaign_id,
                    "organization_id": context.organization_id,
                },
            )
            return response
        except IntegrityError as exc:
            prior = cls._existing_candidate_application(
                campaign_id, context.organization_id, existing.id
            )
            if prior is not None:
                with SessionLocal() as session:
                    documents = session.execute(
                        select(CandidateCVDocumentRecord).where(
                            CandidateCVDocumentRecord.application_id == prior.id,
                            CandidateCVDocumentRecord.organization_id
                            == context.organization_id,
                        )
                    ).scalars().all()
                    if any(document.sha256 == digest for document in documents):
                        return cls._serialize(session, prior)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An application already exists for this campaign",
            ) from exc
        finally:
            if not stored:
                CandidateCVStorage.delete(storage_key)

    @staticmethod
    def _authorized_submission_target(
        campaign_id: str, context: TenantContext
    ) -> CandidateRecord | None:
        with SessionLocal() as session:
            campaign, candidate = CandidateApplicationService._load_submission_target(
                session, campaign_id, context
            )
            return candidate

    @staticmethod
    def _load_submission_target(
        session,
        campaign_id: str,
        context: TenantContext,
        *,
        for_update: bool = False,
    ) -> tuple[RecruitmentCampaignRecord, CandidateRecord]:
        query = select(RecruitmentCampaignRecord).where(
            RecruitmentCampaignRecord.id == campaign_id,
            RecruitmentCampaignRecord.organization_id == context.organization_id,
        )
        if for_update:
            query = query.with_for_update()
        campaign = session.execute(query).scalar_one_or_none()
        if campaign is None:
            raise HTTPException(status_code=404, detail="Campaign not found")
        if campaign.approval_state != "approved":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Applications are accepted only for approved campaigns",
            )
        if campaign.lifecycle_state != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Applications are not accepted while the campaign is paused or cancelled",
            )
        candidate = session.execute(
            select(CandidateRecord).where(
                CandidateRecord.organization_id == context.organization_id,
                CandidateRecord.user_id == context.actor_user_id,
            )
        ).scalar_one_or_none()
        if candidate is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Candidate profile is not linked to this organization",
            )
        return campaign, candidate

    @staticmethod
    def _existing_candidate_application(
        campaign_id: str, organization_id: str, candidate_id: str
    ) -> RecruitmentApplicationRecord | None:
        with SessionLocal() as session:
            return session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.campaign_id == campaign_id,
                    RecruitmentApplicationRecord.organization_id == organization_id,
                    RecruitmentApplicationRecord.candidate_id == candidate_id,
                )
            ).scalar_one_or_none()

    @classmethod
    def discover_eligible(cls, limit: int) -> list[str]:
        if limit < 1:
            return []
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            exhausted = session.execute(
                select(
                    RecruitmentApplicationRecord.id,
                    RecruitmentApplicationRecord.organization_id,
                    RecruitmentCampaignRecord.approval_state,
                )
                .join(
                    RecruitmentCampaignRecord,
                    and_(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                    ),
                )
                .where(
                    RecruitmentApplicationRecord.status == "running",
                    RecruitmentApplicationRecord.lease_expires_at <= now,
                    RecruitmentApplicationRecord.attempt_count
                    >= RecruitmentApplicationRecord.max_attempts,
                )
                .order_by(RecruitmentApplicationRecord.updated_at)
                .limit(limit)
            ).all()
            for application_id, organization_id, approval_state in exhausted:
                failure_code = (
                    "campaign_approval_revoked"
                    if approval_state != "approved"
                    else "processing_attempts_exhausted"
                )
                failure_message = (
                    "Campaign approval is no longer active; CV processing stopped."
                    if approval_state != "approved"
                    else "The processing lease expired after the maximum attempts."
                )
                result = session.execute(
                    update(RecruitmentApplicationRecord)
                    .where(
                        RecruitmentApplicationRecord.id == application_id,
                        RecruitmentApplicationRecord.organization_id
                        == organization_id,
                        RecruitmentApplicationRecord.status == "running",
                        RecruitmentApplicationRecord.lease_expires_at <= now,
                        RecruitmentApplicationRecord.attempt_count
                        >= RecruitmentApplicationRecord.max_attempts,
                    )
                    .values(
                        status="needs_attention",
                        failure_code=failure_code,
                        failure_message=failure_message,
                        lease_token=None,
                        lease_expires_at=None,
                        available_at=None,
                        updated_at=now,
                    )
                )
                if result.rowcount == 1:
                    cls._add_processing_audit(
                        session,
                        application_id,
                        organization_id,
                        "candidate_cv_processing_needs_attention",
                    )
        due = and_(
            RecruitmentApplicationRecord.status == "retryable_failure",
            RecruitmentApplicationRecord.available_at <= now,
        )
        expired = and_(
            RecruitmentApplicationRecord.status == "running",
            RecruitmentApplicationRecord.lease_expires_at <= now,
        )
        with SessionLocal() as session:
            application_ids = list(
                session.execute(
                    select(RecruitmentApplicationRecord.id)
                    .join(
                        RecruitmentCampaignRecord,
                        and_(
                            RecruitmentCampaignRecord.id
                            == RecruitmentApplicationRecord.campaign_id,
                            RecruitmentCampaignRecord.organization_id
                            == RecruitmentApplicationRecord.organization_id,
                        ),
                    )
                    .where(
                        or_(
                            RecruitmentCampaignRecord.approval_state == "approved",
                            RecruitmentApplicationRecord.status.in_(
                                ("pending", "retryable_failure", "running")
                            ),
                        ),
                        ~exists().where(
                            RecruitmentCampaignExecutionRecord.campaign_id
                            == RecruitmentCampaignRecord.id,
                            RecruitmentCampaignExecutionRecord.organization_id
                            == RecruitmentCampaignRecord.organization_id,
                            RecruitmentCampaignExecutionRecord.workflow_type
                            == CAMPAIGN_LIFECYCLE_WORKFLOW,
                            RecruitmentCampaignExecutionRecord.status == "completed",
                        ),
                        or_(
                            RecruitmentApplicationRecord.status == "pending",
                            due,
                            expired,
                        ),
                        RecruitmentApplicationRecord.attempt_count
                        < RecruitmentApplicationRecord.max_attempts,
                    )
                    .order_by(RecruitmentApplicationRecord.created_at)
                    .limit(limit)
                ).scalars()
            )
            return [
                application_id
                for application_id in application_ids
                if not cls._campaign_target_achieved(session, application_id)
            ]

    @staticmethod
    def _campaign_target_achieved(session, application_id: str) -> bool:
        campaign = session.execute(
            select(RecruitmentCampaignRecord)
            .join(
                RecruitmentApplicationRecord,
                and_(
                    RecruitmentApplicationRecord.campaign_id
                    == RecruitmentCampaignRecord.id,
                    RecruitmentApplicationRecord.organization_id
                    == RecruitmentCampaignRecord.organization_id,
                ),
            )
            .where(RecruitmentApplicationRecord.id == application_id)
        ).scalar_one_or_none()
        return campaign is not None and RecruitmentCampaignService.target_is_achieved(
            session, campaign
        )

    @classmethod
    def _serialize_for_application(
        cls, application_id: str, organization_id: str
    ) -> ApplicationResponse | None:
        with SessionLocal() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id == organization_id,
                )
            ).scalar_one_or_none()
            if application is None:
                return None
            return cls._serialize(session, application)

    @classmethod
    def process_dispatched(cls, application_id: str) -> ApplicationResponse | None:
        token = str(uuid4())
        with SessionLocal() as session:
            target = session.execute(
                select(
                    RecruitmentApplicationRecord.organization_id,
                    RecruitmentApplicationRecord.campaign_id,
                    RecruitmentCampaignRecord.approval_state,
                )
                .join(
                    RecruitmentCampaignRecord,
                    and_(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                    ),
                )
                .where(RecruitmentApplicationRecord.id == application_id)
            ).one_or_none()
        if target is None:
            return None
        if target.approval_state != "approved":
            return cls._mark_approval_revoked(
                application_id, target.organization_id
            )

        with SessionLocal.begin() as session:
            control = session.get(
                RecruitmentCampaignWorkerControlRecord, CAMPAIGN_WORKER_CONTROL_ID
            )
            if control is not None and control.paused:
                return None
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == target.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == target.organization_id,
                )
            ).scalar_one_or_none()
            if (
                campaign is not None
                and campaign.approval_state == "approved"
                and RecruitmentCampaignService.target_is_achieved(session, campaign)
            ):
                return None
            claim_time = datetime.now(UTC)
            claim = session.execute(
                update(RecruitmentApplicationRecord)
                .where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == target.organization_id,
                    RecruitmentApplicationRecord.attempt_count
                    < RecruitmentApplicationRecord.max_attempts,
                    or_(
                        RecruitmentApplicationRecord.status == "pending",
                        and_(
                            RecruitmentApplicationRecord.status == "retryable_failure",
                            RecruitmentApplicationRecord.available_at <= claim_time,
                        ),
                        and_(
                            RecruitmentApplicationRecord.status == "running",
                            RecruitmentApplicationRecord.lease_expires_at <= claim_time,
                        ),
                    ),
                    exists().where(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                        RecruitmentCampaignRecord.approval_state == "approved",
                        RecruitmentCampaignRecord.lifecycle_state == "active",
                    ),
                    ~exists().where(
                        RecruitmentCampaignExecutionRecord.campaign_id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignExecutionRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                        RecruitmentCampaignExecutionRecord.workflow_type
                        == CAMPAIGN_LIFECYCLE_WORKFLOW,
                        RecruitmentCampaignExecutionRecord.status == "completed",
                    ),
                    ~exists().where(
                        RecruitmentCampaignWorkerControlRecord.id
                        == CAMPAIGN_WORKER_CONTROL_ID,
                        RecruitmentCampaignWorkerControlRecord.paused.is_(True),
                    ),
                )
                .values(
                    status="running",
                    attempt_count=RecruitmentApplicationRecord.attempt_count + 1,
                    lease_token=token,
                    lease_expires_at=claim_time
                    + timedelta(seconds=settings.CAMPAIGN_WORKER_LEASE_SECONDS),
                    available_at=None,
                    failure_code=None,
                    failure_message=None,
                    updated_at=claim_time,
                )
            )
            if claim.rowcount != 1:
                return None
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application_id,
                    CandidateCVDocumentRecord.organization_id == target.organization_id,
                )
                .order_by(
                    CandidateCVDocumentRecord.is_active.asc(),
                    CandidateCVDocumentRecord.document_version.desc(),
                )
                .limit(1)
            ).scalar_one_or_none()
            if document is not None:
                document.parse_status = "processing"
                document.processing_started_at = claim_time
                document.queued_at = document.queued_at or claim_time

        with SessionLocal() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == target.organization_id,
                    RecruitmentApplicationRecord.lease_token == token,
                )
            ).scalar_one_or_none()
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application_id,
                    CandidateCVDocumentRecord.organization_id == target.organization_id,
                    CandidateCVDocumentRecord.parse_status.in_((
                        "processing",
                        "pending",
                        "retryable_failure",
                    )),
                )
                .order_by(
                    CandidateCVDocumentRecord.document_version.desc()
                )
                .limit(1)
            ).scalar_one_or_none()
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == target.campaign_id,
                    RecruitmentCampaignRecord.organization_id == target.organization_id,
                )
            ).scalar_one_or_none()
            if application is None or document is None or campaign is None:
                return None
            storage_key = document.storage_key
            extension = document.file_extension
            rubric = json.loads(campaign.competency_rubric_json)
            attempt = application.attempt_count

        try:
            content = CandidateCVStorage.read(storage_key)
            try:
                if settings.OCR_PROVIDER.strip().lower() in {"", "none", "off", "disabled"}:
                    ocr_provider = None
                else:
                    ocr_provider = create_configured_ocr_provider(
                        settings.OCR_PROVIDER,
                        language=settings.OCR_LANGUAGE,
                        timeout_seconds=settings.CV_OCR_TIMEOUT_SECONDS,
                    )
            except ValueError:
                ocr_provider = None
            if ocr_provider is None:
                extracted_text, parsed = parse_candidate_cv(content, extension)
            else:
                extracted_text, parsed = parse_candidate_cv(
                    content,
                    extension,
                    ocr_provider=ocr_provider,
                )
            screening = assess_candidate_cv(
                rubric,
                extracted_text,
                parsed.model_dump(mode="json"),
                cv_document_id=document.id,
                cv_document_version=document.document_version,
                cv_sha256=document.sha256,
            )
        except OCRRequiredCVDocumentError as exc:
            now = datetime.now(UTC)
            with SessionLocal.begin() as session:
                application_update = session.execute(
                    update(RecruitmentApplicationRecord)
                    .where(
                        RecruitmentApplicationRecord.id == application_id,
                        RecruitmentApplicationRecord.organization_id
                        == target.organization_id,
                        RecruitmentApplicationRecord.status == "running",
                        RecruitmentApplicationRecord.lease_token == token,
                    )
                    .values(
                        status="needs_attention",
                        failure_code=exc.code,
                        failure_message=str(exc),
                        lease_token=None,
                        lease_expires_at=None,
                        updated_at=now,
                    )
                )
                updated = session.execute(
                    update(CandidateCVDocumentRecord)
                    .where(
                        CandidateCVDocumentRecord.application_id == application_id,
                        CandidateCVDocumentRecord.organization_id
                        == target.organization_id,
                        CandidateCVDocumentRecord.parse_status == "processing",
                    )
                    .values(
                        parse_status="ocr_required",
                        parse_error_code=exc.code,
                        parsed_at=None,
                    )
                )
            if application_update.rowcount != 1 or updated.rowcount != 1:
                return None
            return cls._serialize_for_application(application_id, target.organization_id)
        except CVDocumentError as exc:
            return cls._finish_failure(
                application_id, target.organization_id, token, exc.code, str(exc), permanent=True
            )
        except IncompatibleRubricError as exc:
            return cls._finish_attention(
                application_id, target.organization_id, token,
                "incompatible_approved_rubric", str(exc),
                extracted_text=extracted_text,
                parsed_output=parsed.model_dump(mode="json"),
            )
        except OSError:
            retry_at = cls._retry_time(attempt)
            return cls._finish_failure(
                application_id, target.organization_id, token,
                "cv_storage_unavailable",
                "Private CV storage was unavailable while processing the application.",
                permanent=retry_at is None,
                available_at=retry_at,
            )
        return cls._persist_screening(
            application_id,
            target.organization_id,
            token,
            extracted_text,
            parsed.model_dump(mode="json"),
            screening,
        )

    @staticmethod
    def _retry_time(attempt: int) -> datetime | None:
        if attempt >= MAX_APPLICATION_ATTEMPTS:
            return None
        delay = min(
            settings.CAMPAIGN_WORKER_RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
            settings.CAMPAIGN_WORKER_RETRY_MAX_SECONDS,
        )
        return datetime.now(UTC) + timedelta(seconds=delay)

    @classmethod
    def _finish_failure(
        cls,
        application_id: str,
        organization_id: str,
        token: str,
        code: str,
        message: str,
        *,
        permanent: bool,
        available_at: datetime | None = None,
    ) -> ApplicationResponse | None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            row = session.execute(
                update(RecruitmentApplicationRecord)
                .where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id == organization_id,
                    RecruitmentApplicationRecord.status == "running",
                    RecruitmentApplicationRecord.lease_token == token,
                    RecruitmentApplicationRecord.lease_expires_at > now,
                    exists().where(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                        RecruitmentCampaignRecord.approval_state == "approved",
                    ),
                )
                .values(
                    status="failed" if permanent else "retryable_failure",
                    failure_code=code,
                    failure_message=message[:1000],
                    lease_token=None,
                    lease_expires_at=None,
                    available_at=available_at,
                    updated_at=now,
                )
            )
            if row.rowcount != 1:
                return None
            application = session.get(RecruitmentApplicationRecord, application_id)
            assert application is not None
            if permanent:
                document = session.execute(
                    select(CandidateCVDocumentRecord).where(
                        CandidateCVDocumentRecord.application_id == application_id,
                        CandidateCVDocumentRecord.organization_id == organization_id,
                        CandidateCVDocumentRecord.parse_status == "processing",
                    )
                    .order_by(CandidateCVDocumentRecord.document_version.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if document is None:
                    return None
                document.parse_status = "failed"
                document.parse_error_code = code
            else:
                document = session.execute(
                    select(CandidateCVDocumentRecord).where(
                        CandidateCVDocumentRecord.application_id == application_id,
                        CandidateCVDocumentRecord.organization_id == organization_id,
                        CandidateCVDocumentRecord.parse_status == "processing",
                    )
                    .order_by(CandidateCVDocumentRecord.document_version.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if document is None:
                    return None
                document.parse_status = "pending"
                document.parse_error_code = code
                document.retry_count = (document.retry_count or 0) + 1
            return cls._serialize(session, application)

    @classmethod
    def _finish_attention(
        cls,
        application_id: str,
        organization_id: str,
        token: str,
        code: str,
        message: str,
        *,
        extracted_text: str,
        parsed_output: dict[str, Any],
    ) -> ApplicationResponse | None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            result = session.execute(
                update(RecruitmentApplicationRecord)
                .where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id == organization_id,
                    RecruitmentApplicationRecord.status == "running",
                    RecruitmentApplicationRecord.lease_token == token,
                    RecruitmentApplicationRecord.lease_expires_at > now,
                    exists().where(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                        RecruitmentCampaignRecord.approval_state == "approved",
                    ),
                )
                .values(
                    status="needs_attention",
                    failure_code=code,
                    failure_message=message[:1000],
                    lease_token=None,
                    lease_expires_at=None,
                    available_at=None,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                return None
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application_id,
                    CandidateCVDocumentRecord.organization_id == organization_id,
                    CandidateCVDocumentRecord.parse_status == "processing",
                )
                .order_by(CandidateCVDocumentRecord.document_version.desc())
                .limit(1)
            ).scalar_one_or_none()
            if document is None:
                document = session.execute(
                    select(CandidateCVDocumentRecord).where(
                        CandidateCVDocumentRecord.application_id == application_id,
                        CandidateCVDocumentRecord.organization_id
                        == organization_id,
                        CandidateCVDocumentRecord.is_active.is_(True),
                    )
                ).scalar_one_or_none()
            if document is None:
                return None
            metadata = parsed_output.get("document_metadata")
            partially_processed = (
                isinstance(metadata, dict)
                and metadata.get("partially_processed") is True
            )
            document.parse_status = (
                "partially_processed" if partially_processed else "parsed"
            )
            document.parser_version = PARSER_VERSION
            document.parsed_output_json = json.dumps(
                parsed_output, ensure_ascii=False
            )
            document.extracted_text = extracted_text
            document.parse_error_code = None
            document.parsed_at = now
            session.execute(
                update(CandidateCVDocumentRecord)
                .where(
                    CandidateCVDocumentRecord.application_id == application_id,
                    CandidateCVDocumentRecord.organization_id == organization_id,
                    CandidateCVDocumentRecord.id != document.id,
                    CandidateCVDocumentRecord.is_active.is_(True),
                )
                .values(is_active=False)
            )
            document.is_active = True
            metadata = parsed_output.get("document_metadata")
            if isinstance(metadata, dict):
                page_count = metadata.get("page_count")
                if isinstance(page_count, int):
                    document.page_count = page_count
                ocr = metadata.get("ocr")
                if isinstance(ocr, dict):
                    state = ocr.get("state")
                    if isinstance(state, str):
                        document.ocr_status = state
                    provider_name = ocr.get("provider_name")
                    if isinstance(provider_name, str):
                        document.ocr_provider_name = provider_name
                    provider_version = ocr.get("provider_version")
                    if isinstance(provider_version, str):
                        document.ocr_provider_version = provider_version
            cls._add_processing_audit(
                session,
                application_id,
                organization_id,
                "candidate_cv_screening_needs_attention",
            )
            application = session.get(RecruitmentApplicationRecord, application_id)
            assert application is not None
            return cls._serialize(session, application)

    @classmethod
    def _persist_screening(
        cls,
        application_id: str,
        organization_id: str,
        token: str,
        extracted_text: str,
        parsed_output: dict[str, Any],
        screening: CandidateScreeningResult,
    ) -> ApplicationResponse | None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            result = session.execute(
                update(RecruitmentApplicationRecord)
                .where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id == organization_id,
                    RecruitmentApplicationRecord.status == "running",
                    RecruitmentApplicationRecord.lease_token == token,
                    RecruitmentApplicationRecord.lease_expires_at > now,
                    exists().where(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                        RecruitmentCampaignRecord.approval_state == "approved",
                    ),
                )
                .values(
                    status="needs_review",
                    review_status="pending",
                    lease_token=None,
                    lease_expires_at=None,
                    failure_code=None,
                    failure_message=None,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                cls._mark_revoked_in_session(session, application_id, organization_id, token)
                return None
            application = session.get(RecruitmentApplicationRecord, application_id)
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application_id,
                    CandidateCVDocumentRecord.organization_id == organization_id,
                    CandidateCVDocumentRecord.parse_status == "processing",
                )
                .order_by(CandidateCVDocumentRecord.document_version.desc())
                .limit(1)
            ).scalar_one_or_none()
            if document is None:
                document = session.execute(
                    select(CandidateCVDocumentRecord).where(
                        CandidateCVDocumentRecord.application_id == application_id,
                        CandidateCVDocumentRecord.organization_id == organization_id,
                        CandidateCVDocumentRecord.is_active.is_(True),
                    )
                ).scalar_one()
            metadata = parsed_output.get("document_metadata")
            partially_processed = (
                isinstance(metadata, dict)
                and metadata.get("partially_processed") is True
            )
            document.parse_status = (
                "partially_processed" if partially_processed else "parsed"
            )
            document.parser_version = PARSER_VERSION
            document.parsed_output_json = json.dumps(parsed_output, ensure_ascii=False)
            document.extracted_text = extracted_text
            document.parse_error_code = None
            document.parsed_at = now

            session.execute(
                update(CandidateCVDocumentRecord)
                .where(
                    CandidateCVDocumentRecord.application_id == application_id,
                    CandidateCVDocumentRecord.organization_id == organization_id,
                    CandidateCVDocumentRecord.id != document.id,
                    CandidateCVDocumentRecord.is_active.is_(True),
                )
                .values(is_active=False)
            )
            document.is_active = True

            existing = session.execute(
                select(CandidateScreeningRecord).where(
                    CandidateScreeningRecord.application_id == application_id,
                    CandidateScreeningRecord.organization_id == organization_id,
                )
            ).scalar_one_or_none()
            snapshot_payload = {
                "schema_version": 2,
                "criteria": screening.rubric_snapshot,
                "input_fingerprint": screening.input_fingerprint,
                "assessment_metadata": [
                    {
                        "criterion_id": item.criterion_id,
                        "category": item.category,
                        "requirement_type": item.requirement_type,
                        "importance": item.importance,
                        "assessment_status": item.assessment_status,
                        "confidence": item.confidence,
                    }
                    for item in screening.assessments
                ],
            }
            serialized_snapshot = json.dumps(
                snapshot_payload, ensure_ascii=False, sort_keys=True
            )
            replace_assessments = existing is None
            if existing is None:
                result_record = CandidateScreeningRecord(
                    id=str(uuid4()),
                    organization_id=organization_id,
                    application_id=application_id,
                    rubric_version=screening.rubric_version,
                    rubric_snapshot_json=serialized_snapshot,
                    result_source=screening.result_source,
                    review_required=True,
                    assessed_at=now,
                )
                session.add(result_record)
                session.flush()
            else:
                old_snapshot = json.loads(existing.rubric_snapshot_json)
                old_fingerprint = (
                    old_snapshot.get("input_fingerprint")
                    if isinstance(old_snapshot, dict)
                    else None
                )
                if old_fingerprint != screening.input_fingerprint:
                    session.execute(
                        delete(CandidateCriterionAssessmentRecord).where(
                            CandidateCriterionAssessmentRecord.screening_id
                            == existing.id
                        )
                    )
                    existing.rubric_version = screening.rubric_version
                    existing.rubric_snapshot_json = serialized_snapshot
                    existing.result_source = screening.result_source
                    existing.review_required = True
                    existing.assessed_at = now
                    replace_assessments = True
                result_record = existing
            if replace_assessments:
                session.add_all(
                    CandidateCriterionAssessmentRecord(
                        id=str(uuid4()),
                        screening_id=result_record.id,
                        criterion_id=assessment.criterion_id,
                        criterion_title=assessment.criterion_title,
                        score=None,
                        evidence_json=json.dumps(
                            [item.model_dump(mode="json") for item in assessment.evidence],
                            ensure_ascii=False,
                        ),
                        explanation=assessment.explanation,
                        uncertainty=assessment.uncertainty,
                        review_required=True,
                    )
                    for assessment in screening.assessments
                )
            session.flush()
            session.add(
                AccessAuditRecord(
                    actor_user_id=None,
                    organization_id=organization_id,
                    requested_organization_id=organization_id,
                    action="candidate_cv_screened",
                    resource_type="recruitment_application",
                    resource_id=application_id,
                    outcome="allowed",
                )
            )
            assert application is not None
            response = cls._serialize(session, application)
        logger.info(
            "Candidate CV processing completed for human review",
            extra={
                "application_id": application_id,
                "organization_id": organization_id,
                "status": "needs_review",
            },
        )
        return response

    @classmethod
    def _mark_approval_revoked(
        cls, application_id: str, organization_id: str
    ) -> ApplicationResponse | None:
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            result = session.execute(
                update(RecruitmentApplicationRecord)
                .where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id == organization_id,
                    RecruitmentApplicationRecord.status.in_(
                        ("pending", "retryable_failure", "running")
                    ),
                    exists().where(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                        RecruitmentCampaignRecord.approval_state != "approved",
                    ),
                )
                .values(
                    status="needs_attention",
                    failure_code="campaign_approval_revoked",
                    failure_message="Campaign approval is no longer active; CV processing stopped.",
                    lease_token=None,
                    lease_expires_at=None,
                    available_at=None,
                    updated_at=now,
                )
            )
            if result.rowcount != 1:
                return None
            cls._add_processing_audit(
                session, application_id, organization_id, "candidate_cv_processing_stopped"
            )
            application = session.get(RecruitmentApplicationRecord, application_id)
            assert application is not None
            return cls._serialize(session, application)

    @staticmethod
    def _mark_revoked_in_session(
        session, application_id: str, organization_id: str, token: str
    ) -> None:
        now = datetime.now(UTC)
        result = session.execute(
            update(RecruitmentApplicationRecord)
            .where(
                RecruitmentApplicationRecord.id == application_id,
                RecruitmentApplicationRecord.organization_id == organization_id,
                RecruitmentApplicationRecord.status == "running",
                RecruitmentApplicationRecord.lease_token == token,
                exists().where(
                    RecruitmentCampaignRecord.id
                    == RecruitmentApplicationRecord.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == RecruitmentApplicationRecord.organization_id,
                    RecruitmentCampaignRecord.approval_state != "approved",
                ),
            )
            .values(
                status="needs_attention",
                failure_code="campaign_approval_revoked",
                failure_message="Campaign approval is no longer active; CV processing stopped.",
                lease_token=None,
                lease_expires_at=None,
                available_at=None,
                updated_at=now,
            )
        )
        if result.rowcount == 1:
            CandidateApplicationService._add_processing_audit(
                session, application_id, organization_id,
                "candidate_cv_processing_stopped",
            )

    @staticmethod
    def _add_processing_audit(
        session, application_id: str, organization_id: str, action: str
    ) -> None:
        session.add(
            AccessAuditRecord(
                actor_user_id=None,
                organization_id=organization_id,
                requested_organization_id=organization_id,
                action=action,
                resource_type="recruitment_application",
                resource_id=application_id,
                outcome="allowed",
            )
        )

    @classmethod
    def withdraw_application(
        cls,
        application_id: str,
        context: TenantContext,
        payload: ApplicationWithdrawalRequest,
    ) -> ApplicationResponse:
        if context.role != "candidate":
            raise HTTPException(status_code=403, detail="Candidate access required")
        reason = " ".join(payload.reason.split())
        if not reason:
            raise HTTPException(status_code=422, detail="Withdrawal reason is required")
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord)
                .where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if application is None:
                raise HTTPException(status_code=404, detail="Application not found")
            candidate = session.execute(
                select(CandidateRecord).where(
                    CandidateRecord.id == application.candidate_id,
                    CandidateRecord.organization_id == context.organization_id,
                    CandidateRecord.user_id == context.actor_user_id,
                )
            ).scalar_one_or_none()
            if candidate is None:
                raise HTTPException(status_code=404, detail="Application not found")
            outcome = session.execute(
                select(RecruitmentCampaignHiringOutcomeRecord).where(
                    RecruitmentCampaignHiringOutcomeRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignHiringOutcomeRecord.application_id
                    == application_id,
                )
            ).scalar_one_or_none()
            if outcome is not None:
                if outcome.outcome == "withdrawn" and application.status == "withdrawn":
                    return cls._serialize(session, application)
                raise HTTPException(
                    status_code=409,
                    detail="A terminal hiring outcome prevents withdrawal",
                )
            if application.status in {"withdrawn", "cancelled"}:
                return cls._serialize(session, application)
            if application.status in {"failed", "needs_attention"}:
                raise HTTPException(
                    status_code=409,
                    detail="Application cannot be withdrawn from this terminal state",
                )

            application.status = "withdrawn"
            application.review_status = "pending"
            application.reviewed_by_user_id = None
            application.reviewed_at = None
            application.failure_code = "candidate_withdrawn"
            application.failure_message = reason
            application.available_at = None
            application.lease_token = None
            application.lease_expires_at = None
            application.updated_at = now

            communications = session.execute(
                select(CandidateCommunicationRecord).where(
                    CandidateCommunicationRecord.organization_id
                    == context.organization_id,
                    CandidateCommunicationRecord.application_id == application_id,
                )
            ).scalars().all()
            for communication in communications:
                if communication.status not in {
                    "sent",
                    "delivered",
                    "simulated",
                    "cancelled",
                }:
                    communication.status = "cancelled"
                    communication.delivery_status = None
                    communication.available_at = None
                    communication.lease_token = None
                    communication.lease_expires_at = None
                    communication.updated_at = now

            availability_requests = session.execute(
                select(CandidateAvailabilityRequestRecord).where(
                    CandidateAvailabilityRequestRecord.organization_id
                    == context.organization_id,
                    CandidateAvailabilityRequestRecord.application_id
                    == application_id,
                )
            ).scalars().all()
            for request in availability_requests:
                if request.status in {"pending_response", "responded", "reviewed"}:
                    request.status = "cancelled"
                    request.updated_at = now

            schedules = session.execute(
                select(InterviewScheduleRecord).where(
                    InterviewScheduleRecord.organization_id
                    == context.organization_id,
                    InterviewScheduleRecord.application_id == application_id,
                )
            ).scalars().all()
            for schedule in schedules:
                if schedule.status in {
                    "proposed",
                    "pending_confirmation",
                    "reschedule_pending",
                    "confirmed_internal",
                }:
                    completed_interview = session.execute(
                        select(InterviewRecord.id).where(
                            InterviewRecord.organization_id
                            == context.organization_id,
                            InterviewRecord.application_id == application_id,
                            InterviewRecord.schedule_id == schedule.id,
                        )
                    ).scalar_one_or_none()
                    if completed_interview is not None:
                        interview = session.get(
                            InterviewRecord, completed_interview
                        )
                        if (
                            interview is not None
                            and json.loads(interview.state_json).get("status")
                            == "completed"
                        ):
                            continue
                    schedule.status = "cancelled"
                    schedule.cancellation_reason = "candidate_withdrawn"
                    schedule.reservation_token = None
                    schedule.version += 1
                    schedule.updated_at = now
                    session.execute(
                        delete(InterviewScheduleReservationRecord).where(
                            InterviewScheduleReservationRecord.organization_id
                            == context.organization_id,
                            InterviewScheduleReservationRecord.schedule_id
                            == schedule.id,
                        )
                    )

            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="candidate_application_withdrawn",
                    resource_type="recruitment_application",
                    resource_id=application.id,
                    outcome="allowed",
                    support_reason=reason,
                )
            )
            campaign_execution = session.execute(
                select(RecruitmentCampaignExecutionRecord).where(
                    RecruitmentCampaignExecutionRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignExecutionRecord.campaign_id
                    == application.campaign_id,
                    RecruitmentCampaignExecutionRecord.workflow_type
                    == CAMPAIGN_LIFECYCLE_WORKFLOW,
                )
            ).scalar_one_or_none()
            if (
                campaign_execution is not None
                and campaign_execution.status not in {"cancelled", "completed"}
            ):
                step = session.execute(
                    select(RecruitmentCampaignExecutionStepRecord).where(
                        RecruitmentCampaignExecutionStepRecord.execution_id
                        == campaign_execution.id,
                        RecruitmentCampaignExecutionStepRecord.step_key
                        == f"application:{application.id}",
                    )
                ).scalar_one_or_none()
                output = {
                    "application_id": application.id,
                    "stage": "withdrawn",
                    "next_action": None,
                    "waiting_on": None,
                    "blocking_reason": None,
                }
                if step is None:
                    session.add(
                        RecruitmentCampaignExecutionStepRecord(
                            execution_id=campaign_execution.id,
                            step_key=f"application:{application.id}",
                            status="completed",
                            attempt_count=0,
                            input_json="{}",
                            output_json=json.dumps(output, sort_keys=True),
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    step.status = "completed"
                    step.output_json = json.dumps(output, sort_keys=True)
                    step.updated_at = now
            return cls._serialize(session, application)

    @classmethod
    def get_application(
        cls, application_id: str, context: TenantContext
    ) -> ApplicationResponse:
        if context.role not in {"candidate", "recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(status_code=403, detail="Application access denied")
        with SessionLocal() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if application is None:
                raise HTTPException(status_code=404, detail="Application not found")
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(status_code=404, detail="Application not found")
            if context.role == "candidate":
                candidate = session.execute(
                    select(CandidateRecord.id).where(
                        CandidateRecord.id == application.candidate_id,
                        CandidateRecord.organization_id == context.organization_id,
                        CandidateRecord.user_id == context.actor_user_id,
                    )
                ).scalar_one_or_none()
                if candidate is None:
                    raise HTTPException(status_code=404, detail="Application not found")
            else:
                RecruitmentCampaignService._assert_authorized(campaign, context)
            return cls._serialize(session, application)

    @classmethod
    def list_cv_versions(
        cls, application_id: str, context: TenantContext
    ) -> list[dict[str, object]]:
        with SessionLocal() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id == context.organization_id,
                )
            ).scalar_one_or_none()
            if application is None:
                raise HTTPException(status_code=404, detail="CV not found")
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(status_code=404, detail="CV not found")
            if context.role == "candidate":
                owned = session.execute(
                    select(CandidateRecord.id).where(
                        CandidateRecord.id == application.candidate_id,
                        CandidateRecord.organization_id == context.organization_id,
                        CandidateRecord.user_id == context.actor_user_id,
                    )
                ).scalar_one_or_none()
                if owned is None:
                    raise HTTPException(status_code=404, detail="CV not found")
            else:
                RecruitmentCampaignService._assert_authorized(campaign, context)
            documents = session.execute(
                select(CandidateCVDocumentRecord)
                .where(
                    CandidateCVDocumentRecord.application_id == application.id,
                    CandidateCVDocumentRecord.organization_id == context.organization_id,
                )
                .order_by(CandidateCVDocumentRecord.document_version)
            ).scalars().all()
            return [
                {
                    "id": document.id,
                    "document_version": document.document_version,
                    "is_active": document.is_active,
                    "parse_status": document.parse_status,
                    "parser_version": document.parser_version,
                    "file_extension": document.file_extension,
                    "byte_size": document.byte_size,
                    "sha256": document.sha256,
                    "created_at": document.created_at.isoformat(),
                    "parsed_at": (
                        None
                        if document.parsed_at is None
                        else document.parsed_at.isoformat()
                    ),
                }
                for document in documents
            ]

    @classmethod
    def get_cv(
        cls,
        application_id: str,
        context: TenantContext,
        document_version: int | None = None,
    ) -> tuple[bytes, str, str]:
        if context.role not in {"candidate", "recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(status_code=403, detail="Application access denied")
        with SessionLocal.begin() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if application is None:
                raise HTTPException(status_code=404, detail="CV not found")
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(status_code=404, detail="CV not found")
            if context.role == "candidate":
                owns_application = session.execute(
                    select(CandidateRecord.id).where(
                        CandidateRecord.id == application.candidate_id,
                        CandidateRecord.organization_id == context.organization_id,
                        CandidateRecord.user_id == context.actor_user_id,
                    )
                ).scalar_one_or_none()
                if owns_application is None:
                    raise HTTPException(status_code=404, detail="CV not found")
            else:
                RecruitmentCampaignService._assert_authorized(campaign, context)
            candidate = session.execute(
                select(CandidateRecord)
                .where(
                    CandidateRecord.id == application.candidate_id,
                    CandidateRecord.organization_id == context.organization_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if candidate is None or candidate.email == erased_candidate_email(candidate.id):
                raise HTTPException(status_code=404, detail="CV not found")
            document_query = select(CandidateCVDocumentRecord).where(
                CandidateCVDocumentRecord.application_id == application.id,
                CandidateCVDocumentRecord.organization_id == context.organization_id,
            )
            if document_version is None:
                document_query = document_query.where(
                    CandidateCVDocumentRecord.is_active.is_(True)
                )
            else:
                document_query = document_query.where(
                    CandidateCVDocumentRecord.document_version == document_version
                )
            document = session.execute(document_query.limit(1)).scalar_one_or_none()
            if document is None:
                raise HTTPException(status_code=404, detail="CV not found")
            storage_key = document.storage_key
            media_type = document.media_type
            extension = document.file_extension
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="candidate_cv_download_attempt",
                    resource_type="recruitment_application",
                    resource_id=application.id,
                    outcome="allowed",
                    support_reason=context.support_reason,
                )
            )
        try:
            content = CandidateCVStorage.read(storage_key)
        except OSError as exc:
            logger.exception(
                "Private candidate CV storage read failed",
                extra={
                    "application_id": application_id,
                    "organization_id": context.organization_id,
                },
            )
            raise HTTPException(
                status_code=503,
                detail="Private CV storage is temporarily unavailable",
            ) from exc
        return content, media_type, f"candidate_cv{extension}"

    @classmethod
    def request_rescreen(
        cls, application_id: str, context: TenantContext
    ) -> ApplicationResponse:
        if context.role not in {"recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(status_code=403, detail="Application review access denied")
        with SessionLocal.begin() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                ).with_for_update()
            ).scalar_one_or_none()
            if application is None:
                raise HTTPException(status_code=404, detail="Application not found")
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(status_code=404, detail="Application not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            if not RecruitmentCampaignService.approval_is_current(campaign):
                raise HTTPException(
                    status_code=409,
                    detail="A currently approved campaign is required to rescreen.",
                )

            screening = session.execute(
                select(CandidateScreeningRecord).where(
                    CandidateScreeningRecord.application_id == application.id,
                    CandidateScreeningRecord.organization_id == context.organization_id,
                )
            ).scalar_one_or_none()
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application.id,
                    CandidateCVDocumentRecord.organization_id == context.organization_id,
                    CandidateCVDocumentRecord.is_active.is_(True),
                )
                .limit(1)
            ).scalar_one_or_none()
            if screening is None or document is None:
                raise HTTPException(
                    status_code=409,
                    detail="A completed CV screening is required before rescreening.",
                )
            if application.status in {"pending", "retryable_failure", "running"}:
                return cls._serialize(session, application)
            if application.status != "needs_review":
                raise HTTPException(
                    status_code=409,
                    detail="Only applications awaiting review can be rescreened.",
                )
            if not cls._screening_is_stale(
                session, application, screening, campaign, document
            ):
                raise HTTPException(
                    status_code=409,
                    detail="The existing screening result is current.",
                )
            if document.parse_status != "parsed":
                raise HTTPException(
                    status_code=409,
                    detail="The candidate CV must be parsed before rescreening.",
                )
            prior_outcome = session.execute(
                select(RecruitmentCampaignHiringOutcomeRecord.id).where(
                    RecruitmentCampaignHiringOutcomeRecord.organization_id
                    == context.organization_id,
                    RecruitmentCampaignHiringOutcomeRecord.campaign_id == campaign.id,
                    RecruitmentCampaignHiringOutcomeRecord.application_id
                    == application.id,
                )
            ).scalar_one_or_none()
            if prior_outcome is not None:
                raise HTTPException(
                    status_code=409,
                    detail="An application with a recorded hiring outcome cannot be rescreened.",
                )

            now = datetime.now(UTC)
            application.status = "pending"
            application.attempt_count = 0
            application.review_status = "pending"
            application.reviewed_by_user_id = None
            application.reviewed_at = None
            application.failure_code = None
            application.failure_message = None
            application.available_at = now
            application.lease_token = None
            application.lease_expires_at = None
            application.updated_at = now
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="candidate_screening_reprocess_requested",
                    resource_type="recruitment_application",
                    resource_id=application.id,
                    outcome="allowed",
                    support_reason=context.support_reason,
                )
            )
            return cls._serialize(session, application)

    @classmethod
    def list_for_campaign(
        cls, campaign_id: str, context: TenantContext
    ) -> list[CampaignApplicationListItem]:
        if context.role not in {"recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(status_code=403, detail="Application access denied")
        with SessionLocal() as session:
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.organization_id == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(status_code=404, detail="Campaign not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            rows = session.execute(
                select(RecruitmentApplicationRecord, CandidateRecord)
                .join(
                    CandidateRecord,
                    and_(
                        CandidateRecord.id == RecruitmentApplicationRecord.candidate_id,
                        CandidateRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                    ),
                )
                .where(
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                    RecruitmentApplicationRecord.campaign_id == campaign_id,
                )
                .order_by(RecruitmentApplicationRecord.created_at.desc())
            ).all()
            return [
                CampaignApplicationListItem(
                    candidate_id=candidate.id,
                    candidate_name=candidate.name,
                    candidate_email=candidate.email,
                    application=cls._serialize(session, application),
                )
                for application, candidate in rows
            ]

    @classmethod
    def list_for_candidate(
        cls, context: TenantContext
    ) -> list[CandidateApplicationListItem]:
        if context.role != "candidate":
            raise HTTPException(status_code=403, detail="Candidate access required")
        with SessionLocal() as session:
            rows = session.execute(
                select(RecruitmentApplicationRecord, RecruitmentCampaignRecord)
                .join(
                    CandidateRecord,
                    and_(
                        CandidateRecord.id == RecruitmentApplicationRecord.candidate_id,
                        CandidateRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                    ),
                )
                .join(
                    RecruitmentCampaignRecord,
                    and_(
                        RecruitmentCampaignRecord.id
                        == RecruitmentApplicationRecord.campaign_id,
                        RecruitmentCampaignRecord.organization_id
                        == RecruitmentApplicationRecord.organization_id,
                    ),
                )
                .where(
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                    CandidateRecord.user_id == context.actor_user_id,
                )
                .order_by(RecruitmentApplicationRecord.created_at.desc())
            ).all()
            return [
                CandidateApplicationListItem(
                    campaign_id=campaign.id,
                    job_description=campaign.job_description,
                    application=cls._serialize(session, application),
                )
                for application, campaign in rows
            ]

    @classmethod
    def review_application(
        cls,
        application_id: str,
        context: TenantContext,
        payload: ApplicationReviewRequest,
    ) -> ApplicationResponse:
        if context.role not in {"recruiter", "org_admin", "platform_admin"}:
            raise HTTPException(status_code=403, detail="Application review access denied")
        now = datetime.now(UTC)
        with SessionLocal.begin() as session:
            application = session.execute(
                select(RecruitmentApplicationRecord).where(
                    RecruitmentApplicationRecord.id == application_id,
                    RecruitmentApplicationRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if application is None:
                raise HTTPException(status_code=404, detail="Application not found")
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise HTTPException(status_code=404, detail="Application not found")
            RecruitmentCampaignService._assert_authorized(campaign, context)
            screening = session.execute(
                select(CandidateScreeningRecord).where(
                    CandidateScreeningRecord.application_id == application.id,
                    CandidateScreeningRecord.organization_id == context.organization_id,
                )
            ).scalar_one_or_none()
            if screening is None:
                raise HTTPException(status_code=409, detail="Application has no screening result to review")
            if cls._screening_is_stale(session, application, screening):
                raise HTTPException(
                    status_code=409,
                    detail="Screening result is stale and must be reprocessed before review.",
                )
            assessments = {
                item.criterion_id: item
                for item in session.execute(
                    select(CandidateCriterionAssessmentRecord).where(
                        CandidateCriterionAssessmentRecord.screening_id == screening.id
                    )
                ).scalars()
            }
            for review in payload.criteria:
                assessment = assessments.get(review.criterion_id)
                if assessment is None:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Unknown criterion: {review.criterion_id}",
                    )
                assessment.review_status = review.status
                assessment.review_note = review.note
                assessment.reviewed_by_user_id = context.actor_user_id
                assessment.reviewed_at = now
            application.review_status = (
                "reviewed"
                if all(
                    assessment.review_status != "pending"
                    for assessment in assessments.values()
                )
                else "pending"
            )
            application.reviewed_by_user_id = (
                context.actor_user_id if application.review_status == "reviewed" else None
            )
            application.reviewed_at = (
                now if application.review_status == "reviewed" else None
            )
            application.updated_at = now
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="candidate_screening_reviewed",
                    resource_type="recruitment_application",
                    resource_id=application.id,
                    outcome="allowed",
                    support_reason=context.support_reason,
                )
            )
            return cls._serialize(session, application)

    @staticmethod
    def _serialize(session, application: RecruitmentApplicationRecord) -> ApplicationResponse:
        document = session.execute(
            select(CandidateCVDocumentRecord).where(
                CandidateCVDocumentRecord.application_id == application.id,
                CandidateCVDocumentRecord.organization_id == application.organization_id,
                CandidateCVDocumentRecord.is_active.is_(True),
            )
            .order_by(CandidateCVDocumentRecord.document_version.desc())
            .limit(1)
        ).scalar_one_or_none()
        if document is None:
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application.id,
                    CandidateCVDocumentRecord.organization_id
                    == application.organization_id,
                )
                .order_by(CandidateCVDocumentRecord.document_version.desc())
                .limit(1)
            ).scalar_one_or_none()
        parsed_cv = (
            None
            if document is None or document.parsed_output_json is None
            else json.loads(document.parsed_output_json)
        )
        screening = session.execute(
            select(CandidateScreeningRecord).where(
                CandidateScreeningRecord.application_id == application.id,
                CandidateScreeningRecord.organization_id == application.organization_id,
            )
        ).scalar_one_or_none()
        screening_json: dict[str, Any] | None = None
        if screening is not None:
            snapshot_payload = json.loads(screening.rubric_snapshot_json)
            if isinstance(snapshot_payload, dict):
                rubric_snapshot = snapshot_payload.get("criteria", [])
                metadata = {
                    item.get("criterion_id"): item
                    for item in snapshot_payload.get("assessment_metadata", [])
                    if isinstance(item, dict) and item.get("criterion_id")
                }
            else:
                rubric_snapshot = snapshot_payload
                metadata = {}
            assessments = session.execute(
                select(CandidateCriterionAssessmentRecord)
                .where(CandidateCriterionAssessmentRecord.screening_id == screening.id)
                .order_by(CandidateCriterionAssessmentRecord.criterion_id)
            ).scalars()
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == application.organization_id,
                )
            ).scalar_one_or_none()
            screening_json = {
                "rubric_version": screening.rubric_version,
                "rubric_snapshot": rubric_snapshot,
                "is_stale": CandidateApplicationService._screening_is_stale(
                    session, application, screening, campaign, document
                ),
                "result_source": screening.result_source,
                "synthetic": screening.result_source == "mock",
                "recommendation": "human_review_required",
                "overall_score": None,
                "overall_confidence": None,
                "score_status": "not_scored_insufficient_verified_evidence",
                "review_required": screening.review_required,
                "assessed_at": screening.assessed_at.isoformat(),
                "assessments": [
                    {
                        "criterion_id": item.criterion_id,
                        "criterion_title": item.criterion_title,
                        "category": metadata.get(item.criterion_id, {}).get(
                            "category", "skill"
                        ),
                        "requirement_type": metadata.get(
                            item.criterion_id, {}
                        ).get("requirement_type", "required"),
                        "importance": metadata.get(item.criterion_id, {}).get(
                            "importance", 1.0
                        ),
                        "assessment_status": metadata.get(
                            item.criterion_id, {}
                        ).get("assessment_status", "insufficient_evidence"),
                        "score": item.score,
                        "confidence": metadata.get(item.criterion_id, {}).get(
                            "confidence"
                        ),
                        "evidence": json.loads(item.evidence_json),
                        "explanation": item.explanation,
                        "uncertainty": item.uncertainty,
                        "review_required": item.review_required,
                        "review_status": item.review_status,
                        "review_note": item.review_note,
                        "reviewed_by_user_id": item.reviewed_by_user_id,
                        "reviewed_at": (
                            None if item.reviewed_at is None else item.reviewed_at.isoformat()
                        ),
                    }
                    for item in assessments
                ],
            }
        return ApplicationResponse(
            id=application.id,
            campaign_id=application.campaign_id,
            status=application.status,
            attempt_count=application.attempt_count,
            failure_code=application.failure_code,
            failure_message=application.failure_message,
            review_status=application.review_status,
            created_at=application.created_at,
            updated_at=application.updated_at,
            document=(
                None
                if document is None
                else {
                    "id": document.id,
                    "file_extension": document.file_extension,
                    "media_type": document.media_type,
                    "byte_size": document.byte_size,
                    "sha256": document.sha256,
                    "parse_status": document.parse_status,
                    "parser_version": document.parser_version,
                    "parse_error_code": document.parse_error_code,
                    "document_version": document.document_version,
                    "retry_count": document.retry_count,
                    "queued_at": (
                        None if document.queued_at is None else document.queued_at.isoformat()
                    ),
                    "processing_started_at": (
                        None
                        if document.processing_started_at is None
                        else document.processing_started_at.isoformat()
                    ),
                    "ocr_status": document.ocr_status,
                    "ocr_provider_name": document.ocr_provider_name,
                    "ocr_provider_version": document.ocr_provider_version,
                    "ocr_confidence": document.ocr_confidence,
                    "page_count": document.page_count,
                    "parsed_at": (
                        None if document.parsed_at is None else document.parsed_at.isoformat()
                    ),
                }
            ),
            parsed_cv=parsed_cv,
            screening=screening_json,
        )

    @staticmethod
    def _screening_is_stale(
        session,
        application: RecruitmentApplicationRecord,
        screening: CandidateScreeningRecord,
        campaign: RecruitmentCampaignRecord | None = None,
        document: CandidateCVDocumentRecord | None = None,
    ) -> bool:
        if campaign is None:
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == application.campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == application.organization_id,
                )
            ).scalar_one_or_none()
        if document is None:
            document = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application.id,
                    CandidateCVDocumentRecord.organization_id
                    == application.organization_id,
                )
            ).scalar_one_or_none()
        if (
            campaign is None
            or document is None
            or document.extracted_text is None
            or document.parsed_output_json is None
        ):
            return True

        snapshot_payload = json.loads(screening.rubric_snapshot_json)
        if not isinstance(snapshot_payload, dict):
            return True
        stored_fingerprint = snapshot_payload.get("input_fingerprint")
        if not isinstance(stored_fingerprint, str) or not stored_fingerprint:
            return True
        try:
            current_fingerprint = screening_input_fingerprint(
                json.loads(campaign.competency_rubric_json or "[]"),
                document.extracted_text,
                json.loads(document.parsed_output_json),
                cv_document_id=document.id,
                cv_document_version=document.document_version,
                cv_sha256=document.sha256,
            )
        except IncompatibleRubricError:
            return True
        return current_fingerprint != stored_fingerprint
