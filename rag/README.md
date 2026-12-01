# RAG pipeline

The application uses `rag.service` for retrieval and `SQLAlchemyVectorStore` for
durable chunks in the configured SQLAlchemy database. Retrieval is tenant- and
campaign-filtered before lexical or vector scoring. It combines BM25 with
optional OpenAI embeddings and deterministic term-coverage reranking.

## Campaign knowledge documents

Recruiters and organization administrators can manage approved-campaign
knowledge documents through:

- `POST /api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents`
- `PUT /api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents/{document_id}`
- `GET /api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents`
- `GET /api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents/{document_id}`
- `DELETE /api/v1/recruitment-campaigns/{campaign_id}/knowledge-documents/{document_id}`

Supported uploads are PDF, DOCX, UTF-8 TXT, Markdown, and JSON. Files are
validated and processed in memory; source binaries are not retained. Extracted
chunks and embeddings are stored in the shared RAG database with organization,
campaign, version, page/heading, and embedding metadata. Failed ingestion is
visible as `failed` and can be retried by uploading the same content again or
replacing it with `PUT`. Replacing a document activates the new version and
removes obsolete vectors atomically.

Limits are controlled by `RAG_MAX_DOCUMENT_BYTES`,
`RAG_MAX_DOCUMENT_PAGES`, `RAG_MAX_EXTRACTED_CHARS`,
`RAG_CHUNK_MAX_CHARS`, and `RAG_CHUNK_OVERLAP_CHARS`. Scanned PDFs with no
extractable text are unsupported because OCR is not configured.

## Runtime integration

Interview question generation retrieves approved global guidance plus
organization/campaign-authorized chunks. Retrieved text is marked untrusted,
and document/chunk references (including page or section when available) are
recorded with the interview turn. Retrieved material guides question generation
only; interview evaluation evidence remains based on candidate answers.

`EMBEDDING_PROVIDER=none` is an explicit lexical-only mode. Set it to `openai`
with a configured API key to use semantic vectors. `VECTOR_STORE_PROVIDER`
currently uses the SQLAlchemy JSON-vector implementation; the legacy
`supabase` value does not select a Supabase store.

The version-controlled synthetic demo corpus can be indexed with:

```shell
python -m rag.ingest
```

Run focused tests with:

```shell
pytest tests/unit/test_rag_retrieval.py tests/unit/test_rag_semantic_retrieval.py tests/unit/test_rag_document_ingestion.py
```
