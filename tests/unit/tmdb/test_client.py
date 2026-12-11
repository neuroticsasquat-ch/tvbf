import inspect
from collections.abc import Awaitable, Callable
from datetime import date, timedelta

import httpx
import pytest
import respx

from tvbf.tmdb.client import (
    APPEND_TO_RESPONSE_LIMIT,
    CHANGES_MAX_WINDOW_DAYS,
    DEFAULT_APPEND,
    TMDBClient,
    plan_append,
    season_credits_key,
    season_key,
)

BASE = "https://api.themoviedb.org/3"


def _client(
    *,
    retry_max_attempts: int = 5,
    retry_base_delay: float = 0.5,
) -> TMDBClient:
    return TMDBClient(
        base_url=BASE,
        retry_max_attempts=retry_max_attempts,
        retry_base_delay=retry_base_delay,
    )


# --- the proxy's caller header ----------------------------------------------

# One call per request method. `test_the_request_table_names_every_request_method`
# fails when the client grows a method this table lacks, so "every request" in
# the test below stays true.
_EVERY_REQUEST: dict[str, Callable[[TMDBClient], Awaitable[dict]]] = {
    "get_configuration": lambda c: c.get_configuration(),
    "get_tv_series": lambda c: c.get_tv_series(1396),
    "get_tv_season": lambda c: c.get_tv_season(1396, 1, append=("credits",)),
    "find_by_external_id": lambda c: c.find_by_external_id("tt0903747", "imdb_id"),
    "search_tv": lambda c: c.search_tv("Breaking Bad"),
    "get_tv_changes": lambda c: c.get_tv_changes(start=date(2026, 8, 1), end=date(2026, 8, 2)),
    "get_trending_tv": lambda c: c.get_trending_tv(window="week"),
    "get_tv_watch_providers": lambda c: c.get_tv_watch_providers(1396),
}


def test_the_request_table_names_every_request_method():
    public = {
        name
        for name, member in vars(TMDBClient).items()
        if inspect.iscoroutinefunction(member) and not name.startswith("_")
    }
    assert public == set(_EVERY_REQUEST)


@respx.mock
async def test_every_request_names_tvbf_as_the_caller():
    """The TMDB proxy requires `X-TMDB-Client` and answers 400 without it (NEU-2697).

    No `X-TMDB-Priority`: every tvbf call is a background job, and the proxy's
    default lane is bulk.
    """
    respx.route(host="api.themoviedb.org").mock(return_value=httpx.Response(200, json={}))
    async with _client() as c:
        for request in _EVERY_REQUEST.values():
            await request(c)

    assert len(respx.calls) == len(_EVERY_REQUEST)
    for call in respx.calls:
        assert call.request.headers["X-TMDB-Client"] == "tvbf"
        assert "X-TMDB-Priority" not in call.request.headers


@respx.mock
async def test_no_request_carries_a_credential():
    """The proxy holds the one TMDB token and adds it itself (NEU-2700).

    This app has no credential to send, so neither form TMDB accepts may leave
    it: no `Authorization` header and no `api_key` in a URL.
    """
    respx.route(host="api.themoviedb.org").mock(return_value=httpx.Response(200, json={}))
    async with _client() as c:
        for request in _EVERY_REQUEST.values():
            await request(c)

    assert len(respx.calls) == len(_EVERY_REQUEST)
    for call in respx.calls:
        assert "Authorization" not in call.request.headers
        assert "api_key" not in str(call.request.url)


def test_the_client_takes_no_credential_and_no_rate():
    """Its constructor has nowhere to put either (NEU-2700): the proxy holds the
    token and the TMDB budget, and a parameter here would be a second copy."""
    assert set(inspect.signature(TMDBClient).parameters) == {
        "base_url",
        "retry_max_attempts",
        "retry_base_delay",
        "timeout",
    }


@respx.mock
async def test_a_retried_request_still_names_the_caller():
    respx.get(f"{BASE}/tv/1396").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"id": 1396}),
        ]
    )
    async with _client() as c:
        await c.get_tv_series(1396)

    assert [call.request.headers["X-TMDB-Client"] for call in respx.calls] == ["tvbf", "tvbf"]


# --- append_to_response -----------------------------------------------------


@respx.mock
async def test_series_request_appends_the_default_namespaces():
    respx.get(f"{BASE}/tv/1396").mock(return_value=httpx.Response(200, json={"id": 1396}))
    async with _client() as c:
        await c.get_tv_series(1396)
    appended = respx.calls.last.request.url.params["append_to_response"]
    assert appended == ",".join(DEFAULT_APPEND)


@respx.mock
async def test_series_request_sends_no_append_param_for_an_empty_list():
    respx.get(f"{BASE}/tv/1396").mock(return_value=httpx.Response(200, json={"id": 1396}))
    async with _client() as c:
        await c.get_tv_series(1396, append=[])
    assert "append_to_response" not in respx.calls.last.request.url.params


@respx.mock
async def test_series_request_rejects_more_entries_than_tmdb_honours():
    """Measured: TMDB answers 21 entries with a 400 ("The maximum number of
    remote calls is 20"). Catching it here spends no token from a paced budget
    on a request that cannot succeed, and names the way out."""
    async with _client() as c:
        with pytest.raises(ValueError, match="at most 20 entries"):
            await c.get_tv_series(1396, append=[season_key(n) for n in range(1, 30)])
    assert not respx.calls  # never reached the network


@respx.mock
async def test_series_request_accepts_exactly_the_cap():
    respx.get(f"{BASE}/tv/1396").mock(return_value=httpx.Response(200, json={"id": 1396}))
    append = [season_key(n) for n in range(1, APPEND_TO_RESPONSE_LIMIT + 1)]
    async with _client() as c:
        await c.get_tv_series(1396, append=append)
    sent = respx.calls.last.request.url.params["append_to_response"].split(",")
    assert len(sent) == APPEND_TO_RESPONSE_LIMIT


@respx.mock
async def test_season_request_fetches_one_season():
    route = respx.get(f"{BASE}/tv/1396/season/3").mock(
        return_value=httpx.Response(200, json={"season_number": 3, "episodes": []})
    )
    async with _client() as c:
        season = await c.get_tv_season(1396, 3)
    assert season["season_number"] == 3
    assert "append_to_response" not in route.calls.last.request.url.params


@respx.mock
async def test_season_request_appends_what_it_is_asked_to():
    """The overflow path's half of NEU-1512: a standalone season carries its
    regular cast when asked, as the probe measured."""
    route = respx.get(f"{BASE}/tv/1396/season/3").mock(
        return_value=httpx.Response(200, json={"season_number": 3, "episodes": []})
    )
    async with _client() as c:
        await c.get_tv_season(1396, 3, append=("credits",))
    assert route.calls.last.request.url.params["append_to_response"] == "credits"


# --- /tv/changes ------------------------------------------------------------


@respx.mock
async def test_changes_request_sends_the_window_and_the_page():
    route = respx.get(f"{BASE}/tv/changes").mock(
        return_value=httpx.Response(200, json={"results": [], "page": 2, "total_pages": 2})
    )
    async with _client() as c:
        body = await c.get_tv_changes(start=date(2026, 8, 1), end=date(2026, 8, 10), page=2)

    assert body["total_pages"] == 2
    assert dict(route.calls.last.request.url.params) == {
        "start_date": "2026-08-01",
        "end_date": "2026-08-10",
        "page": "2",
    }


@respx.mock
async def test_changes_request_rejects_a_window_wider_than_tmdb_accepts():
    """TMDB rejects it anyway; catching it here spends no token from a paced
    budget on a request that cannot succeed, and names the way out."""
    async with _client() as c:
        with pytest.raises(ValueError, match="plan_windows"):
            await c.get_tv_changes(
                start=date(2026, 8, 1),
                end=date(2026, 8, 1) + timedelta(days=CHANGES_MAX_WINDOW_DAYS + 1),
            )
    assert not respx.calls


@respx.mock
async def test_changes_request_accepts_exactly_the_maximum_window():
    respx.get(f"{BASE}/tv/changes").mock(
        return_value=httpx.Response(200, json={"results": [], "page": 1, "total_pages": 1})
    )
    start = date(2026, 8, 1)
    async with _client() as c:
        body = await c.get_tv_changes(
            start=start, end=start + timedelta(days=CHANGES_MAX_WINDOW_DAYS)
        )
    assert body["total_pages"] == 1


# --- /trending/tv -----------------------------------------------------------


@respx.mock
async def test_trending_request_names_the_window_in_the_path():
    route = respx.get(f"{BASE}/trending/tv/week").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 1396}]})
    )
    async with _client() as c:
        body = await c.get_trending_tv(window="week")

    assert body["results"] == [{"id": 1396}]
    assert route.calls.last.request.url.path == "/3/trending/tv/week"


@respx.mock
async def test_trending_request_rejects_a_window_tmdb_does_not_have():
    """TMDB answers 404 anyway; catching it here spends no token from a paced
    budget on a request that cannot succeed, and names what is allowed."""
    async with _client() as c:
        with pytest.raises(ValueError, match="day or week"):
            await c.get_trending_tv(window="month")
    assert not respx.calls


# --- /tv/{id}/watch/providers ----------------------------------------------


@respx.mock
async def test_watch_providers_request_names_the_series_in_the_path():
    route = respx.get(f"{BASE}/tv/1396/watch/providers").mock(
        return_value=httpx.Response(200, json={"id": 1396, "results": {}})
    )
    async with _client() as c:
        body = await c.get_tv_watch_providers(1396)

    assert body == {"id": 1396, "results": {}}
    assert route.calls.last.request.url.path == "/3/tv/1396/watch/providers"
    assert not route.calls.last.request.url.params


# --- /find ------------------------------------------------------------------


@respx.mock
async def test_find_by_external_id_passes_the_source_through():
    route = respx.get(f"{BASE}/find/tt0903747").mock(
        return_value=httpx.Response(200, json={"tv_results": [{"id": 1396}]})
    )
    async with _client() as c:
        found = await c.find_by_external_id("tt0903747", "imdb_id")

    assert found["tv_results"] == [{"id": 1396}]
    assert route.calls.last.request.url.params["external_source"] == "imdb_id"


@respx.mock
async def test_find_by_external_id_returns_the_empty_partitions_as_they_come():
    """No result is an ordinary answer, not an error — the mapping tiers fall
    through to the next one on it."""
    respx.get(f"{BASE}/find/999").mock(
        return_value=httpx.Response(200, json={"tv_results": [], "movie_results": []})
    )
    async with _client() as c:
        found = await c.find_by_external_id("999", "tvdb_id")

    assert found["tv_results"] == []


@respx.mock
async def test_search_tv_sends_the_title_and_nothing_else():
    """No `first_air_date_year`, deliberately.

    Filtering upstream by year would both narrow past the ±1 the mapping rule
    allows and change what `total_results == 1` counts — a four-candidate title
    would come back as one and read as unambiguous.
    """
    route = respx.get(f"{BASE}/search/tv").mock(
        return_value=httpx.Response(200, json={"results": [{"id": 1396}], "total_results": 1})
    )
    async with _client() as c:
        found = await c.search_tv("Breaking Bad")

    assert found["total_results"] == 1
    assert dict(route.calls.last.request.url.params) == {"query": "Breaking Bad"}


# --- plan_append ------------------------------------------------------------


def test_plan_append_rides_every_season_when_they_fit():
    append, overflow = plan_append([1, 2, 3])
    assert append == [
        *DEFAULT_APPEND,
        "season/1",
        "season/1/credits",
        "season/2",
        "season/2/credits",
        "season/3",
        "season/3/credits",
    ]
    assert overflow == []


def test_plan_append_splits_a_show_that_exceeds_the_cap():
    """The Simpsons' 36 seasons against the decided namespaces: whatever they
    leave rides along, two entries a season, and the rest overflows."""
    room = (APPEND_TO_RESPONSE_LIMIT - len(DEFAULT_APPEND)) // 2
    append, overflow = plan_append(range(1, 37))
    assert len(append) == APPEND_TO_RESPONSE_LIMIT
    assert append[: len(DEFAULT_APPEND)] == list(DEFAULT_APPEND)
    assert append[len(DEFAULT_APPEND) :] == [
        key for n in range(1, 1 + room) for key in (season_key(n), season_credits_key(n))
    ]
    assert overflow == list(range(1 + room, 37))


def test_plan_append_never_splits_a_season_from_its_credits():
    """An odd number of free slots places one season fewer rather than a season
    without its regular cast (NEU-1512)."""
    namespaces = [f"ns{i}" for i in range(APPEND_TO_RESPONSE_LIMIT - 3)]
    append, overflow = plan_append([1, 2, 3], namespaces=namespaces)
    assert append[len(namespaces) :] == ["season/1", "season/1/credits"]
    assert overflow == [2, 3]


def test_the_decided_namespace_list_leaves_room_for_seasons():
    """Twelve namespaces against a cap of 20 (NEU-1031 §1, widened by NEU-1052).

    A thirteenth is a decision about the season budget, not a free addition —
    the twelfth already narrowed the speculative window from 0..8 to 0..7, at a
    measured 1,054 shows paying one extra `get_tv_season` each.
    """
    assert len(DEFAULT_APPEND) == 12
    assert APPEND_TO_RESPONSE_LIMIT - len(DEFAULT_APPEND) == 8


def test_recommendations_rides_the_series_request():
    """NEU-1052's delivery decision in one line: the similar-shows surface is a
    namespace on a fetch the ingest and the nightly delta already make, so after
    one backfill it never costs another request."""
    assert "recommendations" in DEFAULT_APPEND


def test_namespaces_and_seasons_draw_on_one_budget():
    """Adding a namespace costs a season — the reason this arithmetic lives next
    to the constant rather than in each caller."""
    _, baseline = plan_append(range(1, 37))
    _, one_more = plan_append(range(1, 37), namespaces=[*DEFAULT_APPEND, "one_more"])
    assert len(one_more) == len(baseline) + 1


def test_plan_append_preserves_season_zero():
    """TMDB parks specials in season 0, and `range`-shaped assumptions lose it."""
    append, _ = plan_append([0, 1, 2])
    assert "season/0" in append


def test_plan_append_rejects_a_namespace_list_that_leaves_no_room():
    with pytest.raises(ValueError, match="no room for seasons"):
        plan_append([1], namespaces=[f"ns{i}" for i in range(APPEND_TO_RESPONSE_LIMIT + 1)])


# --- retry / backoff --------------------------------------------------------


@respx.mock
async def test_retries_on_5xx_then_succeeds():
    route = respx.get(f"{BASE}/tv/42").mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(200, json={"id": 42}),
        ]
    )
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        payload = await c.get_tv_series(42)
    assert payload["id"] == 42
    assert route.call_count == 3


@respx.mock
async def test_persistent_5xx_raises_once_the_retry_budget_is_spent():
    route = respx.get(f"{BASE}/tv/42").mock(return_value=httpx.Response(502))
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        with pytest.raises(httpx.HTTPStatusError):
            await c.get_tv_series(42)
    assert route.call_count == 3


@respx.mock
async def test_429_honours_retry_after_and_does_not_spend_the_retry_budget():
    """A 429 is the proxy's budget being spent, not a failing request. Counting
    it would turn a paced pass into a failed run."""
    route = respx.get(f"{BASE}/tv/7").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(200, json={"id": 7}),
        ]
    )
    async with _client(retry_max_attempts=2, retry_base_delay=0.01) as c:
        payload = await c.get_tv_series(7)
    assert payload["id"] == 7
    assert route.call_count == 4


@respx.mock
async def test_429_without_retry_after_backs_off():
    route = respx.get(f"{BASE}/tv/7").mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json={"id": 7})]
    )
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        await c.get_tv_series(7)
    assert route.call_count == 2


@respx.mock
async def test_consecutive_429s_escalate_the_wait(monkeypatch):
    """A flat wait would press on a spent budget at a constant rate forever. The
    429 counter is what makes the backoff actually back off despite not spending
    the retry budget."""
    waits: list[float] = []

    async def _record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("tvbf.tmdb.client.asyncio.sleep", _record)
    respx.get(f"{BASE}/tv/7").mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(200, json={"id": 7}),
        ]
    )
    async with _client(retry_max_attempts=2, retry_base_delay=1.0) as c:
        await c.get_tv_series(7)
    assert waits == [1.0, 2.0, 4.0]


@respx.mock
async def test_self_computed_backoff_is_capped(monkeypatch):
    waits: list[float] = []

    async def _record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("tvbf.tmdb.client.asyncio.sleep", _record)
    respx.get(f"{BASE}/tv/7").mock(
        side_effect=[*[httpx.Response(429)] * 12, httpx.Response(200, json={"id": 7})]
    )
    async with _client(retry_max_attempts=2, retry_base_delay=1.0) as c:
        await c.get_tv_series(7)
    assert max(waits) == 60.0


@respx.mock
async def test_an_unparseable_retry_after_backs_off_instead_of_raising():
    """RFC 9110 also allows an HTTP-date. The proxy sends integer seconds, but an
    uncaught ValueError partway through a multi-hour pass is a poor way to find
    out otherwise."""
    route = respx.get(f"{BASE}/tv/7").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}),
            httpx.Response(200, json={"id": 7}),
        ]
    )
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        payload = await c.get_tv_series(7)
    assert payload["id"] == 7
    assert route.call_count == 2


@respx.mock
async def test_a_negative_retry_after_does_not_become_a_negative_sleep():
    route = respx.get(f"{BASE}/tv/7").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "-5"}),
            httpx.Response(200, json={"id": 7}),
        ]
    )
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        await c.get_tv_series(7)
    assert route.call_count == 2


@respx.mock
async def test_retries_on_network_error_then_succeeds():
    route = respx.get(f"{BASE}/tv/42").mock(
        side_effect=[httpx.ConnectError("refused"), httpx.Response(200, json={"id": 42})]
    )
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        await c.get_tv_series(42)
    assert route.call_count == 2


@respx.mock
async def test_does_not_retry_on_404():
    route = respx.get(f"{BASE}/tv/9999").mock(return_value=httpx.Response(404))
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        with pytest.raises(httpx.HTTPStatusError):
            await c.get_tv_series(9999)
    assert route.call_count == 1


@respx.mock
async def test_does_not_retry_on_401():
    """A token TMDB rejects is the proxy's config bug. Retrying it burns the
    budget and still fails."""
    route = respx.get(f"{BASE}/configuration").mock(return_value=httpx.Response(401))
    async with _client(retry_max_attempts=3, retry_base_delay=0.01) as c:
        with pytest.raises(httpx.HTTPStatusError):
            await c.get_configuration()
    assert route.call_count == 1
