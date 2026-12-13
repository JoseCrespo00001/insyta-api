"""Enforce project membership alongside existing organization policies."""

from alembic import op

revision = "ins23_project_scope"
down_revision = "ins23_audit_results"
branch_labels = None
depends_on = None

TABLES = (
    "projects",
    "agents",
    "uploads",
    "conversations",
    "messages",
    "evaluations",
    "flows",
    "flow_versions",
    "audits",
    "audit_conversations",
    "message_evaluations",
    "improvements",
    "improvement_conversations",
    "agent_reputation",
    "user_reputation",
    "supervisors",
    "notifications",
)


def upgrade():
    for table in TABLES:
        column = "id" if table == "projects" else "project_id"
        org_notice = "OR project_id IS NULL" if table == "notifications" else ""
        # Restrictive policies intersect all permissive policies, including legacy ones.
        op.execute(f"""
            CREATE POLICY project_membership ON {table} AS RESTRICTIVE FOR ALL
            USING (
                org_id = NULLIF(current_setting('app.current_org', true), '')::uuid
                AND (
                    current_setting('app.allowed_projects', true) = ''
                    OR ({column} <> '00000000-0000-0000-0000-000000000000'::uuid
                        AND {column} = ANY(string_to_array(
                            current_setting('app.allowed_projects', true), ','
                        )::uuid[]))
                    {org_notice}
                )
            )
        """)


def downgrade():
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY project_membership ON {table}")
