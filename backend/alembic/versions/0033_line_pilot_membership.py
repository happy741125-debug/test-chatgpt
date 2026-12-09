"""Persist the last authenticated group join or leave for the LINE pilot."""
import sqlalchemy as sa

from alembic import op

revision: str = "0033_line_pilot_membership"
down_revision: str | None = "0032_ai_cos_job_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "line_pilot_memberships",
        sa.Column("group_id", sa.String(33), primary_key=True),
        sa.Column("event_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("line_pilot_memberships")
