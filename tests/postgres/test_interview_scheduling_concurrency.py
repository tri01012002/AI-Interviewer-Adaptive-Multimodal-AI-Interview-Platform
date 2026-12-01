"""PostgreSQL-only tests for scheduling reservation serialization."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import app
from config import settings
from services.database import (
    InterviewScheduleEventRecord,
    InterviewScheduleRecord,
    InterviewScheduleReservationRecord,
    SessionLocal,
    engine,
)
from tests.unit.test_interview_scheduling import (
    _candidate_response,
    _future_local_slots,
    _headers,
    _proposal,
    _screened_application,
    _second_application,
    _submit,
)

pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="Scheduling concurrency guarantees require disposable PostgreSQL",
)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _pending_schedule(
    client,
    tenant,
    candidate_headers,
    campaign_id,
    application_id,
    start,
):
    request = _candidate_response(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        application_id,
        starts=[start],
    )
    proposal = _proposal(
        client,
        tenant,
        campaign_id,
        application_id,
        request,
        key=f"pg-schedule-{uuid4().hex}",
    )
    assert proposal.status_code == 201, proposal.text
    pending = _submit(client, tenant, proposal.json())
    assert pending.status_code == 200, pending.text
    return request, pending.json()


@pytest.mark.parametrize("overlap_minutes", [0, 15])
def test_concurrent_candidates_cannot_reserve_overlapping_interviewer_time(
    client, tmp_path: Path, monkeypatch, overlap_minutes: int
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, first_candidate_headers, campaign_id, first_application_id = (
        _screened_application(client, tmp_path, monkeypatch)
    )
    _, second_candidate_headers, second_application_id = _second_application(
        client, tenant, campaign_id
    )
    start = _future_local_slots()[0]
    first_request, first_pending = _pending_schedule(
        client,
        tenant,
        first_candidate_headers,
        campaign_id,
        first_application_id,
        start,
    )
    second_request, second_pending = _pending_schedule(
        client,
        tenant,
        second_candidate_headers,
        campaign_id,
        second_application_id,
        start + timedelta(minutes=overlap_minutes),
    )
    assert first_request and second_request

    barrier = Barrier(2)

    def select_slot(candidate_headers, schedule):
        barrier.wait(timeout=10)
        return client.post(
            f"/api/v1/interview-schedules/{schedule['id']}/select",
            json={"expected_version": schedule["version"]},
            headers=_headers(tenant, candidate_headers),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(select_slot, first_candidate_headers, first_pending),
            pool.submit(select_slot, second_candidate_headers, second_pending),
        ]
        responses = [future.result(timeout=30) for future in futures]

    assert sorted(response.status_code for response in responses) == [200, 409]
    schedule_ids = [first_pending["id"], second_pending["id"]]
    with SessionLocal() as session:
        schedules = session.execute(
            select(InterviewScheduleRecord).where(
                InterviewScheduleRecord.id.in_(schedule_ids)
            )
        ).scalars().all()
        reservations = session.execute(
            select(InterviewScheduleReservationRecord).where(
                InterviewScheduleReservationRecord.schedule_id.in_(schedule_ids)
            )
        ).scalars().all()
        rejected_events = session.execute(
            select(InterviewScheduleEventRecord).where(
                InterviewScheduleEventRecord.schedule_id.in_(schedule_ids),
                InterviewScheduleEventRecord.event_type == "reservation_conflict",
            )
        ).scalars().all()

    assert sum(schedule.status == "confirmed_internal" for schedule in schedules) == 1
    assert sum(
        reservation.resource_type == "interviewer" for reservation in reservations
    ) == 1
    assert len(rejected_events) == 1


def test_concurrent_replay_of_candidate_selection_is_idempotent(
    client, tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    tenant, _, candidate_headers, campaign_id, application_id = _screened_application(
        client, tmp_path, monkeypatch
    )
    _, pending = _pending_schedule(
        client,
        tenant,
        candidate_headers,
        campaign_id,
        application_id,
        _future_local_slots()[0],
    )
    barrier = Barrier(2)

    def select_slot():
        barrier.wait(timeout=10)
        return client.post(
            f"/api/v1/interview-schedules/{pending['id']}/select",
            json={"expected_version": pending["version"]},
            headers=_headers(tenant, candidate_headers),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(select_slot), pool.submit(select_slot)]
        responses = [future.result(timeout=30) for future in futures]

    assert [response.status_code for response in responses] == [200, 200]
    assert responses[0].json()["id"] == responses[1].json()["id"]
    with SessionLocal() as session:
        schedule = session.get(InterviewScheduleRecord, pending["id"])
        claims = session.execute(
            select(InterviewScheduleReservationRecord.id).where(
                InterviewScheduleReservationRecord.schedule_id == pending["id"]
            )
        ).scalars().all()
        selection_events = session.execute(
            select(InterviewScheduleEventRecord.id).where(
                InterviewScheduleEventRecord.schedule_id == pending["id"],
                InterviewScheduleEventRecord.event_type == "candidate_selected_slot",
            )
        ).scalars().all()
    assert schedule is not None and schedule.status == "confirmed_internal"
    assert len(claims) == 2
    assert len(selection_events) == 1


def test_concurrent_candidate_cancellation_and_reschedule_leave_no_active_claims(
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
    proposal = _proposal(
        client,
        tenant,
        campaign_id,
        application_id,
        request_id,
        key=f"pg-reschedule-{uuid4().hex}",
    )
    assert proposal.status_code == 201, proposal.text
    pending = _submit(client, tenant, proposal.json())
    assert pending.status_code == 200, pending.text
    selected = client.post(
        f"/api/v1/interview-schedules/{pending.json()['id']}/select",
        json={"expected_version": pending.json()["version"]},
        headers=_headers(tenant, candidate_headers),
    )
    assert selected.status_code == 200, selected.text
    schedule = selected.json()

    barrier = Barrier(2)
    reschedule_url = f"/api/v1/interview-schedules/{schedule['id']}/reschedule"
    cancel_url = f"/api/v1/interview-schedules/{schedule['id']}/cancel"

    def reschedule():
        barrier.wait(timeout=10)
        return client.post(
            reschedule_url,
            json={
                "expected_version": schedule["version"],
                "availability_request_id": request_id,
                "window_index": 1,
                "interviewer_user_id": tenant.recruiter["id"],
                "exclusive_resources": [],
                "idempotency_key": f"pg-replacement-{uuid4().hex}",
            },
            headers=_headers(tenant, tenant.recruiter_headers),
        )

    def cancel():
        barrier.wait(timeout=10)
        return client.post(
            cancel_url,
            json={
                "expected_version": schedule["version"],
                "reason": "Synthetic concurrent cancellation",
            },
            headers=_headers(tenant, candidate_headers),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        reschedule_future = pool.submit(reschedule)
        cancel_future = pool.submit(cancel)
        reschedule_response = reschedule_future.result(timeout=30)
        cancel_response = cancel_future.result(timeout=30)

    assert reschedule_response.status_code in {201, 409}
    assert cancel_response.status_code == 200, cancel_response.text
    with SessionLocal() as session:
        schedules = session.execute(
            select(InterviewScheduleRecord).where(
                InterviewScheduleRecord.rescheduled_from_id == schedule["id"]
            )
        ).scalars().all()
        original = session.get(InterviewScheduleRecord, schedule["id"])
        claims = session.execute(
            select(InterviewScheduleReservationRecord.id).where(
                InterviewScheduleReservationRecord.schedule_id == schedule["id"]
            )
        ).scalars().all()
    assert original is not None and original.status == "cancelled"
    assert all(item.status == "cancelled" for item in schedules)
    assert claims == []
