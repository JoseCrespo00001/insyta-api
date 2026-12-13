"""Human reviews per audit conversation. No backfill or writes on GET."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "ins23_reviews"
down_revision = "ins23_project_scope"
branch_labels = None
depends_on = None


def _scope():
    return (
        sa.Column(
            "org_id",
            sa.UUID(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.UUID(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )


def upgrade() -> None:
    op.create_table(
        "review_boards",
        sa.Column(
            "audit_id", sa.UUID(), sa.ForeignKey("audits.id", ondelete="CASCADE"), primary_key=True
        ),
        *_scope(),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("reviewer_ids", ARRAY(sa.String(64)), nullable=False),
    )
    op.create_table(
        "review_cards",
        sa.Column(
            "link_id",
            sa.UUID(),
            sa.ForeignKey("audit_conversations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *_scope(),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(8), nullable=False),
        sa.Column("started", sa.Boolean(), nullable=False),
        sa.Column("assignee_id", sa.String(64), sa.ForeignKey("users.public_id")),
        sa.CheckConstraint("stage IN ('todo','doing','done')", name="review_stage"),
        sa.CheckConstraint("stage = 'todo' OR started", name="review_started"),
    )
    op.create_table(
        "review_entries",
        sa.Column(
            "link_id",
            sa.UUID(),
            sa.ForeignKey("review_cards.link_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("version", sa.Integer(), primary_key=True),
        *_scope(),
        sa.Column("author_id", sa.String(64), nullable=False),
        sa.Column("author_name", sa.String(200), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("from_id", sa.String(64)),
        sa.Column("to_id", sa.String(64)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("(from_id IS NULL) = (to_id IS NULL)", name="review_recovery"),
    )
    for table in ("review_boards", "review_cards", "review_entries"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        # PostgreSQL applies USING to WITH CHECK as well when omitted.
        op.execute(
            f"CREATE POLICY review_access ON {table} USING ("
            "org_id = NULLIF(current_setting('app.current_org', true), '')::uuid AND ("
            "current_setting('app.allowed_projects', true) = '' OR "
            "project_id <> '00000000-0000-0000-0000-000000000000'::uuid AND project_id = ANY(string_to_array(current_setting('app.allowed_projects', true), ',')::uuid[])"
            "))"
        )


def downgrade() -> None:
    op.drop_table("review_entries")
    op.drop_table("review_cards")
    op.drop_table("review_boards")
