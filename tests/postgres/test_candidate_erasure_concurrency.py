"""Candidate update-versus-erasure locking on a disposable PostgreSQL database."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from apps.api.main import app
from services.database import CandidateRecord, SessionLocal, engine
from tests.unit.tenant_test_utils import (
    create_candidate_through_invitation,
    create_tenant,
    tenant_headers,
)

pytestmark = pytest.mark.skipif(
    engine.dialect.name != "postgresql",
    reason="candidate erasure row-lock test requires disposable PostgreSQL",
)


def test_candidate_update_racing_erasure_cannot_restore_personal_data():
    setup_client = TestClient(app)
    tenant = create_tenant(setup_client, name="Candidate erasure lock test")
    _, candidate_headers, profile, _ = create_candidate_through_invitation(
        setup_client, tenant, name="Synthetic Lock Test Candidate"
    )
    candidate_id = profile["candidate_id"]
    start = Barrier(2)

    def update_candidate():
        client = TestClient(app)
        start.wait(timeout=10)
        return client.patch(
            f"/api/v1/candidates/{candidate_id}",
            json={"name": "Synthetic Concurrent Update"},
            headers=tenant_headers(candidate_headers, tenant.organization_id),
        )

    def erase_candidate():
        client = TestClient(app)
        start.wait(timeout=10)
        return client.delete(
            f"/api/v1/candidates/{candidate_id}/personal-data",
            headers=tenant_headers(tenant.org_admin_headers, tenant.organization_id),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        update_future = executor.submit(update_candidate)
        erase_future = executor.submit(erase_candidate)
        update_response = update_future.result(timeout=30)
        erase_response = erase_future.result(timeout=30)

    assert update_response.status_code in {200, 404}, update_response.text
    assert erase_response.status_code == 200, erase_response.text
    with SessionLocal() as session:
        candidate = session.get(CandidateRecord, candidate_id)
        assert candidate is not None
        assert candidate.name == "[erased]"
        assert candidate.email == f"erased-{candidate_id}@erased.invalid"
        assert candidate.phone is None
