"""Persist evidence-grounded interview criterion assessments and reviews."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g22_interview_criterion_assessments"
down_revision: str | Sequence[str] | None = "g21_candidate_legal_hold"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_STATUSES = (
    "'meets', 'partially_meets', 'does_not_meet', "
    "'insufficient_evidence', 'not_applicable'"
)


def upgrade() -> None:
    with op.batch_alter_table("interview_assessments") as batch_op:
        batch_op.alter_column(
            "score",
            existing_type=sa.Integer(),
            existing_nullable=False,
            nullable=True,
        )

    op.create_table(
        "interview_criterion_assessments",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("interview_id", sa.String(), nullable=False),
        sa.Column("turn_id", sa.String(), nullable=False),
        sa.Column("question_id", sa.String(), nullable=True),
        sa.Column("criterion_id", sa.String(), nullable=False),
        sa.Column("criterion_name", sa.String(), nullable=False),
        sa.Column("assessment_status", sa.String(), nullable=False),
        sa.Column("evidence_json", sa.Text(), server_default="[]", nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.Column(
            "evidence_verification_status",
            sa.String(),
            server_default="unverified",
            nullable=False,
        ),
        sa.Column("limitations_json", sa.Text(), server_default="[]", nullable=False),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("evaluator_type", sa.String(), nullable=False),
        sa.Column("evaluator_version", sa.String(), nullable=False),
        sa.Column("reviewed_status", sa.String(), nullable=True),
        sa.Column("review_reason", sa.Text(), nullable=True),
        sa.Column("reviewed_by_user_id", sa.String(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"assessment_status IN ({_STATUSES})",
            name="ck_interview_criterion_assessment_status",
        ),
        sa.CheckConstraint(
            f"reviewed_status IS NULL OR reviewed_status IN ({_STATUSES})",
            name="ck_interview_criterion_reviewed_status",
        ),
        sa.ForeignKeyConstraint(
            ["interview_id"],
            ["interviews.id"],
            name="fk_interview_criterion_assessments_interview",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["interview_turns.id"],
            name="fk_interview_criterion_assessments_turn",
        ),
        sa.ForeignKeyConstraint(
            ["question_id"],
            ["interview_questions.id"],
            name="fk_interview_criterion_assessments_question",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by_user_id"],
            ["users.id"],
            name="fk_interview_criterion_assessments_reviewer",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "interview_id",
            "turn_id",
            "criterion_id",
            name="uq_interview_criterion_assessment_turn",
        ),
    )
    op.create_index(
        "ix_interview_criterion_assessments_interview_id",
        "interview_criterion_assessments",
        ["interview_id"],
    )
    op.create_index(
        "ix_interview_criterion_assessments_turn_id",
        "interview_criterion_assessments",
        ["turn_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_interview_criterion_assessments_turn_id",
        table_name="interview_criterion_assessments",
    )
    op.drop_index(
        "ix_interview_criterion_assessments_interview_id",
        table_name="interview_criterion_assessments",
    )
    op.drop_table("interview_criterion_assessments")
    op.execute(
        "UPDATE interview_assessments SET score = 0 WHERE score IS NULL"
    )
    with op.batch_alter_table("interview_assessments") as batch_op:
        batch_op.alter_column(
            "score",
            existing_type=sa.Integer(),
            existing_nullable=True,
            nullable=False,
        )
