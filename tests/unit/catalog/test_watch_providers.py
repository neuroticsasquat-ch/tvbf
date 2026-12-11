"""The family list and `collapse` (NEU-1061, spec §4)."""

from collections import Counter

from tvbf.catalog.watch_providers import FAMILIES, PURCHASE_KINDS, STREAMING_KINDS, collapse


def test_no_tmdb_id_is_in_two_families_or_twice_in_one():
    counts = Counter(tmdb_id for family in FAMILIES for tmdb_id in family)
    assert [tmdb_id for tmdb_id, n in counts.items() if n > 1] == []


def test_every_family_has_at_least_two_members():
    assert all(len(family) >= 2 for family in FAMILIES)


def test_the_two_groups_are_the_five_kinds_the_check_constraint_allows():
    assert sorted(STREAMING_KINDS + PURCHASE_KINDS) == ["ads", "buy", "flatrate", "free", "rent"]


def test_a_family_shows_its_lead_member_when_the_show_is_listed_on_it():
    assert collapse([8, 1796]) == {8}


def test_a_family_shows_a_variant_alone_under_its_own_id():
    assert collapse([1796]) == {1796}


def test_a_family_shows_its_first_present_member_not_its_lead():
    """Paramount+: the bare 531 is absent, so the cheapest tier present wins over
    the Amazon channel."""
    assert collapse([582, 2616]) == {2616}


def test_providers_in_no_family_pass_through():
    assert collapse([8, 1796, 99999, 2]) == {8, 99999, 2}


def test_nothing_in_nothing_out():
    assert collapse([]) == set()
