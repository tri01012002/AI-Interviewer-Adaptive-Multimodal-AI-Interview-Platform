import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from services.database import (
    Base,
    CandidateCriterionAssessmentRecord,
    CandidateCVDocumentRecord,
    CandidateScreeningRecord,
    InterviewAssessmentRecord,
    InterviewCriterionAssessmentRecord,
    InterviewEvidenceRecord,
    InterviewQuestionRecord,
    InterviewRecord,
    InterviewTurnRecord,
    RecruitmentApplicationRecord,
    RecruitmentCampaignHiringOutcomeRecord,
    RecruitmentCampaignRecord,
)
from services.recruitment_campaign_service import _campaign_analytics
from services.report_service import ReportService


def _report_service(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'report-test.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    return engine, factory, ReportService(str(tmp_path / "reports"), factory)


def test_report_uses_persisted_assessments_and_evidence(tmp_path):
    engine, factory, reports = _report_service(tmp_path)
    now = datetime.now(UTC)
    interview_id = "interview-report"
    with factory.begin() as session:
        session.add(
            InterviewRecord(
                id=interview_id,
                candidate_id="synthetic-candidate",
                organization_id="synthetic-organization",
                position="Backend Engineer",
                mode="text",
                current_question="Follow-up question",
                state_json=json.dumps(
                    {
                        "status": "completed",
                        "evaluation": {
                            "evaluator_type": "llm",
                            "next_action": "FINISH",
                            "feedback": "Persisted recommendation based on this answer.",
                            "missing_evidence": ["Failure recovery details"],
                        },
                    }
                ),
            )
        )
        turn = InterviewTurnRecord(
            interview_id=interview_id,
            turn_id="synthetic-turn",
            sequence_number=1,
            status="completed",
            candidate_answer="Synthetic answer quote.",
            started_at=now,
            completed_at=now,
        )
        session.add(turn)
        session.flush()
        session.add(
            InterviewAssessmentRecord(
                interview_id=interview_id,
                turn_id=turn.id,
                competency="distributed_systems",
                score=4,
                status="demonstrated",
                evidence_strength="strong",
                confidence=0.82,
                strengths_json='["Explained recovery"]',
                gaps_json='["Discuss consistency trade-offs"]',
                rationale="Persisted assessment rationale.",
                evaluator_type="llm",
                evaluator_version="test-v1",
            )
        )
        session.add(
            InterviewEvidenceRecord(
                interview_id=interview_id,
                turn_id=turn.id,
                competency="distributed_systems",
                evidence_text="Synthetic answer quote.",
                evidence_type="project_experience",
                strength="strong",
                specificity="high",
                ownership="explicit",
                relevance=0.9,
                evaluator_type="llm",
                evaluator_version="test-v1",
            )
        )
        session.add(
            InterviewCriterionAssessmentRecord(
                interview_id=interview_id,
                turn_id=turn.id,
                question_id=None,
                criterion_id="recovery",
                criterion_name="Failure recovery",
                assessment_status="partially_meets",
                evidence_json=json.dumps(
                    [
                        {
                            "competency": "recovery",
                            "text": "Synthetic answer quote.",
                            "evidence_type": "project_experience",
                            "strength": "strong",
                            "specificity": "high",
                            "ownership": "explicit",
                            "relevance": 1.0,
                        }
                    ]
                ),
                explanation="The answer describes a recovery action.",
                evidence_verification_status="source_quote_validated",
                limitations_json='["No recovery-time objective was provided."]',
                confidence=0.82,
                evaluator_type="llm",
                evaluator_version="test-v1",
                reviewed_status="meets",
                review_reason="Recruiter independently reviewed the evidence.",
                reviewed_by_user_id=None,
                reviewed_at=now,
            )
        )

    report = reports.build_report(
        "synthetic-candidate",
        interview_id,
        {"overall_score": 0, "skills": {"invented": {"score": 5}}},
        organization_id="synthetic-organization",
    )

    assert report["is_final"] is True
    assert report["evaluation_status"] == "complete"
    assert report["overall_score"] is None
    assert report["score_status"] == "not_calculated_no_approved_aggregation_policy"
    assert report["competencies"]["distributed_systems"]["score"] is None
    criterion = report["criterion_assessments"][0]
    assert criterion["criterion_id"] == "recovery"
    assert criterion["assessment_status"] == "partially_meets"
    assert criterion["evidence"][0]["text"] == "Synthetic answer quote."
    assert criterion["recruiter_override"]["status"] == "meets"
    assert report["supporting_evidence"][0]["quote"] == "Synthetic answer quote."
    assert report["strengths"] == ["Explained recovery"]
    assert report["gaps"] == ["Discuss consistency trade-offs"]
    assert report["missing_evidence"] == ["Failure recovery details"]
    assert report["ai_recommendation"]["evaluator"] == "llm"
    assert report["confidence"] == 0.82
    assert "does not replace" in report["decision_disclaimer"]
    engine.dispose()


def test_report_marks_failed_or_incomplete_interview_without_fake_evaluation(tmp_path):
    engine, factory, reports = _report_service(tmp_path)
    with factory.begin() as session:
        session.add(
            InterviewRecord(
                id="interview-partial",
                candidate_id="synthetic-candidate",
                organization_id="synthetic-organization",
                position="Backend Engineer",
                mode="text",
                current_question="Initial question",
                state_json=json.dumps(
                    {"status": "active", "evaluation": {}}
                ),
            )
        )
        session.add(
            InterviewTurnRecord(
                interview_id="interview-partial",
                turn_id="failed-turn",
                sequence_number=1,
                status="failed_retryable",
                candidate_answer="Synthetic answer.",
            )
        )

    report = reports.build_report(
        "synthetic-candidate",
        "interview-partial",
        organization_id="synthetic-organization",
    )

    assert report["is_final"] is False
    assert report["completion_status"] == "active"
    assert report["evaluation_status"] == "unavailable"
    assert report["overall_score"] is None
    assert report["failed_turn_count"] == 1
    assert report["ai_recommendation"]["text"] is None
    engine.dispose()


def test_report_write_failure_does_not_leave_partial_export(tmp_path, monkeypatch):
    engine, _factory, reports = _report_service(tmp_path)

    def fail_replace(*_args, **_kwargs):
        raise OSError("synthetic atomic promotion failure")

    monkeypatch.setattr("services.report_service.os.replace", fail_replace)
    with pytest.raises(OSError, match="synthetic atomic promotion failure"):
        reports.write_report({"synthetic": "report"})

    assert list(reports.output_dir.iterdir()) == []
    engine.dispose()


def test_report_contains_persisted_campaign_screening_and_interview_snapshot(tmp_path):
    engine, factory, reports = _report_service(tmp_path)
    now = datetime.now(UTC)
    interview_id = "interview-snapshot"
    application_id = "application-snapshot"
    campaign_id = "campaign-snapshot"
    screening_id = "screening-snapshot"
    with factory.begin() as session:
        session.add(
            RecruitmentCampaignRecord(
                id=campaign_id,
                organization_id="synthetic-organization",
                owner_user_id="synthetic-recruiter",
                director_hiring_brief="Synthetic role brief",
                competency_rubric_json="[]",
            )
        )
        session.add(
            RecruitmentApplicationRecord(
                id=application_id,
                organization_id="synthetic-organization",
                campaign_id=campaign_id,
                candidate_id="synthetic-candidate",
                status="needs_review",
                review_status="reviewed",
            )
        )
        session.add(
            CandidateCVDocumentRecord(
                id="cv-snapshot",
                organization_id="synthetic-organization",
                application_id=application_id,
                storage_key="synthetic/cv",
                file_extension=".pdf",
                media_type="application/pdf",
                byte_size=10,
                sha256="a" * 64,
                parse_status="parsed",
                parser_version="synthetic-parser",
                parsed_output_json=json.dumps(
                    {
                        "personal_information": {"email": "private@example.test"},
                        "skills": [{"name": {"value": "Python"}, "status": "self_reported_unverified"}],
                        "work_experience": [],
                    }
                ),
                extracted_text="Synthetic CV mentions Python.",
                parsed_at=now,
            )
        )
        session.add(
            CandidateScreeningRecord(
                id=screening_id,
                organization_id="synthetic-organization",
                application_id=application_id,
                rubric_version="synthetic-rubric-v1",
                rubric_snapshot_json=json.dumps(
                    {
                        "criteria": [{"criterion_id": "python", "title": "Python"}],
                        "assessment_metadata": [
                            {
                                "criterion_id": "python",
                                "category": "skill",
                                "requirement_type": "required",
                                "assessment_status": "insufficient_evidence",
                            }
                        ],
                        "input_fingerprint": "outdated-fingerprint",
                    }
                ),
                assessed_at=now,
            )
        )
        session.add(
            CandidateCriterionAssessmentRecord(
                id="screening-assessment",
                screening_id=screening_id,
                criterion_id="python",
                criterion_title="Python",
                score=None,
                evidence_json='[{"quote":"Python"}]',
                explanation="Synthetic parsed CV mentions the skill.",
                uncertainty="Proficiency is unverified.",
                review_status="confirmed",
                review_note="Recruiter reviewed the result.",
                reviewed_by_user_id="synthetic-recruiter",
                reviewed_at=now,
            )
        )
        session.add(
            InterviewRecord(
                id=interview_id,
                candidate_id="synthetic-candidate",
                organization_id="synthetic-organization",
                campaign_id=campaign_id,
                application_id=application_id,
                schedule_id="synthetic-schedule",
                objective_version=1,
                plan_version=1,
                rubric_snapshot_json="[]",
                position="Backend Engineer",
                mode="voice",
                current_question="Next question",
                state_json=json.dumps({"status": "completed"}),
            )
        )
        question = InterviewQuestionRecord(
            id="question-snapshot",
            interview_id=interview_id,
            turn_id="candidate-turn",
            sequence_number=1,
            question_text="Describe a Python project.",
            status="answered",
        )
        session.add(question)
        turn = InterviewTurnRecord(
            id="turn-snapshot",
            interview_id=interview_id,
            turn_id="candidate-turn",
            sequence_number=1,
            status="completed",
            question_id=question.id,
            candidate_answer="I built a Python service.",
            transcript_segments_json='[{"text":"I built a Python service.","start_ms":0,"end_ms":900}]',
            started_at=now,
            completed_at=now,
        )
        session.add(turn)
        session.flush()
        session.add(
            InterviewCriterionAssessmentRecord(
                interview_id=interview_id,
                turn_id=turn.id,
                question_id=question.id,
                criterion_id="implementation",
                criterion_name="Practical implementation",
                assessment_status="partially_meets",
                evidence_json=(
                    '[{"text":"I built a Python service.","strength":"strong"},'
                    '{"text":"Unsupported invented quote."}]'
                ),
                explanation="The answer describes a project.",
                evidence_verification_status="source_quote_validated",
                limitations_json="[]",
                evaluator_type="deterministic",
                evaluator_version="synthetic-v1",
                reviewed_status="meets",
                review_reason="Recruiter reviewed the full answer.",
                reviewed_by_user_id="synthetic-recruiter",
                reviewed_at=now,
            )
        )
        session.add(
            RecruitmentCampaignHiringOutcomeRecord(
                id="outcome-snapshot",
                organization_id="synthetic-organization",
                campaign_id=campaign_id,
                application_id=application_id,
                objective_version=1,
                plan_version=1,
                outcome="hired",
                criteria_satisfied=True,
                idempotency_key="synthetic-outcome-key",
                request_hash="b" * 64,
                reason="Synthetic recruiter decision.",
                decided_by_user_id="synthetic-recruiter",
                decided_at=now,
            )
        )

    report = reports.build_report(
        "synthetic-candidate",
        interview_id,
        organization_id="synthetic-organization",
    )
    repeated = reports.build_report(
        "synthetic-candidate",
        interview_id,
        organization_id="synthetic-organization",
    )

    overview = report["candidate_overview"]
    assert overview["application_status"] == "needs_review"
    assert overview["parsed_cv"]["information"]["skills"]
    assert "personal_information" not in overview["parsed_cv"]["information"]
    assert overview["screening"]["status"] == "stale"
    assert overview["screening"]["assessments"][0]["score"] is None
    assert overview["screening"]["assessments"][0]["review"]["status"] == "confirmed"
    assert overview["final_hiring_outcome"]["outcome"] == "hired"
    assert report["interview_summary"]["turns"][0]["question"] == "Describe a Python project."
    assert report["interview_summary"]["turns"][0]["transcript_status"] == "available"
    criterion = report["criterion_assessments"][0]
    assert criterion["assessment_status"] == "partially_meets"
    assert criterion["recruiter_override"]["status"] == "meets"
    assert criterion["evidence_traceability_status"] == "partial"
    assert len(criterion["evidence"]) == 1
    assert criterion["evidence"][0]["source"] == {
        "turn_id": "candidate-turn",
        "question_id": "question-snapshot",
    }
    assert report["snapshot_id"] == repeated["snapshot_id"]

    json_path = reports.write_report(report, "json")
    txt_path = reports.write_report(report, "txt")
    assert json.loads(Path(json_path).read_text(encoding="utf-8")) == report
    text_report = Path(txt_path).read_text(encoding="utf-8")
    assert "Synthetic recruiter decision." not in text_report
    assert "Final hiring outcome:\nhired" in text_report
    assert "Practical implementation" in text_report
    engine.dispose()


def test_campaign_analytics_use_application_and_interview_denominators(tmp_path):
    engine, factory, _reports = _report_service(tmp_path)
    with factory.begin() as session:
        campaign = RecruitmentCampaignRecord(
            id="analytics-campaign",
            organization_id="synthetic-organization",
            owner_user_id="synthetic-recruiter",
            director_hiring_brief="Synthetic role brief",
        )
        session.add(campaign)
        session.add_all(
            [
                RecruitmentApplicationRecord(
                    id="analytics-app-complete",
                    organization_id=campaign.organization_id,
                    campaign_id=campaign.id,
                    candidate_id="candidate-complete",
                    status="needs_review",
                    review_status="reviewed",
                ),
                RecruitmentApplicationRecord(
                    id="analytics-app-open",
                    organization_id=campaign.organization_id,
                    campaign_id=campaign.id,
                    candidate_id="candidate-open",
                    status="running",
                    review_status="pending",
                ),
                RecruitmentApplicationRecord(
                    id="analytics-app-erased",
                    organization_id=campaign.organization_id,
                    campaign_id=campaign.id,
                    candidate_id="candidate-erased",
                    status="failed",
                    failure_code="candidate_data_erased",
                    review_status="pending",
                ),
            ]
        )
        session.flush()
        session.add(
            CandidateScreeningRecord(
                id="analytics-screening",
                organization_id=campaign.organization_id,
                application_id="analytics-app-complete",
                rubric_version="synthetic",
                rubric_snapshot_json="[]",
            )
        )
        session.add_all(
            [
                InterviewRecord(
                    id="analytics-interview-complete",
                    candidate_id="candidate-complete",
                    organization_id=campaign.organization_id,
                    campaign_id=campaign.id,
                    application_id="analytics-app-complete",
                    schedule_id="schedule-complete",
                    objective_version=1,
                    plan_version=1,
                    rubric_snapshot_json="[]",
                    position="Backend Engineer",
                    mode="text",
                    current_question="Next",
                    state_json='{"status":"completed"}',
                ),
                InterviewRecord(
                    id="analytics-interview-open",
                    candidate_id="candidate-open",
                    organization_id=campaign.organization_id,
                    campaign_id=campaign.id,
                    application_id="analytics-app-open",
                    schedule_id="schedule-open",
                    objective_version=1,
                    plan_version=1,
                    rubric_snapshot_json="[]",
                    position="Backend Engineer",
                    mode="text",
                    current_question="Question",
                    state_json='{"status":"active"}',
                ),
            ]
        )
        session.flush()
        completed_turn = InterviewTurnRecord(
            id="analytics-turn-complete",
            interview_id="analytics-interview-complete",
            turn_id="complete-turn",
            sequence_number=1,
            status="completed",
            candidate_answer="Synthetic answer",
        )
        session.add(completed_turn)
        session.add(
            InterviewTurnRecord(
                id="analytics-turn-open",
                interview_id="analytics-interview-open",
                turn_id="open-turn",
                sequence_number=1,
                status="received",
            )
        )
        session.flush()
        session.add(
            InterviewAssessmentRecord(
                interview_id="analytics-interview-complete",
                turn_id=completed_turn.id,
                competency="synthetic",
                score=None,
                status="not_assessed",
                evidence_strength="weak",
                confidence=0.0,
            )
        )
        analytics = _campaign_analytics(session, campaign)
        assert analytics.application_count == 2
        assert analytics.application_status_counts == {"needs_review": 1, "running": 1}
        assert analytics.screening_status_counts == {
            "unavailable": 1,
            "awaiting_review": 0,
            "reviewed": 1,
        }
        assert analytics.interview_count == 2
        assert analytics.completed_interviews == 1
        assert analytics.interview_completion_denominator == 2
        assert analytics.interview_completion_rate == 0.5
        assert analytics.evaluation_complete_interviews == 1
        assert analytics.evaluation_completion_denominator == 2
        assert analytics.evaluation_completion_rate == 0.5
        empty_campaign = RecruitmentCampaignRecord(
            id="analytics-empty-campaign",
            organization_id="synthetic-organization",
            owner_user_id="synthetic-recruiter",
            director_hiring_brief="No applications yet",
        )
        session.add(empty_campaign)
        session.flush()
        empty_analytics = _campaign_analytics(session, empty_campaign)
        assert empty_analytics.interview_completion_denominator == 0
        assert empty_analytics.interview_completion_rate is None
        assert empty_analytics.evaluation_completion_rate is None
    engine.dispose()


def test_report_rejects_cross_tenant_candidate_scope(tmp_path):
    engine, factory, reports = _report_service(tmp_path)
    with factory.begin() as session:
        session.add(
            InterviewRecord(
                id="tenant-report",
                candidate_id="tenant-candidate",
                organization_id="tenant-one",
                position="Backend Engineer",
                mode="text",
                current_question="Question",
                state_json='{"status":"completed"}',
            )
        )
    with pytest.raises(LookupError, match="Persisted interview not found"):
        reports.build_report(
            "tenant-candidate",
            "tenant-report",
            organization_id="tenant-two",
        )
    engine.dispose()
