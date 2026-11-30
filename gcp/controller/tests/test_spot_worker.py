import json
from unittest.mock import Mock

import pytest
from flask import Flask, request

import main
from conftest import make_config


@pytest.mark.parametrize("complete, status", [(True, 200), (False, 409), (RuntimeError("task failed"), 500)])
def test_spot_worker_returns_a_retry_status_when_needed(monkeypatch, complete, status):
    controller = Mock()
    if isinstance(complete, Exception):
        controller.handle_spot_task.side_effect = complete
    else:
        controller.handle_spot_task.return_value = complete
    monkeypatch.setattr(main, "_controller", lambda: controller)
    app = Flask(__name__)

    with app.test_request_context(json={"type": "provision"}):
        body, result, _ = main.spot_task(request)

    assert result == status
    assert json.loads(body) == ({"error": "internal error"} if status == 500 else {"complete": complete})
    controller.handle_spot_task.assert_called_once_with({"type": "provision"})


@pytest.mark.parametrize("enabled", [False, True])
def test_spot_worker_is_wired_only_when_enabled(monkeypatch, enabled):
    config = make_config(spot_enabled=enabled)
    monkeypatch.setattr(main.Config, "from_env", lambda: config)
    monkeypatch.setattr(main, "GitHubApp", Mock())
    monkeypatch.setattr(main, "Compute", Mock())
    monkeypatch.setattr(main.google.auth, "default", Mock(return_value=(None, None)))
    monkeypatch.setattr(main, "AuthorizedSession", Mock())
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "test-key")
    monkeypatch.setenv("SPOT_TASK_QUEUE", "queue")
    monkeypatch.setenv("SPOT_TASK_URL", "https://worker.example")
    monkeypatch.setenv("SPOT_TASK_INVOKER", "invoker@example.com")
    monkeypatch.setenv("SPOT_STATE_BUCKET", "test-bucket")

    main._controller.cache_clear()
    try:
        controller = main._controller()
    finally:
        main._controller.cache_clear()
    assert bool(controller._spot) == enabled
