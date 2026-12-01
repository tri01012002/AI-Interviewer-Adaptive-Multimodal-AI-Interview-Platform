"""Persist offline-safe interview scheduling notification intents."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g26_interview_schedule_notification_outbox"
down_revision: str | Sequence[str] | None = "g25_campaign_workflow_registry"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "interview_schedule_notification_outbox",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("schedule_id", sa.String(), nullable=False),
        sa.Column("event_id", sa.String(), nullable=False),
        sa.Column("notification_type", sa.String(length=64), nullable=False),
        sa.Column("recipient_role", sa.String(length=16), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="pending",
            nullable=False,
        ),
        sa.Column(
            "payload_json",
            sa.Text(),
            server_default="{}",
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "notification_type IN ('interview_invitation', "
            "'slot_selection_confirmation', 'appointment_confirmation', "
            "'cancellation', 'expiration', 'reschedule')",
            name="ck_interview_schedule_notification_type",
        ),
        sa.CheckConstraint(
            "recipient_role IN ('candidate', 'recruiter')",
            name="ck_interview_schedule_notification_recipient",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'recorded_offline', 'suppressed_erased')",
            name="ck_interview_schedule_notification_status",
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["interview_schedule_events.id"],
            name="fk_interview_schedule_notification_event",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "schedule_id"],
            ["interview_schedules.organization_id", "interview_schedules.id"],
            name="fk_interview_schedule_notification_schedule",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key",
            name="uq_interview_schedule_notification_idempotency",
        ),
        sa.UniqueConstraint(
            "event_id",
            "recipient_role",
            name="uq_interview_schedule_notification_event_recipient",
        ),
    )
    op.create_index(
        "ix_interview_schedule_notification_dispatch",
        "interview_schedule_notification_outbox",
        ["status", "created_at"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    has_notification_intents = bind.execute(
        sa.text(
            "SELECT 1 FROM interview_schedule_notification_outbox LIMIT 1"
        )
    ).first()
    if has_notification_intents:
        raise RuntimeError(
            "Cannot downgrade g26 while scheduling notification intents exist."
        )
    op.drop_index(
        "ix_interview_schedule_notification_dispatch",
        table_name="interview_schedule_notification_outbox",
    )
    op.drop_table("interview_schedule_notification_outbox")
