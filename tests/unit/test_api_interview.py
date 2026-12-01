import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import main as api_main
from apps.api.main import app
from apps.api.v1.routes.interview import service as interview_service
from integrations.llm_providers.provider import LLMTimeoutError
from services.database import (
    AccessAuditRecord,
    InterviewCriterionAssessmentRecord,
    InterviewQuestionRecord,
    InterviewRecord,
    InterviewTurnRecord,
    SessionLocal,
)
from services.interview_service import InterviewProcessingError
from services.user_store import UserStore
from tests.unit.tenant_test_utils import (
    create_candidate_through_invitation,
    create_tenant,
    start_interview,
    tenant_headers,
)

TEST_ADMIN_EMAIL = "api-test-admin@example.test"
TEST_ADMIN_PASSWORD = "api-test-only-password"


def tenant_flow(client: TestClient):
    tenant = create_tenant(client)
    _candidate, candidate_headers, profile, _invitation = (
        create_candidate_through_invitation(client, tenant)
    )
    return tenant, tenant_headers(candidate_headers, tenant.organization_id), profile[
        "candidate_id"
    ]


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        UserStore.create(TEST_ADMIN_EMAIL, TEST_ADMIN_PASSWORD, role="admin")
        yield test_client


def auth_headers(client: TestClient) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_start_interview_endpoint(client: TestClient):
    tenant = create_tenant(client)
    _candidate, _candidate_headers, profile, _invitation = (
        create_candidate_through_invitation(client, tenant)
    )
    response = client.post(
        "/api/v1/interview/start",
        json={
            "candidate_id": profile["candidate_id"],
            "position": "AI Engineer",
            "mode": "text",
        },
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["candidate_id"] == profile["candidate_id"]
    assert payload["position"] == "AI Engineer"
    assert "introduce" in payload["current_question"].lower()
    assert payload["question_source"] == "deterministic"


def test_submit_answer_endpoint_updates_state_and_scores(client: TestClient):
    tenant, headers, candidate_id = tenant_flow(client)
    interview_id = start_interview(client, tenant, candidate_id)["interview_id"]

    response = client.post(
        f"/api/v1/interview/{interview_id}/answer",
        json={
            "turn_id": "turn-api-1",
            "answer": (
                "I have worked with Python, PyTorch, and YOLOv8 for computer vision. "
                "I also deployed a model to production and optimized inference latency."
            ),
        },
        headers=headers,
    )

    assert response.status_code == 200
    payload = response.json()
    # Candidates receive the allowlisted view only (Phase E contract); scoring
    # internals are verified through the recruiter (staff) view.
    for internal in (
        "skills",
        "evaluation",
        "overall_score",
        "question_source",
        "criterion_assessments",
    ):
        assert internal not in payload
    staff = client.get(
        f"/api/v1/interview/{interview_id}",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    assert "score" not in staff["skills"]["general"]
    assert staff["skills"]["general"]["assessment_status"] == "insufficient_evidence"
    assert staff["evaluation"]["assessment"]["competency"] == "general"
    assert staff["overall_score"] is None
    assert staff["criterion_assessments"]
    assert staff["question_source"] == "deterministic"


def test_answer_size_is_bounded_before_provider_processing(client: TestClient):
    tenant, headers, candidate_id = tenant_flow(client)
    interview_id = start_interview(client, tenant, candidate_id)["interview_id"]

    response = client.post(
        f"/api/v1/interview/{interview_id}/answer",
        json={"turn_id": "oversized-answer", "answer": "x" * 12001},
        headers=headers,
    )

    assert response.status_code == 422


def test_recruiter_override_requires_reason_and_preserves_original_assessment(
    client: TestClient,
):
    tenant, candidate_headers, candidate_id = tenant_flow(client)
    interview_id = start_interview(client, tenant, candidate_id)["interview_id"]
    answer = client.post(
        f"/api/v1/interview/{interview_id}/answer",
        json={
            "turn_id": f"review-{uuid4()}",
            "answer": "I implemented a Python API and reduced latency by 40%.",
        },
        headers=candidate_headers,
    )
    assert answer.status_code == 200

    with SessionLocal.begin() as session:
        interview = session.get(InterviewRecord, interview_id)
        interview_state = json.loads(interview.state_json)
        interview_state["status"] = "active"
        interview.state_json = json.dumps(interview_state)

    with SessionLocal() as session:
        assessment = session.execute(
            select(InterviewCriterionAssessmentRecord).where(
                InterviewCriterionAssessmentRecord.interview_id == interview_id
            )
        ).scalar_one()
        assessment_id = assessment.id
        original_status = assessment.assessment_status

    endpoint = (
        f"/api/v1/interview/{interview_id}/evaluation/assessments/"
        f"{assessment_id}/override"
    )
    review_headers = tenant_headers(
        tenant.recruiter_headers, tenant.organization_id
    )
    active_review = client.post(
        endpoint,
        json={"reviewed_status": "meets", "reason": "Premature review"},
        headers=review_headers,
    )
    assert active_review.status_code == 409

    with SessionLocal.begin() as session:
        interview = session.get(InterviewRecord, interview_id)
        interview_state = json.loads(interview.state_json)
        interview_state["status"] = "completed"
        interview.state_json = json.dumps(interview_state)
    missing_reason = client.post(
        endpoint,
        json={"reviewed_status": "meets", "reason": "   "},
        headers=review_headers,
    )
    assert missing_reason.status_code == 422

    candidate_attempt = client.post(
        endpoint,
        json={"reviewed_status": "meets", "reason": "Reviewed answer"},
        headers=candidate_headers,
    )
    assert candidate_attempt.status_code == 403
    other_tenant = create_tenant(client, name="Other Review Organization")
    cross_tenant_attempt = client.post(
        endpoint,
        json={"reviewed_status": "meets", "reason": "Cross-tenant attempt"},
        headers=tenant_headers(
            other_tenant.recruiter_headers, other_tenant.organization_id
        ),
    )
    assert cross_tenant_attempt.status_code == 404

    reviewed = client.post(
        endpoint,
        json={
            "reviewed_status": "partially_meets",
            "reason": "Recruiter verified the implementation example.",
        },
        headers=review_headers,
    )
    assert reviewed.status_code == 200, reviewed.text
    body = reviewed.json()
    assert body["assessment_status"] == original_status
    assert body["recruiter_override"]["status"] == "partially_meets"
    assert body["recruiter_override"]["reason"] == (
        "Recruiter verified the implementation example."
    )
    assert body["recruiter_override"]["reviewed_by_user_id"] == tenant.recruiter["id"]

    staff_view = client.get(
        f"/api/v1/interview/{interview_id}",
        headers=review_headers,
    )
    assert staff_view.status_code == 200
    visible = staff_view.json()["criterion_assessments"][0]
    assert visible["assessment_status"] == original_status
    assert visible["recruiter_override"]["status"] == "partially_meets"

    with SessionLocal() as session:
        persisted = session.get(InterviewCriterionAssessmentRecord, assessment_id)
        assert persisted.assessment_status == original_status
        assert persisted.reviewed_status == "partially_meets"
        audit = session.execute(
            select(AccessAuditRecord).where(
                AccessAuditRecord.resource_type == "interview_criterion_assessment",
                AccessAuditRecord.resource_id == assessment_id,
                AccessAuditRecord.action
                == "interview_criterion_assessment_overridden",
            )
        ).scalar_one()
        assert audit.actor_user_id == tenant.recruiter["id"]
        assert audit.organization_id == tenant.organization_id


def test_duplicate_turn_id_replays_without_appending_history(client: TestClient):
    tenant, headers, candidate_id = tenant_flow(client)
    interview_id = start_interview(client, tenant, candidate_id)["interview_id"]
    request = {
        "turn_id": "turn-duplicate-1",
        "answer": "I deployed a Python service to production.",
    }

    first = client.post(f"/api/v1/interview/{interview_id}/answer", json=request, headers=headers)
    second = client.post(f"/api/v1/interview/{interview_id}/answer", json=request, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["questions_answered"] == 1
    assert second.json() == first.json()


def test_adaptive_graph_result_and_answered_question_are_persisted(client: TestClient):
    tenant, headers, candidate_id = tenant_flow(client)
    start = start_interview(client, tenant, candidate_id)
    interview_id = start["interview_id"]
    first_question = start["current_question"]
    turn_id = f"turn-graph-state-{uuid4()}"

    response = client.post(
        f"/api/v1/interview/{interview_id}/answer",
        json={"turn_id": turn_id, "answer": "I deployed a Python service."},
        headers=headers,
    )

    assert response.status_code == 200
    candidate_view = response.json()
    assert candidate_view["current_question"] != first_question
    state = client.get(
        f"/api/v1/interview/{interview_id}",
        headers=tenant_headers(tenant.recruiter_headers, tenant.organization_id),
    ).json()
    assert state["evaluation"]["assessment"]["competency"] == "general"
    assert state["next_action"] == state["recommended_next_action"]
    assert state["current_question"] == candidate_view["current_question"]
    persisted = client.get(f"/api/v1/interview/{interview_id}", headers=headers).json()
    assert persisted["current_question"] == state["current_question"]
    assert "evaluation" not in persisted

    with SessionLocal() as session:
        turn = session.execute(
            select(InterviewTurnRecord).where(
                InterviewTurnRecord.interview_id == interview_id,
                InterviewTurnRecord.turn_id == turn_id,
            )
        ).scalar_one()
        questions = session.execute(
            select(InterviewQuestionRecord)
            .where(InterviewQuestionRecord.interview_id == interview_id)
            .order_by(InterviewQuestionRecord.sequence_number)
        ).scalars().all()
    assert turn.status == "completed"
    assert turn.question_id == questions[0].id
    assert len(questions) == 2
    assert questions[1].question_text == state["current_question"]


def test_interview_endpoints_require_authentication(client: TestClient):
    response = client.get("/api/v1/interviews")
    assert response.status_code == 401


def test_evaluation_provider_failure_returns_retryable_service_error(client: TestClient, monkeypatch):
    tenant, headers, candidate_id = tenant_flow(client)
    interview_id = start_interview(client, tenant, candidate_id)["interview_id"]
    request = {"turn_id": "turn-evaluation-retry", "answer": "I implemented a Python API."}
    original_evaluate = interview_service.evaluator.evaluate_result
    monkeypatch.setattr(
        interview_service.evaluator,
        "evaluate_result",
        lambda *args: (_ for _ in ()).throw(LLMTimeoutError("provider timed out")),
    )

    failed = client.post(f"/api/v1/interview/{interview_id}/answer", json=request, headers=headers)
    assert failed.status_code == 503
    assert "same turn_id" in failed.json()["detail"]

    monkeypatch.setattr(interview_service.evaluator, "evaluate_result", original_evaluate)
    retry = client.post(f"/api/v1/interview/{interview_id}/answer", json=request, headers=headers)
    assert retry.status_code == 200


def test_processing_duplicate_returns_retryable_conflict(client: TestClient, monkeypatch):
    tenant, headers, candidate_id = tenant_flow(client)
    interview_id = start_interview(client, tenant, candidate_id)["interview_id"]
    monkeypatch.setattr(
        interview_service,
        "submit_answer",
        lambda *args: (_ for _ in ()).throw(
            InterviewProcessingError("Interview is still processing; retry the same turn_id and answer.")
        ),
    )

    response = client.post(
        f"/api/v1/interview/{interview_id}/answer",
        json={"turn_id": "turn-processing", "answer": "I used Python."},
        headers=headers,
    )

    assert response.status_code == 409
    assert "still processing" in response.json()["detail"]


@pytest.mark.asyncio
async def test_production_startup_skips_development_database_and_admin_bootstrap(monkeypatch):
    class RedisClientStub:
        _client = None

        def __init__(self, *args, **kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setattr(api_main.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(api_main.settings, "SECRET_KEY", "production-test-secret-key-that-is-long-enough")
    monkeypatch.setattr(api_main.settings, "ENABLE_DEV_ADMIN_BOOTSTRAP", False)
    monkeypatch.setattr(api_main.settings, "DEBUG", False)
    monkeypatch.setattr(
        api_main.settings,
        "DATABASE_URL",
        "postgresql+psycopg2://test:test@127.0.0.1/test_task8_only",
    )
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_FAIL_OPEN", False)
    monkeypatch.setattr(api_main.settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(api_main, "RedisClient", RedisClientStub)
    monkeypatch.setattr(api_main, "init_db", lambda: pytest.fail("production must use migrations"))
    monkeypatch.setattr(
        api_main.UserStore,
        "ensure_default_admin",
        lambda *args, **kwargs: pytest.fail("production must not seed a default admin"),
    )

    async with api_main.lifespan(app):
        pass


def test_production_security_requires_private_secret_and_disabled_bootstrap(monkeypatch):
    monkeypatch.setattr(api_main.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(api_main.settings, "SECRET_KEY", "your-secret-key-change-in-production")
    monkeypatch.setattr(api_main.settings, "ENABLE_DEV_ADMIN_BOOTSTRAP", False)

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        api_main.validate_production_security()

    monkeypatch.setattr(api_main.settings, "SECRET_KEY", "production-test-secret-key-that-is-long-enough")
    monkeypatch.setattr(api_main.settings, "ENABLE_DEV_ADMIN_BOOTSTRAP", True)
    with pytest.raises(RuntimeError, match="BOOTSTRAP"):
        api_main.validate_production_security()


def test_production_security_rejects_debug_and_fail_open_rate_limits(monkeypatch):
    monkeypatch.setattr(api_main.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(api_main.settings, "SECRET_KEY", "production-test-secret-key-that-is-long-enough")
    monkeypatch.setattr(api_main.settings, "ENABLE_DEV_ADMIN_BOOTSTRAP", False)
    monkeypatch.setattr(api_main.settings, "DEBUG", True)
    monkeypatch.setattr(
        api_main.settings,
        "DATABASE_URL",
        "postgresql+psycopg2://test:test@127.0.0.1/test_task8_only",
    )
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_FAIL_OPEN", False)

    with pytest.raises(RuntimeError, match="DEBUG"):
        api_main.validate_production_security()

    monkeypatch.setattr(api_main.settings, "DEBUG", False)
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_FAIL_OPEN", True)
    with pytest.raises(RuntimeError, match="fail closed"):
        api_main.validate_production_security()


def test_production_security_requires_postgresql(monkeypatch):
    monkeypatch.setattr(api_main.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(api_main.settings, "SECRET_KEY", "production-test-secret-key-that-is-long-enough")
    monkeypatch.setattr(api_main.settings, "ENABLE_DEV_ADMIN_BOOTSTRAP", False)
    monkeypatch.setattr(api_main.settings, "DEBUG", False)
    monkeypatch.setattr(api_main.settings, "DATABASE_URL", "sqlite:///storage/not-for-production.db")
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_FAIL_OPEN", False)
    monkeypatch.setattr(api_main.settings, "REDIS_URL", "redis://localhost:6379/0")

    with pytest.raises(RuntimeError, match="PostgreSQL"):
        api_main.validate_production_security()


def test_production_security_requires_one_api_worker_per_container(monkeypatch):
    monkeypatch.setattr(api_main.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(
        api_main.settings,
        "SECRET_KEY",
        "synthetic-production-secret-key-long-enough",
    )
    monkeypatch.setattr(api_main.settings, "ENABLE_DEV_ADMIN_BOOTSTRAP", False)
    monkeypatch.setattr(api_main.settings, "DEBUG", False)
    monkeypatch.setattr(
        api_main.settings,
        "DATABASE_URL",
        "postgresql+psycopg2://synthetic:synthetic@127.0.0.1/test",
    )
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(api_main.settings, "RATE_LIMIT_FAIL_OPEN", False)
    monkeypatch.setattr(api_main.settings, "REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(api_main.settings, "API_WORKERS", 2)

    with pytest.raises(RuntimeError, match="one API worker"):
        api_main.validate_production_security()
