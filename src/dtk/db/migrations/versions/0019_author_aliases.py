"""Author aliases: one side account linked to a main account.

Kept as its own table so the content rows keep the account that published
them; merging is a read-time fact. A link therefore never rewrites the
archive and can be removed without losing which account a post belonged to.

Revision ID: 0019
Revises: 0018
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "author_aliases",
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("alias_uid", sa.Text(), nullable=False),
        sa.Column("main_uid", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("alias_uid <> main_uid", name="ck_author_aliases_distinct"),
        sa.ForeignKeyConstraint(
            ["platform", "alias_uid"],
            ["archived_authors.platform", "archived_authors.uid"],
            name="fk_author_aliases_alias",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["platform", "main_uid"],
            ["archived_authors.platform", "archived_authors.uid"],
            name="fk_author_aliases_main",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("platform", "alias_uid"),
    )
    op.create_index("ix_author_aliases_main", "author_aliases", ["platform", "main_uid"])


def downgrade() -> None:
    op.drop_index("ix_author_aliases_main", table_name="author_aliases")
    op.drop_table("author_aliases")
