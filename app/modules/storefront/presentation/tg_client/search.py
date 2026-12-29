"""task-01h: the catalog search query lives in shared_kernel (one source for the SQL
predicate and the client bot); this module re-exports it for the presentation layer."""

from app.shared_kernel.domain.catalog_query import (
    MAX_SEARCH_QUERY_LEN,
    CatalogQuery,
    parse_catalog_query,
)

__all__ = ["CatalogQuery", "MAX_SEARCH_QUERY_LEN", "parse_catalog_query"]
