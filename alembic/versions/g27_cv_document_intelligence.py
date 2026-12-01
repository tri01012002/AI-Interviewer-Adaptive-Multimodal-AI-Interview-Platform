"""Add candidate CV document intelligence processing metadata."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g27_cv_document_intelligence"
down_revision: str | Sequence[str] | None = "g26_interview_schedule_notification_outbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("candidate_cv_documents") as batch_op:
        batch_op.drop_constraint(
            "ck_candidate_cv_documents_parse_status",
            type_="check",
        )
        batch_op.add_column(
            sa.Column("document_version", sa.Integer(), server_default="1", nullable=False)
        )
        batch_op.add_column(
            sa.Column("retry_count", sa.Integer(), server_default="0", nullable=False)
        )
        batch_op.add_column(sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(
            sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "ocr_status",
                sa.String(),
                server_default="not_applicable",
                nullable=False,
            )
        )
        batch_op.add_column(sa.Column("ocr_provider_name", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("ocr_provider_version", sa.String(), nullable=True))
        batch_op.add_column(sa.Column("ocr_confidence", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("page_count", sa.Integer(), nullable=True))
        batch_op.create_check_constraint(
            "ck_candidate_cv_documents_parse_status",
            "parse_status IN ('pending', 'queued', 'processing', 'ocr_required', "
            "'partially_processed', 'parsed', 'failed', 'cancelled')",
        )
    op.create_index(
        "ix_candidate_cv_documents_dispatch",
        "candidate_cv_documents",
        ["parse_status", "document_version", "processing_started_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_candidate_cv_documents_dispatch",
        table_name="candidate_cv_documents",
    )
    with op.batch_alter_table("candidate_cv_documents") as batch_op:
        batch_op.drop_constraint(
            "ck_candidate_cv_documents_parse_status",
            type_="check",
        )
        batch_op.drop_column("page_count")
        batch_op.drop_column("ocr_confidence")
        batch_op.drop_column("ocr_provider_version")
        batch_op.drop_column("ocr_provider_name")
        batch_op.drop_column("ocr_status")
        batch_op.drop_column("processing_started_at")
        batch_op.drop_column("queued_at")
        batch_op.drop_column("retry_count")
        batch_op.drop_column("document_version")
        batch_op.create_check_constraint(
            "ck_candidate_cv_documents_parse_status",
            "parse_status IN ('pending', 'parsed', 'failed')",
        )
