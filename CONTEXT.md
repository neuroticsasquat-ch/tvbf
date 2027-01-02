# TV Binge Friend

A web app for tracking TV watching with a social layer, built on a local mirror of an upstream TV catalog. This glossary fixes the vocabulary used across the backend, the frontend (`frontend/`), specs, plans and tickets.

**The upstream source is changing.** TMDB replaces TV Maze as the catalog source (ADR-0007), and the mirror moves from the `tvmaze` schema to a source-neutral `catalog` schema. Entries below marked _(transitional)_ describe vocabulary that is TV Maze-specific and retires with it.

## Language

### The catalog

**Catalog mirror**:
Our local copy of the upstream catalog. Authoritative for reads; never written to by users. Deliberately not named for its source — that has changed once already.
_Avoid_: cache, snapshot

**Surrogate id**:
The internal, generated primary key of a catalog row (`catalog.show.id`, `catalog.episode.id`). Everything user-facing and everything in `app` references this, never the upstream key (ADR-0008). The upstream id lives alongside as a unique natural key.
_Avoid_: internal id, local id, pk

**Locally-authored row**:
A catalog row with no upstream counterpart — `tmdb_id IS NULL`. The sanctioned way to hold a show or episode a user tracks that upstream does not list. Permanent, not a migration artifact; ingest never deletes or overwrites one.
_Avoid_: orphan, manual entry, stub

**Ingest axis**:
An independently-fetched region of the catalog mirror, with its own upstream full-list feed, watermark, initial ingest and daily delta. _(transitional: the TV Maze split into show and person axes does not survive — TMDB returns credits on the show request.)_

**Pass**:
A one-time run over an entire ingest axis to populate or repair a region of the mirror. Measured in hours of rate-limited request budget, and treated as unrepeatable in practice.
_Avoid_: migration, sync, job

**Watermark**:
A per-row timestamp recording that a particular kind of data has been fetched for that row, making a pass resumable after a crash. Distinct from the run cursor a daily delta advances.

**Daily delta**:
The recurring job that re-fetches only the entities upstream reports as changed since the last run.
_Avoid_: sync, refresh

**Phantom record**:
A mirrored row for an entity upstream has deleted. Revealed by the fetch that names its parent — a phantom season by its show's payload no longer listing it, a phantom show by its absence from `/updates/shows` — never by anything about the row itself.

What happens next differs by grain, deliberately: **phantom seasons are deleted** (ADR-0004), **phantom shows are tombstoned** (ADR-0005). Deleting a season is recoverable — the next show fetch re-creates it with the same upstream id — and no user data references one. Deleting a show is not: `app.user_show_watch` and `app.user_show_rating` cascade from it, and nothing upstream knows a user was tracking it.
_Avoid_: orphan, stale row

**Tombstone**:
Marking a mirrored row as gone upstream instead of removing it — `show.deleted_upstream_at`. A tombstoned show is hidden from discovery (browse, search) but stays fully functional for users already tracking it, and is resurrected if it reappears upstream. Not a synonym for phantom: a phantom is the situation, a tombstone is one of the two responses to it.
_Avoid_: soft delete, archived, disabled

**Spine** / **Sidecar**:
The spine is `catalog.show`, `catalog.season` and `catalog.episode` — the three tables holding catalog *content*, sole-sourced from TMDB (ADR-0012). A sidecar is a table in the `catalog` schema holding derived facts *about* spine rows rather than content of its own: `air_date_offset`, `airdate_show_state`, `rate_budget`, `ingest_run`. The line is load-bearing rather than tidy: a value derived from a non-TMDB source may live in a sidecar and may never touch the spine, which is what lets the airdate correction exist without reopening what NEU-1146 closed.
_Avoid_: main tables, metadata tables

**Oracle**:
A read-only third-party source consulted to answer one narrow question, and never mirrored. TV Maze is the airdate oracle: we ask it about a show's episode dates, keep one integer per `(show, season)` plus one cached show id per show, and store nothing else it returns. An oracle is not an upstream — no feed, no watermark, no delta, no pass, no rows in the spine — but it does share the rate budget, keyed by source like any other.
_Avoid_: source, upstream, provider, second catalog

**Airdate offset**:
How many days a season's mirrored airdates are shifted from TMDB's, so `air_date` means the date a US Eastern viewer saw. One integer per `(show, season)`, established against the oracle by a nightly pass that refuses whenever the evidence is not unanimous — a refusal being the absence of a verdict, not a verdict of zero. `tmdb_air_date` holds the uncorrected upstream value and is NULL wherever no correction was applied.
_Avoid_: timezone fix, date correction, airdate patch

**Work list** / **Due**:
A pass's work list is the set of rows it *may* act on — for the airdate pass, every show a user tracks or that holds a future-dated episode. Being in the work list is not being **due**: a show is due on a given night only if something could have changed for it (never reconciled, TMDB touched it since, it is still airing) or its sweep turn has come. Scope answers "is this show ours to correct", due answers "is tonight the night", and keeping them separate is what stops the run's cost tracking the catalog or the user base.
_Avoid_: queue, backlog, batch

**Sweep**:
The periodic re-check of rows nothing has flagged as changed — the backstop that catches drift on the *oracle's* side, which no watermark of ours can see. Amortised rather than periodic-in-bulk: each show belongs to a fixed bucket by id and one bucket comes due per night, so every row is swept on cadence and no night ever spikes. A sweep is what preserves a pass's self-healing property once that pass stops re-deriving everything nightly.
_Avoid_: full scan, refresh cycle, reindex

### Images

**Image host**:
`images.tvbingefriend.com`: the `tvbf-images` Worker, which answers every image URL the API composes from an R2 bucket, and fetches from TMDB, stores and returns any image the bucket lacks. Since *tvbf: Self-Hosted Images* (ADR-0017) a visitor's browser loads no image from `image.tmdb.org`.
_Avoid_: CDN, image proxy (the TMDB proxy forwards the API only), image cache (it is the only copy we serve, not a layer in front of one)

**Stored image**:
One file in the image host's bucket, keyed `{size}/{file}` exactly as TMDB names it, stored unchanged. Every stored image expires: the image job renews the ones the catalog still names at 120 days, and the bucket deletes any it has not renewed at 150. The bucket is the only record of what is stored; there is no table.
_Avoid_: cached image, mirrored image, copy

**Prefilled size**:
A size the image job stores ahead of time for every catalog row with an image: posters at w342 and w185, episode stills at w300, headshots at w185, provider logos at w92. Every other size the host serves (the large `image_original` sizes) is stored only when someone asks for it, and is left to expire.
_Avoid_: medium size (that is the API field `image_medium`, which is one of these per kind, not all of them)

**Image coverage**:
The share of the files the image job wants (every prefilled size of every image the catalog names, tombstoned shows left out) that are stored. The job fails a run below its floor once the first fill is done; a file older than the age limit fails it whatever the coverage.
_Avoid_: hit rate (that is the host's, per request)

**Image job**:
`python -m tvbf.jobs.images_refresh`, the daily scheduled job that keeps the image host's bucket filled: it lists the bucket, compares it with what the catalog names, and stores what is missing at the prefilled sizes until its run budget (60 minutes of downloading) is spent. Until the first fill is done every run ends with the budget exhausted, which is the job working; the first fill takes about five weeks.
_Avoid_: image sync, image backfill (there is no separate fill: the daily job is the only writer)

### People and credits

**Person**:
A real human in the catalog — actor, director, producer. Reached only through credits: upstream returns a person inline on every cast, crew and guest credit, so there is no person fetch of its own (ADR-0003).

A person carries a surrogate id like any other catalog row, but is the one whose id is **not carried over from TV Maze** — user data references no person, so there was nothing to line up and credits are re-ingested wholesale. `/people/{id}` URLs therefore change at cutover.
_Avoid_: actor, talent, contributor

**Character**:
A fictional or self-portrayed role, **scoped to one show** and identified by `(show_id, name)`. A character is not owned by one person: two people can be credited as the same character, and one person can play many.

The scope narrowed from global when the source changed (ADR-0007). TMDB models character as free text on a credit, so we intern per show — the same pattern as crew role. Measured cost in prod: of 1,509,298 characters, 2,621 were played by more than one person (all preserved by per-show interning) and exactly **one** spanned more than one show.
_Avoid_: role, part

**Credit**:
The umbrella term for a link between a person and something they worked on. Never used bare where the kind matters — say cast credit, crew credit, guest credit or episode crew credit.

**Cast credit**:
A person portraying a character on a show. Person-as-character. Comes in two grains: a **regular credit** across a show and a **guest credit** in one episode. Upstream's show-level list carries both without saying which is which — a guest's show-level entry is the same appearances counted, not a second credit — so the grain is derived (see *Regular credit*), never read off the row.
_Avoid_: role, appearance, starring

**Crew credit**:
A person performing a named function on a show, such as Executive Producer or Editor. Person-in-function. Like a cast credit it comes in two grains, a **series crew credit** and an **episode crew credit**, and upstream's show-level list mixes them the same way.

**Crew role**:
The named function someone performs, as a **department and a job together** — Directing/Director, Writing/Writer, Sound/Original Music Composer. Upstream sends both as free text; we intern the pair into a local lookup. One lookup covers show crew and episode crew alike.

The scope widened with the source (ADR-0007). TV Maze had two disjoint vocabularies and therefore two lookups — 233 production-function names on the show side against director, writer, story and teleplay on the episode side. TMDB emits the same department/job pair at both grains, and measured, **every episode-level pair also appears at show level**, so a second lookup would hold a copy of the first. The `tvmaze` mirror keeps its two tables until cutover.
_Avoid_: crew type, job title, episode crew role, guest crew type

**Guest credit**:
A person portraying a character in a single episode rather than across a show. Arrives on the season payload alongside the episode crew credits for the same episodes — which under TMDB is the show request itself, so both cost no request of their own (NEU-1040). Someone who was a regular in one season and a guest in another holds both kinds on the same show; neither cancels the other.
_Avoid_: guest star, one-off

**Regular credit**:
A person portraying a character as one of a **season's** regular cast — upstream's own list for that season, ingested per season (NEU-1512). Upstream credits a regular on every episode of the season whether or not they appear, so a regular credit says "on this season", never "in this episode"; that is why an episode page lists guests and links to the season for its regulars. At show grain a regular is anyone with a regular credit on any of the show's seasons, and everyone else in upstream's show-level list is a guest — a set difference, not an inference. "Regular" qualifies the credit here; a *regular episode* is an unrelated term meaning a non-special one (see *Last aired*).
_Avoid_: main cast, series regular, lead, starring

**Series crew credit**:
A crew credit held at show level rather than assembled from episodes: Executive Producer, Creator, Composer. Unlike a regular credit it is **derived**, because upstream's season-level crew list is not worth a third grain: a job is series crew when its show-level episode count exceeds the person's episode crew credits in it. A director of forty episodes holds forty episode crew credits and **no** series crew credit; upstream's show-level row for them is a sum, and the show page's Crew tab lists only series crew.
_Avoid_: show crew, regular crew, staff

**Season cast**:
What a season page lists as its cast: the season's regular cast in billing order, then its guest stars — everyone with a guest credit on one of the season's episodes, counted by appearances within the season. Someone on both lists for one season is upstream inconsistency and is shown as a regular only. An episode page has no cast of its own beyond its guest credits; it points at the season cast.
_Avoid_: full cast, complete cast, episode cast

**Episode crew credit**:
A person performing a named function on a single episode. Distinct from a crew credit by **grain, not by vocabulary** — the same crew role can be held at either, and one lookup serves both. TV Maze called this "guest crew" for symmetry with guest cast, but an episode's director is not a guest.
_Avoid_: guest crew, episode guest crew

**Billing order**:
The order upstream returns a show's cast in, and — per season — a season's regular cast in. Preserved rather than re-sorted. A property of cast only — **crew has no order at all** under TMDB, at any grain.

It stopped being the proxy for how much someone appears when the source changed (ADR-0007): TMDB gives a credit its own **episode count**, which is the real measure and the one credits are sorted by. Billing order still says who is top-billed, which an episode count does not.
_Avoid_: cast order, importance, prominence

**Credit order**:
The sequence upstream lists a single episode's guest cast in. Preserved rather than re-sorted. Distinct from billing order: it is the episode's own credit sequence, and it says nothing meaningful when compared across episodes.
_Avoid_: billing order, sort order

**Filmography**:
The complete itemized set of a person's credits — regular, guest, series crew and episode crew — as presented on their page along two axes, cast and crew, one entry per show, newest credited date first.
_Avoid_: credits list, appearances

**Credit group**:
All of one person's credits along one axis — cast or crew — on a single show, presented as one filmography entry — "*Severance* · 12 episodes" with the directed episodes beneath, or "*Breaking Bad* · 62 episodes" with the regular seasons and a later guest episode beneath. A presentation concept only: the API returns credits individually and grouping happens client-side. Grouping merges **grains** (a regular credit and guest credits on the same show share one entry, since NEU-1512) but never **axes**: a person who both acted in and directed a show has a cast entry and a crew entry for it.
_Avoid_: credit cluster, merged credit

### Shows and episodes

**Show**:
A television program, identified by a TV Maze show id. The root of the show axis.

**AKA**:
An alternate title for a show, usually a foreign-market name. Semantically *a name of the show*, which is why title search matches against it.
_Avoid_: alias, alternate name

**Special**:
An episode in **season 0** — a Christmas episode, a retrospective, a DVD extra. It carries a real episode number like any other; season 0 is what marks it.

Specials are **excluded from completion math, aired counts and Watch Next**, which is upstream's own convention: a show's episode and season counts exclude season 0. A user is not held short of "finished" by a DVD extra.

The definition changed with the source (ADR-0007). TV Maze marked a special with a *null episode number* inside its real season and returned it outside the episode embed, so it needed its own fetch; TMDB parks specials in season 0 and returns them in that season's payload like anything else.
_Avoid_: extra, bonus episode

**Last aired**:
The air date of a show's most recent **regular** episode on or before today — specials excluded, future-dated episodes excluded, and `NULL` for a show with no dated regular episode. One definition everywhere it is sorted or shown: browse and search's "Last Aired" sort, My Shows' recent-activity order, Watch Next and Watched. "Today" is whichever day the reading surface is working in: a viewer's own device date on the My Shows surfaces, the server's UTC date on the catalog-wide ones. A show moves in this order without any row changing, because episodes cross into "aired" as days pass.
_Avoid_: last air date (TMDB's own frozen field on the show, which counts specials and goes stale between deltas), latest episode

**Unwatched count**:
How many of a show's aired **regular** episodes one user has not watched — specials and future episodes excluded, so it is the gap left in the progress bar. Zero for a show that is caught up, finished, or has aired nothing yet. It belongs to a user and a show together: on a friend's library it is the friend's.
_Avoid_: backlog, remaining episodes (reads as including episodes yet to air), episodes behind

**Short query**:
A title search none of whose tokens has three or more characters once folded — `v`, `24`, `er`, `24 h`. Too short to be looked up as a substring, so it matches the **start** of a title or AKA instead (`er` finds *ER*, `24 h` finds *24 H*). A query with at least one longer token is an ordinary substring search, and its short tokens narrow it.
_Avoid_: stopword, minimum length

**Popularity**:
TMDB's interest score for one show or one person, mirrored as a property of that row. A number about one entity, not a list: it is what search ranks shows and people by when the viewer has not chosen another order, and what breaks ties when two titles resolve equally. It says how much attention the show or person gets world-wide, nothing about the viewer or their connections — the reserved word "popular" belongs to the friend-scoped list, and **trending** is TMDB's separate weekly ranking, which is demonstrably not this score in order. A show's score is refreshed nightly; a person's only when a show crediting them is re-mirrored, so person scores are of mixed vintage.
_Avoid_: popular, most popular (reserved for the friend-scoped list), trending (a different TMDB list), relevance (this sort is not query-aware)

**Watch provider**:
A service a show can be watched on — Netflix, Hulu, Tubi — as upstream names it. The data is JustWatch's, relayed by TMDB, and every place it is displayed must credit JustWatch beside it. Unrelated to a **network**, which is who first aired the show.
_Avoid_: streaming service, channel, network, platform

**Offer**:
One way to watch one show in one country: a watch provider and a kind. The kinds are subscription, free, ad-supported, buy and rent. A show is **streamable** in a country when it has a subscription, free or ad-supported offer there, and **purchasable** when it has a buy or rent offer. Offers are per country, and the app answers for the United States. The offers of a show in anyone's My Shows are refreshed every night; any other show's offers are as old as the last time the catalog re-read that show.
_Avoid_: availability, listing

**Provider family**:
The watch providers that are one service under several upstream names — its plan tiers and the copies resold through another store (Netflix and Netflix Standard with Ads; HBO Max and HBO Max Amazon Channel). A family is ours, not upstream's: upstream lists each member as a separate provider. A show page names one member per family, the first the show is listed on, and never a member the show is not listed on.
_Avoid_: parent provider, alias, duplicate

### The app

**My Shows**:
The set of shows a user has explicitly added to track.
_Avoid_: watchlist, favorites, following

**Watch Next**:
The computed next unwatched episode for each show in a user's My Shows.

**Watch date**:
The date one user's watch of one episode carries. For an episode marked on its own it is the moment of the mark. For an episode marked by a **bulk mark**, or brought in by an import, nobody recorded when it was seen, so its air date stands in. A show's **last watched** is its newest watch date and its **first watched** its oldest. A watch date says when the episode was seen, as best we know. When the user acted is an **activity**.
_Avoid_: mark date, watched at (the storage term), date watched

**Bulk mark**:
Marking a whole season or a whole show watched in one action. It covers the episodes that have aired and are not yet marked, and leaves the ones already marked as they are. Each episode it marks takes its air date as its **watch date**, so catching up on old seasons does not make a show look recently watched. It is one **activity**, dated when the user acted.
_Avoid_: batch (a recommendations term), mass mark, mark all

**Connection**:
A link between two users, in one of three states: pending, accepted, or blocked. Friend-scoped features read only accepted connections.
_Avoid_: friend, follow, relationship, requested (the state is `pending`)

**Invite code**:
A single-use code that may optionally be supplied at signup. Never expires; consumed on use. An admin creates one; the invitee supplies it — an invited signup gets three things an open signup does not: pre-verification (skipping the email gate), an auto-connection to the inviter, and a consumed invite row. Since NEU-1165 supplying one is optional — `INVITE_REQUIRED` can re-close registration without a deploy.

**Verified user**:
A user whose `email_verified_at` is not NULL. The column is **monotone** — nothing ever clears it, and an email change re-stamps it on confirm rather than revoking it — so verification is earned once and cannot be lost mid-flight. Since NEU-1161 it is also the price of social access (below).
_Avoid_: confirmed, activated, validated

**Outreach** / **consumption**:
The two halves of the social layer, and the line the verification gate is drawn on (NEU-1152, NEU-1161). **Outreach** is reaching a user who has not consented — sending a connection request, being discoverable in `/users/search` — and requires a verified email. **Consumption** is reading what an accepted connection already agreed to share — a friend's library, friend engagement on a show — and requires only the connection. Defensive acts (blocking) and withdrawal (declining, cancelling, disconnecting) are neither, and are never gated: an unverified user must always be able to protect themselves and to say yes to someone who asked.
_Avoid_: social actions (it collapses the distinction the gate rests on)

**Activity**:
One user action on one target, as the friend-scoped surfaces see it: adding a show to My Shows, marking an episode, a season or a whole show watched, or rating a show or an episode. An activity is a single record per (user, kind, target) — a bulk mark is one activity, not one per episode — and undoing the action removes it rather than adding a second. Every friend-scoped aggregate (the feed, popular with friends) reads activities, never the underlying watch or rating rows, because activities are the layer the sharing switches apply to.
_Avoid_: event (the storage term), watch (one of six kinds)

**Sharing switches**:
The two controls a user has over what connections see of their activity: a global switch that hides all of it, and a per-show switch that hides activity on one show. Both apply to every friend-scoped aggregate. They do not apply to a friend's library or to the names on a show page's engagement strip.
_Avoid_: privacy settings (broader), opt-out

**Trending**:
The world-wide list — TMDB's weekly ranking, snapshotted daily and served unchanged. A claim about the world, not about the viewer or their connections; the same for every user.
_Avoid_: popular (that word is reserved for the friend-scoped list below), hot

**Popular with friends**:
The shows the viewer's accepted connections have had activity on recently, ranked by how many distinct connections were active on each, and per-viewer by construction. It is the social counterpart of trending: trending says what the world is watching, popular with friends says what your people are. It honours the sharing switches and counts nothing of the viewer's own.
_Avoid_: trending with friends (trending is TMDB's), friends trending, friend activity (that is the feed)

### Recommendations

**Recommendation set**:
One generated batch of suggestions for one user, written whole by a single run of the weekly pass. A set is **superseded, never mutated**: a new run inserts a new set and its rows, and the previous set simply stops being the newest. Reads take the newest set whose `status` is `succeeded`, so a run that fails or resolves nothing leaves last week's suggestions standing rather than blanking the surface.

A set is also the per-user run record — it carries the timing, the token counts, the compiled payload and the raw response, which is why the pass has no run table of its own. Its `status` distinguishes four outcomes that look identical from outside: `succeeded`, `failed`, `no_matches` (ran, resolved nothing) and `insufficient_history` (too little to generate from). Only the first is ever read.
_Avoid_: cache, prediction, batch

**Taste signal**:
A show's **LIKED / NOT LIKED / INTERESTED** classification for one user. Derived from that user's rating, completion and My Shows membership, **in that order** — a rating overrides behaviour, completion overrides membership, and the middle of the star range deliberately overrides nothing.

It is a label, not a magnitude: there is no ranking layer downstream that a number could feed, and the three values are what the model is told. INTERESTED exists because My Shows is a watchlist as much as a library, so membership alone cannot mean "liked".
_Avoid_: score, weight

**Taste payload**:
The compiled JSON describing one user's watch behaviour, sent to the model as its entire input. **Columnar** — one header naming the fields, then rows grouped by taste signal — so the label and the field names are paid for once rather than once per show. One object doing **three jobs**: it is the model's input, it is the input to the regeneration hash, and it is the exclusion list. Most of its rows name a show the user already has a record for; its `exclude` group does not have to, because a **dismissal** can name a show the user has never seen.

Being the model's *entire* input is what makes the regeneration gate provably rather than approximately correct: identical bytes mean identical output. The exclusion job is the loosest of the three — the payload caps its INTERESTED rows, so it is what the prompt is told rather than the guarantee, and a post-resolution filter is what actually enforces the rule.
_Avoid_: prompt, profile, feature vector

**Never-recommend set**:
Every show one user must never be recommended: the four project-spec §8 sources they have a record for — My Shows membership, a show rating, any episode watch, any episode rating — plus every show they have **dismissed**.

Defined **once**, in `recommendations/exclusion.py`, and enforced at both ends: the weekly pass bans them in the payload it sends and filters them out of what comes back, and `GET /me/recommendations` suppresses them at read time as a live join. Two expressions of one sentence, one in Python and one in SQL, is exactly the drift that module exists to prevent — so a sixth source goes there and nowhere else, and a client never re-implements the rule.
_Avoid_: blocklist, exclusion list

**Dismissal**:
A user removing one show from their recommendations. An *exclusion*, deliberately **not** a taste signal: it never reaches `taste_for_user`, never lands in `not_liked`, and the model is never told the user disliked anything — `not_liked` is something the model generalises from, while a dismissal is a statement about one row. Dismiss three prestige dramas you have already seen elsewhere and a taste-signal implementation teaches the model to stop recommending prestige drama.

The show need not have been recommended: one found by search is dismissible, which is why this is the one source of the never-recommend set that is not a record of having seen anything. Permanent and, today, not reversible.
_Avoid_: not interested, negative rating, thumbs down

**Resolution**:
Turning a model-authored `title` + `release_year` into a `catalog.show` surrogate id. Entirely local — fold-exact on the show name within ±1 year, then the same against its AKAs, then drop — so no upstream call is involved at any point (ADR-0002), and no fuzzy threshold either.

A resolution failure is an outcome, not a defect: an unresolved title is either a hallucination or a genuine catalog gap, and both are logged rather than mapped onto whatever scored closest. An *ambiguity*, though, resolves to the more popular row rather than to nothing — the reverse of NEU-1043, deliberately, because there a wrong pick silently misattached real watch history and here it shows a less-likely card.

That contrast is why this is **not** called matching: in this codebase matching means NEU-1043's `match_method`, a different problem with the opposite cost asymmetry.
_Avoid_: matching, lookup

**Batch**:
One set of one-user requests handed to the model provider to answer within its window, at the batch price. It is the **provider's** object: it has an id and a status of its own, and the provider holds its taste payloads and answers until they are deleted. At one provider they sit in files beside the batch; at another they are part of the batch itself. A batch belongs to the provider it was sent to, whichever provider is in use when it is collected.

A batch is not a **recommendation set** (what one user ends up with), not a run of the weekly pass, and not a **work list**. One user per request is the rule inside it, exactly as in a synchronous call: a batch changes when and at what price the model answers, never what it is asked.
_Avoid_: job, bulk run, group call

**Cohort**:
The users one submit sends to the model: everyone the regeneration gate and the generation floor let through that week. A user who is unchanged, or below the floor, is not in it. A cohort travels as one **batch**, one request per user.

A cohort is **finished** when every one of its requests is settled: answered by the batch, or dealt with by a **rescue**. It is not the pass's **work list**, which is every user: the cohort is the part of it that is **due** and above the floor.
_Avoid_: batch (the provider's object), run, group

**Unrecorded batch**:
A **batch** that exists at the model provider and that we hold no record of: its create went through and the answer never reached us, or the submit that made it died before recording it. It is found by listing what the provider holds, never from our own records, and it is cancelled and deleted, not collected: nobody knows which **cohort** it was.
_Avoid_: orphan, lost batch, stray batch

**Rescue**:
The one real-time call made for a request its **batch** did not settle: a request the batch ended without answering, or an answer that could not be believed. A rescue asks afresh, with the user's taste payload as it is that day, and it is the last call that request gets: the batch request was the first, and two is the ceiling.

A rescue is not a second batch and not a queue. A rescue that fails leaves the user for next week's **cohort**, exactly as a failed call in the weekly pass does.
_Avoid_: retry queue, fallback, second pass

### Notifications

**Catalog event**:
A recorded transition on a tracked show, observed by the daily delta comparing the row it is about to overwrite with the payload it just fetched: a season premiere date set, a premiere date moved, a show's status flipping to ended or cancelled, or a show **revived** — its status leaving ended or cancelled again. Append-only, kept in a `catalog` sidecar, and recorded **only for shows someone tracks** (ADR-0014). A new episode row appearing is deliberately not one.
_Avoid_: change, diff, notification (an event is the fact; a notification is what may be sent about it)

**Airs-today set**:
The episodes of a user's My Shows whose corrected air date is today, excluding specials and episodes already watched. Derived from the schedule each morning, not from any catalog event — so a whole season appearing at once, or a catch-up run, never produces one alert per row — and delivered as **one notification per show**, every episode of that show airing today folded into it, so a season dump is one push rather than one per episode.
_Avoid_: new-episode event, release

**Notification**:
One push about one show for one user, of exactly one kind — *airs today*, *premiere set*, *premiere moved*, *ended* or *revived*. Never a digest across shows: when a **delivery task** has a per-user daily cap set (none does by default), the overflow folds into a single summary for that task rather than merging kinds.
_Avoid_: alert, message, ping

**Delivery task**:
One of the two daily passes that turn what is due into notifications: the *airs-today task*, which reads the schedule, and the *events task*, which reads catalog events. Each has its own run, its own deadman and its own optional per-user daily cap; neither waits on or caps the other.
_Avoid_: the push job (there are two), delivery run (a run is one execution of a task)

**Notification key**:
What makes a notification the same notification on a re-run: its kind plus the show and the day, season or event it is about — for *airs today*, the show and the air date, never the episode, so a show's whole drop is one key. The delivery log is unique on the key and the subscription, which is what lets a crashed or repeated delivery run be safe.
_Avoid_: dedupe id, tag (the Web Push tag *carries* the key; it is not the key)

**Push subscription**:
One browser install's address for receiving pushes — endpoint plus its two keys — belonging to one user. A user has many; a device may rotate its endpoint without warning. Retired the moment the push service answers gone, or after repeated failures; never tied to a session.
_Avoid_: device, registration, token

**Delivery**:
One attempt to send one notification to one subscription, recorded before the send and stamped with the outcome. The unit of idempotency, the audit trail, and the evidence a stale subscription is retired on.
_Avoid_: send, message

**Freshness window**:
The age past which a catalog event is skipped rather than delivered, and the check that the fact it records is still current. The guard that stops a multi-week catch-up delta from replaying weeks of transitions as tonight's news.
_Avoid_: backfill guard, throttle

**Mute**:
A per-show, per-user switch on a My Shows entry: the show stays tracked, appears in Watch Next and Upcoming, and never produces a notification of any kind. Distinct from the per-kind preferences, which apply across every show.
_Avoid_: unfollow, snooze, silence

**Revived**:
A tracked show whose status leaves ended or cancelled — a renewal, an un-cancellation, a network pickup. A catalog event of its own, and **not** a resurrection: resurrection is a tombstoned row reappearing upstream, which says nothing about whether the show is making more episodes.
_Avoid_: resurrected, renewed (TMDB's vocabulary has no such status; the event is the transition), un-cancelled

### Scheduled jobs

**Scheduled job**:
One of the six commands that run on a clock: the catalog delta, the airdate reconcile, the trending snapshot, the two delivery tasks and the weekly recommendations job. Each is `python -m tvbf.jobs.<module>`, and its exit code is its result. A Prefect deployment starts it (ADR-0016); before its cutover a Coolify scheduled task did. Since NEU-2564 the weekly job's command is the batch submit, not the synchronous pass, and collect is started by the **batch wait**, not by a clock of its own.
_Avoid_: cron, task (a *delivery task* is a kind of job; a Coolify task is what used to start one), pipeline

**Deadman**:
A job's Uptime Kuma push monitor. The job pings it up on success and down on failure, and it fires on silence, which is the one case nothing else can see: the job never ran. One per job, never shared. Prefect does not replace it.
_Avoid_: healthcheck (that is the variable's name, not the thing), heartbeat (Prefect's word for a flow run's own beat)

**Worker**:
The `tvbf-worker` resource: a Prefect process worker on work pool `tvbf-jobs`, built from the API's image. It starts every scheduled job. It serves no HTTP and runs no migrations.
_Avoid_: jobs container, scheduler (the scheduler is the shared server)

**Deployments table**:
`orchestration/flows/deployments.py`: one row per scheduled job, holding its command, cron, timeout, deadman variable and the flows it runs after. The one place in the repository a schedule is written.
_Avoid_: schedule config, crontab

**Wait**:
What a flow does before its command when its row names flows it runs after: it holds while a run of any of them is pending, running or late, for at most 45 minutes, and then runs whatever happened upstream. It sees only runs Prefect started.
_Avoid_: dependency, chain (nothing starts anything else), lock, batch wait (a different thing, below)

**Batch wait**:
The runs that watch a **batch** between its submit and its collect. Each run asks the app whether collect has work on a batch; if it has, the run starts collect, and if work is still left afterwards it schedules the next run at the time the app names. Nothing runs while no batch is outstanding. The weekly submit's end starts the first run, and the **daily look** is behind it.

A batch wait is not the **wait**: that one holds a job's command for the jobs it runs after, and starts nothing. A batch wait holds no lock and no worker process between its runs.
_Avoid_: the wait (unqualified, it means the other one), poller, watcher, loop

**Daily look**:
The one run of the **batch wait** the scheduler starts each day, whatever is outstanding. It restarts a batch wait that stopped and picks up a batch submitted by hand. With nothing outstanding it ends at once.
_Avoid_: daily poll, sweep, heartbeat

**Missed run**:
A run the scheduler created that starts more than 30 minutes after its scheduled time. It does nothing and pings nothing, so the job's deadman fires. A run started by hand is never missed. The **batch wait** is exempt, its **daily look** included: a late poll is still wanted.
_Avoid_: late run (a late run is one still waiting to be picked up), skipped run

**Deploy gate**:
The worker resource's pre-deployment command. It refuses a deploy while a job is in flight: a live run row of any kind, or the weekly pass's advisory lock held.
_Avoid_: deploy lock, deploy check

**Schema check**:
What a job does before any work: it compares the database's migration revision with the one its image carries, and refuses to run when they differ.
_Avoid_: migration check, version check (the *version guard* is the worker refusing a Prefect server older than itself)

**Cutover**:
Moving a job from Coolify to Prefect: its Coolify task is disabled, its row goes active, and after one green run Prefect started the Coolify task is deleted.
_Avoid_: migration (a migration is a schema change here)

### Brand

**Mark**:
The amber television drawing — set, feet, antennae, navy screen reading "TVBF" — on its own, with no background.
_Avoid_: logo, icon, glyph

**Tile**:
The mark centred on a rounded navy square. The favicon and the PWA icons are tiles; the header is not.
_Avoid_: app icon, badge

**Wordmark**:
The words "TV BingeFriend" in the brand font, "TV" in brand amber and "TV" and "Binge" in the heavier weight.
_Avoid_: title, site name, logotype

**Lockup**:
The mark and the wordmark drawn together, in one of a fixed set of sizes. The header and the login hero each show one.
_Avoid_: logo, banner, header brand

**Share image**:
The one picture a link preview of the site shows: the mark over the wordmark over the tagline, on the page's background. Every link to the site shows the same one.
_Avoid_: OG image, social card, preview image, banner

**Tagline**:
The two-sentence pitch drawn on the share image: "Track your shows. See what your friends are bingeing." It is not the longer sentence on the login page, which is also what a link preview shows as its description.
_Avoid_: slogan, strapline, description

**Brand amber**:
The one accent colour the brand owns, used by the mark and by the wordmark's "TV" and nowhere else.
_Avoid_: primary, accent, orange, gold

**Short name**:
"TVBF" — the app's name where "TV BingeFriend" will not fit, chiefly the home-screen label (the manifest's `short_name` and iOS's `apple-mobile-web-app-title`). The product has two names, the full one and this; there is no third.
_Avoid_: BingeFriend
