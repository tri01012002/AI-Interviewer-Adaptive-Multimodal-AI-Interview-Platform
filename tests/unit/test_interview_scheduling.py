from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import app
from config import settings
from services.candidate_application_service import CandidateApplicationService
from services.candidate_availability_service import CandidateAvailabilityService
from services.candidate_communication_service import CandidateCommunicationService
from services.database import (
    AccessAuditRecord,
    InterviewScheduleEventRecord,
    InterviewScheduleNotificationOutboxRecord,
    InterviewScheduleRecord,
    InterviewScheduleReservationRecord,
    SessionLocal,
)
from services.interview_scheduling_service import InterviewSchedulingService
from services.recruitment_campaign_orchestrator import (
    RecruitmentCampaignOrchestrator,
)
from services.recruitment_campaign_worker import RecruitmentCampaignWorker
from tests.unit.tenant_test_utils import (
    add_recruiter,
    create_candidate_through_invitation,
    create_tenant,
    create_user,
)
from tests.unit.test_candidate_availability import _create_request, _headers, _screened_application
from tests.unit.test_recruitment_candidate_intake import make_docx, submit_cv


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _candidate_response(client, tenant, candidate_headers, campaign_id, application_id, *, starts):
    request = _create_request(
        client,
        tenant,
        campaign_id,
        application_id,
        key=f"availability-schedule-{application_id[:12]}",
    )
    assert request.status_code == 201, request.text
    request_id = request.json()["id"]
    response_payload = {
        "idempotency_key": f"candidate-schedule-{application_id[:12]}",
        "timezone_name": "Asia/Ho_Chi_Minh",
        "windows": [
            {
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=30)).isoformat(),
            }
            for start in starts
        ],
    }
    submitted = client.post(
        f"/api/v1/candidate-availability-requests/{request_id}/responses",
        json=response_payload,
        headers=_headers(tenant, candidate_headers),
    )
    assert submitted.status_code == 200, submitted.text
    reviewed = client.post(
        f"/api/v1/candidate-availability-requests/{request_id}/review",
        json={"preferred_window_indices": list(range(len(starts)))},
        headers=_headers(tenant, tenant.recruiter_headers),
    )
    assert reviewed.status_code == 200, reviewed.text
    return request_id


def _future_local_slots(count=1):
    now = datetime.now(UTC)
    start = (now + timedelta(days=5)).astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
    start = start.replace(hour=9, minute=0, second=0, microsecond=0)
    return [start + timedelta(minutes=30 * index) for index in range(count)]


def _proposal(
    client,
    tenant,
    campaign_id,
    application_id,
    request_id,
    *,
    window_index=0,
    key="schedule-proposal-001",
    interviewer_id=None,
    resources=None,
    headers=None,
):
    payload = {
        "availability_request_id": request_id,
        "window_index": window_index,
        "interviewer_user_id": interviewer_id or tenant.recruiter["id"],
        "exclusive_resources": resources or [],
        "idempotency_key": key,
    }
    return client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/applications/{application_id}/interview-schedules",
        json=payload,
        headers=headers or _headers(tenant, tenant.recruiter_headers),
    )


def _submit(client, tenant, schedule):
    return client.post(
        f"/api/v1/interview-schedules/{schedule['id']}/submit",
        json={"expected_version": schedule["version"]},
        headers=_headers(tenant, tenant.recruiter_headers),
    )


def _confirm(client, tenant, schedule, *, headers=None):
    return client.post(
        f"/api/v1/interview-schedules/{schedule['id']}/confirm",
        json={"expected_version": schedule["version"]},
        headers=headers or _headers(tenant, tenant.recruiter_headers),
    )


def _second_application(client, tenant, campaign_id):
    candidate, candidate_headers, _, _ = create_candidate_through_invitation(client, tenant)
    upload = submit_cv(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        make_docx("Senior software engineer using Python."),
    )
    assert upload.status_code == 202, upload.text
    processed = CandidateApplicationService.process_dispatched(upload.json()["id"])
    assert processed is not None and processed.status == "needs_review"
    return candidate, candidate_headers, upload.json()["id"]


def _full_schedule_flow(client, tenant, candidate_headers, campaign_id, application_id, *, starts=None, key="schedule-proposal-001", resources=None, interviewer_id=None):
    request_id = _candidate_response(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        application_id,
        starts=starts or _future_local_slots(),
    )
    proposal = _proposal(
        client,
        tenant,
        campaign_id,
        application_id,
        request_id,
        key=key,
        resources=resources,
        interviewer_id=interviewer_id,
    )
    assert proposal.status_code == 201, proposal.text
    submitted = _submit(client, tenant, proposal.json())
    assert submitted.status_code == 200, submitted.text
    return request_id, submitted.json()


def test_schedule_requires_reviewed_availability_and_confirms_internal_reservation(
    client, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    request_id, pending = _full_schedule_flow(
        client, tenant, candidate_headers, campaign_id, application_id
    )
    assert pending["status"] == "pending_confirmation"
    assert pending["timezone_name"] == "Asia/Ho_Chi_Minh"
    assert datetime.fromisoformat(pending["start_at"]).utcoffset() == timedelta(0)

    confirmed = _confirm(client, tenant, pending)
    assert confirmed.status_code == 200, confirmed.text
    data = confirmed.json()
    assert data["status"] == "confirmed_internal"
    assert data["reservation_token"]
    assert data["timezone_name"] == "Asia/Ho_Chi_Minh"
    assert data["duration_minutes"] == 30
    replayed_confirmation = _confirm(client, tenant, pending)
    assert replayed_confirmation.status_code == 200
    assert replayed_confirmation.json()["reservation_token"] == data["reservation_token"]

    slots = client.get(
        f"/api/v1/candidate-availability-requests/{request_id}/schedule-slots",
        headers=_headers(tenant, candidate_headers),
    )
    assert slots.status_code == 200, slots.text
    assert slots.json()["windows"][0]["window_index"] == 0

    candidate_view = client.get(
        f"/api/v1/interview-schedules/{data['id']}",
        headers=_headers(tenant, candidate_headers),
    )
    assert candidate_view.status_code == 200, candidate_view.text
    event_types = {event["event_type"] for event in candidate_view.json()["events"]}
    assert {
        "proposal_created",
        "submitted_for_confirmation",
        "reservation_confirmed_internal",
    } <= event_types
    with SessionLocal() as session:
        claims = session.execute(
            select(InterviewScheduleReservationRecord).where(
                InterviewScheduleReservationRecord.schedule_id == data["id"]
            )
        ).scalars().all()
        audits = session.execute(
            select(AccessAuditRecord).where(
                AccessAuditRecord.resource_id == data["id"],
                AccessAuditRecord.resource_type == "interview_schedule",
            )
        ).scalars().all()
    assert {claim.resource_type for claim in claims} == {"candidate", "interviewer"}
    assert {audit.action for audit in audits} >= {
        "interview_schedule_proposed",
        "interview_schedule_submitted",
        "interview_schedule_confirmed_internal",
    }


def test_candidate_selects_offered_slot_with_idempotent_outbox_and_safe_views(
    client, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    starts = _future_local_slots(2)
    request_id = _candidate_response(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        application_id,
        starts=starts,
    )
    pending = []
    for window_index in range(2):
        proposal = _proposal(
            client,
            tenant,
            campaign_id,
            application_id,
            request_id,
            window_index=window_index,
            key=f"candidate-choice-{window_index:02d}",
        )
        assert proposal.status_code == 201, proposal.text
        pending.append(_submit(client, tenant, proposal.json()).json())

    candidate_headers = _headers(tenant, candidate_headers)
    offers = client.get(
        "/api/v1/candidate/interview-schedules",
        headers=candidate_headers,
    )
    assert offers.status_code == 200, offers.text
    assert {item["id"] for item in offers.json()} == {
        item["id"] for item in pending
    }
    assert all(item["can_select"] for item in offers.json())
    assert not {
        "candidate_id",
        "availability_request_id",
        "interviewer_user_id",
        "exclusive_resources",
        "reservation_token",
        "cancellation_reason",
    }.intersection(offers.json()[0])

    _, other_candidate_headers, _, _ = create_candidate_through_invitation(
        client, tenant
    )
    foreign_selection = client.post(
        f"/api/v1/interview-schedules/{pending[0]['id']}/select",
        json={"expected_version": pending[0]["version"]},
        headers=_headers(tenant, other_candidate_headers),
    )
    assert foreign_selection.status_code == 404

    selected = client.post(
        f"/api/v1/interview-schedules/{pending[0]['id']}/select",
        json={"expected_version": pending[0]["version"]},
        headers=candidate_headers,
    )
    assert selected.status_code == 200, selected.text
    assert selected.json()["status"] == "confirmed_internal"
    assert selected.json()["can_select"] is False
    assert not {
        "candidate_id",
        "availability_request_id",
        "interviewer_user_id",
        "exclusive_resources",
        "reservation_token",
        "cancellation_reason",
    }.intersection(selected.json())

    replay = client.post(
        f"/api/v1/interview-schedules/{pending[0]['id']}/select",
        json={"expected_version": pending[0]["version"]},
        headers=candidate_headers,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == selected.json()["id"]

    candidate_detail = client.get(
        f"/api/v1/interview-schedules/{pending[0]['id']}",
        headers=candidate_headers,
    )
    assert candidate_detail.status_code == 200, candidate_detail.text
    assert all(
        set(event) == {"event_type", "outcome", "created_at"}
        for event in candidate_detail.json()["events"]
    )
    candidate_confirm = _confirm(
        client, tenant, selected.json(), headers=candidate_headers
    )
    assert candidate_confirm.status_code == 403

    with SessionLocal() as session:
        reservation_count = len(
            session.execute(
                select(InterviewScheduleReservationRecord.id).where(
                    InterviewScheduleReservationRecord.schedule_id == pending[0]["id"]
                )
            ).scalars().all()
        )
        outbox = session.execute(
            select(InterviewScheduleNotificationOutboxRecord).where(
                InterviewScheduleNotificationOutboxRecord.schedule_id.in_(
                    [item["id"] for item in pending]
                )
            )
        ).scalars().all()
        candidate_action_count = len(
            session.execute(
                select(AccessAuditRecord.id).where(
                    AccessAuditRecord.resource_id == pending[0]["id"],
                    AccessAuditRecord.action == "interview_schedule_candidate_selected",
                )
            ).scalars().all()
        )
    assert reservation_count == 2
    assert candidate_action_count == 1
    assert len({item.idempotency_key for item in outbox}) == len(outbox)
    assert {item.notification_type for item in outbox} >= {
        "interview_invitation",
        "slot_selection_confirmation",
        "appointment_confirmation",
    }
    assert all(item.payload_json == "{}" for item in outbox)

    processed_count = InterviewSchedulingService.process_notification_outbox_once(
        limit=100
    )
    assert processed_count >= len(outbox)
    assert InterviewSchedulingService.process_notification_outbox_once(limit=100) == 0
    with SessionLocal() as session:
        processed = session.execute(
            select(InterviewScheduleNotificationOutboxRecord.status).where(
                InterviewScheduleNotificationOutboxRecord.schedule_id.in_(
                    [item["id"] for item in pending]
                )
            )
        ).scalars().all()
        still_pending = session.get(InterviewScheduleRecord, pending[1]["id"])
    assert set(processed) == {"recorded_offline"}
    assert still_pending is not None and still_pending.status == "pending_confirmation"


def test_campaign_worker_processes_offline_schedule_notification_outbox(
    client, monkeypatch
):
    monkeypatch.setattr(
        RecruitmentCampaignOrchestrator, "dispatch_once", lambda **kwargs: []
    )
    monkeypatch.setattr(
        RecruitmentCampaignOrchestrator,
        "dispatch_registered_workflows_once",
        lambda **kwargs: [],
    )
    monkeypatch.setattr(
        RecruitmentCampaignOrchestrator,
        "advance_eligible_applications",
        lambda limit: [],
    )
    monkeypatch.setattr(
        CandidateApplicationService, "discover_eligible", lambda limit: []
    )
    monkeypatch.setattr(
        CandidateCommunicationService, "discover_eligible", lambda limit: []
    )
    monkeypatch.setattr(CandidateAvailabilityService, "expire_due", lambda limit: 0)
    monkeypatch.setattr(InterviewSchedulingService, "expire_due", lambda limit: 0)
    calls = []
    monkeypatch.setattr(
        InterviewSchedulingService,
        "process_notification_outbox_once",
        lambda **kwargs: calls.append(kwargs) or 1,
    )

    assert RecruitmentCampaignWorker(concurrency=1).dispatch_once() == []
    assert calls == [{"limit": 100}]


def test_overlapping_reservations_are_serialized_and_idempotent(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    request_id = _candidate_response(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        application_id,
        starts=_future_local_slots(),
    )
    first = _proposal(
        client, tenant, campaign_id, application_id, request_id, key="schedule-first-001"
    )
    replay = _proposal(
        client, tenant, campaign_id, application_id, request_id, key="schedule-first-001"
    )
    duplicate_slot = _proposal(
        client, tenant, campaign_id, application_id, request_id, key="schedule-second-001"
    )
    assert first.status_code == replay.status_code == duplicate_slot.status_code == 201
    assert first.json()["id"] == replay.json()["id"]
    first_pending = _submit(client, tenant, first.json()).json()
    second_pending = _submit(client, tenant, duplicate_slot.json()).json()

    # The requests race for the same candidate and interviewer; the mutex serializes both.
    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(
            executor.map(
                lambda schedule: _confirm(client, tenant, schedule),
                [first_pending, second_pending],
            )
        )
    assert sorted(response.status_code for response in outcomes) == [200, 409]
    with SessionLocal() as session:
        states = session.execute(
            select(InterviewScheduleRecord.status).where(
                InterviewScheduleRecord.id.in_(
                    [first_pending["id"], second_pending["id"]]
                )
            )
        ).scalars().all()
        # Scope to this test's schedules: the database may hold conflict events
        # from other tests (or earlier runs against the same disposable DB).
        rejected_events = session.execute(
            select(InterviewScheduleEventRecord).where(
                InterviewScheduleEventRecord.event_type == "reservation_conflict",
                InterviewScheduleEventRecord.schedule_id.in_(
                    [first_pending["id"], second_pending["id"]]
                ),
            )
        ).scalars().all()
    assert states.count("confirmed_internal") == 1
    assert len(rejected_events) == 1


def test_interviewer_and_exclusive_resource_conflicts_and_adjacent_slots(
    client, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, first_candidate_headers, campaign_id, first_app = _screened_application(
        client, tmp_path, monkeypatch
    )
    second_candidate, second_candidate_headers, second_app = _second_application(
        client, tenant, campaign_id
    )
    start = _future_local_slots()[0]
    first_request, first_pending = _full_schedule_flow(
        client,
        tenant,
        first_candidate_headers,
        campaign_id,
        first_app,
        starts=[start],
        key="interviewer-conflict-one",
        resources=["room-7"],
    )
    first_confirmed = _confirm(client, tenant, first_pending)
    assert first_confirmed.status_code == 200, first_confirmed.text

    second_request = _candidate_response(
        client,
        tenant,
        second_candidate_headers,
        campaign_id,
        second_app,
        starts=[start, start + timedelta(minutes=30)],
    )
    same_interviewer = _proposal(
        client,
        tenant,
        campaign_id,
        second_app,
        second_request,
        key="interviewer-conflict-two",
    )
    second_pending = _submit(client, tenant, same_interviewer.json()).json()
    rejected_interviewer = _confirm(client, tenant, second_pending)
    assert rejected_interviewer.status_code == 409

    alternate_user, alternate_headers = create_user("candidate")
    alternate_membership = add_recruiter(
        client, tenant, alternate_user, alternate_headers
    )
    assert alternate_membership
    second_resource = _proposal(
        client,
        tenant,
        campaign_id,
        second_app,
        second_request,
        key="resource-conflict-two",
        resources=["room-7"],
        interviewer_id=alternate_user["id"],
    )
    assert second_resource.status_code == 201, second_resource.text
    second_resource_pending = _submit(client, tenant, second_resource.json())
    assert second_resource_pending.status_code == 200, second_resource_pending.text
    alternate_context_headers = _headers(tenant, alternate_headers)
    wrong_interviewer = _confirm(client, tenant, second_resource_pending.json())
    assert wrong_interviewer.status_code == 403
    refreshed = client.get(
        f"/api/v1/interview-schedules/{second_resource_pending.json()['id']}",
        headers=_headers(tenant, tenant.recruiter_headers),
    )
    assert refreshed.status_code == 200
    conflict = _confirm(
        client,
        tenant,
        second_resource_pending.json(),
        headers=alternate_context_headers,
    )
    assert conflict.status_code == 409

    adjacent = _proposal(
        client,
        tenant,
        campaign_id,
        second_app,
        second_request,
        window_index=1,
        key="adjacent-slot",
        resources=["room-7"],
    )
    assert adjacent.status_code == 201, adjacent.text
    adjacent_pending = _submit(client, tenant, adjacent.json())
    assert adjacent_pending.status_code == 200, adjacent_pending.text
    adjacent_confirmed = _confirm(client, tenant, adjacent_pending.json())
    assert adjacent_confirmed.status_code == 200, adjacent_confirmed.text

    assert first_request and first_confirmed
    assert first_pending["status"] == "pending_confirmation"


def test_reschedule_preserves_old_reservation_until_replacement_commits(
    client, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    slots = _future_local_slots(2)
    request_id = _candidate_response(
        client, tenant, candidate_headers, campaign_id, application_id, starts=slots
    )
    original_proposal = _proposal(
        client,
        tenant,
        campaign_id,
        application_id,
        request_id,
        window_index=0,
        key="reschedule-original",
    ).json()
    original_pending = _submit(client, tenant, original_proposal).json()
    original = _confirm(client, tenant, original_pending)
    assert original.status_code == 200, original.text
    old = original.json()

    replacement_payload = {
        "expected_version": old["version"],
        "availability_request_id": request_id,
        "window_index": 1,
        "interviewer_user_id": tenant.recruiter["id"],
        "exclusive_resources": [],
        "idempotency_key": "reschedule-stale",
    }
    stale_replacement = client.post(
        f"/api/v1/interview-schedules/{old['id']}/reschedule",
        json={**replacement_payload, "expected_version": old["version"] - 1},
        headers=_headers(tenant, tenant.recruiter_headers),
    )
    assert stale_replacement.status_code == 409
    replacement_payload["idempotency_key"] = "reschedule-replacement"
    replacement = client.post(
        f"/api/v1/interview-schedules/{old['id']}/reschedule",
        json=replacement_payload,
        headers=_headers(tenant, tenant.recruiter_headers),
    )
    assert replacement.status_code == 201, replacement.text
    pending = replacement.json()
    assert pending["status"] == "reschedule_pending"
    with SessionLocal() as session:
        retained = session.execute(
            select(InterviewScheduleReservationRecord).where(
                InterviewScheduleReservationRecord.schedule_id == old["id"]
            )
        ).scalars().all()
    assert len(retained) == 2

    _, blocker_headers, blocker_app = _second_application(
        client, tenant, campaign_id
    )
    blocker_request = _candidate_response(
        client,
        tenant,
        blocker_headers,
        campaign_id,
        blocker_app,
        starts=[slots[1]],
    )
    blocker_proposal = _proposal(
        client,
        tenant,
        campaign_id,
        blocker_app,
        blocker_request,
        key="reschedule-blocker",
    )
    assert blocker_proposal.status_code == 201, blocker_proposal.text
    blocker_pending = _submit(client, tenant, blocker_proposal.json()).json()
    blocker_confirmed = _confirm(client, tenant, blocker_pending)
    assert blocker_confirmed.status_code == 200, blocker_confirmed.text

    rejected_replacement = _confirm(client, tenant, pending)
    assert rejected_replacement.status_code == 409
    with SessionLocal() as session:
        preserved = session.get(InterviewScheduleRecord, old["id"])
        preserved_claim_count = len(
            session.execute(
            select(InterviewScheduleReservationRecord.id).where(
                InterviewScheduleReservationRecord.schedule_id == old["id"]
            )
            ).scalars().all()
        )
    assert preserved is not None and preserved.status == "confirmed_internal"
    assert preserved_claim_count == 2
    cancel_blocker = client.post(
        f"/api/v1/interview-schedules/{blocker_confirmed.json()['id']}/cancel",
        json={
            "expected_version": blocker_confirmed.json()["version"],
            "reason": "Release test blocker",
        },
        headers=_headers(tenant, tenant.recruiter_headers),
    )
    assert cancel_blocker.status_code == 200, cancel_blocker.text

    confirmed = _confirm(client, tenant, pending)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "confirmed_internal"
    with SessionLocal() as session:
        reschedule_notifications = session.execute(
            select(InterviewScheduleNotificationOutboxRecord.notification_type).where(
                InterviewScheduleNotificationOutboxRecord.schedule_id.in_(
                    [old["id"], pending["id"]]
                )
            )
        ).scalars().all()
    assert "reschedule" in reschedule_notifications
    with SessionLocal() as session:
        old_record = session.get(InterviewScheduleRecord, old["id"])
        new_claims = session.execute(
            select(InterviewScheduleReservationRecord).where(
                InterviewScheduleReservationRecord.schedule_id == pending["id"]
            )
        ).scalars().all()
        old_claims = session.execute(
            select(InterviewScheduleReservationRecord).where(
                InterviewScheduleReservationRecord.schedule_id == old["id"]
            )
        ).scalars().all()
    assert old_record is not None and old_record.status == "cancelled"
    assert len(old_claims) == 0 and len(new_claims) == 2


def test_cancellation_expiration_tenant_isolation_and_paused_worker_recovery(
    client, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    request_id, pending = _full_schedule_flow(
        client, tenant, candidate_headers, campaign_id, application_id
    )
    other_tenant = create_tenant(client, name="Scheduling outsider")
    outsider_view = client.get(
        f"/api/v1/interview-schedules/{pending['id']}",
        headers=_headers(other_tenant, other_tenant.org_admin_headers),
    )
    assert outsider_view.status_code == 404

    paused_at = datetime.now(UTC)
    with SessionLocal.begin() as session:
        schedule = session.get(InterviewScheduleRecord, pending["id"])
        assert schedule is not None
        schedule.expires_at = paused_at - timedelta(seconds=1)
    from services.recruitment_campaign_worker import set_worker_paused

    set_worker_paused(True)
    try:
        assert RecruitmentCampaignWorker(concurrency=1).dispatch_once() == []
        with SessionLocal() as session:
            schedule = session.get(InterviewScheduleRecord, pending["id"])
            assert schedule is not None and schedule.status == "pending_confirmation"
    finally:
        set_worker_paused(False)
    RecruitmentCampaignWorker(concurrency=1).dispatch_once()
    with SessionLocal() as session:
        schedule = session.get(InterviewScheduleRecord, pending["id"])
        assert schedule is not None and schedule.status == "expired"
        assert session.scalar(
            select(InterviewScheduleReservationRecord.id).where(
                InterviewScheduleReservationRecord.schedule_id == pending["id"]
            )
        ) is None
    expired_confirmation = _confirm(client, tenant, pending)
    assert expired_confirmation.status_code == 409

    new_proposal = _proposal(
        client,
        tenant,
        campaign_id,
        application_id,
        request_id,
        key="schedule-cancel-release",
    )
    assert new_proposal.status_code == 201, new_proposal.text
    new_pending = _submit(client, tenant, new_proposal.json()).json()
    confirmed = _confirm(client, tenant, new_pending)
    assert confirmed.status_code == 200, confirmed.text
    cancellation = client.post(
        f"/api/v1/interview-schedules/{new_pending['id']}/cancel",
        json={"expected_version": confirmed.json()["version"], "reason": "Candidate requested cancellation"},
        headers=_headers(tenant, candidate_headers),
    )
    assert cancellation.status_code == 200, cancellation.text
    assert cancellation.json()["status"] == "cancelled"
    repeated_cancellation = client.post(
        f"/api/v1/interview-schedules/{new_pending['id']}/cancel",
        json={
            "expected_version": confirmed.json()["version"],
            "reason": "Repeated synthetic cancellation",
        },
        headers=_headers(tenant, candidate_headers),
    )
    assert repeated_cancellation.status_code == 200
    assert repeated_cancellation.json()["version"] == cancellation.json()["version"]
    with SessionLocal() as session:
        assert session.scalar(
            select(InterviewScheduleReservationRecord.id).where(
                InterviewScheduleReservationRecord.schedule_id == new_pending["id"]
            )
        ) is None
        notification_types = session.execute(
            select(InterviewScheduleNotificationOutboxRecord.notification_type).where(
                InterviewScheduleNotificationOutboxRecord.schedule_id.in_(
                    [pending["id"], new_pending["id"]]
                )
            )
        ).scalars().all()
        cancellation_event_count = session.execute(
            select(InterviewScheduleEventRecord.id).where(
                InterviewScheduleEventRecord.schedule_id == new_pending["id"],
                InterviewScheduleEventRecord.event_type == "schedule_cancelled",
            )
        ).scalars().all()
    assert "expiration" in notification_types
    assert "cancellation" in notification_types
    assert len(cancellation_event_count) == 1


def test_failed_reservation_commit_rolls_back_schedule_claims_and_notifications(
    client, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    _, pending = _full_schedule_flow(
        client, tenant, candidate_headers, campaign_id, application_id
    )
    original_event = InterviewSchedulingService._event

    def fail_after_confirmation_event(
        session, schedule, actor_id, event_type, outcome, now, details=None
    ):
        original_event(session, schedule, actor_id, event_type, outcome, now, details)
        if event_type == "reservation_confirmed_internal":
            raise RuntimeError("synthetic commit failure")

    monkeypatch.setattr(
        InterviewSchedulingService,
        "_event",
        staticmethod(fail_after_confirmation_event),
    )
    with pytest.raises(RuntimeError, match="synthetic commit failure"):
        _confirm(client, tenant, pending)

    with SessionLocal() as session:
        schedule = session.get(InterviewScheduleRecord, pending["id"])
        claims = session.execute(
            select(InterviewScheduleReservationRecord.id).where(
                InterviewScheduleReservationRecord.schedule_id == pending["id"]
            )
        ).scalars().all()
        confirmed_events = session.execute(
            select(InterviewScheduleEventRecord.id).where(
                InterviewScheduleEventRecord.schedule_id == pending["id"],
                InterviewScheduleEventRecord.event_type
                == "reservation_confirmed_internal",
            )
        ).scalars().all()
        confirmation_notifications = session.execute(
            select(InterviewScheduleNotificationOutboxRecord.id).where(
                InterviewScheduleNotificationOutboxRecord.schedule_id
                == pending["id"],
                InterviewScheduleNotificationOutboxRecord.notification_type
                == "appointment_confirmation",
            )
        ).scalars().all()
    assert schedule is not None and schedule.status == "pending_confirmation"
    assert claims == []
    assert confirmed_events == []
    assert confirmation_notifications == []
