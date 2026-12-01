"""PostgreSQL-only concurrency checks for durable campaign workflows."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event

import pytest
from fastapi.testclient import TestClient

from apps.api.main import app
from services.database import (
    RecruitmentCampaignExecutionRecord,
    SessionLocal,
    engine,
)
from services.recruitment_campaign_orchestrator import RecruitmentCampaignOrchestrator
from services.recruitment_workflow_engine import (
    READINESS_WORKFLOW,
    WORKFLOW_DEFINITIONS,
)
from tests.unit.tenant_test_utils import create_tenant
from tests.unit.test_recruitment_campaign_orchestration import (
    approve_campaign,
    create_campaign,
    recruiter_context,
)

pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="workflow concurrency guarantees require disposable PostgreSQL",
)


def _create_approved_workflow(client: TestClient):
    tenant = create_tenant(client, name="Synthetic Workflow Concurrency")
    campaign_id = create_campaign(client, tenant)
    approve_campaign(client, tenant, campaign_id)
    context = recruiter_context(tenant)
    workflow = RecruitmentCampaignOrchestrator.start_registered_workflow(
        campaign_id, context
    )
    return campaign_id, context, workflow.id


def test_concurrent_workflow_enqueue_and_claim_are_atomic():
    with TestClient(app) as client:
        tenant = create_tenant(client, name="Synthetic Workflow Enqueue")
        campaign_id = create_campaign(client, tenant)
        approve_campaign(client, tenant, campaign_id)
        context = recruiter_context(tenant)
        barrier = Barrier(2)

        def enqueue():
            barrier.wait(timeout=10)
            return RecruitmentCampaignOrchestrator.start_registered_workflow(
                campaign_id, context, correlation_id="postgres-concurrent-enqueue"
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(enqueue), pool.submit(enqueue)]
            enqueued = [future.result(timeout=30) for future in futures]
        workflow_id = enqueued[0].id
        assert enqueued[1].id == workflow_id

        barrier = Barrier(2)

        def claim():
            barrier.wait(timeout=10)
            return RecruitmentCampaignOrchestrator._claim_registered_workflow(
                workflow_id, context
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim), pool.submit(claim)]
            results = [future.result(timeout=30) for future in futures]
        assert sum(token is not None for token in results) == 1


def test_concurrent_pause_and_resume_preserve_a_valid_state():
    with TestClient(app) as client:
        campaign_id, context, workflow_id = _create_approved_workflow(client)
        barrier = Barrier(2)

        def pause():
            barrier.wait(timeout=10)
            return RecruitmentCampaignOrchestrator.pause_registered_workflow(
                campaign_id, workflow_id, context
            )

        def resume():
            barrier.wait(timeout=10)
            return RecruitmentCampaignOrchestrator.resume_registered_workflow(
                campaign_id, workflow_id, context
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(pause), pool.submit(resume)]
            for future in futures:
                future.result(timeout=30)
        with SessionLocal() as session:
            run = session.get(RecruitmentCampaignExecutionRecord, workflow_id)
            assert run is not None and run.status in {"paused", "pending"}


def test_concurrent_resume_requests_are_idempotent():
    with TestClient(app) as client:
        campaign_id, context, workflow_id = _create_approved_workflow(client)
        RecruitmentCampaignOrchestrator.pause_registered_workflow(
            campaign_id, workflow_id, context
        )
        barrier = Barrier(2)

        def resume():
            barrier.wait(timeout=10)
            return RecruitmentCampaignOrchestrator.resume_registered_workflow(
                campaign_id, workflow_id, context
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(resume), pool.submit(resume)]
            assert [future.result(timeout=30).status for future in futures] == [
                "pending",
                "pending",
            ]


def test_concurrent_retry_requests_increase_retry_budget_once():
    with TestClient(app) as client:
        campaign_id, context, workflow_id = _create_approved_workflow(client)
        with SessionLocal.begin() as session:
            run = session.get(RecruitmentCampaignExecutionRecord, workflow_id)
            assert run is not None
            run.status = "failed"
            run.attempt_count = run.max_attempts
            run.lease_token = None
            run.lease_expires_at = None
        barrier = Barrier(2)

        def retry():
            barrier.wait(timeout=10)
            return RecruitmentCampaignOrchestrator.retry_registered_workflow(
                campaign_id, workflow_id, context
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(retry), pool.submit(retry)]
            assert [future.result(timeout=30).status for future in futures] == [
                "pending",
                "pending",
            ]
        with SessionLocal() as session:
            run = session.get(RecruitmentCampaignExecutionRecord, workflow_id)
            assert run is not None and run.max_attempts == 6


def test_cancellation_fences_an_inflight_workflow_step(
    monkeypatch: pytest.MonkeyPatch,
):
    with TestClient(app) as client:
        campaign_id, context, workflow_id = _create_approved_workflow(client)
        entered_handler = Event()
        release_handler = Event()
        original = WORKFLOW_DEFINITIONS[READINESS_WORKFLOW]

        def held_handler(campaign, outputs):
            entered_handler.set()
            if not release_handler.wait(timeout=15):
                raise TimeoutError("synthetic concurrency test timed out")
            return original[0].handler(campaign, outputs)

        monkeypatch.setitem(
            WORKFLOW_DEFINITIONS,
            READINESS_WORKFLOW,
            (replace(original[0], handler=held_handler), *original[1:]),
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(
                RecruitmentCampaignOrchestrator.run_registered_workflow_dispatched,
                workflow_id,
            )
            assert entered_handler.wait(timeout=15)
            cancelled = RecruitmentCampaignOrchestrator.cancel_registered_workflow(
                campaign_id, workflow_id, context
            )
            assert cancelled.status == "cancelled"
            release_handler.set()
            finished = running.result(timeout=30)

        assert finished.status == "cancelled"
        assert all(step.status == "cancelled" for step in finished.steps)
