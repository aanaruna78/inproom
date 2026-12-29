"""Independent INPROOM-359 migration QA: populated rows and retained source IDs."""

import json
import uuid

import pytest
from alembic import command
from sqlalchemy import create_engine, text

from app.db_schema import knowledge_chunks
from tests import test_rls_integration as rls

scratch_database = rls.scratch_database

pytestmark = pytest.mark.integration
UUID_WORDS = "21046e8b-5275-4133-b51d-a3954e112d70"


def test_existing_rows_are_recomputed_and_source_ids_remain_searchable(scratch_database):
    cfg = rls._alembic(scratch_database)
    command.upgrade(cfg, "0057_readiness")
    engine = create_engine(scratch_database)
    ids = {key: uuid.uuid4() for key in ("t", "w", "p")}
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO tenants (id,name) VALUES (:t,'qa359')"), ids)
            conn.execute(
                text(
                    "INSERT INTO workspaces (id,tenant_id,slug,name,created_by) "
                    "VALUES (:w,:t,'qa359','QA359','seed')"
                ),
                ids,
            )
            conn.execute(
                text(
                    "INSERT INTO projects (id,tenant_id,workspace_id,key,name,mode,status,owner_id) "
                    "VALUES (:p,:t,:w,'QA359','QA359','NEW','ACTIVE','seed')"
                ),
                ids,
            )
            for kind in ("upload", "jira", "confluence", "git"):
                conn.execute(
                    text(
                        "INSERT INTO knowledge_chunks "
                        "(tenant_id,project_id,derivative_id,revision_id,object_id,source_kind,source_id,"
                        "external_id,seq,ordinal,text,tokens,sha256,title,context) "
                        "VALUES (:t,:p,:d,:r,:o,:kind,:s,:external,1,0,'Invoice wording',2,'qa359',"
                        "'Titlemarker','Contextmarker')"
                    ),
                    {
                        **ids,
                        **{k: uuid.uuid4() for k in ("d", "r", "o", "s")},
                        "kind": kind,
                        "external": UUID_WORDS,
                    },
                )

        def snapshot():
            with engine.connect() as conn:
                return (
                    conn.execute(text("SELECT to_jsonb(k)-'search_tsv' FROM knowledge_chunks k ORDER BY id"))
                    .scalars()
                    .all()
                )

        def check(stage, upload_matches):
            with engine.connect() as conn:
                for word in ("b", "b51d", "a3954e112d70", UUID_WORDS):
                    matches = dict(
                        conn.execute(
                            text(
                                "SELECT source_kind, search_tsv @@ plainto_tsquery('simple',:word) "
                                "FROM knowledge_chunks"
                            ),
                            {"word": word},
                        ).all()
                    )
                    assert matches == {
                        "upload": upload_matches,
                        "jira": True,
                        "confluence": True,
                        "git": True,
                    }, (stage, word, matches)
                for word in ("Invoice", "Titlemarker", "Contextmarker"):
                    assert (
                        conn.execute(
                            text(
                                "SELECT bool_and(search_tsv @@ plainto_tsquery('simple',:word)) "
                                "FROM knowledge_chunks"
                            ),
                            {"word": word},
                        ).scalar()
                        is True
                    ), (stage, word)
                assert (
                    conn.execute(
                        text(
                            "SELECT i.indisvalid AND i.indisready FROM pg_index i "
                            "JOIN pg_class c ON c.oid=i.indexrelid WHERE c.relname='ix_knowledge_chunks_tsv'"
                        )
                    ).scalar()
                    is True
                )
                expression_matches = conn.execute(
                    text(
                        "SELECT bool_and(search_tsv = ("
                        + str(knowledge_chunks.c.search_tsv.computed.sqltext)
                        + ")) FROM knowledge_chunks"
                    )
                ).scalar()
                if not upload_matches:
                    assert expression_matches is True
            print(
                "QA359_MIGRATION "
                + json.dumps(
                    {
                        "stage": stage,
                        "upload_id_matches": upload_matches,
                        "other_source_ids_match": True,
                        "content_title_context_match": True,
                        "gin_valid": True,
                    }
                )
            )

        original = snapshot()
        check("0057 populated baseline", True)
        command.upgrade(cfg, "head")
        assert snapshot() == original
        check("0058 existing rows recomputed", False)
        command.downgrade(cfg, "0057_readiness")
        assert snapshot() == original
        check("0057 downgrade restores matching", True)
        command.upgrade(cfg, "head")
        assert snapshot() == original
        check("0058 re-upgrade", False)
    finally:
        engine.dispose()
