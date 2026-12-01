"""Extend campaign executions with versioned registered workflows."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g25_campaign_workflow_registry"
down_revision: str | Sequence[str] | None = "g24_voice_transcript_segments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_EXECUTION_STATUSES = (
    "'pending', 'running', 'waiting_for_approval', 'completed', "
    "'awaiting_progress', 'retryable_failure', 'needs_attention', "
    "'paused', 'failed', 'cancelled'"
)
_STEP_STATUSES = (
    "'pending', 'running', 'completed', 'retryable_failure', "
    "'needs_attention', 'failed', 'cancelled', 'skipped'"
)


def upgrade() -> None:
    with op.batch_alter_table("recruitment_campaign_executions") as batch_op:
        batch_op.drop_constraint(
            "uq_recruitment_campaign_execution_campaign", type_="unique"
        )
        batch_op.drop_constraint(
            "ck_recruitment_campaign_executions_status", type_="check"
        )
        batch_op.add_column(
            sa.Column(
                "workflow_type",
                sa.String(),
                nullable=False,
                server_default="campaign_lifecycle",
            )
        )
        batch_op.add_column(
            sa.Column(
                "workflow_version",
                sa.Integer(),
                nullable=False,
                server_default="1",
            )
        )
        batch_op.add_column(sa.Column("idempotency_key", sa.String(), nullable=True))
        batch_op.add_column(
            sa.Column("approval_reference_json", sa.Text(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("correlation_id", sa.String(length=128), nullable=True)
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaign_executions_status",
            f"status IN ({_EXECUTION_STATUSES})",
        )

    op.execute(
        "UPDATE recruitment_campaign_executions "
        "SET idempotency_key = 'campaign-lifecycle:' || campaign_id "
        "WHERE workflow_type = 'campaign_lifecycle'"
    )
    with op.batch_alter_table("recruitment_campaign_executions") as batch_op:
        batch_op.create_unique_constraint(
            "uq_recruitment_campaign_execution_idempotency", ["idempotency_key"]
        )
    op.create_index(
        "ix_recruitment_campaign_executions_workflow_dispatch",
        "recruitment_campaign_executions",
        ["workflow_type", "status", "available_at", "lease_expires_at"],
    )

    with op.batch_alter_table("recruitment_campaign_execution_steps") as batch_op:
        batch_op.drop_constraint(
            "ck_recruitment_campaign_execution_steps_status", type_="check"
        )
        batch_op.add_column(
            sa.Column("step_order", sa.Integer(), nullable=False, server_default="0")
        )
        batch_op.add_column(
            sa.Column(
                "dependencies_json",
                sa.Text(),
                nullable=False,
                server_default="[]",
            )
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaign_execution_steps_status",
            f"status IN ({_STEP_STATUSES})",
        )


def downgrade() -> None:
    bind = op.get_bind()
    has_registered_workflows = bind.execute(
        sa.text(
            "SELECT 1 FROM recruitment_campaign_executions "
            "WHERE workflow_type <> 'campaign_lifecycle' LIMIT 1"
        )
    ).first()
    has_new_execution_status = bind.execute(
        sa.text(
            "SELECT 1 FROM recruitment_campaign_executions "
            "WHERE status IN ('paused', 'failed', 'cancelled') LIMIT 1"
        )
    ).first()
    has_new_step_status = bind.execute(
        sa.text(
            "SELECT 1 FROM recruitment_campaign_execution_steps "
            "WHERE status IN ('failed', 'cancelled', 'skipped') LIMIT 1"
        )
    ).first()
    if has_registered_workflows or has_new_execution_status or has_new_step_status:
        raise RuntimeError(
            "Cannot downgrade g25 while registered workflows or g25-only statuses exist."
        )

    with op.batch_alter_table("recruitment_campaign_execution_steps") as batch_op:
        batch_op.drop_constraint(
            "ck_recruitment_campaign_execution_steps_status", type_="check"
        )
        batch_op.create_check_constraint(
            "ck_recruitment_campaign_execution_steps_status",
            "status IN ('pending', 'running', 'completed', 'retryable_failure', "
            "'needs_attention')",
        )
        batch_op.drop_column("dependencies_json")
        batch_op.drop_column("step_order")

    op.drop_index(
        "ix_recruitment_campaign_executions_workflow_dispatch",
        table_name="recruitment_campaign_executions",
    )
    with op.batch_alter_table("recruitment_campaign_executions") as batch_op:
        batch_op.drop_constraint(
            "uq_recruitment_campaign_execution_idempotency", type_="unique"
        )
        batch_op.drop_constraint(
            "ck_recruitment_campaign_executions_status", type_="check"
        )
        batch_op.drop_column("correlation_id")
        batch_op.drop_column("approval_reference_json")
        batch_op.drop_column("idempotency_key")
        batch_op.drop_column("workflow_version")
        batch_op.drop_column("workflow_type")
        batch_op.create_check_constraint(
            "ck_recruitment_campaign_executions_status",
            "status IN ('pending', 'running', 'waiting_for_approval', 'completed', "
            "'awaiting_progress', 'retryable_failure', 'needs_attention')",
        )
        batch_op.create_unique_constraint(
            "uq_recruitment_campaign_execution_campaign", ["campaign_id"]
        )
