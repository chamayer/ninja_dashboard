"""Runs a job: separate process, time limit, one retry, run log, Chat message."""

import logging
import os
import signal
import subprocess
import sys
import threading
import time

from runner import chat, config, store
from runner.child import EXIT_BUSY
from runner.jobs import Job

log = logging.getLogger(__name__)

RETRY_DELAY = 60.0
STOP_GRACE = 10.0


def _log_path(run_id: int):
    return config.data_dir() / "logs" / f"{run_id}.log"


def _stop_process(process: subprocess.Popen) -> None:
    """Stop the job and anything it started, such as a browser."""

    def send(name: str) -> None:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, getattr(signal, name))
        except ProcessLookupError:
            pass

    send("SIGTERM")
    try:
        process.wait(STOP_GRACE)
    except subprocess.TimeoutExpired:
        pass
    send("SIGKILL")
    process.wait()


def _attempt(job: Job, attempt: int, settings: dict, mode: str, stop: threading.Event):
    """Run the job once. Returns (status, detail, run ID)."""
    run_id = store.start_run(job.name, attempt, mode)
    status, detail = "interrupted", "service stopped"
    summary_path = config.data_dir() / "logs" / f"{run_id}.summary"
    try:
        missing = [name for name in job.needs if not settings.get(name)]
        if missing:
            status, detail = "failed", "missing settings: " + ", ".join(missing)
            return status, detail, run_id

        _log_path(run_id).parent.mkdir(parents=True, exist_ok=True)
        env = os.environ | {name: settings[name] for name in job.needs}
        env |= {
            "RUNNER_JOB_MODE": mode,
            "RUNNER_JOB_SETTINGS": ",".join(job.needs),
            "RUNNER_JOB_SUMMARY": str(summary_path),
        }
        with open(_log_path(run_id), "wb") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "runner.child", job.name, job.entry],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            deadline = time.monotonic() + job.timeout
            try:
                while process.poll() is None:
                    if stop.wait(0.2):
                        return status, detail, run_id
                    if time.monotonic() > deadline:
                        status, detail = "failed", f"timed out after {job.timeout:g} seconds"
                        return status, detail, run_id
            finally:
                # Also after a normal exit: a job may leave processes behind.
                _stop_process(process)

        if process.returncode == 0:
            status, detail = "success", summary_path.read_text(encoding="utf-8")
        elif process.returncode == EXIT_BUSY:
            status, detail = "busy", "another copy is running"
        else:
            status, detail = "failed", f"exit code {process.returncode}"
        return status, detail, run_id
    except Exception as exc:
        log.exception("%s: run %s could not be completed", job.name, run_id)
        status, detail = "failed", f"runner error: {type(exc).__name__}"
        return status, detail, run_id
    finally:
        summary_path.unlink(missing_ok=True)
        store.finish_run(run_id, status, detail)
        log.info("%s: run %s (%s, attempt %s) %s", job.name, run_id, mode, attempt, status)


def run_job(job: Job, stop: threading.Event | None = None) -> str:
    """Run a job, with one retry after a failure. Returns the final status."""
    stop = stop or threading.Event()
    for attempt in (1, 2):
        settings = config.load_settings()
        mode = "live" if job.name in config.live_jobs(settings) else "preview"
        status, detail, run_id = _attempt(job, attempt, settings, mode, stop)
        if status != "failed" or attempt == 2:
            break
        if stop.wait(RETRY_DELAY):
            return "interrupted"

    label = f"{job.name} [preview]" if mode == "preview" else job.name
    if status == "failed" and not store.failure_notified(job.name):
        # Job output can hold client data, so the message only points to it.
        text = f"operations-runner: {label} failed twice ({detail}). Log: run {run_id} on the runner volume."
        if chat.send(settings, text):
            store.set_failure_notified(job.name)
    elif status == "success" and job.announce:
        chat.send(settings, f"operations-runner: {label} finished.\n{detail}")

    for old_id in store.prune():
        _log_path(old_id).unlink(missing_ok=True)
    return status
