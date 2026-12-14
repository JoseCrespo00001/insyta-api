"""Retire uploaded bot graphs. Retain audit evidence, improvements and their links.

Drain old writers first. For nonempty graphs, require a verified backup explicitly.
Downgrade restores an empty schema only. To recover graph data restore the backup.
"""

import sqlalchemy as sa
from alembic import context, op

revision = "ins26_retire_flows"
down_revision = "ins249_invitations"
branch_labels = None
depends_on = None

LINKS = ("audits", "supervisors", "improvements")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "LOCK TABLE audits, supervisors, improvements, flow_versions, flows "
        "IN ACCESS EXCLUSIVE MODE"
    )
    # A tenant-filtered zero is not proof that the tables are empty.
    if context.get_x_argument(as_dictionary=True).get("graphs_backup") != "verified":
        op.execute("SET LOCAL row_security = off")
        op.execute("""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM flows) OR EXISTS (SELECT 1 FROM flow_versions) THEN
                    RAISE EXCEPTION 'Verify a recoverable backup before retiring stored graphs';
                END IF;
            END $$
        """)
        op.execute("SET LOCAL row_security = on")
    # Under an exclusive lock, the table owner can see every tenant only during
    # this transaction. Preserve ordering, verdicts and general coaching advice.
    op.execute("ALTER TABLE audits NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        UPDATE audits SET suggestions = (
            SELECT jsonb_agg(
                CASE WHEN jsonb_typeof(item) = 'object'
                     THEN item - 'node_json' - 'nodeJson' - 'prompt' ELSE item END ORDER BY n
            ) FROM jsonb_array_elements(suggestions) WITH ORDINALITY parts(item, n)
        )
        WHERE jsonb_typeof(suggestions) = 'array'
          AND jsonb_path_exists(suggestions, '$[*] ? (exists(@.node_json) || exists(@.nodeJson) || exists(@.prompt))')
    """)
    op.execute("ALTER TABLE audits FORCE ROW LEVEL SECURITY")
    # Never delete parent rows. The legacy improvement FK cascades to its evidence.
    for table in LINKS:
        op.drop_column(table, "flow_id")
    op.drop_column("improvements", "node_json")
    op.drop_column("improvements", "prompt")
    op.drop_table("flow_versions")
    op.drop_table("flows")


def downgrade() -> None:
    # Existing improvements cannot satisfy the original mandatory FK.
    op.execute("SET LOCAL row_security = off")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM improvements) THEN
                RAISE EXCEPTION 'Restore the backup to recover original improvement links';
            END IF;
        END $$
    """)
    op.execute("SET LOCAL row_security = on")
    op.execute("""
        CREATE TABLE flows (
            public_id varchar(64) NOT NULL CONSTRAINT uq_flows_public_id UNIQUE,
            project_id uuid NOT NULL CONSTRAINT fk_flows_project_id_projects
                REFERENCES projects ON DELETE CASCADE,
            org_id uuid NOT NULL CONSTRAINT fk_flows_org_id_organizations
                REFERENCES organizations ON DELETE CASCADE,
            name varchar(200) NOT NULL, version varchar(32) NOT NULL DEFAULT '1.0',
            flow_json jsonb NOT NULL, flow_metadata jsonb,
            size_bytes bigint NOT NULL DEFAULT 0, agent_count integer NOT NULL DEFAULT 0,
            is_active boolean NOT NULL DEFAULT true,
            id uuid DEFAULT gen_random_uuid() CONSTRAINT pk_flows PRIMARY KEY,
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    for col in ("created_at", "is_active"):
        op.create_index(f"ix_flows_project_id_{col}", "flows", ["project_id", col])
    # Reuse the immutable revision defining version snapshots and its original RLS.
    op.get_context().script.get_revision("e5f6a7b8c9d0").module.upgrade()
    op.execute("ALTER TABLE flows ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE flows FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY org_isolation ON flows USING "
        "(org_id = current_setting('app.current_org', true)::uuid)"
    )
    op.execute(
        "CREATE POLICY project_visibility ON flows USING "
        "(project_id = ANY(string_to_array(current_setting('app.allowed_projects', true), ',')::uuid[]))"
    )
    for table in ("flows", "flow_versions"):
        op.add_column(
            table, sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True)))
        op.create_index(f"ix_{table}_is_deleted", table, ["is_deleted"])
        op.execute(f"""
            CREATE POLICY project_membership ON {table} AS RESTRICTIVE FOR ALL
            USING (
                org_id = NULLIF(current_setting('app.current_org', true), '')::uuid AND (
                    current_setting('app.allowed_projects', true) = ''
                    OR (project_id <> '00000000-0000-0000-0000-000000000000'::uuid
                        AND project_id = ANY(string_to_array(
                            current_setting('app.allowed_projects', true), ','
                        )::uuid[]))
                )
            )
        """)
    for table in LINKS:
        required = table == "improvements"
        op.add_column(table, sa.Column("flow_id", sa.UUID(), nullable=not required))
        op.create_foreign_key(
            f"fk_{table}_flow_id_flows",
            table,
            "flows",
            ["flow_id"],
            ["id"],
            ondelete="CASCADE" if required else "SET NULL",
        )
        op.create_index(f"ix_{table}_flow_id", table, ["flow_id"])
    for col in ("node_json", "prompt"):
        op.add_column("improvements", sa.Column(col, sa.Text()))
