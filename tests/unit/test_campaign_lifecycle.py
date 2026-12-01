from __future__ import annotations

import json
import socket
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from apps.api.main import app
from config import settings
from services import email_provider
from services.candidate_application_service import CandidateApplicationService
from services.candidate_communication_service import CandidateCommunicationService
from services.database import (
    AccessAuditRecord,
    CandidateAvailabilityEventRecord,
    CandidateAvailabilityRequestRecord,
    CandidateCommunicationEventRecord,
    CandidateCommunicationRecord,
    InterviewAssessmentRecord,
    InterviewCriterionAssessmentRecord,
    InterviewRecord,
    InterviewScheduleEventRecord,
    InterviewScheduleRecord,
    InterviewScheduleReservationRecord,
    InterviewTurnRecord,
    RecruitmentApplicationRecord,
    RecruitmentCampaignExecutionRecord,
    RecruitmentCampaignHiringOutcomeRecord,
    RecruitmentCampaignRecord,
    SessionLocal,
)
from services.interview_service import InterviewService
from services.recruitment_campaign_orchestrator import RecruitmentCampaignOrchestrator
from services.recruitment_campaign_service import RecruitmentCampaignService
from services.recruitment_campaign_worker import RecruitmentCampaignWorker
from services.report_service import ReportService
from services.tenant_authorization import TenantContext
from tests.unit.tenant_test_utils import (
    create_candidate_through_invitation,
    create_tenant,
    tenant_headers,
)
from tests.unit.test_interview_scheduling import (
    _confirm,
    _future_local_slots,
)
from tests.unit.test_recruitment_candidate_intake import (
    create_approved_campaign,
    make_docx,
    submit_cv,
)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _prepare_candidate_with_worker(
    client: TestClient,
    tenant,
    campaign_id: str,
    candidate_headers: dict[str, str],
    *,
    slot_index: int,
) -> tuple[str, str, dict]:
    uploaded = submit_cv(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        make_docx("Senior engineer built Python and Kubernetes services."),
    )
    assert uploaded.status_code == 202, uploaded.text
    application_id = uploaded.json()["id"]
    processed = CandidateApplicationService.process_dispatched(application_id)
    assert processed is not None and processed.status == "needs_review"
    reviewed = client.post(
        f"/api/v1/recruitment-applications/{application_id}/review",
        json={
            "criteria": [
                {"criterion_id": item["criterion_id"], "status": "confirmed"}
                for item in processed.screening["assessments"]
            ]
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert reviewed.status_code == 200, reviewed.text

    RecruitmentCampaignWorker().dispatch_once()
    RecruitmentCampaignWorker().dispatch_once()
    with SessionLocal() as session:
        communication = session.execute(
            select(CandidateCommunicationRecord).where(
                CandidateCommunicationRecord.application_id == application_id,
                CandidateCommunicationRecord.template_type == "interview_invitation",
            )
        ).scalar_one()
        communication_id = communication.id
        assert session.scalar(
            select(func.count(CandidateAvailabilityRequestRecord.id)).where(
                CandidateAvailabilityRequestRecord.application_id == application_id
            )
        ) == 0
        assert session.scalar(
            select(func.count(CandidateCommunicationRecord.id)).where(
                CandidateCommunicationRecord.application_id == application_id,
                CandidateCommunicationRecord.template_type == "interview_invitation",
            )
        ) == 1
        draft_event = session.execute(
            select(CandidateCommunicationEventRecord).where(
                CandidateCommunicationEventRecord.communication_id
                == communication_id,
                CandidateCommunicationEventRecord.event_type
                == "communication_draft_created",
            )
        ).scalar_one()
        assert draft_event.actor_user_id is None
    submitted = client.post(
        f"/api/v1/candidate-communications/{communication_id}/submit",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert submitted.status_code == 200, submitted.text
    RecruitmentCampaignWorker().dispatch_once()
    with SessionLocal() as session:
        pending_approval = session.get(CandidateCommunicationRecord, communication_id)
        assert pending_approval is not None
        assert pending_approval.status == "awaiting_approval"
        assert session.scalar(
            select(func.count(CandidateAvailabilityRequestRecord.id)).where(
                CandidateAvailabilityRequestRecord.application_id == application_id
            )
        ) == 0
    approved = client.post(
        f"/api/v1/candidate-communications/{communication_id}/approve",
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert approved.status_code == 200, approved.text

    execution_id = _wake_execution(campaign_id)
    reconciled = RecruitmentCampaignOrchestrator.run_dispatched(execution_id)
    assert reconciled is not None and reconciled.status == "awaiting_progress"
    RecruitmentCampaignWorker().dispatch_once()
    with SessionLocal() as session:
        request = session.execute(
            select(CandidateAvailabilityRequestRecord).where(
                CandidateAvailabilityRequestRecord.application_id == application_id
            )
        ).scalar_one()
        assert session.scalar(
            select(func.count(CandidateAvailabilityRequestRecord.id)).where(
                CandidateAvailabilityRequestRecord.application_id == application_id
            )
        ) == 1
        request_event = session.execute(
            select(CandidateAvailabilityEventRecord).where(
                CandidateAvailabilityEventRecord.request_id == request.id,
                CandidateAvailabilityEventRecord.event_type == "request_created",
            )
        ).scalar_one()
        assert request_event.actor_user_id is None
        proposed_windows = json.loads(request.proposed_windows_json)
    selected = proposed_windows[slot_index]
    zone = ZoneInfo(request.timezone_name)
    candidate_window = {
        "start": datetime.fromisoformat(selected["start"])
        .astimezone(zone)
        .isoformat(),
        "end": datetime.fromisoformat(selected["end"])
        .astimezone(zone)
        .isoformat(),
    }
    candidate_response = client.post(
        f"/api/v1/candidate-availability-requests/{request.id}/responses",
        json={
            "idempotency_key": f"r53-candidate-response-{application_id[:16]}",
            "timezone_name": request.timezone_name,
            "windows": [candidate_window],
        },
        headers=tenant_headers(candidate_headers, tenant.organization_id),
    )
    assert candidate_response.status_code == 200, candidate_response.text
    reviewed_availability = client.post(
        f"/api/v1/candidate-availability-requests/{request.id}/review",
        json={"preferred_window_indices": [0]},
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert reviewed_availability.status_code == 200, reviewed_availability.text

    advanced = RecruitmentCampaignWorker().dispatch_once()
    schedule_action = next(
        item
        for item in advanced
        if getattr(item, "action", None) == "schedule_submitted_for_confirmation"
        and getattr(item, "application_id", None) == application_id
    )
    with SessionLocal() as session:
        schedule = session.get(InterviewScheduleRecord, schedule_action.resulting_id)
        assert schedule is not None and schedule.status == "pending_confirmation"
        schedule_payload = {"id": schedule.id, "version": schedule.version}
        schedule_events = session.execute(
            select(InterviewScheduleEventRecord).where(
                InterviewScheduleEventRecord.schedule_id == schedule.id,
                InterviewScheduleEventRecord.event_type.in_(
                    ("proposal_created", "submitted_for_confirmation")
                ),
            )
        ).scalars().all()
        assert len(schedule_events) == 2
        assert all(event.actor_user_id is None for event in schedule_events)
        automation_audits = session.execute(
            select(AccessAuditRecord).where(
                AccessAuditRecord.resource_id == schedule.id,
                AccessAuditRecord.action.in_(
                    ("interview_schedule_proposed", "interview_schedule_submitted")
                ),
            )
        ).scalars().all()
        assert len(automation_audits) == 2
        assert all(audit.actor_user_id is None for audit in automation_audits)

    replayed = RecruitmentCampaignWorker().dispatch_once()
    assert not any(
        getattr(item, "action", None) == "schedule_submitted_for_confirmation"
        and getattr(item, "application_id", None) == application_id
        for item in replayed
    )
    with SessionLocal() as session:
        assert session.scalar(
            select(func.count(InterviewScheduleRecord.id)).where(
                InterviewScheduleRecord.application_id == application_id
            )
        ) == 1

    confirmed = _confirm(
        client,
        tenant,
        schedule_payload,
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "confirmed_internal"
    with SessionLocal() as session:
        assert session.scalar(
            select(InterviewRecord.id).where(
                InterviewRecord.application_id == application_id
            )
        ) is None
    return application_id, communication_id, confirmed.json()


def _complete_candidate_interview(
    client: TestClient,
    tenant,
    campaign_id: str,
    application_id: str,
    schedule: dict,
    candidate_headers: dict[str, str],
) -> tuple[str, dict]:
    headers = tenant_headers(candidate_headers, tenant.organization_id)
    endpoint = (
        f"/api/v1/interview/campaigns/{campaign_id}/applications/"
        f"{application_id}/start"
    )
    first = client.post(
        endpoint,
        json={"schedule_id": schedule["id"], "mode": "text"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    replay = client.post(
        endpoint,
        json={"schedule_id": schedule["id"], "mode": "text"},
        headers=headers,
    )
    assert replay.status_code == 200
    assert replay.json()["interview_id"] == first.json()["interview_id"]

    state = first.json()
    interview_id = state["interview_id"]
    for index in range(10):
        if state["status"] == "completed":
            break
        response = client.post(
            f"/api/v1/interview/{interview_id}/answer",
            json={
                "turn_id": f"campaign-turn-{application_id[:8]}-{index}",
                "answer": (
                    "I built and deployed Python and Kubernetes services, "
                    "then improved production latency by 30 percent."
                ),
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        state = response.json()
    assert state["status"] == "completed"
    # Candidate responses are an allowlist (Phase E); campaign provenance and the
    # rubric snapshot are internal, so read them from the persisted state.
    assert "rubric_snapshot" not in state
    with SessionLocal() as session:
        record = session.get(InterviewRecord, interview_id)
        assert record is not None
        state = {**json.loads(record.state_json), "candidate_id": record.candidate_id}
    assert state["rubric_snapshot"]
    report = ReportService().build_report(
        state["candidate_id"],
        interview_id,
        organization_id=tenant.organization_id,
    )
    assert report["is_final"] is True
    assert report["campaign"] == {
        "campaign_id": campaign_id,
        "application_id": application_id,
        "schedule_id": schedule["id"],
        "objective_version": state["objective_version"],
        "plan_version": state["plan_version"],
        "rubric_snapshot": state["rubric_snapshot"],
    }
    return interview_id, report


def _finalize_evaluation_for_application(
    client: TestClient,
    tenant,
    application_id: str,
) -> None:
    with SessionLocal() as session:
        interview = session.execute(
            select(InterviewRecord).where(
                InterviewRecord.application_id == application_id
            )
        ).scalar_one_or_none()
        if interview is None:
            return
        assessments = session.execute(
            select(InterviewCriterionAssessmentRecord).where(
                InterviewCriterionAssessmentRecord.interview_id == interview.id
            )
        ).scalars().all()
        interview_id = interview.id
    headers = tenant_headers(tenant.recruiter_headers, tenant.organization_id)
    for assessment in assessments:
        if assessment.reviewed_status is None:
            response = client.post(
                f"/api/v1/interview/{interview_id}/evaluation/assessments/"
                f"{assessment.id}/override",
                json={
                    "reviewed_status": (
                        assessment.assessment_status
                        if assessment.assessment_status
                        in {"meets", "partially_meets", "does_not_meet",
                            "insufficient_evidence", "not_applicable"}
                        else "insufficient_evidence"
                    ),
                    "reason": "Recruiter finalized the synthetic evaluation.",
                },
                headers=headers,
            )
            assert response.status_code == 200, response.text
    finalized = client.post(
        f"/api/v1/interview/{interview_id}/evaluation/finalize",
        json={"reason": "Recruiter finalized the completed interview evaluation."},
        headers=headers,
    )
    assert finalized.status_code == 200, finalized.text


def _record_hire(client: TestClient, tenant, campaign_id: str, application_id: str):
    _finalize_evaluation_for_application(client, tenant, application_id)
    response = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/applications/{application_id}/outcome",
        json={
            "outcome": "hired",
            "criteria_satisfied": True,
            "idempotency_key": f"hire-{application_id[:20]}",
            "reason": "Administrator confirmed the approved hiring criteria.",
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _wake_execution(campaign_id: str) -> str:
    with SessionLocal.begin() as session:
        execution = session.execute(
            select(RecruitmentCampaignExecutionRecord).where(
                RecruitmentCampaignExecutionRecord.campaign_id == campaign_id
            )
        ).scalar_one()
        execution.available_at = datetime.now(UTC) - timedelta(seconds=1)
        return execution.id


def _finish_cancellation(campaign_id: str) -> None:
    for _ in range(64):
        RecruitmentCampaignService.process_cancellation_once(limit=1)
        with SessionLocal() as session:
            campaign = session.get(RecruitmentCampaignRecord, campaign_id)
            assert campaign is not None
            if campaign.cancellation_propagation_status == "completed":
                return
            assert campaign.cancellation_propagation_status != "failed"
    raise AssertionError("Campaign cancellation propagation did not complete")


def _setup_offline_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "offline_simulation")
    monkeypatch.setattr(
        email_provider.smtplib,
        "SMTP",
        lambda *args, **kwargs: pytest.fail("campaign test attempted SMTP"),
    )
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *args, **kwargs: pytest.fail("campaign test attempted a network connection"),
    )


def test_approved_campaign_recovers_across_intake_to_explicit_hiring_outcomes(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)

    tenant = create_tenant(client)
    _, first_headers, _, _ = create_candidate_through_invitation(client, tenant)
    policy_windows = _future_local_slots(count=2)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in policy_windows
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    execution = RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    assert execution.status == "awaiting_progress"

    first_application, first_communication, first_schedule = _prepare_candidate_with_worker(
        client,
        tenant,
        campaign_id,
        first_headers,
        slot_index=0,
    )
    first_interview, first_report = _complete_candidate_interview(
        client,
        tenant,
        campaign_id,
        first_application,
        first_schedule,
        first_headers,
    )
    execution_id = _wake_execution(campaign_id)
    reconciled = RecruitmentCampaignOrchestrator.run_dispatched(execution_id)
    assert reconciled is not None and reconciled.status == "awaiting_progress"
    assert first_report["campaign"]["rubric_snapshot"]
    with SessionLocal() as session:
        persisted_interview = session.execute(
            select(InterviewRecord).where(
                InterviewRecord.id == first_interview,
                InterviewRecord.campaign_id == campaign_id,
                InterviewRecord.application_id == first_application,
                InterviewRecord.schedule_id == first_schedule["id"],
            )
        ).scalar_one()
        assert persisted_interview.rubric_snapshot_json == json.dumps(
            first_report["campaign"]["rubric_snapshot"],
            separators=(",", ":"),
        )
    before_hire = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert before_hire.status_code == 200
    assert before_hire.json()["qualifying_hires"] == 0
    assert before_hire.json()["objective_status"] == "active"
    first_progress = next(
        item
        for item in before_hire.json()["application_workflows"]
        if item["application_id"] == first_application
    )
    assert first_progress["stage"] == "awaiting_hiring_decision"
    assert first_progress["work_status"] == "pending"
    assert first_progress["handoffs"]["waiting_on"] == "recruiter_or_authorized_reviewer"

    first_outcome = _record_hire(client, tenant, campaign_id, first_application)
    replayed_outcome = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/applications/"
        f"{first_application}/outcome",
        json={
            "outcome": "hired",
            "criteria_satisfied": True,
            "idempotency_key": f"hire-{first_application[:20]}",
            "reason": "Administrator confirmed the approved hiring criteria.",
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert replayed_outcome.status_code == 201, replayed_outcome.text
    assert replayed_outcome.json()["id"] == first_outcome["id"]
    with SessionLocal() as session:
        assert session.scalar(
            select(func.count(RecruitmentCampaignHiringOutcomeRecord.id)).where(
                RecruitmentCampaignHiringOutcomeRecord.idempotency_key
                == f"hire-{first_application[:20]}"
            )
        ) == 1
        assert session.scalar(
            select(func.count(CandidateCommunicationRecord.id)).where(
                CandidateCommunicationRecord.idempotency_key
                == f"outcome:{first_outcome['id']}"
            )
        ) == 1
    intermediate = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    assert intermediate["target_headcount"] == 2
    assert intermediate["qualifying_hires"] == 1
    assert intermediate["remaining_hires"] == 1
    assert intermediate["objective_status"] == "active"

    _, other_headers, _, _ = create_candidate_through_invitation(
        client, tenant
    )
    second_application, second_communication, second_schedule = _prepare_candidate_with_worker(
        client,
        tenant,
        campaign_id,
        other_headers,
        slot_index=1,
    )
    assert second_application != first_application
    second_interview, _ = _complete_candidate_interview(
        client,
        tenant,
        campaign_id,
        second_application,
        second_schedule,
        other_headers,
    )
    assert second_interview != first_interview
    _record_hire(client, tenant, campaign_id, second_application)
    assert CandidateApplicationService.discover_eligible(10) == []
    assert CandidateCommunicationService.discover_eligible(10) == []

    execution_id = _wake_execution(campaign_id)
    recovered = RecruitmentCampaignOrchestrator.run_dispatched(execution_id)
    assert recovered is not None and recovered.status == "completed"
    progress = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert progress.status_code == 200
    payload = progress.json()
    assert payload["objective_status"] == "target_achieved"
    assert payload["qualifying_hires"] == 2
    assert payload["remaining_hires"] == 0
    assert {item["stage"] for item in payload["application_workflows"]} == {"hired"}

    for communication_id in (first_communication, second_communication):
        with SessionLocal() as session:
            communication = session.get(CandidateCommunicationRecord, communication_id)
            assert communication is not None
            assert communication.delivery_status == "simulated"
            assert communication.sent_at is None

    with SessionLocal() as session:
        outcome_communication = session.execute(
            select(CandidateCommunicationRecord).where(
                CandidateCommunicationRecord.application_id == second_application,
                CandidateCommunicationRecord.idempotency_key.like("outcome:%"),
            )
        ).scalar_one()
        assert outcome_communication.status == "draft"
        outcome_communication_id = outcome_communication.id
    submitted_outcome = client.post(
        f"/api/v1/candidate-communications/{outcome_communication_id}/submit",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert submitted_outcome.status_code == 200, submitted_outcome.text
    approved_outcome = client.post(
        f"/api/v1/candidate-communications/{outcome_communication_id}/approve",
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert approved_outcome.status_code == 200, approved_outcome.text
    assert outcome_communication_id in CandidateCommunicationService.discover_eligible(10)
    delivered_outcome = CandidateCommunicationService.process_dispatched(
        outcome_communication_id
    )
    assert delivered_outcome is not None
    assert delivered_outcome.status == "simulated"


def test_missing_and_invalid_automation_policy_produces_actionable_waiting_states(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    campaign_id = create_approved_campaign(client, tenant, campaign_automation=None)
    execution = RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    assert execution.status == "awaiting_progress"

    uploaded = submit_cv(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        make_docx("Backend engineer with Python expertise."),
    )
    assert uploaded.status_code == 202
    application_id = uploaded.json()["id"]
    processed = CandidateApplicationService.process_dispatched(application_id)
    assert processed is not None and processed.status == "needs_review"
    reviewed = client.post(
        f"/api/v1/recruitment-applications/{application_id}/review",
        json={
            "criteria": [
                {"criterion_id": item["criterion_id"], "status": "confirmed"}
                for item in processed.screening["assessments"]
            ]
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert reviewed.status_code == 200

    RecruitmentCampaignWorker().dispatch_once()
    with SessionLocal() as session:
        communication = session.execute(
            select(CandidateCommunicationRecord).where(
                CandidateCommunicationRecord.application_id == application_id,
                CandidateCommunicationRecord.template_type == "interview_invitation",
            )
        ).scalar_one()
        communication_id = communication.id

    client.post(
        f"/api/v1/candidate-communications/{communication_id}/submit",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    client.post(
        f"/api/v1/candidate-communications/{communication_id}/approve",
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )

    RecruitmentCampaignWorker().dispatch_once()

    execution_id = _wake_execution(campaign_id)
    reconciled = RecruitmentCampaignOrchestrator.run_dispatched(execution_id)
    assert reconciled is not None

    with SessionLocal() as session:
        assert session.scalar(
            select(func.count(CandidateAvailabilityRequestRecord.id)).where(
                CandidateAvailabilityRequestRecord.application_id == application_id
            )
        ) == 0

    progress = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    workflow = next(
        w for w in progress["application_workflows"] if w["application_id"] == application_id
    )
    assert workflow["stage"] == "awaiting_scheduling_policy"
    assert workflow["handoffs"]["waiting_on"] == "campaign_owner_or_authorized_admin"
    assert workflow["handoffs"]["blocking_reason"] == "approved_explicit_scheduling_policy_required"

    expired_policy = {
        "response_deadline": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        "interview_duration_minutes": 30,
        "timezone_name": "UTC",
        "proposed_windows": [
            {
                "start": (datetime.now(UTC) - timedelta(hours=2)).isoformat(),
                "end": (datetime.now(UTC) - timedelta(hours=1, minutes=30)).isoformat(),
            }
        ],
        "interviewer_user_id": tenant.recruiter["id"],
        "exclusive_resources": [],
    }
    with SessionLocal.begin() as session:
        camp = session.get(RecruitmentCampaignRecord, campaign_id)
        reqs = json.loads(camp.structured_requirements_json)
        reqs["campaign_automation"] = expired_policy
        camp.structured_requirements_json = json.dumps(reqs)

    execution_id = _wake_execution(campaign_id)
    reconciled = RecruitmentCampaignOrchestrator.run_dispatched(execution_id)
    assert reconciled is not None

    progress2 = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    workflow2 = next(
        w for w in progress2["application_workflows"] if w["application_id"] == application_id
    )
    assert workflow2["stage"] == "needs_attention"
    assert workflow2["handoffs"]["waiting_on"] == "authorized_operator"
    assert workflow2["handoffs"]["blocking_reason"] == "approved_scheduling_policy_expired"


def test_version_change_and_stale_claim_commit_fencing(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    campaign_id = create_approved_campaign(client, tenant)
    execution = RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    assert execution.status == "awaiting_progress"

    stale_token = "stale-worker-token-999"
    now = datetime.now(UTC)
    with SessionLocal.begin() as session:
        rec = session.get(RecruitmentCampaignExecutionRecord, execution.id)
        rec.status = "running"
        rec.lease_token = stale_token
        rec.lease_expires_at = now + timedelta(seconds=60)

    with SessionLocal.begin() as session:
        camp = session.get(RecruitmentCampaignRecord, campaign_id)
        camp.plan_version += 1
        camp.approval_state = "pending_review"

    context = TenantContext(
        actor_user_id=tenant.recruiter["id"],
        organization_id=tenant.organization_id,
        role="recruiter",
        is_automated=True,
    )
    res = RecruitmentCampaignOrchestrator._run(
        execution.id,
        context,
        provider=None,
        worker_internal=True,
    )
    assert res.status == "needs_attention"
    assert res.failure_code == "campaign_approval_revoked"

    campaign_b_id = create_approved_campaign(client, tenant)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    uploaded = submit_cv(
        client,
        tenant,
        candidate_headers,
        campaign_b_id,
        make_docx("Python software engineer."),
    )
    assert uploaded.status_code == 202
    app_id = uploaded.json()["id"]

    from services.candidate_screening import CandidateScreeningResult
    screening = CandidateScreeningResult(
        rubric_version="stale-claim-rubric",
        rubric_snapshot=[],
        assessments=[],
    )
    stale_result = CandidateApplicationService._persist_screening(
        app_id,
        tenant.organization_id,
        "non-matching-lease-token",
        "some text",
        {"parsed": True},
        screening,
    )
    assert stale_result is None

    with SessionLocal() as session:
        app_rec = session.get(RecruitmentApplicationRecord, app_id)
        assert app_rec.status == "pending"


def test_replaying_and_worker_restart_are_strictly_idempotent(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    policy_windows = _future_local_slots(count=2)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in policy_windows
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )

    uploaded = submit_cv(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        make_docx("Senior developer with Python and Kubernetes."),
    )
    app_id = uploaded.json()["id"]
    processed = CandidateApplicationService.process_dispatched(app_id)
    assert processed is not None and processed.status == "needs_review"
    client.post(
        f"/api/v1/recruitment-applications/{app_id}/review",
        json={
            "criteria": [
                {"criterion_id": item["criterion_id"], "status": "confirmed"}
                for item in processed.screening["assessments"]
            ]
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )

    worker = RecruitmentCampaignWorker()
    for _ in range(5):
        worker.dispatch_once()

    with SessionLocal() as session:
        comms = session.execute(
            select(CandidateCommunicationRecord).where(
                CandidateCommunicationRecord.application_id == app_id
            )
        ).scalars().all()
        assert len(comms) == 1
        comm_id = comms[0].id

    client.post(
        f"/api/v1/candidate-communications/{comm_id}/submit",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    client.post(
        f"/api/v1/candidate-communications/{comm_id}/approve",
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )

    for _ in range(5):
        worker.dispatch_once()

    with SessionLocal() as session:
        requests = session.execute(
            select(CandidateAvailabilityRequestRecord).where(
                CandidateAvailabilityRequestRecord.application_id == app_id
            )
        ).scalars().all()
        assert len(requests) == 1
        req = requests[0]
        proposed = json.loads(req.proposed_windows_json)

    zone = ZoneInfo(req.timezone_name)
    slot = proposed[0]
    client.post(
        f"/api/v1/candidate-availability-requests/{req.id}/responses",
        json={
            "idempotency_key": f"idemp-resp-{app_id[:16]}",
            "timezone_name": req.timezone_name,
            "windows": [
                {
                    "start": datetime.fromisoformat(slot["start"]).astimezone(zone).isoformat(),
                    "end": datetime.fromisoformat(slot["end"]).astimezone(zone).isoformat(),
                }
            ],
        },
        headers=tenant_headers(candidate_headers, tenant.organization_id),
    )
    client.post(
        f"/api/v1/candidate-availability-requests/{req.id}/review",
        json={"preferred_window_indices": [0]},
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )

    for _ in range(5):
        worker.dispatch_once()

    with SessionLocal() as session:
        schedules = session.execute(
            select(InterviewScheduleRecord).where(
                InterviewScheduleRecord.application_id == app_id
            )
        ).scalars().all()
        assert len(schedules) == 1


def test_failure_on_one_application_does_not_block_unrelated_applications(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, headers_a, _, _ = create_candidate_through_invitation(client, tenant)
    _, headers_b, _, _ = create_candidate_through_invitation(client, tenant)
    campaign_id = create_approved_campaign(client, tenant)
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )

    upload_a = submit_cv(client, tenant, headers_a, campaign_id, make_docx("Candidate A CV"))
    assert upload_a.status_code == 202
    app_a_id = upload_a.json()["id"]

    with SessionLocal.begin() as session:
        rec_a = session.get(RecruitmentApplicationRecord, app_a_id)
        rec_a.status = "needs_attention"
        rec_a.failure_code = "cv_corrupted"
        rec_a.failure_message = "CV parsing could not extract valid text"

    upload_b = submit_cv(client, tenant, headers_b, campaign_id, make_docx("Candidate B CV with Python experience"))
    assert upload_b.status_code == 202
    app_b_id = upload_b.json()["id"]

    worker = RecruitmentCampaignWorker()
    eligible_applications = CandidateApplicationService.discover_eligible(1000)
    assert app_b_id in eligible_applications
    for _ in range(eligible_applications.index(app_b_id) + 1):
        worker.dispatch_once()

    with SessionLocal() as session:
        rec_b = session.get(RecruitmentApplicationRecord, app_b_id)
        assert rec_b is not None and rec_b.status == "needs_review"
        rec_a = session.get(RecruitmentApplicationRecord, app_a_id)
        assert rec_a.status == "needs_attention"

    processed_b = CandidateApplicationService.get_application(
        app_b_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    reviewed_b = client.post(
        f"/api/v1/recruitment-applications/{app_b_id}/review",
        json={
            "criteria": [
                {"criterion_id": item["criterion_id"], "status": "confirmed"}
                for item in processed_b.screening["assessments"]
            ]
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert reviewed_b.status_code == 200, reviewed_b.text

    worker.dispatch_once()
    with SessionLocal() as session:
        comm_b = session.execute(
            select(CandidateCommunicationRecord).where(
                CandidateCommunicationRecord.application_id == app_b_id
            )
        ).scalar_one_or_none()
        assert comm_b is not None
        assert comm_b.status == "draft"


def test_target_reached_prevents_dispatch_and_interview_starts(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, headers_1, _, _ = create_candidate_through_invitation(client, tenant)
    _, headers_2, _, _ = create_candidate_through_invitation(client, tenant)
    policy_windows = _future_local_slots(count=2)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in policy_windows
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )

    with SessionLocal.begin() as session:
        camp = session.get(RecruitmentCampaignRecord, campaign_id)
        obj = json.loads(camp.objective_json)
        obj["target_headcount"] = 1
        camp.objective_json = json.dumps(obj)

    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )

    app_1, _, sched_1 = _prepare_candidate_with_worker(
        client, tenant, campaign_id, headers_1, slot_index=0
    )
    app_2, _, sched_2 = _prepare_candidate_with_worker(
        client, tenant, campaign_id, headers_2, slot_index=1
    )

    interview_1_id, _ = _complete_candidate_interview(
        client, tenant, campaign_id, app_1, sched_1, headers_1
    )
    _record_hire(client, tenant, campaign_id, app_1)

    progress = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    assert progress["objective_status"] == "target_achieved"
    assert progress["qualifying_hires"] == 1
    assert progress["remaining_hires"] == 0

    start_2 = client.post(
        f"/api/v1/interview/campaigns/{campaign_id}/applications/{app_2}/start",
        json={"schedule_id": sched_2["id"], "mode": "text"},
        headers=tenant_headers(headers_2, tenant.organization_id),
    )
    assert start_2.status_code == 409
    assert "Campaign hiring target has already been achieved" in start_2.text

    replay_1 = client.post(
        f"/api/v1/interview/campaigns/{campaign_id}/applications/{app_1}/start",
        json={"schedule_id": sched_1["id"], "mode": "text"},
        headers=tenant_headers(headers_1, tenant.organization_id),
    )
    assert replay_1.status_code == 200
    assert replay_1.json()["interview_id"] == interview_1_id

    with SessionLocal.begin() as session:
        pending_application = session.get(RecruitmentApplicationRecord, app_2)
        assert pending_application is not None
        pending_application.status = "pending"
        pending_invitation = session.execute(
            select(CandidateCommunicationRecord).where(
                CandidateCommunicationRecord.application_id == app_2,
                CandidateCommunicationRecord.template_type == "interview_invitation",
            )
        ).scalar_one()
        pending_invitation.status = "approved"

    assert app_2 not in CandidateApplicationService.discover_eligible(1000)
    assert pending_invitation.id not in CandidateCommunicationService.discover_eligible(1000)


def test_expired_deadline_and_terminal_outcomes_do_not_busy_loop(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    campaign_id = create_approved_campaign(client, tenant)
    execution = RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    assert execution.status == "awaiting_progress"

    past_date = (date.today() - timedelta(days=2)).isoformat()
    with SessionLocal.begin() as session:
        camp = session.get(RecruitmentCampaignRecord, campaign_id)
        obj = json.loads(camp.objective_json)
        obj["deadline"] = past_date
        camp.objective_json = json.dumps(obj)

    execution_id = _wake_execution(campaign_id)
    reconciled = RecruitmentCampaignOrchestrator.run_dispatched(execution_id)
    assert reconciled is not None
    assert reconciled.status == "needs_attention"
    assert reconciled.failure_code == "campaign_deadline_passed"
    assert reconciled.available_at is None

    eligible = RecruitmentCampaignOrchestrator.discover_eligible(10)
    assert execution_id not in eligible

    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    uploaded = submit_cv(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        make_docx("Candidate for rejection"),
    )
    app_id = uploaded.json()["id"]
    # Outcomes require a human-reviewed screening first.
    processed = CandidateApplicationService.process_dispatched(app_id)
    assert processed is not None and processed.status == "needs_review"
    reviewed = client.post(
        f"/api/v1/recruitment-applications/{app_id}/review",
        json={
            "criteria": [
                {"criterion_id": item["criterion_id"], "status": "confirmed"}
                for item in processed.screening["assessments"]
            ]
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert reviewed.status_code == 200, reviewed.text

    reject_res = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/applications/{app_id}/outcome",
        json={
            "outcome": "rejected",
            "criteria_satisfied": False,
            "idempotency_key": f"reject-{app_id[:20]}",
            "reason": "Does not meet required qualifications.",
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert reject_res.status_code == 201
    assert RecruitmentCampaignOrchestrator.advance_application_once(app_id) is None


def test_non_qualifying_outcomes_do_not_count_toward_headcount_target(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    policy_windows = _future_local_slots(count=2)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in policy_windows
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )

    app_id, _, sched = _prepare_candidate_with_worker(
        client, tenant, campaign_id, candidate_headers, slot_index=0
    )
    _complete_candidate_interview(
        client, tenant, campaign_id, app_id, sched, candidate_headers
    )

    progress = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    assert progress["qualifying_hires"] == 0
    assert progress["objective_status"] == "active"

    outcome_res = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/applications/{app_id}/outcome",
        json={
            "outcome": "hired",
            "criteria_satisfied": False,
            "idempotency_key": f"hire-unsatisfied-{app_id[:16]}",
            "reason": "Hired without satisfying criteria.",
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert outcome_res.status_code == 409
    assert "Finalized interview evaluation is required" in outcome_res.text

    progress2 = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/progress",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    assert progress2["qualifying_hires"] == 0
    assert progress2["remaining_hires"] == 2


def test_campaign_pause_resume_and_cancel_are_idempotent(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    campaign_id = create_approved_campaign(client, tenant)
    headers = tenant_headers(tenant.org_admin_headers, tenant.organization_id)

    paused = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/lifecycle",
        json={
            "action": "pause",
            "idempotency_key": "campaign-pause-0001",
            "reason": "Temporary operational pause.",
        },
        headers=headers,
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["lifecycle_state"] == "paused"

    replayed_pause = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/lifecycle",
        json={
            "action": "pause",
            "idempotency_key": "campaign-pause-0002",
            "reason": "Temporary operational pause.",
        },
        headers=headers,
    )
    assert replayed_pause.status_code == 200

    resumed = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/lifecycle",
        json={
            "action": "resume",
            "idempotency_key": "campaign-resume-0001",
            "reason": None,
        },
        headers=headers,
    )
    assert resumed.status_code == 200
    assert resumed.json()["lifecycle_state"] == "active"

    cancelled = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/lifecycle",
        json={
            "action": "cancel",
            "idempotency_key": "campaign-cancel-0001",
            "reason": "Synthetic campaign cancellation.",
        },
        headers=headers,
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["lifecycle_state"] == "cancelled"
    assert cancelled.json()["approval_state"] == "rejected"
    assert cancelled.json()["cancellation_propagation_status"] == "pending"

    replayed_cancel = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/lifecycle",
        json={
            "action": "cancel",
            "idempotency_key": "campaign-cancel-0002",
            "reason": "Synthetic campaign cancellation.",
        },
        headers=headers,
    )
    assert replayed_cancel.status_code == 200
    assert replayed_cancel.json()["lifecycle_state"] == "cancelled"


def test_campaign_cancellation_stops_active_application_and_releases_schedule(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, first_candidate_headers, _, _ = create_candidate_through_invitation(
        client, tenant
    )
    _, second_candidate_headers, _, _ = create_candidate_through_invitation(
        client, tenant
    )
    _, withdrawn_candidate_headers, _, _ = create_candidate_through_invitation(
        client, tenant
    )
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in _future_local_slots(count=2)
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    first_application_id, _, first_schedule = _prepare_candidate_with_worker(
        client, tenant, campaign_id, first_candidate_headers, slot_index=0
    )
    first_interview_id, _ = _complete_candidate_interview(
        client,
        tenant,
        campaign_id,
        first_application_id,
        first_schedule,
        first_candidate_headers,
    )
    _record_hire(client, tenant, campaign_id, first_application_id)

    application_id, _, schedule = _prepare_candidate_with_worker(
        client, tenant, campaign_id, second_candidate_headers, slot_index=1
    )
    draft = client.post(
        f"/api/v1/recruitment-applications/{application_id}/communications",
        json={
            "template_type": "status_update",
            "idempotency_key": "pending-campaign-cancellation",
        },
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert draft.status_code == 201, draft.text
    communication_id = draft.json()["id"]
    submitted = client.post(
        f"/api/v1/candidate-communications/{communication_id}/submit",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["status"] == "awaiting_approval"
    withdrawn_upload = submit_cv(
        client,
        tenant,
        withdrawn_candidate_headers,
        campaign_id,
        make_docx("Synthetic candidate who withdraws before cancellation."),
    )
    assert withdrawn_upload.status_code == 202, withdrawn_upload.text
    withdrawn_application_id = withdrawn_upload.json()["id"]
    withdrawn = client.post(
        f"/api/v1/recruitment-applications/{withdrawn_application_id}/withdraw",
        json={"reason": "Synthetic candidate withdraws before cancellation."},
        headers=tenant_headers(
            withdrawn_candidate_headers, tenant.organization_id
        ),
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["status"] == "withdrawn"

    cancelled = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/lifecycle",
        json={
            "action": "cancel",
            "idempotency_key": "campaign-cancel-active-application",
            "reason": "Campaign cancelled during synthetic test.",
        },
        headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["cancellation_propagation_status"] == "pending"
    assert application_id not in CandidateApplicationService.discover_eligible(1000)
    assert communication_id not in CandidateCommunicationService.discover_eligible(1000)
    blocked_start = client.post(
        f"/api/v1/interview/campaigns/{campaign_id}/applications/"
        f"{application_id}/start",
        json={"schedule_id": schedule["id"], "mode": "text"},
        headers=tenant_headers(second_candidate_headers, tenant.organization_id),
    )
    assert blocked_start.status_code == 409, blocked_start.text
    blocked_draft = client.post(
        f"/api/v1/recruitment-applications/{application_id}/communications",
        json={
            "template_type": "status_update",
            "idempotency_key": "draft-after-campaign-cancellation",
        },
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert blocked_draft.status_code == 409, blocked_draft.text

    monkeypatch.setattr(RecruitmentCampaignService, "CANCELLATION_BATCH_SIZE", 1)
    with SessionLocal() as session:
        ordered_application_ids = list(
            session.execute(
                select(RecruitmentApplicationRecord.id)
                .where(RecruitmentApplicationRecord.campaign_id == campaign_id)
                .order_by(RecruitmentApplicationRecord.id)
            ).scalars()
        )
        assert len(ordered_application_ids) == 3
        assert session.get(
            RecruitmentApplicationRecord, application_id
        ).status == "needs_review"

    original_cancel_applications = (
        RecruitmentCampaignService._cancel_applications_page
    )

    def fail_after_application_update(session, campaign, cursor, now):
        original_cancel_applications(session, campaign, cursor, now)
        raise OperationalError("injected batch failure", {}, RuntimeError("transient"))

    monkeypatch.setattr(
        RecruitmentCampaignService,
        "_cancel_applications_page",
        staticmethod(fail_after_application_update),
    )
    assert RecruitmentCampaignService.process_cancellation_once(limit=1) == 1
    with SessionLocal() as session:
        application = session.get(RecruitmentApplicationRecord, application_id)
        campaign = session.get(RecruitmentCampaignRecord, campaign_id)
        assert application is not None and application.status == "needs_review"
        assert campaign is not None
        assert campaign.cancellation_propagation_status == "pending"
        assert campaign.cancellation_propagation_error_code == "database_error"
        assert campaign.cancellation_propagation_cursor is None

    monkeypatch.setattr(
        RecruitmentCampaignService,
        "_cancel_applications_page",
        original_cancel_applications,
    )
    with SessionLocal.begin() as session:
        campaign = session.get(RecruitmentCampaignRecord, campaign_id)
        campaign.cancellation_propagation_available_at = datetime.now(UTC)

    original_process_batch = RecruitmentCampaignService._process_cancellation_batch

    def crash_after_claim(campaign_id, lease_token, now):
        raise RuntimeError("simulated worker crash")

    monkeypatch.setattr(
        RecruitmentCampaignService,
        "_process_cancellation_batch",
        staticmethod(crash_after_claim),
    )
    with pytest.raises(RuntimeError, match="simulated worker crash"):
        RecruitmentCampaignService.process_cancellation_once(limit=1)
    with SessionLocal.begin() as session:
        campaign = session.get(RecruitmentCampaignRecord, campaign_id)
        assert campaign is not None
        assert campaign.cancellation_propagation_status == "processing"
        campaign.cancellation_propagation_lease_expires_at = (
            datetime.now(UTC) - timedelta(seconds=1)
        )
    monkeypatch.setattr(
        RecruitmentCampaignService,
        "_process_cancellation_batch",
        original_process_batch,
    )
    assert RecruitmentCampaignService.process_cancellation_once(limit=1) == 1
    with SessionLocal() as session:
        campaign = session.get(RecruitmentCampaignRecord, campaign_id)
        assert campaign is not None
        assert campaign.cancellation_propagation_status == "pending"
        assert campaign.cancellation_propagation_phase == "applications"
        assert campaign.cancellation_propagation_cursor == ordered_application_ids[0]
        assert session.scalar(
            select(func.count(RecruitmentApplicationRecord.id)).where(
                RecruitmentApplicationRecord.campaign_id == campaign_id,
                RecruitmentApplicationRecord.status == "cancelled",
            )
        ) <= 1

    _finish_cancellation(campaign_id)

    with SessionLocal() as session:
        application = session.get(RecruitmentApplicationRecord, application_id)
        communication = session.get(CandidateCommunicationRecord, communication_id)
        persisted_schedule = session.get(InterviewScheduleRecord, schedule["id"])
        execution = session.execute(
            select(RecruitmentCampaignExecutionRecord).where(
                RecruitmentCampaignExecutionRecord.campaign_id == campaign_id
            )
        ).scalar_one()
        assert application is not None and application.status == "cancelled"
        assert communication is not None and communication.status == "cancelled"
        assert persisted_schedule is not None and persisted_schedule.status == "cancelled"
        assert session.scalar(
            select(func.count(InterviewScheduleReservationRecord.id)).where(
                InterviewScheduleReservationRecord.schedule_id == schedule["id"]
            )
        ) == 0
        assert execution.status == "cancelled"
        preserved_application = session.get(
            RecruitmentApplicationRecord, first_application_id
        )
        preserved_interview = session.get(InterviewRecord, first_interview_id)
        preserved_outcome = session.execute(
            select(RecruitmentCampaignHiringOutcomeRecord).where(
                RecruitmentCampaignHiringOutcomeRecord.application_id
                == first_application_id
            )
        ).scalar_one()
        assert (
            preserved_application is not None
            and preserved_application.status == "needs_review"
        )
        assert preserved_interview is not None
        assert json.loads(preserved_interview.state_json)["status"] == "completed"
        assert preserved_interview.evaluation_status == "finalized"
        assert preserved_outcome.outcome == "hired"
        campaign = session.get(RecruitmentCampaignRecord, campaign_id)
        assert campaign is not None
        assert campaign.cancellation_propagation_status == "completed"
        withdrawn_application = session.get(
            RecruitmentApplicationRecord, withdrawn_application_id
        )
        assert (
            withdrawn_application is not None
            and withdrawn_application.status == "withdrawn"
        )


def test_inflight_turn_cannot_restore_interview_after_campaign_cancellation(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in _future_local_slots(count=1)
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    application_id, _, schedule = _prepare_candidate_with_worker(
        client, tenant, campaign_id, candidate_headers, slot_index=0
    )
    candidate_request_headers = tenant_headers(
        candidate_headers, tenant.organization_id
    )
    started = client.post(
        f"/api/v1/interview/campaigns/{campaign_id}/applications/"
        f"{application_id}/start",
        json={"schedule_id": schedule["id"], "mode": "text"},
        headers=candidate_request_headers,
    )
    assert started.status_code == 200, started.text
    interview_id = started.json()["interview_id"]

    original_process_turn = InterviewService._process_turn

    def cancel_after_turn_claim(
        service,
        processing_interview_id,
        answer,
        turn_id,
        user_id,
        role,
        organization_id,
    ):
        with SessionLocal.begin() as session:
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == tenant.organization_id,
                )
            ).scalar_one()
            campaign.lifecycle_state = "cancelled"
            campaign.approval_state = "rejected"
            interview = session.get(InterviewRecord, processing_interview_id)
            state = json.loads(interview.state_json)
            state["status"] = "cancelled"
            state["evaluation_status"] = "stale"
            interview.evaluation_status = "stale"
            interview.state_json = json.dumps(state)
        return original_process_turn(
            service,
            processing_interview_id,
            answer,
            turn_id,
            user_id,
            role,
            organization_id,
        )

    monkeypatch.setattr(
        InterviewService,
        "_process_turn",
        cancel_after_turn_claim,
    )
    response = client.post(
        f"/api/v1/interview/{interview_id}/answer",
        json={
            "turn_id": "turn-cancelled-before-commit",
            "answer": "I delivered a synthetic Python service.",
        },
        headers=candidate_request_headers,
    )
    assert response.status_code == 409, response.text
    with SessionLocal() as session:
        interview = session.get(InterviewRecord, interview_id)
        turn = session.execute(
            select(InterviewTurnRecord).where(
                InterviewTurnRecord.interview_id == interview_id,
                InterviewTurnRecord.turn_id == "turn-cancelled-before-commit",
            )
        ).scalar_one()
        assert interview is not None
        assert json.loads(interview.state_json)["status"] == "cancelled"
        assert turn.status == "failed_final"
        assert session.scalar(
            select(func.count(InterviewAssessmentRecord.id)).where(
                InterviewAssessmentRecord.interview_id == interview_id,
                InterviewAssessmentRecord.turn_id == turn.id,
            )
        ) == 0


def test_stale_evaluation_conflict_is_persisted_after_rollback(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in _future_local_slots(count=2)
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    application_id, _, schedule = _prepare_candidate_with_worker(
        client, tenant, campaign_id, candidate_headers, slot_index=0
    )
    interview_id, _ = _complete_candidate_interview(
        client, tenant, campaign_id, application_id, schedule, candidate_headers
    )
    with SessionLocal.begin() as session:
        interview = session.get(InterviewRecord, interview_id)
        assert interview is not None
        interview.objective_version += 1

    response = client.post(
        f"/api/v1/interview/{interview_id}/evaluation/finalize",
        json={"reason": "Finalize the synthetic evaluation."},
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )
    assert response.status_code == 409
    assert "stale" in response.text.lower()
    with SessionLocal() as session:
        interview = session.get(InterviewRecord, interview_id)
        assert interview is not None
        assert interview.evaluation_status == "stale"
        assert json.loads(interview.state_json)["evaluation_status"] == "stale"


def test_candidate_withdrawal_releases_confirmed_schedule_reservation(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _setup_offline_env(monkeypatch, tmp_path)
    tenant = create_tenant(client)
    _, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    campaign_id = create_approved_campaign(
        client,
        tenant,
        campaign_automation={
            "response_deadline": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            "interview_duration_minutes": 30,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "proposed_windows": [
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=30)).isoformat(),
                }
                for start in _future_local_slots(count=2)
            ],
            "interviewer_user_id": tenant.recruiter["id"],
            "exclusive_resources": [],
        },
    )
    RecruitmentCampaignOrchestrator.start(
        campaign_id,
        TenantContext(
            actor_user_id=tenant.recruiter["id"],
            organization_id=tenant.organization_id,
            role="recruiter",
        ),
    )
    application_id, _, schedule = _prepare_candidate_with_worker(
        client, tenant, campaign_id, candidate_headers, slot_index=0
    )

    withdrawn = client.post(
        f"/api/v1/recruitment-applications/{application_id}/withdraw",
        json={"reason": "Candidate withdrew during synthetic test."},
        headers=tenant_headers(candidate_headers, tenant.organization_id),
    )
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["status"] == "withdrawn"
    with SessionLocal() as session:
        persisted_schedule = session.get(InterviewScheduleRecord, schedule["id"])
        assert persisted_schedule is not None
        assert persisted_schedule.status == "cancelled"
        assert session.scalar(
            select(func.count(InterviewScheduleReservationRecord.id)).where(
                InterviewScheduleReservationRecord.schedule_id == schedule["id"]
            )
        ) == 0
