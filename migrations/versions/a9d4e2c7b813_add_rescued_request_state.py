"""add the rescued request state (NEU-2563)

`docs/specs/NEU-2563-run-the-synchronous-side-through-the-bounded-pool.md` §3.

Collect's rescue makes one real-time call for a request its batch did not
settle. A request it dealt with is `rescued`, so the table still says which sets
were paid for at which price. A failed rescue ends in the existing `failed`, and
a user who no longer needs a call in the existing `superseded`.

Widening a check constraint is a drop and a create. The table holds one row per
user per week, so no `NOT VALID` step is needed. The downgrade maps `rescued` to
`answered` before it narrows the constraint.

It also turns every JSON `null` in `compiled_payload` into SQL NULL. Before
this revision the model's JSONB column wrote Python `None` as JSON `null`, so a
cleared payload still matched `IS NOT NULL`, which is what "rescuable" reads.
The model now sets `none_as_null`; this repairs rows written before it. Not
undone by the downgrade: SQL NULL is what those rows always meant.

The CHECK list is written out here, in `app/models.py`, and as a tuple in
`app/repos/recommendation_batch_repo.py`; edit all three together.

Revision ID: a9d4e2c7b813
Revises: e3a7c41b9d25
Create Date: 2026-11-29 04:00:00.000000+00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "a9d4e2c7b813"
down_revision: str | None = "e3a7c41b9d25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "recommendation_batch_request"
_NAME = "ck_recommendation_batch_request_state"
_SIX = "'pending', 'answered', 'superseded', 'failed', 'unanswered', 'unbelievable'"


def upgrade() -> None:
    op.execute(
        f"UPDATE app.{_TABLE} SET compiled_payload = NULL WHERE compiled_payload = 'null'::jsonb"
    )
    op.drop_constraint(_NAME, _TABLE, schema="app", type_="check")
    op.create_check_constraint(_NAME, _TABLE, f"state IN ({_SIX}, 'rescued')", schema="app")


def downgrade() -> None:
    op.execute(f"UPDATE app.{_TABLE} SET state = 'answered' WHERE state = 'rescued'")
    op.drop_constraint(_NAME, _TABLE, schema="app", type_="check")
    op.create_check_constraint(_NAME, _TABLE, f"state IN ({_SIX})", schema="app")
