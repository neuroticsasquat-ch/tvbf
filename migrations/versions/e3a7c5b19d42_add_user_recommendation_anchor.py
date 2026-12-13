"""Add app.user_recommendation_anchor

NEU-3033. One row per show a recommendation is attributed to: the model names up
to three of the user's strong LIKED shows as the reason for each pick, and each is
checked against the user's history before it is stored. The show page renders
them as "Because you liked X, Y and Z".

A table rather than an array column so that `show_id` is a foreign key: a show
`orphan_retire` deletes takes its anchor rows with it. The `show_id` index is for
that cascade, as `ix_user_recommendation_show_id` is.

Every constraint is named here and in `app/models.py` alike, because the test
suite builds this table with `create_all` and production builds it from this
migration.

Revision ID: e3a7c5b19d42
Revises: b7e2d9c4a1f6
Create Date: 2026-12-13 17:00:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e3a7c5b19d42"
down_revision = "b7e2d9c4a1f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_recommendation_anchor",
        sa.Column("recommendation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("show_id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint(
            "recommendation_id", "position", name="pk_user_recommendation_anchor"
        ),
        sa.CheckConstraint(
            "position BETWEEN 1 AND 3", name="ck_user_recommendation_anchor_position"
        ),
        sa.UniqueConstraint(
            "recommendation_id", "show_id", name="uq_user_recommendation_anchor_show"
        ),
        sa.ForeignKeyConstraint(
            ["recommendation_id"],
            ["app.user_recommendation.id"],
            ondelete="CASCADE",
            name="fk_user_recommendation_anchor_recommendation",
        ),
        sa.ForeignKeyConstraint(
            ["show_id"],
            ["catalog.show.id"],
            ondelete="CASCADE",
            name="fk_user_recommendation_anchor_show",
        ),
        schema="app",
    )
    op.create_index(
        "ix_user_recommendation_anchor_show_id",
        "user_recommendation_anchor",
        ["show_id"],
        schema="app",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_user_recommendation_anchor_show_id",
        table_name="user_recommendation_anchor",
        schema="app",
    )
    op.drop_table("user_recommendation_anchor", schema="app")
