"""add the provider to app.recommendation_batch (NEU-3017)

`docs/specs/NEU-3017-anthropic-recommendation-clients.md` §5, decision N1. A
batch records the provider it was sent to, and collect builds the batch's
client from its own row, so a batch open across a switch of
`RECOMMENDATION_PROVIDER` is collected where it lives. Every existing row went
to DeepInfra.

The column is added with a default so existing rows read `deepinfra`, made
`NOT NULL`, and then the default is dropped: a new row must say which provider
it went to, and `record_batch` takes it as a required argument.

The CHECK list is written out here, in `app/models.py`, and as a tuple in
`app/repos/recommendation_batch_repo.py` (taken from `llm.registry`); edit all
three together.

Revision ID: b7e2d9c4a1f6
Revises: d8b3e6f1a274
Create Date: 2026-12-13 03:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e2d9c4a1f6"
down_revision: str | None = "d8b3e6f1a274"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "recommendation_batch"
_NAME = "ck_recommendation_batch_provider"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column("provider", sa.Text(), nullable=False, server_default="deepinfra"),
        schema="app",
    )
    op.create_check_constraint(
        _NAME, _TABLE, "provider IN ('deepinfra', 'anthropic')", schema="app"
    )
    op.alter_column(_TABLE, "provider", server_default=None, schema="app")


def downgrade() -> None:
    op.drop_constraint(_NAME, _TABLE, schema="app", type_="check")
    op.drop_column(_TABLE, "provider", schema="app")
