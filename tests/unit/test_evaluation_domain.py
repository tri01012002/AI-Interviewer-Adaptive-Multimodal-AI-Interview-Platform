from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import app
from evaluation.service import (
    AssessmentStatus,
    CompetencyAssessment,
    CriterionAssessmentStatus,
    DeterministicEvaluator,
    EvaluationService,
    EvidenceStrength,
    Rubric,
)
from services.database import (
    InterviewAssessmentRecord,
    InterviewCriterionAssessmentRecord,
    InterviewEvidenceRecord,
    SessionLocal,
)
from services.interview_service import InterviewService
from tests.unit.tenant_test_utils import (
    create_candidate_through_invitation,
    create_tenant,
)


def test_empty_answer_is_not_assessed_not_zero_failure():
    result = DeterministicEvaluator().evaluate("Question", "", "python", Rubric(competency="python"))

    assert result.assessment.status == AssessmentStatus.NOT_ASSESSED
    assert result.assessment.score is None
    assert "not assessed" in result.assessment.gaps[0]
    assert result.assessment.confidence == 0


def test_deterministic_evidence_is_verbatim_and_not_a_competency_verdict():
    result = DeterministicEvaluator().evaluate(
        "How did you use Python?",
        "I implemented a Python API and reduced latency by 40%.",
        "python",
        Rubric(competency="python"),
    )

    assert result.assessment.status == AssessmentStatus.INSUFFICIENT_EVIDENCE
    assert result.assessment.score is None
    assert result.assessment.evidence_strength == EvidenceStrength.WEAK
    assert result.assessment.confidence == 0
    assert result.evidence
    assert all(item.text in "I implemented a Python API and reduced latency by 40%." for item in result.evidence)
    assert result.criterion_assessments[0].status == CriterionAssessmentStatus.INSUFFICIENT_EVIDENCE
    assert result.criterion_assessments[0].evidence_verification_status == "source_quote_validated"


def test_unrelated_answer_does_not_invent_evidence():
    result = DeterministicEvaluator().evaluate(
        "How did you use Python?", "I enjoy solving customer problems.", "python", Rubric(competency="python")
    )

    assert result.evidence == []
    assert result.assessment.status == AssessmentStatus.INSUFFICIENT_EVIDENCE
    assert result.criterion_assessments[0].status == CriterionAssessmentStatus.INSUFFICIENT_EVIDENCE


def test_scores_and_confidence_are_bounded():
    assessment = CompetencyAssessment(competency="python", score=5, confidence=1)

    assert 0 <= assessment.score <= 5
    assert 0 <= assessment.confidence <= 1


def test_interview_aggregation_does_not_turn_missing_competency_into_zero_assessment():
    missing = CompetencyAssessment(competency="database", status=AssessmentStatus.NOT_ASSESSED)
    strong = CompetencyAssessment(
        competency="python", score=4, status=AssessmentStatus.STRONG_EVIDENCE, strengths=["built an API"]
    )

    aggregate = EvaluationService.aggregate([missing, strong])

    assert aggregate["evidence_coverage"] == 0.5
    assert aggregate["overall_score"] is None
    assert aggregate["competencies"][0]["status"] == AssessmentStatus.NOT_ASSESSED


def test_answer_persists_evidence_assessment_and_versioned_competency_state():
    with TestClient(app) as client:
        tenant = create_tenant(client)
        candidate, _headers, profile, _invitation = (
            create_candidate_through_invitation(client, tenant)
        )

    service = InterviewService()
    state = service.start_interview(
        profile["candidate_id"],
        "AI Engineer",
        owner_user_id=candidate["id"],
        owner_role="candidate",
        organization_id=tenant.organization_id,
    )
    service.submit_answer(
        state["interview_id"],
        "I provided a general example: I implemented a Python API and reduced latency by 40%.",
        f"evaluation-turn-{uuid4()}",
        candidate["id"],
        "candidate",
        tenant.organization_id,
    )

    with SessionLocal() as session:
        evidence = session.execute(
            select(InterviewEvidenceRecord).where(InterviewEvidenceRecord.interview_id == state["interview_id"])
        ).scalars().all()
        assessments = session.execute(
            select(InterviewAssessmentRecord).where(InterviewAssessmentRecord.interview_id == state["interview_id"])
        ).scalars().all()
        criteria = session.execute(
            select(InterviewCriterionAssessmentRecord).where(
                InterviewCriterionAssessmentRecord.interview_id == state["interview_id"]
            )
        ).scalars().all()

    assert evidence
    assert criteria
    assert all(item.turn_id == assessments[0].turn_id for item in evidence)
    assert assessments[0].evaluator_type == "deterministic"
    assert assessments[0].evaluator_version == "phase-6-v1"
    assert assessments[0].score is None
    assert all(item.assessment_status == "insufficient_evidence" for item in criteria)


def test_multiple_questions_retain_separate_evidence_for_one_criterion():
    with TestClient(app) as client:
        tenant = create_tenant(client)
        candidate, _headers, profile, _invitation = (
            create_candidate_through_invitation(client, tenant)
        )

    service = InterviewService()
    state = service.start_interview(
        profile["candidate_id"],
        "AI Engineer",
        owner_user_id=candidate["id"],
        owner_role="candidate",
        organization_id=tenant.organization_id,
    )
    for index in range(2):
        state = service.submit_answer(
            state["interview_id"],
            f"I gave a general example for follow-up {index}.",
            f"criterion-question-{index}-{uuid4()}",
            candidate["id"],
            "candidate",
            tenant.organization_id,
        )

    with SessionLocal() as session:
        criteria = session.execute(
            select(InterviewCriterionAssessmentRecord)
            .where(
                InterviewCriterionAssessmentRecord.interview_id
                == state["interview_id"]
            )
            .order_by(InterviewCriterionAssessmentRecord.created_at)
        ).scalars().all()

    assert len(criteria) == 2
    assert len({item.criterion_id for item in criteria}) == 1
    assert len({item.turn_id for item in criteria}) == 2
    assert len({item.question_id for item in criteria}) == 2
