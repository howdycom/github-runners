from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from conftest import NOW, FakeCompute, FakeGitHub, job, make_config, webhook_request
from ghr.compute import AlreadyExists, ZoneUnavailable
from ghr.controller import Controller, has_runner_registration, vm_class
from ghr.spot import Spot

SPOT_LABEL = "gcp-x64-spot"
SPOT_LABELS = ("self-hosted", SPOT_LABEL)
HEAVY_TEMPLATE = "projects/test-project/global/instanceTemplates/ghr-heavy-1"
HEAVY_FALLBACK = "projects/test-project/global/instanceTemplates/ghr-heavy-fallback-1"
STARTED = "2026-11-01T01:00:00Z"
COMPLETED = "2026-11-01T01:10:00Z"


@dataclass
class Queue:
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    schedule: dict[str, float | None] = field(default_factory=dict)

    def submit(self, name: str, payload: dict[str, Any], *, when: float | None = None) -> None:
        self.tasks.setdefault(name, payload)
        self.schedule.setdefault(name, when)


@dataclass
class Journal:
    records: dict[str, dict[str, Any]] = field(default_factory=dict)

    def record(self, key: str, value: dict[str, Any]) -> bool:
        if key in self.records:
            return False
        self.records[key] = value
        return True

    def read(self, key: str) -> dict[str, Any] | None:
        return self.records.get(key)


@dataclass
class GitHub(FakeGitHub):
    job_status: str = "queued"
    run: dict[str, Any] = field(default_factory=lambda: {"status": "completed", "conclusion": "failure", "run_attempt": 1})
    reruns: list[tuple[str, int]] = field(default_factory=list)
    current: list[dict[str, Any]] = field(default_factory=list)

    def get_job(self, repository: str, job_id: int) -> dict[str, Any]:
        return {"status": self.job_status}

    def get_run(self, repository: str, run_id: int) -> dict[str, Any]:
        return self.run

    def rerun_job(self, repository: str, job_id: int) -> None:
        self.reruns.append((repository, job_id))

    def current_jobs(self, repository: str, run_id: int) -> list[dict[str, Any]]:
        return self.current


@dataclass
class Compute(FakeCompute):
    full_spot_zones: set[str] = field(default_factory=set)
    pending: bool = False
    reclaimed: bool = False
    failed_activation: bool = False
    activations: list[tuple[str, str, str, str]] = field(default_factory=list)
    spot_deadlines: list[float] = field(default_factory=list)

    def insert(self, zone, name, template, metadata, labels=None, *, spot_deadline=None):
        if spot_deadline is not None:
            self.spot_deadlines.append(spot_deadline)
            if zone in self.full_spot_zones:
                raise ZoneUnavailable(zone)
        return super().insert(zone, name, template, metadata, labels, spot_deadline=spot_deadline)

    def wait_for_spot(self, zone: str, operation: dict[str, Any], deadline: float) -> bool:
        return not self.pending and self.wait(zone, operation, deadline)

    def activate_spot(self, zone: str, name: str, instance_id: str, jit_config: str) -> None:
        if self.failed_activation:
            raise RuntimeError("VM disappeared")
        self.activations.append((zone, name, instance_id, jit_config))
        self.instances[name]["metadata"] = {"items": [{"key": "jit-config", "value": jit_config}]}

    def was_preempted(self, zone: str, name: str, instance_id: str, started_at: str, completed_at: str) -> bool:
        assert (zone, name, instance_id, started_at, completed_at) == ("zone-c", "ghr-1001-spot", "123456789", STARTED, COMPLETED)
        return self.reclaimed


@dataclass
class Harness:
    timeout: int = 120
    queue: Queue = field(default_factory=Queue)
    journal: Journal = field(default_factory=Journal)
    github: GitHub = field(default_factory=GitHub)
    compute: Compute = field(default_factory=Compute)
    now: float = NOW
    controller: Controller = field(init=False)

    def __post_init__(self) -> None:
        config = make_config(
            spot_enabled=True,
            spot_capacity_timeout_seconds=self.timeout,
            repositories=("app",),
            heavy_instance_template=HEAVY_TEMPLATE,
            heavy_fallback_instance_templates=(HEAVY_FALLBACK,),
        )
        spot = Spot(self.queue, self.journal, config, self.compute, self.github, lambda: self.now, lambda: self.now - NOW)
        self.controller = Controller(config, self.github, self.compute, clock=lambda: self.now, monotonic=lambda: self.now - NOW, spot=spot)

    def webhook(self, action: str, **fields: Any) -> tuple[int, dict[str, Any]]:
        headers, body = webhook_request(action, job(labels=SPOT_LABELS, **fields))
        return self.controller.handle_webhook(headers, body, b"webhook-secret")

    def run(self, name: str) -> bool:
        return self.controller.handle_spot_task(self.queue.tasks[name])

    def complete_spot_job(self, *, conclusion: str = "failure", runner_id: int = 501) -> None:
        self.webhook("queued")
        self.run("provision-1001")
        self.webhook("completed", runner_id=runner_id, run_id=42, started_at=STARTED, completed_at=COMPLETED, conclusion=conclusion)


def test_spot_webhook_queues_work_and_activates_only_the_provisioned_vm() -> None:
    h = Harness()
    assert h.webhook("queued") == (200, {"result": "queued"})
    assert h.compute.inserts == []
    h.run("provision-1001")
    assert h.queue.schedule["deadline-1001"] == NOW + 120
    assert h.compute.inserts == [("zone-c", "ghr-1001-spot", {"ghr-await-jit": "true"})]
    assert h.github.jit_calls[0][2][-1] == SPOT_LABEL
    assert len(h.compute.activations) == 1
    assert h.compute.activations[0][:3] == ("zone-c", "ghr-1001-spot", "123456789")
    instance = h.compute.instances["ghr-1001-spot"]
    assert vm_class(instance) == "standard-spot"
    assert has_runner_registration(instance)
    h.run("deadline-1001")
    h.run("provision-1001")
    assert "fallback-1001" not in h.queue.tasks
    assert len(h.github.jit_calls) == 1


def test_spot_capacity_failures_share_one_deadline_and_fall_back_early() -> None:
    h = Harness(60)
    h.compute.full_spot_zones = {"zone-a", "zone-b", "zone-c"}
    h.webhook("queued")
    h.run("provision-1001")
    assert h.compute.spot_deadlines == [60, 60, 60]
    assert h.github.jit_calls == []
    h.run("fallback-1001")
    assert h.compute.insert_labels["ghr-1001"]["ghr_provisioning"] == "on-demand"
    assert h.github.jit_calls[0][2][-1] == SPOT_LABEL
    assert h.now == NOW


def test_spot_heavy_pool_tries_its_configured_fallback_machine_type() -> None:
    h = Harness(60)
    h.compute.full_templates.add(HEAVY_TEMPLATE)
    headers, body = webhook_request("queued", job(labels=("self-hosted", "gcp-x64-heavy-spot")))
    h.controller.handle_webhook(headers, body, b"webhook-secret")
    h.run("provision-1001")
    assert h.compute.templates == [HEAVY_TEMPLATE] * 3 + [HEAVY_FALLBACK]
    assert h.compute.spot_deadlines == [60] * 4
    assert h.github.jit_calls[0][2][-1] == "gcp-x64-heavy-spot"
    assert "fallback-1001" not in h.queue.tasks


def test_zero_spot_timeout_starts_an_on_demand_vm_without_trying_spot() -> None:
    h = Harness(0)
    h.webhook("queued")
    h.run("provision-1001")
    h.run("fallback-1001")
    assert h.compute.spot_deadlines == []
    assert h.compute.insert_labels["ghr-1001"]["ghr_provisioning"] == "on-demand"


def test_on_demand_label_never_queues_a_spot_task() -> None:
    h = Harness()
    headers, body = webhook_request("queued", job(labels=("self-hosted", "gcp-x64-heavy")))
    assert h.controller.handle_webhook(headers, body, b"webhook-secret") == (200, {"result": "created"})
    assert h.compute.spot_deadlines == []
    assert h.queue.tasks == {}


def test_deadline_worker_prevents_a_late_spot_vm_from_accepting_work() -> None:
    h = Harness(30)
    h.webhook("queued")

    def wait(zone: str, operation: dict[str, Any], deadline: float) -> bool:
        assert deadline == 30
        assert not has_runner_registration(h.compute.instances["ghr-1001-spot"])
        assert h.github.jit_calls == []
        h.now += 30
        h.run("deadline-1001")
        h.run("fallback-1001")
        return True

    h.compute.wait_for_spot = wait
    h.run("provision-1001")
    assert h.compute.activations == []
    assert h.compute.deleted == ["ghr-1001-spot"]
    assert h.journal.records["choice/1001"] == {"model": "on-demand"}
    assert len(h.github.jit_calls) == 1
    h.run("fallback-1001")
    assert len(h.github.jit_calls) == 1


def test_deadline_is_preserved_when_a_task_is_retried() -> None:
    h = Harness(30)
    h.webhook("queued")
    h.journal.record("launch/1001", {"deadline": NOW + 30})
    h.now += 30
    h.run("provision-1001")
    assert h.queue.schedule["deadline-1001"] == NOW + 30
    assert not h.compute.spot_deadlines
    assert "fallback-1001" in h.queue.tasks


def test_reconcile_does_not_start_another_runner_while_spot_is_pending() -> None:
    h = Harness()
    h.journal.record("launch/1001", {"deadline": NOW + 120})
    h.github.jobs["app"] = [job(labels=SPOT_LABELS, created_at="2027-01-01T01:00:00Z")]
    h.controller.reconcile()
    assert h.queue.tasks == {}


def test_unrecognized_spot_tasks_are_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown Spot task type"):
        Harness().controller.handle_spot_task({"type": "unknown"})


def test_spot_provisioning_wait_cannot_leave_a_pending_runner_active() -> None:
    h = Harness()
    h.compute.pending = True
    h.webhook("queued")
    h.run("provision-1001")
    assert h.github.jit_calls == []
    assert "fallback-1001" in h.queue.tasks


def test_spot_provisioning_rejects_an_on_demand_label() -> None:
    h = Harness()
    h.webhook("queued")
    h.queue.tasks["provision-1001"]["label"] = "gcp-x64"
    h.run("provision-1001")
    assert h.compute.inserts == []
    assert "fallback-1001" in h.queue.tasks


def test_spot_provisioning_honors_a_fallback_already_recorded_by_another_worker() -> None:
    h = Harness()
    h.webhook("queued")

    def wait(zone: str, operation: dict[str, Any], deadline: float) -> bool:
        h.journal.record("choice/1001", {"model": "on-demand"})
        return True

    h.compute.wait_for_spot = wait
    h.run("provision-1001")
    assert h.github.jit_calls == []


def test_spot_cleanup_failure_still_provisions_an_on_demand_vm() -> None:
    h = Harness(30)
    h.webhook("queued")
    h.compute.pending = True
    h.run("provision-1001")

    def delete(instance: dict[str, Any]) -> None:
        raise RuntimeError("Compute Engine is cleaning up the Spot VM")

    h.compute.delete = delete
    assert h.run("fallback-1001")
    assert "ghr-1001" in h.compute.instances


@pytest.mark.parametrize("status", ["in_progress", "completed"])
def test_workers_skip_jobs_that_have_already_left_the_queue(status: str) -> None:
    h = Harness()
    h.webhook("queued")
    h.github.job_status = status
    h.run("provision-1001")
    h.queue.tasks["fallback-1001"] = {**h.queue.tasks["provision-1001"], "type": "fallback"}
    h.run("fallback-1001")
    assert h.compute.inserts == []


def test_reconcile_recovers_a_spot_job_with_no_assignable_runner_on_demand() -> None:
    h = Harness(30)
    h.github.jobs["app"] = [job(labels=SPOT_LABELS, created_at="2027-01-01T01:00:00Z")]
    h.compute.pending = True
    h.webhook("queued")
    h.run("provision-1001")
    h.now += 90
    h.controller.reconcile()
    recover = next(name for name in h.queue.tasks if name.startswith("recover-"))
    h.run(recover)
    assert h.compute.insert_labels["ghr-1001"]["ghr_provisioning"] == "on-demand"


def test_reclaims_rerun_the_actual_job_once_and_not_the_vm_name_job() -> None:
    h = Harness()
    h.compute.reclaimed = True
    h.webhook("queued")
    h.run("provision-1001")
    headers, body = webhook_request(
        "completed",
        job(job_id=1002, labels=SPOT_LABELS, runner_id=501, run_id=42, started_at=STARTED, completed_at=COMPLETED, conclusion="failure"),
    )
    h.controller.handle_webhook(headers, body, b"webhook-secret")
    assert h.run("reclaim-1002")
    assert h.run("reclaim-1002")
    assert h.github.reruns == [("app", 1002)]


def test_concurrent_spot_reclaim_honors_an_existing_rerun_claim() -> None:
    h = Harness()
    h.compute.reclaimed = True
    h.complete_spot_job()

    def get_run(repository: str, run_id: int) -> dict[str, Any]:
        h.journal.record("rerun/1001", {"run_id": run_id})
        return h.github.run

    h.github.get_run = get_run
    assert h.run("reclaim-1001")
    assert h.github.reruns == []


@pytest.mark.parametrize(
    "reclaimed,conclusion,attempt,runner_id",
    [(False, "failure", 1, 501), (True, "cancelled", 1, 501), (True, "failure", 2, 501), (True, "failure", 1, 999)],
)
def test_only_confirmed_current_reclaims_are_retried(reclaimed, conclusion, attempt, runner_id) -> None:
    h = Harness()
    h.compute.reclaimed = reclaimed
    h.github.run.update({"conclusion": conclusion, "run_attempt": attempt})
    h.complete_spot_job(runner_id=runner_id)
    if not reclaimed:
        assert not h.run("reclaim-1001")
        h.now += 300
    assert h.run("reclaim-1001")
    assert h.github.reruns == []


def test_reclaim_waits_until_github_has_completed_the_workflow() -> None:
    h = Harness()
    h.complete_spot_job()
    h.compute.reclaimed = True
    h.github.run.update({"status": "in_progress", "conclusion": None})
    assert not h.run("reclaim-1001")
    h.github.run.update({"status": "completed", "conclusion": "cancelled"})
    assert h.run("reclaim-1001")
    assert h.github.reruns == []


def test_reclaims_in_the_same_run_request_reruns_in_order() -> None:
    h = Harness()
    h.complete_spot_job()
    h.compute.reclaimed = True
    h.journal.record("run/app/42/1", {"job_id": 1000})
    assert not h.run("reclaim-1001")
    h.github.run["run_attempt"] = 2
    h.github.current = [{"id": 1001}]
    assert h.run("reclaim-1001")
    assert h.github.reruns == [("app", 1001)]


def test_successful_jobs_do_not_generate_reclaim_tasks() -> None:
    h = Harness()
    h.complete_spot_job(conclusion="success")
    assert "reclaim-1001" not in h.queue.tasks


def test_activation_failure_deregisters_the_runner() -> None:
    h = Harness()
    h.compute.failed_activation = True
    h.webhook("queued")
    h.run("provision-1001")
    assert h.github.deleted == [501]
    assert not has_runner_registration(h.compute.instances["ghr-1001-spot"])


def test_duplicate_vm_request_leaves_the_scheduled_deadline_as_fallback() -> None:
    h = Harness()
    h.compute.fail_insert = AlreadyExists("already creating")
    h.webhook("queued")
    h.run("provision-1001")
    assert "fallback-1001" not in h.queue.tasks
    h.run("deadline-1001")
    assert "fallback-1001" in h.queue.tasks


def test_spot_label_uses_on_demand_when_disabled() -> None:
    config = make_config()
    github = FakeGitHub()
    compute = FakeCompute()
    controller = Controller(config, github, compute)
    headers, body = webhook_request("queued", job(labels=SPOT_LABELS))
    assert controller.handle_webhook(headers, body, b"webhook-secret") == (200, {"result": "created"})
    assert github.jit_calls[0][2][-1] == SPOT_LABEL
    assert compute.insert_labels["ghr-1001"]["ghr_provisioning"] == "on-demand"
    assert controller.handle_spot_task({"type": "provision"})
