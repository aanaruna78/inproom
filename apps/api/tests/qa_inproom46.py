"""Independent requirements lifecycle and visibility acceptance checks, local fixtures only."""

import pytest

from tests.test_requirements_analysis_integration import answer, done, env, fake, req, result  # noqa: F401
from tests.test_requirements_intake_integration import base, create, drain, get, put_files

pytestmark = pytest.mark.integration


def document_analysis(e, model):
    draft = create(e, text="").json()["id"]
    response = put_files(
        e, draft, ("spec.md", b"# Spec\n\nQA_ONLY_DOCUMENT_REQUIREMENT must be retained for 7 years.")
    )
    assert response.status_code == 200, response.text
    drain(e)
    model.script = [answer([req("QA_ONLY_DOCUMENT_REQUIREMENT must be retained for 7 years.", [1])])]
    a = done(e, draft)
    assert a["status"] == "succeeded", a
    return draft, a


def confirm_and_approve(e, draft, a):
    for item in a["requirements"]:
        r = e.client.patch(
            f"{base(e)}/{draft}/analyses/{a['id']}/items/{item['id']}",
            json={"review": "confirmed"},
            headers=e.h(**{"If-Match": f'"{item["version"]}"'}),
        )
        assert r.status_code == 200, r.text
    current = get(e, draft).json()
    r = e.client.post(f"{base(e)}/{draft}/approve", headers=e.h(**{"If-Match": f'"{current["version"]}"'}))
    assert r.status_code == 201, r.text
    return r.json()


def test_hidden_document_hides_generated_text_and_approved_snapshot(env, fake):  # noqa: F811
    e = env
    draft, a = document_analysis(e, fake)
    baseline = confirm_and_approve(e, draft, a)
    doc = get(e, draft).json()["documents"][0]["document_id"]
    assert e.client.delete(f"/v1/projects/{e.pid}/documents/{doc}", headers=e.h()).status_code in (200, 204)
    current = result(e, draft, a["id"])
    assert current["requirements"][0]["withheld"]
    latest = get(e, draft, "/baseline")
    history = get(e, draft, "/baselines")
    assert "QA_ONLY_DOCUMENT_REQUIREMENT" not in str(current) + latest.text + history.text, (
        f"Deleted-source generated text remains exposed; item={current['requirements'][0]}; "
        f"baseline={latest.text}; history={history.text}; id={baseline['id']}"
    )


def test_classification_cap_applies_to_requirements(env, fake):  # noqa: F811
    e = env
    draft, a = document_analysis(e, fake)
    doc = get(e, draft).json()["documents"][0]["document_id"]
    policy = e.client.put(
        f"/v1/projects/{e.pid}/sources/upload/{e.pid}/policy",
        json={"tier": "reference", "classification": "confidential", "reason": "QA cap"},
        headers=e.h(**{"If-Match": '"0"'}),
    )
    assert policy.status_code == 200, policy.text
    raw = e.client.get(f"/v1/projects/{e.pid}/content/upload/{e.pid}/{doc}/revisions/1/raw", headers=e.h())
    assert raw.status_code == 409 and raw.json()["reason"] == "CLASSIFICATION_EXCEEDS_PROJECT", raw.text
    after = result(e, draft, a["id"])
    assert after["requirements"][0]["withheld"], after["requirements"][0]


def test_replacement_then_reanalysis_pins_current_document(env, fake):  # noqa: F811
    e = env
    draft, a = document_analysis(e, fake)
    doc = get(e, draft).json()["documents"][0]["document_id"]
    r = e.client.put(
        f"/v1/projects/{e.pid}/documents/{doc}",
        files={"file": ("spec.md", b"# Spec\n\nThe replacement requirement has different bytes.")},
        headers=e.h(**{"If-Match": '"1"'}),
    )
    assert r.status_code == 200, r.text
    drain(e)
    assert result(e, draft, a["id"])["stale"]
    fake.script = [answer([req("The replacement requirement has different bytes.", [1])])]
    second = done(e, draft)
    assert second["status"] == "succeeded"
    assert not second["stale"], f"Re-analyze never repins updated document: {second}"
