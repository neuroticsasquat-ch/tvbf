"""Integration tests for `GET /shows/{id}/watch-providers` (NEU-1061).

The read half of `catalog.show_watch_provider`: streaming offers only, each
service once under its own name (`catalog/watch_providers.py`), in upstream's
display order — and `purchasable` for the buy and rent offers the list leaves
out. Spec: `docs/specs/NEU-1061-where-to-watch-on-the-show-page.md`.
"""

import pytest

from tests.fixtures.browse.seed import seed
from tvbf.catalog import models as m

# Surrogates deliberately unlike the TMDB ids, so the response is proved to
# carry `catalog.watch_provider.id` and the families to key on `tmdb_id`.
_SURROGATE_OFFSET = 5000

_PROVIDERS = {
    8: "Netflix",
    1796: "Netflix Standard with Ads",
    15: "Hulu",
    73: "Tubi TV",
    10: "Amazon Video",
    2: "Apple TV Store",
    531: "Paramount Plus",
    2616: "Paramount Plus Essential",
    582: "Paramount+ Amazon Channel",
    39: "Now TV",
    90001: "Zed Streaming",
    90002: "alpha stream",
    25: "Fandor",
    199: "Fandor Amazon Channel",
    90003: "Gaia Amazon Channel",
    90004: "PBS Kids",
    90005: "PBS Kids Amazon Channel",
}

_US_LINK = "https://www.themoviedb.org/tv/1/watch?locale=US"
_GB_LINK = "https://www.themoviedb.org/tv/1/watch?locale=GB"


def _pid(tmdb_id: int) -> int:
    return _SURROGATE_OFFSET + tmdb_id


def _logo(tmdb_id: int) -> str:
    return f"/logo{tmdb_id}.png"


@pytest.fixture
async def client(authed_client, session):
    """Authed ASGI client with the browse seed and these offers loaded.

    * Show 1, US: Netflix and its ads tier, Hulu on two streaming kinds, a free
      provider, two unprioritised providers, and a purchase store; plus one GB
      offer.
    * Show 2, US: two Paramount+ variants, not the bare 531.
    * Show 3, US: buy and rent only.
    * Show 4: no offers at all.
    * Show 5, US: Netflix's ads tier alone.
    * Show 6, US: Fandor and its Amazon channel, a channel-only service with
      no family, and a service beside an unlisted copy of itself.
    * Show 7, US: Fandor's Amazon channel alone.
    """
    await seed(session)
    session.add_all([m.Country(iso_3166_1="US"), m.Country(iso_3166_1="GB")])
    session.add_all(
        m.WatchProvider(
            id=_pid(tmdb_id),
            tmdb_id=tmdb_id,
            name=name,
            logo_path=_logo(tmdb_id),
            display_priority=None,
        )
        for tmdb_id, name in _PROVIDERS.items()
    )
    await session.flush()

    def offer(show_id, tmdb_id, kind, priority, country="US"):
        link = _GB_LINK if country == "GB" else _US_LINK
        return m.ShowWatchProvider(
            show_id=show_id,
            country_code=country,
            offer_type=kind,
            provider_id=_pid(tmdb_id),
            display_priority=priority,
            link=link,
        )

    session.add_all(
        [
            offer(1, 8, "flatrate", 4),
            offer(1, 1796, "ads", 1),
            offer(1, 15, "flatrate", 2),
            offer(1, 15, "ads", 7),
            offer(1, 73, "free", 9),
            offer(1, 90001, "ads", None),
            offer(1, 90002, "flatrate", None),
            offer(1, 10, "buy", 0),
            offer(1, 39, "flatrate", 1, country="GB"),
            offer(2, 2616, "flatrate", 3),
            offer(2, 582, "flatrate", 1),
            offer(3, 10, "buy", 1),
            offer(3, 2, "rent", 2),
            offer(5, 1796, "ads", 1),
            offer(6, 199, "flatrate", 1),
            offer(6, 25, "flatrate", 5),
            offer(6, 90003, "flatrate", 2),
            offer(6, 90005, "flatrate", 3),
            offer(6, 90004, "free", 4),
            offer(7, 199, "flatrate", 1),
        ]
    )
    await session.commit()
    yield authed_client


async def test_lists_streaming_providers_once_each_in_display_order(client):
    r = await client.get("/shows/1/watch-providers")
    assert r.status_code == 200
    body = r.json()
    assert body["country"] == "US"
    assert body["link"] == _US_LINK
    assert body["purchasable"] is True
    # Netflix's ads tier collapses into Netflix, which takes the tier's lower
    # priority; Hulu holds two streaming kinds and appears once, at its lower
    # priority; the two unprioritised providers come last, by case-folded
    # name; the purchase store is absent.
    assert [p["name"] for p in body["providers"]] == [
        "Netflix",
        "Hulu",
        "Tubi TV",
        "alpha stream",
        "Zed Streaming",
    ]
    assert [p["id"] for p in body["providers"]] == [
        _pid(8),
        _pid(15),
        _pid(73),
        _pid(90002),
        _pid(90001),
    ]


async def test_each_provider_carries_a_full_logo_url(client):
    r = await client.get("/shows/1/watch-providers")
    netflix = next(p for p in r.json()["providers"] if p["name"] == "Netflix")
    assert netflix["image_medium"].startswith("https://")
    assert netflix["image_medium"].endswith(f"/w92{_logo(8)}")


async def test_a_family_variant_alone_is_listed_under_the_services_name(client):
    r = await client.get("/shows/5/watch-providers")
    providers = r.json()["providers"]
    assert [p["name"] for p in providers] == ["Netflix"]
    assert [p["id"] for p in providers] == [_pid(1796)]


async def test_a_family_entry_is_its_first_present_members_under_the_services_name(client):
    """Paramount+: the bare 531 is absent; the Essential tier outranks the
    Amazon channel in the family, so its id and logo are used, under the name
    "Paramount+"."""
    r = await client.get("/shows/2/watch-providers")
    providers = r.json()["providers"]
    assert [p["name"] for p in providers] == ["Paramount+"]
    assert [p["id"] for p in providers] == [_pid(2616)]
    assert providers[0]["image_medium"].endswith(f"/w92{_logo(2616)}")


async def test_a_store_copy_is_named_by_its_service_and_never_listed_beside_it(client):
    """Fandor takes its channel's lower priority; Gaia loses its store suffix;
    PBS Kids and its unlisted Amazon channel are one entry, the bare one's."""
    r = await client.get("/shows/6/watch-providers")
    providers = r.json()["providers"]
    assert [p["name"] for p in providers] == ["Fandor", "Gaia", "PBS Kids"]
    assert [p["id"] for p in providers] == [_pid(25), _pid(90003), _pid(90004)]


async def test_a_store_copy_alone_is_named_by_its_service(client):
    r = await client.get("/shows/7/watch-providers")
    assert [(p["name"], p["id"]) for p in r.json()["providers"]] == [("Fandor", _pid(199))]


async def test_a_purchasable_only_show_lists_no_providers(client):
    r = await client.get("/shows/3/watch-providers")
    assert r.status_code == 200
    assert r.json() == {
        "country": "US",
        "link": _US_LINK,
        "providers": [],
        "purchasable": True,
    }


async def test_a_show_with_no_offers_is_an_empty_200(client):
    r = await client.get("/shows/4/watch-providers")
    assert r.status_code == 200
    assert r.json() == {"country": "US", "link": None, "providers": [], "purchasable": False}


async def test_another_country_answers_for_that_country(client):
    r = await client.get("/shows/1/watch-providers", params={"country": "GB"})
    assert r.status_code == 200
    body = r.json()
    assert body["country"] == "GB"
    assert body["link"] == _GB_LINK
    assert body["purchasable"] is False
    assert [p["name"] for p in body["providers"]] == ["Now TV"]


@pytest.mark.parametrize("country", ["usa", "us", "U1", ""])
async def test_a_malformed_country_is_a_422(client, country):
    r = await client.get("/shows/1/watch-providers", params={"country": country})
    assert r.status_code == 422


async def test_an_unknown_show_is_a_404(client):
    r = await client.get("/shows/999999/watch-providers")
    assert r.status_code == 404
    assert r.json()["detail"] == "show not found"


async def test_it_keeps_the_browse_default_cache_header(client):
    """No per-user field, so not `_SHOW_EP_CACHE`."""
    r = await client.get("/shows/1/watch-providers")
    assert r.headers["cache-control"] == "private, max-age=300"
