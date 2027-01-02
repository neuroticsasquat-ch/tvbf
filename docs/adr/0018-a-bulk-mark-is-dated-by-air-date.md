# A bulk mark is dated by air date, not by the click

**Status:** accepted (2027-01-02). Built by NEU-3491.
**Context:** the spec (`docs/specs/NEU-3491-date-bulk-marks-by-air-date.md`);
[ADR-0015](./0015-friend-scoped-aggregates-read-the-activity-ledger.md), which already says a
watch date does not record when the user acted; `scripts/import_next_episode/apply.sql`, whose
`airdate` mode made the same choice for an import.

Marking a whole season or show watched stamped every episode with the moment of the click. A
show's last watched is its newest watch date, so catching up on old seasons put the show at the
top of every Last Watched sort and on its card as watched today. Measured in production on
2027-01-02: 20,193 of 23,757 watch rows came from 975 bulk marks, 952 of those marks were made
more than 30 days after their newest episode aired, and 400 of 649 (user, show) pairs took their
last watched from one.

**Decision.** An episode marked by a bulk mark takes noon UTC of its air date as its watch date,
and never a time later than the mark itself. A bulk mark covers aired episodes only, at both
grains. A single-episode mark is still dated at the moment of the mark. Past bulk marks are
re-dated by the same rule, once, and the Next Episode import's rows move from midnight to noon
UTC so that one convention covers every air-date watch date.

Considered and turned down:

- **No date** (a nullable `watched_at`). Honest about what is unknown, but a show marked only in
  bulk would have no last watched at all: it would drop to the bottom of every Last Watched
  sort, and the sorts, the card, the export and the recommendations rule would each need a
  rule for a missing date.
- **The click, plus a flag** saying the row came from a bulk mark. It keeps the moment of the
  click, which the activity ledger already records, and it needs one rule per reader for
  whether a flagged row counts.
- **Fixing it in the sorts.** The sorts cannot tell a bulk row from a single mark without the
  flag above.
- **Midnight UTC**, as the import wrote. A card shows a watch date in the viewer's local time,
  so midnight UTC reads as the day before the air date across the Americas.

## Consequences

- A watch date at exactly 12:00:00 UTC is an air date standing in. No column says so. Nothing
  reads the distinction today.
- A show the user really did binge this week and marked in bulk reads as watched when it
  aired. It moves up when they next mark an episode on its own.
- Every reader of watch dates follows the stored date with no rule of its own: the Last Watched
  and First Watched sorts, the card, the export, and the recommendations 180-day abandoned
  rule. A show bulk-marked under half, whose newest marked episode aired 180 or more days ago,
  reads as abandoned at once.
- The moment a bulk mark was clicked lives only in the activity ledger (`watched_season`,
  `watched_show`), and only while that activity is not collapsed or cancelled. The re-date
  overwrote it on the watch rows. The way back is the `pg_dump` of `app.user_episode_watch`
  taken before the re-date.
- A stored watch date does not follow a later correction to the episode's air date.
- ADR-0015's first reason still holds, and its wording is now history: a bulk mark no longer
  stamps every episode with one instant, and a watch date still does not say when the user
  acted.
