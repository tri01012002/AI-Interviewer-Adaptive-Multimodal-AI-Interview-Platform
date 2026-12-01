"""Add campaign-scoped RAG document lifecycle and chunk provenance."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g23_rag_knowledge_ingestion"
down_revision: str | Sequence[str] | None = "g22_interview_criterion_assessments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "rag_documents",
        sa.Column("page_number", sa.Integer(), nullable=True),
    )
    op.add_column(
        "rag_documents",
        sa.Column("section_heading", sa.String(length=500), nullable=True),
    )
    op.create_table(
        "rag_knowledge_documents",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("campaign_id", sa.String(), nullable=False),
        sa.Column("source_name", sa.String(length=255), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("completed_version", sa.String(length=64), nullable=True),
        sa.Column("parser_version", sa.String(), nullable=False),
        sa.Column(
            "status",
            sa.String(),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status_reason", sa.String(), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedding_model", sa.String(), nullable=True),
        sa.Column("embedding_dimension", sa.Integer(), nullable=True),
        sa.Column("embedding_version", sa.String(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name="ck_rag_knowledge_documents_status",
        ),
        sa.CheckConstraint(
            "chunk_count >= 0",
            name="ck_rag_knowledge_documents_chunk_count",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name="fk_rag_knowledge_documents_created_by_user_id_users",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_rag_knowledge_documents_organization_id_organizations",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "campaign_id"],
            ["recruitment_campaigns.organization_id", "recruitment_campaigns.id"],
            name="fk_rag_knowledge_documents_campaign_org",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "campaign_id",
            "content_sha256",
            name="uq_rag_knowledge_document_campaign_digest",
        ),
    )
    op.create_index(
        "ix_rag_knowledge_documents_campaign",
        "rag_knowledge_documents",
        ["organization_id", "campaign_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_rag_knowledge_documents_campaign",
        table_name="rag_knowledge_documents",
    )
    op.drop_table("rag_knowledge_documents")
    op.drop_column("rag_documents", "section_heading")
    op.drop_column("rag_documents", "page_number")
