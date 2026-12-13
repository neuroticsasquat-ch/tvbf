"""The family list and the names the page shows (NEU-1061, spec §4)."""

from collections import Counter

import pytest

from tvbf.catalog.watch_providers import (
    FAMILIES,
    PURCHASE_KINDS,
    STREAMING_KINDS,
    display_name,
    preference,
    service_name,
)


def test_no_tmdb_id_is_in_two_families_or_twice_in_one():
    counts = Counter(tmdb_id for family in FAMILIES for tmdb_id in family.tmdb_ids)
    assert [tmdb_id for tmdb_id, n in counts.items() if n > 1] == []


def test_every_family_has_at_least_two_members():
    assert all(len(family.tmdb_ids) >= 2 for family in FAMILIES)


def test_no_two_families_share_a_name():
    counts = Counter(family.name.casefold() for family in FAMILIES)
    assert [name for name, n in counts.items() if n > 1] == []


def test_the_two_groups_are_the_five_kinds_the_check_constraint_allows():
    assert sorted(STREAMING_KINDS + PURCHASE_KINDS) == ["ads", "buy", "flatrate", "free", "rent"]


@pytest.mark.parametrize(
    ("tmdb_id", "name", "shown"),
    [
        (8, "Netflix", "Netflix"),
        (1796, "Netflix Standard with Ads", "Netflix"),
        (613, "Amazon Prime Video Free with Ads", "Amazon Prime Video"),
        (199, "Fandor Amazon Channel", "Fandor"),
        (1746, "Hallmark TV Amazon Channel", "Hallmark+"),
        (1866, "ViX Premium Amazon Channel", "ViX"),
        (582, "Paramount+ Amazon Channel", "Paramount+"),
    ],
)
def test_a_family_member_shows_its_familys_name(tmdb_id, name, shown):
    assert display_name(tmdb_id, name) == shown


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Gaia Amazon Channel", "Gaia"),
        ("BBC Select Apple Tv channel", "BBC Select"),
        ("Outside TV Features Amzon Channel", "Outside TV Features"),
        ("Here TV  Amazon Channel", "Here TV"),
        ("Some Service Roku Premium Channel", "Some Service"),
        ("VIX ", "VIX"),
        # Services whose own names end in a store's words are left alone.
        ("The Roku Channel", "The Roku Channel"),
        ("Apple TV", "Apple TV"),
        ("Plex Channel", "Plex Channel"),
    ],
)
def test_a_provider_in_no_family_shows_its_name_without_a_store_suffix(name, shown):
    assert service_name(name) == shown
    assert display_name(99999, name) == shown


def test_a_provider_with_no_tmdb_id_is_named_by_the_suffix_rule():
    assert display_name(None, "Gaia Amazon Channel") == "Gaia"


def test_a_family_prefers_its_members_in_order():
    assert preference(8, "Netflix") < preference(1796, "Netflix Standard with Ads")


def test_outside_a_family_the_bare_service_is_preferred_over_a_copy():
    assert preference(99998, "PBS Kids") < preference(99999, "PBS Kids Amazon Channel")
