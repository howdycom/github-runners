"""Cloud Run function entry points: `webhook` (GitHub) and `reconcile` (Cloud Scheduler)."""

from __future__ import annotations

import functools
import json
import os
import traceback

import functions_framework
import google.auth
from flask import Request
from google.auth.transport.requests import AuthorizedSession

from ghr import log
from ghr.compute import SCOPES, Compute
from ghr.config import Config
from ghr.controller import Controller
from ghr.github import GitHubApp, GitHubClient
from ghr.spot import Spot
from ghr.spot_storage import SpotJournal, SpotQueue

JSON_HEADERS = {"Content-Type": "application/json"}


@functools.cache
def _controller() -> Controller:
    config = Config.from_env()
    app = GitHubApp(config.app_id, config.installation_id, os.environ["GITHUB_APP_PRIVATE_KEY"])
    github = GitHubClient(app, config.github_org)
    if not config.spot_enabled:
        return Controller(config, github, Compute(config.project, config.name_prefix))

    credentials, _ = google.auth.default(scopes=SCOPES)
    session = AuthorizedSession(credentials)
    compute = Compute(config.project, config.name_prefix, session=session)
    queue = SpotQueue(session, os.environ["SPOT_TASK_QUEUE"], os.environ["SPOT_TASK_URL"], os.environ["SPOT_TASK_INVOKER"])
    journal = SpotJournal(session, os.environ["SPOT_STATE_BUCKET"])
    return Controller(config, github, compute, spot=Spot(queue, journal, config, compute, github))


def _webhook_secret() -> bytes:
    return os.environ["GITHUB_WEBHOOK_SECRET"].encode()


@functions_framework.http
def webhook(request: Request) -> tuple[str, int, dict[str, str]]:
    try:
        status, body = _controller().handle_webhook(request.headers, request.get_data(), _webhook_secret())
    except Exception as exc:
        log.error("webhook failed", detail=str(exc), traceback=traceback.format_exc())
        status, body = 500, {"error": "internal error"}
    return json.dumps(body), status, JSON_HEADERS


@functions_framework.http
def reconcile(request: Request) -> tuple[str, int, dict[str, str]]:
    try:
        summary = _controller().reconcile()
    except Exception as exc:
        log.error("reconcile failed", detail=str(exc), traceback=traceback.format_exc())
        return json.dumps({"error": "internal error"}), 500, JSON_HEADERS
    return json.dumps(summary), 200, JSON_HEADERS


@functions_framework.http
def spot_task(request: Request) -> tuple[str, int, dict[str, str]]:
    try:
        complete = _controller().handle_spot_task(request.get_json())
    except Exception as exc:
        log.error("Spot task failed", detail=str(exc), traceback=traceback.format_exc())
        return json.dumps({"error": "internal error"}), 500, JSON_HEADERS
    return json.dumps({"complete": complete}), 200 if complete else 409, JSON_HEADERS
