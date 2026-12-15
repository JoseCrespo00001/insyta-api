"""Allow read-only project access without changing existing memberships."""

from alembic import op

revision = "ins29_reader"
down_revision = "ins26_retire_flows"
branch_labels = None
depends_on = None


def _replace_role_check(condition: str) -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    name = op.f("ck_users_user_role_enum")
    op.drop_constraint(name, "users", type_="check")
    op.create_check_constraint(name, "users", condition)


def upgrade() -> None:
    _replace_role_check("role IN ('owner','admin','editor','member','viewer','reader')")


def downgrade() -> None:
    # PostgreSQL rejects this transaction while readers exist. Never promote them.
    _replace_role_check("role IN ('owner','admin','editor','member','viewer')")
