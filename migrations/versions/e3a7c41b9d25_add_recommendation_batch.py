"""add app.recommendation_batch and app.recommendation_batch_request (NEU-2562)

`docs/specs/NEU-2562-submit-and-collect-the-weekly-batch.md` §4.

`recommendation_batch` is one weekly cohort sent to the model as one provider
batch: every file id it creates is recorded as soon as the call returns, so
collect can always delete what the provider holds. A lost batch id would leave
users' requests on the provider's disk with nothing to delete them, which is why
the state is not kept only at the provider.

`uq_recommendation_batch_one_open` is a unique index on a constant, partial over
the two open statuses: it makes "at most one batch is open" a property of the
table.

`recommendation_batch_request` is one user's request in a batch. Its id is the
request's `custom_id`, so the provider never holds a user id. Its
`compiled_payload` is cleared when the request is settled. Both FKs cascade from
their parent; `set_id` is SET NULL.

The two CHECK lists are written out here, in `app/models.py`, and as tuples in
`app/repos/recommendation_batch_repo.py`; edit all three together.

Revision ID: e3a7c41b9d25
Revises: c5f2a8e1d940
Create Date: 2026-11-29 02:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e3a7c41b9d25"
down_revision: str | Sequence[str] | None = "c5f2a8e1d940"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "recommendation_batch",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.Column("input_file_id", sa.Text(), nullable=True),
        sa.Column("provider_batch_id", sa.Text(), nullable=True),
        sa.Column("output_file_id", sa.Text(), nullable=True),
        sa.Column("error_file_id", sa.Text(), nullable=True),
        sa.Column("provider_status", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("files_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_recommendation_batch"),
        sa.CheckConstraint(
            "status IN ('submitting', 'open', 'collected', 'failed')",
            name="ck_recommendation_batch_status",
        ),
        schema="app",
    )
    op.create_index(
        "uq_recommendation_batch_one_open",
        "recommendation_batch",
        [sa.text("(true)")],
        unique=True,
        schema="app",
        postgresql_where=sa.text("status IN ('submitting', 'open')"),
    )

    op.create_table(
        "recommendation_batch_request",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("payload_hash", sa.Text(), nullable=False),
        sa.Column("compiled_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("set_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_recommendation_batch_request"),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["app.recommendation_batch.id"],
            ondelete="CASCADE",
            name="fk_recommendation_batch_request_batch",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app.user.id"],
            ondelete="CASCADE",
            name="fk_recommendation_batch_request_user",
        ),
        sa.ForeignKeyConstraint(
            ["set_id"],
            ["app.user_recommendation_set.id"],
            ondelete="SET NULL",
            name="fk_recommendation_batch_request_set",
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'answered', 'superseded', 'failed', 'unanswered', "
            "'unbelievable')",
            name="ck_recommendation_batch_request_state",
        ),
        sa.UniqueConstraint(
            "batch_id", "user_id", name="uq_recommendation_batch_request_batch_user"
        ),
        schema="app",
    )
    op.create_index(
        "ix_recommendation_batch_request_user_id",
        "recommendation_batch_request",
        ["user_id"],
        schema="app",
    )


def downgrade() -> None:
    op.drop_table("recommendation_batch_request", schema="app")
    op.drop_table("recommendation_batch", schema="app")
