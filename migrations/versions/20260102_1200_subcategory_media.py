"""task-01g: ``subcategories.media`` JSONB (StorageService references, key only).

The card photo of a subcategory lives in MinIO/S3; the DB column keeps the object key
(``{"card_photo": key}``) like ``products.media``. Nullable-safe: NOT NULL with an empty
JSON object default, exactly as ``products.media``.

Revision ID: 20260102_1200_subcategory_media
Revises: rbac_shop_management
Create Date: 2026-01-02 12:00:00.000000
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "20260102_1200_subcategory_media"
down_revision = "rbac_shop_management"
branch_labels = None
depends_on = None


def _has_media_column() -> bool:
    """Integration tests imitate a rollback by rewinding ``alembic_version`` WITHOUT reverting
    the data (task-01f lesson); the revision must tolerate its own column already present."""
    bind = op.get_bind()
    return any(col["name"] == "media" for col in sa.inspect(bind).get_columns("subcategories"))


def upgrade() -> None:
    if _has_media_column():
        return
    op.add_column(
        "subcategories",
        sa.Column(
            "media",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    if _has_media_column():
        op.drop_column("subcategories", "media")
