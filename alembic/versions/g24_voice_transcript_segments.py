"""Persist provider-supplied voice transcript timing per interview turn."""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "g24_voice_transcript_segments"
down_revision: str | Sequence[str] | None = "g23_rag_knowledge_ingestion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "interview_turns",
        sa.Column("transcript_segments_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("interview_turns", "transcript_segments_json")
