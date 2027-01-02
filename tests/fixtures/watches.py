"""Seed watch rows with an explicit date.

The app has no bulk writer that takes one: a bulk mark dates each episode by its air
date (NEU-3491). Tests about what a watch date *means* still need to choose it.
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from tvbf.app.models import UserEpisodeWatch


async def seed_watches(
    db: AsyncSession, *, user_id: UUID, episode_ids: list[int], watched_at: datetime
) -> None:
    """One watch row per episode, all at `watched_at`. Rows already there are kept."""
    rows = [
        {"user_id": user_id, "episode_id": ep_id, "watched_at": watched_at} for ep_id in episode_ids
    ]
    stmt = pg_insert(UserEpisodeWatch).values(rows)
    await db.execute(stmt.on_conflict_do_nothing(index_elements=["user_id", "episode_id"]))
