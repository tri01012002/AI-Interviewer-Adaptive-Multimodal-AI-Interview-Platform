"""Persisted interview outcome reports.

Report exports are written to
``<STORAGE_PATH>/reports/<organization_id>/<interview_id>/report_<uuid>.<ext>``
so candidate erasure can find and delete them deterministically without a
database record. Exports written before this layout
(``<STORAGE_PATH>/report_<uuid>.<ext>``) are found by reading a size-bounded
header; see :func:`delete_candidate_report_exports` and
docs/CANDIDATE_DATA_DELETION.md.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import select

from config import settings
from services.database import (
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
    SessionLocal,
)

logger = logging.getLogger(__name__)

REPORT_EXPORT_SUBDIR = "reports"
_LEGACY_REPORT_NAME = re.compile(
    r"^(?:report_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"\.(?:json|txt)|\.report-[A-Za-z0-9_]{1,64}\.tmp)$"
)
_SAFE_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# Legacy exports put the identifiers first; never read more than this.
_LEGACY_HEADER_BYTES = 64 * 1024
# ``json.dumps(report, indent=2)`` writes top-level keys with exactly two
# spaces of indentation and escapes quotes inside string values, so evidence
# text cannot forge these lines.
_JSON_INTERVIEW_ID = re.compile(r'^  "interview_id": "([^"\\]*)"', re.MULTILINE)
_JSON_CANDIDATE_ID = re.compile(r'^  "candidate_id": "([^"\\]*)"', re.MULTILINE)
_TEXT_INTERVIEW_ID = re.compile(r"\AInterview: (\S+)")


class ReportExportUnavailable(HTTPException):
    """The interview's candidate data was erased; no report may be exported."""

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_410_GONE,
            detail={
                "code": "candidate_personal_data_erased",
                "message": (
                    "The candidate's personal data was erased; "
                    "reports are no longer available."
                ),
            },
        )


def _refuse_erased(persisted_state: Any) -> None:
    if isinstance(persisted_state, dict) and persisted_state.get("personal_data_erased"):
        raise ReportExportUnavailable()


def report_export_root() -> Path:
    """Root directory that holds report exports (``settings.STORAGE_PATH``)."""
    return Path(settings.STORAGE_PATH)


def _path_segment(identifier: str) -> str:
    if _SAFE_PATH_SEGMENT.fullmatch(identifier):
        return identifier
    # Deterministic and filesystem-safe for identifiers with unusual characters.
    return "h-" + hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:40]


def report_export_directory(root: Path, organization_id: str, interview_id: str) -> Path:
    return (
        root
        / REPORT_EXPORT_SUBDIR
        / _path_segment(organization_id)
        / _path_segment(interview_id)
    )


class ReportService:
    """Build recruiter reports from durable interview and assessment records."""

    def __init__(self, output_dir: str | None = None, session_factory: Any | None = None) -> None:
        self._configured_output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._session_factory = session_factory or SessionLocal

    @property
    def output_dir(self) -> Path:
        # Resolved on use so the API's module-level instance follows the
        # configured STORAGE_PATH that candidate erasure also scans.
        if self._configured_output_dir:
            return Path(self._configured_output_dir)
        return report_export_root()

    def build_report(
        self,
        candidate_id: str,
        interview_id: str,
        state: dict[str, Any] | None = None,
        organization_id: str | None = None,
    ) -> dict[str, Any]:
        del state
        if not organization_id:
            raise LookupError("Persisted interview not found")
        with self._session_factory() as session:
            if session.get_bind().dialect.name == "postgresql":
                from sqlalchemy import text

                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            interview = session.get(InterviewRecord, interview_id)
            if (
                interview is None
                or interview.candidate_id != candidate_id
                or interview.organization_id != organization_id
            ):
                raise LookupError("Persisted interview not found")

            persisted_state = json.loads(interview.state_json)
            _refuse_erased(persisted_state)
            turns = list(
                session.execute(
                    select(InterviewTurnRecord)
                    .where(InterviewTurnRecord.interview_id == interview_id)
                    .order_by(InterviewTurnRecord.sequence_number)
                ).scalars()
            )
            criterion_assessments = list(
                session.execute(
                    select(InterviewCriterionAssessmentRecord)
                    .where(
                        InterviewCriterionAssessmentRecord.interview_id
                        == interview_id
                    )
                    .order_by(
                        InterviewCriterionAssessmentRecord.created_at,
                        InterviewCriterionAssessmentRecord.criterion_id,
                    )
                ).scalars()
            )
            assessments = list(
                session.execute(
                    select(InterviewAssessmentRecord)
                    .where(InterviewAssessmentRecord.interview_id == interview_id)
                    .order_by(InterviewAssessmentRecord.created_at)
                ).scalars()
            )
            evidence = list(
                session.execute(
                    select(InterviewEvidenceRecord)
                    .where(InterviewEvidenceRecord.interview_id == interview_id)
                    .order_by(InterviewEvidenceRecord.created_at)
                ).scalars()
            )
            questions = list(
                session.execute(
                    select(InterviewQuestionRecord)
                    .where(InterviewQuestionRecord.interview_id == interview_id)
                    .order_by(InterviewQuestionRecord.sequence_number)
                ).scalars()
            )
            application = None
            cv_document = None
            screening = None
            screening_assessments = []
            hiring_outcome = None
            campaign_record = None
            if interview.application_id is not None:
                application = session.execute(
                    select(RecruitmentApplicationRecord).where(
                        RecruitmentApplicationRecord.id == interview.application_id,
                        RecruitmentApplicationRecord.organization_id
                        == organization_id,
                        RecruitmentApplicationRecord.campaign_id
                        == interview.campaign_id,
                        RecruitmentApplicationRecord.candidate_id == candidate_id,
                    )
                ).scalar_one_or_none()
            if application is not None:
                cv_document = session.execute(
                    select(CandidateCVDocumentRecord).where(
                        CandidateCVDocumentRecord.organization_id == organization_id,
                        CandidateCVDocumentRecord.application_id == application.id,
                    )
                ).scalar_one_or_none()
                screening = session.execute(
                    select(CandidateScreeningRecord).where(
                        CandidateScreeningRecord.organization_id == organization_id,
                        CandidateScreeningRecord.application_id == application.id,
                    )
                ).scalar_one_or_none()
                if screening is not None:
                    screening_assessments = list(
                        session.execute(
                            select(CandidateCriterionAssessmentRecord)
                            .where(
                                CandidateCriterionAssessmentRecord.screening_id
                                == screening.id
                            )
                            .order_by(
                                CandidateCriterionAssessmentRecord.criterion_id
                            )
                        ).scalars()
                    )
                hiring_outcome = session.execute(
                    select(RecruitmentCampaignHiringOutcomeRecord).where(
                        RecruitmentCampaignHiringOutcomeRecord.organization_id
                        == organization_id,
                        RecruitmentCampaignHiringOutcomeRecord.campaign_id
                        == interview.campaign_id,
                        RecruitmentCampaignHiringOutcomeRecord.application_id
                        == application.id,
                    )
                ).scalar_one_or_none()
            if interview.campaign_id is not None:
                campaign_record = session.execute(
                    select(RecruitmentCampaignRecord).where(
                        RecruitmentCampaignRecord.id == interview.campaign_id,
                        RecruitmentCampaignRecord.organization_id == organization_id,
                    )
                ).scalar_one_or_none()

        competency_reports, confidences, strengths, gaps = _competency_summary(
            assessments, evidence
        )
        latest_evaluation = persisted_state.get("evaluation", {})
        missing_evidence = _unique(latest_evaluation.get("missing_evidence", []))
        failed_turns, pending_turns, evaluation_status, is_final = _evaluation_summary(
            persisted_state.get("status", "unknown"),
            turns,
            assessments,
            criterion_assessments,
        )
        turn_by_id = {turn.id: turn for turn in turns}
        question_by_id = {question.id: question for question in questions}
        question_by_turn_id = {
            question.turn_id: question
            for question in questions
            if question.turn_id is not None
        }
        criterion_rows = [
            _criterion_report(
                item, turn_by_id, question_by_id, question_by_turn_id
            )
            for item in criterion_assessments
        ]
        question_answers = [
            _turn_report(turn, question_by_id, question_by_turn_id)
            for turn in turns
        ]
        screening_report = _screening_report(
            application, cv_document, screening, screening_assessments, campaign_record
        )
        parsed_cv = _parsed_cv_summary(cv_document)
        limitations = _report_limitations(
            interview,
            application,
            cv_document,
            screening_report,
            assessments,
            criterion_assessments,
            turns,
            evaluation_status,
            hiring_outcome,
        )
        summary = (
            f"{len(assessments)} persisted competency assessment(s) and "
            f"{len(criterion_assessments)} criterion assessment(s) across "
            f"{len(competency_reports)} competency/competencies."
            if assessments or criterion_assessments
            else "No persisted interview assessment is available."
        )
        assessment_payload = latest_evaluation.get("assessment", {})
        recommendation_text = latest_evaluation.get("feedback") or assessment_payload.get(
            "rationale"
        )
        recommendation = {
            "text": recommendation_text,
            "next_action": latest_evaluation.get("next_action")
            or assessment_payload.get("next_action"),
            "evaluator": latest_evaluation.get("evaluator_type"),
        }
        areas_for_assessment = _unique([*gaps, *missing_evidence])
        for name, values in competency_reports.items():
            if values["confidence"] is not None and values["confidence"] < 0.6:
                areas_for_assessment.append(
                    f"Gather additional evidence for {name}; assessment confidence is limited."
                )

        first_started = min(
            (turn.started_at for turn in turns if turn.started_at is not None),
            default=None,
        )
        last_completed = max(
            (turn.completed_at for turn in turns if turn.completed_at is not None),
            default=None,
        )
        duration_seconds = (
            max(0, int((last_completed - first_started).total_seconds()))
            if first_started is not None and last_completed is not None
            else None
        )
        source_versions = {
            "interview_updated_at": interview.updated_at.isoformat(),
            "turns_updated_at": _latest_iso(turn.updated_at for turn in turns),
            "evaluation_created_at": _latest_iso(
                [
                    *(item.created_at for item in assessments),
                    *(item.created_at for item in criterion_assessments),
                ]
            ),
            "campaign_updated_at": (
                None
                if campaign_record is None
                else campaign_record.updated_at.isoformat()
            ),
            "cv_parsed_at": (
                None
                if cv_document is None or cv_document.parsed_at is None
                else cv_document.parsed_at.isoformat()
            ),
            "screening_assessed_at": (
                None if screening is None else screening.assessed_at.isoformat()
            ),
            "hiring_outcome_decided_at": (
                None
                if hiring_outcome is None
                else hiring_outcome.decided_at.isoformat()
            ),
        }
        report = {
            "report_schema_version": 1,
            "candidate_id": interview.candidate_id,
            "interview_id": interview.id,
            "position": interview.position,
            "source_versions": source_versions,
            "campaign": (
                None
                if interview.campaign_id is None
                else {
                    "campaign_id": interview.campaign_id,
                    "application_id": interview.application_id,
                    "schedule_id": interview.schedule_id,
                    "objective_version": interview.objective_version,
                    "plan_version": interview.plan_version,
                    "rubric_snapshot": json.loads(
                        interview.rubric_snapshot_json or "[]"
                    ),
                }
            ),
            "candidate_overview": {
                "candidate_id": interview.candidate_id,
                "application_id": interview.application_id,
                "campaign_id": interview.campaign_id,
                "position": interview.position,
                "application_status": (
                    None if application is None else application.status
                ),
                "parsed_cv": parsed_cv,
                "screening": screening_report,
                "final_hiring_outcome": (
                    None
                    if hiring_outcome is None
                    else {
                        "outcome": hiring_outcome.outcome,
                        "criteria_satisfied": hiring_outcome.criteria_satisfied,
                        "reason": hiring_outcome.reason,
                        "decided_by_user_id": hiring_outcome.decided_by_user_id,
                        "decided_at": hiring_outcome.decided_at.isoformat(),
                    }
                ),
            },
            "interview_summary": {
                "mode": interview.mode,
                "completion_status": persisted_state.get("status", "unknown"),
                "started_at": (
                    None if first_started is None else first_started.isoformat()
                ),
                "completed_at": (
                    None if last_completed is None else last_completed.isoformat()
                ),
                "duration_seconds": duration_seconds,
                "transcript_status": (
                    "available"
                    if any(turn.candidate_answer for turn in turns)
                    and interview.mode == "voice"
                    else "missing"
                    if interview.mode == "voice"
                    else "not_applicable"
                ),
                "turns": question_answers,
            },
            "completion_status": persisted_state.get("status", "unknown"),
            "is_final": is_final,
            "evaluation_status": evaluation_status,
            "summary": summary,
            "overall_score": None,
            "score_status": "not_calculated_no_approved_aggregation_policy",
            "competencies": competency_reports,
            "criterion_assessments": criterion_rows,
            "supporting_evidence": [
                {
                    "competency": item.competency,
                    "quote": item.evidence_text,
                    "type": item.evidence_type,
                    "strength": item.strength,
                    "specificity": item.specificity,
                    "ownership": item.ownership,
                    "relevance": item.relevance,
                }
                for item in evidence
            ],
            "strengths": strengths,
            "gaps": gaps,
            "missing_evidence": missing_evidence,
            "confidence": round(sum(confidences) / len(confidences), 3)
            if confidences
            else None,
            "areas_requiring_further_assessment": _unique(areas_for_assessment),
            "ai_recommendation": recommendation,
            "failed_turn_count": failed_turns,
            "pending_turn_count": pending_turns,
            "limitations": _unique(limitations),
            "decision_disclaimer": (
                "This AI assessment supports, but does not replace, the recruiter's "
                "independent hiring decision."
            ),
            "generated_at": datetime.now(UTC).isoformat(),
        }
        snapshot_payload = {
            key: value for key, value in report.items() if key != "generated_at"
        }
        report["snapshot_id"] = hashlib.sha256(
            json.dumps(
                snapshot_payload,
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        report["snapshot_policy"] = "immutable_export_snapshot"
        return report

    def export_report(
        self,
        candidate_id: str,
        interview_id: str,
        state: dict[str, Any],
        organization_id: str,
        format: str = "json",
    ) -> str:
        if format not in {"json", "txt"}:
            raise ValueError("Report format must be 'json' or 'txt'")
        report = self.build_report(
            candidate_id,
            interview_id,
            state,
            organization_id=organization_id,
        )
        return self.write_report(report, format)

    def write_report(self, report: dict[str, Any], format: str = "json") -> str:
        if format not in {"json", "txt"}:
            raise ValueError("Report format must be 'json' or 'txt'")
        organization_id = self._export_organization(report)
        output_dir = self.output_dir
        if organization_id is not None:
            output_dir = report_export_directory(
                output_dir, organization_id, str(report["interview_id"])
            )
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"report_{uuid4()}.{format}"
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=output_dir,
                prefix=".report-",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                content = (
                    json.dumps(report, indent=2)
                    if format == "json"
                    else _format_text_report(report)
                )
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
            if organization_id is not None:
                # Re-check just before publishing: an erasure that committed
                # while this export was being written must win.
                self._export_organization(report)
            os.replace(temporary_path, output_path)
        except (OSError, ReportExportUnavailable):
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise
        return str(output_path)

    def _export_organization(self, report: dict[str, Any]) -> str | None:
        """Owning organization of the persisted interview the report describes.

        Returns ``None`` for a report that is not tied to a persisted interview
        (it is then written to the flat legacy location). Raises
        :class:`ReportExportUnavailable` when the candidate's data was erased.
        """
        interview_id = report.get("interview_id")
        if not isinstance(interview_id, str) or not interview_id:
            return None
        with self._session_factory() as session:
            interview = session.get(InterviewRecord, interview_id)
            if interview is None:
                return None
            if report.get("candidate_id") not in (None, interview.candidate_id):
                raise LookupError("Persisted interview not found")
            try:
                persisted_state = json.loads(interview.state_json)
            except (TypeError, ValueError):
                persisted_state = {}
            _refuse_erased(persisted_state)
            return interview.organization_id


def delete_candidate_report_exports(
    organization_id: str,
    candidate_id: str,
    interview_ids: Iterable[str],
    root: Path | None = None,
) -> tuple[int, int]:
    """Delete every report export of the given interviews.

    ``interview_ids`` must already be scoped to ``organization_id`` and
    ``candidate_id`` by the caller (read from the database). Returns
    ``(exports still present, exports found before deletion)``. Missing files
    count as already deleted. Symbolic links are never followed: a link is
    removed itself, never its target. Logs carry counts and exception types only.
    """
    root = root if root is not None else report_export_root()
    wanted = {str(item) for item in interview_ids if item}
    if not wanted:
        return 0, 0
    pending = 0
    found = 0
    for interview_id in sorted(wanted):
        directory = report_export_directory(root, organization_id, interview_id)
        still, seen = _delete_scoped_exports(root, directory)
        pending += still
        found += seen
    still, seen = _delete_legacy_exports(root, wanted, candidate_id)
    pending += still
    found += seen
    if pending:
        logger.warning(
            "Report export deletion incomplete",
            extra={"pending_export_count": pending},
        )
    return pending, found


def _remove_export_file(path: Path) -> None:
    # ``os.unlink`` removes a symbolic link itself and never its target.
    os.unlink(path)


def _remove_and_verify(path: Path) -> bool:
    """Remove one export; return True when it is still present afterwards."""
    try:
        _remove_export_file(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning(
            "Report export file deletion failed; erasure remains pending",
            extra={"failure_type": type(exc).__name__},
        )
    return os.path.lexists(path)


def _delete_scoped_exports(root: Path, directory: Path) -> tuple[int, int]:
    if not os.path.lexists(directory):
        return 0, 0
    chain = (root / REPORT_EXPORT_SUBDIR, directory.parent, directory)
    if any(path.is_symlink() for path in chain) or not directory.is_dir():
        # Never traverse a link out of export storage; report it as pending.
        logger.warning(
            "Report export directory is not a plain directory; erasure remains pending",
            extra={"failure_type": "unexpected_export_directory"},
        )
        return 1, 1
    try:
        entries = list(os.scandir(directory))
    except OSError as exc:
        logger.warning(
            "Report export directory could not be listed; erasure remains pending",
            extra={"failure_type": type(exc).__name__},
        )
        return 1, 1
    pending = 0
    found = 0
    for entry in entries:
        found += 1
        if entry.is_dir(follow_symlinks=False):
            pending += 1
            continue
        if _remove_and_verify(Path(entry.path)):
            pending += 1
    if pending == 0:
        try:
            directory.rmdir()
        except OSError:
            pass
    return pending, found


def _delete_legacy_exports(
    root: Path, interview_ids: set[str], candidate_id: str
) -> tuple[int, int]:
    if root.is_symlink() or not root.is_dir():
        return 0, 0
    try:
        entries = list(os.scandir(root))
    except OSError as exc:
        logger.warning(
            "Report export storage could not be listed; erasure remains pending",
            extra={"failure_type": type(exc).__name__},
        )
        return 1, 1
    pending = 0
    found = 0
    for entry in entries:
        if not _LEGACY_REPORT_NAME.fullmatch(entry.name):
            continue
        # Only plain files directly inside STORAGE_PATH; links are never followed.
        if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        header = _read_header(Path(entry.path))
        if header is None:
            # Unreadable: ownership unknown, so erasure cannot claim completion.
            found += 1
            pending += 1
            continue
        if not _legacy_header_matches(header, interview_ids, candidate_id):
            continue
        found += 1
        if _remove_and_verify(Path(entry.path)):
            pending += 1
    return pending, found


def _read_header(path: Path) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logger.warning(
            "Legacy report export could not be inspected",
            extra={"failure_type": type(exc).__name__},
        )
        return None
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read(_LEGACY_HEADER_BYTES).decode("utf-8", errors="replace")


def _legacy_header_matches(
    header: str, interview_ids: set[str], candidate_id: str
) -> bool:
    interview = _JSON_INTERVIEW_ID.search(header)
    if interview is not None:
        candidate = _JSON_CANDIDATE_ID.search(header)
        if candidate is not None and candidate.group(1) != candidate_id:
            return False
        return interview.group(1) in interview_ids
    text_interview = _TEXT_INTERVIEW_ID.match(header)
    return text_interview is not None and text_interview.group(1) in interview_ids


def _new_competency_summary() -> dict[str, Any]:
    return {
        "confidence_values": [],
        "strengths": [],
        "gaps": [],
        "evidence": [],
    }


def _competency_summary(assessments, evidence):
    competency_reports: dict[str, dict[str, Any]] = {}
    for assessment in assessments:
        competency = competency_reports.setdefault(
            assessment.competency, _new_competency_summary()
        )
        competency["confidence_values"].append(assessment.confidence)
        competency["strengths"].extend(json.loads(assessment.strengths_json))
        competency["gaps"].extend(json.loads(assessment.gaps_json))

    for item in evidence:
        competency = competency_reports.setdefault(
            item.competency, _new_competency_summary()
        )
        competency["evidence"].append(
            {
                "quote": item.evidence_text,
                "type": item.evidence_type,
                "strength": item.strength,
                "specificity": item.specificity,
                "ownership": item.ownership,
                "relevance": item.relevance,
                "evaluator": item.evaluator_type,
            }
        )

    confidences = [
        value
        for item in competency_reports.values()
        for value in item["confidence_values"]
    ]
    strengths = _unique(
        value for item in competency_reports.values() for value in item["strengths"]
    )
    gaps = _unique(value for item in competency_reports.values() for value in item["gaps"])
    for values in competency_reports.values():
        confidence_values = values.pop("confidence_values")
        values["score"] = None
        values["confidence"] = (
            round(sum(confidence_values) / len(confidence_values), 3)
            if confidence_values
            else None
        )
    return competency_reports, confidences, strengths, gaps


def _evaluation_summary(
    interview_status: str,
    turns: list[InterviewTurnRecord],
    assessments: list[InterviewAssessmentRecord],
    criterion_assessments: list[InterviewCriterionAssessmentRecord],
) -> tuple[int, int, str, bool]:
    failed_turns = sum(turn.status == "failed_retryable" for turn in turns)
    pending_turns = sum(turn.status != "completed" for turn in turns)
    turn_ids = {turn.id for turn in turns}
    assessed_turn_ids = {
        item.turn_id
        for item in (*assessments, *criterion_assessments)
        if item.turn_id in turn_ids
    }
    completed_turn_ids = {turn.id for turn in turns if turn.status == "completed"}
    evaluation_status = (
        "unavailable"
        if failed_turns and not assessed_turn_ids
        else "partial"
        if pending_turns or completed_turn_ids - assessed_turn_ids
        else "complete"
        if assessed_turn_ids
        else "not_started"
    )
    is_final = (
        interview_status == "completed"
        and bool(turns)
        and pending_turns == 0
        and evaluation_status == "complete"
    )
    return failed_turns, pending_turns, evaluation_status, is_final


def _report_limitations(
    interview: InterviewRecord,
    application: RecruitmentApplicationRecord | None,
    cv_document: CandidateCVDocumentRecord | None,
    screening: dict[str, Any],
    assessments: list[InterviewAssessmentRecord],
    criterion_assessments: list[InterviewCriterionAssessmentRecord],
    turns: list[InterviewTurnRecord],
    evaluation_status: str,
    hiring_outcome: RecruitmentCampaignHiringOutcomeRecord | None,
) -> list[str]:
    limitations = []
    if application is None and interview.application_id is not None:
        limitations.append("The linked application record is unavailable.")
    if cv_document is None or cv_document.parsed_output_json is None:
        limitations.append("Parsed CV information is unavailable.")
    if screening["status"] in {"unavailable", "stale"}:
        limitations.append(f"Screening is {screening['status']}.")
    if not criterion_assessments and not assessments:
        limitations.append("No persisted interview evaluation is available.")
    if any(turn.candidate_answer is None for turn in turns):
        limitations.append("One or more interview answers or transcripts are missing.")
    if any(turn.status != "completed" for turn in turns):
        limitations.append("The interview contains incomplete or failed turns.")
    if evaluation_status != "complete":
        limitations.append(f"Interview evaluation is {evaluation_status}.")
    if hiring_outcome is None and application is not None:
        limitations.append("No final hiring outcome has been recorded.")
    return _unique(limitations)


def _turn_report(
    turn: InterviewTurnRecord,
    question_by_id: dict[str, Any],
    question_by_turn_id: dict[str, Any],
) -> dict[str, Any]:
    question = question_by_id.get(turn.question_id) or question_by_turn_id.get(
        turn.turn_id
    )
    segments = (
        []
        if not turn.transcript_segments_json
        else json.loads(turn.transcript_segments_json)
    )
    return {
        "turn_id": turn.turn_id,
        "sequence_number": turn.sequence_number,
        "status": turn.status,
        "question_id": None if question is None else question.id,
        "question": None if question is None else question.question_text,
        "answer": turn.candidate_answer,
        "transcript_status": (
            "available"
            if turn.candidate_answer and segments
            else "available_without_timing"
            if turn.candidate_answer
            else "missing"
        ),
        "transcript_segments": segments,
        "started_at": None if turn.started_at is None else turn.started_at.isoformat(),
        "completed_at": (
            None if turn.completed_at is None else turn.completed_at.isoformat()
        ),
    }


def _criterion_report(
    item: InterviewCriterionAssessmentRecord,
    turn_by_id: dict[str, InterviewTurnRecord],
    question_by_id: dict[str, Any],
    question_by_turn_id: dict[str, Any],
) -> dict[str, Any]:
    turn = turn_by_id.get(item.turn_id)
    question = question_by_id.get(item.question_id)
    if question is None and turn is not None:
        question = question_by_turn_id.get(turn.turn_id)
    valid_evidence = []
    untraceable_evidence = False
    for evidence in json.loads(item.evidence_json):
        if not isinstance(evidence, dict):
            untraceable_evidence = True
            continue
        quote = evidence.get("text") or evidence.get("quote")
        if (
            turn is None
            or not isinstance(quote, str)
            or not quote
            or not turn.candidate_answer
            or quote not in turn.candidate_answer
        ):
            untraceable_evidence = True
            continue
        valid_evidence.append(
            {
                **evidence,
                "source": {
                    "turn_id": turn.turn_id,
                    "question_id": None if question is None else question.id,
                },
                "traceability_status": "verified",
            }
        )
    limitations = json.loads(item.limitations_json)
    if untraceable_evidence:
        limitations = _unique(
            [*limitations, "Some stored evidence could not be verified against its answer."]
        )
    return {
        "assessment_id": item.id,
        "turn_id": None if turn is None else turn.turn_id,
        "question_id": None if question is None else question.id,
        "criterion_id": item.criterion_id,
        "criterion_name": item.criterion_name,
        "assessment_status": item.assessment_status,
        "evidence": valid_evidence,
        "explanation": item.explanation,
        "evidence_verification_status": item.evidence_verification_status,
        "evidence_traceability_status": (
            "partial" if untraceable_evidence else "verified"
        ),
        "limitations": limitations,
        "confidence": item.confidence,
        "evaluator": {
            "type": item.evaluator_type,
            "version": item.evaluator_version,
        },
        "recruiter_override": (
            None
            if item.reviewed_status is None
            else {
                "status": item.reviewed_status,
                "reason": item.review_reason,
                "reviewed_by_user_id": item.reviewed_by_user_id,
                "reviewed_at": (
                    None if item.reviewed_at is None else item.reviewed_at.isoformat()
                ),
            }
        ),
    }


def _parsed_cv_summary(document: CandidateCVDocumentRecord | None) -> dict[str, Any]:
    if document is None:
        return {"status": "unavailable"}
    if document.parsed_output_json is None:
        return {
            "status": document.parse_status,
            "parser_version": document.parser_version,
            "parsed_at": None if document.parsed_at is None else document.parsed_at.isoformat(),
            "parse_error_code": document.parse_error_code,
        }
    parsed = json.loads(document.parsed_output_json)
    return {
        "status": "parsed",
        "parser_version": document.parser_version,
        "parsed_at": None if document.parsed_at is None else document.parsed_at.isoformat(),
        "information": {
            key: parsed.get(key)
            for key in (
                "education",
                "work_experience",
                "skills",
                "projects",
                "certifications",
                "languages",
                "validation_warnings",
                "employment_history",
                "skills_and_technologies",
                "education_and_qualifications",
                "project_experience",
            )
            if key in parsed
        },
    }


def _screening_report(
    application: RecruitmentApplicationRecord | None,
    document: CandidateCVDocumentRecord | None,
    screening: CandidateScreeningRecord | None,
    assessments: list[CandidateCriterionAssessmentRecord],
    campaign: RecruitmentCampaignRecord | None,
) -> dict[str, Any]:
    if screening is None:
        return {
            "status": "unavailable",
            "application_status": None if application is None else application.status,
            "review_status": None if application is None else application.review_status,
            "assessments": [],
            "overall_score": None,
        }

    snapshot = json.loads(screening.rubric_snapshot_json)
    rubric = snapshot.get("criteria", []) if isinstance(snapshot, dict) else snapshot
    metadata_rows = (
        snapshot.get("assessment_metadata", [])
        if isinstance(snapshot, dict)
        else []
    )
    metadata_by_id = {
        row["criterion_id"]: row
        for row in metadata_rows
        if isinstance(row, dict) and isinstance(row.get("criterion_id"), str)
    }
    stale = True
    if (
        isinstance(snapshot, dict)
        and document is not None
        and document.extracted_text is not None
        and document.parsed_output_json is not None
        and campaign is not None
    ):
        try:
            from services.candidate_screening import screening_input_fingerprint

            stale = screening_input_fingerprint(
                json.loads(campaign.competency_rubric_json or "[]"),
                document.extracted_text,
                json.loads(document.parsed_output_json),
                cv_document_id=document.id,
                cv_document_version=document.document_version,
                cv_sha256=document.sha256,
            ) != snapshot.get("input_fingerprint")
        except (TypeError, ValueError):
            stale = True

    return {
        "status": "stale" if stale else "assessed",
        "rubric_version": screening.rubric_version,
        "rubric_snapshot": rubric,
        "result_source": screening.result_source,
        "assessed_at": screening.assessed_at.isoformat(),
        "application_status": None if application is None else application.status,
        "review_status": None if application is None else application.review_status,
        "review_required": screening.review_required,
        "recommendation": "human_review_required",
        "overall_score": None,
        "score_status": "not_scored_insufficient_verified_evidence",
        "assessments": [
            {
                "criterion_id": item.criterion_id,
                "criterion_title": item.criterion_title,
                "category": metadata_by_id.get(item.criterion_id, {}).get(
                    "category", "skill"
                ),
                "requirement_type": metadata_by_id.get(item.criterion_id, {}).get(
                    "requirement_type", "required"
                ),
                "importance": metadata_by_id.get(item.criterion_id, {}).get(
                    "importance"
                ),
                "confidence": metadata_by_id.get(item.criterion_id, {}).get(
                    "confidence"
                ),
                "assessment_status": metadata_by_id.get(item.criterion_id, {}).get(
                    "assessment_status", "insufficient_evidence"
                ),
                "score": item.score,
                "evidence": json.loads(item.evidence_json),
                "explanation": item.explanation,
                "uncertainty": item.uncertainty,
                "review": {
                    "status": item.review_status,
                    "note": item.review_note,
                    "reviewed_by_user_id": item.reviewed_by_user_id,
                    "reviewed_at": (
                        None if item.reviewed_at is None else item.reviewed_at.isoformat()
                    ),
                },
            }
            for item in assessments
        ],
    }


def _unique(values: Any) -> list[str]:
    return list(dict.fromkeys(str(value) for value in values if value))


def _latest_iso(values: Any) -> str | None:
    timestamps = [value for value in values if value is not None]
    return None if not timestamps else max(timestamps).isoformat()


def _format_text_report(report: dict[str, Any]) -> str:
    score = report["overall_score"]
    score_text = (
        str(score)
        if score is not None
        else "not calculated (no approved aggregation policy)"
    )
    lines = [
        f"Interview: {report['interview_id']}",
        f"Position: {report['position']}",
        f"Status: {report['completion_status']} ({report['evaluation_status']})",
        f"Snapshot: {report.get('snapshot_id', 'unavailable')}",
        f"Overall score: {score_text}",
        f"Confidence: {report['confidence']}",
        "",
        "Summary:",
        report["summary"],
        "",
        "Interview answers:",
        *[
            (
                f"- Turn {turn['sequence_number']} ({turn['status']}): "
                f"{turn['question'] or 'Question unavailable'}"
                f"\n  Answer: {turn['answer'] or 'Answer unavailable'}"
            )
            for turn in report.get("interview_summary", {}).get("turns", [])
        ],
        "",
        "Screening:",
        *[
            (
                f"- {item['criterion_title']}: {item['assessment_status']} "
                f"(review: {item['review']['status']})"
            )
            for item in report.get("candidate_overview", {})
            .get("screening", {})
            .get("assessments", [])
        ],
        "",
        "Final hiring outcome:",
        (
            report.get("candidate_overview", {})
            .get("final_hiring_outcome", {})
            .get("outcome", "not recorded")
            if report.get("candidate_overview", {}).get("final_hiring_outcome")
            else "not recorded"
        ),
        "",
        "Strengths:",
        *[f"- {item}" for item in report["strengths"]],
        "",
        "Gaps:",
        *[f"- {item}" for item in report["gaps"]],
        "",
        "Areas requiring further assessment:",
        *[f"- {item}" for item in report["areas_requiring_further_assessment"]],
        "",
        "Criterion assessments:",
        *[
            (
                f"- {item['criterion_name']}: {item['assessment_status']}"
                + (
                    f"; recruiter override: {item['recruiter_override']['status']}"
                    if item["recruiter_override"] is not None
                    else ""
                )
                + (
                    "\n  Evidence: "
                    + " | ".join(
                        str(evidence.get("text", ""))
                        for evidence in item["evidence"]
                    )
                    if item["evidence"]
                    else ""
                )
                + (
                    f"\n  Recruiter reason: {item['recruiter_override']['reason']}"
                    if item["recruiter_override"] is not None
                    else ""
                )
            )
            for item in report["criterion_assessments"]
        ],
        "",
        "AI recommendation:",
        report["ai_recommendation"]["text"] or "No persisted AI recommendation is available.",
        "",
        "Limitations:",
        *[f"- {item}" for item in report.get("limitations", [])],
        "",
        report["decision_disclaimer"],
    ]
    return "\n".join(lines)
