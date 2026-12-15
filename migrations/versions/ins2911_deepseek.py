"""Retire the unused provider key. Keep all audit and report history."""

import sqlalchemy as sa
from alembic import op

revision = "ins2911_deepseek"
down_revision = "ins295_recipient"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE organizations IN ACCESS EXCLUSIVE MODE")
    # Fail closed if the owner cannot see every tenant or someone still has a key.
    op.execute("SET LOCAL row_security = off")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM organizations
                       WHERE anthropic_api_key_encrypted IS NOT NULL) THEN
                RAISE EXCEPTION 'Retire stored legacy credentials before migrating';
            END IF;
        END $$
    """)
    op.execute("SET LOCAL row_security = on")
    op.drop_column("organizations", "anthropic_api_key_encrypted")


def downgrade() -> None:
    op.add_column("organizations", sa.Column("anthropic_api_key_encrypted", sa.Text()))
