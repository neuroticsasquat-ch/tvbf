"""The image job's reads of TMDB's image CDN (NEU-3282): the outcomes it tells apart."""

import httpx
import pytest
import respx

from tvbf.config import get_settings
from tvbf.images.cdn import (
    DEFAULT_RETRY_AFTER,
    MAX_RETRY_AFTER,
    DownloadFailed,
    ImageCDN,
    RateLimited,
    parse_retry_after,
)
from tvbf.images.wanted import POSTER_SIZES, file_name
from tvbf.push.payloads import _ICON_SIZE
from tvbf.rate_budget import BUCKETS, RateLimiter

URL = "https://image.tmdb.org/t/p/w342/abc.jpg"


async def _fetch(key: str = "w342/abc.jpg"):
    async with httpx.AsyncClient() as client:
        return await ImageCDN(client, RateLimiter(1000, 1.0)).fetch(key)


@respx.mock
async def test_a_file_comes_back_with_the_content_type_tmdb_sent():
    respx.get(URL).mock(
        return_value=httpx.Response(200, content=b"jpeg", headers={"Content-Type": "image/jpeg"})
    )

    download = await _fetch()

    assert download is not None
    assert (download.data, download.content_type) == (b"jpeg", "image/jpeg")


@respx.mock
async def test_it_reads_tmdbs_cdn_whatever_the_composing_setting_says(monkeypatch):
    """After the switch `TMDB_IMAGE_BASE_URL` is our own host: the job must not follow it."""
    monkeypatch.setenv("TMDB_IMAGE_BASE_URL", "https://images.tvbingefriend.com")
    get_settings.cache_clear()
    route = respx.get(URL).mock(
        return_value=httpx.Response(200, content=b"x", headers={"Content-Type": "image/jpeg"})
    )
    try:
        await _fetch()
    finally:
        get_settings.cache_clear()

    assert route.call_count == 1
    assert len(respx.calls) == 1


@respx.mock
async def test_a_404_is_none_not_an_error():
    respx.get(URL).mock(return_value=httpx.Response(404))

    assert await _fetch() is None


@respx.mock
async def test_a_429_carries_its_retry_after():
    respx.get(URL).mock(return_value=httpx.Response(429, headers={"Retry-After": "7"}))

    with pytest.raises(RateLimited) as caught:
        await _fetch()

    assert caught.value.retry_after == 7


@respx.mock
async def test_a_body_that_is_not_an_image_is_a_failure_whatever_its_status():
    respx.get(URL).mock(
        return_value=httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"})
    )

    with pytest.raises(DownloadFailed):
        await _fetch()


@respx.mock
@pytest.mark.parametrize("status", [400, 403, 500, 503])
async def test_any_other_status_is_a_failure(status):
    respx.get(URL).mock(return_value=httpx.Response(status))

    with pytest.raises(DownloadFailed):
        await _fetch()


@respx.mock
async def test_a_connection_error_is_a_failure():
    respx.get(URL).mock(side_effect=httpx.ConnectError("refused"))

    with pytest.raises(DownloadFailed):
        await _fetch()


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("12", 12),
        ("0", 1),
        ("100000", MAX_RETRY_AFTER),
        ("Wed, 21 Oct 2026 07:28:00 GMT", DEFAULT_RETRY_AFTER),
        (None, DEFAULT_RETRY_AFTER),
    ],
)
def test_retry_after_is_clamped_and_falls_back_when_unreadable(header, seconds):
    assert parse_retry_after(header) == seconds


@pytest.mark.parametrize("path", ["/abc.jpg", "/A-b_9.png"])
def test_a_path_the_host_serves_becomes_a_file_name(path):
    assert file_name(path) == path[1:]


@pytest.mark.parametrize("path", ["/abc.webp", "/abc.JPG", "/a/b.jpg", "/abc", "/", "", "/a b.jpg"])
def test_a_path_the_host_would_refuse_has_no_file_name(path):
    assert file_name(path) is None


def test_the_push_icon_is_a_prefilled_poster_size():
    """IM-15: the icon a notification carries must already be in the bucket."""
    assert _ICON_SIZE in POSTER_SIZES


def test_the_image_cdn_has_a_rate_budget_of_its_own():
    assert "tmdb_images" in BUCKETS
    assert BUCKETS["tmdb_images"].key == "tmdb_images"


def test_the_job_names_every_credential_it_lacks():
    settings = get_settings().model_copy(
        update={
            "images_s3_endpoint": None,
            "images_access_key_id": "id",
            "images_secret_access_key": None,
        }
    )

    assert settings.missing_images_settings == ["IMAGES_S3_ENDPOINT", "IMAGES_SECRET_ACCESS_KEY"]
