# NEU-3288 — Sort a user's shows by unwatched count

**Ticket:** NEU-3288
**Repo:** `tvbf`, `frontend/` only
**Project:** tvbf: Maintenance
**Glossary:** `CONTEXT.md` — **Unwatched count**, **Special**, **Watch Next**, **My Shows**
**Status:** approved for implementation

Paths are relative to `frontend/src/` unless they start with `docs/`, `.claude/` or `CONTEXT.md`.

---

## 1. What this is

Two new sort options, **Most Unwatched** and **Fewest Unwatched**, on the lists of shows a user
tracks. Today nothing orders shows by how much is left to watch, so finding the show that is nearly
caught up, or the one with the biggest pile, means reading the counts row by row.

They appear on:

| List | Component | Sort module |
| -- | -- | -- |
| My Shows | `components/library/LibraryActiveList.tsx` | `components/home/librarySort.ts` |
| Watched | `components/library/LibraryWatchedList.tsx` | `components/home/librarySort.ts` |
| Watch Next | `components/home/WatchNextList.tsx` | `components/home/watchNextSort.ts` |
| A friend's My Shows and Watched | the same two library components, from `FriendProfilePage` | `components/home/librarySort.ts` |

All of them already sort in the browser, and every row already carries `aired_episode_count` and
`watched_episode_count`. There is no API, schema or database change, and it ships as one PR.

## 2. Decisions

### 2.1 The count

The unwatched count is `Math.max(0, aired_episode_count - watched_episode_count)`. Both fields
already leave out specials, and the aired one leaves out future episodes, so this is the gap the
progress bar shows.

The watched field also counts a watched episode whose air date is missing or in the future, so the
subtraction can come out low. Measured on the local database on 2026-12-20, it differed from an
exact count on 2 of 1,202 tracked shows. Accepted.

Rejected: an exact `unwatched_episode_count` from the server. It would add a query and a field to
three payloads for those two rows, and the sort could then disagree with the progress bar beside it.

### 2.2 Zero goes last, in both directions

A show with an unwatched count of 0 sorts to the bottom under **both** options. That covers
caught-up and finished shows, and shows with nothing aired yet. In the same measurement they were
266 of 1,202 (22%), so plain ascending order would put all of them ahead of the first show with
anything to watch. The My Rating sorts already treat unrated shows this way.

Ties, including the whole zero group, fall back to show title through the comparators' existing
`tiebreak`, ascending in both directions.

### 2.3 One comparator, shared

The count and its ordering are written once and used by both sort modules. Put them in
`components/home/unwatchedCount.ts`:

```ts
type UnwatchedInput = { aired_episode_count: number; watched_episode_count: number };

export function unwatchedCount(entry: UnwatchedInput): number;

/** Shows with nothing left sink to the bottom in both directions. Returns 0 on a tie. */
export function compareUnwatched(a: UnwatchedInput, b: UnwatchedInput, desc: boolean): number;
```

Each module adds two cases of the form `compareUnwatched(a, b, true) || tiebreak`.

### 2.4 Keys, labels and menu position

| Key | Label |
| -- | -- |
| `unwatched_desc` | Most Unwatched |
| `unwatched_asc` | Fewest Unwatched |

Most comes before Fewest in both menus.

- `LIBRARY_SORTS`: directly after **Last Aired**. Add both keys to `LibrarySort`.
- `WATCH_NEXT_SORTS`: directly after **Newest Unwatched**. Add both keys to `WatchNextSort` in
  `api/types.ts`.

These keys never reach the API. `WatchNextSort` in `api/types.ts` is the SPA's own type and already
differs from the backend's type of the same name; leave the backend's alone.

Neither option goes in the Watched tab's `DISABLED_SORTS`: `WatchedEntry` carries both counts.

### 2.5 A friend's library uses the friend's counts

The row's counts belong to the library's owner, so on a friend's profile the sorts order by what the
friend has left. This matches the progress bar on the row and the Last Watched and My Rating sorts.
It needs no code. Rejected: the viewer's own counts, which would need a rule for shows the viewer
does not track.

### 2.6 Defaults and persistence

No default sort changes, and no storage key is renamed. `usePersistedSort` validates against the key
list, so the new values persist once they are in `LIBRARY_SORT_KEYS` and `WATCH_NEXT_SORT_KEYS`,
which are derived from the menus.

Marking an episode watched refetches these lists, so a row can move while one of the new sorts is
active. Oldest Unwatched already behaves this way. Nothing to build.

## 3. Acceptance criteria

Vitest, run with `task fe:test -- <file>`:

1. `components/home/unwatchedCount.test.ts`: aired 10, watched 4 gives 6; aired 4, watched 5 gives
   0, not -1; nothing aired gives 0. `compareUnwatched` puts a 0 after a non-zero row in both
   directions and returns 0 for two equal counts.
2. `librarySort.test.ts`: with counts 0, 1, 5 and 12, `unwatched_desc` gives 12, 5, 1, 0 and
   `unwatched_asc` gives 1, 5, 12, 0. Equal counts, and several zeros, are in title order in both
   directions. One case sorts `WatchedEntry` rows, so the Watched shape is covered.
3. `watchNextSort.test.ts`: the same two orders and the title tiebreak. The existing test that pins
   the menu order is updated for the two new options, and the labels are asserted.
4. `LibraryWatchedList.test.tsx`: Most Unwatched and Fewest Unwatched are enabled in the Watched
   tab's sort menu.
5. `LibraryActiveList.test.tsx`: choosing Fewest Unwatched reorders the rendered rows, and the choice
   survives a remount.
6. `task fe:lint`, `task fe:typecheck` and the pre-commit hooks pass.

In the browser, once deployed, in one sitting:

7. On My Shows, Watched and Watch Next, pick each option and compare the first few rows with their
   watched and aired counts. Caught-up and finished shows are at the bottom under both. Reload, and
   the choice is still selected.
8. On a friend's profile, Most Unwatched orders by the friend's progress bars.

No check waits on a schedule or a long run, so there is no validation ticket.

A show whose only unwatched episodes are specials or not yet aired counts as 0. The server's two
count queries enforce that and the repo's existing tests own it; the frontend tests cover what
happens to a 0.

## 4. Docs this changes

- `CONTEXT.md`: **Unwatched count**, added with this spec.
- `.claude/docs/frontend.md`: the "sort/filter client-side" convention and the module map name
  `home/myShowsSort.ts` as the place for My Shows' sort keys. Nothing imports that file; My Shows and
  Watched use `home/librarySort.ts`. Correct both mentions and add `unwatchedCount.ts` to the map.

## 5. Out of scope

- **Upcoming**, all three tabs. Decided 2026-12-20: they keep their current sorts.
- Show search and Discover, which list catalog shows rather than a user's own.
- Showing the unwatched count as a number on a row or card.
- Any backend sort value (`MyShowsSort`, `WatchedSort`, the server's `WatchNextSort`).
- Deleting the unused `home/myShowsSort.ts`.
