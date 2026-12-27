"""Record Douyin stories, and the app device that fetches them.

Douyin serves 24-hour stories only to its app: the web detail endpoint
answers an empty ``aweme_detail`` with ``story_25_filter`` in the filter list.
The app endpoint that lists an author's stories keys on their numeric account
id (``to_uid``), which nothing else in the archive used, and needs a device
registered with ``service/2/device_register`` so the request looks like one
app install. This adds the two columns and the one-row-per-platform device
table those need; no existing row changes meaning.

Revision ID: 0018
Revises: 0017
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "archived_contents",
        sa.Column("is_story", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "archived_authors",
        sa.Column("numeric_uid", sa.Text(), nullable=True),
    )
    op.create_table(
        "story_devices",
        sa.Column("platform", sa.Text(), primary_key=True),
        sa.Column("device_id", sa.Text(), nullable=False),
        sa.Column("iid", sa.Text(), nullable=False),
        sa.Column("cdid", sa.Text(), nullable=False),
        sa.Column("openudid", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("story_devices")
    op.drop_column("archived_authors", "numeric_uid")
    op.drop_column("archived_contents", "is_story")
