# NEU-3491 — Date a bulk mark by air date

**Ticket:** NEU-3491
**Repo:** `tvbf`, backend and `frontend/`
**Project:** tvbf: Maintenance
**Glossary:** `CONTEXT.md` — **Watch date**, **Bulk mark**, **Activity**, **Watch Next**, **My Shows**
**ADR:** [ADR-0018](../adr/0018-a-bulk-mark-is-dated-by-air-date.md)
**Status:** approved for implementation

Backend paths are relative to `src/tvbf/`, frontend paths to `frontend/src/`, unless they start
with `docs/`, `tests/`, `.claude/` or `CONTEXT.md`. Read `.claude/docs/frontend.md` before the
first edit under `frontend/`.

---

## 1. What this is

Marking a whole season or show watched stamps every newly marked episode with the moment of the
click. A show's last watched is its newest watch date, so catching up on old seasons puts the
show at the top of Watch Next, My Shows and the Watched list when they are sorted by Last
Watched, and its card reads "Last Watched: today".

After this ticket a bulk mark dates each episode by its air date, a season mark covers aired
episodes only, and the rows past bulk marks wrote are re-dated once by a CLI job. It ships as
one PR. There is no table, route or response-model change, so `openapi.json` and `schema.d.ts`
do not change.

## 2. Measurements this rests on

Read-only queries against production on 2027-01-02.

| Measure | Count |
| -- | -- |
| Watch rows, users | 23,757, 9 |
| Rows sharing one exact `watched_at` with another row of the same user and show, not at midnight UTC | 20,193 in 975 groups |
| Such groups spanning more than one show | 0 |
| Groups whose newest episode aired more than 30 days before the mark | 952 of 975 |
| (user, show) pairs whose last watched comes from such a group | 400 of 649 |
| Rows in those groups whose episode had not aired, or had no air date, when marked | 9, all in one group of 42 |
| Rows at exactly 00:00:00 UTC (the Next Episode import's `airdate` mode, one user) | 2,560 |
| Non-midnight rows alone on their timestamp | 1,004 |

Two single-episode marks cannot share a timestamp: each request takes its own
`datetime.now(UTC)`, to the microsecond. So two or more rows of one user and one show on one
exact timestamp are a bulk mark.

Facts from the code:

- `app/services/episode_service.py`: `bulk_mark_season` and `bulk_mark_show` pass one
  `datetime.now(UTC)` for every row. `app/repos/episode_watch_repo.py:bulk_mark` inserts with
  `ON CONFLICT DO NOTHING`, so a row already there keeps its date.
- `bulk_mark_show` reads `episode_repo.list_aired_episode_ids_for_show` (aired regular episodes).
  `bulk_mark_season` reads `episode_repo.list_episode_ids_for_season`, which has no air-date
  filter, so a season mark also marks unaired and undated episodes.
- `components/SeasonWatchCheckbox.tsx` already judges a season by aired episodes and is disabled
  when none has aired. `components/SeasonWatchToggle.tsx` judges by every episode in the season.
- `components/OwnerFacts.tsx:formatWatchDate` shows `last_watched_at` in the viewer's local time.
- `app.activity_event` rows (`watched_season`, `watched_show`) carry their own `created_at`.

## 3. Decisions

### 3.1 The watch date of a bulk-marked episode

A row a bulk mark inserts gets `least(noon UTC of the episode's air_date, now)`.

- `air_date` is the corrected column, the one the app shows, not `tmdb_air_date`.
- Noon UTC shows the air date itself in local time from UTC-11 to UTC+11. Midnight UTC, which
  the import used, reads as the day before across the Americas.
- The cap at `now` applies to an episode airing today and marked before 12:00 UTC. No watch
  date is ever in the future.
- A row already marked keeps its date (`ON CONFLICT DO NOTHING`, unchanged).
- A single-episode mark is unchanged: the moment of the mark.

Rejected: no date (nullable `watched_at`), and today's date plus a bulk flag. ADR-0018 has the
reasons.

### 3.2 One definition of the air-date watch date

The expression lives once, as a SQL expression, in a new `app/watch_dates.py`, and both the
bulk insert and the re-date job (§3.5) use it. Do not compute it in Python for one and in SQL
for the other.

The bulk insert becomes an `INSERT ... SELECT` from `catalog.episode` over the given episode
ids, in a new `episode_watch_repo.bulk_mark_by_air_date(db, *, user_id, episode_ids, now)`.
`now` is a parameter so a test can pin the cap.

`episode_watch_repo.bulk_mark(watched_at=...)` then has no caller in `src/`. Six test modules
seed watches through it with explicit dates. Move it to a seeding helper under
`tests/fixtures/`, and update `tests/integration/app/repos/test_specials_ledger.py`, which
lists repo functions by name: `bulk_mark` leaves it and `bulk_mark_by_air_date` joins it as
`BY_EXPLICIT_IDS`.

### 3.3 A season mark covers aired episodes only

`bulk_mark_season` marks the season's episodes with `air_date IS NOT NULL AND air_date <= today`,
where today is the UTC date, as `bulk_mark_show` already does.

- `episode_repo.list_episode_ids_for_season` has no other caller. Replace it with
  `list_aired_episode_ids_for_season(db, show_id, season_number, today)`: the same filter
  (`not_(IS_COPIED_SPECIAL)`, Season 0 allowed) plus the aired clause. Update its entry in the
  specials ledger (still `EXCLUDE_COPIED`) and the docstring in `activity_event_repo.py` that
  names it.
- A season with no aired episode answers `404 not_found`, which is what an empty season answers
  today and what the show mark answers for a show with nothing aired.
- `marked` in the response is the number of aired episodes in the season.
- Un-marking a season is unchanged: it still removes every row in the season, unaired included.
- With this, every episode a bulk mark inserts has an air date, so §3.1 needs no rule for an
  undated or future one.

### 3.4 The season controls in the SPA

- `SeasonWatchToggle` judges by aired episodes: "Season watched" when at least one episode has
  aired and every aired one is ticked, and disabled while none has aired. An episode has aired
  when `airdate` is set and is on or before today's UTC date, the server's rule. Put that test
  in one helper, and reuse one if the SPA already has it.
- `useMarkSeason`'s optimistic update ticks aired episodes only. `useUnmarkSeason` is unchanged.
- `SeasonWatchCheckbox`, `ShowWatchCheckbox` and `useMarkShow` are unchanged.

### 3.5 Past rows are re-dated once, by a CLI job

`python -m tvbf.jobs.bulk_watch_redate report|redate`, argparse over functions in
`app/watch_dates.py`, on the shape of `jobs/episode_repoint.py`: the process is the run, the
exit code is the result, `configure_logging()` in `main()`, JSON on stdout and logs on stderr.
It has no run row, no deadman and no schedule.

Definitions, all on the UTC time of day of `watched_at`:

- An **import row** is at exactly 00:00:00.
- An **air-date row** is at exactly 12:00:00.
- A **past bulk group** is two or more rows of one user and one show sharing one exact
  `watched_at` that is neither of the above.

`redate`, in one transaction:

1. Every row in a past bulk group gets `least(noon UTC of its episode's air_date, watched_at)`.
   A row whose episode has no air date, or aired after the mark, therefore keeps its date.
2. Every import row moves forward 12 hours. It is not re-derived from the air date: 60 of the
   2,560 no longer match their episode's current `air_date`, and they keep the date they have.

Rows alone on their timestamp are never touched. A bulk mark that added one row cannot be told
from a single mark.

`report` writes one JSON object and changes nothing: `bulk_groups`, `bulk_rows`,
`rows_to_redate` (rows step 1 would change), `rows_kept` (rows in a group that step 1 leaves as
they are), `users_affected`, `import_rows_to_shift`. No user id, show id or date appears in it.
`redate` prints the same object for what it changed and exits 0. Any exception exits 1 with
nothing written.

A second `redate` changes nothing: re-dated rows are air-date rows, shifted import rows are no
longer at midnight, and a kept row's date is already the lesser one.

Task targets: `task redate:bulk-watches` and `task redate:bulk-watches:report`, the report one
`silent:` so go-task's banner stays out of the JSON.

Rejected: an Alembic data migration (it rewrites 85% of the table on deploy with no look
first), and a psql script (untested).

### 3.6 The other readers follow the stored date

No code change in any of them.

- First Watched sort (`first_watched_at`, the oldest watch date): a bulk-marked show sorts by
  its earliest marked episode's air date.
- The recommendations abandoned rule (`recommendations/taste.py`): a show bulk-marked under
  half, whose newest marked episode aired 180 or more days ago, reads NOT LIKED at once rather
  than 180 days after the click.
- The data export writes the dates as stored.

After the re-date, affected users' taste payloads hash differently, so the next Monday batch
regenerates their sets. That is expected and is not a criterion.

### 3.7 Activities are unchanged

A bulk mark still emits one `watched_season` or `watched_show` activity dated at the click, and
collapses the episode activities under it as today. The re-date job does not touch
`app.activity_event`. A season mark on a season still airing emits `watched_season` although it
marks only the aired episodes.

### 3.8 The way back

A data-only `pg_dump` of `app.user_episode_watch` is taken on the production host just before
`redate` (§6). The moment of each past bulk mark otherwise survives only in the activity
ledger, and only for activities not since collapsed or cancelled.

## 4. Acceptance criteria

Each is a test unless it says otherwise. Every one can be checked in one sitting.

**Dating (backend, integration)**

1. Two shows in My Shows. Show A gets a single-episode mark now. Show B's episodes aired in an
   earlier year, and the user marks B's first season through
   `POST /me/shows/{id}/season/{n}/watched`. Then B's `last_watched_at` in `GET /me/watch-next`
   and `GET /me/shows` is noon UTC of the air date of the newest episode marked, which is
   before A's, and `GET /me/watched?sort=last_watched_desc` puts A before B.
2. The same through `POST /me/shows/{id}/watched`.
3. Marking one episode of B singly afterwards gives B a `last_watched_at` of now, and the
   Watched list puts B first.
4. An episode marked before the bulk mark keeps its date.
5. `bulk_mark_by_air_date` with an episode airing today and `now` set before 12:00 UTC stores
   `now`. With `now` after 12:00 UTC it stores noon.
6. `first_watched_at` for a show marked only in bulk is noon UTC of its earliest marked
   episode's air date.

**Season marks (backend, integration)**

7. A season mark on a season with aired, future-dated and undated episodes marks only the aired
   ones, and `marked` is their count.
8. A season mark on a season with nothing aired answers 404 and writes no watch row and no
   activity.
9. Un-marking that season removes a watch row on an unaired episode that was marked singly.
10. The specials ledger passes with `list_aired_episode_ids_for_season` and
    `bulk_mark_by_air_date` registered.

**The job (backend, integration)**

11. `report` on a seeded database counts the groups, the rows to re-date, the rows kept and the
    import rows, and leaves every row as it was.
12. `redate` gives each row of a past bulk group noon UTC of its air date. It leaves alone a
    row alone on its timestamp, a row whose episode has no air date, a row whose episode aired
    after the mark, and another user's single marks.
13. `redate` moves an import row forward exactly 12 hours, including one whose episode's
    `air_date` has since changed.
14. A second `redate` changes nothing, and `report` after it shows `rows_to_redate: 0` and
    `import_rows_to_shift: 0`.
15. Two rows of one user on one timestamp in different shows are not a group.

**SPA (vitest)**

16. `SeasonWatchToggle` reads "Season watched" when every aired episode is ticked and an
    unaired one is not, and is disabled when no episode has aired.
17. `useMarkSeason`'s optimistic update ticks aired episodes only.

**Production, after deploy (manual, §6)**

18. The dump exists on the host and its path is on the ticket.
19. `report` before and after `redate` is on the ticket, and the one after shows
    `rows_to_redate: 0` and `import_rows_to_shift: 0`. The counts before should be near §2's
    (975 groups, 20,193 rows, 2,560 import rows), higher by whatever was bulk-marked since.

The ticket's fifth box (regenerate `openapi.json` and `schema.d.ts`) does not apply: no route or
response model changes. CI's `api-types` job confirms it.

## 5. Docs this changes

- `.claude/CLAUDE.md`: the job and its two task targets under the CLI operations, and
  `jobs/bulk_watch_redate.py` and `app/watch_dates.py` in the module map.
- `.claude/docs/architecture-database.md`: what `app.user_episode_watch.watched_at` holds.
- `.claude/docs/architecture-endpoints.md`: the season mark covers aired episodes and answers
  404 when none has aired.
- `.claude/docs/frontend.md`, if it describes the season toggle.
- `docs/adr/0018-a-bulk-mark-is-dated-by-air-date.md` and the two `CONTEXT.md` terms were
  written with this spec and are uncommitted on `main`'s working tree: commit them with the PR.

## 6. Production run

After the PR is merged and both the API and the worker have deployed. `/finishit` confirms each
command against the host before running it.

1. Dump the table on the host (the container lookup is `scripts/refresh_db.sh`'s):

   ```
   ssh vm-01 'docker exec $(docker ps -qf ancestor=postgres:18-alpine | head -1) sh -c "pg_dump --format=custom --data-only --table=app.user_episode_watch -U \$POSTGRES_USER \$POSTGRES_DB" > ~/user_episode_watch-pre-NEU-3491.dump && ls -l ~/user_episode_watch-pre-NEU-3491.dump'
   ```

2. Look:

   ```
   ssh vm-01 'docker exec $(docker ps -qf name=tvbf-worker | head -1) python -m tvbf.jobs.bulk_watch_redate report'
   ```

3. Re-date:

   ```
   ssh vm-01 'docker exec $(docker ps -qf name=tvbf-worker | head -1) python -m tvbf.jobs.bulk_watch_redate redate'
   ```

4. Run step 2 again. Expect `rows_to_redate: 0` and `import_rows_to_shift: 0`.
5. Post the dump's path and the three JSON objects on the ticket.

The job runs in the worker container, not the API's, which a merge can replace mid-run.

## 7. Out of scope

- How a single-episode mark is dated.
- Telling an air-date watch date from a real one in the API, the card or the export.
- The 1,004 rows alone on their timestamp.
- Deleting the 9 past rows a season mark wrote for episodes that had not aired.
- `scripts/import_next_episode/apply.sql`, which still writes midnight UTC and still joins the
  dropped `tvmaze` schema, so it cannot run as it stands.
- Which `watched_episode` activities a season mark collapses.
- A validation ticket: nothing here waits on a schedule or a long run.

## 8. Files

| File | Change |
| -- | -- |
| `app/watch_dates.py` | new: the air-date watch date expression, `report`, `redate` |
| `app/repos/episode_watch_repo.py` | `bulk_mark_by_air_date`; `bulk_mark` leaves |
| `app/repos/episode_repo.py` | `list_aired_episode_ids_for_season` replaces `list_episode_ids_for_season` |
| `app/repos/activity_event_repo.py` | docstring names the renamed query |
| `app/services/episode_service.py` | both bulk marks call the new repo functions |
| `jobs/bulk_watch_redate.py` | new: the CLI |
| `Taskfile.yml` | `redate:bulk-watches`, `redate:bulk-watches:report` |
| `tests/fixtures/` | the explicit-date seeding helper moved out of the repo |
| `tests/integration/...` | criteria 1 to 15, and the six modules that seeded through `bulk_mark` |
| `components/SeasonWatchToggle.tsx`, `api/me.ts` | §3.4, with their tests |
| the docs in §5 | |

## References

- ADR-0018, ADR-0015
- `scripts/import_next_episode/apply.sql`, the precedent for an air date standing in
