"""Add historical and active candidate CV document versions."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g28_cv_document_versions"
down_revision: str | Sequence[str] | None = "g27_cv_document_intelligence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("candidate_cv_documents") as batch_op:
        batch_op.drop_constraint(
            "uq_candidate_cv_documents_org_application",
            type_="unique",
        )
        batch_op.add_column(
            sa.Column("is_active", sa.Boolean(), server_default="0", nullable=False)
        )
        batch_op.create_unique_constraint(
            "uq_candidate_cv_documents_org_application_version",
            ["organization_id", "application_id", "document_version"],
        )
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE candidate_cv_documents "
            "SET is_active = 1 "
            "WHERE id IN ("
            "SELECT id FROM candidate_cv_documents AS cv "
            "WHERE cv.document_version = "
            "(SELECT MAX(latest.document_version) "
            "FROM candidate_cv_documents AS latest "
            "WHERE latest.organization_id = cv.organization_id "
            "AND latest.application_id = cv.application_id)"
            ")"
        )
    )
    op.create_index(
        "uq_candidate_cv_documents_active",
        "candidate_cv_documents",
        ["organization_id", "application_id"],
        unique=True,
        sqlite_where=sa.text("is_active = 1"),
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index(
        "ix_candidate_cv_documents_application_versions",
        "candidate_cv_documents",
        ["organization_id", "application_id", "document_version"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_candidate_cv_documents_application_versions",
        table_name="candidate_cv_documents",
    )
    op.drop_index(
        "uq_candidate_cv_documents_active",
        table_name="candidate_cv_documents",
    )
    with op.batch_alter_table("candidate_cv_documents") as batch_op:
        batch_op.drop_constraint(
            "uq_candidate_cv_documents_org_application_version",
            type_="unique",
        )
        batch_op.drop_column("is_active")
        batch_op.create_unique_constraint(
            "uq_candidate_cv_documents_org_application",
            ["organization_id", "application_id"],
        )
