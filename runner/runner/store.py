"""Run log and per-job state, in SQLite on the data volume."""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from runner import config

KEEP_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    mode TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,  -- running, success, failed, interrupted, busy
    detail TEXT
);
CREATE INDEX IF NOT EXISTS runs_job ON runs (job, id);
CREATE TABLE IF NOT EXISTS job_state (
    job TEXT PRIMARY KEY,
    first_seen_at TEXT NOT NULL,
    last_success_at TEXT,          -- start time of the last successful run
    failure_notified INTEGER NOT NULL DEFAULT 0
);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


@contextmanager
def _db():
    con = sqlite3.connect(config.data_dir() / "runner.db", timeout=30)
    con.row_factory = sqlite3.Row
    try:
        with con:
            yield con
    finally:
        con.close()


def init(job_names) -> None:
    with _db() as con:
        con.executescript(SCHEMA)
        con.executemany(
            "INSERT OR IGNORE INTO job_state (job, first_seen_at) VALUES (?, ?)",
            [(name, _text(now())) for name in job_names],
        )


def close_abandoned_runs() -> int:
    """Close runs left open by a stopped service. Call only at service start."""
    with _db() as con:
        return con.execute(
            "UPDATE runs SET status = 'interrupted', finished_at = ?,"
            " detail = 'service stopped' WHERE status = 'running'",
            (_text(now()),),
        ).rowcount


def start_run(job: str, attempt: int, mode: str) -> int:
    with _db() as con:
        return con.execute(
            "INSERT INTO runs (job, attempt, mode, started_at, status)"
            " VALUES (?, ?, ?, ?, 'running')",
            (job, attempt, mode, _text(now())),
        ).lastrowid


def finish_run(run_id: int, status: str, detail: str) -> None:
    with _db() as con:
        con.execute(
            "UPDATE runs SET status = ?, detail = ?, finished_at = ? WHERE id = ?",
            (status, detail, _text(now()), run_id),
        )
        if status == "success":
            con.execute(
                "UPDATE job_state SET failure_notified = 0, last_success_at ="
                " (SELECT started_at FROM runs WHERE id = ?)"
                " WHERE job = (SELECT job FROM runs WHERE id = ?)",
                (run_id, run_id),
            )


def baseline(job: str) -> datetime:
    """Last success or, for a job that never succeeded, when it was first seen."""
    with _db() as con:
        row = con.execute(
            "SELECT COALESCE(last_success_at, first_seen_at) AS at FROM job_state WHERE job = ?",
            (job,),
        ).fetchone()
    return datetime.fromisoformat(row["at"])


def failure_notified(job: str) -> bool:
    with _db() as con:
        row = con.execute(
            "SELECT failure_notified FROM job_state WHERE job = ?", (job,)
        ).fetchone()
    return bool(row["failure_notified"])


def set_failure_notified(job: str) -> None:
    with _db() as con:
        con.execute("UPDATE job_state SET failure_notified = 1 WHERE job = ?", (job,))


def recent_runs(limit: int = 20) -> list[sqlite3.Row]:
    with _db() as con:
        return con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def prune() -> list[int]:
    """Delete runs older than KEEP_DAYS and return their IDs."""
    cutoff = _text(now() - timedelta(days=KEEP_DAYS))
    with _db() as con:
        ids = [
            row["id"]
            for row in con.execute(
                "SELECT id FROM runs WHERE started_at < ? AND status <> 'running'", (cutoff,)
            )
        ]
        con.executemany("DELETE FROM runs WHERE id = ?", [(i,) for i in ids])
    return ids
