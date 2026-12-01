"""Tenant-authorized campaign knowledge document ingestion and lifecycle routes."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from apps.api.v1.routes.recruitment_campaigns import (
    RecruitmentCampaignService,
)
from config import settings
from rag.ingestion import (
    DocumentIngestionConflict,
    DocumentIngestionError,
    DocumentIngestionNotFound,
    DocumentProcessingFailure,
    RAGDocumentIngestionService,
)
from services.tenant_authorization import TenantContext, tenant_context

router = APIRouter()


class KnowledgeDocumentResponse(BaseModel):
    id: str
    campaign_id: str
    source_name: str
    content_sha256: str
    version: str
    completed_version: str | None
    parser_version: str
    status: Literal["pending", "processing", "completed", "failed"]
    status_reason: str | None
    chunk_count: int
    retrieval_mode: Literal["hybrid", "lexical_only"]
    embedding_model: str | None
    embedding_dimension: int | None
    embedding_version: str | None
    duplicate: bool = False


_STAFF_ROLES = {"recruiter", "org_admin", "platform_admin"}


def _authorize_campaign(campaign_id: str, context: TenantContext):
    if context.role not in _STAFF_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Campaign knowledge access denied.",
        )
    return RecruitmentCampaignService.get_campaign(campaign_id, context)


def _raise_ingestion_http_error(exc: Exception) -> None:
    if isinstance(exc, DocumentIngestionError):
        raise HTTPException(
            status_code=exc.http_status,
            detail={
                "code": exc.code,
                "message": str(exc),
                "document_id": exc.document_id,
            },
        ) from exc
    if isinstance(exc, DocumentIngestionConflict):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    if isinstance(exc, DocumentIngestionNotFound):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    if isinstance(exc, DocumentProcessingFailure):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": exc.reason,
                "message": "Document processing failed; retry using the document ID.",
                "document_id": exc.document_id,
            },
        ) from exc
    raise exc


@router.post(
    "/recruitment-campaigns/{campaign_id}/knowledge-documents",
    response_model=KnowledgeDocumentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def ingest_campaign_knowledge_document(
    campaign_id: str,
    response: Response,
    file: UploadFile = File(...),
    context: TenantContext = Depends(tenant_context),
):
    campaign = _authorize_campaign(campaign_id, context)
    if campaign.approval_state != "approved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Campaign knowledge can only be indexed after campaign approval.",
        )
    content = await file.read(settings.RAG_MAX_DOCUMENT_BYTES + 1)
    if len(content) > settings.RAG_MAX_DOCUMENT_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Document exceeds the configured upload-size limit.",
        )
    service = RAGDocumentIngestionService()
    try:
        result = await run_in_threadpool(
            service.ingest,
            campaign_id=campaign_id,
            context=context,
            filename=file.filename or "",
            content=content,
        )
    except (
        DocumentIngestionError,
        DocumentIngestionConflict,
        DocumentIngestionNotFound,
        DocumentProcessingFailure,
    ) as exc:
        _raise_ingestion_http_error(exc)
    if result["duplicate"]:
        response.status_code = status.HTTP_200_OK
    return result


@router.put(
    "/recruitment-campaigns/{campaign_id}/knowledge-documents/{document_id}",
    response_model=KnowledgeDocumentResponse,
)
async def replace_campaign_knowledge_document(
    campaign_id: str,
    document_id: str,
    file: UploadFile = File(...),
    context: TenantContext = Depends(tenant_context),
):
    campaign = _authorize_campaign(campaign_id, context)
    if campaign.approval_state != "approved":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Campaign knowledge can only be indexed after campaign approval.",
        )
    content = await file.read(settings.RAG_MAX_DOCUMENT_BYTES + 1)
    if len(content) > settings.RAG_MAX_DOCUMENT_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Document exceeds the configured upload-size limit.",
        )
    service = RAGDocumentIngestionService()
    try:
        return await run_in_threadpool(
            service.ingest,
            campaign_id=campaign_id,
            context=context,
            filename=file.filename or "",
            content=content,
            document_id=document_id,
        )
    except (
        DocumentIngestionError,
        DocumentIngestionConflict,
        DocumentIngestionNotFound,
        DocumentProcessingFailure,
    ) as exc:
        _raise_ingestion_http_error(exc)


@router.get(
    "/recruitment-campaigns/{campaign_id}/knowledge-documents",
    response_model=list[KnowledgeDocumentResponse],
)
async def list_campaign_knowledge_documents(
    campaign_id: str,
    context: TenantContext = Depends(tenant_context),
):
    _authorize_campaign(campaign_id, context)
    return RAGDocumentIngestionService().list_documents(campaign_id, context)


@router.get(
    "/recruitment-campaigns/{campaign_id}/knowledge-documents/{document_id}",
    response_model=KnowledgeDocumentResponse,
)
async def get_campaign_knowledge_document(
    campaign_id: str,
    document_id: str,
    context: TenantContext = Depends(tenant_context),
):
    _authorize_campaign(campaign_id, context)
    document = RAGDocumentIngestionService().get_document(
        campaign_id, context, document_id
    )
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge document not found.",
        )
    return document


@router.delete(
    "/recruitment-campaigns/{campaign_id}/knowledge-documents/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_campaign_knowledge_document(
    campaign_id: str,
    document_id: str,
    context: TenantContext = Depends(tenant_context),
):
    _authorize_campaign(campaign_id, context)
    RAGDocumentIngestionService().delete(campaign_id, context, document_id)
