"""The long-running service: schedule, catch-up after a restart, health."""

import logging
import signal
import threading
import time
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler

from runner import config, engine, store
from runner.jobs import JOBS, Job

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 30
HEARTBEAT_LIMIT = 180


def is_overdue(job: Job, baseline: datetime, now: datetime) -> bool:
    """True if a scheduled time has passed since the last successful start."""
    due = job.trigger.get_next_fire_time(None, baseline + timedelta(microseconds=1))
    return due is not None and due <= now


def _heartbeat() -> None:
    (config.data_dir() / "heartbeat").write_text(str(time.time()), encoding="utf-8")


def healthy() -> bool:
    try:
        last = float((config.data_dir() / "heartbeat").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return time.time() - last < HEARTBEAT_LIMIT


def build_scheduler(jobs, stop: threading.Event) -> BackgroundScheduler:
    scheduler = BackgroundScheduler(
        executors={
            # One thread per job, so a long job never delays another.
            "default": ThreadPoolExecutor(max(len(jobs), 1)),
            "heartbeat": ThreadPoolExecutor(1),
        },
        # Run late rather than not at all, once, and never beside itself.
        job_defaults={"misfire_grace_time": None, "coalesce": True, "max_instances": 1},
        timezone="UTC",
    )
    # Written by the scheduler itself, so a stuck scheduler shows as unhealthy.
    scheduler.add_job(
        _heartbeat,
        "interval",
        seconds=HEARTBEAT_SECONDS,
        executor="heartbeat",
        next_run_time=store.now(),
    )
    for job in jobs:
        now = store.now()
        extra = {}
        if is_overdue(job, store.baseline(job.name), now):
            log.info("%s is overdue; running now", job.name)
            extra["next_run_time"] = now
        scheduler.add_job(engine.run_job, job.trigger, args=[job, stop], id=job.name, **extra)
    return scheduler


def serve(jobs=JOBS) -> None:
    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())

    store.init([job.name for job in jobs])
    abandoned = store.close_abandoned_runs()
    if abandoned:
        log.warning("Closed %s run(s) left open by the previous stop", abandoned)

    live = config.live_jobs(config.load_settings())
    for unknown in sorted(live - {job.name for job in jobs}):
        log.error("%s names an unknown job: %s", config.LIVE_JOBS, unknown)

    scheduler = build_scheduler(jobs, stop)
    scheduler.start()
    for job in jobs:
        mode = "live" if job.name in live else "preview"
        next_run = scheduler.get_job(job.name).next_run_time
        log.info("%s (%s): next run %s", job.name, mode, next_run)
    while not stop.wait(3600):
        pass
    log.info("Stopping")
    scheduler.shutdown(wait=True)
