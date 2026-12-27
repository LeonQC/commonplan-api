"""Run after each API migration, using the product schema owner."""
import os

import psycopg
from psycopg import sql


with psycopg.connect(os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://")) as conn:
    if os.environ.get("ENABLE_CDC") == "true":
        conn.execute("GRANT SELECT ON public.outbox_events TO commonplan_cdc")
        if not conn.execute("SELECT 1 FROM pg_publication WHERE pubname='commonplan_outbox_publication'").fetchone():
            conn.execute("CREATE PUBLICATION commonplan_outbox_publication FOR TABLE public.outbox_events WITH (publish = 'insert')")
        tables = conn.execute("""
            SELECT schemaname, tablename FROM pg_publication_tables
            WHERE pubname = 'commonplan_outbox_publication'
        """).fetchall()
        if tables != [("public", "outbox_events")]:
            raise SystemExit("Unexpected publication scope; refusing to start CDC.")
    conn.execute("GRANT SELECT, INSERT, UPDATE ON browser_auth_sessions TO commonplan_bff")
    tables = conn.execute("""
        SELECT tablename FROM pg_tables WHERE schemaname = 'public'
        AND (tablename LIKE 'knowledge_%' OR tablename IN (
            'users', 'workspaces', 'workspace_memberships',
            'teams', 'team_memberships', 'issues', 'projects',
            'issue_comments', 'project_updates', 'issue_attachments', 'project_attachments',
            'file_assets', 'embedding_profiles', 'document_pages'
        )) AND tablename <> 'knowledge_index_jobs'
    """).fetchall()
    for (table,) in tables:
        conn.execute(sql.SQL("GRANT SELECT ON {} TO commonplan_rag").format(sql.Identifier(table)))
