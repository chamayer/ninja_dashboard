# PLAN-058 — Runner service

Status: active. Defined 2026-12-31; build approved 2027-01-01.

## Goal

One small service in the `ninja-dashboard` compose stack that reliably runs
jobs that do not depend on Operations data:

| Job | Schedule | Today |
|---|---|---|
| Domain inventory | monthly | dry run only, on AMR-BP-APP01 |
| Ninja policy sync to GitHub | every 15 minutes | Ninja scheduled script on APP01 |
| Ninja script sync to GitHub | every 15 minutes | Ninja scheduled script on APP01 |

Not in scope: the Operations Jobs engine, Operations database, web screens, or
changes to what the syncs publish.

## Design

- Container `operations-runner`: new compose service `runner`, built only from
  `./runner`, so pushes that do not touch this folder should not recreate it.
- Own image (Python 3.12). Headless Chrome and gitleaks 8.30.1 are added with the
  sync jobs in phase 4.
- Own network, so it cannot reach Postgres or the ingest endpoints.
- No published ports, no Postgres access. Outbound only.
- Own settings folder on `am-ch-01`, mounted read-only:
  `/amr-ch-01_data/operations-runner/`. No other service mounts it.
- Own data volume: run log, sync state, Zendesk search position.
- Scheduler: APScheduler (already used by `ingest`).

### Run rules

- Each job runs in its own process with a time limit.
- Never two copies of the same job.
- One retry after a failure.
- After a restart, run any job whose last successful run is overdue.
- Chat message on failure (one per failure streak) and after each domain run.
- A job can be set to preview mode, which writes nothing outside the service.
  Every job starts in preview mode.

## Domain inventory job

Sources: Microsoft 365 (CIPP), Google (list from APP01), Cloudflare, Zendesk
organizations and ticket text, Hudu websites, assets and articles, DMARC Manager.

| Where a domain is seen | Result |
|---|---|
| M365, Google, Cloudflare, Zendesk organization | added to Hudu |
| Hudu website or asset under a client | added to Hudu |
| Hudu article, or ticket text with a strong indicator | listed as a question |
| Excluded, ignore list, or not in DNS | skipped |

Strong indicator: a registrar or DNS notice naming it, a change request for it,
client users sending mail from it, a redirect to or from a known client domain,
or a name matching the client.

- Hudu is the only record. No decision tracking; a plain ignore-list file holds
  vendor and filter domains.
- Before creating, check Hudu by name, so a rerun makes no duplicates.
- On existing records, update only looked-up values (nameservers, expiry, mail,
  web hosting, last verified). Never delete. Never change typed fields.
- A source that fails is reported as not checked. It never means a domain is gone.
- Expiry lookups run several at a time, within registry limits.

Google: GAM stays on APP01. A monthly APP01 task commits its domain list to a
private `a-m-rose` repository, which the runner reads. If the list is older
than 35 days, the report says Google was not checked.

## Certificate job

Runs daily. No new credentials: it uses the Hudu, Cloudflare and Chat access
listed below.

**Discovery** (weekly) builds the list of names to check:

- Every Hudu domain asset, plus `www`.
- Address and alias records in the Cloudflare zones, for subdomains such as
  remote, vpn and mail.
- Public certificate logs (`crt.sh`) for domains we do not host DNS for. It is
  rate-limited and often fails, so it adds names but is never the only source.

**Monitoring** (daily) opens port 443 on each name and records expiry, issuer,
name match and trust.

| Result | Action |
|---|---|
| Expires within 14 days, expired, or wrong name | listed in the Chat message |
| Same problem as yesterday | not repeated until 7 or 1 days remain |
| Name that never answered on 443 | ignored |
| Name that answered before and now does not | listed |

- State is kept in the service volume. Nothing is written to Hudu at first.
- Check first: that `am-ch-01` sees real certificates. The office PC does not;
  the content filter replaces the issuer (expiry dates still matched Hudu on 30
  of 31 sites on 2027-01-01).
- Not covered: internal certificates and non-443 services (RDP, LDAPS, SMTP).

## Credentials (names only)

| Job | Needs |
|---|---|
| Domain | CIPP client, Cloudflare read token, Zendesk read OAuth client, Hudu API key, Chat webhook |
| Policy sync | Ninja technician login and authenticator secret, Ninja API client, GitHub token, redact key |
| Script sync | Ninja technician login and authenticator secret, GitHub token, redact key |

- Values go only in the settings folder, readable on the host by root and by
  group 10001, which the container runs as.
- The syncs must reuse the current redact key, or every redacted value changes.
- The keys stored on APP01 are bound to that machine and are entered again.

## Phases

Each phase ends with a check, and needs approval before the next.

1. **Domain rules.** Preview on APP01 with the rules above: exact records it
   would create and fields it would change. Done when the list is accepted.
2. **Service skeleton.** Scheduler, run log, Chat messages, preview mode.
   Done when it survives a restart and catches up a missed run.
3. **Domain job** in the runner, preview first, then writing enabled.
   Check first: that the host's outbound IP is allowed on the CIPP and
   Cloudflare keys, and that the Hudu key can create records.
4. **Policy sync** in preview beside APP01. Done when a week of output matches.
   Then disable the APP01 schedule and enable writing here.
5. **Script sync**, the same way. The publish process does not change.
   Check first: the Windows-specific paths in the sync code on Linux.

At each cutover the sync code moves from `Ninja-Scripts` into `runner/`, so
there is one copy. Rollback: re-enable the APP01 schedule and set the job back
to preview.

## Risks

- A push that changes `runner/` or its compose entry restarts the service.
- A broken compose file affects the whole stack.
- Runner runs do not appear on the Operations Jobs screen or in its alerting.
- The service holds write access to Hudu and GitHub and a Ninja technician login.
- Nothing reports a dead runner. A missing monthly message is the signal for the
  domain job; phase 2 adds a daily heartbeat check in Zabbix if wanted.

## Validation

- Unit tests for the domain rules and the scheduler, run without live services.
- Image builds happen on `am-ch-01`, not on a workstation.
- Each cutover is checked against real output before APP01 is disabled.

## Current checkpoint

Phase 2 is prepared as release 0.145.0, not deployed: the service in `runner/`, and the
`runner` service, network and volume in `docker-compose.yml`. Its only job is
`selfcheck` (daily, writes nothing outside the service).

- Checked on `am-ch-01` on 2027-01-01 in throwaway containers, since removed:
  image build (129 MB), all 20 unit tests, healthy start as user 10001, settings
  read with mode 640, catch-up of a missed run after a restart, no extra run when
  nothing was missed, clean stop.
- Not checked: a real Chat message, and deployment through Portainer.
- The phase 1 preview on APP01 has not been run.
- Tests do not run on the workstation (user instruction).

Next action: create the settings folder (see `README.md`), then push approval. A
push deploys the whole stack. Then verify the container and one Chat message.
