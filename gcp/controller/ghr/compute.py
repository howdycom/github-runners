"""Compute Engine side: create, find and delete runner VMs."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from typing import Any

import google.auth
import requests
from google.auth.transport.requests import AuthorizedSession

from .timestamps import parse_timestamp

API_URL = "https://compute.googleapis.com/compute/v1"
# Operation targetLink uses the canonical Compute Engine resource URL.
COMPUTE_RESOURCE_URL = "https://www.googleapis.com/compute/v1"
SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
REQUEST_TIMEOUT_SECONDS = 15
OPERATION_POLL_SECONDS = 1.0

# Operation errors meaning "this zone has no capacity right now"; the next
# zone may have some.
ZONE_CAPACITY_ERRORS = frozenset({
    "ZONE_RESOURCE_POOL_EXHAUSTED", "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
    "REGION_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS", "POOL_CAPACITY_INSUFFICIENT",
})

# States in which a VM runs or will run a job.
ACTIVE_STATES = frozenset({"PROVISIONING", "STAGING", "RUNNING"})
# States after the VM powered off or was stopped; it will not run a job again.
FINISHED_STATES = frozenset({"STOPPING", "STOPPED", "SUSPENDING", "SUSPENDED", "TERMINATED"})

MANAGED_LABEL = "ghr_managed"
POOL_LABEL = "ghr_pool"
REPO_LABEL = "ghr_repo"
JOB_LABEL = "ghr_job"
# Compute Engine label values: lowercase letters, digits, "_" and "-", at most 63 characters.
LABEL_VALUE_MAX = 63


def label_value(text: str | None) -> str:
    """A label value for free text such as a job name. Empty when nothing usable is left."""
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", (text or "").lower())
    return re.sub(r"-{2,}", "-", cleaned).strip("-")[:LABEL_VALUE_MAX].strip("-")


def cost_labels(repository: str | None, job_name: str | None) -> dict[str, str]:
    """The labels that let the billing export split cost by repository and by job.

    The repository is its name without the owner. A label with no usable
    value is left out, because Compute Engine would otherwise store an empty one.
    """
    labels = {
        REPO_LABEL: label_value((repository or "").rsplit("/", 1)[-1]),
        JOB_LABEL: label_value(job_name),
    }
    return {key: value for key, value in labels.items() if value}


class ComputeError(Exception):
    pass


class AlreadyExists(ComputeError):
    pass


class ZoneUnavailable(ComputeError):
    pass


class Compute:
    def __init__(
        self,
        project: str,
        pool: str,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._project = project
        self._pool = pool
        if session is None:
            credentials, _ = google.auth.default(scopes=SCOPES)
            session = AuthorizedSession(credentials)
        self._session = session
        self._clock = clock
        self._sleep = sleep
        self._templates: dict[str, dict[str, Any]] = {}

    def list_instances(self) -> list[dict[str, Any]]:
        """All VMs of this runner pool, in every zone."""
        return list(self._aggregated(f'(labels.{MANAGED_LABEL} = "true") (labels.{POOL_LABEL} = "{self._pool}")'))

    def find(self, name: str) -> dict[str, Any] | None:
        for instance in self._aggregated(f'(name = "{name}") (labels.{POOL_LABEL} = "{self._pool}")'):
            return instance
        return None

    def insert(
        self,
        zone: str,
        name: str,
        template: str,
        metadata: dict[str, str],
        labels: dict[str, str] | None = None,
        *,
        spot_deadline: float | None = None,
    ) -> dict[str, Any]:
        """Sends the request that creates a VM from the template, and returns its operation.

        Raises AlreadyExists. The VM is listed as soon as this returns, so the
        caller's next count includes it. Pass the operation to wait().
        """
        properties = self._template(template, spot_deadline)["properties"]
        items = {item["key"]: item["value"] for item in properties.get("metadata", {}).get("items", [])}
        items.update(metadata)
        body = {
            "name": name,
            # Sent in full, so the result never depends on how Compute Engine
            # merges request metadata with template metadata.
            "metadata": {"items": [{"key": key, "value": value} for key, value in items.items()]},
            "labels": {**properties.get("labels", {}), **(labels or {}), MANAGED_LABEL: "true", POOL_LABEL: self._pool},
        }
        if spot_deadline is not None:
            # The VM is created from the template, so a key left out of this body keeps the
            # template's value. Templates set preemptible=false, and Compute Engine rejects
            # that with provisioningModel=SPOT, so send preemptible=true explicitly.
            body["scheduling"] = {
                **properties["scheduling"],
                "provisioningModel": "SPOT",
                "preemptible": True,
                "onHostMaintenance": "TERMINATE",
                "automaticRestart": False,
                "instanceTerminationAction": "DELETE",
            }
        response = self._session.post(
            f"{API_URL}/projects/{self._project}/zones/{zone}/instances",
            params={"sourceInstanceTemplate": template},
            json=body,
            timeout=self._timeout(spot_deadline),
        )
        if response.status_code == 409:
            raise AlreadyExists(name)
        if spot_deadline is not None and response.status_code >= 400:
            error = response.json().get("error", {})
            self._check_capacity(zone, error.get("errors", []))
        _raise_for_status(response, f"create {name} in {zone}")
        return response.json()

    def delete(self, instance: dict[str, Any]) -> None:
        response = self._session.delete(
            f"{API_URL}/projects/{self._project}/zones/{zone_of(instance)}/instances/{instance['name']}",
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 404:
            return
        _raise_for_status(response, f"delete {instance['name']}")

    def wait(self, zone: str, operation: dict[str, Any], deadline: float) -> bool:
        """Waits for a create operation until it finishes or the deadline (monotonic) passes.

        Returns True when the VM started, False when the operation was still
        running at the deadline. Raises ZoneUnavailable. A VM that fails after
        the deadline does not exist; the reconcile job then starts one for the
        still-queued job, in another zone.
        """
        while True:
            if operation.get("status") == "DONE":
                errors = operation.get("error", {}).get("errors", [])
                self._check_capacity(zone, errors)
                if errors:
                    raise ComputeError(f"{zone}: {errors}")
                return True
            if self._clock() >= deadline:
                return False
            self._sleep(OPERATION_POLL_SECONDS)
            response = self._session.get(
                f"{API_URL}/projects/{self._project}/zones/{zone}/operations/{operation['name']}",
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            _raise_for_status(response, "get operation")
            operation = response.json()

    def wait_for_spot(self, zone: str, operation: dict[str, Any], deadline: float) -> bool:
        while self._clock() < deadline:
            if operation.get("status") == "DONE":
                return self.wait(zone, operation, deadline)
            self._sleep(min(OPERATION_POLL_SECONDS, deadline - self._clock()))
            if self._clock() >= deadline:
                break
            response = self._session.get(
                f"{API_URL}/projects/{self._project}/zones/{zone}/operations/{operation['name']}",
                timeout=self._timeout(deadline),
            )
            _raise_for_status(response, "get Spot operation")
            operation = response.json()
        return False

    def activate_spot(self, zone: str, name: str, instance_id: str, jit_config: str) -> None:
        instance_url = f"{API_URL}/projects/{self._project}/zones/{zone}/instances/{name}"
        response = self._session.get(instance_url, timeout=REQUEST_TIMEOUT_SECONDS)
        _raise_for_status(response, "get provisioned Spot instance")
        instance = response.json()
        if instance["id"] != instance_id:
            raise ComputeError(f"Spot instance {name} changed before registration")
        metadata = instance["metadata"]
        response = self._session.post(
            f"{instance_url}/setMetadata",
            json={
                "fingerprint": metadata["fingerprint"],
                "items": [*metadata["items"], {"key": "jit-config", "value": jit_config}],
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        _raise_for_status(response, "activate Spot runner")
        if not self.wait(zone, response.json(), self._clock() + REQUEST_TIMEOUT_SECONDS):
            raise ComputeError(f"Spot instance {name} activation is still pending")

    def was_preempted(self, zone: str, name: str, instance_id: str, started_at: str, completed_at: str) -> bool:
        zone_path = f"projects/{self._project}/zones/{zone}"
        instance_url = f"{COMPUTE_RESOURCE_URL}/{zone_path}/instances/{name}"
        params = {"filter": f'operationType="compute.instances.preempted" AND targetLink="{instance_url}"'}
        started, completed = parse_timestamp(started_at), parse_timestamp(completed_at)
        while True:
            response = self._session.get(f"{API_URL}/{zone_path}/operations", params=params, timeout=REQUEST_TIMEOUT_SECONDS)
            _raise_for_status(response, "list Spot preemptions")
            page = response.json()
            if any(
                op.get("targetId") == instance_id and op.get("status") == "DONE" and "insertTime" in op
                and started <= parse_timestamp(op["insertTime"]) <= completed
                for op in page.get("items", [])
            ):
                return True
            if "nextPageToken" not in page:
                return False
            params["pageToken"] = page["nextPageToken"]

    def _timeout(self, deadline: float | None) -> float:
        if deadline is None:
            return REQUEST_TIMEOUT_SECONDS
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise TimeoutError("Spot capacity deadline expired")
        return min(REQUEST_TIMEOUT_SECONDS, remaining)

    @staticmethod
    def _check_capacity(zone: str, errors: list[dict[str, Any]]) -> None:
        codes = {error.get("code") or error.get("reason") for error in errors} - {None}
        if codes & ZONE_CAPACITY_ERRORS:
            raise ZoneUnavailable(f"{zone}: {', '.join(sorted(codes))}")

    def _template(self, template: str, deadline: float | None = None) -> dict[str, Any]:
        if template not in self._templates:
            response = self._session.get(f"{API_URL}/{template}", timeout=self._timeout(deadline))
            _raise_for_status(response, f"get template {template}")
            self._templates[template] = response.json()
        return self._templates[template]

    def _aggregated(self, filter_expression: str) -> Iterator[dict[str, Any]]:
        params: dict[str, Any] = {"filter": filter_expression, "returnPartialSuccess": "true", "maxResults": 500}
        while True:
            response = self._session.get(
                f"{API_URL}/projects/{self._project}/aggregated/instances",
                params=params,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            _raise_for_status(response, "list instances")
            payload = response.json()
            for scoped in payload.get("items", {}).values():
                yield from scoped.get("instances", [])
            token = payload.get("nextPageToken")
            if not token:
                return
            params = {**params, "pageToken": token}


def zone_of(instance: dict[str, Any]) -> str:
    return instance["zone"].rsplit("/", 1)[-1]


def created_at(instance: dict[str, Any]) -> float:
    return parse_timestamp(instance["creationTimestamp"])


def _raise_for_status(response: requests.Response, action: str) -> None:
    if response.status_code >= 400:
        raise ComputeError(f"{action} failed: HTTP {response.status_code}: {response.text[:300]}")
