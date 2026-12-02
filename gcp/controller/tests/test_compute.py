from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from ghr.compute import (
    AlreadyExists,
    Compute,
    ComputeError,
    ZoneUnavailable,
    cost_labels,
    created_at,
    label_value,
    zone_of,
)

API = "https://compute.googleapis.com/compute/v1"
TEMPLATE = "projects/p/global/instanceTemplates/ghr-runner-1"


@dataclass
class FakeResponse:
    status_code: int
    payload: Any = None
    text: str = ""

    def json(self) -> Any:
        return self.payload


@dataclass
class FakeSession:
    get_responses: dict[str, list[FakeResponse]] = field(default_factory=dict)
    post_response: FakeResponse = field(default_factory=lambda: FakeResponse(200, {"name": "op-1", "status": "DONE"}))
    delete_response: FakeResponse = field(default_factory=lambda: FakeResponse(200, {}))
    calls: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("GET", url, kwargs))
        queue = self.get_responses[url]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("POST", url, kwargs))
        return self.post_response

    def delete(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(("DELETE", url, kwargs))
        return self.delete_response


def template_response() -> FakeResponse:
    return FakeResponse(
        200,
        {
            "properties": {
                "metadata": {"items": [{"key": "startup-script", "value": "#!/bin/bash"}, {"key": "runner-version", "value": "2.337.0"}]},
                "labels": {"ghr_managed": "true", "ghr_pool": "ghr"},
            }
        },
    )


def make_compute(session: FakeSession, clock: list[float] | None = None) -> Compute:
    now = clock or [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    return Compute("p", "ghr", session=session, clock=lambda: now[0], sleep=sleep)  # type: ignore[arg-type]


def test_insert_sends_template_metadata_plus_the_jit_config() -> None:
    session = FakeSession(get_responses={f"{API}/{TEMPLATE}": [template_response()]})
    make_compute(session).insert("zone-a", "ghr-1", TEMPLATE, {"jit-config": "abc"})

    method, url, kwargs = next(c for c in session.calls if c[0] == "POST")
    assert url == f"{API}/projects/p/zones/zone-a/instances"
    assert kwargs["params"] == {"sourceInstanceTemplate": TEMPLATE}
    items = {i["key"]: i["value"] for i in kwargs["json"]["metadata"]["items"]}
    assert items == {"startup-script": "#!/bin/bash", "runner-version": "2.337.0", "jit-config": "abc"}
    assert kwargs["json"]["labels"] == {"ghr_managed": "true", "ghr_pool": "ghr"}


def test_insert_adds_the_requested_labels_but_never_overrides_the_managed_ones() -> None:
    session = FakeSession(get_responses={f"{API}/{TEMPLATE}": [template_response()]})
    make_compute(session).insert(
        "zone-a", "ghr-1", TEMPLATE, {}, {"ghr_repo": "astro-market", "ghr_job": "unit-tests", "ghr_pool": "other"}
    )

    _, _, kwargs = next(c for c in session.calls if c[0] == "POST")
    assert kwargs["json"]["labels"] == {
        "ghr_managed": "true",
        "ghr_pool": "ghr",
        "ghr_repo": "astro-market",
        "ghr_job": "unit-tests",
    }


def test_spot_insert_preserves_the_lifetime_but_overrides_scheduling() -> None:
    # The VM is created from the template, so a key left out of the request keeps the
    # template's value. Compute Engine rejects preemptible=false with provisioningModel=SPOT.
    template = template_response()
    template.payload["properties"]["scheduling"] = {
        "provisioningModel": "STANDARD",
        "onHostMaintenance": "MIGRATE",
        "preemptible": False,
        "maxRunDuration": {"seconds": "14400"},
    }
    session = FakeSession(get_responses={f"{API}/{TEMPLATE}": [template]})
    make_compute(session).insert("zone-a", "ghr-1-spot", TEMPLATE, {"ghr-await-jit": "true"}, spot_deadline=2)

    assert session.calls[-1][2]["timeout"] == 2
    assert session.calls[-1][2]["json"]["scheduling"] == {
        "provisioningModel": "SPOT",
        "preemptible": True,
        "onHostMaintenance": "TERMINATE",
        "automaticRestart": False,
        "instanceTerminationAction": "DELETE",
        "maxRunDuration": {"seconds": "14400"},
    }


def test_spot_insert_returns_a_capacity_failure_from_the_request() -> None:
    template = template_response()
    template.payload["properties"]["scheduling"] = {}
    session = FakeSession(
        get_responses={f"{API}/{TEMPLATE}": [template]},
        post_response=FakeResponse(503, {"error": {"errors": [{"reason": "POOL_CAPACITY_INSUFFICIENT"}]}}),
    )
    with pytest.raises(ZoneUnavailable):
        make_compute(session).insert("zone-a", "ghr-1-spot", TEMPLATE, {}, spot_deadline=2)


def test_spot_wait_never_polls_past_the_deadline() -> None:
    url = f"{API}/projects/p/zones/zone-a/operations/op-1"
    session = FakeSession(get_responses={url: [FakeResponse(200, {"name": "op-1", "status": "PENDING"})]})
    compute = make_compute(session)
    assert not compute.wait_for_spot("zone-a", {"name": "op-1", "status": "PENDING"}, 1.5)
    assert [call[2]["timeout"] for call in session.calls] == [0.5]


def test_spot_wait_returns_when_the_operation_is_done() -> None:
    session = FakeSession()
    assert make_compute(session).wait_for_spot("zone-a", {"status": "DONE"}, 1)
    assert not session.calls


def test_spot_requests_fail_if_the_deadline_has_already_expired() -> None:
    session = FakeSession()
    compute = make_compute(session)
    assert not compute.wait_for_spot("zone-a", {"status": "DONE"}, 0)
    with pytest.raises(TimeoutError, match="Spot capacity deadline expired"):
        compute.insert("zone-a", "ghr-1-spot", TEMPLATE, {}, spot_deadline=0)
    assert not session.calls


def test_spot_activation_only_updates_the_selected_instance() -> None:
    vm_url = f"{API}/projects/p/zones/zone-a/instances/ghr-1-spot"
    vm = {"id": "42", "metadata": {"fingerprint": "fp", "items": [{"key": "ghr-await-jit", "value": "true"}]}}
    session = FakeSession(get_responses={vm_url: [FakeResponse(200, vm)]})
    compute = make_compute(session)
    with pytest.raises(ComputeError, match="changed before registration"):
        compute.activate_spot("zone-a", "ghr-1-spot", "43", "jit")
    assert [call[0] for call in session.calls] == ["GET"]
    compute.activate_spot("zone-a", "ghr-1-spot", "42", "jit")
    assert session.calls[-1][1] == f"{vm_url}/setMetadata"
    assert session.calls[-1][2]["json"] == {
        "fingerprint": "fp",
        "items": [{"key": "ghr-await-jit", "value": "true"}, {"key": "jit-config", "value": "jit"}],
    }


def test_spot_activation_reports_a_metadata_operation_timeout() -> None:
    vm_url = f"{API}/projects/p/zones/zone-a/instances/ghr-1-spot"
    op_url = f"{API}/projects/p/zones/zone-a/operations/op-1"
    instance = {"id": "42", "metadata": {"fingerprint": "fp", "items": []}}
    op = FakeResponse(200, {"name": "op-1", "status": "RUNNING"})
    session = FakeSession(get_responses={vm_url: [FakeResponse(200, instance)], op_url: [op]}, post_response=op)
    with pytest.raises(ComputeError, match="activation is still pending"):
        make_compute(session).activate_spot("zone-a", "ghr-1-spot", "42", "jit")


@pytest.mark.parametrize(
    "instance_id, event_time, expected",
    [
        ("42", "2026-11-01T01:05:00Z", True),
        ("43", "2026-11-01T01:05:00Z", False),
        ("42", "2026-11-01T01:15:00Z", False),
    ],
)
def test_spot_reclaim_uses_instance_id_and_job_execution_window(instance_id, event_time, expected) -> None:
    url = f"{API}/projects/p/zones/zone-a/operations"
    session = FakeSession(get_responses={
        url: [
            FakeResponse(200, {"nextPageToken": "page-two"}),
            FakeResponse(200, {"items": [{"status": "DONE", "targetId": instance_id, "insertTime": event_time}]}),
        ],
    })
    compute = make_compute(session)
    assert compute.was_preempted("zone-a", "ghr-1-spot", "42", "2026-11-01T01:00:00Z", "2026-11-01T01:10:00Z") == expected
    assert session.calls[1][2]["params"]["pageToken"] == "page-two"
    assert session.calls[0][2]["params"]["filter"] == (
        'operationType="compute.instances.preempted" AND '
        'targetLink="https://www.googleapis.com/compute/v1/projects/p/zones/zone-a/instances/ghr-1-spot"'
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Unit Tests (shard 4)", "unit-tests-shard-4"),
        ("E2E / app tests", "e2e-app-tests"),
        ("  --Lighthouse--  ", "lighthouse"),
        ("under_score", "under_score"),
        ("", ""),
        (None, ""),
        ("***", ""),
        ("a" * 80, "a" * 63),
        ("a" * 62 + " b", "a" * 62),
    ],
)
def test_label_value_follows_the_compute_engine_rules(text: str | None, expected: str) -> None:
    assert label_value(text) == expected


def test_cost_labels_use_the_repository_name_without_the_owner() -> None:
    assert cost_labels("howdycom/astro-market", "Unit Tests (shard 4)") == {
        "ghr_repo": "astro-market",
        "ghr_job": "unit-tests-shard-4",
    }
    assert cost_labels("astro-market", "build") == {"ghr_repo": "astro-market", "ghr_job": "build"}


def test_cost_labels_leave_out_a_label_with_no_value() -> None:
    assert cost_labels(None, "") == {}
    assert cost_labels("howdycom/astro-market", None) == {"ghr_repo": "astro-market"}


def test_insert_already_exists() -> None:
    session = FakeSession(get_responses={f"{API}/{TEMPLATE}": [template_response()]}, post_response=FakeResponse(409))
    with pytest.raises(AlreadyExists):
        make_compute(session).insert("zone-a", "ghr-1", TEMPLATE, {})


def test_insert_reports_a_zone_without_capacity() -> None:
    op_url = f"{API}/projects/p/zones/zone-a/operations/op-1"
    session = FakeSession(
        get_responses={
            f"{API}/{TEMPLATE}": [template_response()],
            op_url: [FakeResponse(200, {"name": "op-1", "status": "DONE", "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}]}})],
        },
        post_response=FakeResponse(200, {"name": "op-1", "status": "RUNNING"}),
    )
    compute = make_compute(session)
    operation = compute.insert("zone-a", "ghr-1", TEMPLATE, {})
    with pytest.raises(ZoneUnavailable):
        compute.wait("zone-a", operation, deadline=10)


def test_insert_raises_other_operation_errors() -> None:
    session = FakeSession(
        get_responses={f"{API}/{TEMPLATE}": [template_response()]},
        post_response=FakeResponse(200, {"name": "op-1", "status": "DONE", "error": {"errors": [{"code": "QUOTA_EXCEEDED"}]}}),
    )
    compute = make_compute(session)
    operation = compute.insert("zone-a", "ghr-1", TEMPLATE, {})
    with pytest.raises(ComputeError) as exc:
        compute.wait("zone-a", operation, deadline=10)
    assert not isinstance(exc.value, ZoneUnavailable)


def test_insert_reports_a_started_vm() -> None:
    session = FakeSession(get_responses={f"{API}/{TEMPLATE}": [template_response()]})
    compute = make_compute(session)
    assert compute.wait("zone-a", compute.insert("zone-a", "ghr-1", TEMPLATE, {}), deadline=10) is True


def test_insert_returns_when_the_deadline_passes() -> None:
    op_url = f"{API}/projects/p/zones/zone-a/operations/op-1"
    session = FakeSession(
        get_responses={f"{API}/{TEMPLATE}": [template_response()], op_url: [FakeResponse(200, {"name": "op-1", "status": "RUNNING"})]},
        post_response=FakeResponse(200, {"name": "op-1", "status": "RUNNING"}),
    )
    compute = make_compute(session)
    assert compute.wait("zone-a", compute.insert("zone-a", "ghr-1", TEMPLATE, {}), deadline=3) is False
    assert sum(1 for c in session.calls if c[1] == op_url) == 3


def test_template_is_fetched_once() -> None:
    session = FakeSession(get_responses={f"{API}/{TEMPLATE}": [template_response()]})
    compute = make_compute(session)
    compute.insert("zone-a", "ghr-1", TEMPLATE, {})
    compute.insert("zone-a", "ghr-2", TEMPLATE, {})
    assert sum(1 for c in session.calls if c[1].endswith(TEMPLATE)) == 1


def test_list_instances_filters_on_pool_labels_and_paginates() -> None:
    url = f"{API}/projects/p/aggregated/instances"
    session = FakeSession(
        get_responses={
            url: [
                FakeResponse(200, {"items": {"zones/zone-a": {"instances": [{"name": "ghr-1"}]}, "zones/zone-b": {}}, "nextPageToken": "t"}),
                FakeResponse(200, {"items": {"zones/zone-b": {"instances": [{"name": "ghr-2"}]}}}),
            ]
        }
    )
    names = [i["name"] for i in make_compute(session).list_instances()]
    assert names == ["ghr-1", "ghr-2"]
    first, second = (c[2]["params"] for c in session.calls)
    assert first["filter"] == '(labels.ghr_managed = "true") (labels.ghr_pool = "ghr")'
    assert second["pageToken"] == "t"


def test_delete_ignores_missing_vms() -> None:
    session = FakeSession(delete_response=FakeResponse(404))
    make_compute(session).delete({"name": "ghr-1", "zone": "https://x/zones/zone-a"})
    assert session.calls[0][1] == f"{API}/projects/p/zones/zone-a/instances/ghr-1"


def test_delete_raises_on_error() -> None:
    session = FakeSession(delete_response=FakeResponse(403, text="denied"))
    with pytest.raises(ComputeError):
        make_compute(session).delete({"name": "ghr-1", "zone": "https://x/zones/zone-a"})


def test_instance_helpers() -> None:
    instance = {"zone": "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a", "creationTimestamp": "2027-01-15T00:00:00.000-08:00"}
    assert zone_of(instance) == "us-central1-a"
    assert created_at(instance) == 1_800_000_000.0


def test_find_returns_the_named_vm_or_none() -> None:
    url = f"{API}/projects/p/aggregated/instances"
    found = FakeSession(get_responses={url: [FakeResponse(200, {"items": {"zones/zone-a": {"instances": [{"name": "ghr-1"}]}}})]})
    assert make_compute(found).find("ghr-1") == {"name": "ghr-1"}
    assert found.calls[0][2]["params"]["filter"] == '(name = "ghr-1") (labels.ghr_pool = "ghr")'

    missing = FakeSession(get_responses={url: [FakeResponse(200, {"items": {}})]})
    assert make_compute(missing).find("ghr-1") is None


def test_uses_application_default_credentials_without_a_session(monkeypatch: pytest.MonkeyPatch) -> None:
    import ghr.compute as compute_module

    monkeypatch.setattr(compute_module.google.auth, "default", lambda scopes: ("credentials", "project"))
    monkeypatch.setattr(compute_module, "AuthorizedSession", lambda credentials: f"session for {credentials}")
    assert Compute("p", "ghr")._session == "session for credentials"
