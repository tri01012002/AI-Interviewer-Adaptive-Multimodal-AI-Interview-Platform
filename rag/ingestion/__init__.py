"""Safe document ingestion into the shared RAG store."""

from rag.ingestion.service import (
    DocumentIngestionConflict,
    DocumentIngestionError,
    DocumentIngestionNotFound,
    DocumentProcessingFailure,
    RAGDocumentIngestionService,
)

__all__ = [
    "DocumentIngestionConflict",
    "DocumentIngestionError",
    "DocumentIngestionNotFound",
    "DocumentProcessingFailure",
    "RAGDocumentIngestionService",
]
