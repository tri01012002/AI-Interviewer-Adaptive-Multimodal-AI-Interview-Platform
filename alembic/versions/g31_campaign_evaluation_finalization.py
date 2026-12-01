"""Add campaign lifecycle and interview evaluation finalization state."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g31_campaign_evaluation_finalization"
down_revision: str | Sequence[str] | None = "g30_recruitment_workflow_integration"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("recruitment_campaigns") as batch_op:
        batch_op.add_column(
            sa.Column(
                "lifecycle_state",
                sa.String(length=32),
                server_default="active",
                nullable=False,
            )
        )
        batch_op.add_column(sa.Column("lifecycle_reason", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column("lifecycle_changed_by_user_id", sa.String(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("lifecycle_changed_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("lifecycle_idempotency_key", sa.String(length=128), nullable=True)
        )
        batch_op.add_column(
            sa.Column("lifecycle_request_hash", sa.String(length=64), nullable=True)
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaigns_lifecycle_state",
            "lifecycle_state IN ('active', 'paused', 'cancelled', 'completed')",
        )
    with op.batch_alter_table("interviews") as batch_op:
        batch_op.add_column(
            sa.Column(
                "evaluation_status",
                sa.String(length=32),
                server_default="pending",
                nullable=False,
            )
        )
        batch_op.add_column(
            sa.Column(
                "evaluation_finalized_by_user_id",
                sa.String(),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column(
                "evaluation_finalized_at",
                sa.DateTime(timezone=True),
                nullable=True,
            )
        )
        batch_op.add_column(
            sa.Column("evaluation_finalization_reason", sa.Text(), nullable=True)
        )
        batch_op.create_check_constraint(
            "ck_interviews_evaluation_status",
            "evaluation_status IN ('pending', 'processing', 'completed', "
            "'failed', 'stale', 'finalized')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    has_terminal_campaign = bind.execute(
        sa.text(
            "SELECT 1 FROM recruitment_campaigns "
            "WHERE lifecycle_state IN ('paused', 'cancelled', 'completed') LIMIT 1"
        )
    ).first()
    if has_terminal_campaign:
        raise RuntimeError(
            "Cannot downgrade g31 while campaign lifecycle states require it."
        )
    with op.batch_alter_table("interviews") as batch_op:
        batch_op.drop_constraint(
            "ck_interviews_evaluation_status",
            type_="check",
        )
        batch_op.drop_column("evaluation_finalization_reason")
        batch_op.drop_column("evaluation_finalized_at")
        batch_op.drop_column("evaluation_finalized_by_user_id")
        batch_op.drop_column("evaluation_status")
    with op.batch_alter_table("recruitment_campaigns") as batch_op:
        batch_op.drop_constraint(
            "ck_recruitment_campaigns_lifecycle_state",
            type_="check",
        )
        batch_op.drop_column("lifecycle_request_hash")
        batch_op.drop_column("lifecycle_idempotency_key")
        batch_op.drop_column("lifecycle_changed_at")
        batch_op.drop_column("lifecycle_changed_by_user_id")
        batch_op.drop_column("lifecycle_reason")
        batch_op.drop_column("lifecycle_state")
