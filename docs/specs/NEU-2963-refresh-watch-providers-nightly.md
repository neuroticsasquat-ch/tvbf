# NEU-2963 — Refresh watch providers nightly for tracked shows

**Ticket:** [NEU-2963](https://linear.app/neuroticsasquatch/issue/NEU-2963/refresh-watch-providers-nightly-for-tracked-shows)
**Project:** TVBF: Streaming Availability
**Blocks:** [NEU-1061](https://linear.app/neuroticsasquatch/issue/NEU-1061/show-where-to-watch-on-the-show-page-with-per-item-justwatch), the show page's "Where to watch" section (its spec, §8).
**Repo:** `tvbf`, backend and `orchestration/` only. No route, no response model, no frontend change.
**Written:** 2026-12-10

A show's stored **offers** are rewritten only when a fetch of that show carries
the `watch/providers` namespace. Today that is the nightly catalog delta
re-fetching a show because TMDB's `/tv/changes` reported it. A show TMDB does
not report keeps the offers of its last sync, which can be months old.

This spec adds a seventh scheduled job: every night it re-fetches the offers of
every show someone tracks and rewrites them. NEU-1061 displays them and ships
after this.

Vocabulary is the glossary's (`CONTEXT.md`): **watch provider**, **offer**,
**My Shows**. "Tracked" means in at least one user's My Shows.

---

## 1. Measurements and facts this design rests on

Measured 2026-12-10 on a local copy of production synced through 2026-10-24.

| | |
|---|---|
| Tracked shows | 641 |
| Tracked shows with a US offer | 614 |
| Of those, re-synced in the last 7 days | 235 |
| In the last 30 days | 429 |
| Not for 60 days or more | 107 |

Read from the code on 2026-12-10:

- `_write_watch_providers` (`src/tvbf/tmdb/upsert.py`) is the only writer of
  `catalog.watch_provider` and `catalog.show_watch_provider`, called only from
  `_write_namespaces`. It upserts the provider lookup, then replaces the show's
  offer rows (delete, then insert).
- `catalog.show_watch_provider.country_code` is a foreign key to
  `catalog.country`. On the full-payload path
  `_write_countries_and_languages` creates the countries first. A caller that
  uses the writer alone must create them itself.
- `TMDBWatchProviders` (`src/tvbf/tmdb/api_payloads.py`) ignores unknown keys
  and defaults `results` to `{}`. The standalone endpoint's body,
  `{"id": …, "results": {…}}`, parses as it is. A body with no `results` key
  also parses, as "no offers".
- ops' TMDB proxy forwards any `/3/{path}`; it has no path allowlist
  (`tmdb-proxy` `src/tmdb_proxy/proxy.py`). The new endpoint needs nothing
  from ops.

**Asserted, not measured:** whether a change in JustWatch availability makes
TMDB list a show in `/tv/changes`. The popularity refresh (NEU-1172) exists
because `/tv/changes` reports content edits only, which suggests it does not.
§6 is how this job measures it.

## 2. Decisions

Decisions 1 and 2 were put to Tom on 2026-12-10. The rest follow the ticket or
an existing job's precedent.

1. **A show's offers "changed" when its set of (country, kind, provider)
   differs before and after the write.** Display priority and link are not
   compared. The run logs two counts: changed in any country, and changed in
   the US. *Rejected:* US only (says nothing about other countries), and any
   row difference (priority reshuffles would inflate the count).
2. **A mass clear fails the run but is not prevented** (§5). *Rejected:*
   fetching every show before writing any and refusing to write (it prevents
   the blank night but gives up the per-show commit), and no guard at all.
3. **One endpoint, one request per show:** `/tv/{id}/watch/providers`.
   *Rejected:* `get_tv_series` with `append=("watch/providers",)`, the shape
   the recommendations backfill uses. It returns the series body too, and this
   job reads none of it.
4. **The work list is every tracked show, every night,** including shows the
   delta re-fetched an hour earlier. Skipping those would save about 35
   requests and would need a clause to keep §6's count honest.
5. **It runs after the catalog delta**, for two reasons. Both jobs replace the
   same show's offer rows by delete-then-insert, and two transactions doing
   that for one show at once can collide on the primary key. And a count taken
   after the delta is a count of what the delta missed (§6).
6. **A 404 leaves the show's offers standing** and counts as neither a failure
   nor a step toward the abort threshold, on `is_gone_upstream`'s rule. The
   delta's tombstone pass removes a deleted series from the work list.
7. **A 200 with no `results` key is a per-show failure,** not "no offers", on
   `MissingRecommendationsNamespace`'s reasoning: the absence describes the
   response, not the show.
8. **No admin HTTP trigger and no status route.** `task` and `docker exec` are
   the hand paths, and `task ingest:status -- <uuid>` reads the run, as for the
   trending snapshot.

No ADR. Nothing here is hard to reverse: deleting the deployments row stops the
job and leaves the tables as the delta writes them.

## 3. The work list

Every `catalog.show` with:

- at least one `app.user_show_watch` row,
- `tmdb_id IS NOT NULL`,
- `deleted_upstream_at IS NULL`.

Ordered by `id`, read once at the start of the run (about 641 rows). A show
tracked only by a disabled account is still in it: the filter is on the show,
not on who tracks it.

## 4. Fetch and write

**Client.** `TMDBClient.get_tv_watch_providers(series_id: int) -> dict` sends
`GET {base}/tv/{series_id}/watch/providers` and returns the JSON body. It joins
`_EVERY_REQUEST` in `tests/unit/tmdb/test_client.py`, which fails otherwise.

**Writer seam.** A public function in `src/tvbf/tmdb/upsert.py`:

```python
async def write_show_watch_providers(
    session: AsyncSession, *, show_id: int, providers: TMDBWatchProviders
) -> None
```

It calls `_ensure_countries` for every country code in `providers.results`
(name `None`, which never blanks a known name), then `_write_watch_providers`.
It writes `catalog.country`, `catalog.watch_provider` and
`catalog.show_watch_provider` and nothing else. It does not touch
`tmdb_synced_at` or any other watermark. The caller owns the transaction. This
is the `write_series_recommendations` seam at another grain: "writes no other
table" is the writer's property, not the caller's promise.

**Per show**, in its own session and transaction:

1. Fetch. If the body is not an object with a `results` object, raise
   `MissingWatchProviderResults`.
2. Parse as `TMDBWatchProviders`.
3. Read the show's stored offer set: `(country_code, offer_type,
   watch_provider.tmdb_id)` for every offer row.
4. Compute the new set from the payload: `(code, offer_type,
   offer.provider_id)`.
5. `write_show_watch_providers`, then commit.

An empty `results` clears the show's offers. That is correct: upstream says it
has none.

**Module.** `src/tvbf/tmdb/watch_providers.py` holds the work-list query, the
per-show step, the pass (`run_watch_providers_refresh(*, session_factory,
client, run_id, failure_threshold)`) and the settings-wired, always-finalizing
wrapper `run_watch_providers_refresh_job(run_id, settings)`, shaped as
`tmdb/trending.py` and `airdates/reconcile.py` are.

## 5. Failures, and when the run fails

| Per show | Counted as | Offer rows | Toward abort |
|---|---|---|---|
| Written | `shows_processed` | replaced | resets the streak |
| 404 | gone (log only) | left standing | no |
| Any other exception, `MissingWatchProviderResults` included | `shows_failed` | left standing (rolled back) | yes |

A failure is recorded on the run row at the failure site, one at a time
(`record_progress(failed_delta=1)`), as the airdate pass does.
`record_handled_exception` is called for each. An `httpx.HTTPStatusError` logs
a warning with the status line; anything else logs with its traceback.

The run is finalized **`failed`** in three cases:

- **Abort:** `INGEST_CONSECUTIVE_FAILURE_THRESHOLD` consecutive failures. The
  rest of the list is not fetched.
- **Mass clear:** at the end of the list, when the shows that had offers
  before the run and have none after it number at least `CLEARED_MINIMUM = 10`
  and more than `CLEARED_FRACTION_LIMIT = 0.2` of the shows that had offers
  before. The error names both numbers. Every write has already been
  committed; the next night's run restores the rows if upstream has recovered.
  The minimum keeps a small or seeded catalog, where one real clear is a large
  share, from failing.
- **Crash:** anything that escapes the pass, caught by the wrapper.

Otherwise it is finalized `succeeded`, whatever `shows_failed` is.

A `failed` run exits 1 and reports down on both channels through
`run_scheduled_delta`, as every run-row job does.

## 6. The measurement

The final log line, at INFO:

```
watch providers refresh: N in the work list, N fetched, N changed (N in the US), N cleared, N gone upstream, N failed
```

- **fetched** — shows written.
- **changed** — fetched shows whose offer set differs (decision 1).
- **in the US** — fetched shows whose `US` subset differs.
- **cleared** — fetched shows that had offers and now have none.

Because the job runs after the delta, a show whose offers changed and which
the delta re-fetched that night reads as unchanged here. So from the second
night on, **changed** is the number of tracked shows whose offers moved without
TMDB reporting the show in `/tv/changes`. A week of nightly counts near zero
says the delta was sufficient; counts well above zero say it was not.

**The first night is not a measurement.** It counts the backlog in §1.

## 7. The job

`src/tvbf/jobs/watch_providers_refresh.py`, a copy of
`jobs/trending_snapshot.py`'s shape:

- `KIND = "watch_providers_refresh"`, `NAME = "watch providers refresh"`,
  `job="watch_providers_refresh"`.
- `run_scheduled_delta` with `run_watch_providers_refresh_job` as the worker.
- Its own deadman, `settings.healthcheck_watch_providers_url`
  (`HEALTHCHECK_WATCH_PROVIDERS_URL`), never a shared one.

**Run kind.** A migration re-adds `ck_ingest_run_kind` with
`'watch_providers_refresh'` appended, `NOT VALID`, written as `c5f2a8e1d940`
is. It revises the current head (read it with `alembic heads`). The
`CheckConstraint` in `catalog/models.py` and its comment gain the kind.

**Settings and environment.** `healthcheck_watch_providers_url: str | None`
in `Settings`, aliased `HEALTHCHECK_WATCH_PROVIDERS_URL`. The variable is
added to `docker-compose.worker.yml`, `docker-compose.prod.yml` and
`.env.example`. The trending and push deadman variables are set in Coolify's
UI alone; this one is written into both compose files, as the catalog and
airdate ones are, because the ticket asks for it and an explicit line cannot
be forgotten on a rebuild.

**Task.** `task refresh:watch-providers` runs
`python -m tvbf.jobs.watch_providers_refresh`.

**A local run needs a TMDB proxy,** as every TMDB job does (NEU-2700).

## 8. The schedule

A row in `orchestration/flows/deployments.py`:

```python
Deployment(
    flow="tvbf-watch-providers-refresh",
    module="tvbf.jobs.watch_providers_refresh",
    cron="30 11 * * *",
    timeout_seconds=900,
    deadman_env="HEALTHCHECK_WATCH_PROVIDERS_URL",
    runs_after=("tvbf-catalog-delta",),
    active=True,
),
```

and its flow in `orchestration/flows/jobs.py`,
`tvbf_watch_providers_refresh`, calling `run_job` on the row.

- **11:30 UTC:** two and a half hours after the delta starts, half an hour
  after the airdate reconcile, and before the 13:00 push task. The wait holds
  it behind a delta still running, for at most 45 minutes.
- **900 s:** the run is about 641 requests at about 7 a second, under two
  minutes. Fifteen minutes covers a slow proxy without letting a hung run hold
  the deploy gate for long.
- **Active at merge.** The worker registers it on its next deploy and the
  first run is the following 11:30 UTC. Until the manual step below sets the
  deadman variable, its pings are no-ops.

## 9. Out of scope

- Any display of providers (NEU-1061).
- Refreshing shows nobody tracks, and refreshing on view.
- A per-row or per-show "refreshed at" timestamp.
- An admin HTTP trigger or a status route.
- Concurrency inside the run. It is a sequential loop, as every TMDB pass is.
- Changing what the catalog delta fetches or writes.

## 10. Acceptance criteria

Client and writer

- [ ] `TMDBClient.get_tv_watch_providers(1396)` requests
  `/3/tv/1396/watch/providers`, asserted in `tests/unit/tmdb/test_client.py`,
  and the method is in `_EVERY_REQUEST`.
- [ ] `write_show_watch_providers` on a show whose payload names a country
  code `catalog.country` does not hold creates the country and the offer rows.
  It leaves `tmdb_synced_at` unchanged.

The pass (`tests/integration/tmdb/test_watch_providers.py`, with a stub
client, no HTTP)

- [ ] A tracked show's offer rows are rewritten from the stubbed response. The
  test asserts the rows before and after.
- [ ] A show nobody tracks, a tracked show with no `tmdb_id` and a tracked,
  tombstoned show are not in the work list and are not fetched.
- [ ] A tracked show whose response is `{"results": {}}` ends with no offer
  rows, and the run is `succeeded`.
- [ ] A response with no `results` key leaves the show's rows as they were and
  counts one failure.
- [ ] One show's fetch raising leaves the run `succeeded` with
  `shows_failed = 1`, and the other shows written.
- [ ] A 404 leaves the show's rows as they were, with `shows_failed = 0`, and
  does not count toward the abort.
- [ ] The threshold's worth of consecutive failures ends the run `failed`, and
  no later show is fetched.
- [ ] A response that differs from the stored rows only in `display_priority`
  is not counted as changed. A change in `GB` alone counts as changed and not
  as changed in the US.
- [ ] With 10 of 20 shows that had offers coming back empty, the run ends
  `failed` and its error names both numbers. With 1 of 2, it ends `succeeded`.
- [ ] The final log line carries the six counts of §6, asserted with `caplog`.

The job

- [ ] `python -m tvbf.jobs.watch_providers_refresh` and
  `task refresh:watch-providers` exist. A run writes a `catalog.ingest_run`
  row of kind `watch_providers_refresh`, readable through
  `task ingest:status -- <uuid>`.
  `tests/integration/jobs/test_watch_providers_refresh_cli.py` asserts the
  kind, the exit code and the up ping, as `test_trending_snapshot_cli.py`
  does.
- [ ] A migration adds the kind to `ck_ingest_run_kind`; CI's
  `alembic upgrade head && alembic check` passes.
- [ ] `HEALTHCHECK_WATCH_PROVIDERS_URL` is in `Settings`,
  `docker-compose.worker.yml`, `docker-compose.prod.yml` and `.env.example`.

The schedule

- [ ] `DEPLOYMENTS` has the row in §8, active, with `runs_after` naming
  `tvbf-catalog-delta`. `orchestration/flows/jobs.py` has its flow.
  `task test:flows` passes, with `test_register.py`'s row count at 8.
- [ ] `tests/unit/test_orchestration_deployments.py` passes, which checks the
  row's module imports and has a `main`.

Docs

- [ ] `.claude/CLAUDE.md`: the task under *Commands*, both new modules and the
  new flow in the module map, and the writer seam.
- [ ] `.claude/docs/patterns-tmdb-ingest.md`: a paragraph on the refresh, the
  country prerequisite and the mass-clear rule.
- [ ] `src/tvbf/jobs/scheduled.py`'s docstring counts the job.

Manual, after merge

- [ ] An Uptime Kuma push monitor exists for the job, with a daily interval.
- [ ] `HEALTHCHECK_WATCH_PROVIDERS_URL` is set on the `tvbf-worker` resource
  in Coolify, and the worker is redeployed.
- [ ] One scheduled run has completed with `status=up`.
- [ ] After seven nights, the nightly **changed** counts are noted on the
  ticket, first night excluded.

## 11. Rollout

A merge to `main` deploys the API, which runs the migration, and then the
worker, which registers the new deployment. The order is safe either way: the
worker's revision check refuses a run on an image the database has moved past.

The first run rewrites every tracked show's offers, including the 107 that are
60 days stale. Nothing reads these tables until NEU-1061 ships, so a bad first
run costs nothing.

## 12. Files

| File | Change |
|---|---|
| `src/tvbf/tmdb/client.py` | `get_tv_watch_providers`. |
| `src/tvbf/tmdb/upsert.py` | `write_show_watch_providers`. |
| `src/tvbf/tmdb/watch_providers.py` | New: work list, per-show step, the pass, the job wrapper. |
| `src/tvbf/jobs/watch_providers_refresh.py` | New: the entrypoint. |
| `src/tvbf/jobs/scheduled.py` | Docstring only. |
| `src/tvbf/catalog/models.py` | The kind in `ck_ingest_run_kind`. |
| `src/tvbf/config.py` | `healthcheck_watch_providers_url`. |
| `migrations/versions/…_add_watch_providers_refresh_run_kind.py` | New. |
| `orchestration/flows/deployments.py`, `orchestration/flows/jobs.py` | The row and its flow. |
| `orchestration/tests/test_register.py` | Row count 7 to 8. |
| `Taskfile.yml` | `refresh:watch-providers`. |
| `docker-compose.worker.yml`, `docker-compose.prod.yml`, `.env.example` | The deadman variable. |
| `tests/unit/tmdb/test_client.py` | The new request. |
| `tests/integration/tmdb/test_watch_providers.py` | New. |
| `tests/integration/jobs/test_watch_providers_refresh_cli.py` | New. |
| `.claude/CLAUDE.md`, `.claude/docs/patterns-tmdb-ingest.md` | Docs. |

## References

- `docs/specs/NEU-1061-where-to-watch-on-the-show-page.md`, §8.
- `docs/specs/tvbf-prefect-adoption-project-spec.md`, §4.5 (the deployments
  table) and §4.6 (the wait).
- `docs/adr/0016-prefect-schedules-the-jobs-from-a-worker-on-the-shared-server.md`,
  decision 5 (order between jobs is a wait, not a chain).
