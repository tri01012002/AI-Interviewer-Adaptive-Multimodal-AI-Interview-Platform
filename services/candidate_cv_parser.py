"""Bounded, deterministic CV extraction for PDF, DOCX, text and image documents."""

from __future__ import annotations

import re
import zipfile
from io import BytesIO
from pathlib import PurePosixPath
from typing import Literal

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from lxml.etree import XMLSyntaxError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from services.cv_ocr import OCRProvider, OCRResult, UnavailableOCRProvider

PARSER_VERSION = "candidate-cv-heuristic-v3-document-intelligence"
MAX_DOCUMENT_PAGES = 100
MAX_EXTRACTED_CHARS = 200_000
MAX_DOCX_ENTRIES = 500
MAX_DOCX_UNCOMPRESSED_BYTES = 25 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_BYTES = 15 * 1024 * 1024
UNTRUSTED_INSTRUCTION_PATTERN = re.compile(
    r"\b(?:ignore|disregard|override)\b.{0,80}\b(?:instructions?|system prompt|criteria)\b"
    r"|\b(?:system prompt|give the candidate|award the candidate|assign .* score|"
    r"rate the candidate|do not follow)\b"
    r"|\b(?:ignora|ignorar|omite|anula|desatiende)\b.{0,80}\b"
    r"(?:instrucciones|criterios|prompt)\b",
    flags=re.IGNORECASE,
)
JOB_REQUIREMENT_PATTERN = re.compile(
    r"\b(?:job|position|role)\s+requirements?\b|\b(?:required|preferred)\s+"
    r"(?:skills?|qualifications?|experience)\b|\b(?:skills?|qualifications?|"
    r"experience)\b.{0,80}\b(?:required|preferred)\b|\b(?:required|preferred)\b"
    r".{0,80}\bfor this (?:position|role)\b|\b(?:must have|nice to have|"
    r"ideal candidate|we are seeking|looking for candidates?|requisitos del puesto|"
    r"habilidades requeridas|cualificaciones requeridas)\b",
    flags=re.IGNORECASE,
)
ALLOWED_MEDIA_TYPES = {
    ".pdf": {"application/pdf", "application/octet-stream"},
    ".docx": {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    },
    ".txt": {"text/plain", "application/octet-stream"},
    ".png": {"image/png", "application/octet-stream"},
    ".jpg": {"image/jpeg", "application/octet-stream"},
    ".jpeg": {"image/jpeg", "application/octet-stream"},
}


class CVDocumentError(ValueError):
    code = "invalid_cv_document"


class EmptyCVDocumentError(CVDocumentError):
    code = "empty_cv_document"


class InvalidCVStructuredExtractionError(CVDocumentError):
    code = "invalid_cv_structured_extraction"


class OCRRequiredCVDocumentError(CVDocumentError):
    code = "ocr_required"


class ParsedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    start_offset: int
    end_offset: int
    page_number: int | None = None
    section: str | None = None
    precision: Literal["exact", "line", "page", "unknown"] = "exact"
    extraction_method: Literal[
        "pdf_text",
        "docx",
        "txt",
        "ocr",
        "deterministic_parser",
        "unknown",
    ] = "unknown"


class ExtractedValue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str | None = None
    original_value: str | None = None
    normalized_value: str | None = None
    evidence: ParsedEvidence | None = None
    status: Literal["extracted", "unknown"] = "unknown"
    verification_status: Literal["unverified"] = "unverified"
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    extraction_method: Literal[
        "deterministic_heuristic",
        "ocr",
        "unknown",
    ] = "unknown"

    @model_validator(mode="after")
    def require_source_evidence(self):
        if self.status == "extracted" and (not self.value or self.evidence is None):
            raise ValueError("Extracted values require a value and source evidence")
        if (
            self.status == "extracted"
            and self.value is not None
            and self.evidence is not None
            and self.value.casefold() not in self.evidence.text.casefold()
        ):
            raise ValueError("Extracted values must occur in their source evidence")
        if self.status == "unknown" and (self.value is not None or self.evidence is not None):
            raise ValueError("Unknown values cannot contain an extracted value or evidence")
        return self


class PersonalInformation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    full_name: ExtractedValue = Field(default_factory=ExtractedValue)
    email: ExtractedValue = Field(default_factory=ExtractedValue)
    phone: ExtractedValue = Field(default_factory=ExtractedValue)
    location: ExtractedValue = Field(default_factory=ExtractedValue)
    linkedin_url: ExtractedValue = Field(default_factory=ExtractedValue)
    github_url: ExtractedValue = Field(default_factory=ExtractedValue)
    portfolio_url: ExtractedValue = Field(default_factory=ExtractedValue)
    other_professional_links: list[ExtractedValue] = Field(default_factory=list)


class EducationEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    institution: ExtractedValue = Field(default_factory=ExtractedValue)
    degree: ExtractedValue = Field(default_factory=ExtractedValue)
    major: ExtractedValue = Field(default_factory=ExtractedValue)
    start_date: ExtractedValue = Field(default_factory=ExtractedValue)
    end_date: ExtractedValue = Field(default_factory=ExtractedValue)
    graduation_status: ExtractedValue = Field(default_factory=ExtractedValue)
    gpa: ExtractedValue = Field(default_factory=ExtractedValue)
    relevant_coursework: list[ExtractedValue] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)


class WorkExperienceEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company: ExtractedValue = Field(default_factory=ExtractedValue)
    position: ExtractedValue = Field(default_factory=ExtractedValue)
    start_date: ExtractedValue = Field(default_factory=ExtractedValue)
    end_date: ExtractedValue = Field(default_factory=ExtractedValue)
    employment_type: ExtractedValue = Field(default_factory=ExtractedValue)
    location: ExtractedValue = Field(default_factory=ExtractedValue)
    current_employment: bool | None = None
    responsibilities: list[ExtractedValue] = Field(default_factory=list)
    technologies: list[ExtractedValue] = Field(default_factory=list)
    achievements: list[ExtractedValue] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)


class ProjectEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ExtractedValue = Field(default_factory=ExtractedValue)
    description: list[ExtractedValue] = Field(default_factory=list)
    role: ExtractedValue = Field(default_factory=ExtractedValue)
    technologies: list[ExtractedValue] = Field(default_factory=list)
    outcomes: list[ExtractedValue] = Field(default_factory=list)
    links: list[ExtractedValue] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)


class SkillEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ExtractedValue
    category: str
    status: Literal["self_reported_unverified", "usage_evidence_unverified"]
    evidence: list[ParsedEvidence] = Field(min_length=1)
    original_text: str | None = None
    normalized_name: str | None = None
    extraction_method: Literal["deterministic_heuristic", "ocr"] = "deterministic_heuristic"
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class PublicationEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: ExtractedValue
    publisher: ExtractedValue = Field(default_factory=ExtractedValue)
    date: ExtractedValue = Field(default_factory=ExtractedValue)
    url: ExtractedValue = Field(default_factory=ExtractedValue)
    research_topics: list[ExtractedValue] = Field(default_factory=list)


class ParsedCandidateCV(BaseModel):
    model_config = ConfigDict(extra="forbid")

    parser_version: str
    personal_information: PersonalInformation = Field(
        default_factory=PersonalInformation
    )
    professional_summary: list[ExtractedValue] = Field(default_factory=list)
    career_objective: list[ExtractedValue] = Field(default_factory=list)
    main_areas_of_expertise: list[ExtractedValue] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    work_experience: list[WorkExperienceEntry] = Field(default_factory=list)
    skills: list[SkillEntry] = Field(default_factory=list)
    projects: list[ProjectEntry] = Field(default_factory=list)
    certifications: list[ExtractedValue] = Field(default_factory=list)
    languages: list[ExtractedValue] = Field(default_factory=list)
    language_entries: list[dict[str, object]] = Field(default_factory=list)
    publications: list[PublicationEntry] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)
    # Kept for consumers of the original parsed_cv response shape.
    employment_history: list[ParsedEvidence] = Field(default_factory=list)
    skills_and_technologies: list[ParsedEvidence] = Field(default_factory=list)
    education_and_qualifications: list[ParsedEvidence] = Field(default_factory=list)
    project_experience: list[ParsedEvidence] = Field(default_factory=list)
    document_metadata: dict[str, object] = Field(default_factory=dict)


def validate_cv_upload(filename: str, media_type: str | None, content: bytes) -> str:
    extension = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    if extension not in ALLOWED_MEDIA_TYPES:
        raise CVDocumentError(
            "Unsupported CV format; accepted formats are PDF, DOCX, TXT, PNG, JPG and JPEG"
        )
    normalized_media_type = (media_type or "").split(";", 1)[0].strip().lower()
    if normalized_media_type not in ALLOWED_MEDIA_TYPES[extension]:
        raise CVDocumentError("The supplied media type does not match an accepted CV format")
    if extension == ".pdf":
        if not content.startswith(b"%PDF-"):
            raise CVDocumentError("File content is not a PDF document")
        _extract_pdf_text(content, validate_only=True)
    elif extension == ".docx":
        if not content.startswith(b"PK\x03\x04"):
            raise CVDocumentError("File content is not a DOCX package")
        _extract_docx_text(content, validate_only=True)
    elif extension == ".txt":
        _extract_txt_text(content, validate_only=True)
    else:
        _extract_image_text(content, extension, validate_only=True)
    return extension


def parse_candidate_cv(
    content: bytes,
    extension: str,
    *,
    ocr_provider: OCRProvider | None = None,
) -> tuple[str, ParsedCandidateCV]:
    if extension == ".pdf":
        extracted_text, pdf_metadata = _extract_pdf_text_with_metadata(
            content, ocr_provider=ocr_provider
        )
    elif extension == ".docx":
        extracted_text = _extract_docx_text(content)
        pdf_metadata = {"page_count": None, "ocr": {"state": "not_applicable"}}
    elif extension == ".txt":
        extracted_text = _extract_txt_text(content)
        pdf_metadata = {"page_count": None, "ocr": {"state": "not_applicable"}}
    elif extension in {".png", ".jpg", ".jpeg"}:
        extracted_text, pdf_metadata = _extract_image_text_with_metadata(
            content, extension, ocr_provider
        )
    else:
        raise CVDocumentError("Unsupported CV format")

    extracted_text = extracted_text.replace("\r\n", "\n").replace("\r", "\n")
    if not extracted_text.strip():
        raise EmptyCVDocumentError("The CV contains no extractable text")
    if len(extracted_text) > MAX_EXTRACTED_CHARS:
        raise CVDocumentError("CV exceeds the maximum supported extracted-text length")
    try:
        parsed = _extract_structured_fields(extracted_text)
    except ValidationError as exc:
        raise InvalidCVStructuredExtractionError(
            "CV extraction did not satisfy the structured evidence schema"
        ) from exc
    parsed.document_metadata = pdf_metadata
    return extracted_text, parsed


def _extract_pdf_text(content: bytes, *, validate_only: bool = False) -> str:
    text, _ = _extract_pdf_text_with_metadata(content, validate_only=validate_only)
    return text


def _extract_pdf_text_with_metadata(
    content: bytes,
    *,
    validate_only: bool = False,
    ocr_provider: OCRProvider | None = None,
) -> tuple[str, dict[str, object]]:
    if not content.startswith(b"%PDF-"):
        raise CVDocumentError("File content is not a PDF document")
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise CVDocumentError("Encrypted PDF CVs are not supported")
        if len(reader.pages) > MAX_DOCUMENT_PAGES:
            raise CVDocumentError("PDF exceeds the maximum supported page count")
        if validate_only:
            return "", {"page_count": len(reader.pages), "ocr": {"state": "not_applicable"}}
        page_text: list[str] = []
        blank_pages: list[int] = []
        for page_number, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            if text.strip():
                page_text.append(f"\n[PAGE {page_number}]\n{text}")
            else:
                blank_pages.append(page_number)
        extracted = "\n".join(page_text)
        ocr_status: dict[str, object] = {"state": "not_applicable"}
        if blank_pages:
            provider = ocr_provider or UnavailableOCRProvider()
            ocr_result: OCRResult = provider.ocr_pdf(content)
            ocr_status = {
                "state": ocr_result.state,
                "provider_name": ocr_result.provider_name,
                "provider_version": ocr_result.provider_version,
                "error_code": ocr_result.error_code,
            }
            if ocr_result.state in {"available", "partial"}:
                ocr_blocks = [
                    f"\n[PAGE {page.page_number}][OCR]\n{page.text}"
                    for page in ocr_result.pages
                    if page.text.strip()
                ]
                extracted = "\n".join(
                    part for part in (extracted, "\n".join(ocr_blocks)) if part
                )
            if not extracted.strip():
                if ocr_provider is None:
                    raise EmptyCVDocumentError(
                        "The CV contains no extractable text"
                    )
                raise OCRRequiredCVDocumentError(
                    "Scanned PDF CV requires OCR, but no usable OCR text was produced"
                )
        return extracted, {
            "page_count": len(reader.pages),
            "ocr": ocr_status,
            "blank_page_numbers": blank_pages,
            "extraction_method": "pdf_text",
            "partially_processed": bool(
                blank_pages and ocr_status.get("state") != "available"
            ),
        }
    except CVDocumentError:
        raise
    except (PdfReadError, ValueError) as exc:
        raise CVDocumentError("PDF CV is malformed or cannot be parsed") from exc


def _extract_txt_text(content: bytes, *, validate_only: bool = False) -> str:
    if not content:
        raise EmptyCVDocumentError("The CV contains no extractable text")
    if b"\x00" in content:
        raise CVDocumentError("TXT CV is binary or contains invalid null bytes")
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        if text.strip():
            return text if not validate_only else ""
    raise CVDocumentError("TXT CV is not valid UTF-8 or UTF-16 text")


def _extract_image_text(
    content: bytes,
    extension: str,
    *,
    validate_only: bool = False,
    ocr_provider: OCRProvider | None = None,
) -> str:
    text, _ = _extract_image_text_with_metadata(
        content,
        extension,
        ocr_provider,
        validate_only=validate_only,
    )
    return text


def _extract_image_text_with_metadata(
    content: bytes,
    extension: str,
    ocr_provider: OCRProvider | None = None,
    *,
    validate_only: bool = False,
) -> tuple[str, dict[str, object]]:
    if len(content) > MAX_IMAGE_BYTES:
        raise CVDocumentError("Image CV exceeds the maximum supported size")
    if extension in {".png"}:
        if not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise CVDocumentError("File content is not a PNG image")
    elif not content.startswith(b"\xff\xd8\xff"):
        raise CVDocumentError("File content is not a JPEG image")
    try:
        from PIL import Image, UnidentifiedImageError

        with Image.open(BytesIO(content)) as image:
            image.verify()
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                raise CVDocumentError("Image CV dimensions exceed the supported resource limit")
        if validate_only:
            return "", {
                "page_count": 1,
                "ocr": {"state": "not_applicable"},
                "width": width,
                "height": height,
            }
        provider = ocr_provider or UnavailableOCRProvider()
        result = provider.ocr_image(content)
        text = "\n".join(
            page.text for page in result.pages if page.text.strip()
        )
        metadata = {
            "page_count": 1,
            "width": width,
            "height": height,
            "ocr": {
                "state": result.state,
                "provider_name": result.provider_name,
                "provider_version": result.provider_version,
                "error_code": result.error_code,
            },
            "extraction_method": "ocr",
        }
        if not text.strip():
            raise OCRRequiredCVDocumentError(
                "Image CV requires OCR, but no usable OCR text was produced"
            )
        return text, metadata
    except CVDocumentError:
        raise
    except (
        ImportError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise CVDocumentError("Image CV is malformed or cannot be decoded safely") from exc


def _extract_docx_text(content: bytes, *, validate_only: bool = False) -> str:
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_DOCX_ENTRIES:
                raise CVDocumentError("DOCX contains too many archive entries")
            if sum(entry.file_size for entry in entries) > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise CVDocumentError("DOCX expands beyond the supported document size")
            for entry in entries:
                archive_path = PurePosixPath(entry.filename)
                if archive_path.is_absolute() or ".." in archive_path.parts:
                    raise CVDocumentError("DOCX contains an unsafe archive path")
            if "[Content_Types].xml" not in archive.namelist() or "word/document.xml" not in archive.namelist():
                raise CVDocumentError("DOCX package is missing required document parts")
            if archive.testzip() is not None:
                raise CVDocumentError("DOCX package contains a corrupt archive entry")
        if validate_only:
            return ""
        document = Document(BytesIO(content))
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        blocks: list[str] = []
        for child in document.element.body.iterchildren():
            if child.tag.endswith("}p"):
                paragraph = Paragraph(child, document)
                if paragraph.text.strip():
                    blocks.append(paragraph.text)
            elif child.tag.endswith("}tbl"):
                table = Table(child, document)
                for row in table.rows:
                    cells: list[str] = []
                    for cell in row.cells:
                        cell_text = "\n".join(
                            paragraph.text.strip()
                            for paragraph in cell.paragraphs
                            if paragraph.text.strip()
                        )
                        if cell_text:
                            cells.append(cell_text)
                    if cells:
                        blocks.append(" | ".join(cells))
        return "\n".join(blocks)
    except CVDocumentError:
        raise
    except (zipfile.BadZipFile, PackageNotFoundError, XMLSyntaxError, KeyError, ValueError) as exc:
        raise CVDocumentError("DOCX CV is malformed or cannot be parsed") from exc


_SECTION_HEADINGS = {
    "professional summary": "summary",
    "summary": "summary",
    "profile": "summary",
    "career objective": "career_objective",
    "objective": "career_objective",
    "areas of expertise": "areas_of_expertise",
    "skills": "skills",
    "technical skills": "skills",
    "core skills": "skills",
    "habilidades": "skills",
    "competencias": "skills",
    "technologies": "skills",
    "experience": "work_experience",
    "work experience": "work_experience",
    "professional experience": "work_experience",
    "employment history": "work_experience",
    "work history": "work_experience",
    "experiencia profesional": "work_experience",
    "experiencia laboral": "work_experience",
    "education": "education",
    "academic background": "education",
    "education and qualifications": "education",
    "formacion academica": "education",
    "formación académica": "education",
    "projects": "projects",
    "proyectos": "projects",
    "project experience": "projects",
    "selected projects": "projects",
    "certifications": "certifications",
    "publications": "publications",
    "research": "publications",
    "papers": "publications",
    "certificaciones": "certifications",
    "certificates": "certifications",
    "licenses and certifications": "certifications",
    "languages": "languages",
    "language skills": "languages",
    "idiomas": "languages",
    "job requirements": "requirements",
    "position requirements": "requirements",
    "required qualifications": "requirements",
    "preferred qualifications": "requirements",
    "requirements": "requirements",
    "desired qualifications": "requirements",
    "role requirements": "requirements",
    "job description": "requirements",
    "desired skills": "requirements",
    "requisitos del puesto": "requirements",
}

_SKILL_CATEGORIES = {
    "python": "programming_language",
    "java": "programming_language",
    "javascript": "programming_language",
    "typescript": "programming_language",
    "c++": "programming_language",
    "c#": "programming_language",
    "go": "programming_language",
    "rust": "programming_language",
    "sql": "database_language",
    "postgresql": "database",
    "mysql": "database",
    "mongodb": "database",
    "redis": "database",
    "fastapi": "framework",
    "django": "framework",
    "flask": "framework",
    "react": "framework",
    "node.js": "runtime",
    "aws": "cloud",
    "azure": "cloud",
    "gcp": "cloud",
    "docker": "containerization",
    "kubernetes": "orchestration",
    "terraform": "infrastructure_as_code",
    "git": "tool",
    "linux": "operating_system",
    "pytorch": "machine_learning",
    "tensorflow": "machine_learning",
    "scikit-learn": "machine_learning",
}

_SKILL_TERMS = tuple(_SKILL_CATEGORIES)
_USAGE_VERB_PATTERN = re.compile(
    r"\b(?:built|created|deployed|designed|developed|implemented|integrated|"
    r"maintained|operated|used|configured|automated|worked with|desarrollé|"
    r"desarrolló|desarrollaron|construí|construyó|implementé|implementó|"
    r"utilicé|utilizó|usé|usó|mantuve|diseñé|diseñó|integré|integró|operé|operó)\b",
    flags=re.IGNORECASE,
)
_EMAIL_PATTERN = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
_PHONE_CHARS_PATTERN = re.compile(r"^[+()\d.\-\s]+$")
_LABELED_LINE_PATTERN = re.compile(
    r"^\s*[-*•]?\s*([\w][\w /_-]{0,40})\s*:\s*(.*?)\s*$"
)
_URL_PATTERN = re.compile(
    r"https?://[^\s<>,;]+|(?:www\.)?[A-Za-z0-9-]+\.[A-Za-z]{2,"
    r"}(?:/[^\s<>,;]*)?",
    re.IGNORECASE,
)


def _document_lines(text: str):
    section = "header"
    page_number: int | None = None
    for match in re.finditer(r"[^\r\n]+", text):
        raw_line = match.group()
        line = raw_line.strip()
        if not line:
            continue
        page_marker = re.fullmatch(r"\[PAGE (\d+)\](?:\[OCR\])?", line)
        if page_marker is not None:
            page_number = int(page_marker.group(1))
            continue
        heading = re.sub(r"^[#*\s•-]+", "", line).rstrip(":").strip().casefold()
        if heading in _SECTION_HEADINGS:
            section = _SECTION_HEADINGS[heading]
            continue
        yield section, line, match.start(), match.end(), page_number


def _evidence(
    line: str,
    start: int,
    end: int,
    section: str | None = None,
    page_number: int | None = None,
) -> ParsedEvidence:
    return ParsedEvidence(
        text=line.strip(),
        start_offset=start,
        end_offset=end,
        page_number=page_number,
        section=section,
        precision="exact" if page_number is not None else "line",
        extraction_method="pdf_text" if page_number is not None else "deterministic_parser",
    )


def _value(value: str, evidence: ParsedEvidence) -> ExtractedValue:
    cleaned = value.strip()
    if not cleaned:
        return ExtractedValue()
    return ExtractedValue(
        value=cleaned,
        original_value=cleaned,
        normalized_value=cleaned,
        evidence=evidence,
        status="extracted",
        extraction_method="deterministic_heuristic",
    )


def _label(line: str) -> tuple[str, str] | None:
    match = _LABELED_LINE_PATTERN.match(line)
    if not match:
        return None
    key = re.sub(r"[\s_-]+", " ", match.group(1).strip().casefold())
    return key, match.group(2).strip()


def _split_date_range(value: str) -> tuple[str, str] | None:
    date_value = (
        r"(?:(?:19|20)\d{2}(?:[-/](?:0?[1-9]|1[0-2]))?|"
        r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
        r"(?:19|20)\d{2}|present|current)"
    )
    match = re.fullmatch(
        rf"\s*({date_value})\s*(?:-|–|—|\bto\b)\s*({date_value})\s*",
        value,
        re.IGNORECASE,
    )
    if match is None:
        return None
    return match.group(1).strip(), match.group(2).strip()


def _parse_structured_fields(text: str) -> ParsedCandidateCV:
    facts: dict[str, ExtractedValue] = {
        "full_name": ExtractedValue(),
        "email": ExtractedValue(),
        "phone": ExtractedValue(),
        "location": ExtractedValue(),
        "linkedin_url": ExtractedValue(),
        "github_url": ExtractedValue(),
        "portfolio_url": ExtractedValue(),
    }
    warnings: list[str] = []
    education: list[dict[str, object]] = []
    experience: list[dict[str, object]] = []
    projects: list[dict[str, object]] = []
    certifications: list[ExtractedValue] = []
    languages: list[ExtractedValue] = []
    language_entries: list[dict[str, object]] = []
    publications: list[dict[str, object]] = []
    professional_summary: list[ExtractedValue] = []
    career_objective: list[ExtractedValue] = []
    main_areas_of_expertise: list[ExtractedValue] = []
    skills: dict[str, dict[str, object]] = {}
    legacy: dict[str, list[ParsedEvidence]] = {
        "employment_history": [],
        "skills_and_technologies": [],
        "education_and_qualifications": [],
        "project_experience": [],
    }
    current_education: dict[str, object] | None = None
    current_experience: dict[str, object] | None = None
    current_project: dict[str, object] | None = None

    def new_entry(fields: tuple[str, ...]) -> dict[str, object]:
        entry: dict[str, object] = {}
        for field in fields:
            if field == "current_employment":
                entry[field] = None
            elif field == "relevant_coursework":
                entry[field] = []
            else:
                entry[field] = ExtractedValue()
        if "company" in fields:
            entry.update(
                responsibilities=[],
                technologies=[],
                achievements=[],
            )
        if "name" in fields:
            entry.update(description=[], technologies=[], outcomes=[], links=[])
        entry["validation_warnings"] = []
        return entry

    def assign(entry: dict[str, object], key: str, value: str, source: ParsedEvidence):
        existing = entry.get(key)
        if isinstance(existing, ExtractedValue) and existing.status == "unknown":
            entry[key] = _value(value, source)
        elif isinstance(existing, list) and value:
            existing.append(_value(value, source))
        elif value:
            warnings.append(f"duplicate_{key}_field")

    def add_skill(name: str, source: ParsedEvidence, status: str):
        normalized = name.casefold().strip()
        if not normalized:
            return
        record = skills.get(normalized)
        if record is None:
            record = {
                "name": _value(name, source),
                "category": _SKILL_CATEGORIES.get(normalized, "other"),
                "status": status,
                "evidence": [],
                "original_text": name.strip(),
                "normalized_name": normalized,
                "extraction_method": "deterministic_heuristic",
            }
            skills[normalized] = record
        elif status == "usage_evidence_unverified":
            record["status"] = status
        evidence_list = record["evidence"]
        if isinstance(evidence_list, list) and source not in evidence_list:
            evidence_list.append(source)

    for section, line, start, end, page_number in _document_lines(text):
        source = _evidence(line, start, end, section, page_number)
        if section == "requirements" or JOB_REQUIREMENT_PATTERN.search(line):
            continue
        if UNTRUSTED_INSTRUCTION_PATTERN.search(line):
            continue

        labeled = _label(line)
        if section == "header" and labeled is not None:
            key, value = labeled
            personal_key = {
                "name": "full_name",
                "full name": "full_name",
                "nombre": "full_name",
                "nombre completo": "full_name",
                "email": "email",
                "e mail": "email",
                "correo": "email",
                "correo electrónico": "email",
                "correo electronico": "email",
                "phone": "phone",
                "mobile": "phone",
                "teléfono": "phone",
                "telefono": "phone",
                "location": "location",
                "ubicación": "location",
                "ubicacion": "location",
                "linkedin": "linkedin_url",
                "linkedin url": "linkedin_url",
                "github": "github_url",
                "github url": "github_url",
                "portfolio": "portfolio_url",
                "portfolio url": "portfolio_url",
                "website": "portfolio_url",
            }.get(key)
            if personal_key is not None:
                if personal_key == "email" and not _EMAIL_PATTERN.fullmatch(value):
                    warnings.append("invalid_email_format")
                elif personal_key == "phone":
                    digits = re.sub(r"\D", "", value)
                    if not _PHONE_CHARS_PATTERN.fullmatch(value) or not 7 <= len(digits) <= 15:
                        warnings.append("invalid_phone_format")
                    else:
                        facts[personal_key] = _value(value, source)
                else:
                    facts[personal_key] = _value(value, source)
                if personal_key == "email" and _EMAIL_PATTERN.fullmatch(value):
                    facts[personal_key] = _value(value, source)
                continue
            if "email" not in facts or facts["email"].status == "unknown":
                email_match = _EMAIL_PATTERN.search(line)
                if email_match:
                    facts["email"] = _value(email_match.group(), source)

        if section == "header" and facts["email"].status == "unknown":
            email_match = _EMAIL_PATTERN.search(line)
            if email_match:
                facts["email"] = _value(email_match.group(), source)
        if section == "header":
            for url_match in _URL_PATTERN.findall(line):
                url = url_match if url_match.startswith(("http://", "https://")) else f"https://{url_match}"
                lower = url.casefold()
                key = (
                    "linkedin_url"
                    if "linkedin.com" in lower
                    else "github_url"
                    if "github.com" in lower
                    else "portfolio_url"
                )
                if facts[key].status == "unknown":
                    facts[key] = _value(url, source)

        if section == "career_objective":
            career_objective.append(_value(line.lstrip("-*• ").strip(), source))
            continue
        if section == "areas_of_expertise":
            for item in re.split(r"[,;|]", line.lstrip("-*• ").strip()):
                if item.strip():
                    main_areas_of_expertise.append(_value(item.strip(), source))
            continue
        if section == "summary":
            professional_summary.append(_value(line.lstrip("-*• ").strip(), source))
            continue
        if section == "education":
            if labeled is None:
                warnings.append("unstructured_education_line")
                continue
            label, value = labeled
            field_names = (
                "institution",
                "degree",
                "major",
                "start_date",
                "end_date",
                "graduation_status",
                "gpa",
                "relevant_coursework",
            )
            if label in {
                "institution", "school", "university", "institución",
                "institucion", "universidad",
            }:
                current_education = new_entry(field_names)
                education.append(current_education)
                assign(current_education, "institution", value, source)
            else:
                if label in {
                    "degree", "major", "field of study", "start date", "end date",
                    "dates", "fechas", "título", "titulo", "especialidad", "fecha de inicio",
                    "fecha de fin", "graduation status", "gpa", "coursework",
                    "relevant coursework", "estado de graduación", "promedio",
                }:
                    if current_education is None:
                        current_education = new_entry(field_names)
                        education.append(current_education)
                    if label in {"dates", "fechas"}:
                        date_range = _split_date_range(value)
                        if date_range is None:
                            warnings.append("ambiguous_education_date_range")
                        else:
                            assign(current_education, "start_date", date_range[0], source)
                            assign(current_education, "end_date", date_range[1], source)
                    else:
                        mapped = {
                            "field of study": "major",
                            "título": "degree",
                            "titulo": "degree",
                            "especialidad": "major",
                            "start date": "start_date",
                            "end date": "end_date",
                            "fecha de inicio": "start_date",
                            "fecha de fin": "end_date",
                            "graduation status": "graduation_status",
                            "estado de graduación": "graduation_status",
                            "gpa": "gpa",
                            "promedio": "gpa",
                            "coursework": "relevant_coursework",
                            "relevant coursework": "relevant_coursework",
                        }.get(label, label)
                        assign(current_education, mapped, value, source)
            legacy["education_and_qualifications"].append(source)
            continue

        if section == "work_experience":
            if labeled is None:
                if current_experience is not None and line.startswith(("-", "*", "•")):
                    assign(current_experience, "responsibilities", line.lstrip("-*• ").strip(), source)
                else:
                    warnings.append("unstructured_experience_line")
                legacy["employment_history"].append(source)
                continue
            label, value = labeled
            field_names = (
                "company",
                "position",
                "start_date",
                "end_date",
                "employment_type",
                "location",
                "current_employment",
            )
            if label in {"company", "employer", "empresa", "empleador"}:
                current_experience = new_entry(field_names)
                experience.append(current_experience)
                assign(current_experience, "company", value, source)
            else:
                if label in {
                    "position", "title", "job title", "start date", "end date",
                    "dates", "fechas", "responsibility", "responsibilities", "technology",
                    "technologies", "tech stack", "achievement", "achievements",
                    "outcome", "outcomes", "results", "puesto", "cargo",
                    "fecha de inicio", "fecha de fin", "responsabilidades",
                    "tecnología", "tecnologias", "tecnologías", "logro", "logros",
                    "resultados",
                    "employment type", "location", "current employment",
                    "tipo de empleo", "ubicación", "empleo actual",
                }:
                    if current_experience is None:
                        current_experience = new_entry(field_names)
                        experience.append(current_experience)
                    if label in {"dates", "fechas"}:
                        date_range = _split_date_range(value)
                        if date_range is None:
                            warnings.append("ambiguous_experience_date_range")
                        else:
                            assign(current_experience, "start_date", date_range[0], source)
                            assign(current_experience, "end_date", date_range[1], source)
                    else:
                        if label in {"current employment", "empleo actual"}:
                            current_experience["current_employment"] = (
                                value.casefold() in {
                                    "yes", "true", "current", "present", "sí", "si",
                                }
                            )
                            continue
                        mapped = {
                            "title": "position",
                            "job title": "position",
                            "puesto": "position",
                            "cargo": "position",
                            "start date": "start_date",
                            "end date": "end_date",
                            "fecha de inicio": "start_date",
                            "fecha de fin": "end_date",
                            "responsibility": "responsibilities",
                            "responsabilidades": "responsibilities",
                            "technologies": "technologies",
                            "technology": "technologies",
                            "tecnología": "technologies",
                            "tecnologías": "technologies",
                            "tecnologias": "technologies",
                            "tech stack": "technologies",
                            "achievement": "achievements",
                            "achievements": "achievements",
                            "logro": "achievements",
                            "logros": "achievements",
                            "outcome": "achievements",
                            "outcomes": "achievements",
                            "results": "achievements",
                            "resultados": "achievements",
                            "employment type": "employment_type",
                            "tipo de empleo": "employment_type",
                            "location": "location",
                            "ubicación": "location",
                        }.get(label, label)
                        assign(current_experience, mapped, value, source)
            legacy["employment_history"].append(source)
            continue

        if section == "projects":
            if labeled is None:
                if current_project is None:
                    current_project = new_entry(("name", "role"))
                    projects.append(current_project)
                assign(current_project, "description", line.lstrip("-*• ").strip(), source)
                legacy["project_experience"].append(source)
                continue
            label, value = labeled
            if label in {"project", "name", "proyecto", "nombre"}:
                current_project = new_entry(("name", "role"))
                projects.append(current_project)
                assign(current_project, "name", value, source)
            else:
                if current_project is None:
                    current_project = new_entry(("name", "role"))
                    projects.append(current_project)
                mapped = {
                    "description": "description",
                    "descripción": "description",
                    "descripcion": "description",
                    "role": "role",
                    "rol": "role",
                    "technology": "technologies",
                    "tecnología": "technologies",
                    "technologies": "technologies",
                    "tecnologías": "technologies",
                    "tecnologias": "technologies",
                    "tech stack": "technologies",
                    "outcome": "outcomes",
                    "outcomes": "outcomes",
                    "resultado": "outcomes",
                    "resultados": "outcomes",
                    "result": "outcomes",
                    "results": "outcomes",
                    "link": "links",
                    "url": "links",
                    "project link": "links",
                }.get(label)
                if mapped is None:
                    assign(current_project, "description", line, source)
                else:
                    assign(current_project, mapped, value, source)
            legacy["project_experience"].append(source)
            continue

        if section == "skills":
            for item in re.split(r"[,;|]", line.lstrip("-*• ").strip()):
                item = item.strip()
                if item:
                    add_skill(item, source, "self_reported_unverified")
            continue

        if section == "certifications":
            value = labeled[1] if labeled else line.lstrip("-*• ").strip()
            certifications.append(_value(value, source))
            continue

        if section == "publications":
            value = labeled[1] if labeled else line.lstrip("-*• ").strip()
            publications.append(
                {
                    "title": _value(value, source),
                    "publisher": ExtractedValue(),
                    "date": ExtractedValue(),
                    "url": ExtractedValue(),
                    "research_topics": [],
                }
            )
            continue

        if section == "languages":
            raw = line.lstrip("-*• ").strip()
            languages.append(_value(raw, source))
            if ":" in raw:
                language, proficiency = raw.split(":", 1)
                language_entries.append(
                    {
                        "language": _value(language.strip(), source),
                        "proficiency": _value(proficiency.strip(), source),
                    }
                )

    skill_term_patterns = {
        term: re.compile(
            rf"(?<![\w+#]){re.escape(term)}(?![\w+#])", re.IGNORECASE
        )
        for term in _SKILL_TERMS
    }
    for section, line, start, end, page_number in _document_lines(text):
        if section not in {"work_experience", "projects"}:
            continue
        if JOB_REQUIREMENT_PATTERN.search(line) or UNTRUSTED_INSTRUCTION_PATTERN.search(line):
            continue
        source = _evidence(line, start, end, section, page_number)
        labeled = _label(line)
        if (
            labeled is not None
            and labeled[0]
            in {
                "technology", "technologies", "tech stack",
                "tecnología", "tecnologias", "tecnologías",
            }
        ):
            for term, pattern in skill_term_patterns.items():
                if pattern.search(labeled[1]):
                    add_skill(term, source, "usage_evidence_unverified")
        if not _USAGE_VERB_PATTERN.search(line):
            continue
        for term, pattern in skill_term_patterns.items():
            if pattern.search(line):
                add_skill(term, source, "usage_evidence_unverified")

    _add_entry_date_warnings(education, experience, warnings)
    legacy["skills_and_technologies"] = [
        evidence
        for skill in skills.values()
        for evidence in skill["evidence"]
    ]
    return ParsedCandidateCV(
        parser_version=PARSER_VERSION,
        personal_information=PersonalInformation(**facts),
        professional_summary=professional_summary,
        career_objective=career_objective,
        main_areas_of_expertise=main_areas_of_expertise,
        education=[EducationEntry(**entry) for entry in education],
        work_experience=[WorkExperienceEntry(**entry) for entry in experience],
        skills=[SkillEntry(**skill) for skill in skills.values()],
        projects=[ProjectEntry(**entry) for entry in projects],
        certifications=certifications,
        languages=languages,
        language_entries=language_entries,
        publications=[
            PublicationEntry(**publication) for publication in publications
        ],
        validation_warnings=sorted(set(warnings)),
        **legacy,
    )


def _date_month(value: ExtractedValue) -> tuple[int, int] | None:
    if value.value is None:
        return None
    match = re.fullmatch(r"\s*((?:19|20)\d{2})(?:[-/](0?[1-9]|1[0-2]))?\s*", value.value)
    if match:
        return int(match.group(1)), int(match.group(2) or 1)
    match = re.fullmatch(
        r"\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
        r"((?:19|20)\d{2})\s*",
        value.value,
        re.IGNORECASE,
    )
    if match:
        months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
        month = next(index for index, name in enumerate(months, start=1) if match.group(1).casefold().startswith(name))
        return int(match.group(2)), month
    return None


def _add_entry_date_warnings(
    education: list[dict[str, object]],
    experience: list[dict[str, object]],
    warnings: list[str],
) -> None:
    for entry in education:
        start, end = entry["start_date"], entry["end_date"]
        if isinstance(start, ExtractedValue) and isinstance(end, ExtractedValue):
            if start.status == "extracted" or end.status == "extracted":
                if start.status == "unknown" or end.status == "unknown":
                    entry["validation_warnings"].append("incomplete_date_range")
                else:
                    start_month, end_month = _date_month(start), _date_month(end)
                    if start_month is None or end_month is None:
                        entry["validation_warnings"].append("date_range_not_normalized")
                    elif start_month > end_month:
                        entry["validation_warnings"].append("end_date_before_start_date")

    intervals: list[tuple[int, tuple[int, int], tuple[int, int]]] = []
    for index, entry in enumerate(experience):
        start, end = entry["start_date"], entry["end_date"]
        if not isinstance(start, ExtractedValue) or not isinstance(end, ExtractedValue):
            continue
        if start.status == "unknown" or end.status == "unknown":
            entry["validation_warnings"].append("incomplete_date_range")
            continue
        if end.value is not None and end.value.casefold() in {"present", "current"}:
            entry["validation_warnings"].append("open_ended_date_not_compared")
            continue
        start_month, end_month = _date_month(start), _date_month(end)
        if start_month is None or end_month is None:
            entry["validation_warnings"].append("date_range_not_normalized")
        elif start_month > end_month:
            entry["validation_warnings"].append("end_date_before_start_date")
        else:
            intervals.append((index, start_month, end_month))
    overlap_found = False
    for position, (index, start, end) in enumerate(intervals):
        for other_index, other_start, other_end in intervals[position + 1 :]:
            if other_start <= end and other_end >= start:
                experience[index]["validation_warnings"].append(
                    "overlapping_employment_dates_not_resolved"
                )
                experience[other_index]["validation_warnings"].append(
                    "overlapping_employment_dates_not_resolved"
                )
                overlap_found = True
    if overlap_found:
        warnings.append("overlapping_employment_dates_not_resolved")


def candidate_evidence_text(text: str) -> str:
    """Mask requirement and prompt-injection lines without shifting source offsets."""
    masked = list(text)
    for section, line, start, end, _page_number in _document_lines(text):
        if (
            section == "requirements"
            or JOB_REQUIREMENT_PATTERN.search(line)
            or UNTRUSTED_INSTRUCTION_PATTERN.search(line)
        ):
            for index in range(start, end):
                if masked[index] not in "\r\n":
                    masked[index] = " "
    return "".join(masked)


def _extract_structured_fields(text: str) -> ParsedCandidateCV:
    return _parse_structured_fields(text)
