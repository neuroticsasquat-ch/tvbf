"""add the images_refresh run kind and ingest_run.detail (NEU-3282)

The daily image job gets its own run kind, so the per-kind in-flight guard never
lets it block another job or be blocked by one. NOT VALID for the reason
a4e9c7d2b813 gives: this only ever widens the accepted set, so there is nothing a
validating scan could usefully reject.

It also adds `ingest_run.detail`, a nullable JSONB column: the job's outcome is
what it wanted, stored, did not find and failed on, and the share of the catalog
it now covers, none of which fit `shows_processed` / `shows_failed`. Null for
every existing run and for every job with nothing of the kind to say, so the
column needs no backfill and no default.

Revision ID: f2c9a4e7b158
Revises: e3a7c5b19d42
Create Date: 2026-12-20 18:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f2c9a4e7b158"
down_revision: str | Sequence[str] | None = "e3a7c5b19d42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS_BEFORE = (
    "'initial', 'update', 'akas_backfill', 'ratings_backfill', "
    "'show_refresh', 'person_update', 'episode_credits_backfill', "
    "'catalog_initial', 'catalog_update', 'airdate_reconcile', "
    "'trending_snapshot', 'push_deliver', 'push_airs_today', 'push_events', "
    "'watch_providers_refresh'"
)
_KINDS_AFTER = f"{_KINDS_BEFORE}, 'images_refresh'"


def upgrade() -> None:
    op.add_column("ingest_run", sa.Column("detail", JSONB(), nullable=True), schema="catalog")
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
    op.drop_column("ingest_run", "detail", schema="catalog")
