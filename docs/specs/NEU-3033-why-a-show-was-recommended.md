# NEU-3033 — Say why a show was recommended, on its show page

**Ticket:** [NEU-3033](https://linear.app/neuroticsasquatch/issue/NEU-3033)
**Validated by:** [NEU-3034](https://linear.app/neuroticsasquatch/issue/NEU-3034/validate-the-because-anchors-on-the-first-weekly-batch-after-neu-3033) (blocked by this one; the checks that need the next weekly batch)
**Project:** tvbf: Maintenance
**Repo:** `tvbf`, backend and `frontend/`. One migration, one new route, one prompt change.
**Written:** 2026-12-13

Recommended for you shows twelve cards and says nothing about why each one is
there. Open one of those shows and its page doesn't say it was recommended at
all. This spec adds one line to the show page of a show in the viewer's current
twelve:

> Because you liked *Line of Duty*, *Happy Valley* and *Broadchurch*

Each title links to its own show page. The shows named come from the viewer's
own history. They are checked against it before they are stored, so the line
can't say something false about the viewer.

Vocabulary is the glossary's (`CONTEXT.md`, ADR-0013): **recommendation set**,
**taste payload**, **taste signal** (LIKED / NOT LIKED / INTERESTED),
**resolution**, **My Shows**. This spec adds one term: an **anchor** is a show
the viewer liked that a recommendation is attributed to. A recommendation has
zero to three anchors.

---

## 1. Facts this design rests on

- **The model already explains each pick, and we deliberately don't show it.**
  Every suggestion carries a `reason`, one sentence of prose
  (`recommendations/prompt.py`, `INSTRUCTION`). It is stored in
  `app.user_recommendation.reason` and is "written and never served" since
  2026-08-17 (`app/models.py`, `UserRecommendation`; NEU-1112 contract). That
  docstring says the stored value "can assert things about a show that are
  untrue". Nothing checks it.
- **NEU-3016's human read is why Opus 5.5 runs in production:** its reasons
  "cited the user's own ratings by name". So the model already does the
  attribution this spec wants. What's missing is a form we can check.
- **The taste payload's tiers are `liked`, `not_liked` and `interested`**
  (`recommendations/taste.py`, `TasteLabel`). Each row is
  `[title, year, pct, stars]` (`payload.COLUMNS`), and the title is exactly
  `catalog.show.name` (`payload._rows`). So the model can copy a liked show's
  name exactly. Validating that copy is a lookup, not a fuzzy match.
- **LIKED is wider than "liked".** A show is LIKED when it is rated 3.5 stars
  or more, when half or more of it has been watched, *or* when it is in My
  Shows with at least one episode watched and wasn't abandoned
  (`taste.classify`). The third clause covers someone one episode into a show
  they haven't judged yet. "Because you liked" would overclaim there (§3).
- **Production calls Claude Opus 5.5 through Message Batches**, Mondays at
  12:15 UTC, collected by the batch wait (NEU-3018, NEU-2564). NEU-3016
  measured a mean of 5,457 input and 3,101 output tokens a call, and $2.18 per
  user per year on the batch.
- **`PROMPT_VERSION` is in the payload hash** (`payload.py`). Bumping it changes
  every user's hash, so the whole cohort regenerates once, in the next weekly
  batch.
- **The current twelve are one definition.** `recommendation_repo.list_current_recommendations`
  is the newest succeeded set. It filters adult and tombstoned shows, and
  anything on the never-recommend list (`exclusion.show_ids_never_to_recommend`),
  at read time. `recommendation_service.DISPLAY_LIMIT` (12) is sliced off the
  front of it.
- **The SPA already invalidates `["me-recommendations"]`** on every mutation
  that creates or removes a never-recommend record (`frontend.md`). React
  Query's invalidation is a prefix match, so any key starting with
  `"me-recommendations"` is refreshed by those same mutations at no extra cost.

## 2. Decisions

| # | Decision | Rejected |
|---|---|---|
| D1 | Anchors are **structured**: the model returns a `because` list of liked-row titles, and each is checked against the user's own history before it's stored. | Serving `reason` (§2.1). Deriving anchors without the model (§2.2). |
| D2 | Stored in a **new table**, `app.user_recommendation_anchor`, one row per anchor. | An `int[]` column on `app.user_recommendation` (§5.1). |
| D3 | Only a **strong** LIKED row can be an anchor: rated 3.5 stars or more, or at least half watched. A row that is LIKED only because it is in My Shows with an episode watched can't be one. | Any LIKED row (§3). |
| D4 | Copy: **"Because you liked X, Y and Z"**. Decided by the user on 2026-12-13. It is true because of D3: every anchor is a show the viewer rated 3.5 or more, or watched at least half of. **D3 and D4 stand or fall together.** | "Based on X, Y and Z" (makes no claim, but D3 already makes the claim true, so the vaguer wording buys nothing). "Because you watched" (wrong for a rating-only anchor). "Fans of X also like…" (claims a crowd we don't have). |
| D5 | A **separate per-user read**, `GET /me/recommendations/{show_id}`, `private, no-store`. | A field on `GET /shows/{id}` (§6.1). |
| D6 | Only **the twelve on the grid** count. Ranks 13–25, and any show the read-time filters remove, get no line. | Any row of the current set (§6.2). |
| D7 | `200` in both cases (`recommended: true/false`). `404` only for an unknown show id. | `404` for "not recommended" (§6.3). |
| D8 | A recommended show with no surviving anchors reads **"Recommended for you"**, the header alone (§7). That includes every set written before this ships. | Rendering nothing until the next batch (§8). |
| D9 | `PROMPT_VERSION` goes from `"5"` to `"6"`. The cohort regenerates in the next Monday batch. | Shipping without a bump, which re-runs nobody. |

### 2.1 Why not serve `reason`

It is model-authored prose about the user and about the show, and nothing
checks either half. "Because you rated *The Wire* five stars" is a claim about
the user that might be false, and the page would show it as fact. The fixes
for that (parsing claims out of prose, or a second model call to fact-check
the first) cost more than structuring the claim to begin with. `reason` stays
as it is: asked for, stored, never served. NEU-1112 recorded why it stays in
the prompt: taking it away pushes the model's explanations into `title`.

### 2.2 Why not derive anchors without the model

The candidate was: anchors are the liked shows whose TMDB "More like this"
list (`catalog.show_recommendation`) contains the recommended show. NEU-1180
measured that graph against a known-good week and found recall of 1 in 21,
so most recommendations would get no anchor. It would also explain a pick by
a link the model never used. Genre overlap is worse still: it names whichever
liked show shares "Drama".

## 3. Which liked rows may be anchors (D3)

An anchor must satisfy two conditions, both at the time the answer is read:

1. it is in the user's **LIKED** tier (`taste.classify` answers `LIKED`), and
2. it is **strong**: its effective stars are at least `taste.LIKED_STARS`
   (3.5), or its completion `pct` is at least `taste.LIKED_PCT` (50).

Condition 2 removes the case where "liked" would overclaim: a show in My
Shows, one episode in, not rated. With it, every anchor is a show the viewer
rated 3.5 or more, or watched at least half of. A half-watched, unrated show is
an inference, but it is the same inference the LIKED tier itself makes, and a
show rated 2.0 or lower is never LIKED (the rating override in
`taste.classify`). That is what makes D4's wording true, so **condition 2 must
not be relaxed without changing D4 to wording that claims less**. The LIKED
rule stays as it is; this is a narrower filter on top of it, used only for
anchors. The instruction tells the model the same rule (§4), so few anchors
should be dropped by it.

The anchor rule lives in one function, `anchors.is_strong(signal)`, next to the
tier rules it reads.

## 4. The output contract (prompt version 6)

`OUTPUT_SCHEMA` gains one property per recommendation, and it is **required**
in the schema:

```json
"because": {"type": "array", "items": {"type": "string"}}
```

It is required so that Claude's structured output always includes the key.
The schema can't cap the list at three: the provider supports no `minItems`
above 1, and NEU-3016 didn't measure `maxItems`. So the cap is enforced in
code (§5).

`INSTRUCTION` gains:

- `"because": ["..."]` in the reply form, beside `reason`.
- One sentence: *"because" lists one to three series that best explain this
  recommendation, each copied exactly as written from the "title" column of a
  "liked" row whose "stars" is 3.5 or more or whose "pct" is 50 or more — never
  a series from another group and never one the user message does not name.*

The literal word "json" is still present (`client._to_wire`'s guard). The
`exclude` paragraph doesn't change.

`prompt.Suggestion` gains `because: tuple[str, ...]`. **The parser is lenient
about it.** A missing, non-list or malformed `because` reads as `()`, and
non-string or blank entries are skipped. A recommendation is never dropped
over `because`, and `because` never affects `Attempt.believable`, the retry
in `_ask` or the rescue's "more rows" comparison. Anchors decorate a
recommendation; a bad anchor list must not cost the user the recommendation
itself.

The DeepInfra rollback path sends the same instruction with no schema. A model
that ignores the clause produces sets with no anchors, which §8 already
handles.

## 5. Validation and storage

`recommendations/anchors.py` is new. It holds the candidate set, the
strength rule (§3) and the match.

```
AnchorCandidates   # folded title -> tuple of show ids, built from strong LIKED rows only
candidates_from(signals, titles) -> AnchorCandidates   # pure; signals from taste_for_user, titles from show_repo.titles_for_ids
load_candidates(db, user_id) -> AnchorCandidates      # taste_for_user + titles_for_ids, for collect
match_each(db, offered: Sequence[Sequence[str]], candidates) -> list[tuple[int, ...]]  # every row's list, one fold
keep(matched, *, recommended_show_id) -> tuple[int, ...]                              # drop the show itself, cap at 3
```

**Matching.** The offered strings are folded by Postgres in one round trip
(`sql_fold.folded` over `unnest(:titles)`), because the codebase has exactly
one fold and it runs in Postgres. Each folded string is looked up in the
candidates:

- Exactly one show id: kept.
- None: dropped. The model named something that isn't a strong liked row.
- More than one: dropped. Two of the user's liked shows fold alike, e.g. the
  UK and US *Shameless*. Every LIKED show counts here, strong or not, because
  every one is a `liked` row the model can see; only then must the one match
  be strong. The model sends no year, and attributing a pick to the
  wrong one is the false statement this design exists to prevent.

After matching, duplicates collapse (first position wins), the recommended
show itself is removed (it can't be in the LIKED tier, since every liked show
is on the never-recommend list, but the check is one line), and the result is
cut to three, in the model's order.

**Where it runs.** `answer.read_response` takes `anchor_candidates` beside
`excluded_show_ids`, and `resolve_all` attaches the matched ids to each
`NewRecommendation`. Every path that turns an answer into rows goes through
those two functions. The callers supply candidates the way they already
supply exclusions:

- **The synchronous side** (`synchronous.attempt`: the `--user` pass, the
  admin trigger and the rescue) uses `TastePayload.anchor_candidates`.
  `build_payload` fills it from the `signals` and `titles` it already loads, so
  this costs no extra query.
- **Collect** calls `anchors.load_candidates(db, user_id=request.user_id)`
  alongside its existing `load_show_ids_never_to_recommend`. That costs one
  `taste_for_user` per answered request. It reflects the user's history when
  the answer is read, which is the B11 choice collect already makes for
  exclusions. A show the user unrated between Monday's submit and the collect
  can't become an anchor.

`AnchorCandidates` isn't part of the payload's JSON or its hash. It is
derived from the same signals.

**Observability.** `write_answer`'s summary line gains "*k* of *m* offered
anchors kept". The anchors the model offered stay in `raw_response`, like
everything else it said, so a validation miss can be diagnosed by query
(NEU-3034).

### 5.1 The table

```
app.user_recommendation_anchor
  recommendation_id  uuid      NOT NULL  FK app.user_recommendation.id ON DELETE CASCADE   (fk_user_recommendation_anchor_recommendation)
  position           smallint  NOT NULL  CHECK (position BETWEEN 1 AND 3)                   (ck_user_recommendation_anchor_position)
  show_id            bigint    NOT NULL  FK catalog.show.id ON DELETE CASCADE                (fk_user_recommendation_anchor_show)
  PRIMARY KEY (recommendation_id, position)
  UNIQUE (recommendation_id, show_id)                                                       (uq_user_recommendation_anchor_show)
  INDEX (show_id)                                                                           (ix_user_recommendation_anchor_show_id)
```

Every constraint is named in `app/models.py`, because `create_all` and Alembic
must agree on the names. The `show_id` index exists for the cascade, not for
reads: `orphan_retire` deletes `catalog.show` rows in bulk, the same reason
`ix_user_recommendation_show_id` exists. Like the set's other rows, these are
written once and never updated, in the same `write_set` transaction.
`write_set` flushes after adding the recommendations, because no
`relationship()` is declared and the anchor rows need the recommendation ids.
Account deletion cascades through set → recommendation → anchor.

**Why not an `int[]` column on `app.user_recommendation`:** it can't be a
foreign key. A show deleted by `orphan_retire` would leave an id behind that
points at nothing, or at a different show if the id is ever reused. Every other
`app` → `catalog` reference in this repo is a foreign key, and
`scripts/refresh_db.sh` snapshots and restores those generically, so a new one
needs no extra handling there. The table costs one join on one read path.

## 6. The read: `GET /me/recommendations/{show_id}`

In `routers/me.py`, next to `GET /me/recommendations`. Dependency
`get_current_user`. No CSRF, since it's a GET.

| Status | Body | When |
|---|---|---|
| `200` | `{"recommended": true, "because": [ShowRef, …]}` | the show is in the viewer's current twelve |
| `200` | `{"recommended": false, "because": []}` | anything else: not in the set, rank past the twelve, filtered at read time, no set at all |
| `401` | `auth_required` | no session |
| `404` | `not_found` | no `catalog.show` row has this id (the dismiss route's rule) |
| `422` | — | non-integer id |

**`Cache-Control: private, no-store`.** The answer changes with every My Shows,
rating, watch and dismiss mutation, and the browser cache can't be
invalidated. That is `/trending`'s reasoning, and `GET /me/recommendations`
uses `no-store` for the same reason.

The model is `RecommendationReasonOut(ApiSchema)`: `recommended: bool`,
`because: list[ShowRef]` (`catalog.schemas.ShowRef`: id, name, image_medium,
premiered). Anchors come back in `position` order.

**Service, `recommendation_service.reason_for_show(db, user_id, show_id)`:**

1. `list_current_recommendations(...)[:DISPLAY_LIMIT]`, the grid's own read
   and slice. If the show isn't among those rows, return `recommended: false`.
2. Load that row's anchors joined to `catalog.show`, **minus any anchor the
   viewer has since rated at or below `taste.NOT_LIKED_STARS`** (one
   anti-join on `app.user_show_rating`). A set is a weekly snapshot, and its
   anchors are only as fresh as the set. The one change that would make the
   line visibly false within the week is an explicit low rating. Any other
   change to the user's history changes the hash, so the next Monday's set
   replaces the anchors anyway. Anchors aren't filtered for `adult` or
   `deleted_upstream_at`: they are the viewer's own shows, and their pages
   still load.

Two queries. The first is the grid's existing query.

### 6.1 Why not a field on `GET /shows/{id}`

`/shows/{id}` is already `no-store` per user, so the cache argument is a tie.
The difference is the rules. This answer has to match the grid exactly: the
current succeeded set, the never-recommend anti-join, the read-time filters
and the twelve-row cap. Those live in `recommendation_repo` and
`recommendation_service`. Calling them from the browse detail route would put
recommendation logic on the most-requested route in the app, and add the grid
query to every show page load for a line that applies to twelve shows. A
separate route keeps one owner for "is this on my grid" and costs one small
request per show page.

### 6.2 Why only the twelve (D6)

The line should appear exactly when the grid shows the card. If ranks 13–25
counted, a show could say "Recommended for you" while appearing nowhere in
Recommended for you, and the viewer couldn't find it or dismiss it from the
grid. Restricting to the twelve also gives promotion for free: dismiss one
card, the thirteenth moves up, and its show page gains the line on the next
read.

### 6.3 Why `200` and not `404` for "not recommended"

"Not recommended" is the answer for almost every show page, not an error. As a
404 it would go through `apiFetch`'s error path and React Query's retries, and
leave a red line in the console on almost every show page. NEU-1112 made the
same choice for the grid (`200` with an empty list, never `204`) so that the
SPA can tell "nothing to show" from "the request failed" by status code. The
`404` stays for a show id that doesn't exist.

## 7. The SPA

**Hook.** `useRecommendationReason(showId)` in `src/api/me.ts`, query key
`["me-recommendations", "reason", showId]`, `staleTime: 0` (like
`useRecommendations`), enabled only with a signed-in user. Because the key
starts with `"me-recommendations"`, every mutation that already invalidates the
grid also refreshes this. Add the show to My Shows from its page and the line
disappears without a reload. No new invalidation is needed.

**Component.** `RecommendationReason` (`src/components/RecommendationReason.tsx`),
rendered in `ShowDetailPage` **directly above `<WhereToWatch />`**, after
"Your rating". It's small text with no section chrome: a bold **Recommended
for you** header at body size, with a thumbs-up icon to its left, and under it,
when there are anchors, one muted line:

| Response | Renders |
|---|---|
| pending, error, or `recommended: false` | nothing |
| `recommended: true`, `because: []` | the header alone |
| `recommended: true`, 1 anchor | the header, then Because you liked **X** |
| 2 anchors | the header, then Because you liked **X** and **Y** |
| 3 anchors | the header, then Because you liked **X**, **Y** and **Z** |

The header was added after the first deploy, at the owner's request
(2026-12-13); before it, the no-anchor case was the muted line "Recommended for
you" and the anchored case was the reason line alone.

Each name is a `Link` to `/shows/{id}`. The list has no Oxford comma, to match
the wording the user asked for. The join is a small pure helper
(`lib/anchorList.ts`) so it can be tested on its own. Nothing renders while the
request is pending, so the line appears late rather than flashing and
disappearing.

**Types.** `task fe:generate`, then commit `openapi.json` and `schema.d.ts`.
`RecommendationReason = components["schemas"]["RecommendationReasonOut"]` in
`types.ts`.

## 8. Rollout

1. Merge → the API and worker deploy, and the migration runs. Every existing
   set is prompt version 5 with no anchors, so every recommended show page reads
   **"Recommended for you"** (D8). That line is true, and it's the same thing
   the page will say forever for a recommendation whose anchors all failed
   validation. So the transition state needs no special handling, and no
   placeholder state is shipped and then removed.
2. A hand run for the owner's account, `POST /admin/recommendations` with their
   `user_id`, proves the path end to end the day it ships, for one synchronous
   call.
3. The next Monday batch regenerates the whole cohort, because the bump changes
   every hash. NEU-3034 checks it.

**Cost.**

- *The regeneration:* one batch call per user who would otherwise have been
  skipped as unchanged. That's about $0.04 a user, at NEU-3016's $2.18 a year
  over 52 calls.
- *Each call afterwards, an estimate, not measured:* a `because` of two or
  three titles is about 15 output tokens once JSON quoting is counted, so about
  **375–400 extra output tokens** per 25-recommendation answer, plus about 80
  input tokens for the instruction sentence. Against NEU-3016's mean of 3,101
  output tokens that's roughly **+12–13% output**. Output dominates the price,
  so the upper bound is about +13% of $2.18, **≈ $0.28 per user per year** on
  the batch. NEU-3034 measures the real number from `output_tokens`.
- *Headroom:* Opus 5.5's mean of 3,101 plus about 400 is well under
  `Prompt.max_tokens` (8,192). The DeepInfra rollback ran 3,700–6,700 (NEU-2558),
  so the largest library would land near 7,100, about 13% short of the ceiling.
  That's acceptable for a rollback path. If it ever fires, re-measure.

## 9. Out of scope

- Showing `reason`, or any anchor, on the grid's cards. A card has about 97px
  of text width (`frontend.md`).
- Dismissing a recommendation from its show page.
- Re-recording `tests/fixtures/recommendations/`. Those recordings have no
  `because`, and parsing them still has to succeed with zero anchors. That is a
  test this ticket adds, not a reason to retake them.
- Live re-classification of anchors on read, beyond the low-rating filter in §6.
- Explaining recommendations to anyone but their owner.

## 10. Open questions

- **Q1 — the wording. Resolved 2026-12-13: "Because you liked X, Y and Z"**
  (D4). The user briefly chose "Based on", then returned to "Because you liked"
  on the grounds that D3 already makes it true.
- **Q2 — D3's strictness. Resolved 2026-12-13: strict.** It is what makes D4's
  wording true. Relaxing it later means changing both D3 and D4, plus a
  `PROMPT_VERSION` bump and another full regeneration.

## 11. Acceptance criteria

All of these can be checked in one sitting once the change is deployed. Checks
that need the next weekly batch are NEU-3034's.

- [ ] `tests/unit/recommendations/test_prompt.py`: `parse_suggestions` reads
      `because`, and drops nothing when `because` is missing, not a list,
      holds non-strings or holds blanks. The two recorded JSON fixtures still
      parse, with `because == ()` on every suggestion (the third,
      `malformed.json`, is not JSON by design).
- [ ] `tests/unit/recommendations/test_anchors.py` (new): `is_strong` accepts
      stars ≥ 3.5 or pct ≥ 50, and rejects a LIKED-by-membership-only signal.
- [ ] `tests/integration/recommendations/test_anchors.py` (new): `match` keeps an
      exact and an accent/punctuation-folded title, and drops an unknown
      title, a NOT LIKED or INTERESTED title, a weak LIKED title, and a title
      two candidates fold to. It collapses duplicates and keeps at most
      three, in the model's order.
- [ ] `tests/integration/recommendations/test_answer.py` (new): a read answer writes
      anchor rows in `position` order through `write_set`. A recommendation
      whose `because` is all invalid is still stored, with no anchors, and
      `believable` is unchanged.
- [ ] Collect: a batch line's anchors are matched against the candidates at
      collect time. A show unrated between submit and collect isn't stored as
      an anchor.
- [ ] `tests/integration/routers/test_me_recommendations.py` (extended): `200
      recommended:true` with anchors for a rank inside the twelve. `200
      recommended:false` for rank 13+, for a show the viewer has since added
      to My Shows, for a dismissed show, and for a viewer with no set. `404`
      for an unknown show id. `Cache-Control: private, no-store`. An anchor
      rated ≤ 2.0 after the set was written is omitted.
- [ ] `PROMPT_VERSION == "6"`, and `INSTRUCTION` still contains lower-case
      `json`.
- [ ] Migration applied in production:
      `\d app.user_recommendation_anchor` shows the three named constraints
      and the `show_id` index. `alembic check` is clean in CI.
- [ ] `openapi.json` and `frontend/src/api/schema.d.ts` regenerated and
      committed, and CI's `api-types` passes.
- [ ] `frontend`: `RecommendationReason.test.tsx` covers the five rows of §7's
      table. `anchorList.test.ts` covers 1, 2 and 3 names.
- [ ] After deploy, on production, with an owner set still at prompt version
      5: a show on the owner's grid reads "Recommended for you", and a show
      not on it shows nothing.
- [ ] After deploy, `POST /admin/recommendations` with the owner's `user_id`
      writes a succeeded set at `prompt_version = '6'`, and
      `SELECT count(*) FROM app.user_recommendation_anchor a JOIN app.user_recommendation r ON r.id = a.recommendation_id WHERE r.set_id = '<that set>'`
      is non-zero.
- [ ] After that run, a show on the owner's grid reads "Because you liked …",
      and each name opens that show's page. Adding the show to My Shows from
      its page removes the line without a reload.
- [ ] `.claude/docs/patterns-recommendations.md` gains a paragraph on anchors
      (D1, D3, §5), and `.claude/docs/architecture-endpoints.md` gains the
      route. The root `CLAUDE.md`'s `app` table list and cross-schema FK list
      gain `user_recommendation_anchor`. `frontend.md`'s module map gains
      `RecommendationReason`.

## 12. Files

| File | Change |
|---|---|
| `src/tvbf/recommendations/prompt.py` | `INSTRUCTION` clause, `OUTPUT_SCHEMA.because`, `Suggestion.because`, lenient parse |
| `src/tvbf/recommendations/payload.py` | `PROMPT_VERSION = "6"`, `TastePayload.anchor_candidates` |
| `src/tvbf/recommendations/anchors.py` | new: `is_strong`, `AnchorCandidates`, `candidates_from`, `load_candidates`, `match_each`, `keep` |
| `src/tvbf/recommendations/answer.py` | `read_response` / `resolve_all` take `anchor_candidates`, summary line |
| `src/tvbf/recommendations/synchronous.py`, `cohort.py` | pass candidates (payload's / `load_candidates`) |
| `src/tvbf/app/repos/recommendation_repo.py` | `NewRecommendation.anchors`, `write_set` writes them, `list_anchors(recommendation_id, user_id)` |
| `src/tvbf/app/models.py` | `UserRecommendationAnchor` |
| `migrations/versions/<rev>_user_recommendation_anchor.py` | the table |
| `src/tvbf/app/services/recommendation_service.py` | `reason_for_show` |
| `src/tvbf/app/schemas.py` | `RecommendationReasonOut` |
| `src/tvbf/routers/me.py` | `GET /me/recommendations/{show_id}` |
| `openapi.json`, `frontend/src/api/schema.d.ts`, `types.ts` | regenerated / alias |
| `frontend/src/api/me.ts` | `useRecommendationReason` |
| `frontend/src/components/RecommendationReason.tsx`, `lib/anchorList.ts` | new |
| `frontend/src/pages/ShowDetailPage.tsx` | render above `WhereToWatch` |
| docs listed in §11's last box | |

## References

- `docs/specs/tvbf-personalized-recommendations-project-spec.md` (§5.1 tiers, §7 output contract, §8 never-recommend)
- `docs/specs/NEU-1112-recommendations-page-contract.md`
- `docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md` (B11: state loaded at collect)
- `docs/specs/NEU-3017-anthropic-recommendation-clients.md`
- `.claude/docs/patterns-recommendations.md`
