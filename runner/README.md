# Runner service

Runs scheduled jobs that do not use Operations data. Scope, phases and approval
gates are in [PLAN.md](PLAN.md) (PLAN-058).

## Settings

One file on `am-ch-01`: `/amr-ch-01_data/operations-runner/.env`. The container runs
as user and group 10001, so the folder is `root:10001` mode 750 and the file is
`root:10001` mode 640. It is read again for every run; edits need no restart.

| Name | Use |
|---|---|
| `RUNNER_CHAT_WEBHOOK` | Google Chat webhook for failures and job summaries |
| `RUNNER_LIVE_JOBS` | Comma-separated jobs allowed to write. All others run in preview |

Each job also lists the settings it needs in `runner/jobs/__init__.py`,
and receives only those.

## Commands

On the host:

```
docker exec operations-runner python -m runner status
docker exec operations-runner python -m runner run selfcheck
```

Job output is in `/data/logs/<run id>.log`. Runs and logs are kept 90 days.

## Behavior

- Each job runs in its own process with a time limit, never two copies at once.
- A failed run is retried once after a minute. One Chat message is sent per
  failure streak.
- At start, a job runs at once if a scheduled time has passed since its last
  success. A new job waits for its first scheduled time.
- A run cut off by a restart is logged as `interrupted`, not as a failure.

## Adding a job

Write a module with `run(ctx)` in `runner/jobs/` and add it to `JOBS`. The
job must write nothing outside `ctx.data_dir` while `ctx.preview` is true; the
service cannot enforce that.

## Tests

From this folder, on Linux and not on a workstation:
`python -m unittest discover -s tests -t .`
