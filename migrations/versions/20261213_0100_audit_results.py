"""RF-06. Preserve the result of each audit independently of the global evaluation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ins23_audit_results"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL identifies legacy links. Their original per-run scores cannot be inferred.
    op.add_column("audit_conversations", sa.Column("evaluation_snapshot", JSONB()))
    op.alter_column(
        "audit_conversations", "evaluation_snapshot", server_default=sa.text("'{}'::jsonb")
    )


def downgrade() -> None:
    op.drop_column("audit_conversations", "evaluation_snapshot")
