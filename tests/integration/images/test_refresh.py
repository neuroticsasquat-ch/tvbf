"""The daily image job's run (NEU-3282).

Every test drives `run_images_refresh` against obstore's in-memory store and a
stub CDN: no bucket, no HTTP. They read the store and the run row afterwards,
because the ticket's criteria are about what the bucket holds and what the run
says, not what the function returns.
"""

import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import obstore
from obstore.store import MemoryStore
from sqlalchemy import select

from tvbf.catalog import models as cm
from tvbf.catalog.runs import create_run
from tvbf.db import SessionLocal
from tvbf.images import refresh, wanted
from tvbf.images.cdn import Download, DownloadFailed, RateLimited
from tvbf.images.store import ObstoreImageStore, StoredObject

_ID = 9_800_000

JPEG = Download(b"jpeg", "image/jpeg")
PNG = Download(b"png", "image/png")


def _next_id() -> int:
    global _ID
    _ID += 1
    return _ID


class StubCDN:
    """Answers per key: a `Download`, `None` (a 404) or an exception. Records every call."""

    def __init__(self, answers: dict[str, Download | None | Exception] | None = None):
        self.answers = answers or {}
        self.calls: list[str] = []
        self.on_fetch: Callable[[], None] | None = None

    async def fetch(self, key: str) -> Download | None:
        self.calls.append(key)
        if self.on_fetch is not None:
            self.on_fetch()
        answer = self.answers.get(key, JPEG)
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeClock:
    """Time that passes only when the test says so."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class AgedStore(ObstoreImageStore):
    """A store whose listing reports chosen ages, because a bucket's modified time is its own.

    `ages` is days old by key; a key it does not name is a day old. `put` goes through
    unchanged, so a renewal's rewrite is visible in the store's contents but not in a
    later listing, which is all one run reads.
    """

    def __init__(self, store: MemoryStore, ages: dict[str, int]):
        super().__init__(store)
        self.ages = ages

    async def list(self) -> AsyncIterator[StoredObject]:
        async for obj in super().list():
            days = self.ages.get(obj.key, 1)
            yield StoredObject(obj.key, datetime.now(UTC) - timedelta(days=days, hours=1))


def _bucket() -> tuple[MemoryStore, ObstoreImageStore]:
    raw = MemoryStore()
    return raw, ObstoreImageStore(raw)


async def _aged_bucket(ages: dict[str, int]) -> tuple[MemoryStore, AgedStore]:
    """A bucket already holding every key in `ages`, listed at those ages."""
    raw = MemoryStore()
    store = AgedStore(raw, ages)
    for key in ages:
        await store.put(key, b"old", "image/jpeg")
    return raw, store


async def _keys(raw: MemoryStore) -> set[str]:
    return {entry["path"] async for batch in obstore.list(raw) for entry in batch}


async def _seed_show(
    session,
    *,
    poster: str | None = None,
    season_poster: str | None = None,
    still: str | None = None,
    tombstoned: bool = False,
) -> int:
    show_id = _next_id()
    session.add(
        cm.Show(
            id=show_id,
            name=f"Show {show_id}",
            poster_path=poster,
            deleted_upstream_at=datetime.now(UTC) if tombstoned else None,
        )
    )
    await session.flush()
    season = cm.Season(show_id=show_id, season_number=1, poster_path=season_poster)
    session.add(season)
    await session.flush()
    session.add(
        cm.Episode(
            show_id=show_id,
            season_id=season.id,
            season_number=1,
            episode_number=1,
            still_path=still,
        )
    )
    await session.commit()
    return show_id


async def _seed_person(session, path: str) -> None:
    session.add(cm.Person(name=f"Person {_next_id()}", profile_path=path))
    await session.commit()


async def _seed_logo(session, path: str) -> None:
    session.add(cm.WatchProvider(tmdb_id=_next_id(), name="Provider", logo_path=path))
    await session.commit()


async def _run(session, store, cdn, **kwargs):
    run_id = await create_run(session, kind="images_refresh")
    await session.commit()
    params = {
        "session_factory": SessionLocal,
        "store": store,
        "cdn": cdn,
        "run_id": run_id,
        "rate_per_second": 20,
        "budget_seconds": 60.0,
        "backoff": 0.0,
    } | kwargs
    result = await refresh.run_images_refresh(**params)
    run = (
        await session.execute(
            select(cm.IngestRun)
            .where(cm.IngestRun.id == run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return result, run


async def test_every_prefilled_size_of_every_kind_is_stored_with_its_content_type(session):
    await _seed_show(session, poster="/poster.jpg", season_poster="/season.jpg", still="/still.jpg")
    await _seed_person(session, "/head.jpg")
    await _seed_logo(session, "/logo.png")
    raw, store = _bucket()
    cdn = StubCDN({"w92/logo.png": PNG})

    result, run = await _run(session, store, cdn)

    assert await _keys(raw) == {
        "w342/poster.jpg",
        "w185/poster.jpg",
        "w342/season.jpg",
        "w185/season.jpg",
        "w300/still.jpg",
        "w185/head.jpg",
        "w92/logo.png",
    }
    logo = await obstore.get_async(raw, "w92/logo.png")
    assert logo.attributes["Content-Type"] == "image/png"
    assert bytes(await logo.bytes_async()) == b"png"
    poster = await obstore.get_async(raw, "w342/poster.jpg")
    assert poster.attributes["Content-Type"] == "image/jpeg"
    assert result.stored == 7
    assert (run.status, run.shows_processed, run.shows_failed) == ("succeeded", 7, 0)


async def test_a_file_already_in_the_bucket_is_not_downloaded_again(session):
    await _seed_show(session, poster="/poster.jpg")
    raw, store = _bucket()
    await store.put("w342/poster.jpg", b"already", "image/jpeg")
    cdn = StubCDN()

    result, _ = await _run(session, store, cdn)

    assert cdn.calls == ["w185/poster.jpg"]
    assert result.already_stored == 1
    assert (
        bytes(await (await obstore.get_async(raw, "w342/poster.jpg")).bytes_async()) == b"already"
    )


async def test_a_second_run_over_a_full_bucket_downloads_nothing(session):
    await _seed_show(session, poster="/poster.jpg", still="/still.jpg")
    _, store = _bucket()
    await _run(session, store, StubCDN())
    cdn = StubCDN()

    result, run = await _run(session, store, cdn)

    assert cdn.calls == []
    assert (result.stored, result.coverage, result.budget_exhausted) == (0, 1.0, False)
    assert run.status == "succeeded"


async def test_a_tombstoned_shows_images_are_not_wanted(session):
    await _seed_show(
        session,
        poster="/gone.jpg",
        season_poster="/gone-s.jpg",
        still="/gone-e.jpg",
        tombstoned=True,
    )
    await _seed_show(session, poster="/live.jpg")
    raw, store = _bucket()

    result, _ = await _run(session, store, StubCDN())

    assert await _keys(raw) == {"w342/live.jpg", "w185/live.jpg"}
    assert result.wanted == 2


async def test_a_file_both_a_show_and_its_season_name_is_wanted_once(session):
    await _seed_show(session, poster="/shared.jpg", season_poster="/shared.jpg")
    cdn = StubCDN()

    result, _ = await _run(session, _bucket()[1], cdn)

    assert result.wanted == 2
    assert sorted(cdn.calls) == ["w185/shared.jpg", "w342/shared.jpg"]


async def test_a_404_is_counted_and_skipped_and_the_run_still_succeeds(session):
    await _seed_show(session, still="/missing.jpg")
    await _seed_show(session, still="/there.jpg")
    raw, store = _bucket()

    result, run = await _run(session, store, StubCDN({"w300/missing.jpg": None}))

    assert await _keys(raw) == {"w300/there.jpg"}
    assert (result.stored, result.not_found, result.failed) == (1, 1, 0)
    assert run.status == "succeeded"
    assert run.detail["not_found"] == 1
    assert run.detail["coverage"] == 0.5


async def test_a_path_the_host_would_refuse_is_skipped_and_counted(session):
    await _seed_show(session, poster="/bad.webp", still="/fine.jpg")
    raw, store = _bucket()

    result, _ = await _run(session, store, StubCDN())

    assert await _keys(raw) == {"w300/fine.jpg"}
    assert (result.skipped, result.wanted) == (1, 1)


async def test_a_failure_is_retried_and_then_counted_without_failing_the_run(session):
    await _seed_show(session, still="/flaky.jpg")
    await _seed_show(session, still="/down.jpg")
    raw, store = _bucket()
    cdn = StubCDN({"w300/down.jpg": DownloadFailed("HTTP 503")})

    result, run = await _run(session, store, cdn, attempts=3)

    assert cdn.calls.count("w300/down.jpg") == 3
    assert await _keys(raw) == {"w300/flaky.jpg"}
    assert (result.stored, result.failed) == (1, 1)
    assert (run.status, run.shows_failed) == ("succeeded", 1)


async def test_a_failure_that_clears_on_retry_is_stored(session):
    await _seed_show(session, still="/flaky.jpg")
    raw, store = _bucket()
    answers: list[Download | Exception] = [DownloadFailed("HTTP 502"), JPEG]

    class Flaky(StubCDN):
        async def fetch(self, key):
            self.calls.append(key)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    result, _ = await _run(session, store, Flaky(), attempts=3)

    assert await _keys(raw) == {"w300/flaky.jpg"}
    assert (result.stored, result.failed) == (1, 0)


async def test_a_429_pauses_every_worker_and_the_file_is_tried_again(session):
    await _seed_show(session, still="/limited.jpg")
    await _seed_show(session, still="/other.jpg")
    raw, store = _bucket()
    started = time.monotonic()
    times: list[float] = []

    class Limited(StubCDN):
        async def fetch(self, key):
            times.append(time.monotonic() - started)
            if len(times) == 1:
                raise RateLimited(0.2)
            return JPEG

    result, _ = await _run(session, store, Limited(), attempts=1, concurrency=2)

    # Both workers were fetching when the first call was refused; nothing went out
    # again until its Retry-After had passed, the other worker's file included.
    assert len(times) == 3
    assert min(times[1:]) - times[0] >= 0.2
    assert await _keys(raw) == {"w300/limited.jpg", "w300/other.jpg"}
    # A 429 is not a failed attempt: with one attempt allowed the file still lands.
    assert (result.stored, result.failed) == (2, 0)


async def test_a_pause_keeps_beating_so_the_run_never_reads_as_dead():
    pause = refresh.Pause(time.monotonic)
    pause.hold(0.1)
    beats = 0

    async def beat() -> None:
        nonlocal beats
        beats += 1

    await pause.wait(beat, interval=0.02)

    assert beats >= 4


async def test_the_budget_stops_the_run_cleanly_and_the_next_one_carries_on(session):
    for n in range(5):
        await _seed_show(session, still=f"/s{n}.jpg")
    raw, store = _bucket()
    clock = FakeClock()
    cdn = StubCDN()
    cdn.on_fetch = lambda: setattr(clock, "now", clock.now + 1)

    first, run = await _run(session, store, cdn, clock=clock, budget_seconds=3.0, concurrency=1)

    assert (first.stored, first.budget_exhausted) == (3, True)
    assert (run.status, run.detail["budget_exhausted"]) == ("succeeded", True)
    assert len(await _keys(raw)) == 3

    second, _ = await _run(session, store, StubCDN(), budget_seconds=60.0)

    assert (second.stored, second.budget_exhausted) == (2, False)
    assert len(await _keys(raw)) == 5


async def test_the_run_row_carries_the_outcome_in_its_detail(session):
    await _seed_show(session, poster="/p.jpg", still="/e.jpg")
    _, store = _bucket()
    await store.put("w342/p.jpg", b"x", "image/jpeg")

    _, run = await _run(session, store, StubCDN({"w185/p.jpg": None}))

    assert run.finished_at is not None
    assert run.detail == {
        "wanted": 3,
        "already_stored": 1,
        "stored": 1,
        "renewed": 0,
        "not_found": 1,
        "failed": 0,
        "skipped": 0,
        "coverage": 0.6667,
        "oldest_age_days": 0,
        "budget_exhausted": False,
    }


async def test_the_scan_keeps_no_more_missing_keys_than_a_run_could_download(session):
    for n in range(5):
        await _seed_show(session, still=f"/s{n}.jpg")

    scanned = await wanted.scan(session, {}, missing_limit=2, renew_after_days=120)

    assert len(scanned.missing) == 2
    assert (scanned.missing_total, scanned.wanted) == (5, 5)


async def test_a_file_past_the_renewal_age_is_renewed_oldest_first(session):
    for n in range(3):
        await _seed_show(session, still=f"/s{n}.jpg")
    raw, store = await _aged_bucket({"w300/s0.jpg": 121, "w300/s1.jpg": 140, "w300/s2.jpg": 119})
    cdn = StubCDN({"w300/s1.jpg": Download(b"fresh-1", "image/jpeg")})

    result, run = await _run(session, store, cdn, concurrency=1, max_age_days=150)

    # 119 days is not yet due; the other two go oldest first.
    assert cdn.calls == ["w300/s1.jpg", "w300/s0.jpg"]
    assert bytes(await (await obstore.get_async(raw, "w300/s1.jpg")).bytes_async()) == b"fresh-1"
    assert (result.renewed, result.stored) == (2, 0)
    assert (run.status, run.shows_processed) == ("succeeded", 2)
    assert run.detail["renewed"] == 2
    assert run.detail["oldest_age_days"] == 119


async def test_renewal_shares_the_budget_with_the_store_phase_and_comes_after_it(session):
    await _seed_show(session, still="/old.jpg")
    await _seed_show(session, still="/new.jpg")
    _, store = await _aged_bucket({"w300/old.jpg": 130})
    clock = FakeClock()
    cdn = StubCDN()
    cdn.on_fetch = lambda: setattr(clock, "now", clock.now + 1)

    first, run = await _run(
        session, store, cdn, clock=clock, budget_seconds=1.0, concurrency=1, max_age_days=150
    )

    # One download's worth of budget goes to what is missing; the renewal waits.
    assert cdn.calls == ["w300/new.jpg"]
    assert (first.stored, first.renewed, first.budget_exhausted) == (1, 0, True)
    assert run.detail["budget_exhausted"] is True


async def test_an_on_demand_size_is_never_renewed(session):
    await _seed_show(session, poster="/poster.jpg")
    _, store = await _aged_bucket(
        {
            "w342/poster.jpg": 10,
            "w185/poster.jpg": 10,
            "w780/poster.jpg": 149,
            "w780/other.jpg": 149,
        }
    )
    cdn = StubCDN()

    result, run = await _run(session, store, cdn)

    # `w780` is the bounded `image_original` (IM-14): stored on demand, left to expire,
    # and neither renewed nor counted against the age limit.
    assert cdn.calls == []
    assert (result.renewed, run.status) == (0, "succeeded")
    assert run.detail["oldest_age_days"] == 10


async def test_a_replaced_image_the_catalog_no_longer_names_is_left_to_expire(session):
    await _seed_show(session, still="/current.jpg")
    _, store = await _aged_bucket({"w300/current.jpg": 5, "w300/replaced.jpg": 149})
    cdn = StubCDN()

    result, run = await _run(session, store, cdn)

    assert cdn.calls == []
    assert run.status == "succeeded"


async def test_coverage_under_the_floor_fails_the_run(session):
    await _seed_show(session, still="/there.jpg")
    await _seed_show(session, still="/missing.jpg")
    _, store = _bucket()

    result, run = await _run(session, store, StubCDN({"w300/missing.jpg": None}), min_coverage=0.99)

    assert result.coverage == 0.5
    assert run.status == "failed"
    assert "coverage 50.00% is under the floor of 99.00%" in (run.error or "")
    assert run.detail["coverage"] == 0.5
    assert run.finished_at is not None


async def test_a_coverage_floor_of_zero_only_logs(session):
    await _seed_show(session, still="/missing.jpg")
    _, store = _bucket()

    result, run = await _run(session, store, StubCDN({"w300/missing.jpg": None}), min_coverage=0.0)

    assert result.coverage == 0.0
    assert run.status == "succeeded"


async def test_a_wanted_file_past_the_age_limit_fails_the_run(session):
    await _seed_show(session, still="/ancient.jpg")
    # Past the limit and not renewed, here because the budget has no room for it.
    _, store = await _aged_bucket({"w300/ancient.jpg": 136})

    result, run = await _run(session, store, StubCDN(), budget_seconds=0.0, max_age_days=135)

    assert run.status == "failed"
    assert "1 stored file(s)" in (run.error or "")
    assert run.detail["oldest_age_days"] == 136
    assert result.oldest_age_days == 136


async def test_a_file_at_the_age_limit_passes_and_one_renewed_this_run_no_longer_counts(session):
    await _seed_show(session, still="/edge.jpg")
    await _seed_show(session, still="/was-ancient.jpg")
    _, store = await _aged_bucket({"w300/edge.jpg": 135, "w300/was-ancient.jpg": 140})
    cdn = StubCDN()

    # No room to renew `edge` (due at 120), but `was-ancient` is the older and goes first.
    result, run = await _run(
        session, store, cdn, concurrency=1, max_age_days=135, renew_after_days=136
    )

    assert cdn.calls == ["w300/was-ancient.jpg"]
    assert (run.status, run.detail["oldest_age_days"]) == ("succeeded", 135)


async def test_a_renewal_the_cdn_cannot_answer_leaves_an_ageing_file_that_fails_the_run(session):
    await _seed_show(session, still="/gone-upstream.jpg")
    _, store = await _aged_bucket({"w300/gone-upstream.jpg": 140})

    result, run = await _run(session, store, StubCDN({"w300/gone-upstream.jpg": None}))

    assert (result.not_found, result.renewed) == (1, 0)
    assert run.status == "failed"


async def test_a_failed_renewal_is_counted_and_does_not_fail_a_run_within_the_age_limit(session):
    await _seed_show(session, still="/flaky.jpg")
    _, store = await _aged_bucket({"w300/flaky.jpg": 125})
    cdn = StubCDN({"w300/flaky.jpg": DownloadFailed("HTTP 503")})

    result, run = await _run(session, store, cdn, attempts=2)

    assert (result.failed, result.renewed) == (1, 0)
    assert (run.status, run.shows_failed) == ("succeeded", 1)


async def test_the_scan_keeps_only_the_oldest_renewals_a_run_could_make(session):
    for n in range(4):
        await _seed_show(session, still=f"/s{n}.jpg")
    ages = {"w300/s0.jpg": 121, "w300/s1.jpg": 130, "w300/s2.jpg": 125, "w300/s3.jpg": 100}

    scanned = await wanted.scan(
        session, ages, missing_limit=10, renew_after_days=120, renew_limit=2
    )

    assert scanned.renewable == [(130, "w300/s1.jpg"), (125, "w300/s2.jpg")]
    assert scanned.renewable_total == 3
    assert dict(scanned.ages) == {121: 1, 130: 1, 125: 1, 100: 1}


async def test_a_bucket_that_cannot_be_listed_fails_the_job_and_writes_nothing(
    session, monkeypatch
):
    class Broken:
        async def list(self):
            raise OSError("bucket unreachable")
            yield  # pragma: no cover

        async def put(self, key, data, content_type):  # pragma: no cover
            raise AssertionError("nothing is written when the listing failed")

    monkeypatch.setattr(refresh, "open_store", lambda settings: Broken())
    run_id = await create_run(session, kind="images_refresh")
    await session.commit()

    await refresh.run_images_refresh_job(run_id, _settings())

    run = (
        await session.execute(
            select(cm.IngestRun)
            .where(cm.IngestRun.id == run_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert run.status == "failed"
    assert "bucket unreachable" in (run.error or "")


def _settings():
    from tvbf.config import get_settings

    return get_settings().model_copy(
        update={
            "images_s3_endpoint": "https://example.r2.cloudflarestorage.com",
            "images_access_key_id": "id",
            "images_secret_access_key": "secret",
        }
    )
