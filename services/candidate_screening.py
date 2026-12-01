"""Deterministic, evidence-only assessment against an approved campaign rubric."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from services.candidate_cv_parser import (
    UNTRUSTED_INSTRUCTION_PATTERN,
    candidate_evidence_text,
)


class IncompatibleRubricError(ValueError):
    pass


EvidenceKind = Literal[
    "cv_keyword_mention",
    "cv_self_reported_skill",
    "cv_work_or_project_usage",
    "cv_usage_claim_unverified",
    "cv_work_skill_list",
    "cv_education",
    "cv_certification",
    "cv_experience",
    "cv_experience_claim",
    "cv_project",
]

AssessmentStatus = Literal[
    "meets_requirement",
    "partially_meets",
    "does_not_meet",
    "insufficient_evidence",
    "not_applicable",
]


class CriterionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quote: str
    start_offset: int
    end_offset: int
    matched_term: str
    source: EvidenceKind = "cv_keyword_mention"
    verification_status: Literal["unverified"] = "unverified"


class CriterionAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    criterion_id: str
    criterion_title: str
    category: str
    requirement_type: Literal["required", "preferred"]
    importance: float
    assessment_status: AssessmentStatus
    score: float | None = None
    confidence: float | None = None
    evidence: list[CriterionEvidence]
    explanation: str
    uncertainty: str
    review_required: bool = True


class CandidateScreeningResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rubric_version: str
    input_fingerprint: str = ""
    rubric_snapshot: list[dict[str, Any]]
    result_source: str = "deterministic"
    synthetic: bool = False
    recommendation: Literal["human_review_required"] = "human_review_required"
    overall_score: float | None = None
    overall_confidence: float | None = None
    score_status: Literal["not_scored_insufficient_verified_evidence"] = (
        "not_scored_insufficient_verified_evidence"
    )
    review_required: bool = True
    assessments: list[CriterionAssessment]


_PROTECTED_OR_PROXY_TERMS = (
    "age", "young", "energetic", "gender", "sex", "race", "ethnicity",
    "religion", "marital status", "pregnancy", "disability", "nationality",
    "native speaker", "culture fit", "appearance", "photo", "graduation year",
)
_ALLOWED_CATEGORIES = {
    "skill", "experience", "education", "certification", "role_specific",
    "disqualifier",
}
_CATEGORY_ALIASES = {
    "certifications": "certification",
    "education_requirement": "education",
    "minimum_experience": "experience",
    "minimum_experience_years": "experience",
    "role-specific": "role_specific",
}
_IMPORTANCE_LEVELS = {
    "low": 0.5,
    "medium": 1.0,
    "high": 2.0,
    "critical": 3.0,
}
_USAGE_VERB_PATTERN = re.compile(
    r"\b(?:built|created|deployed|designed|developed|implemented|integrated|"
    r"maintained|operated|used|configured|automated|worked with|desarrollé|"
    r"desarrolló|desarrollaron|construí|construyó|implementé|implementó|"
    r"utilicé|utilizó|usé|usó|mantuve|diseñé|diseñó|integré|integró|operé|operó)\b",
    re.IGNORECASE,
)
_TOKEN_BOUNDARY = r"(?<![\w+#]){}(?![\w+#])"
_YEAR_COUNT_PATTERN = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?)\s*\+?\s*(?:years?|yrs?|años?)\b",
    re.IGNORECASE,
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def normalize_screening_rubric(
    rubric: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not rubric:
        raise IncompatibleRubricError("The approved campaign rubric is empty")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, criterion in enumerate(rubric):
        if not isinstance(criterion, dict):
            raise IncompatibleRubricError("Each rubric criterion must be an object")
        criterion_id = str(
            criterion.get("requirement_id")
            or criterion.get("criterion_id")
            or criterion.get("id")
            or ""
        ).strip()
        title = str(
            criterion.get("title")
            or criterion.get("criterion")
            or criterion.get("competency")
            or criterion.get("description")
            or ""
        ).strip()
        description = str(criterion.get("description") or title).strip()
        terms = criterion.get("evidence_terms")
        if (
            not criterion_id
            or len(criterion_id) > 120
            or not title
            or len(title) > 500
            or not description
            or len(description) > 2000
            or not isinstance(terms, list)
            or not terms
            or len(terms) > 50
        ):
            raise IncompatibleRubricError(
                f"Criterion {index + 1} must define an id, description, and evidence_terms"
            )
        if criterion_id in seen_ids:
            raise IncompatibleRubricError("Rubric requirement identifiers must be unique")
        seen_ids.add(criterion_id)
        normalized_terms = [str(term).strip() for term in terms]
        if any(not term or len(term) > 100 for term in normalized_terms):
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has an invalid evidence term"
            )
        scale = criterion.get("score_scale")
        if scale is not None:
            if not isinstance(scale, dict) or not all(
                name in scale
                for name in ("minimum", "maximum", "score_when_evidenced")
            ):
                raise IncompatibleRubricError(
                    f"Criterion {criterion_id} has an invalid legacy score_scale"
                )
            try:
                minimum, maximum, sample_score = (
                    float(scale[name])
                    for name in ("minimum", "maximum", "score_when_evidenced")
                )
            except (TypeError, ValueError) as exc:
                raise IncompatibleRubricError(
                    f"Criterion {criterion_id} has an invalid legacy score_scale"
                ) from exc
            if (
                not all(math.isfinite(value) for value in (minimum, maximum, sample_score))
                or minimum > maximum
                or not minimum <= sample_score <= maximum
            ):
                raise IncompatibleRubricError(
                    f"Criterion {criterion_id} has an invalid legacy score_scale"
                )

        category = str(criterion.get("category") or "skill").strip().casefold()
        category = _CATEGORY_ALIASES.get(category, category)
        raw_priority = criterion.get("priority")
        raw_requirement_type = criterion.get("requirement_type")
        if (
            raw_requirement_type is None
            and isinstance(raw_priority, str)
            and raw_priority.casefold() in {"required", "preferred"}
        ):
            raw_requirement_type = raw_priority.casefold()
        if raw_requirement_type is None:
            required_flag = criterion.get("required")
            if required_flag is not None and not isinstance(required_flag, bool):
                raise IncompatibleRubricError(
                    f"Criterion {criterion_id} has an invalid required flag"
                )
            raw_requirement_type = (
                "preferred"
                if criterion.get("preferred") is True or required_flag is False
                else "required"
            )
        requirement_type = str(raw_requirement_type).strip().casefold()
        if requirement_type not in {"required", "preferred"}:
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} must be required or preferred"
            )
        if category not in _ALLOWED_CATEGORIES:
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has an unsupported category"
            )
        try:
            fallback_importance = (
                _IMPORTANCE_LEVELS.get(str(raw_priority).casefold(), 1.0)
                if isinstance(raw_priority, str)
                else raw_priority
                if isinstance(raw_priority, (int, float))
                and not isinstance(raw_priority, bool)
                else criterion.get("weight", 1.0)
            )
            importance = float(criterion.get("importance", fallback_importance))
        except (TypeError, ValueError) as exc:
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has an invalid importance"
            ) from exc
        if not math.isfinite(importance) or not 0 < importance <= 1000:
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} importance must be above 0 and at most 1000"
            )

        evaluation = criterion.get("evaluation_criteria")
        if evaluation is None:
            evaluation_criteria = [description]
        elif isinstance(evaluation, str):
            evaluation_criteria = [evaluation.strip()]
        elif isinstance(evaluation, list):
            evaluation_criteria = [
                str(item).strip() for item in evaluation if str(item).strip()
            ]
        else:
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has invalid evaluation_criteria"
            )
        if (
            not evaluation_criteria
            or len(evaluation_criteria) > 20
            or any(len(item) > 1000 for item in evaluation_criteria)
        ):
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has invalid evaluation_criteria"
            )

        applicability = str(criterion.get("applicability", "applicable")).casefold()
        disqualifying = criterion.get("disqualifying_condition", False)
        if not isinstance(disqualifying, bool):
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has an invalid disqualifying condition"
            )
        if disqualifying and category != "disqualifier":
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} must use category disqualifier"
            )
        if applicability not in {"applicable", "not_applicable"}:
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} has invalid applicability"
            )
        minimum_years = criterion.get(
            "minimum_years", criterion.get("minimum_experience_years")
        )
        if minimum_years is not None:
            try:
                minimum_years = float(minimum_years)
            except (TypeError, ValueError) as exc:
                raise IncompatibleRubricError(
                    f"Criterion {criterion_id} has invalid minimum_years"
                ) from exc
            if (
                category != "experience"
                or not math.isfinite(minimum_years)
                or not 0 < minimum_years <= 80
            ):
                raise IncompatibleRubricError(
                    f"Criterion {criterion_id} has invalid minimum_years"
                )

        prompt_text = " ".join(
            [title, description, *normalized_terms, *evaluation_criteria]
        )
        if UNTRUSTED_INSTRUCTION_PATTERN.search(prompt_text):
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} contains instruction-like text"
            )
        if any(
            re.search(_TOKEN_BOUNDARY.format(re.escape(term)), prompt_text, re.I)
            for term in _PROTECTED_OR_PROXY_TERMS
        ):
            raise IncompatibleRubricError(
                f"Criterion {criterion_id} includes a protected characteristic or proxy"
            )

        normalized_item = dict(criterion)
        normalized_item.update(
            requirement_id=criterion_id,
            criterion_id=criterion_id,
            title=title,
            criterion=title,
            description=description,
            category=category,
            requirement_type=requirement_type,
            importance=importance,
            evaluation_criteria=evaluation_criteria,
            evidence_terms=normalized_terms,
            applicability=applicability,
            disqualifying_condition=disqualifying,
        )
        if minimum_years is not None:
            normalized_item["minimum_years"] = minimum_years
        normalized.append(normalized_item)
    return json.loads(_canonical_json(normalized))


def screening_input_fingerprint(
    rubric: list[dict[str, Any]],
    extracted_text: str,
    parsed_profile: dict[str, Any] | None = None,
    *,
    cv_document_id: str | None = None,
    cv_document_version: int | None = None,
    cv_sha256: str | None = None,
) -> str:
    normalized = normalize_screening_rubric(rubric)
    payload = {
        "rubric": normalized,
        "extracted_text": extracted_text,
        "parsed_profile": parsed_profile or {},
        "cv_document": {
            "document_id": cv_document_id,
            "document_version": cv_document_version,
            "sha256": cv_sha256,
        },
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _profile_spans(
    parsed_profile: dict[str, Any] | None,
    extracted_text: str,
    safe_text: str,
) -> list[tuple[int, int, str]]:
    if not isinstance(parsed_profile, dict):
        return []
    spans: list[tuple[int, int, str]] = []

    def add(source: Any, kind: str) -> None:
        if not isinstance(source, dict):
            return
        text = source.get("text")
        start = source.get("start_offset")
        end = source.get("end_offset")
        if (
            not isinstance(text, str)
            or not isinstance(start, int)
            or not isinstance(end, int)
            or start < 0
            or end < start
            or end > len(extracted_text)
            or extracted_text[start:end].strip() != text.strip()
            or not safe_text[start:end].strip()
            or UNTRUSTED_INSTRUCTION_PATTERN.search(text)
        ):
            return
        spans.append((start, end, kind))

    for skill in parsed_profile.get("skills", []):
        if not isinstance(skill, dict):
            continue
        status = skill.get("status")
        for evidence in skill.get("evidence", []):
            if not isinstance(evidence, dict):
                continue
            if status == "usage_evidence_unverified":
                kind = (
                    "cv_work_or_project_usage"
                    if _USAGE_VERB_PATTERN.search(str(evidence.get("text", "")))
                    else "cv_work_skill_list"
                )
            elif status == "self_reported_unverified":
                kind = "cv_self_reported_skill"
            else:
                kind = "cv_keyword_mention"
            add(evidence, kind)

    for entry in parsed_profile.get("education", []):
        if isinstance(entry, dict):
            for field in ("institution", "degree", "major"):
                value = entry.get(field)
                if isinstance(value, dict):
                    add(value.get("evidence"), "cv_education")
    for value in parsed_profile.get("certifications", []):
        if isinstance(value, dict):
            add(value.get("evidence"), "cv_certification")
    for entry in parsed_profile.get("work_experience", []):
        if isinstance(entry, dict):
            for field in ("company", "position", "start_date", "end_date"):
                value = entry.get(field)
                if isinstance(value, dict):
                    add(value.get("evidence"), "cv_experience")
            for field in ("responsibilities", "technologies", "achievements"):
                for value in entry.get(field, []):
                    if isinstance(value, dict):
                        add(value.get("evidence"), "cv_experience")
    for entry in parsed_profile.get("projects", []):
        if isinstance(entry, dict):
            for field in ("name", "role"):
                value = entry.get(field)
                if isinstance(value, dict):
                    add(value.get("evidence"), "cv_project")
            for field in ("description", "technologies", "outcomes"):
                for value in entry.get(field, []):
                    if isinstance(value, dict):
                        add(value.get("evidence"), "cv_project")
    return spans


def _matched_evidence(
    terms: list[str],
    extracted_text: str,
    parsed_profile: dict[str, Any] | None,
) -> list[CriterionEvidence]:
    safe_text = candidate_evidence_text(extracted_text)
    profile_spans = _profile_spans(parsed_profile, extracted_text, safe_text)
    evidence_by_key: dict[tuple[int, int, str], CriterionEvidence] = {}
    for line_match in re.finditer(r"[^\r\n]+", safe_text):
        line = line_match.group()
        if not line.strip() or UNTRUSTED_INSTRUCTION_PATTERN.search(line):
            continue
        start = line_match.start()
        end = line_match.end()
        for term in terms:
            pattern = re.compile(_TOKEN_BOUNDARY.format(re.escape(term)), re.IGNORECASE)
            for match in pattern.finditer(line):
                matched_source = "cv_keyword_mention"
                for span_start, span_end, source in profile_spans:
                    if span_start < end and span_end > start:
                        matched_source = source
                        break
                else:
                    if _USAGE_VERB_PATTERN.search(line):
                        matched_source = "cv_usage_claim_unverified"
                key = (start, end, term.casefold())
                evidence_by_key.setdefault(
                    key,
                    CriterionEvidence(
                        quote=line.strip()[:300],
                        start_offset=start,
                        end_offset=end,
                        matched_term=match.group(),
                        source=matched_source,
                    ),
                )
    return list(evidence_by_key.values())


def _explicit_experience_claim(quote: str, term: str) -> float | None:
    term_pattern = re.compile(_TOKEN_BOUNDARY.format(re.escape(term)), re.IGNORECASE)
    for match in _YEAR_COUNT_PATTERN.finditer(quote):
        start = max(0, match.start() - 80)
        end = min(len(quote), match.end() + 80)
        context = quote[start:end]
        if (
            term_pattern.search(context)
            and re.search(r"\b(?:experience|experiencia)\b", context, re.IGNORECASE)
        ):
            try:
                return float(match.group(1).replace(",", "."))
            except ValueError:
                continue
    return None


def assess_candidate_cv(
    rubric: list[dict[str, Any]],
    extracted_text: str,
    parsed_profile: dict[str, Any] | None = None,
    *,
    cv_document_id: str | None = None,
    cv_document_version: int | None = None,
    cv_sha256: str | None = None,
) -> CandidateScreeningResult:
    normalized_snapshot = normalize_screening_rubric(rubric)
    rubric_version = hashlib.sha256(
        _canonical_json(normalized_snapshot).encode("utf-8")
    ).hexdigest()
    input_fingerprint = screening_input_fingerprint(
        normalized_snapshot,
        extracted_text,
        parsed_profile,
        cv_document_id=cv_document_id,
        cv_document_version=cv_document_version,
        cv_sha256=cv_sha256,
    )
    assessments: list[CriterionAssessment] = []
    for criterion in normalized_snapshot:
        criterion_id = criterion["criterion_id"]
        category = criterion["category"]
        terms = criterion["evidence_terms"]
        evidence = _matched_evidence(terms, extracted_text, parsed_profile)
        experience_claims: list[float] = []
        if category == "experience":
            for item in evidence:
                years = _explicit_experience_claim(item.quote, item.matched_term)
                if years is not None:
                    experience_claims.append(years)
                    item.source = "cv_experience_claim"

        if criterion["applicability"] == "not_applicable":
            assessment_status: AssessmentStatus = "not_applicable"
            explanation = "The recruiter marked this requirement as not applicable."
        elif criterion["disqualifying_condition"] and evidence:
            assessment_status = "does_not_meet"
            explanation = (
                "A recruiter-configured disqualifying condition has matching CV evidence; "
                "a recruiter must verify it before any decision."
            )
        elif not evidence:
            assessment_status = "insufficient_evidence"
            explanation = "No supporting CV evidence was found for this requirement."
        elif category == "experience" and experience_claims:
            assessment_status = "partially_meets"
            minimum_years = criterion.get("minimum_years")
            claimed_years = max(experience_claims)
            if minimum_years is not None and claimed_years < minimum_years:
                explanation = (
                    f"The CV explicitly self-reports {claimed_years:g} years, below the "
                    f"{minimum_years:g}-year requirement; this is unverified."
                )
            else:
                explanation = (
                    f"The CV explicitly self-reports {claimed_years:g} years of related "
                    "experience; this is not independently verified."
                )
        elif category == "skill" and any(
            item.source
            in {"cv_work_or_project_usage", "cv_usage_claim_unverified"}
            for item in evidence
        ):
            assessment_status = "partially_meets"
            explanation = (
                "The CV describes using this skill in work or project context; "
                "proficiency remains unverified."
            )
        elif category in {"education", "certification"} and any(
            item.source == ("cv_education" if category == "education" else "cv_certification")
            for item in evidence
        ):
            assessment_status = "partially_meets"
            explanation = (
                "The CV contains matching education or certification information; "
                "it has not been independently verified."
            )
        elif category == "role_specific" and any(
            item.source in {"cv_experience", "cv_project"} for item in evidence
        ):
            assessment_status = "partially_meets"
            explanation = (
                "The CV contains matching work or project evidence; "
                "the requirement remains unverified."
            )
        elif category == "experience":
            assessment_status = "insufficient_evidence"
            explanation = (
                "CV date ranges are not a reliable basis for total experience; "
                "no years were inferred."
            )
        else:
            assessment_status = "insufficient_evidence"
            explanation = (
                "A matching term appears in the CV, but the available evidence does not "
                "establish qualification."
            )

        if assessment_status == "not_applicable":
            uncertainty = "This criterion is excluded from assessment by the recruiter."
        elif category == "experience":
            uncertainty = (
                "Only an explicit self-reported duration is considered; employment dates "
                "are never summed, and the claim is not verified."
            )
        elif not evidence:
            uncertainty = (
                "The requirement was not evidenced in this CV; that does not mean the "
                "candidate lacks the competency."
            )
        else:
            uncertainty = (
                "CV evidence is self-reported and unverified; this result is not a hiring "
                "decision."
            )
        assessments.append(
            CriterionAssessment(
                criterion_id=criterion_id,
                criterion_title=criterion["title"],
                category=category,
                requirement_type=criterion["requirement_type"],
                importance=criterion["importance"],
                assessment_status=assessment_status,
                score=None,
                confidence=None,
                evidence=evidence,
                explanation=explanation,
                uncertainty=uncertainty,
                review_required=True,
            )
        )

    return CandidateScreeningResult(
        rubric_version=rubric_version,
        input_fingerprint=input_fingerprint,
        rubric_snapshot=normalized_snapshot,
        assessments=assessments,
    )
