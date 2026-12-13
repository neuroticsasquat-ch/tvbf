# NEU-1061 — Where to watch on the show page

**Ticket:** [NEU-1061](https://linear.app/neuroticsasquatch/issue/NEU-1061/show-where-to-watch-on-the-show-page-with-per-item-justwatch)
**Project:** TVBF: Streaming Availability
**Blocked by:** [NEU-2963](https://linear.app/neuroticsasquatch/issue/NEU-2963/refresh-watch-providers-nightly-for-tracked-shows), the nightly watch-provider refresh for tracked shows (see §8). Storage shipped in NEU-1033 and was filled by NEU-1034 (both merged).
**Repo:** `tvbf`, both halves: one route in the backend, one section in `frontend/`.
**Written:** 2026-12-10

A show page cannot say where the show is streaming. The catalog has held the
answer since the first full ingest: `watch/providers` is in `DEFAULT_APPEND`
(`src/tvbf/tmdb/client.py`) and `_write_watch_providers`
(`src/tvbf/tmdb/upsert.py`) fills `catalog.watch_provider` and
`catalog.show_watch_provider` on every fetch. Nothing reads either table.

This spec adds the read path: one browse route and one section on the show
page. It adds no table, no migration and no job.

Vocabulary is the glossary's (`CONTEXT.md`): **watch provider**, **offer**,
**streamable**, **purchasable**, **provider family**.

---

## 1. Measurements this design rests on

All measured 2026-12-10 on a local copy of production, synced through
2026-10-24.

| | |
|---|---|
| Watch providers | 768 |
| Offer rows | 1,948,309 across 139 countries |
| Shows with a US offer | 35,634 of 237,801 mirrored |
| Tracked shows with a US offer | 614 of 641 |
| Of those, streamable | 591 |
| Of those, purchasable only | 23 |
| US providers with a streaming offer | 284 (108 on tracked shows) |
| Streaming providers per tracked show, before families | median 2, 90th percentile 6, maximum 23 |

- No offer row has a null `link`. No provider has a null `logo_path`.
- On tracked shows the four most common US providers are all purchase stores
  (Amazon Video 288 shows, Apple TV Store 273, Fandango At Home 258, Google Play
  Movies 255). Netflix is fifth at 213.
- Upstream lists tiers and resold copies as separate providers. "Netflix" and
  "Netflix Standard with Ads" appear together on about 210 tracked shows, and
  "HBO Max" and "HBO Max Amazon Channel" on about 80.

## 2. Decisions

Each was put to Tom on 2026-12-10. The rejected alternative is stated because
it is the part nobody can reconstruct later.

1. **Only streaming offers are listed.** Subscription (`flatrate`), free
   (`free`) and ad-supported (`ads`). Buy and rent are not listed, because the
   same four stores would appear on nearly every show. *Rejected:* all five
   kinds in groups.
2. **A purchasable-only show still gets an answer.** The section shows one
   line that links to TMDB's watch page. *Rejected:* hiding the section, which
   says nothing about a show that is in fact available.
3. **The app answers for the United States.** The route takes `country` and
   defaults to `US`; the SPA does not send it. Airdates are already corrected
   to a US Eastern viewer, and `app.user` has no region. *Rejected:* reading
   the region from `navigator.language` (often `en-US` outside the US, so wrong
   silently) and a per-user setting (a migration, a route and a settings screen
   for a question no current user has asked).
4. **The section is its own block on the show page**, between "Your rating"
   and the friend activity strip. *Rejected:* a row inside the header, and a
   tab beside Seasons and Cast.
5. **One flat list.** Each provider appears once, with no kind shown.
   *Rejected:* rows labelled Stream / Free / With ads.
6. **Provider families are collapsed, by a list of ids in code** (§4).
   *Rejected:* showing every provider verbatim (the duplicates in §1); a name
   rule that strips suffixes (upstream spells families inconsistently: "AcornTV
   Amazon Channel", "Acorn TV Apple TV channel"); and a `parent_id` column
   (every correction becomes a migration or a hand-run `UPDATE` in production).
7. **The page never names a provider the show is not listed on.** A family
   shows its first *listed* member, so a show found only on "Discovery+ Amazon
   Channel" says exactly that. About 120 shows are in that position.
   *Rejected:* always showing the family's lead member.
   **Reversed 2026-12-13:** the page names the *service*, whichever member
   of its family, or store copy of it, the show is listed on, so a show found
   only on "Discovery+ Amazon Channel" reads "Discovery+". A viewer needs to
   know which service carries the show, not which stores resell it as an
   add-on. The entry keeps the listed member's id and logo. A provider in no
   family loses a trailing store suffix (" Amazon Channel", " Apple TV
   channel", " Roku Premium Channel"), and two entries that end up with one
   name are one entry. See `catalog/watch_providers.py`.
8. **The family list covers every US streaming provider**, not only those on
   tracked shows.
9. **Attribution is a sentence plus the JustWatch logo**, bundled in the app,
   every time the section renders (§6).
10. **Freshness is handled before display, by a separate ticket** (§8).

This departs from ADR-0011, which adopted TMDB's genre vocabulary verbatim
rather than maintain a mapping over it. The difference is what a stale mapping
costs. A missing genre mapping loses a filter value; a missing family entry
shows one extra row beside its sibling, which is today's behaviour. The list
is a read-time constant and deleting it restores the verbatim list, so no ADR
is recorded.

## 3. The route

`GET /shows/{show_id}/watch-providers`

On the browse router, so it is user-gated and inherits `Cache-Control:
private, max-age=300`. It carries no per-user field and must not set
`_SHOW_EP_CACHE`.

**Query parameter**

- `country` — two upper-case letters (`^[A-Z]{2}$`), default `US`. Any other
  shape is a 422. A well-formed code with no offers is not an error.

**Response — `ShowWatchProvidersOut`** (inherits `ApiSchema`)

| Field | Type | Meaning |
|---|---|---|
| `country` | `str` | The country answered for. |
| `link` | `str \| None` | TMDB's watch page for this show and country. `None` when the show has no offer of any kind there. |
| `providers` | `list[WatchProviderOut]` | The streaming providers to display, after §4, in display order. |
| `purchasable` | `bool` | Whether the show has a buy or rent offer in this country. |

**`WatchProviderOut`** (inherits `ApiSchema`)

| Field | Type | Meaning |
|---|---|---|
| `id` | `int` | `catalog.watch_provider.id`. |
| `name` | `str` | Upstream's name, verbatim. |
| `image_medium` | `str \| None` | The logo as a full URL, composed by `catalog/images.py`. |

**Status codes**

- `404 show not found` when no `catalog.show` row has that id, through
  `browse_queries.show_exists`, on `/cast`'s reasoning: an empty answer cannot
  stand in for a missing show once empty is ordinary.
- `200` otherwise, including for a show with no offers
  (`{"country": "US", "link": null, "providers": [], "purchasable": false}`)
  and for a tombstoned show, which stays functional for the people tracking it.

**Order of `providers`:** ascending by the lowest `display_priority` among the
provider's streaming offer rows for that show and country, nulls last, then by
`lower(name)`, then by `id`.

**Query:** one `SELECT` over `catalog.show_watch_provider` joined to
`catalog.watch_provider`, filtered on `(show_id, country_code)`, which the
primary key leads on. It returns every offer row of the country, all five
kinds. The split into streaming and purchase, the de-duplication and §4 happen
in Python: the worst case is a few dozen rows.

## 4. Provider families

A new module, `src/tvbf/catalog/watch_providers.py`, owns three things.

- `STREAMING_KINDS = ("flatrate", "free", "ads")` and
  `PURCHASE_KINDS = ("buy", "rent")`. Together they are the five values
  `ck_show_watch_provider_offer_type` allows.
- `FAMILIES: tuple[tuple[int, ...], ...]` — each inner tuple is one family as
  **TMDB provider ids** (`catalog.watch_provider.tmdb_id`), in preference
  order. TMDB ids are used because the surrogate differs between databases.
- `collapse(tmdb_ids)` — given the TMDB ids of a show's streaming providers,
  returns the ones to display: every id that is in no family, plus, for each
  family with at least one member present, its **first present** member.

The rule was first "never replace a variant with its parent" (decision 7). Since
2026-12-13 each family carries the service's name, and every member displays
under it; the first present member still supplies the entry's id and logo.

**Preference order inside a family**

1. The service under its bare name (Netflix, HBO Max).
2. Its own plan tiers, cheapest first, since the cheapest tier that carries
   the show is the useful one to name (Paramount Plus Essential before
   Premium).
3. Copies resold through another store, in the order Amazon, Apple TV, Roku.

**What is not a family.** Different services that share a brand stay
separate: "Amazon Prime Video Free with Ads" (free, no subscription) is not
Prime Video; a network's own app (AMC, Discovery, History, PBS) is not its
streaming service (AMC+, Discovery+, HISTORY Vault, the PBS add-on channels);
the four YouTube providers are four products; the two providers both named
"WeTV" (509 and 623) are unrelated. When membership is unclear, the provider
is left out. An unlisted provider displays under its own name.

**The initial list** (TMDB provider ids, from the 284 US streaming providers
in §1):

| Family | Ids, in preference order |
|---|---|
| Acorn TV | 87, 196, 2034 |
| ALLBLK | 251, 2064, 2036 |
| Amazon Prime Video | 9, 2100 |
| AMC+ | 526, 528, 1854, 635 |
| Apple TV | 350, 2243 |
| BET+ | 343, 2040 |
| BritBox | 151, 197, 1852 |
| BroadwayHD | 554, 2326 |
| Cinemax | 289, 2061 |
| Cineverse | 1957, 2704 |
| Crunchyroll | 283, 1968 |
| Curiosity Stream | 190, 603, 2060 |
| Dekkoo | 444, 2371 |
| Discovery+ | 520, 584 |
| FOX One | 2545, 2554 |
| Hallmark+ | 290, 2058 |
| HBO Max | 1899, 1825 |
| Here TV | 417, 2406 |
| HIDIVE | 430, 2390 |
| HISTORY Vault | 2073, 2057 |
| Kocowa | 464, 2413 |
| Lifetime Movie Club | 2089, 2055 |
| MGM+ | 34, 583, 636 |
| MHz Choice | 427, 291 |
| Midnight Pulp | 1960, 2367 |
| MUBI | 11, 201 |
| MyOutdoorTV | 264, 2423 |
| Netflix | 8, 1796, 175 |
| Paramount+ | 531, 2616, 2303, 1770, 582, 1853, 633 |
| Peacock | 386, 387, 2553 |
| Plex | 538, 2077 |
| RetroCrush | 446, 295 |
| Revry | 473, 2435 |
| ScreenPix | 2069, 2050 |
| Shout! Factory | 439, 600 |
| Shudder | 99, 204, 2049 |
| Starz | 43, 1794, 1855, 634 |
| Sundance Now | 143, 205, 2048 |
| Tastemade | 2068, 2047 |
| UP Faith & Family | 2066, 2045 |

Each family carries a comment naming it, since the ids alone are unreadable.
Paramount+ is the case the "first present member" rule exists for: the bare
"Paramount Plus" (531) is on 4 shows, while its tiers and channels are on
500 to 760 each, so a rule keyed on the lead member would collapse nothing.

Later additions are ordinary pull requests. No job or report maintains the
list.

## 5. Logo URLs

`src/tvbf/catalog/images.py` gains a `LOGO` kind, added to `KINDS`, and
`WatchProviderOut.image_medium` is `medium_url(logo_path, LOGO)`.

- `available`: TMDB's `/configuration` `logo_sizes`. **Asserted, not
  measured:** the list is believed to be `w45`, `w92`, `w154`, `w185`, `w300`,
  `w500`, `original`. Confirm it before merging, because TMDB answers an
  unknown size with a placeholder image and a 200. Read `logo_sizes` from
  `TMDBClient.get_configuration()` where a TMDB proxy answers, or fetch one
  stored logo at each size from the image CDN and compare the returned widths.
- `medium`: `w92`. The section draws a logo at 40 CSS pixels, so 92 covers a
  2x display.

## 6. The section

A new component, `frontend/src/components/WhereToWatch.tsx`, rendered by
`ShowDetailPage` between the "Your rating" section and
`<ShowFriendActivityStrip>`. Its data comes from a new hook,
`useShowWatchProviders(id)` in `src/api/shows.ts`, query key
`["show-watch-providers", id]`. The response type is an alias in
`src/api/types.ts` over the generated schema.

**What it renders**

| `providers` | `purchasable` | Rendered |
|---|---|---|
| non-empty | either | Heading, the provider list, the TMDB link, the attribution. |
| empty | `true` | Heading, the line "Available to buy or rent." with the TMDB link, the attribution. |
| empty | `false` | Nothing. |

It also renders nothing while the request is pending and when it fails, on
`SimilarShows`'s rule: a heading must not appear and then disappear.

- **Heading:** an `h2`, "Where to watch", styled as "Your rating" is.
- **Provider list:** a wrapping list. Each item is the logo (40px, rounded,
  `alt=""`) with the provider's name beside it as text. A provider with no
  logo shows its name alone. Items are not links.
- **TMDB link:** "All options on TMDB", to `link`, opening in a new tab with
  `rel="noopener noreferrer"`. TMDB provides no deep links to providers and
  asks that apps link to its watch page. When `link` is null the link is
  omitted.
- **Attribution:** the text "Streaming data by" followed by the JustWatch
  logo, which links to `https://www.justwatch.com` in a new tab and has the
  accessible name "JustWatch". It is part of the component, not of the page,
  so the section cannot render without it.

**The logo asset** is `frontend/public/justwatch-logo.svg`, beside
`tmdb-logo.svg`, bundled and never hot-linked. TMDB hosts JustWatch's SVGs
under `themoviedb.org/assets/`. JustWatch prefers its gold mark; black or
white is acceptable against the background.

## 7. The compliance rule

Provider data is "powered by our partnership with JustWatch". TMDB's endpoint
documentation says: *"In order to use this data you must attribute the source
of the data as **JustWatch**. If we find any usage not complying with these
terms we will revoke access to the API."*

TMDB staff, asked whether a sitewide footer suffices: *"For this data, we
expect a reference or logo on **each media item**, just like we do here on
TMDb."* And asked whether it applies to provider icons without deep links:
*"Yes, you still need to. If you're using the data, then you need to attribute
them (and us)."*

Three consequences bind this ticket and every later one in the project.

- The footer's TMDB attribution (NEU-1049) does not cover this data. The
  JustWatch credit is per item and in addition to TMDB's.
- The purchasable-only line uses the same data, so it carries the credit too.
- Any new surface that shows a provider needs its own credit beside it. That
  is why browse and search cards are out of scope: twelve cards would need
  twelve credits.

The stated penalty is revoked API access, and TMDB is the whole catalog.

## 8. Freshness, and why this ticket is blocked

A show's offers are rewritten only when a fetch of that show carries the
`watch/providers` namespace, which today means the nightly delta re-fetching
it because `/tv/changes` reported it. Whether a change in JustWatch's
availability makes TMDB report a show as changed is **asserted, not
measured**.

The window is measured. Of the 614 tracked shows with US offers, 235 had been
re-synced in the last 7 days, 429 in the last 30, and 107 not for 60 days or
more. Across all 35,634 shows with US offers, 21,896 had not been re-synced for
60 days.

Tom's decision is that a refresh job for **tracked shows** runs nightly before
anything is displayed, as its own ticket (NEU-2963), which blocks this one. This spec
assumes nothing about that job beyond its effect: tracked shows' offers are at
most a day old. A show nobody tracks displays offers as of its last sync, with
the TMDB link as the live answer.

## 9. Out of scope

- A per-user region, and any use of `country` by the SPA.
- A "my services" selection, a browse filter by provider, and provider marks
  on cards, in Watch Next or in Upcoming.
- Listing buy and rent stores.
- The refresh job (§8), and any refresh of untracked shows.
- Showing when offers were last refreshed.

## 10. Acceptance criteria

Backend

- [ ] `GET /shows/{id}/watch-providers` for a seeded show with US `flatrate`,
  `free` and `ads` offers returns each provider once, in §3's order, each with
  a name and a full logo URL. An integration test in
  `tests/integration/routers/` asserts it.
- [ ] A provider that holds two streaming kinds on one show appears once.
- [ ] A show with `buy` and `rent` offers only returns `providers: []` and
  `purchasable: true`, with a non-null `link`.
- [ ] A show with no offers in the country returns `link: null`,
  `providers: []` and `purchasable: false`, with status 200.
- [ ] `?country=GB` returns that country's offers. `?country=usa` is a 422.
- [ ] An unknown show id is a 404.
- [ ] The response carries `Cache-Control: private, max-age=300`.
- [ ] A show listed on Netflix (8) and Netflix Standard with Ads (1796)
  returns Netflix alone. A show listed only on 1796 returns 1796 under its own
  name.
- [ ] A show listed on Paramount Plus Essential (2616) and Paramount+ Amazon
  Channel (582), and not on 531, returns 2616 alone.
- [ ] A unit test in `tests/unit/catalog/` asserts that no TMDB id appears in
  two families or twice in one.
- [ ] `images.KINDS` includes the logo kind, and a unit test rejects a size it
  does not list. The size list is confirmed against TMDB as §5 describes, and
  the module's comment says how.
- [ ] The two new models inherit `ApiSchema`, and `openapi.json` and
  `frontend/src/api/schema.d.ts` are regenerated with `task fe:generate`. CI's
  `api-types` job passes.

Frontend

- [ ] On a show with streaming providers, the show page has a "Where to watch"
  section between "Your rating" and the friend activity strip, listing each
  provider's logo and name.
- [ ] The section contains "Streaming data by" and a JustWatch logo served
  from the app's own origin, linking to justwatch.com.
- [ ] The section contains "All options on TMDB", linking to the response's
  `link`.
- [ ] On a purchasable-only show the section shows "Available to buy or rent."
  with the TMDB link and the JustWatch credit, and no provider list.
- [ ] On a show with neither, and while the request is pending or failed, the
  page has no "Where to watch" heading and no JustWatch logo.
- [ ] `WhereToWatch.test.tsx` asserts the credit in both rendered states and
  its absence in the empty one. `ShowDetailPage.test.tsx` asserts the
  section's position.

Docs

- [ ] `.claude/docs/architecture-endpoints.md` and the endpoint list, module
  map and cache paragraph of `.claude/CLAUDE.md` name the route and
  `catalog/watch_providers.py`. `.claude/docs/frontend.md`'s module map names
  the component.

## 11. Files

| File | Change |
|---|---|
| `src/tvbf/catalog/watch_providers.py` | New: the kind tuples, `FAMILIES`, `collapse`. |
| `src/tvbf/catalog/images.py` | `LOGO` kind. |
| `src/tvbf/catalog/browse_queries.py` | `list_show_offers(session, show_id, country)`. |
| `src/tvbf/catalog/schemas.py` | `WatchProviderOut`, `ShowWatchProvidersOut`, and their builder. |
| `src/tvbf/routers/browse.py` | The route. |
| `openapi.json`, `frontend/src/api/schema.d.ts` | Regenerated. |
| `frontend/src/api/shows.ts`, `frontend/src/api/types.ts` | The hook and the type aliases. |
| `frontend/src/components/WhereToWatch.tsx` | New, with its test. |
| `frontend/src/pages/ShowDetailPage.tsx` | Renders the section. |
| `frontend/public/justwatch-logo.svg` | New asset. |
| `frontend/src/test/msw/handlers.ts` | A handler for the route. |

## References

- `docs/specs/tvbf-tmdb-migration-project-spec.md`, "Watch providers carry a
  separate attribution requirement".
- `docs/specs/NEU-1031-tmdb-coverage-audit.md`, the `watch/providers` row.
- `docs/adr/0010-the-backend-composes-tmdb-image-urls.md`,
  `docs/adr/0011-the-tmdb-genre-vocabulary-is-adopted-verbatim.md`.
