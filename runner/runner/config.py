"""Folders and settings.

Settings come from one file, <settings folder>/.env. It is read again for every
run, so an edit needs no restart. Values are never put in the service's own
environment; a job receives only the settings it declares.
"""

import os
from pathlib import Path

from dotenv import dotenv_values

LIVE_JOBS = "RUNNER_LIVE_JOBS"
CHAT_WEBHOOK = "RUNNER_CHAT_WEBHOOK"


def data_dir() -> Path:
    return Path(os.environ.get("RUNNER_DATA_DIR", "/data"))


def load_settings() -> dict[str, str]:
    path = Path(os.environ.get("RUNNER_SETTINGS_DIR", "/settings")) / ".env"
    if not path.is_file():
        return {}
    # No ${NAME} expansion: a password may legitimately contain it.
    return {k: v for k, v in dotenv_values(path, interpolate=False).items() if v}


def live_jobs(settings: dict[str, str]) -> set[str]:
    """Names of the jobs allowed to write. Every other job runs in preview."""
    return {n.strip() for n in settings.get(LIVE_JOBS, "").split(",") if n.strip()}
