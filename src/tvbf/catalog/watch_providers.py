"""Which of a show's watch providers the show page names, and under what name
(NEU-1061).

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
  Ads" sit together on ~210 tracked shows). A `Family` is a service's name and
  its **TMDB provider ids** in preference order — the surrogate differs between
  databases, the TMDB id does not. Membership is by id because upstream spells
  families inconsistently ("AcornTV Amazon Channel", "Acorn TV Apple TV
  channel"); a `parent_id` column was rejected because every correction would
  become a migration.
* **`display_name`**, which names a provider by **the service that carries the
  show**, never by the store that resells it: a family member by its family's
  name, anything else with a trailing store suffix (" Amazon Channel",
  " Apple TV channel", " Roku Premium Channel") removed. A viewer needs to know
  the service; which stores also sell it as an add-on is noise. The page shows
  one entry per name, so a family collapses to one entry, and so does a service
  listed beside an unlisted copy of itself that strips to the same name.

**The page names the service even when the show is listed only on a copy or a
tier of it** ("Fandor Amazon Channel" alone reads "Fandor"). This reverses the
spec's decision 7, which kept a copy's own name; decided 2026-12-13, because a
show on a service's Amazon channel is on that service. The entry keeps the
listed member's id and logo.

Preference order inside a family, which picks the logo and id: the service
under its bare name; then its own plan tiers, cheapest first; then resold
copies, Amazon before Apple TV before Roku. Different services sharing a brand
are *not* a family (a network's own app beside its streaming service, the four
YouTube products, the PBS channels, the two unrelated "WeTV"s); when
membership is unclear the provider is left out.

This departs from ADR-0011's adopt-verbatim rule deliberately and without an
ADR: a missing entry here costs one extra row beside its sibling, which is the
verbatim behaviour. Later additions are ordinary pull requests. Spec:
`docs/specs/NEU-1061-where-to-watch-on-the-show-page.md`.

**Displaying any of this obliges a per-item JustWatch credit** — see
`catalog.models.WatchProvider`. The SPA's `WhereToWatch` component carries it.
"""

import re
from dataclasses import dataclass

STREAMING_KINDS: tuple[str, ...] = ("flatrate", "free", "ads")
PURCHASE_KINDS: tuple[str, ...] = ("buy", "rent")


@dataclass(frozen=True)
class Family:
    """One service: the name the page shows, and its TMDB provider ids in
    preference order."""

    name: str
    tmdb_ids: tuple[int, ...]


# The list covers every US streaming provider (284, measured 2026-12-10), not
# only those on tracked shows. Fandor, FILMBOX+, ViX, Hallmark TV and Prime
# Video Free with Ads were added 2026-12-13.
FAMILIES: tuple[Family, ...] = (
    Family("Acorn TV", (87, 196, 2034)),
    Family("ALLBLK", (251, 2064, 2036)),
    Family("Amazon Prime Video", (9, 2100, 613)),
    Family("AMC+", (526, 528, 1854, 635)),
    Family("Apple TV", (350, 2243)),
    Family("BET+", (343, 2040)),
    Family("BritBox", (151, 197, 1852)),
    Family("BroadwayHD", (554, 2326)),
    Family("Cinemax", (289, 2061)),
    Family("Cineverse", (1957, 2704)),
    Family("Crunchyroll", (283, 1968)),
    Family("Curiosity Stream", (190, 603, 2060)),
    Family("Dekkoo", (444, 2371)),
    Family("Discovery+", (520, 584)),
    Family("Fandor", (25, 199)),
    Family("FILMBOX+", (701, 602)),
    Family("FOX One", (2545, 2554)),
    Family("Hallmark+", (290, 2058, 1746)),
    Family("HBO Max", (1899, 1825)),
    Family("Here TV", (417, 2406)),
    Family("HIDIVE", (430, 2390)),
    Family("HISTORY Vault", (2073, 2057)),
    Family("Kocowa", (464, 2413)),
    Family("Lifetime Movie Club", (2089, 2055)),
    Family("MGM+", (34, 583, 636)),
    Family("MHz Choice", (427, 291)),
    Family("Midnight Pulp", (1960, 2367)),
    Family("MUBI", (11, 201)),
    Family("MyOutdoorTV", (264, 2423)),
    Family("Netflix", (8, 1796, 175)),
    Family("Paramount+", (531, 2616, 2303, 1770, 582, 1853, 633)),
    Family("Peacock", (386, 387, 2553)),
    Family("Plex", (538, 2077)),
    Family("RetroCrush", (446, 295)),
    Family("Revry", (473, 2435)),
    Family("ScreenPix", (2069, 2050)),
    Family("Shout! Factory TV", (439, 600)),
    Family("Shudder", (99, 204, 2049)),
    Family("Starz", (43, 1794, 1855, 634)),
    Family("Sundance Now", (143, 205, 2048)),
    Family("Tastemade", (2068, 2047)),
    Family("UP Faith & Family", (2066, 2045)),
    Family("ViX", (457, 1866)),
)


_FAMILY_OF: dict[int, Family] = {
    tmdb_id: family for family in FAMILIES for tmdb_id in family.tmdb_ids
}

# A store reselling a service as an add-on. "Amzon" is upstream's own typo
# (2424). "The Roku Channel" is a service and is untouched: the suffix needs
# "Premium".
_STORE_SUFFIX = re.compile(
    r"\s+(?:amazon|amzon)\s+channel$|\s+apple\s+tv\s+channel$|\s+roku\s+premium\s+channel$",
    re.IGNORECASE,
)


def family_of(tmdb_id: int | None) -> Family | None:
    return None if tmdb_id is None else _FAMILY_OF.get(tmdb_id)


def service_name(name: str) -> str:
    """`name` without a trailing store suffix, its whitespace normalised."""
    tidy = " ".join(name.split())
    return _STORE_SUFFIX.sub("", tidy) or tidy


def display_name(tmdb_id: int | None, name: str) -> str:
    """The name the page shows for a provider: its family's, else its own
    without a store suffix."""
    family = family_of(tmdb_id)
    return family.name if family is not None else service_name(name)


def preference(tmdb_id: int | None, name: str) -> int:
    """Rank among providers the page shows under one name, lowest first: a
    family member by its place in the family, else the bare service before a
    copy. Picks the entry's logo and id."""
    family = family_of(tmdb_id)
    if family is not None and tmdb_id is not None:
        return family.tmdb_ids.index(tmdb_id)
    return 0 if service_name(name) == " ".join(name.split()) else 1
