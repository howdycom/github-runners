import base64
import json
from unittest.mock import Mock

import pytest
import requests

from ghr.spot_storage import SpotJournal, SpotQueue


@pytest.mark.parametrize("status, when", [(200, None), (409, 1_800_000_000)])
def test_spot_queue_uses_a_named_authenticated_task(status, when):
    session = Mock(spec=requests.Session)
    session.post.return_value.status_code = status
    parent = "projects/p/locations/region/queues/queue"
    worker = "https://worker.example"
    queue = SpotQueue(session, parent, worker, "invoker@example.com")
    queue.submit("provision-12", {"type": "provision"}, when=when)

    task = session.post.call_args.kwargs["json"]["task"]
    assert task["name"] == f"{parent}/tasks/provision-12"
    assert task["httpRequest"]["url"] == worker
    assert task["httpRequest"]["oidcToken"] == {"serviceAccountEmail": "invoker@example.com", "audience": worker}
    assert json.loads(base64.b64decode(task["httpRequest"]["body"])) == {"type": "provision"}
    assert ("scheduleTime" in task) == (when is not None)
    assert session.post.return_value.raise_for_status.called == (status != 409)


def test_spot_journal_reads_the_record_by_escaped_key():
    session = Mock(spec=requests.Session)
    session.get.return_value.status_code = 404
    journal = SpotJournal(session, "journal")
    assert journal.read("choice/12") is None
    session.get.return_value.status_code = 200
    session.get.return_value.json.return_value = {"model": "spot"}
    assert journal.read("choice/12") == {"model": "spot"}
    assert session.get.call_args.args[0].endswith("/journal/o/choice%2F12")


@pytest.mark.parametrize("status, owns_record", [(200, True), (412, False)])
def test_spot_journal_records_choices_only_once(status, owns_record):
    session = Mock(spec=requests.Session)
    session.post.return_value.status_code = status
    journal = SpotJournal(session, "journal")
    assert journal.record("choice/12", {"model": "spot"}) is owns_record
    assert session.post.call_args.kwargs["params"] == {
        "uploadType": "media",
        "name": "choice/12",
        "ifGenerationMatch": 0,
    }
