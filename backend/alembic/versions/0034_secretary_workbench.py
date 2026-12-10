"""Add isolated decision inbox and work item audit."""

import sqlalchemy as sa

from alembic import op

revision: str = "0034_secretary_workbench"
down_revision: str | None = "0033_line_pilot_membership"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workbench_items",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("source_key", sa.String(64), nullable=False),
        sa.Column("source_type", sa.String(12), nullable=False),
        sa.Column("source_label", sa.String(140), nullable=False),
        sa.Column("source_url", sa.String(500), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("title", sa.String(180), nullable=False),
        sa.Column("context", sa.Text(), nullable=False),
        sa.Column("suggested_owner", sa.String(120), nullable=True),
        sa.Column("suggested_due_date", sa.Date(), nullable=True),
        sa.Column("owner_name", sa.String(120), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source_key", name="uq_workbench_items_source_key"),
        sa.CheckConstraint(
            "status IN ('PENDING','OPEN','IN_PROGRESS','BLOCKED','DONE','DISMISSED')",
            name="ck_workbench_item_status",
        ),
        sa.CheckConstraint(
            "(status IN ('PENDING','DISMISSED') AND owner_name IS NULL AND due_date IS NULL)"
            " OR (status NOT IN ('PENDING','DISMISSED') AND owner_name IS NOT NULL)",
            name="ck_workbench_item_assignment",
        ),
        sa.CheckConstraint("version >= 1", name="ck_workbench_item_version"),
    )
    op.create_index(
        "ix_workbench_items_status_updated", "workbench_items", ["status", "updated_at", "id"]
    )
    op.create_table(
        "workbench_decisions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "item_id",
            sa.String(36),
            sa.ForeignKey("workbench_items.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("actor", sa.String(20), nullable=False),
        sa.Column("from_status", sa.String(16), nullable=True),
        sa.Column("to_status", sa.String(16), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("owner_name", sa.String(120), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("item_id", "version", name="uq_workbench_decisions_item_version"),
    )


def downgrade() -> None:
    op.drop_table("workbench_decisions")
    op.drop_index("ix_workbench_items_status_updated", table_name="workbench_items")
    op.drop_table("workbench_items")
