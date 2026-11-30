"""Cloud Tasks and a create-only journal for Spot decisions."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import requests

REQUEST_TIMEOUT = 5
TASK_DEADLINE = "230s"
TASKS_URL = "https://cloudtasks.googleapis.com/v2"
STORAGE_URL = "https://storage.googleapis.com"


class SpotQueue:
    def __init__(self, session: requests.Session, parent: str, worker_url: str, invoker: str) -> None:
        self._session = session
        self._parent = parent
        self._worker_url = worker_url
        self._invoker = invoker

    def submit(self, name: str, payload: dict[str, Any], *, when: float | None = None) -> None:
        task = {
            "name": f"{self._parent}/tasks/{name}",
            "dispatchDeadline": TASK_DEADLINE,
            "httpRequest": {
                "httpMethod": "POST",
                "url": self._worker_url,
                "oidcToken": {"serviceAccountEmail": self._invoker, "audience": self._worker_url},
                "headers": {"Content-Type": "application/json"},
                "body": base64.b64encode(json.dumps(payload).encode()).decode(),
            },
        }
        if when is not None:
            task["scheduleTime"] = datetime.fromtimestamp(when, timezone.utc).isoformat()
        response = self._session.post(
            f"{TASKS_URL}/{self._parent}/tasks", json={"task": task}, timeout=REQUEST_TIMEOUT,
        )
        if response.status_code != 409:
            response.raise_for_status()


class SpotJournal:
    def __init__(self, session: requests.Session, bucket: str) -> None:
        self._session = session
        self._bucket = bucket

    def read(self, key: str) -> dict[str, Any] | None:
        response = self._session.get(
            f"{STORAGE_URL}/storage/v1/b/{self._bucket}/o/{quote(key, safe='')}",
            params={"alt": "media"},
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def record(self, key: str, value: dict[str, Any]) -> bool:
        """Returns False if another invocation already wrote this record."""
        response = self._session.post(
            f"{STORAGE_URL}/upload/storage/v1/b/{self._bucket}/o",
            params={"uploadType": "media", "name": key, "ifGenerationMatch": 0},
            json=value,
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code == 412:
            return False
        response.raise_for_status()
        return True
