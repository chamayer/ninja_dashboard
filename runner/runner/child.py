"""Runs one job in its own process: python -m runner.child <name> <entry>.

The process holds the job's lock for as long as it lives, so a second copy
cannot start whether it comes from the schedule or from a manual run.
"""

import importlib
import os
import sys
from pathlib import Path

from runner import config
from runner.jobs import Context

EXIT_BUSY = 75


def _lock(path: Path):
    handle = open(path, "a+b")
    try:
        if os.name == "nt":  # unit tests on a workstation
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        handle.close()
        return None
    return handle


def main() -> int:
    name, entry = sys.argv[1:3]
    locks = config.data_dir() / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    lock = _lock(locks / f"{name}.lock")
    if lock is None:
        return EXIT_BUSY

    job_dir = config.data_dir() / "jobs" / name
    job_dir.mkdir(parents=True, exist_ok=True)
    needs = [n for n in os.environ.get("RUNNER_JOB_SETTINGS", "").split(",") if n]
    context = Context(
        # Anything other than an explicit "live" is a preview.
        preview=os.environ.get("RUNNER_JOB_MODE") != "live",
        settings={n: os.environ[n] for n in needs},
        data_dir=job_dir,
    )
    module, function = entry.split(":")
    summary = getattr(importlib.import_module(module), function)(context)
    Path(os.environ["RUNNER_JOB_SUMMARY"]).write_text(summary or "", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
