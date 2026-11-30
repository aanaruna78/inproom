"""INPROOM-228: `GET /content?visible=true` lists only items that may be served now - the Knowledge Explorer's
browse list - while the default listing keeps showing every item's metadata to project readers."""

import pytest

from tests import test_confluence_sources_integration as conf
from tests.test_document_api_integration import drain

pytestmark = pytest.mark.integration
env, selected = conf.env, conf.selected


def ids(e, **params):
    r = e.client.get(f"/v1/projects/{e.pid}/content", params={"kind": "confluence"} | params, headers=e.h())
    assert r.status_code == 200, r.text
    return {x["external_id"] for x in r.json()["items"]}


def test_visible_lists_only_servable_items(selected):
    e = selected
    drain(e)
    assert {"101", "102"} <= ids(e, visible=True)
    e.conf.pages[102].groups = ["bots"]  # restricted at the source
    assert e.sync().status_code == 200
    assert "102" in ids(e) and "102" not in ids(e, visible=True)
    base = f"/v1/projects/{e.pid}/sources/confluence/{e.sid}"
    assert e.client.post(f"{base}/exclude", headers=e.h()).status_code == 200  # paused source
    assert ids(e, visible=True) == set() and "101" in ids(e)


def test_sort_by_title_pages_through_everything_once(selected):
    """INPROOM-36: titles in order ignoring case, ties and non-ASCII included; every item exactly once."""
    from tests.test_documents_integration import upload

    e = selected
    names = [
        "b.md",
        "A.md",
        "a.md",
        "C.md",
        "same.md",
        "same.md",
        "same.md",
        "Überblick.md",
        "z" * 180 + ".md",
    ]
    for i, name in enumerate(names):
        assert upload(e, name, f"# Doc {i}".encode()).status_code == 201
    url = f"/v1/projects/{e.pid}/content"
    base = {"kind": "upload", "visible": True, "sort": "title"}
    whole = e.client.get(url, params=base | {"limit": 200}, headers=e.h()).json()["items"]
    titles = [x["title"] for x in whole]
    assert sorted(titles) == sorted(names)
    plain = [t.lower() for t in titles if t.isascii()]
    assert plain == sorted(plain)
    for limit in (1, 2, 4):
        seen, cursor = [], None
        while True:
            params = base | {"limit": limit} | ({"cursor": cursor} if cursor else {})
            page = e.client.get(url, params=params, headers=e.h())
            assert page.status_code == 200, page.text
            seen += [x["id"] for x in page.json()["items"]]
            if (cursor := page.json()["next_cursor"]) is None:
                break
        assert seen == [x["id"] for x in whole], limit
    cursor = e.client.get(url, params=base | {"limit": 1}, headers=e.h()).json()["next_cursor"]
    other = e.client.get(url, params={"cursor": cursor}, headers=e.h())  # a cursor of the other order
    assert other.status_code == 400 and other.json()["code"] == "INVALID_CURSOR"
    assert e.client.get(url, params={"sort": "size"}, headers=e.h()).status_code == 422
