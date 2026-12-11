"""raw_pages: retain fetched bodies for retroactive re-extraction

Revision ID: 5b1c9d2e8a4f
Revises: 3a9c7d1e5b2f
Create Date: 2026-12-11 09:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "5b1c9d2e8a4f"
down_revision = "3a9c7d1e5b2f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "raw_pages",
        sa.Column("id", sa.Integer(), nullable=False, autoincrement=True),
        sa.Column("site_slug", sa.String(length=64), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("content_type", sa.String(length=128), nullable=True),
        sa.Column("body_size", sa.Integer(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("url", "content_hash", name="uq_raw_page_version"),
    )
    op.create_index(
        op.f("ix_raw_pages_site_slug"), "raw_pages", ["site_slug"], unique=False
    )
    op.create_index(op.f("ix_raw_pages_url"), "raw_pages", ["url"], unique=False)
    op.create_index(
        op.f("ix_raw_pages_fetched_at"), "raw_pages", ["fetched_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_raw_pages_fetched_at"), table_name="raw_pages")
    op.drop_index(op.f("ix_raw_pages_url"), table_name="raw_pages")
    op.drop_index(op.f("ix_raw_pages_site_slug"), table_name="raw_pages")
    op.drop_table("raw_pages")
