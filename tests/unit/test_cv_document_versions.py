from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import app
from config import settings
from services.candidate_application_service import CandidateApplicationService
from services.database import CandidateCVDocumentRecord, SessionLocal
from tests.unit.tenant_test_utils import tenant_headers
from tests.unit.test_recruitment_candidate_intake import (
    create_candidate_and_campaign,
    make_docx,
    submit_cv,
)


def test_cv_version_creation_active_switch_and_historical_download(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    with TestClient(app) as client:
        tenant, _, candidate_headers, _, campaign_id = create_candidate_and_campaign(client)
        headers = tenant_headers(candidate_headers, tenant.organization_id)

        first = submit_cv(
            client,
            tenant,
            candidate_headers,
            campaign_id,
            make_docx(
                "Full Name: Version One",
                "Work Experience",
                "Company: First Employer",
                "Responsibilities: Built Python APIs.",
            ),
        )
        assert first.status_code == 202, first.text
        application_id = first.json()["id"]
        processed = CandidateApplicationService.process_dispatched(application_id)
        assert processed is not None and processed.status == "needs_review"

        cv2 = make_docx(
            "Full Name: Version Two",
            "Work Experience",
            "Company: Second Employer",
            "Responsibilities: Built Kubernetes services.",
        )
        second = submit_cv(
            client,
            tenant,
            candidate_headers,
            campaign_id,
            cv2,
        )
        assert second.status_code == 202, second.text
        processed = CandidateApplicationService.process_dispatched(application_id)
        assert processed is not None and processed.status == "needs_review"

        duplicate = submit_cv(
            client,
            tenant,
            candidate_headers,
            campaign_id,
            cv2,
        )
        assert duplicate.status_code == 202, duplicate.text
        assert duplicate.json()["id"] == application_id

        versions = client.get(
            f"/api/v1/recruitment-applications/{application_id}/cv/versions",
            headers=headers,
        )
        assert versions.status_code == 200, versions.text
        records = versions.json()
        assert [item["document_version"] for item in records] == [1, 2]
        assert [item["is_active"] for item in records] == [False, True]

        historical = client.get(
            f"/api/v1/recruitment-applications/{application_id}/cv/versions/1",
            headers=headers,
        )
        assert historical.status_code == 200, historical.text
        assert historical.content.startswith(b"PK")
        assert len(historical.content) > 0

        active = client.get(
            f"/api/v1/recruitment-applications/{application_id}/cv",
            headers=headers,
        )
        assert active.status_code == 200, active.text
        assert active.content.startswith(b"PK")
        assert active.content != historical.content


def test_failed_new_version_does_not_replace_active_cv(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(settings, "CV_STORAGE_PATH", str(tmp_path))
    with TestClient(app) as client:
        tenant, _, candidate_headers, _, campaign_id = create_candidate_and_campaign(client)

        first = submit_cv(
            client,
            tenant,
            candidate_headers,
            campaign_id,
            make_docx("Full Name: Valid Active CV", "Skills", "Python"),
        )
        assert first.status_code == 202
        application_id = first.json()["id"]
        assert CandidateApplicationService.process_dispatched(application_id).status == "needs_review"

        failed = submit_cv(
            client,
            tenant,
            candidate_headers,
            campaign_id,
            make_docx(),
        )
        assert failed.status_code == 202
        result = CandidateApplicationService.process_dispatched(application_id)
        assert result is not None

        with SessionLocal() as session:
            documents = session.execute(
                select(CandidateCVDocumentRecord).where(
                    CandidateCVDocumentRecord.application_id == application_id
                )
                .order_by(CandidateCVDocumentRecord.document_version)
            ).scalars().all()
        assert len(documents) == 2
        assert [(item.document_version, item.is_active) for item in documents] == [
            (1, True),
            (2, False),
        ]
