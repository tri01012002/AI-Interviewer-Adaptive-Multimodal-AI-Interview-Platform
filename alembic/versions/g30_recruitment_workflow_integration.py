"""Add terminal candidate application withdrawal and cancellation states."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g30_recruitment_workflow_integration"
down_revision: str | Sequence[str] | None = "g29_candidate_communication_lifecycle"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("recruitment_applications") as batch_op:
        batch_op.drop_constraint(
            "ck_recruitment_applications_status",
            type_="check",
        )
        batch_op.create_check_constraint(
            "ck_recruitment_applications_status",
            "status IN ('pending', 'running', 'retryable_failure', "
            "'needs_review', 'needs_attention', 'failed', 'withdrawn', 'cancelled')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    terminal_application = bind.execute(
        sa.text(
            "SELECT 1 FROM recruitment_applications "
            "WHERE status IN ('withdrawn', 'cancelled') LIMIT 1"
        )
    ).first()
    if terminal_application:
        raise RuntimeError(
            "Cannot downgrade g30 while withdrawn or cancelled applications exist."
        )
    with op.batch_alter_table("recruitment_applications") as batch_op:
        batch_op.drop_constraint(
            "ck_recruitment_applications_status",
            type_="check",
        )
        batch_op.create_check_constraint(
            "ck_recruitment_applications_status",
            "status IN ('pending', 'running', 'retryable_failure', "
            "'needs_review', 'needs_attention', 'failed')",
        )
