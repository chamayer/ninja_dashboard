"""Dedicated process for converted v1 Jobs execution.

The worker deliberately has no HTTP server, scheduler, migrations, or dashboard
bootstrap responsibilities. It uses the restricted Jobs APIs exclusively for
claim, progress, finish, and claim release through the finish transition.
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ingest import db, operator_job_queue
from ingest.config import settings
from ingest.logging_utils import install_log_safety
from shared.jobs_registry import EMERGENCY_CHILD_CAPACITY

log = logging.getLogger(__name__)

_READY_PATH = Path("/tmp/ninja-jobs-worker-ready")
_POLL_SECONDS = 1.0
_HEARTBEAT_SECONDS = 15.0
_FENCED_IDENTITY_GRACE_SECONDS = 5.0
# How long a stop request lets running children finish before they are fenced as
# interrupted. docker-compose.yml's stop_grace_period must exceed this.
_SHUTDOWN_GRACE_SECONDS = 100.0
_stopping = False


@dataclass
class _Child:
    run_id: uuid.UUID
    claim_token: uuid.UUID
    job_key: str
    scope_identity: str
    process: subprocess.Popen[str]
    progress: operator_job_queue.V1JobProgress
    ownership_lost: bool = False
    ownership_lost_at: float | None = None
    started_at: float = field(default_factory=time.monotonic)


def _request_stop(_signum: int, _frame: object) -> None:
    global _stopping
    _stopping = True


def healthcheck() -> int:
    """Return success only after the running worker completed initialization."""
    return 0 if _READY_PATH.is_file() else 1


def _start_child(incarnation: uuid.UUID) -> _Child | None:
    row = operator_job_queue._claim_next_v7(incarnation)
    if row is None:
        return None
    process = subprocess.Popen(
        [sys.executable, "-m", "ingest.jobs_child", row["job_key"], str(row["id"]), str(row["claim_token"])],
        stdout=subprocess.PIPE, text=True,
    )
    return _Child(row["id"], row["claim_token"], row["job_key"], row["scope_identity"], process,
                  operator_job_queue.V1JobProgress(row["id"], row["claim_token"]))


def _finish_child(child: _Child) -> None:
    # The supervisor calls this only after poll() observes child exit. Reading
    # stdout directly avoids Python closing that pipe during a repeated
    # communicate() attempt after an interrupted supervisor cycle.
    output = child.process.stdout.read() if child.process.stdout is not None else ""
    child.process.wait()
    try:
        result = json.loads(output.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        result = {"ok": False, "error": "Jobs child exited without a valid result."}
    if result.get("cancelled"):
        operator_job_queue._finish_cancelled_v1(child.run_id, child.claim_token)
    elif result.get("ok"):
        try:
            operator_job_queue.admit_result_workflow(
                child.job_key,
                child.run_id,
                tuple(result.get("signals") or ()),
                child.scope_identity,
            )
        except Exception:
            log.exception("Jobs workflow admission failed: run=%s", child.run_id)
            operator_job_queue._finish_v1(
                child.run_id,
                child.claim_token,
                "failed",
                error="Required follow-up work could not be scheduled; review the Jobs error before retrying.",
                result=result.get("result") or {},
            )
            return
        operator_job_queue._finish_v1(
            child.run_id,
            child.claim_token,
            "completed",
            rows=result.get("rows"),
            result=result.get("result") or {},
        )
        if child.job_key == "coverage-read-model":
            # Changes can arrive while a publication job is running. Check
            # again after its ledger state is complete so they are not missed.
            from ingest.coverage_read_model import request_after_cycle

            request_after_cycle()
    else:
        operator_job_queue._finish_v1(child.run_id, child.claim_token, "failed", error=str(result.get("error", "Jobs child failed."))[:2000])


def _mark_ownership_lost(child: _Child) -> None:
    """Stop a reviewed, fenced identity child after a bounded grace period."""
    child.ownership_lost = True
    if child.ownership_lost_at is None:
        child.ownership_lost_at = time.monotonic()
    if (child.job_key == "identity-reassessment"
            and operator_job_queue.definition(child.job_key).kill_safe
            and time.monotonic() - child.ownership_lost_at >= _FENCED_IDENTITY_GRACE_SECONDS):
        try:
            if child.process.poll() is None:
                child.process.kill()
        except ProcessLookupError:
            pass
        except OSError:
            log.exception("Could not stop fenced identity child: run=%s", child.run_id)


def _stop_expired_identity(child: _Child, now: float) -> bool:
    """Stop a reviewed identity child that exceeded its execution deadline."""
    if child.job_key != "identity-reassessment":
        return False
    job = operator_job_queue.definition(child.job_key)
    if not job.kill_safe or now - child.started_at < job.timeout_minutes * 60 + _FENCED_IDENTITY_GRACE_SECONDS:
        return False
    try:
        if child.process.poll() is None:
            child.process.kill()
            return True
    except ProcessLookupError:
        pass
    except OSError:
        log.exception("Could not stop expired identity child: run=%s", child.run_id)
    return False


def _drain_children(children: dict[uuid.UUID, _Child], grace_seconds: float) -> None:
    """Let running children finish for a bounded time after a stop request.

    No new work is claimed while draining. Children still running at the
    deadline are fenced by ``_shutdown_children``, exactly as before; short Jobs
    that would have finished within the grace period are no longer interrupted
    by a routine restart.
    """
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline and any(
        not child.ownership_lost for child in children.values()
    ):
        for run_id, child in tuple(children.items()):
            if child.ownership_lost:
                continue
            try:
                child.progress.heartbeat()
            except operator_job_queue.JobProgressRejected:
                _mark_ownership_lost(child)
                continue
            except Exception:
                log.exception("Jobs child heartbeat failed while draining: run=%s", child.run_id)
            if child.process.poll() is not None:
                try:
                    _finish_child(child)
                except Exception:
                    # Leave it for _shutdown_children, which fences the Run.
                    log.exception("Jobs child finish failed while draining: run=%s", child.run_id)
                    return
                del children[run_id]
        time.sleep(_POLL_SECONDS)


def _shutdown_children(children: dict[uuid.UUID, _Child]) -> None:
    """Reconcile exited children and fence all still-running work before exit.

    Apart from already-fenced identity children, container shutdown owns process
    teardown after the durable run and resource claims have been marked uncertain.
    """
    for child in children.values():
        try:
            if child.ownership_lost:
                # The Jobs ledger already fenced this Run.  Do not let an
                # orderly worker shutdown turn one contained Run into a
                # second, misleading interruption.
                if child.process.poll() is not None:
                    child.process.stdout.read() if child.process.stdout is not None else ""
                    child.process.wait()
                continue
            if child.process.poll() is not None:
                try:
                    _finish_child(child)
                except Exception:
                    operator_job_queue._interrupt_v1(
                        child.run_id,
                        child.claim_token,
                        "Jobs worker could not record the exited child result; verify effects before retrying.",
                    )
                    raise
            else:
                operator_job_queue._interrupt_v1(
                    child.run_id,
                    child.claim_token,
                    "Jobs worker shutdown interrupted the handler; verify external and database effects before retrying.",
                )
        except Exception:
            log.exception("Jobs child shutdown reconciliation failed: run=%s", child.run_id)


def run() -> int:
    """Supervise local children; database dispatch owns global capacity."""
    global _stopping
    logging.basicConfig(
        level=settings.INGEST_LOG_LEVEL,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    install_log_safety()
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    _READY_PATH.unlink(missing_ok=True)

    db.init(settings.postgres_dsn)
    db.wait_for_findings_contract()
    operator_job_queue.register_definition_snapshots()
    operator_job_queue.register_recovery_policies()
    operator_job_queue.reconcile_replay_safe_containment()
    operator_job_queue.replay_interrupted_runs()
    worker_incarnation = uuid.uuid4()
    children: dict[uuid.UUID, _Child] = {}
    _READY_PATH.touch()
    log.info("Jobs worker ready: incarnation=%s", worker_incarnation)
    next_runtime_heartbeat = 0.0
    try:
        while not _stopping:
            now = time.monotonic()
            if now >= next_runtime_heartbeat:
                # Operations migrations and the worker can start in parallel
                # during a GitOps rollout. Retry these idempotent control-plane
                # registrations after startup so a temporarily unavailable
                # recovery API cannot strand reviewed work until another deploy.
                operator_job_queue.register_recovery_policies()
                operator_job_queue.reconcile_replay_safe_containment()
                operator_job_queue.replay_interrupted_runs()
                operator_job_queue.record_runtime_heartbeat(
                    "worker",
                    worker_incarnation,
                    {
                        "active_children": len(children),
                        "child_ceiling": EMERGENCY_CHILD_CAPACITY,
                        "poll_seconds": _POLL_SECONDS,
                    },
                )
                next_runtime_heartbeat = now + _HEARTBEAT_SECONDS
            for run_id, child in tuple(children.items()):
                if child.ownership_lost:
                    if child.process.poll() is not None:
                        # A contained child may no longer finish its durable
                        # Run.  Its result is deliberately discarded; the
                        # durable containment record is the authoritative
                        # recovery boundary.
                        child.process.stdout.read() if child.process.stdout is not None else ""
                        child.process.wait()
                        log.warning("Jobs contained child exited: run=%s", child.run_id)
                        del children[run_id]
                    elif child.job_key == "identity-reassessment":
                        _mark_ownership_lost(child)
                    continue
                if _stop_expired_identity(child, time.monotonic()):
                    continue
                try:
                    child.progress.heartbeat()
                except operator_job_queue.JobProgressRejected:
                    _mark_ownership_lost(child)
                    log.warning(
                        "Jobs child lost durable ownership; isolating contained run: run=%s",
                        child.run_id,
                    )
                    continue
                except Exception:
                    log.exception("Jobs child heartbeat failed: run=%s", child.run_id)
                if child.process.poll() is not None:
                    try:
                        _finish_child(child)
                    except Exception:
                        log.exception("Jobs child finish transition failed: run=%s", child.run_id)
                        try:
                            operator_job_queue._interrupt_v1(
                                child.run_id,
                                child.claim_token,
                                "Jobs worker could not record the exited child result; verify effects before retrying.",
                            )
                        except Exception:
                            log.exception("Jobs child containment failed: run=%s", child.run_id)
                    del children[run_id]
            if not _stopping:
                operator_job_queue.dispatch_ready_v1()
            while not _stopping and len(children) < EMERGENCY_CHILD_CAPACITY:
                child = _start_child(worker_incarnation)
                if child is None:
                    break
                children[child.run_id] = child
            time.sleep(_POLL_SECONDS)
    finally:
        _READY_PATH.unlink(missing_ok=True)
        _drain_children(children, _SHUTDOWN_GRACE_SECONDS)
        _shutdown_children(children)
        operator_job_queue.stop_runtime("worker", worker_incarnation)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the dedicated Jobs worker.")
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args()
    if args.healthcheck:
        raise SystemExit(healthcheck())
    raise SystemExit(run())


if __name__ == "__main__":
    main()
