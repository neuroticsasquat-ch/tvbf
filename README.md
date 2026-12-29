# tvbf

The TV Binge Friend monorepo: the FastAPI backend at the root, and the React SPA under
[`frontend/`](frontend/README.md) (NEU-2235). `task up` starts both; the frontend's tasks are `task fe:*`.

The backend is a FastAPI service backing TV Binge Friend. Four main subsystems today:

- **TMDB ingestion** — mirrors the TMDB catalog (shows, seasons, episodes, networks, genres, alternative titles, credits) into the local `catalog` schema via a full pass, a daily delta and a credits backfill. The TV Maze ingest it replaced was retired in NEU-1050; the `tvmaze` schema still holds its data until NEU-1051 drops it.
- **Browse API** — gated read endpoints over the mirrored catalog: search (name + AKA), filter, sort, paginate, detail.
- **User service** — invite-gated signup, password login, session cookies, account self-service.
- **Watchlist** — per-user show membership, episode-watched tracking, derived "watch next" / "upcoming" feeds.

Friend connections and the social layer land in later phases.

Stack: Python 3.13, FastAPI, SQLAlchemy 2 (async) + asyncpg, Alembic, Pydantic v2, httpx. Ruff, pyright, pytest. Packaged as a single container — no local Python required.

## Prerequisites

- Docker.
- [`go-task`](https://taskfile.dev).
- The shared `tbc-localdev-infra` stack (Postgres 17, Traefik with TLS for `*.localhost`, Mailpit) running on the external `proxy` Docker network.

## Quick start

```sh
# Bring up the shared infra if it isn't already.
task infra:up

# Build, start, create databases, run migrations.
task build
task up
task db:init          # creates tvbf and tvbf_test databases (idempotent)
task migrate          # alembic upgrade head

# Verify.
curl -sk https://api.tvbf.localhost/healthz   # -> {"status":"ok"}
task test
```

Frontend serves at `https://app.tvbf.localhost`; backend at `https://api.tvbf.localhost`. Cookies are scoped to `.tvbf.localhost` so the SPA's session cookie reaches the API.

`task -l` lists every target.

## Development

Everything runs inside the container via `task`:

| Task | Purpose |
|---|---|
| `task up` / `task down` / `task build` | container lifecycle |
| `task logs` | stream container logs (Ctrl+C to detach; container keeps running) |
| `task shell` | bash inside the container |
| `task test` | full pytest suite |
| `task test -- tests/integration/routers/test_browse.py::test_name` | run a single test or file (args forwarded) |
| `task lint` / `task format` | `ruff check` / `ruff format` |
| `task typecheck` | `pyright` |
| `task coverage` | pytest with coverage; HTML lands in `./htmlcov/` |
| `task migrate` | `alembic upgrade head` |
| `task makemigration -- "msg"` | autogenerate a new migration |

Tests are split into `tests/unit/` (pure-Python, no DB) and `tests/integration/` (real session against `tvbf_test`). Source is bind-mounted, so uvicorn's `--reload` picks up edits without a rebuild. Dependency changes (`pyproject.toml`) require `task build`.

## Health

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | liveness — process is responding |
| `GET /readyz` | readiness — process is up AND can reach Postgres (`SELECT 1`). Returns `503` if the DB is unreachable. |

The Docker `healthcheck` in `docker-compose.yml` probes `/healthz`.

## Auth

Invite-gated. Signup requires a valid invite code (issued via the admin endpoints below). Login establishes a server-side session and a cookie scoped to `.tvbf.localhost`. All `/me/*` and browse endpoints require the session cookie.

| Endpoint | Purpose |
|---|---|
| `POST /auth/signup` | create account; consumes invite code |
| `POST /auth/login` | password login; sets session cookie |
| `POST /auth/logout` | end current session |
| `POST /auth/logout-all` | end every active session for the current user |

Login attempts are rate-limited via `app.login_attempt`. Sessions live in `app.session` with `expires_at`, which slides: a session ends after `SESSION_TTL_DAYS` (default 30) without use, not that long after login.

## Browse API

Gated by the session cookie. Every response carries `Cache-Control: public, max-age=300`. CORS is restricted to `CORS_ALLOWED_ORIGINS` (default `https://app.tvbf.localhost`).

| Endpoint | Purpose |
|---|---|
| `GET /shows` | paginated list — supports `search`, `status`, `genre` (repeatable, AND), `network` (repeatable, OR), `language`, `type`, `sort`, `page`, `per_page` |
| `GET /shows/{id}` | full show detail with embedded seasons |
| `GET /shows/{id}/seasons` | seasons array for a show |
| `GET /shows/{id}/episodes` | episodes array for a show; optional `?season=N` |
| `GET /episodes/{id}` | single episode detail |
| `GET /genres` | full genre list (flat, no pagination — ~30 rows) |
| `GET /networks` | full network list (flat, no pagination — ~400 rows) |

`search` matches when every token is in the show's primary name, or every token is in one of its AKA names (token-AND, accent- and punctuation-folded). A query whose tokens are all shorter than three characters (`er`, `24 h`) matches the start of a title rather than anywhere in it. When the match is via AKA only, the response row carries `matched_aka` so the UI can show *why* a foreign-titled show came back.

Pagination is offset-based. `page` ≤ 1000, `per_page` ≤ 100. Sort keys: `name`, `-name`, `premiered`, `-premiered`, `tvmaze_updated`, `-tvmaze_updated`, `last_aired`, `-last_aired` (the latest regular episode aired on or before today, UTC), `popularity`, `-popularity` (TMDB's score, refreshed nightly; unscored shows last either way). Episodes per show are returned in one response; no pagination on that list.

FastAPI's auto-generated API docs are at `/docs` (Swagger UI) and `/redoc`.

## /me — user-scoped state

Session-cookie-gated. All routes act on the calling user.

| Endpoint | Purpose |
|---|---|
| `GET /me` | current user profile |
| `DELETE /me` | self-delete account (cascades to sessions and watch state) |
| `POST /me/password` | change password |
| `GET /me/shows` | watchlist with derived progress + next-episode |
| `PUT /me/shows/{show_id}` | add a show to watchlist |
| `DELETE /me/shows/{show_id}` | remove a show from watchlist |
| `GET /me/watch-next` | next unwatched episode per show on the watchlist |
| `GET /me/upcoming` | upcoming episodes for shows on the watchlist |
| `GET /me/shows/{show_id}/episodes/watched` | watched-episode IDs for a show |
| `POST /me/episodes/{episode_id}/watch` | mark an episode watched |
| `DELETE /me/episodes/{episode_id}/watch` | unmark an episode |
| `POST /me/shows/{show_id}/seasons/{n}/watch` | mark every aired episode in a season |
| `DELETE /me/shows/{show_id}/seasons/{n}/watch` | unmark every episode in a season |
| `POST /me/shows/{show_id}/watch` | mark every aired episode of a show |
| `DELETE /me/shows/{show_id}/watch` | unmark every episode of a show |
| `GET /me/shows/{show_id}/season-progress` | per-season counts (watched / aired / total) |

## Admin endpoints

Guarded by `Authorization: Bearer $ADMIN_TOKEN` (default `dev-secret-change-me` in localdev — override via compose or `.env`). Server-to-server only; never exposed to the browser.

| Endpoint | Purpose |
|---|---|
| `POST /admin/catalog-ingest` | kicks off the full TMDB catalog pass as an in-process async task; returns `202 + run_id` |
| `GET /admin/catalog-ingest/{run_id}` | poll that pass's progress |
| `POST /admin/catalog-update` | run one TMDB delta by hand (in-process async) |
| `GET /admin/ingest/{run_id}` | status of a run of **any** kind — how a run with no status route of its own is polled |
| `POST /admin/invites` | create an invite code |
| `GET /admin/invites` | list every invite (consumed and unconsumed) |
| `POST /admin/debug/raise-test-error` | raise a deliberate `TelemetryTestError` (500) to prove the error path — see [Errors and observability](#errors-and-observability) |

Convenience wrappers: `task ingest:catalog`, `task ingest:catalog:status -- <uuid>`, `task update:catalog`, `task ingest:status -- <uuid>`, `task debug:raise-test-error`.

A full catalog pass is ~229k series and takes ~8.7 hours: the loop is sequential, so latency binds at ~7.6 req/s, far under the TMDB proxy's 30 req/s budget. It is **resumable** — `catalog.show.tmdb_synced_at` is its watermark, so re-triggering only fetches what a previous attempt did not finish. The startup lifespan hook cancels any `running` run whose `last_progress_at` exceeds `INGEST_STALE_RUN_MINUTES` (default 15).

The daily delta, `python -m tvbf.jobs.catalog_update`, runs on the Prefect worker (`tvbf-worker`) as the `tvbf-catalog-delta` deployment, and its exit code *is* the result; `HEALTHCHECK_CATALOG_URL` is an Uptime Kuma push URL — the deadman for the case the scheduler cannot see, which is the job never running at all. The nightly airdate reconcile, `python -m tvbf.jobs.airdate_reconcile`, runs there too, as `tvbf-airdate-reconcile`, with its own `HEALTHCHECK_AIRDATE_URL`. Its row's *Runs after* column names the delta, so while a delta run Prefect started is still in flight the reconcile waits, for at most 45 minutes, before it starts. Both schedules and that order are rows of `orchestration/flows/deployments.py` (NEU-2557). Every scheduled job's `HEALTHCHECK_*_URL` is the same kind of push URL (NEU-1581): one `?status=up&msg=ok&ping=<ms>` on success, one `?status=down&msg=<reason>` on failure, no start ping, and silence when another run of the same job is already in flight.

Push notifications go out from two more scheduled jobs (NEU-1540): `python -m tvbf.jobs.push_airs_today` (`task push:airs-today` by hand) sends today's airs-today pushes, and `python -m tvbf.jobs.push_events` (`task push:events`) sends the show-change pushes — premiere set or moved, ended, revived — then purges delivery rows and catalog events older than 90 days. Both retire dead subscriptions. **First deploy:** run `task vapid:generate -- --subject mailto:<ops address>` and set the three `VAPID_*` values in Coolify's env, on the API (which serves the public key and the test send) and on the worker (which sends) both (generating a new set later is a rotation that invalidates every subscription); create two Uptime Kuma push monitors and set `HEALTHCHECK_PUSH_AIRS_TODAY_URL` and `HEALTHCHECK_PUSH_EVENTS_URL` to their push URLs, and any `PUSH_AIRS_TODAY_DAILY_CAP` / `PUSH_EVENTS_DAILY_CAP`, on the worker and on the API (kept there for the rollback, which puts the jobs back on Coolify tasks in that container). None of these is in either compose file, so each is set in that resource's Coolify UI. The Prefect worker (`tvbf-worker`) runs both jobs, as the `tvbf-push-airs-today` and `tvbf-push-events` deployments (NEU-2559), and their schedules are rows of `orchestration/flows/deployments.py`. Both read what the catalog delta and the airdate reconcile wrote, so each row's *Runs after* column names those two: while a run of either that Prefect started is still in flight, the push waits, for at most 45 minutes, then sends whatever happened upstream. Each job exits 1 without VAPID keys, and otherwise only when every send failed.

The weekly recommendations job runs on the worker too, as the `tvbf-weekly-recommendations` deployment, Mondays at 12:15 UTC (NEU-2561); its schedule is a row of `orchestration/flows/deployments.py`. Since NEU-2564 it sends the week as one DeepInfra batch: the row runs `python -m tvbf.jobs.recommendations_submit`, and as submit ends the flow starts a `tvbf-batch-wait` run, which asks `python -m tvbf.jobs.recommendations_outstanding`, runs `python -m tvbf.jobs.recommendations_collect` while a batch has work, and schedules its own next look at the time the app names, with a daily look at 18:07 UTC behind it. The synchronous pass, `python -m tvbf.jobs.weekly_recommendations` (`task recommend:weekly`), is kept as the hand path and the rollback. The row's *Runs after* column names the catalog delta, so while a delta run Prefect started is still in flight submit waits, for at most 45 minutes, before it starts. Its deadman is `HEALTHCHECK_RECOMMENDATIONS_URL`. It needs `DEEPINFRA_API_KEY`, `RECOMMENDATION_MODEL` and that URL (and any `RECOMMENDATION_CONCURRENCY`) in the Coolify UI of both resources: the worker runs the schedule, and the API runs `POST /admin/recommendations`. A second pass started while one runs finds the advisory lock held, logs, and exits 0.

Invite codes never expire — they consume on first use. Revoke an unredeemed invite by deleting its row.

## Errors and observability

Two signals, one build identity (the ops repo's instrumentation contract):

- **Errors** go to Bugsink through the Sentry SDK (`SENTRY_DSN` holds the Bugsink DSN; unset disables it). Bugsink alerts Discord `#alerts` on a new issue, a regression or an unmute.
- **Traces, logs and metrics** go to SigNoz through `opentelemetry-instrument` (the Dockerfile's `CMD`).

Sentry's `release` and `environment` are read back from OTel's own resource attributes in `src/tvbf/telemetry.py`, so the two always agree: `release == service.version == SOURCE_COMMIT` and `environment == deployment.environment`. When the resource attributes carry a value it is used verbatim, `unknown` included, so Sentry never reports a build SigNoz did not. Without them (local dev) the fallbacks are `SOURCE_COMMIT`, then `GIT_SHA`, then `unknown` for the release, and `ENVIRONMENT`, then `development` for the environment. Startup logs the resolved pair beside what OTel was given:

```
INFO     tvbf.telemetry: telemetry: release=<sha> environment=production otel service.version=<sha> deployment.environment=production sentry=on
```

The deployment must set:

| Var | Where | Value |
|---|---|---|
| `OTEL_RESOURCE_ATTRIBUTES` | `docker-compose.prod.yml` | `service.name=tvbf-backend,deployment.environment=production,service.version=$SOURCE_COMMIT` |
| `SOURCE_COMMIT` | Coolify ("Include SOURCE_COMMIT in build" on) | the deployed git SHA — without the setting it is the literal `unknown` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Coolify | the SigNoz collector on the internal Docker network; never committed |
| `SENTRY_DSN` | Coolify | the Bugsink project DSN |

Startup warns when `OTEL_EXPORTER_OTLP_ENDPOINT` is set but `OTEL_RESOURCE_ATTRIBUTES` is missing `service.version` or `deployment.environment`.

**Handled errors.** An exception that escapes a request is recorded on its span by the instrumentation. One the code catches, logs and carries on past (a failed notification email, a show a job skipped, a best-effort pass inside the catalog delta) never reaches it, so the trace would read as a clean success. Neither does one translated into an `HTTPException`, because Starlette turns that into a response inside the app, so the span shows only the 5xx and loses the cause. Those sites call `record_handled_exception(exc)` from `src/tvbf/telemetry.py`, which records the exception as an `exception` event on the current span and sets the span status to error. It does nothing when no span is recording: under tests, in the scheduled jobs (which run as plain `python -m`, without `opentelemetry-instrument`), and in a background task whose request span has already closed. A site that re-raises the exception itself needs no call. Handled errors are **not** sent to Bugsink: handled means "not an incident".

**Test error.** `POST /admin/debug/raise-test-error` (bearer `ADMIN_TOKEN`; `task debug:raise-test-error` locally) is the `tvbf.debug.raise-test-error` trigger: it raises `TelemetryTestError`, answers 500, and should appear in Bugsink as its own issue and then in Discord `#alerts`. Against production:

```sh
curl -s -X POST https://<api host>/admin/debug/raise-test-error -H "Authorization: Bearer $ADMIN_TOKEN"
```

**Scheduled jobs.** The scheduled jobs (catalog delta, airdate reconcile, trending snapshot, the two push tasks, weekly recommendations) start the same SDK with the same `release` and `environment`, and report **one event per crashed run**, sent from the same place as its Kuma `status=down`. Each event carries the tag `pipeline_mode=<module name>` (`pipeline_mode=catalog_update`), the tag every backend's scheduled jobs use (NEU-1634). A crash that escapes the job is the exception and its traceback; a run row finalized `failed` (the workers catch their own crash and record it there) is an error message with a stable text (`catalog delta run ended failed`), the run id in `extra.detail`, so repeat failures land on one issue — the traceback itself is in the job's log, not the event. Every other down only pings: a `cancelled` row, a missing setting, the weekly pass's per-user failures. **Log records never become events** in a job (`LoggingIntegration(event_level=None)`): jobs `log.exception` once per failed item and carry on, and turning those into events would flood `#alerts` on one bad upstream day. They ride along as breadcrumbs instead. The one-shot backfills and migration passes do not report. `python -m tvbf.jobs.raise_test_error` (`task debug:job-test-error` locally) is the jobs' test error: it raises `JobTestError` through the shared runner, exits 1, and should appear in Bugsink tagged `pipeline_mode=raise_test_error`. To prove the path in production, run it in the `tvbf-worker` container, where the jobs run (`docker exec` into it, then `opentelemetry-instrument python -m tvbf.jobs.raise_test_error`, the wrapper every flow's command carries, so the run's span reaches SigNoz too).

## Database

One Postgres database, three schemas that matter here:

- `catalog` — the source-neutral catalog mirror, filled from TMDB and read by every browse, search, `/me` and credits route.
- `tvmaze` — the retired TV Maze mirror. Nothing in the running app reads it any more; it stands, with `ingest_run` and the request-budget row, until NEU-1051 drops it.
- `app` — user accounts, sessions, watch tracking, invites. Cross-schema FKs from `app.user_show_watch.show_id` and `app.user_episode_watch.episode_id` reference `catalog` with full referential integrity.

The test suite uses a separate `tvbf_test` database in the same Postgres instance; the conftest `session` fixture creates schemas and tables at session scope and truncates between tests.

## Configuration

All config flows through environment variables (read by `src/tvbf/config.py`). Full list in `docker-compose.yml`; the ones worth knowing:

| Var | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | Postgres URL | writable DB |
| `ADMIN_TOKEN` | `dev-secret-change-me` | bearer token for `/admin/*` |
| `CORS_ALLOWED_ORIGINS` | `https://app.tvbf.localhost` | comma-separated allowlist |
| `COOKIE_DOMAIN` | `.tvbf.localhost` | session-cookie scope |
| `TMDB_BASE_URL` | `http://tmdb-proxy:8000/3` (compose; none in `config.py`) | ops' TMDB proxy, which holds the one TMDB credential and the one TMDB budget. Required: the app refuses to start without it. Nothing answers at the default in local dev unless a proxy runs on the `proxy` network under that name |
| `HEALTHCHECK_CATALOG_URL` | unset | Uptime Kuma push URL, the deadman for the scheduled TMDB delta |
| `VAPID_PRIVATE_KEY` / `VAPID_PUBLIC_KEY` / `VAPID_SUBJECT` | unset | Web Push signing keys (base64url raw) and the `mailto:` or app URL push services can reach; `task vapid:generate` prints a fresh set. All three or none — push endpoints answer 503 and the delivery job refuses to start otherwise. Regenerating is a rotation that invalidates every existing subscription. |
| `HEALTHCHECK_PUSH_AIRS_TODAY_URL` | unset | Uptime Kuma push URL, the deadman for the scheduled airs-today push task |
| `HEALTHCHECK_PUSH_EVENTS_URL` | unset | Uptime Kuma push URL, the deadman for the scheduled show-change push task |
| `PUSH_AIRS_TODAY_DAILY_CAP` | `0` | airs-today pushes per user per run before the rest collapse into one summary; `0` is no cap |
| `PUSH_EVENTS_DAILY_CAP` | `0` | show-change pushes per user per run before the rest collapse into one summary; `0` is no cap |
| `PUSH_EVENT_WINDOW_HOURS` | `48` | how long a detected show change stays deliverable |
| `PUSH_TEST_THROTTLE_MAX` / `PUSH_TEST_THROTTLE_WINDOW_MINUTES` | `5` / `60` | per-user budget on `POST /me/push/test` |
| `INGEST_CONSECUTIVE_FAILURE_THRESHOLD` | `10` | abort a run after N consecutive per-show failures |
| `INGEST_STALE_RUN_MINUTES` | `15` | startup cleanup threshold |
| `LOG_LEVEL` | `INFO` | Python root logger level |

## Quality gates

Pre-commit hooks (`.pre-commit-config.yaml`) run `ruff check`, `ruff format --check`, `pyright`, and `pytest` — all via `docker compose exec` against the running container. Requires the container to be up:

```sh
pipx install pre-commit
pre-commit install
```
