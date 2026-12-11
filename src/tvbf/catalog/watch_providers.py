"""Which of a show's watch providers the show page names (NEU-1061).

The read half of `catalog.show_watch_provider`, which the ingest and the delta
have filled since NEU-1033 and the nightly refresh keeps current for tracked
shows (NEU-2963). Three things live here, all read-time constants:

* **The two offer groups.** Only streaming offers are listed — subscription,
  free and ad-supported. Buy and rent are not, because the same four purchase
  stores would sit on nearly every show; they only decide whether the show is
  *purchasable*. Together the groups are the five values
  `ck_show_watch_provider_offer_type` allows.
* **Provider families.** TMDB lists plan tiers and copies resold through
  another store as separate providers ("Netflix" and "Netflix Standard with
  Ads" sit together on ~210 tracked shows). A family is a list of **TMDB
  provider ids** in preference order — the surrogate differs between
  databases, the TMDB id does not. A name rule was rejected because upstream
  spells families inconsistently ("AcornTV Amazon Channel", "Acorn TV Apple TV
  channel"), and a `parent_id` column because every correction would become a
  migration.
* **`collapse`**, which keeps, per family, its **first member the show is
  listed on** — never the family's lead member regardless. The page must not
  name a provider the show is not on (spec decision 7); Paramount+ is the case
  that rule exists for, since the bare "Paramount Plus" (531) is on 4 shows and
  its tiers and channels on hundreds.

Preference order inside a family: the service under its bare name; then its
own plan tiers, cheapest first; then resold copies, Amazon before Apple TV
before Roku. Different services sharing a brand are *not* a family (Prime Video
Free with Ads, a network's own app beside its streaming service, the four
YouTube products, the two unrelated "WeTV"s); when membership is unclear the
provider is left out, and an unlisted provider displays under its own name.

This departs from ADR-0011's adopt-verbatim rule deliberately and without an
ADR: a missing entry here costs one extra row beside its sibling, which is the
verbatim behaviour, and deleting `FAMILIES` restores it. Later additions are
ordinary pull requests. Spec: `docs/specs/NEU-1061-where-to-watch-on-the-show-page.md`.

**Displaying any of this obliges a per-item JustWatch credit** — see
`catalog.models.WatchProvider`. The SPA's `WhereToWatch` component carries it.
"""

from collections.abc import Iterable

STREAMING_KINDS: tuple[str, ...] = ("flatrate", "free", "ads")
PURCHASE_KINDS: tuple[str, ...] = ("buy", "rent")

# The initial list covers every US streaming provider (284, measured
# 2026-12-10), not only those on tracked shows.
FAMILIES: tuple[tuple[int, ...], ...] = (
    (87, 196, 2034),  # Acorn TV
    (251, 2064, 2036),  # ALLBLK
    (9, 2100),  # Amazon Prime Video
    (526, 528, 1854, 635),  # AMC+
    (350, 2243),  # Apple TV
    (343, 2040),  # BET+
    (151, 197, 1852),  # BritBox
    (554, 2326),  # BroadwayHD
    (289, 2061),  # Cinemax
    (1957, 2704),  # Cineverse
    (283, 1968),  # Crunchyroll
    (190, 603, 2060),  # Curiosity Stream
    (444, 2371),  # Dekkoo
    (520, 584),  # Discovery+
    (2545, 2554),  # FOX One
    (290, 2058),  # Hallmark+
    (1899, 1825),  # HBO Max
    (417, 2406),  # Here TV
    (430, 2390),  # HIDIVE
    (2073, 2057),  # HISTORY Vault
    (464, 2413),  # Kocowa
    (2089, 2055),  # Lifetime Movie Club
    (34, 583, 636),  # MGM+
    (427, 291),  # MHz Choice
    (1960, 2367),  # Midnight Pulp
    (11, 201),  # MUBI
    (264, 2423),  # MyOutdoorTV
    (8, 1796, 175),  # Netflix
    (531, 2616, 2303, 1770, 582, 1853, 633),  # Paramount+
    (386, 387, 2553),  # Peacock
    (538, 2077),  # Plex
    (446, 295),  # RetroCrush
    (473, 2435),  # Revry
    (2069, 2050),  # ScreenPix
    (439, 600),  # Shout! Factory
    (99, 204, 2049),  # Shudder
    (43, 1794, 1855, 634),  # Starz
    (143, 205, 2048),  # Sundance Now
    (2068, 2047),  # Tastemade
    (2066, 2045),  # UP Faith & Family
)


def collapse(tmdb_ids: Iterable[int]) -> set[int]:
    """The TMDB ids to display out of a show's streaming providers.

    Every id in no family, plus, for each family with at least one member
    present, its first present member. A set, because order is the caller's:
    display order comes from upstream's `display_priority`, not from here.
    """
    present = set(tmdb_ids)
    hidden: set[int] = set()
    for family in FAMILIES:
        listed = [tmdb_id for tmdb_id in family if tmdb_id in present]
        hidden.update(listed[1:])
    return present - hidden
