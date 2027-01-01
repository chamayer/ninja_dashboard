"""Command line: python -m runner serve | run <job> | status | health."""

import argparse
import logging
import sys

from runner import config, engine, service, store
from runner.jobs import JOBS


def main() -> int:
    parser = argparse.ArgumentParser(prog="runner")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the schedule")
    commands.add_parser("status", help="show recent runs")
    commands.add_parser("health", help="exit 0 if the scheduler is alive")
    run = commands.add_parser("run", help="run one job now, in its configured mode")
    run.add_argument("job", choices=[job.name for job in JOBS])
    args = parser.parse_args()

    if args.command == "health":
        return 0 if service.healthy() else 1

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    config.data_dir().mkdir(parents=True, exist_ok=True)

    if args.command == "serve":
        service.serve()
        return 0

    store.init([job.name for job in JOBS])
    if args.command == "run":
        job = next(job for job in JOBS if job.name == args.job)
        return 0 if engine.run_job(job) == "success" else 1

    for row in store.recent_runs():
        print(
            f"{row['id']:>6}  {row['started_at'][:19]}Z  {row['job']:<18} {row['mode']:<8}"
            f" {row['status']:<12} {(row['detail'] or '').partition(chr(10))[0]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
