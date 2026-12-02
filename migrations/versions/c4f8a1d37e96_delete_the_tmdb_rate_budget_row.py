"""delete the tmdb rate budget row (NEU-2700)

Every TMDB call goes through ops' TMDB proxy (ops ADR-0012), which holds the
one TMDB budget for every app on the account. This app's own TMDB limiter is
deleted with this revision, so its bucket, the `tmdb` row of
`catalog.rate_budget`, has no reader and no writer. The table stays: TV Maze's
row and DeepInfra's live in it (ADR-0006, as amended).

No migration ever seeded the row. The limiter wrote it on first use
(`b1e4c7d90a52`), so the delete matches nothing on a database that never made a
TMDB call, which is fine.

The downgrade does nothing, for the same reason: the code this revision's
downgrade goes back to seeds the row again on its first TMDB call, at whatever
capacity its settings say. A row written here would be a second place for that
number to be wrong.

**A TMDB job already running when this lands puts the row back.** The API
migrates on its own deploy and the worker deploys after it, behind the deploy
gate. A job the old worker is in the middle of keeps its old limiter, which
seeds the row again on its next request, and the gate holds the worker's deploy
until that job ends. (A job that *starts* in the window does not: the revision
check refuses it.) The row is harmless, since nothing reads it once the worker
is on this revision, but it has to be deleted by hand:
`DELETE FROM catalog.rate_budget WHERE source = 'tmdb'`.

Revision ID: c4f8a1d37e96
Revises: a9d4e2c7b813
Create Date: 2026-12-02 04:00:00.000000+00:00

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4f8a1d37e96"
down_revision: str | None = "a9d4e2c7b813"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM catalog.rate_budget WHERE source = 'tmdb'")


def downgrade() -> None:
    pass
