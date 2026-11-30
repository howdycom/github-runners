"""Provision Spot runners and recover jobs interrupted by Compute Engine."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import log
from .compute import AlreadyExists, ZoneUnavailable
from .config import Config, RunnerPool
from .controller import PROVISIONING_LABEL, SPOT_ROUTE_LABEL, pool_for, zone_order
from .spot_storage import SpotJournal, SpotQueue

if TYPE_CHECKING:
    from .controller import ComputePort, Controller, GitHubPort

RECOVERY_GRACE_SECONDS = 60
PREEMPTION_LOOKUP_SECONDS = 300
RUN_COMPLETION_WAIT_SECONDS = 3600
FAILED_JOB_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure"})


class Spot:
    def __init__(
        self,
        queue: SpotQueue,
        journal: SpotJournal,
        config: Config,
        compute: ComputePort,
        github: GitHubPort,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._queue = queue
        self._journal = journal
        self._config = config
        self._compute = compute
        self._github = github
        self._clock = clock
        self._monotonic = monotonic

    def offer(
        self, job_id: int, repository: str, pool: RunnerPool, name: str,
        labels: dict[str, str], attempt: int = 0,
    ) -> None:
        payload = {"job_id": job_id, "repository": repository, "name": name, "label": pool.label, "vm_labels": labels}
        record = self._journal.read(f"launch/{job_id}") if attempt else None
        if record is None:
            self._queue.submit(f"provision-{job_id}", {**payload, "type": "provision"})
        elif self._clock() >= record["deadline"] + RECOVERY_GRACE_SECONDS:
            self._queue.submit(f"recover-{name}-{attempt}", {**payload, "type": "recover", "attempt": attempt})

    def completed(self, job: dict[str, Any], repository: str) -> None:
        if (not job.get("runner_id") or not job.get("started_at") or not job.get("completed_at")
                or job.get("conclusion") not in FAILED_JOB_CONCLUSIONS):
            return
        now = self._clock()
        self._queue.submit(f"reclaim-{job['id']}", {
            "type": "reclaim",
            "job_id": job["id"],
            "run_id": job["run_id"],
            "repository": repository,
            "runner_id": job["runner_id"],
            "started_at": job["started_at"],
            "completed_at": job["completed_at"],
            "check_until": now + PREEMPTION_LOOKUP_SECONDS,
            "expires_at": now + RUN_COMPLETION_WAIT_SECONDS,
        })

    def run(self, task: dict[str, Any], controller: Controller) -> bool:
        kind = task["type"]
        if kind == "reclaim":
            return self._retry(task)
        if kind == "deadline":
            self._fallback(task)
            return True
        if kind in {"fallback", "recover"}:
            return controller.start_spot_fallback(task, recovered=kind == "recover")
        if kind == "provision":
            self._provision(task, controller)
            return True
        raise ValueError(f"Unknown Spot task type: {kind}")

    def _provision(self, task: dict[str, Any], controller: Controller) -> None:
        job_id = task["job_id"]
        if self._github.get_job(task["repository"], job_id)["status"] != "queued":
            return
        launch = f"launch/{job_id}"
        cutoff = self._clock() + self._config.spot_capacity_timeout_seconds
        if not self._journal.record(launch, {"deadline": cutoff}):
            cutoff = self._journal.read(launch)["deadline"]
        # Keep a separate fallback request in case this worker stalls or exits.
        self._queue.submit(f"deadline-{job_id}", {**task, "type": "deadline"}, when=cutoff)
        if self._journal.read(f"choice/{job_id}") is not None:
            return

        deadline = self._monotonic() + cutoff - self._clock()
        try:
            if self._try_spot(task, controller, deadline):
                return
        except Exception as exc:
            log.warning("Spot provisioning failed", job_id=job_id, detail=str(exc))
        self._fallback(task)

    def _try_spot(self, task: dict[str, Any], controller: Controller, deadline: float) -> bool:
        job_id = task["job_id"]
        name = task["name"] + "-spot"
        pool = pool_for(self._config, [task["label"]])
        if pool is None or not pool.spot:
            raise ValueError("Spot task has an unrecognized label")
        vm_labels = {**task["vm_labels"], SPOT_ROUTE_LABEL: pool.name, PROVISIONING_LABEL: "spot"}
        zones = zone_order(self._config.zones, job_id)
        for template in pool.templates:
            for zone in zones:
                if self._monotonic() >= deadline:
                    return False
                try:
                    operation = self._compute.insert(
                        zone, name, template, {"ghr-await-jit": "true"}, vm_labels, spot_deadline=deadline,
                    )
                    if not self._compute.wait_for_spot(zone, operation, deadline):
                        return False
                except ZoneUnavailable:
                    continue
                except AlreadyExists:
                    # An earlier task may still be creating this instance. It has no runner registration.
                    return True
                instance_id = operation["targetId"]
                if self._monotonic() >= deadline:
                    return False
                if not self._journal.record(f"choice/{job_id}", {"model": "spot"}):
                    return True
                runner_id, config = controller.register_runner(name, pool)
                try:
                    self._journal.record(f"runner/{runner_id}", {"zone": zone, "name": name, "id": instance_id})
                    self._compute.activate_spot(zone, name, instance_id, config)
                except Exception:
                    self._github.delete_runner(runner_id)
                    raise
                log.info("created Spot runner vm", job_id=job_id, vm=name, zone=zone, instance_id=instance_id)
                return True
        return False

    def _fallback(self, task: dict[str, Any]) -> None:
        choice = f"choice/{task['job_id']}"
        if not self._journal.record(choice, {"model": "on-demand"}) and self._journal.read(choice) != {"model": "on-demand"}:
            return
        self._queue.submit(f"fallback-{task['job_id']}", {**task, "type": "fallback"})

    def _retry(self, task: dict[str, Any]) -> bool:
        binding = self._journal.read(f"runner/{task['runner_id']}")
        if binding is None:
            return True

        job_id = task["job_id"]
        rerun_key = f"rerun/{job_id}"
        if self._journal.read(rerun_key) is not None:
            return True
        if not self._compute.was_preempted(
            binding["zone"], binding["name"], binding["id"], task["started_at"], task["completed_at"],
        ):
            return self._clock() >= task["check_until"]
        if self._journal.record(f"reclaimed/{binding['id']}", {"job_id": job_id}):
            log.info("Spot runner vm reclaimed", job_id=job_id, vm=binding["name"], instance_id=binding["id"])
        run = self._github.get_run(task["repository"], task["run_id"])
        if run["conclusion"] == "cancelled":
            return True
        if run["status"] != "completed":
            return self._clock() >= task["expires_at"]

        # Let any earlier rerun finish first. If it included this job as a
        # dependent, GitHub has already replaced the job with a new job ID.
        if run["run_attempt"] > 1 and not any(
            job["id"] == job_id for job in self._github.current_jobs(task["repository"], task["run_id"])
        ):
            return True
        attempt_key = f"run/{task['repository']}/{task['run_id']}/{run['run_attempt']}"
        owner = {"job_id": job_id}
        if not self._journal.record(attempt_key, owner) and self._journal.read(attempt_key) != owner:
            return self._clock() >= task["expires_at"]

        # Claim before making the external call. A lost API response must not trigger a second rerun.
        if self._journal.record(rerun_key, {"run_id": task["run_id"]}):
            self._github.rerun_job(task["repository"], job_id)
            log.info("requested on-demand rerun for reclaimed Spot job", job_id=job_id, run_id=task["run_id"])
        return True
