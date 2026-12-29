"""An upload's random id is not a search word (INPROOM-359 / story INPROOM-52).

`knowledge_chunks.search_tsv` indexed every item's external id verbatim (INPROOM-211), so that issue keys
and page ids match exactly. An upload's external id is the document's random UUID, which nobody searches
for, and Postgres splits some UUIDs into stray words: `21046e8b-…-b51d-…` gives the number `21046e8`, the
word `b` and hex fragments such as `b51d`. A query with such a word matched a document it has nothing to do
with. Uploads now leave their id out; Jira, Confluence and git items keep theirs. The column is generated,
so it is dropped (with its GIN index) and added again, which recomputes every row.

Revision ID: 0058_upload_ids_not_searched
Revises: 0057_readiness
Create Date: 2026-12-29
"""

from alembic import op

revision = "0058_upload_ids_not_searched"
down_revision = "0057_readiness"
branch_labels = None
depends_on = None


def _tsv(external_id: str) -> str:
    return (
        f"setweight(to_tsvector('simple'::regconfig, title || ' ' || {external_id} || ' ' || context), 'A')"
        " || "
        "setweight(to_tsvector('english'::regconfig, title || ' ' || context), 'A') || "
        "setweight(to_tsvector('english'::regconfig, text), 'B') || "
        "setweight(to_tsvector('simple'::regconfig, text), 'B')"
    )


AFTER = _tsv("CASE WHEN source_kind = 'upload' THEN '' ELSE external_id END")
BEFORE = _tsv("external_id")


def _replace(tsv: str) -> None:
    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_tsv")
    op.execute("ALTER TABLE knowledge_chunks DROP COLUMN search_tsv")
    op.execute(
        f"ALTER TABLE knowledge_chunks ADD COLUMN search_tsv tsvector GENERATED ALWAYS AS ({tsv}) STORED"
    )
    op.execute("CREATE INDEX ix_knowledge_chunks_tsv ON knowledge_chunks USING gin (search_tsv)")


def upgrade() -> None:
    _replace(AFTER)


def downgrade() -> None:
    _replace(BEFORE)
