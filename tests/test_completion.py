from datetime import datetime, timezone

import httpx
import pytest

from assistant import completion
from assistant.asana.client import AsanaClient, AsanaError


@pytest.mark.parametrize("status,transient", [(500, True), (503, True), (429, True), (401, False),
                                              (403, False), (404, False)])
async def test_which_of_asanas_answers_are_worth_trying_again(status, transient):
    client = AsanaClient("tok", workspace_gid="1", transport=httpx.MockTransport(lambda r: httpx.Response(status, json={"data": {}})))
    with pytest.raises(AsanaError) as e:
        await client.complete_task("1")
    assert e.value.transient is transient


async def test_other_jobs_that_fail_are_not_completions():
    await completion.on_failed(None, {"kind": "timer", "payload": {}, "due_at": datetime.now(timezone.utc)})   # no database needed
