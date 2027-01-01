"""The job list.

To add a job, write a module with `run(ctx) -> str | None` and list it in JOBS.
The returned text is the run summary. Raise an exception to report a failure.
A job must write nothing outside ctx.data_dir while ctx.preview is true.
"""

from dataclasses import dataclass
from pathlib import Path

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger

TIME_ZONE = "America/New_York"


@dataclass(frozen=True)
class Job:
    name: str
    entry: str  # "module:function"
    trigger: BaseTrigger
    timeout: float  # seconds, for each attempt
    needs: tuple[str, ...] = ()  # settings passed to the job; all are required
    announce: bool = False  # also post the summary to Chat after a success


@dataclass(frozen=True)
class Context:
    preview: bool
    settings: dict[str, str]
    data_dir: Path  # the job's own folder, kept between runs


JOBS = (
    Job(
        name="selfcheck",
        entry="runner.jobs.selfcheck:run",
        trigger=CronTrigger(hour=6, minute=0, timezone=TIME_ZONE),
        timeout=60,
    ),
)
