"""Link an accepted invitation to the membership that used it."""

import sqlalchemy as sa
from alembic import op

revision = "ins295_recipient"
down_revision = "ins29_reader"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    # Historical addresses may have been reassigned. Never infer the recipient.
    op.add_column(
        "project_invitations",
        sa.Column(
            "accepted_by_user_id",
            sa.UUID(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("project_invitations", "accepted_by_user_id")
