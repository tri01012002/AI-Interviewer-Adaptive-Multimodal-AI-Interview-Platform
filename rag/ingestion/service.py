"""Safe campaign-document ingestion into the shared SQLAlchemy RAG vector store."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import PurePosixPath
from time import perf_counter
from typing import Any
from uuid import uuid4

from docx import Document as DocxDocument
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from config import settings
from rag.service import (
    DocumentChunk,
    EmbeddingProvider,
    EmbeddingProviderError,
    SQLAlchemyVectorStore,
    campaign_scope_key,
    configured_embedding_provider,
)
from services.database import (
    AccessAuditRecord,
    RAGKnowledgeDocumentRecord,
    RecruitmentCampaignRecord,
    SessionLocal,
)
from services.tenant_authorization import TenantContext
from utils import metrics

logger = logging.getLogger(__name__)
class _ProviderNotGiven:
    pass


_PROVIDER_NOT_GIVEN = _ProviderNotGiven()
PARSER_VERSION = "rag-document-parser-v1"
_HEADING_PATTERN = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACE_RUN = re.compile(r"[ \t]+\n")
_BLANK_LINES = re.compile(r"\n{3,}")
_SUPPORTED_SUFFIXES = {".pdf", ".docx", ".txt", ".md", ".json"}
_MAX_DOCX_ENTRIES = 500
_MAX_DOCX_UNCOMPRESSED_BYTES = 25 * 1024 * 1024


class DocumentIngestionError(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 422,
        document_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.document_id = document_id


class DocumentIngestionConflict(RuntimeError):
    pass


class DocumentIngestionNotFound(LookupError):
    pass


class DocumentProcessingFailure(RuntimeError):
    def __init__(self, document_id: str, reason: str) -> None:
        super().__init__(reason)
        self.document_id = document_id
        self.reason = reason


@dataclass(frozen=True)
class _TextBlock:
    text: str
    page_number: int | None = None
    section_heading: str | None = None


class RAGDocumentIngestionService:
    def __init__(
        self,
        *,
        vector_store: SQLAlchemyVectorStore | None = None,
        session_factory: Any | None = None,
        embedding_provider: EmbeddingProvider | None | _ProviderNotGiven = _PROVIDER_NOT_GIVEN,
    ) -> None:
        self.session_factory = session_factory or SessionLocal
        self.vector_store = vector_store or SQLAlchemyVectorStore(self.session_factory)
        self._embedding_provider = embedding_provider

    def ingest(
        self,
        *,
        campaign_id: str,
        context: TenantContext,
        filename: str,
        content: bytes,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        started = perf_counter()
        outcome = "error"
        try:
            result = self._ingest(
                campaign_id=campaign_id,
                context=context,
                filename=filename,
                content=content,
                document_id=document_id,
            )
            outcome = "duplicate" if result.get("duplicate") else "success"
            return result
        finally:
            metrics.inc("rag_ingestions_total", {"outcome": outcome})
            metrics.observe(
                "rag_ingestion_duration_seconds",
                perf_counter() - started,
                {"outcome": outcome},
            )

    def _ingest(
        self,
        *,
        campaign_id: str,
        context: TenantContext,
        filename: str,
        content: bytes,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        if len(content) > settings.RAG_MAX_DOCUMENT_BYTES:
            raise DocumentIngestionError(
                "document_too_large",
                "Document exceeds the configured upload-size limit.",
                http_status=413,
            )
        if not content:
            raise DocumentIngestionError("empty_upload", "Uploaded document is empty.")

        source_name, suffix = _safe_source_name(filename)
        digest = hashlib.sha256(content).hexdigest()
        embedding_identity = (
            "none"
            if settings.EMBEDDING_PROVIDER.lower() == "none"
            else (
                f"{settings.EMBEDDING_PROVIDER.lower()}:"
                f"{settings.EMBEDDING_MODEL}:{settings.EMBEDDING_DIMENSION}"
            )
        )
        version = hashlib.sha256(
            f"{digest}\0{PARSER_VERSION}\0{embedding_identity}".encode("utf-8")
        ).hexdigest()
        try:
            manifest, is_duplicate = self._reserve(
                campaign_id=campaign_id,
                context=context,
                source_name=source_name,
                digest=digest,
                version=version,
                parser_version=PARSER_VERSION,
                document_id=document_id,
            )
        except IntegrityError:
            existing = self._get_by_digest(
                context.organization_id, campaign_id, digest
            )
            if existing is None:
                raise
            if existing.status == "processing":
                raise DocumentIngestionConflict(
                    "A matching document is already being processed."
                ) from None
            if existing.completed_version == version and existing.status == "completed":
                return self._serialize(existing, duplicate=True)
            raise DocumentIngestionConflict(
                "A matching document exists; retry it using its document ID."
            ) from None

        if is_duplicate:
            return self._serialize(manifest, duplicate=True)

        document_id = manifest.id
        try:
            provider = (
                configured_embedding_provider()
                if self._embedding_provider is _PROVIDER_NOT_GIVEN
                else self._embedding_provider
            )
            blocks = _extract_document(suffix, content)
            chunks = _build_chunks(
                blocks,
                document_id=document_id,
                version=version,
                organization_id=context.organization_id,
                campaign_id=campaign_id,
            )
            self.vector_store.upsert(chunks, provider)
            self.vector_store.activate_knowledge_document_version(
                document_id=document_id,
                organization_id=context.organization_id,
                campaign_id=campaign_id,
                job_id=campaign_scope_key(campaign_id),
                version=version,
                chunk_count=len(chunks),
                embedding_model=(
                    provider.model
                    if provider is not None
                    else None
                ),
                embedding_dimension=(
                    provider.dimension
                    if provider is not None
                    else None
                ),
                embedding_version=(
                    provider.version
                    if provider is not None
                    else None
                ),
                actor_user_id=context.actor_user_id,
                support_reason=context.support_reason,
            )
        except DocumentIngestionError as exc:
            self._fail(manifest.id, context, exc.code)
            raise DocumentIngestionError(
                exc.code,
                str(exc),
                http_status=exc.http_status,
                document_id=manifest.id,
            ) from exc
        except EmbeddingProviderError as exc:
            self._discard_staged(manifest.id, context.organization_id, version)
            self._fail(manifest.id, context, "embedding_provider_error")
            raise DocumentProcessingFailure(
                manifest.id, "embedding_provider_error"
            ) from exc
        except (SQLAlchemyError, OSError) as exc:
            self._discard_staged(manifest.id, context.organization_id, version)
            self._fail(manifest.id, context, "storage_error")
            logger.exception(
                "RAG document ingestion storage failed",
                extra={
                    "document_id": manifest.id,
                    "organization_id": context.organization_id,
                    "failure_type": type(exc).__name__,
                },
            )
            raise DocumentProcessingFailure(manifest.id, "storage_error") from exc
        except Exception as exc:
            self._discard_staged(manifest.id, context.organization_id, version)
            self._fail(manifest.id, context, "processing_error")
            logger.exception(
                "RAG document ingestion failed",
                extra={
                    "document_id": manifest.id,
                    "organization_id": context.organization_id,
                    "failure_type": type(exc).__name__,
                },
            )
            raise DocumentProcessingFailure(manifest.id, "processing_error") from exc

        result = self.get_document(campaign_id, context, manifest.id)
        if result is None:
            raise RuntimeError("Completed RAG document is unavailable after ingestion.")
        return result

    def get_document(
        self, campaign_id: str, context: TenantContext, document_id: str
    ) -> dict[str, Any] | None:
        with self.session_factory() as session:
            record = session.execute(
                select(RAGKnowledgeDocumentRecord).where(
                    RAGKnowledgeDocumentRecord.id == document_id,
                    RAGKnowledgeDocumentRecord.organization_id
                    == context.organization_id,
                    RAGKnowledgeDocumentRecord.campaign_id == campaign_id,
                )
            ).scalar_one_or_none()
            if record is None:
                return None
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="rag_knowledge_document_read",
                    resource_type="rag_knowledge_document",
                    resource_id=record.id,
                    outcome="allowed",
                    support_reason=context.support_reason,
                )
            )
            session.commit()
            return self._serialize(record)

    def list_documents(
        self, campaign_id: str, context: TenantContext
    ) -> list[dict[str, Any]]:
        with self.session_factory() as session:
            records = session.execute(
                select(RAGKnowledgeDocumentRecord)
                .where(
                    RAGKnowledgeDocumentRecord.organization_id
                    == context.organization_id,
                    RAGKnowledgeDocumentRecord.campaign_id == campaign_id,
                )
                .order_by(RAGKnowledgeDocumentRecord.created_at.desc())
            ).scalars()
            records = list(records)
            if records:
                session.add(
                    AccessAuditRecord(
                        actor_user_id=context.actor_user_id,
                        organization_id=context.organization_id,
                        requested_organization_id=context.organization_id,
                        action="rag_knowledge_documents_listed",
                        resource_type="recruitment_campaign",
                        resource_id=campaign_id,
                        outcome="allowed",
                        support_reason=context.support_reason,
                    )
                )
                session.commit()
            return [self._serialize(record) for record in records]

    def delete(
        self, campaign_id: str, context: TenantContext, document_id: str
    ) -> bool:
        return self.vector_store.delete_knowledge_document(
            document_id=document_id,
            organization_id=context.organization_id,
            campaign_id=campaign_id,
            job_id=campaign_scope_key(campaign_id),
            actor_user_id=context.actor_user_id,
            support_reason=context.support_reason,
        )

    def _reserve(
        self,
        *,
        campaign_id: str,
        context: TenantContext,
        source_name: str,
        digest: str,
        version: str,
        parser_version: str,
        document_id: str | None,
    ) -> tuple[RAGKnowledgeDocumentRecord, bool]:
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            campaign = session.execute(
                select(RecruitmentCampaignRecord).where(
                    RecruitmentCampaignRecord.id == campaign_id,
                    RecruitmentCampaignRecord.organization_id
                    == context.organization_id,
                )
            ).scalar_one_or_none()
            if campaign is None:
                raise DocumentIngestionNotFound("Campaign not found.")
            if campaign.approval_state != "approved":
                raise DocumentIngestionConflict(
                    "Campaign knowledge can only be indexed after campaign approval."
                )

            duplicate = session.execute(
                select(RAGKnowledgeDocumentRecord)
                .where(
                    RAGKnowledgeDocumentRecord.organization_id
                    == context.organization_id,
                    RAGKnowledgeDocumentRecord.campaign_id == campaign_id,
                    RAGKnowledgeDocumentRecord.content_sha256 == digest,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if document_id is not None:
                record = session.execute(
                    select(RAGKnowledgeDocumentRecord)
                    .where(
                        RAGKnowledgeDocumentRecord.id == document_id,
                        RAGKnowledgeDocumentRecord.organization_id
                        == context.organization_id,
                        RAGKnowledgeDocumentRecord.campaign_id == campaign_id,
                    )
                    .with_for_update()
                ).scalar_one_or_none()
                if record is None:
                    raise DocumentIngestionNotFound("Knowledge document not found.")
                if _processing_lease_is_active(record, now):
                    raise DocumentIngestionConflict(
                        "Knowledge document is already being processed."
                    )
                if record.id != (duplicate.id if duplicate is not None else record.id):
                    raise DocumentIngestionConflict(
                        "This document content is already indexed under another ID."
                    )
                if record.version == version and record.completed_version == version:
                    if record.status == "completed":
                        return record, True
                    return record, False
            elif duplicate is not None:
                if _processing_lease_is_active(duplicate, now):
                    raise DocumentIngestionConflict(
                        "A matching document is already being processed."
                    )
                if (
                    duplicate.status == "completed"
                    and duplicate.completed_version == version
                ):
                    return duplicate, True
                record = session.execute(
                    select(RAGKnowledgeDocumentRecord)
                    .where(RAGKnowledgeDocumentRecord.id == duplicate.id)
                    .with_for_update()
                ).scalar_one()
                document_id = record.id
            else:
                record = RAGKnowledgeDocumentRecord(
                    id=str(uuid4()),
                    organization_id=context.organization_id,
                    campaign_id=campaign_id,
                    source_name=source_name,
                    content_sha256=digest,
                    version=version,
                    parser_version=parser_version,
                    status="pending",
                    created_by_user_id=context.actor_user_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(record)
                document_id = record.id

            if document_id is None:
                raise RuntimeError("RAG document reservation did not assign an ID.")
            record.source_name = source_name
            record.content_sha256 = digest
            record.version = version
            record.parser_version = parser_version
            record.status = "processing"
            record.processing_started_at = now
            record.status_reason = None
            record.updated_at = now
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="rag_knowledge_document_ingestion_started",
                    resource_type="rag_knowledge_document",
                    resource_id=record.id,
                    outcome="allowed",
                    support_reason=context.support_reason,
                )
            )
            session.flush()
            return record, False

    def _fail(
        self, document_id: str, context: TenantContext, reason: str
    ) -> None:
        with self.session_factory.begin() as session:
            record = session.execute(
                select(RAGKnowledgeDocumentRecord)
                .where(
                    RAGKnowledgeDocumentRecord.id == document_id,
                    RAGKnowledgeDocumentRecord.organization_id
                    == context.organization_id,
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                raise DocumentIngestionNotFound("Knowledge document not found.")
            record.status = "failed"
            record.processing_started_at = None
            record.status_reason = reason
            record.updated_at = datetime.now(UTC)
            session.add(
                AccessAuditRecord(
                    actor_user_id=context.actor_user_id,
                    organization_id=context.organization_id,
                    requested_organization_id=context.organization_id,
                    action="rag_knowledge_document_ingestion_failed",
                    resource_type="rag_knowledge_document",
                    resource_id=record.id,
                    outcome="failed",
                    support_reason=context.support_reason,
                )
            )

    def _discard_staged(
        self, document_id: str, organization_id: str, version: str
    ) -> None:
        self.vector_store.discard_knowledge_document_version(
            document_id=document_id,
            organization_id=organization_id,
            version=version,
        )

    def _get_by_digest(
        self, organization_id: str, campaign_id: str, digest: str
    ) -> RAGKnowledgeDocumentRecord | None:
        with self.session_factory() as session:
            return session.execute(
                select(RAGKnowledgeDocumentRecord).where(
                    RAGKnowledgeDocumentRecord.organization_id == organization_id,
                    RAGKnowledgeDocumentRecord.campaign_id == campaign_id,
                    RAGKnowledgeDocumentRecord.content_sha256 == digest,
                )
            ).scalar_one_or_none()

    @staticmethod
    def _serialize(
        record: RAGKnowledgeDocumentRecord, *, duplicate: bool = False
    ) -> dict[str, Any]:
        return {
            "id": record.id,
            "campaign_id": record.campaign_id,
            "source_name": record.source_name,
            "content_sha256": record.content_sha256,
            "version": record.version,
            "completed_version": record.completed_version,
            "parser_version": record.parser_version,
            "status": record.status,
            "status_reason": record.status_reason,
            "chunk_count": record.chunk_count,
            "retrieval_mode": (
                "hybrid"
                if (
                    settings.EMBEDDING_PROVIDER.lower() == "openai"
                    and bool(settings.OPENAI_API_KEY.strip())
                    and record.embedding_model == settings.EMBEDDING_MODEL
                    and record.embedding_dimension == settings.EMBEDDING_DIMENSION
                )
                else "lexical_only"
            ),
            "embedding_model": record.embedding_model,
            "embedding_dimension": record.embedding_dimension,
            "embedding_version": record.embedding_version,
            "duplicate": duplicate,
        }


def _safe_source_name(filename: str) -> tuple[str, str]:
    basename = PurePosixPath((filename or "").replace("\\", "/")).name
    suffix = PurePosixPath(basename).suffix.lower()
    if suffix not in _SUPPORTED_SUFFIXES:
        raise DocumentIngestionError(
            "unsupported_format",
            "Supported document formats are PDF, DOCX, TXT, Markdown, and JSON.",
            http_status=415,
        )
    stem = PurePosixPath(basename).stem
    stem = re.sub(r"[^A-Za-z0-9._ -]", "_", stem).strip(" ._") or "knowledge-document"
    safe_name = f"{stem[:240]}{suffix}"
    return safe_name, suffix


def _processing_lease_is_active(
    record: RAGKnowledgeDocumentRecord, now: datetime
) -> bool:
    if record.status != "processing":
        return False
    started_at = record.processing_started_at
    if started_at is None:
        return False
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    return (now - started_at).total_seconds() < settings.RAG_INGESTION_LEASE_SECONDS


def _extract_document(suffix: str, content: bytes) -> list[_TextBlock]:
    if suffix == ".pdf":
        blocks = _extract_pdf(content)
    elif suffix == ".docx":
        blocks = _extract_docx(content)
    elif suffix in {".txt", ".md"}:
        blocks = _extract_utf8_text(content, suffix)
    else:
        blocks = _extract_json(content)
    normalized = [
        _TextBlock(
            _normalize_text(block.text),
            block.page_number,
            block.section_heading,
        )
        for block in blocks
    ]
    normalized = [block for block in normalized if block.text]
    text_length = sum(len(block.text) for block in normalized)
    if not text_length:
        raise DocumentIngestionError(
            "empty_extraction",
            "No text could be extracted. Scanned PDFs require OCR, which is not configured.",
        )
    if text_length > settings.RAG_MAX_EXTRACTED_CHARS:
        raise DocumentIngestionError(
            "extracted_text_too_large",
            "Document exceeds the configured extracted-text limit.",
        )
    return normalized


def _extract_pdf(content: bytes) -> list[_TextBlock]:
    if not content.startswith(b"%PDF-"):
        raise DocumentIngestionError("invalid_pdf", "PDF signature is invalid.")
    try:
        reader = PdfReader(BytesIO(content), strict=True)
        if reader.is_encrypted:
            raise DocumentIngestionError("encrypted_pdf", "Encrypted PDFs are not supported.")
        if len(reader.pages) > settings.RAG_MAX_DOCUMENT_PAGES:
            raise DocumentIngestionError(
                "page_limit_exceeded",
                "PDF exceeds the configured page limit.",
            )
        blocks = [
            _TextBlock(page.extract_text() or "", page_number=index)
            for index, page in enumerate(reader.pages, start=1)
        ]
    except DocumentIngestionError:
        raise
    except (PdfReadError, ValueError, OSError) as exc:
        raise DocumentIngestionError("invalid_pdf", "PDF is malformed or unreadable.") from exc
    if not any(block.text.strip() for block in blocks):
        raise DocumentIngestionError(
            "scanned_pdf_requires_ocr",
            "PDF contains no extractable text; scanned PDFs require OCR, which is not configured.",
        )
    return blocks


def _extract_docx(content: bytes) -> list[_TextBlock]:
    if not content.startswith(b"PK"):
        raise DocumentIngestionError("invalid_docx", "DOCX package signature is invalid.")
    try:
        with zipfile.ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            for entry in entries:
                entry_path = PurePosixPath(entry.filename)
                if entry_path.is_absolute() or ".." in entry_path.parts:
                    raise DocumentIngestionError(
                        "unsafe_docx_package",
                        "DOCX package contains an unsafe archive path.",
                    )
            if len(entries) > _MAX_DOCX_ENTRIES:
                raise DocumentIngestionError(
                    "docx_archive_too_large", "DOCX contains too many archive entries."
                )
            if sum(entry.file_size for entry in entries) > _MAX_DOCX_UNCOMPRESSED_BYTES:
                raise DocumentIngestionError(
                    "docx_archive_too_large", "DOCX expands beyond the supported size."
                )
            names = archive.namelist()
            if (
                "[Content_Types].xml" not in names
                or "word/document.xml" not in names
                or archive.testzip() is not None
            ):
                raise DocumentIngestionError(
                    "invalid_docx", "DOCX package is incomplete or corrupt."
                )
        document = DocxDocument(BytesIO(content))
    except DocumentIngestionError:
        raise
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise DocumentIngestionError(
            "invalid_docx", "DOCX package is malformed or unreadable."
        ) from exc

    blocks: list[_TextBlock] = []
    current_heading: str | None = None
    for element in document.element.body.iterchildren():
        if element.tag.endswith("}p"):
            paragraph = Paragraph(element, document)
            text = paragraph.text.strip()
            if not text:
                continue
            style = getattr(paragraph.style, "name", "")
            if style.lower().startswith("heading"):
                current_heading = text[:500]
            blocks.append(_TextBlock(text, section_heading=current_heading))
        elif element.tag.endswith("}tbl"):
            table = Table(element, document)
            rows = [
                " | ".join(cell.text.strip() for cell in row.cells)
                for row in table.rows
            ]
            table_text = "\n".join(row for row in rows if row.strip())
            if table_text:
                blocks.append(
                    _TextBlock(table_text, section_heading=current_heading)
                )
    return blocks


def _extract_utf8_text(content: bytes, suffix: str) -> list[_TextBlock]:
    try:
        text = content.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise DocumentIngestionError(
            "invalid_text_encoding", "TXT and Markdown documents must be UTF-8 encoded."
        ) from exc
    if _CONTROL_CHARS.search(text):
        raise DocumentIngestionError(
            "invalid_text_content", "Document contains unsupported control characters."
        )
    if suffix == ".md":
        return _split_markdown_sections(text)
    return [_TextBlock(text)]


def _extract_json(content: bytes) -> list[_TextBlock]:
    try:
        payload = json.loads(content.decode("utf-8-sig", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DocumentIngestionError(
            "invalid_json", "JSON document is malformed or not UTF-8 encoded."
        ) from exc
    if not isinstance(payload, (dict, list)):
        raise DocumentIngestionError(
            "invalid_json", "JSON knowledge documents must contain an object or array."
        )
    return [_TextBlock(json.dumps(payload, ensure_ascii=False, indent=2))]


def _split_markdown_sections(text: str) -> list[_TextBlock]:
    blocks: list[_TextBlock] = []
    heading: str | None = None
    current: list[str] = []
    for line in text.splitlines():
        match = _HEADING_PATTERN.match(line)
        if match and current:
            blocks.append(_TextBlock("\n".join(current), section_heading=heading))
            current = []
        if match:
            heading = match.group(2).strip()[:500]
        current.append(line)
    if current:
        blocks.append(_TextBlock("\n".join(current), section_heading=heading))
    return blocks or [_TextBlock(text)]


def _normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS.sub("", text)
    text = _SPACE_RUN.sub("\n", text)
    return _BLANK_LINES.sub("\n\n", text).strip()


def _build_chunks(
    blocks: list[_TextBlock],
    *,
    document_id: str,
    version: str,
    organization_id: str,
    campaign_id: str,
) -> list[DocumentChunk]:
    chunks: list[DocumentChunk] = []
    max_chars = settings.RAG_CHUNK_MAX_CHARS
    overlap = min(settings.RAG_CHUNK_OVERLAP_CHARS, max_chars // 3)
    for block in blocks:
        source_text = block.text
        if block.section_heading and not source_text.startswith(block.section_heading):
            source_text = f"{block.section_heading}\n{source_text}"
        for text in _split_bounded(source_text, max_chars, overlap):
            if not text.strip():
                continue
            index = len(chunks) + 1
            chunks.append(
                DocumentChunk(
                    document_id=document_id,
                    chunk_id=f"chunk-{index:06d}",
                    text=text,
                    source_type="knowledge_document",
                    version=version,
                    job_id=campaign_scope_key(campaign_id),
                    organization_id=organization_id,
                    source=f"rag-knowledge-document:{document_id}",
                    active=False,
                    scope="organization",
                    page_number=block.page_number,
                    section_heading=block.section_heading,
                )
            )
    if not chunks:
        raise DocumentIngestionError(
            "empty_extraction",
            "Document contains no indexable text.",
        )
    return chunks


def _split_bounded(text: str, max_chars: int, overlap: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    output: list[str] = []
    start = 0
    while start < len(text):
        hard_end = min(start + max_chars, len(text))
        end = hard_end
        if hard_end < len(text):
            boundary = max(
                text.rfind("\n", start + max_chars // 2, hard_end),
                text.rfind(" ", start + max_chars // 2, hard_end),
            )
            if boundary > start:
                end = boundary
        piece = text[start:end].strip()
        if piece:
            output.append(piece)
        if end >= len(text):
            break
        next_start = max(start + 1, end - overlap)
        while next_start < len(text) and text[next_start].isspace():
            next_start += 1
        start = next_start
    return output
