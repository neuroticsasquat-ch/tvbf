# tvbf: Self-Hosted Images — project spec

**Linear project:** [tvbf: Self-Hosted Images](https://linear.app/neuroticsasquatch/project/tvbf-self-hosted-images-c6a190404eac) (P-NEU-148) · initiative TV BingeFriend · team Neuroticsasquatch
**Repo:** `tvbf` (backend and `frontend/`)
**Decisions recorded:** [ADR-0017](../adr/0017-we-serve-tmdb-images-from-our-own-host-and-let-every-copy-expire.md).
Glossary: **image host**, **stored image**, **prefilled size**, **image coverage** (`CONTEXT.md` → *Images*).
**Follows:** Backlotter's *bl: Self-Hosted Images* (P-NEU-140, its spec
`docs/specs/bl-self-hosted-images-project-spec.md` and ADR-0036). Where this spec says nothing, that
one's answer is the default; every departure is stated here.
**Written:** 2026-12-20, from a design interview the same day.
**Verified against:** `main` @ c0ccd18.

## 1. Purpose

Every poster, episode still, headshot and watch-provider logo in tvbf loads from `image.tmdb.org`.
If that host is slow, down or blocks us, the app's images go with it. This project serves them from
an image host we run.

**Goals**

- No page of the SPA loads an image from `image.tmdb.org`.
- New push notifications carry an icon from the image host.
- In a TMDB outage, only images added to the catalog since the image job last reached them are
  missing at the **prefilled sizes**.
- Every copy is gone within TMDB's 6-month limit.

## 2. Scope

**In:** the image host (a Worker and an R2 bucket), the daily image job that keeps it filled and
renewed, the switch of the API's composed URLs and the push icon to it, the bounded
`image_original` sizes, monitoring, and the runbook for emptying the bucket.

**Out**

- The TMDB API. The catalog still comes from it through the TMDB proxy.
- Links to themoviedb.org, and any TMDB or JustWatch attribution, which stay.
- Backdrops (`BACKDROP` is recorded in `catalog/images.py`, no field exposes it) and
  `catalog.image`, which no route serves.
- Resizing or format conversion. TMDB's files are stored unchanged.
- Contacting TMDB about its terms (IM-4).
- Notifications already sent, which keep pointing at TMDB.
- A host shared with Backlotter (ADR-0017, *Considered options*).

## 3. What exists today

- **The API composes every image URL** (ADR-0010, NEU-1063): `catalog/images.py` builds
  `{TMDB_IMAGE_BASE_URL}/{size}/{path}` and `catalog/schemas.py` is its only caller apart from
  push. `TMDB_IMAGE_BASE_URL` defaults to `https://image.tmdb.org/t/p` in `config.py` and is set
  in neither prod compose file. The SPA holds no TMDB image URL of its own (only test fixtures do).
- **Push:** `push/payloads.py` sets the notification `icon` to the show's poster at `w185`
  (`_ICON_SIZE`), through the same `image_url`.
- **The frontend Worker is assets-only** (NEU-1629): `frontend/wrangler.jsonc` has no `main`.

| Kind | Column | `image_medium` | `image_original` today | Rendered large by |
| --- | --- | --- | --- | --- |
| Show poster | `catalog.show.poster_path` | w342 | original | nothing |
| Season poster | `catalog.season.poster_path` | w342 | original | nothing |
| Episode still | `catalog.episode.still_path` | w300 | original | `EpisodePage` |
| Headshot | `catalog.person.profile_path` | w185 | original | `PersonPage` |
| Provider logo | `catalog.watch_provider.logo_path` | w92 | — | — |
| Push icon | `catalog.show.poster_path` | w185 | — | — |

**Volume, from the local catalog (a full prod copy), 2026-12-20:** 178,201 show posters, 160,323
season posters, 1,611,645 episode stills, 370,494 headshots, 811 logos. At the prefilled sizes
that is about **2.66M files**. Using Backlotter's measured means (poster w342 40.5 KB, w185 14.6;
profile w185 14.8) and an assumed 20 KB for a w300 still, about **55 GB**. Production was not
queried; the job's own summary gives the real count.

## 4. Decisions

**IM-1 — The whole catalog is stored ahead of time, at the prefilled sizes.** Every row in the five
columns above with an image path, at: posters w342 and w185, stills w300, headshots w185, logos w92.
Rows of a show with `deleted_upstream_at` set (the show, its seasons, its episodes) are left out.
Headshots are every `catalog.person` with a path, credited or not. *Departs from BL in size only:
tvbf's catalog is ~16x larger; a working-set-only prefill was rejected because browse and search
reach the long tail.*

**IM-2 — An image we lack is fetched on the spot.** The image host gets it from TMDB, stores it and
returns it in one request.

**IM-3 — Ages: 120 / 150 / 30 days.** The job renews a stored image the catalog still names at 120
days, an R2 lifecycle rule deletes every object at 150, and `Cache-Control` lets a browser keep it
for 30: 180 at most, against about 181 for the shortest 6 months.

**IM-4 — We build within TMDB's terms, without asking first.** Copies expire, files are stored
unchanged, the attribution stays, and the bucket can be emptied (IM-12). The terms' clauses on
commercial use and use "in connection with" an AI-based application exist with or without this
project and are not answered by it.

**IM-5 — A Worker of its own serves the image host.** `tvbf-images`, on the custom domain
`images.tvbingefriend.com`, bound to the R2 bucket `tvbf-images`. *Departs from BL (IM-5 there):
tvbf's frontend Worker runs no script.* The code lives in `frontend/images/` so it shares the
frontend's pnpm, vitest, oxlint, CI `js` job and `fe-*` hooks; `frontend/wrangler.images.jsonc` is
its config, and a second Workers Builds project deploys it with that config.

**IM-6 — The bucket is the only record.** The job lists the bucket and reads each object's last
modified time. There is no table.

**IM-7 — The job judges its own outcome** (§6.4). There is no soak.

**IM-8 — If our host breaks, we are alerted and roll back by hand.** Neither the browser nor the
image host sends a visitor to TMDB.

**IM-9 — Switch first, fill after.** IM-2 makes the switch safe with an empty bucket.

**IM-10 — The switch is a code change.** `TMDB_IMAGE_BASE_URL` is set in `docker-compose.prod.yml`
and `docker-compose.worker.yml` in one PR, so the rollback is a revert. The worker needs it because
the push tasks compose icons there.

**IM-11 — Replaced images are left to expire.** When TMDB swaps a poster, the catalog names the new
path, the job stops renewing the old one, and the bucket deletes it at 150 days. No code deletes.

**IM-12 — Emptying the bucket is a runbook.** Revert the switch, remove the Worker's custom domain,
then set the lifecycle rule to 1 day. Deletes are free on R2.

**IM-13 — Local development keeps using TMDB.** `config.py`'s default stays
`https://image.tmdb.org/t/p`; no bucket is needed to run the app.

**IM-14 — `image_original` is bounded, and stored only on demand.** Posters become w780, headshots
h632; stills keep `original` (TMDB has nothing between w300 and it). These sizes are never
prefilled, so a stored one expires at 150 days. *New in tvbf: BL exposes no original.*

**IM-15 — The push icon stays w185, and w185 posters are prefilled.**

**IM-16 — The first fill is the daily job's.** No hand-run fill: each run stores up to its budget
(60 minutes at 20 downloads a second, about 72,000 files), so the fill takes about five weeks.
Because the fill is spread, renewals come due spread too, and need no cap of their own beyond the
budget. *Departs from BL, whose first fill is by hand, because tvbf's would hold the worker's
deploys for about 37 hours.* `IMAGES_MIN_COVERAGE` stays 0 until coverage first reaches 99%, then
is set to 0.99.

## 5. The image host

### 5.1 Request

`GET` or `HEAD https://images.tvbingefriend.com/{size}/{file}`, the shape TMDB uses after `/t/p`.

- `size` is one of `w92`, `w185`, `w300`, `w342`, `w780`, `h632`, `original` — every size §3 and
  IM-14 compose, and no other. The host cannot tell a kind from a file name, so `original` is
  allowed for every kind.
- `file` matches `[A-Za-z0-9_-]+\.(jpg|png)`. Every path in the local catalog is one of the two
  (2026-12-20: logos 762 `.png` and 49 `.jpg`; posters and headshots all `.jpg`).
- Any other path is a `404` that touches neither the bucket nor TMDB. Another method is a `405`.
  The query string is ignored.

### 5.2 Answer

| Case | Answer |
| --- | --- |
| Stored | `200` from the bucket |
| Not stored, TMDB has it | fetch `https://image.tmdb.org/t/p/{size}/{file}`, store under `{size}/{file}` with its content type, `200` |
| Not stored, TMDB says `404` | `404`, `Cache-Control: public, max-age=300` |
| Not stored, any other failure, or a type that is not `image/*` | `502`, `Cache-Control: no-store`, nothing stored |
| The bucket read or write fails | treated as not stored; the image is still returned if TMDB has it |

- A `200` carries `Cache-Control: public, max-age=2592000, immutable`, the content type, an `ETag`,
  `X-Content-Type-Options: nosniff`, `Access-Control-Allow-Origin: *` (the service worker's
  notification icon and any canvas use), and `X-TVBF-Image: STORED | FETCHED`. A matching
  `If-None-Match` gets a `304`.
- The response does not wait for the write: it goes through `ctx.waitUntil`.
- `caches.default` is not used. Another layer would add another age to IM-3.
- An upstream or bucket failure is reported to Bugsink, fingerprinted `["image-host", <cause>,
  <status>]`, so an outage is a handful of issues rather than one per file. A TMDB `404` is not
  reported.

### 5.3 Shape

The logic is a module (`frontend/images/host.ts`) free of Worker-only globals and handed its bucket
and `fetch`, so it is tested with a `Map`-backed fake; `frontend/images/worker.ts` is the thin
entry. The bucket `tvbf-images` and its lifecycle rule (delete at 150 days) must exist before the
first deploy that binds it.

### 5.4 Bot challenges

Push services and some clients fetch images without a browser. After the deploy, request an image
with `curl`. Add a WAF skip rule for the hostname only if it is challenged.

## 6. The image job

### 6.1 Wiring

A scheduled job, `python -m tvbf.jobs.images_refresh`, on `jobs/scheduled.py`'s run-row shape:
`kind='images_refresh'` added to `ck_ingest_run_kind` NOT VALID, its own
`HEALTHCHECK_IMAGES_URL`, a row in `orchestration/flows/deployments.py` (`tvbf-images-refresh`, cron
`0 14 * * *`, timeout 5400 s, *Runs after* `tvbf-catalog-delta`), and `task refresh:images` as the
manual trigger. Poll it through `task ingest:status`. While it runs, its live `ingest_run` row holds
the worker's deploys (NEU-2548), which the 60-minute budget bounds.

### 6.2 Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `IMAGES_BUCKET` | `tvbf-images` | |
| `IMAGES_S3_ENDPOINT`, `IMAGES_ACCESS_KEY_ID`, `IMAGES_SECRET_ACCESS_KEY` | unset | R2's S3 endpoint and a token that reads and writes this one bucket |
| `IMAGES_RATE_PER_SECOND` | 20 | ceiling on downloads from TMDB's image CDN |
| `IMAGES_RENEW_AFTER_DAYS` | 120 | |
| `IMAGES_RUN_BUDGET_MINUTES` | 60 | a run stops cleanly here, and the next one carries on |
| `IMAGES_MIN_COVERAGE` | 0 | the run fails below it; 0 only logs. Set to 0.99 after the first fill (IM-16) |
| `IMAGES_MAX_AGE_DAYS` | 135 | the run fails if a stored file at a prefilled size the catalog names is older |

The job refuses to start without the three credentials (exit 1, `status=down`, no run row). No other
job or the API reads them. Like every setting, they are added to both compose files and the
worker's Coolify UI. The rate is a `rate_budget` source of its own, `tmdb_images` (the image CDN is
not the API, and the TMDB proxy forwards only `/3/*`, so this does not re-register the budget
NEU-2700 moved to the proxy); downloads run concurrently under it.

### 6.3 A run

1. Read every distinct image path from the five columns (IM-1) and expand each to its prefilled
   sizes. Skip and count a path whose extension §5.1 does not allow.
2. List the bucket.
3. **Store** what is missing, then **renew** what is older than the renewal age, oldest first, until
   the budget runs out. Each downloads from `https://image.tmdb.org/t/p` directly and writes the
   same key and content type as §5.2. The address is its own constant, never
   `TMDB_IMAGE_BASE_URL`, which after the switch points at us. Only prefilled sizes are renewed;
   an on-demand size expires.
4. A `404` is counted and skipped. A `429` honours `Retry-After` for the whole run. Any other
   failure is retried, then counted.
5. Judge the outcome and write the run's detail: wanted, stored, renewed, not found, failed,
   skipped, coverage, oldest age, and whether the budget ran out.

The storage client is `obstore` (typed, async, with an in-memory store for tests), behind a small
interface of our own: list, put. It goes into the app's environment (`task deps:add`).

### 6.4 When a run fails

- **Image coverage** at the end is under `IMAGES_MIN_COVERAGE`.
- Any stored file at a prefilled size that the catalog still names is older than
  `IMAGES_MAX_AGE_DAYS`.
- It crashes, or cannot list the bucket.

Single download failures do not fail it.

## 7. The switch

One PR:

- `docker-compose.prod.yml` and `docker-compose.worker.yml`: `TMDB_IMAGE_BASE_URL:
  https://images.tvbingefriend.com`. `config.py` keeps TMDB (IM-13).
- `catalog/images.py`: `POSTER.original = "w780"`, `PROFILE.original = "h632"`; `STILL` unchanged.
  Its docstrings and the setting's comment stop calling the base TMDB's.
- `openapi.json` and `schema.d.ts` do not change (values, not shapes).

Before the merge, check whether `TMDB_IMAGE_BASE_URL` is set in either Coolify resource's UI, where
Coolify keeps the value it first read, and remove it.

`image_original` changing size (IM-14) ships in its own earlier PR, because it is independent of the
host and visible before the switch.

## 8. Verification

| Check | How | When |
| --- | --- | --- |
| The image host | `curl` a poster twice: `FETCHED`, then `STORED` | after its deploy |
| Refusals | a wrong size, a wrong extension and `/` all `404`; `POST` is `405` | after its deploy |
| Bounded originals | `GET /people/{id}` and `/episodes/{id}` return h632 and `original` URLs; `/shows/{id}` w780 | after that PR's deploy |
| No page uses TMDB | load home, browse, a show, a season, an episode, a person and the show page's providers, and list the image hosts requested | after the switch |
| Push | `POST /me/push/test` for a show with a poster: the icon URL is on the image host | after the switch |
| The job | one run by hand with a 2-minute budget | after its deploy |
| Renewal | tests with an old modified time, and one hand run with `IMAGES_RENEW_AFTER_DAYS=0`, budget 1 minute, which must report renewals | after its deploy |
| The first fill | coverage reaches 99%, then `IMAGES_MIN_COVERAGE=0.99` is set and the next run passes | validation ticket (~5 weeks) |
| Every day after | the job asserts it itself (§6.4) | built in |

**Monitors:** the job's deadman (`HEALTHCHECK_IMAGES_URL`), and an Uptime Kuma HTTP check on one
poster at `images.tvbingefriend.com`.

## 9. Cost

R2 includes 10 GB, 1 million writes and 10 million reads a month, no bandwidth charge. About 55 GB
stored is about $0.70 a month beyond that. Renewal is about 22,000 writes a day, about 665,000 a
month, inside the allowance; the daily listing is about 2,700 list calls. Workers Paid includes
10 million requests a month.

## 10. Risks

- **Anyone can make us store any TMDB image** at an allowed size, `original` included. Each expires.
  Accepted.
- **A preview build of `tvbf-images` shares the production bucket.** It stores the same files under
  the same keys.
- **The first five weeks are partial.** An outage then blanks what the job has not reached. Accepted
  (IM-16).
- **TMDB's image CDN may throttle 20/s.** The job honours `429` and `IMAGES_RATE_PER_SECOND` is a
  setting.
