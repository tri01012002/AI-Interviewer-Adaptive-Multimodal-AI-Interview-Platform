"""Persist resumable campaign cancellation propagation."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g32_campaign_cancellation_propagation"
down_revision: str | Sequence[str] | None = "g31_campaign_evaluation_finalization"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("candidate_communications") as batch_op:
        batch_op.drop_constraint(
            "ck_candidate_communications_delivery_status",
            type_="check",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_delivery_status",
            "delivery_status IS NULL OR delivery_status IN ('simulated', 'accepted', "
            "'sent', 'delivered', 'bounced', 'permanent_failure', 'unknown')",
        )
    with op.batch_alter_table("recruitment_campaigns") as batch_op:
        batch_op.add_column(sa.Column("cancellation_propagation_status", sa.String(16)))
        batch_op.add_column(sa.Column("cancellation_propagation_phase", sa.String(24)))
        batch_op.add_column(sa.Column("cancellation_propagation_cursor", sa.String()))
        batch_op.add_column(
            sa.Column(
                "cancellation_propagation_attempt_count",
                sa.Integer(),
                server_default="0",
                nullable=False,
            )
        )
        batch_op.add_column(sa.Column("cancellation_propagation_lease_token", sa.String()))
        batch_op.add_column(
            sa.Column(
                "cancellation_propagation_lease_expires_at",
                sa.DateTime(timezone=True),
            )
        )
        batch_op.add_column(
            sa.Column("cancellation_propagation_available_at", sa.DateTime(timezone=True))
        )
        batch_op.add_column(
            sa.Column("cancellation_propagation_error_code", sa.String(64))
        )
        batch_op.add_column(
            sa.Column(
                "cancellation_propagation_completed_at",
                sa.DateTime(timezone=True),
            )
        )
        batch_op.add_column(
            sa.Column(
                "cancellation_propagation_updated_at",
                sa.DateTime(timezone=True),
            )
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaigns_cancellation_status",
            "cancellation_propagation_status IS NULL OR "
            "cancellation_propagation_status IN "
            "('pending', 'processing', 'completed', 'failed')",
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaigns_cancellation_phase",
            "cancellation_propagation_phase IS NULL OR "
            "cancellation_propagation_phase IN "
            "('applications', 'cv_documents', 'interviews', 'communications', "
            "'availability', 'schedules', 'executions', 'execution_steps', 'completed')",
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaigns_cancellation_attempts",
            "cancellation_propagation_attempt_count >= 0",
        )
    op.create_index(
        "ix_recruitment_campaigns_cancellation_dispatch",
        "recruitment_campaigns",
        [
            "lifecycle_state",
            "cancellation_propagation_status",
            "cancellation_propagation_available_at",
            "cancellation_propagation_lease_expires_at",
        ],
    )


def downgrade() -> None:
    bind = op.get_bind()
    accepted_messages = bind.execute(
        sa.text(
            "SELECT 1 FROM candidate_communications "
            "WHERE delivery_status = 'accepted' LIMIT 1"
        )
    ).first()
    if accepted_messages:
        raise RuntimeError(
            "Cannot downgrade g32 while provider-accepted communications are recorded."
        )
    unfinished = bind.execute(
        sa.text(
            "SELECT 1 FROM recruitment_campaigns "
            "WHERE cancellation_propagation_status IN "
            "('pending', 'processing', 'failed') LIMIT 1"
        )
    ).first()
    if unfinished:
        raise RuntimeError(
            "Cannot downgrade g32 while campaign cancellation propagation is unfinished."
        )
    op.drop_index(
        "ix_recruitment_campaigns_cancellation_dispatch",
        table_name="recruitment_campaigns",
    )
    with op.batch_alter_table("recruitment_campaigns") as batch_op:
        batch_op.drop_constraint(
            "ck_recruitment_campaigns_cancellation_attempts",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_recruitment_campaigns_cancellation_phase",
            type_="check",
        )
        batch_op.drop_constraint(
            "ck_recruitment_campaigns_cancellation_status",
            type_="check",
        )
        batch_op.drop_column("cancellation_propagation_updated_at")
        batch_op.drop_column("cancellation_propagation_completed_at")
        batch_op.drop_column("cancellation_propagation_error_code")
        batch_op.drop_column("cancellation_propagation_available_at")
        batch_op.drop_column("cancellation_propagation_lease_expires_at")
        batch_op.drop_column("cancellation_propagation_lease_token")
        batch_op.drop_column("cancellation_propagation_attempt_count")
        batch_op.drop_column("cancellation_propagation_cursor")
        batch_op.drop_column("cancellation_propagation_phase")
        batch_op.drop_column("cancellation_propagation_status")
    with op.batch_alter_table("candidate_communications") as batch_op:
        batch_op.drop_constraint(
            "ck_candidate_communications_delivery_status",
            type_="check",
        )
        batch_op.create_check_constraint(
            "ck_candidate_communications_delivery_status",
            "delivery_status IS NULL OR delivery_status IN ('simulated', 'sent', "
            "'delivered', 'bounced', 'permanent_failure', 'unknown')",
        )
