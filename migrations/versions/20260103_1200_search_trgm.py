"""task-01h: pg_trgm + GIN trigram indexes for the storefront text search.

The search predicate (``app/modules/catalog/service_storefront.py``) matches the VALUES of
the localized JSONB columns (``jsonb_each_text``) so that a JSON key such as ``"ru"`` never
matches the whole catalogue. Postgres cannot build a plain expression index over
``jsonb_each_text`` in a ``WHERE`` of the outer query, but it can index the same values
through an IMMUTABLE helper: ``catalog.search_text(product_id)`` concatenates the values of
``name_i18n`` and ``description_i18n``. The predicate uses that helper (``position``-free:
``search_text(name) ILIKE '%q%'`` is equivalent to ``EXISTS (jsonb_each_text ... ILIKE)`` for
the substring semantics we need), and these GIN indexes serve it.

Idempotent (``IF NOT EXISTS``) because the migration ring tests re-apply the revision over
existing data. Downgrade drops the indexes and the function; the extension is kept (it may
be used elsewhere and is cheap).
"""

from alembic import op

revision = "20260103_1200_search_trgm"
down_revision = "20260102_1200_subcategory_media"
branch_labels = None
depends_on = None

_SEARCH_TEXT_FN = """
CREATE OR REPLACE FUNCTION catalog_search_text(name jsonb, description jsonb)
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT coalesce(
        (SELECT string_agg(value, ' ')
         FROM (
             SELECT value FROM jsonb_each_text(
                 CASE WHEN jsonb_typeof(name) = 'object' THEN name ELSE '{}'::jsonb END)
             UNION ALL
             SELECT value FROM jsonb_each_text(
                 CASE WHEN jsonb_typeof(description) = 'object' THEN description ELSE '{}'::jsonb END)
         ) v),
        '')
$$
"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(_SEARCH_TEXT_FN)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_products_search_text_gin "
        "ON products USING gin (catalog_search_text(name_i18n, description_i18n) gin_trgm_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_products_search_text_gin")
    op.execute("DROP FUNCTION IF EXISTS catalog_search_text(jsonb, jsonb)")
