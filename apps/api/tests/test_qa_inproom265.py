"""INPROOM-265: weaker project locks must still serialize settings writers."""

import threading

import pytest

from tests import test_confluence_sources_integration as conf

env = conf.env
pytestmark = pytest.mark.integration


def test_concurrent_budget_writers_with_the_same_etag_do_not_overwrite_each_other(env):
    url = f"/v1/projects/{env.pid}/settings"
    before = env.client.get(url, headers=env.h()).json()
    headers = env.h(**{"If-Match": f'"{before["version"]}"'})
    gate, responses = threading.Barrier(2), []

    def save(limit):
        gate.wait(10)
        response = env.client.put(
            url, headers=headers, json={"settings": {"model_budget": {"monthly_tokens": limit}}}
        )
        responses.append((limit, response))

    writers = [threading.Thread(target=save, args=(limit,)) for limit in (10000, 15000)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(15)
    assert all(not writer.is_alive() for writer in writers)
    assert sorted(response.status_code for _, response in responses) == [200, 412]
    winner = next(limit for limit, response in responses if response.status_code == 200)
    after = env.client.get(url, headers=env.h()).json()
    assert after["version"] == before["version"] + 1
    assert after["settings"]["model_budget"]["monthly_tokens"] == winner
    assert (
        env.q("SELECT count(*) FROM audit_events WHERE tenant_id=:t AND action='project.settings.update'")
        == 1
    )
