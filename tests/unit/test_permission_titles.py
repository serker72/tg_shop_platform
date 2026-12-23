"""Permission titles of the Master Bot cover every seeded slug (glossary: «Позиция» / «Товар»)."""

from app.modules.iam.permissions import SEED_PERMISSIONS
from app.modules.iam.presentation.tg_master.roles import PERMISSION_NAMES


def test_presentation_permission_names_cover_the_seed_catalogue() -> None:
    assert set(PERMISSION_NAMES) == {slug for slug, _ in SEED_PERMISSIONS}
    assert len(PERMISSION_NAMES) == len(SEED_PERMISSIONS)
    assert all(name for name in PERMISSION_NAMES.values())
    assert PERMISSION_NAMES["products.restock"] == "Загрузка / пополнение товаров"
