"""INPROOM-359 (story INPROOM-52): an upload's random id is not a search word.

An upload's external id is the document's UUID. Indexed verbatim, Postgres splits some UUIDs into stray
words: `21046e8b-…-b51d-…` gives the number `21046e8` and the word `b`, plus hex fragments such as `b51d`.
A query with such a word then matched a document it has nothing to do with: a story titled "Cycle B" was
sent to the model with refunds.md as its evidence, about one run in twenty. The ids of Jira issues and
Confluence pages stay searchable: people do search for those.
"""

import uuid
from types import SimpleNamespace

import pytest

from app.modules import documents
from tests import test_confluence_sources_integration as conf
from tests.test_document_api_integration import drain
from tests.test_documents_integration import upload
from tests.test_knowledge_retrieve_integration import retrieve

pytestmark = pytest.mark.integration
env, selected = conf.env, conf.selected
SPLITS = uuid.UUID("21046e8b-5275-4133-b51d-a3954e112d70")  # gives the words b, b51d and a3954e112d70


def pin(monkeypatch, *ids):
    """The next uploads get these document ids, in order."""
    queue = list(reversed(ids))
    monkeypatch.setattr(documents, "uuid", SimpleNamespace(uuid4=queue.pop, UUID=uuid.UUID))


def titles(e, query):
    return [h["title"] for h in retrieve(e, query)["items"]]


@pytest.mark.xfail(strict=True, reason="INPROOM-359: fixed in its own commit")
def test_an_uploads_id_is_not_a_search_word_but_a_page_id_is(selected, monkeypatch):
    e = selected
    pin(monkeypatch, SPLITS)
    assert upload(e, "notes.md", b"# Notes\n\nPlain words about invoices.").status_code == 201
    drain(e)
    assert titles(e, "invoices") == ["notes.md"]
    for word in ("b", "b51d", "a3954e112d70", str(SPLITS)):
        assert "notes.md" not in titles(e, word), word
    assert "Runbooks" in titles(e, "102")  # a Confluence page is still found by its id
