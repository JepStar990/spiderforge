"""quarantine unique per (site_slug, url): re-quarantines upsert

Revision ID: 7f4e9c1d2b3a
Revises: 5b1c9d2e8a4f
Create Date: 2026-12-20 20:00:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "7f4e9c1d2b3a"
down_revision = "5b1c9d2e8a4f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Collapse historical duplicates (e.g. wiki-ontd refresh re-churn:
    # 171k rows / 4.8k distinct URLs), keeping the latest row per URL.
    op.execute(
        "DELETE FROM quarantine "
        "WHERE id NOT IN (SELECT max(id) FROM quarantine GROUP BY site_slug, url)"
    )
    op.create_unique_constraint(
        "uq_quarantine_url", "quarantine", ["site_slug", "url"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_quarantine_url", "quarantine", type_="unique")
