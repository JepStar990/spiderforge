"""stable_key on records: entity identity across URL changes

Revision ID: 3a9c7d1e5b2f
Revises: d0e774ff6d5a
Create Date: 2026-11-21 17:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "3a9c7d1e5b2f"
down_revision = "d0e774ff6d5a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "records", sa.Column("stable_key", sa.String(length=256), nullable=True)
    )
    op.create_index(
        op.f("ix_records_stable_key"), "records", ["stable_key"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_records_stable_key"), table_name="records")
    op.drop_column("records", "stable_key")
