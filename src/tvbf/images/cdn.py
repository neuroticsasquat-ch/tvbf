"""TMDB's image CDN, as the image job reads it (NEU-3282).

**The address is a constant, never `TMDB_IMAGE_BASE_URL`.** That setting is what
the API composes URLs against, and since NEU-3281 it points at our own image host
in production: a job that read it would download from the bucket it is filling.
The CDN is also not the TMDB API, so the TMDB proxy does not see these requests
(it forwards `/3/*` only) and nothing outside this job paces them; the pacing is
the `tmdb_images` rate budget, held by the caller and spent one token a request.

What a download can come back as is three outcomes and two failures, kept apart
because the job treats each differently:

* a file: bytes and the content type TMDB sent;
* `None`: TMDB has no such file (a 404), counted and skipped;
* `RateLimited`: a 429, whose `Retry-After` pauses the whole run;
* `DownloadFailed`: anything else, retried and then counted.

A body that is not `image/*` is the last of these, whatever its status: TMDB
answers some bad requests with a placeholder or an error page, and storing one
would serve it for 150 days.
"""

import httpx

from tvbf.rate_budget import Limiter

IMAGE_BASE_URL = "https://image.tmdb.org/t/p"

# What a 429 without a usable `Retry-After` pauses the run for, and the ceiling on
# any one pause: a header asking for an hour would otherwise outlive the budget.
DEFAULT_RETRY_AFTER = 30.0
MAX_RETRY_AFTER = 300.0


class RateLimited(Exception):
    """TMDB's image CDN answered 429. `retry_after` is seconds, already clamped."""

    def __init__(self, retry_after: float):
        super().__init__(f"429, retry after {retry_after:g}s")
        self.retry_after = retry_after


class DownloadFailed(Exception):
    """Any answer that is neither a file, a 404 nor a 429."""


class Download:
    __slots__ = ("content_type", "data")

    def __init__(self, data: bytes, content_type: str):
        self.data = data
        self.content_type = content_type


def parse_retry_after(value: str | None) -> float:
    """`Retry-After` as seconds, clamped. Only the integer form is read.

    The HTTP-date form falls back to the default, which is slow rather than wrong.
    """
    try:
        seconds = float(value) if value is not None else DEFAULT_RETRY_AFTER
    except ValueError:
        seconds = DEFAULT_RETRY_AFTER
    return min(max(seconds, 1.0), MAX_RETRY_AFTER)


class ImageCDN:
    def __init__(self, client: httpx.AsyncClient, limiter: Limiter):
        self._client = client
        self._limiter = limiter

    async def fetch(self, key: str) -> Download | None:
        """One download of `{size}/{file}`. See the module docstring for the outcomes."""
        await self._limiter.acquire()
        try:
            response = await self._client.get(f"{IMAGE_BASE_URL}/{key}")
        except httpx.HTTPError as exc:
            raise DownloadFailed(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code == 429:
            raise RateLimited(parse_retry_after(response.headers.get("Retry-After")))
        if response.status_code != 200:
            raise DownloadFailed(f"HTTP {response.status_code}")
        content_type = response.headers.get("Content-Type", "")
        if not content_type.startswith("image/"):
            raise DownloadFailed(f"content type {content_type!r} is not an image")
        return Download(response.content, content_type)
