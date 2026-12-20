"""Where the image job keeps its files: the bucket behind our image host (NEU-3282).

The job needs two things of storage, **list** and **put**, so that is the whole of
the interface. `obstore` (typed, async, and with an in-memory store for tests)
sits behind it, so no other module imports it and a test hands the job a store
that never leaves the process. The bucket is the only record of what is stored
(project spec IM-6): there is no table, and so the listing is how a run learns
what to fetch.

A key is `{size}/{file}` exactly as TMDB names it, which is also what the image
host's Worker writes, so the two writers agree on every object's name.
"""

from collections.abc import AsyncIterator
from datetime import datetime
from typing import NamedTuple, Protocol

import obstore
from obstore.store import MemoryStore, ObjectStore, S3Store

from tvbf.config import Settings


class StoredObject(NamedTuple):
    key: str
    # Kept because renewal reads it (the next ticket); a listing carries it free.
    last_modified: datetime


class ImageStore(Protocol):
    """The two operations the job makes on the bucket."""

    def list(self) -> AsyncIterator[StoredObject]: ...

    async def put(self, key: str, data: bytes, content_type: str) -> None: ...


class ObstoreImageStore:
    """`ImageStore` over any `obstore` store: R2 in production, memory in tests."""

    def __init__(self, store: ObjectStore):
        self._store = store

    async def list(self) -> AsyncIterator[StoredObject]:
        # `obstore.list` pages through the bucket, a batch of entries at a time.
        async for batch in obstore.list(self._store):
            for entry in batch:
                yield StoredObject(entry["path"], entry["last_modified"])

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        await obstore.put_async(self._store, key, data, attributes={"Content-Type": content_type})


def memory_store() -> ObstoreImageStore:
    """An in-process store, for tests."""
    return ObstoreImageStore(MemoryStore())


def open_store(settings: Settings) -> ObstoreImageStore:
    """The production store: R2 over its S3 endpoint.

    The caller has checked `settings.missing_images_settings` is empty. R2 takes
    the region `auto`, and a single token scoped to this one bucket.
    """
    assert settings.images_s3_endpoint and settings.images_access_key_id
    assert settings.images_secret_access_key
    return ObstoreImageStore(
        S3Store(
            settings.images_bucket,
            endpoint=settings.images_s3_endpoint,
            access_key_id=settings.images_access_key_id,
            secret_access_key=settings.images_secret_access_key,
            region="auto",
        )
    )
