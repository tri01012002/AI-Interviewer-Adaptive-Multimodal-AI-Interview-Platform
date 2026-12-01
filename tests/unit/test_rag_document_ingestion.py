"""Synthetic, disposable-database tests for campaign RAG document ingestion."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from uuid import uuid4

import pytest
from docx import Document as DocxDocument
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from apps.api.main import app
from config import settings
from rag.ingestion import service as ingestion_service_module
from rag.ingestion import (
    DocumentIngestionConflict,
    DocumentIngestionError,
    DocumentProcessingFailure,
    RAGDocumentIngestionService,
)
from rag.service import (
    HybridRetriever,
    RAGQuestionService,
    RetrievalFilters,
    SQLAlchemyVectorStore,
    campaign_scope_key,
)
from services.database import (
    Base,
    OrganizationRecord,
    RAGDocumentRecord,
    RAGKnowledgeDocumentRecord,
    RecruitmentCampaignRecord,
    UserRecord,
)
from services.tenant_authorization import TenantContext


class SyntheticEmbedding:
    model = "synthetic-embedding"
    version = "synthetic-embedding-v1"
    dimension = 3

    def embed(self, text: str) -> list[float]:
        if "timeout" in text:
            raise TimeoutError
        return [1.0, 0.0, 0.0]


class InvalidDimensionEmbedding(SyntheticEmbedding):
    def embed(self, text: str) -> list[float]:
        return [1.0, 0.0]


class FailOnceVectorStore(SQLAlchemyVectorStore):
    def __init__(self, session_factory):
        super().__init__(session_factory)
        self.fail = True

    def upsert(self, documents, embedding_provider, **kwargs):
        if self.fail:
            self.fail = False
            raise SQLAlchemyError("synthetic persistence failure")
        return super().upsert(documents, embedding_provider, **kwargs)


def _docx_bytes(text: str) -> bytes:
    document = DocxDocument()
    document.add_heading("Technical guidance", level=1)
    document.add_paragraph(text)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf_bytes(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    payload = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(payload))
        payload.extend(f"{index} 0 obj\n".encode("ascii"))
        payload.extend(body)
        payload.extend(b"\nendobj\n")
    xref_offset = len(payload)
    payload.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    payload.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        payload.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    payload.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(payload)


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def rag_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "none")
    engine = create_engine(f"sqlite:///{tmp_path / 'rag-ingestion.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    user_id = str(uuid4())
    organization_id = str(uuid4())
    campaign_id = str(uuid4())
    second_campaign_id = str(uuid4())
    with factory.begin() as session:
        session.add(
            UserRecord(
                id=user_id,
                email=f"{user_id}@example.test",
                password_hash="synthetic",
                role="recruiter",
            )
        )
        session.add(
            OrganizationRecord(
                id=organization_id,
                name="Synthetic Organization",
                status="active",
                created_by_user_id=user_id,
            )
        )
        for campaign in (campaign_id, second_campaign_id):
            session.add(
                RecruitmentCampaignRecord(
                    id=campaign,
                    organization_id=organization_id,
                    owner_user_id=user_id,
                    director_hiring_brief="Synthetic engineering role.",
                    approval_state="approved",
                    workflow_state="approved",
                )
            )
    context = TenantContext(
        actor_user_id=user_id,
        organization_id=organization_id,
        role="recruiter",
    )
    store = SQLAlchemyVectorStore(factory)
    service = RAGDocumentIngestionService(
        vector_store=store,
        session_factory=factory,
        embedding_provider=None,
    )
    yield service, store, factory, context, campaign_id, second_campaign_id
    engine.dispose()


def test_ingestion_extracts_docx_and_retrieves_with_campaign_provenance(rag_store):
    service, store, factory, context, campaign_id, _ = rag_store
    result = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="architecture.docx",
        content=_docx_bytes("Use bounded queues to apply backpressure to concurrent workers."),
    )

    assert result["status"] == "completed"
    assert result["retrieval_mode"] == "lexical_only"
    with factory() as session:
        chunks = list(
            session.execute(
                select(RAGDocumentRecord).where(
                    RAGDocumentRecord.document_id == result["id"]
                )
            ).scalars()
        )
    assert chunks
    assert all(chunk.active for chunk in chunks)
    assert all(chunk.scope == "organization" for chunk in chunks)
    assert all(chunk.organization_id == context.organization_id for chunk in chunks)
    assert all(chunk.job_id == campaign_scope_key(campaign_id) for chunk in chunks)
    assert any(chunk.section_heading == "Technical guidance" for chunk in chunks)
    assert any("bounded queues" in chunk.text for chunk in chunks)
    assert store.documents(
        RetrievalFilters(
            competency="Python",
            job_id="synthetic_engineer",
            organization_id=context.organization_id,
            campaign_id=campaign_id,
        )
    )

    retrieval = RAGQuestionService(
        HybridRetriever(vector_store=store)
    ).retrieve_context(
        "Synthetic Engineer",
        "Python",
        ["bounded queues and backpressure"],
        organization_id=context.organization_id,
        campaign_id=campaign_id,
    )
    sources = RAGQuestionService(
        HybridRetriever(vector_store=store)
    ).format_context_with_sources(retrieval, context.organization_id).sources
    assert retrieval.outcome == "degraded"
    assert retrieval.chunks[0].chunk.document_id == result["id"]
    assert sources[0]["section_heading"] == "Technical guidance"


def test_pdf_text_extraction_and_scanned_pdf_failure_are_explicit(rag_store):
    service, _store, factory, context, campaign_id, _ = rag_store
    result = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="guide.pdf",
        content=_pdf_bytes("PDF guidance covers safe request retries."),
    )
    assert result["status"] == "completed"
    with factory() as session:
        chunk = session.execute(
            select(RAGDocumentRecord).where(
                RAGDocumentRecord.document_id == result["id"]
            )
        ).scalar_one()
    assert chunk.page_number == 1
    assert "safe request retries" in chunk.text

    blank_pdf = _pdf_bytes("")
    with pytest.raises(DocumentIngestionError) as error:
        service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename="scan.pdf",
            content=blank_pdf,
        )
    assert error.value.code == "scanned_pdf_requires_ocr"
    assert error.value.document_id
    with factory() as session:
        failed = session.get(RAGKnowledgeDocumentRecord, error.value.document_id)
    assert failed is not None
    assert failed.status == "failed"
    assert failed.status_reason == "scanned_pdf_requires_ocr"


@pytest.mark.parametrize(
    ("filename", "content", "expected_code"),
    [
        ("bad.docx", b"PK-not-a-zip", "invalid_docx"),
        ("bad.pdf", b"%PDF-not-valid", "invalid_pdf"),
        ("empty.txt", b" \n\t", "empty_extraction"),
        ("bad.json", b'{"a":', "invalid_json"),
    ],
)
def test_corrupt_or_empty_documents_are_recorded_as_failed(
    rag_store, filename, content, expected_code
):
    service, _store, factory, context, campaign_id, _ = rag_store
    with pytest.raises(DocumentIngestionError) as error:
        service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename=filename,
            content=content,
        )
    assert error.value.code == expected_code
    with factory() as session:
        record = session.get(RAGKnowledgeDocumentRecord, error.value.document_id)
    assert record is not None
    assert record.status == "failed"
    assert record.status_reason == expected_code


def test_unsupported_extension_and_oversized_upload_are_rejected(rag_store, monkeypatch):
    service, _store, _factory, context, campaign_id, _ = rag_store
    with pytest.raises(DocumentIngestionError, match="Supported document formats"):
        service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename="archive.xls",
            content=b"not an excel document",
        )

    monkeypatch.setattr(settings, "RAG_MAX_DOCUMENT_BYTES", 8)
    with pytest.raises(DocumentIngestionError) as error:
        service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename="large.txt",
            content=b"0123456789",
        )
    assert error.value.code == "document_too_large"
    assert error.value.http_status == 413


def test_markdown_metadata_and_chunking_are_deterministic(rag_store, monkeypatch):
    service, _store, factory, context, campaign_id, _ = rag_store
    monkeypatch.setattr(settings, "RAG_CHUNK_MAX_CHARS", 180)
    monkeypatch.setattr(settings, "RAG_CHUNK_OVERLAP_CHARS", 24)
    content = (
        "# Deployment\n\n"
        + ("Bounded retries preserve service availability during transient failures. " * 12)
        + "\n\n## Observability\n\nRecord request IDs and latency without logging document content."
    ).encode()
    result = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="deployment.md",
        content=content,
    )
    with factory() as session:
        chunks = list(
            session.execute(
                select(RAGDocumentRecord)
                .where(RAGDocumentRecord.document_id == result["id"])
                .order_by(RAGDocumentRecord.chunk_id)
            ).scalars()
        )
    assert len(chunks) > 2
    assert all(len(chunk.text) <= 180 for chunk in chunks)
    assert [chunk.chunk_id for chunk in chunks] == [
        f"chunk-{index:06d}" for index in range(1, len(chunks) + 1)
    ]
    assert {chunk.section_heading for chunk in chunks} >= {
        "Deployment",
        "Observability",
    }
    first_pass = [(chunk.chunk_id, chunk.text) for chunk in chunks]
    chunks_again = ingestion_service_module._build_chunks(
        [
            ingestion_service_module._TextBlock(
                "Heading\n" + ("repeat " * 60), section_heading="Heading"
            )
        ],
        document_id="stable-id",
        version="stable-version",
        organization_id=context.organization_id,
        campaign_id=campaign_id,
    )
    chunks_again_repeat = ingestion_service_module._build_chunks(
        [
            ingestion_service_module._TextBlock(
                "Heading\n" + ("repeat " * 60), section_heading="Heading"
            )
        ],
        document_id="stable-id",
        version="stable-version",
        organization_id=context.organization_id,
        campaign_id=campaign_id,
    )
    assert [(chunk.chunk_id, chunk.text) for chunk in chunks_again] == [
        (chunk.chunk_id, chunk.text) for chunk in chunks_again_repeat
    ]
    assert first_pass


def test_duplicate_retry_and_version_replacement_remove_old_vectors(rag_store):
    service, _store, factory, context, campaign_id, _ = rag_store
    first_bytes = b"# Cache\n\nCache invalidation must handle stale entries."
    first = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="cache.md",
        content=first_bytes,
    )
    duplicate = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="renamed.md",
        content=first_bytes,
    )
    assert duplicate["id"] == first["id"]
    assert duplicate["duplicate"] is True

    replacement = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="cache.md",
        content=b"# Cache\n\nCache invalidation uses explicit versioned tombstones.",
        document_id=first["id"],
    )
    assert replacement["status"] == "completed"
    assert replacement["version"] != first["version"]
    with factory() as session:
        stored = list(
            session.execute(
                select(RAGDocumentRecord).where(
                    RAGDocumentRecord.document_id == first["id"]
                )
            ).scalars()
        )
    assert len(stored) == replacement["chunk_count"]
    assert all(row.active for row in stored)
    assert all("tombstones" in row.text for row in stored)


@pytest.mark.parametrize(
    ("provider", "expected_reason"),
    [
        (InvalidDimensionEmbedding(), "embedding_provider_error"),
        (SyntheticEmbedding(), "embedding_provider_error"),
    ],
)
def test_invalid_embedding_dimensions_and_timeout_fail_closed(
    rag_store, provider, expected_reason
):
    service, store, factory, context, campaign_id, _ = rag_store
    service = RAGDocumentIngestionService(
        vector_store=store,
        session_factory=factory,
        embedding_provider=provider,
    )
    text = (
        b"Dimension validation must fail."
        if isinstance(provider, InvalidDimensionEmbedding)
        else b"timeout should fail"
    )
    with pytest.raises(DocumentProcessingFailure) as error:
        service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename="embedding.txt",
            content=text,
        )
    assert error.value.reason == expected_reason
    with factory() as session:
        record = session.get(RAGKnowledgeDocumentRecord, error.value.document_id)
        chunk_count = session.scalar(
            select(func.count(RAGDocumentRecord.id)).where(
                RAGDocumentRecord.document_id == error.value.document_id
            )
        )
    assert record.status == "failed"
    assert record.completed_version is None
    assert chunk_count == 0


def test_vector_persistence_failure_can_be_retried(rag_store):
    _service, _store, factory, context, campaign_id, _ = rag_store
    flaky_store = FailOnceVectorStore(factory)
    service = RAGDocumentIngestionService(
        vector_store=flaky_store,
        session_factory=factory,
        embedding_provider=None,
    )
    content = b"Retryable storage failure keeps the old index unchanged."
    with pytest.raises(DocumentProcessingFailure) as error:
        service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename="retry.txt",
            content=content,
        )
    assert error.value.reason == "storage_error"
    retry = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="retry.txt",
        content=content,
        document_id=error.value.document_id,
    )
    assert retry["status"] == "completed"


def test_tenant_campaign_scope_and_deletion_cleanup(rag_store):
    service, store, factory, context, campaign_id, second_campaign_id = rag_store
    result = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="tenant.md",
        content=b"Campaign-specific guidance covers robust retry handling.",
    )
    retrieval = RAGQuestionService(HybridRetriever(vector_store=store))
    own = retrieval.retrieve_context(
        "Synthetic Engineer",
        None,
        ["retry handling"],
        organization_id=context.organization_id,
        campaign_id=campaign_id,
    )
    other_campaign = retrieval.retrieve_context(
        "Synthetic Engineer",
        None,
        ["retry handling"],
        organization_id=context.organization_id,
        campaign_id=second_campaign_id,
    )
    other_tenant = retrieval.retrieve_context(
        "Synthetic Engineer",
        None,
        ["retry handling"],
        organization_id="another-tenant",
        campaign_id=campaign_id,
    )
    assert any(item.chunk.document_id == result["id"] for item in own.chunks)
    assert all(item.chunk.document_id != result["id"] for item in other_campaign.chunks)
    assert all(item.chunk.document_id != result["id"] for item in other_tenant.chunks)

    assert service.delete(campaign_id, context, result["id"]) is True
    assert service.delete(campaign_id, context, result["id"]) is False
    with factory() as session:
        assert session.get(RAGKnowledgeDocumentRecord, result["id"]) is None
        assert session.scalar(
            select(func.count(RAGDocumentRecord.id)).where(
                RAGDocumentRecord.document_id == result["id"]
            )
        ) == 0
    after_delete = retrieval.retrieve_context(
        "Synthetic Engineer",
        None,
        ["retry handling"],
        organization_id=context.organization_id,
        campaign_id=campaign_id,
    )
    assert after_delete.chunks == []


def test_concurrent_duplicate_ingestion_is_idempotent_or_conflicted(rag_store):
    service, _store, factory, context, campaign_id, _ = rag_store
    content = b"Concurrent ingestion must not duplicate chunks."

    def ingest():
        return service.ingest(
            campaign_id=campaign_id,
            context=context,
            filename="concurrent.txt",
            content=content,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(ingest) for _ in range(2)]
        results = []
        conflicts = 0
        for future in futures:
            try:
                results.append(future.result())
            except DocumentIngestionConflict:
                conflicts += 1
    assert results
    assert len({result["id"] for result in results}) == 1
    with factory() as session:
        document_count = session.scalar(
            select(func.count(RAGKnowledgeDocumentRecord.id)).where(
                RAGKnowledgeDocumentRecord.campaign_id == campaign_id
            )
        )
        chunk_count = session.scalar(select(func.count(RAGDocumentRecord.id)))
    assert document_count == 1
    assert chunk_count == results[0]["chunk_count"]
    assert conflicts in {0, 1}


def test_reingestion_after_parser_change_uses_new_version(rag_store, monkeypatch):
    service, _store, factory, context, campaign_id, _ = rag_store
    content = b"Parser reprocessing preserves document identity."
    first = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="parser.txt",
        content=content,
    )
    monkeypatch.setattr(
        ingestion_service_module, "PARSER_VERSION", "rag-document-parser-v2"
    )
    second = service.ingest(
        campaign_id=campaign_id,
        context=context,
        filename="parser.txt",
        content=content,
        document_id=first["id"],
    )
    assert second["id"] == first["id"]
    assert second["version"] != first["version"]
    assert second["parser_version"] == "rag-document-parser-v2"
    with factory() as session:
        rows = list(
            session.execute(
                select(RAGDocumentRecord).where(
                    RAGDocumentRecord.document_id == first["id"]
                )
            ).scalars()
        )
    assert len(rows) == second["chunk_count"]
    assert all(row.active for row in rows)


def test_api_upload_is_tenant_scoped_and_uses_existing_interview_retriever(
    client, monkeypatch
):
    from tests.unit.test_recruitment_candidate_intake import create_approved_campaign
    from tests.unit.tenant_test_utils import create_tenant, tenant_headers

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "none")
    tenant = create_tenant(client, "RAG API Organization")
    campaign_id = create_approved_campaign(client, tenant)
    headers = tenant_headers(tenant.recruiter_headers, tenant.organization_id)
    uploaded = client.post(
        f"/api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents",
        files={
            "file": (
                "interview.md",
                b"# Operations\n\nBounded retry policies protect worker availability.",
                "text/markdown",
            )
        },
        headers=headers,
    )
    assert uploaded.status_code == 201, uploaded.text
    document = uploaded.json()
    assert document["status"] == "completed"
    assert document["retrieval_mode"] == "lexical_only"
    retrieval = RAGQuestionService().retrieve_context(
        "Software Engineer",
        "general",
        ["bounded retry policies"],
        organization_id=tenant.organization_id,
        campaign_id=campaign_id,
    )
    assert any(item.chunk.document_id == document["id"] for item in retrieval.chunks)

    listed = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents",
        headers=headers,
    )
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [document["id"]]
    hidden_from_other_tenant = client.get(
        f"/api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents/{document['id']}",
        headers=tenant_headers(
            tenant.recruiter_headers, str(uuid4())
        ),
    )
    assert hidden_from_other_tenant.status_code == 404

    removed = client.delete(
        f"/api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents/{document['id']}",
        headers=headers,
    )
    assert removed.status_code == 204
