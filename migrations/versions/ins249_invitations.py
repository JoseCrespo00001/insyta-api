"""Per-organization memberships and project-scoped one-time invitations."""

import sqlalchemy as sa
from alembic import op

revision = "ins249_invitations"
down_revision = "ins23_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users", sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.true())
    )
    op.create_index(
        "uq_users_primary_identity",
        "users",
        ["supabase_user_id"],
        unique=True,
        postgresql_where=sa.text("is_primary"),
    )
    for key in ("email", "supabase_user_id"):
        op.create_unique_constraint(f"uq_users_org_id_{key}", "users", ["org_id", key])
        op.drop_constraint(f"uq_users_{key}", "users", type_="unique")
    op.create_table(
        "project_invitations",
        sa.Column("id", sa.UUID(), primary_key=True),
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
        sa.Column(
            "inviter_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_project_invitations_project_id_email", "project_invitations", ["project_id", "email"]
    )
    op.execute("ALTER TABLE project_invitations ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE project_invitations FORCE ROW LEVEL SECURITY")
    # Admin mode requires both an organization and a revalidated admin identity.
    op.execute("""
        CREATE POLICY invitations_admin ON project_invitations USING (
          org_id = NULLIF(current_setting('app.current_org', true), '')::uuid
          AND EXISTS (SELECT 1 FROM users u WHERE u.org_id=project_invitations.org_id
            AND u.supabase_user_id=current_setting('app.invitation_admin', true)
            AND u.role IN ('owner','admin'))
        )
    """)
    for action in ("SELECT", "UPDATE"):
        op.execute(f"""
            CREATE POLICY invitation_{action.lower()} ON project_invitations FOR {action}
            USING (token_hash = current_setting('app.invitation_hash', true))
        """)
    # GoTrue may create its auth schema after the application migrations. Expose
    # only an exact identity/email match, never access to the auth table itself.
    op.execute("""
        CREATE FUNCTION public.insyta_email_confirmed(subject text, address text)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        BEGIN
          IF to_regclass('auth.users') IS NULL THEN RETURN false; END IF;
          RETURN EXISTS (
            SELECT 1 FROM auth.users u WHERE u.id::text=subject
            AND lower(u.email)=lower(address) AND u.email_confirmed_at IS NOT NULL
          );
        END $$;
    """)
    op.execute("REVOKE ALL ON FUNCTION public.insyta_email_confirmed(text,text) FROM PUBLIC")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='insyta_app') THEN
            GRANT SELECT, INSERT, UPDATE ON project_invitations TO insyta_app;
            GRANT EXECUTE ON FUNCTION public.insyta_email_confirmed(text,text) TO insyta_app;
          END IF;
        END $$;
    """)


def downgrade() -> None:
    # Fail before dropping anything when a legacy uniqueness rule cannot be restored.
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM users GROUP BY supabase_user_id HAVING count(*)>1)
             OR EXISTS (SELECT 1 FROM users GROUP BY email HAVING count(*)>1)
          THEN RAISE EXCEPTION 'Resolve multiple memberships before downgrading';
          END IF;
        END $$;
    """)
    for key in ("email", "supabase_user_id"):
        op.create_unique_constraint(f"uq_users_{key}", "users", [key])
        op.drop_constraint(f"uq_users_org_id_{key}", "users", type_="unique")
    op.drop_index("uq_users_primary_identity", table_name="users")
    op.drop_column("users", "is_primary")
    op.drop_table("project_invitations")
    op.execute("DROP FUNCTION public.insyta_email_confirmed(text,text)")
