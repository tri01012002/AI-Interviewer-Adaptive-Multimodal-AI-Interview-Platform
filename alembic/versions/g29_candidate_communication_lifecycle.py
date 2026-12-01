"""Complete candidate communication lifecycle and approved snapshots."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g29_candidate_communication_lifecycle"
down_revision: str | Sequence[str] | None = "g28_cv_document_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("candidate_communications") as batch_op:
        batch_op.drop_constraint(
            "ck_candidate_communications_template_type",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_candidate_communications_status",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_candidate_communications_delivery_status",
            type_="check",
        )
        batch_op.add_column(sa.Column("approved_subject", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("approved_body", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("approved_snapshot_json", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("rejection_reason", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("candidate_response_status", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("candidate_response_note", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("candidate_response_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_check_constraint(
            "ck_candidate_communications_template_type",
            "template_type IN ('interview_invitation', 'additional_information_request', "
            "'status_update', 'rejection_notification', 'interview_confirmation', "
            "'interview_reschedule', 'interview_cancellation', 'interview_completion')",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_status",
            "status IN ('draft', 'awaiting_approval', 'approved', 'rejected', 'sending', "
            "'sent', 'delivered', 'retryable_failure', 'needs_attention', 'cancelled', "
            "'simulated')",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_delivery_status",
            "delivery_status IS NULL OR delivery_status IN ('simulated', 'sent', 'delivered', "
            "'bounced', 'permanent_failure', 'unknown')",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_candidate_response",
            "candidate_response_status IS NULL OR candidate_response_status IN "
            "('acknowledged', 'accepted', 'declined', 'reschedule_requested')",
        )
    op.create_index(
        "ix_candidate_communications_candidate_response",
        "candidate_communications",
        ["organization_id", "application_id", "candidate_response_status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_candidate_communications_candidate_response",
        table_name="candidate_communications",
    )
    with op.batch_alter_table("candidate_communications") as batch_op:
        batch_op.drop_constraint(
            "ck_candidate_communications_candidate_response",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_candidate_communications_template_type",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_candidate_communications_status",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_candidate_communications_delivery_status",
            type_="check",
        )
        batch_op.drop_column("candidate_response_at")
        batch_op.drop_column("candidate_response_note")
        batch_op.drop_column("candidate_response_status")
        batch_op.drop_column("rejection_reason")
        batch_op.drop_column("approved_snapshot_json")
        batch_op.drop_column("approved_body")
        batch_op.drop_column("approved_subject")
        batch_op.create_check_constraint(
            "ck_candidate_communications_template_type",
            "template_type IN ('interview_invitation', 'additional_information_request', "
            "'status_update', 'rejection_notification')",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_status",
            "status IN ('draft', 'awaiting_approval', 'approved', 'sending', 'sent', "
            "'retryable_failure', 'needs_attention', 'cancelled', 'simulated')",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_delivery_status",
            "delivery_status IS NULL OR delivery_status IN ('simulated', 'sent', 'unknown')",
        )
