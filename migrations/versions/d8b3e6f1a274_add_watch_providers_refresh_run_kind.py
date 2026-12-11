"""add the watch_providers_refresh run kind (NEU-2963)

The nightly refresh of tracked shows' watch-provider offers gets its own run
kind, so the per-kind in-flight guard never lets it block another job or be
blocked by one. NOT VALID for the reason a4e9c7d2b813 gives: this only ever
widens the accepted set, so there is nothing a validating scan could usefully
reject.

Revision ID: d8b3e6f1a274
Revises: c4f8a1d37e96
Create Date: 2026-12-10 12:00:00.000000+00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "d8b3e6f1a274"
down_revision: str | Sequence[str] | None = "c4f8a1d37e96"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS_BEFORE = (
    "'initial', 'update', 'akas_backfill', 'ratings_backfill', "
    "'show_refresh', 'person_update', 'episode_credits_backfill', "
    "'catalog_initial', 'catalog_update', 'airdate_reconcile', "
    "'trending_snapshot', 'push_deliver', 'push_airs_today', 'push_events'"
)
_KINDS_AFTER = f"{_KINDS_BEFORE}, 'watch_providers_refresh'"


def upgrade() -> None:
    op.execute("ALTER TABLE catalog.ingest_run DROP CONSTRAINT ck_ingest_run_kind")
    op.execute(
        "ALTER TABLE catalog.ingest_run ADD CONSTRAINT ck_ingest_run_kind "
        f"CHECK (kind IN ({_KINDS_AFTER})) NOT VALID"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE catalog.ingest_run DROP CONSTRAINT ck_ingest_run_kind")
    op.execute(
        "ALTER TABLE catalog.ingest_run ADD CONSTRAINT ck_ingest_run_kind "
        f"CHECK (kind IN ({_KINDS_BEFORE})) NOT VALID"
    )
