# Каталог Master Bot: загрузка единиц и альбомы (task-06, task-04 финальной волны)

Админка каталога (`app/modules/catalog/presentation/tg_master/`): путь оператора —
«Каталог → Товары → карточка товара → Единицы → ➕ Загрузить». Окно загрузки принимает
одно фото/видео или альбом (все части — одной группой); одна загрузка = одна товарная
единица (`product_items`) с N файлами в `media->files[]` (MinIO). Лимит — 10 МБ на часть.

## Отказы окна загрузки (конвенция отказов — см. [design-plan.md](../design-plan.md))

- Текст вместо медиа → notice «Нужно фото или видео.» + reply на сообщение (task-01, BF3).
- Неподдерживаемый тип (документ/кружок), `file_size` > 10 МБ, сбой download, размер после
  download > 10 МБ → notice + reply; причина логируется info
  `catalog_item_upload_rejected` (reason: `unsupported_content_type`, `file_size_over_limit`,
  `download_failed`, `downloaded_size_over_limit`; content_type, file_size, downloaded, actor,
  tenant_id). Сообщение оператора в этих ветках НЕ удаляется (возможен reply).
- Сбой download одиночного медиа → warning `catalog_item_download_failed`.

## Альбомы (F7 + F8, вариант A — `AlbumPartMiddleware`)

Механизм: UPDATE-level outer middleware в `app/entrypoints/master_bot/app.py`
(регистрируется ДО `setup_dialogs`, то же — в тестовом харнессе `_master_bot_env.py`).

- **Все части альбома буферизуются по приходе** (`(file_id, kind, size)`), без скачивания:
  первая часть — «владелец», идёт в окно загрузки и ждёт остальные; части 2..N
  перехватывает middleware (удаляет сообщение, аппендит часть, в диалог не входят).
  Скачивание — в момент flush, файлы сортируются по `message_id` (порядок альбома).
- Тайминги: `ALBUM_DELAY_SECONDS = 1` (пауза без новых частей), `ALBUM_MAX_SECONDS = 5`
  (максимум от первой части). Flush идёт при живом `DialogManager` (никаких `create_task`
  с manager), успешная загрузка → `switch_to(ItemsSG.list)`.
- Побочный эффект (принят владельцем): пока владелец ждёт части (≤1–5 с), клики того же
  чата встают в очередь и выполняются после flush; выход из окна / `/start` во время
  загрузки выполняется после flush (cleanup-хуки не выселяют живого владельца).
- **Второй альбом, отправленный во время загрузки первого, остаётся в чате нетронутым**
  (info `catalog_album_busy_skipped`): отправьте его после переключения в окно загрузки.
- Отказ целиком: любая часть > 10 МБ → `catalog_album_refused` (`reason=media_too_large`),
  notice «Файл слишком большой (до 10 МБ).»; сбой download части → «Не удалось скачать
  альбом из Telegram. Отправьте его ещё раз.»; иное исключение → error
  `catalog_album_flush_failed` + «Не удалось загрузить альбом. Повторите ещё раз.» (не молчит).
- Владелец без доступа к тенанту (DomainError до flush) → группа закрывается, части
  consumed, notice отказа.
- Буферы **process-local**: Master Bot обязан быть одним процессом/репликой.

## События (structlog `master_bot`)

| Событие | Уровень | Смысл |
|---|---|---|
| `catalog_album_flush` | info | альбом залит одной единицей, `parts=N` |
| `catalog_album_flush_failed` | error | неожиданное исключение flush (клиент получил notice) |
| `catalog_album_flush_stale_context` | warning | контекст диалога устарел (`UnknownIntent`) |
| `catalog_album_abandoned` | info | буфер сброшен TTL-защитой до flush |
| `catalog_album_refused` | info | отказ целиком, `reason=media_too_large` |
| `catalog_album_stack_read_failed` | warning | не прочитан стек диалога из FSM (Redis) — апдейт пропущен |
| `catalog_album_busy_skipped` | info | второй альбом во время живого — оставлен в чате |
| `catalog_item_upload_rejected` | info | отказ одиночного медиа с причиной (task-01) |
| `catalog_item_download_failed` | warning | сбой download одиночного медиа/части |

## Кнопки рассылок в каталог (task-10, task-05 финальной волны)

Рассылка покупателю может нести каталогные кнопки category/subcategory/product (шаблоны
«🔘 Кнопки рассылок», снимок в `mailings.buttons_snapshot`). Callback-контракт входа из рассылки:

| Кнопка | callback_data | Действие |
|---|---|---|
| категория | `sf:mc:<hex32>:<page>` (40 Б) | подкатегории категории — НОВЫМ сообщением |
| подкатегория | `sf:ms:<hex32>:<page>` (40 Б) | товары подкатегории — НОВЫМ сообщением |
| товар | `sf:mp:<hex32>` (38 Б) | карточка первого живого размещения — новым сообщением (с медиа) |
| «Назад» | `sf:mb` (5 Б) | удаляет экран входа — нетронутая рассылка снова последняя в чате |

- Рассылка не редактируется и не удаляется; «Назад» глубоких уровней (открытых из экрана входа)
  идёт через `sf:mc`/`sf:ms` и редактирует экран входа на месте; Redis `sf:nav` — как в витрине.
- Шаблон кнопки, удалённый после сохранения черновика, остаётся в снимке как tombstone
  (`dropped: true`): не доставляется, warning `mailing_buttons_dropped` (count, button_ids),
  в отчёте создателю и в карточке рассылки — «Пропущено удалённых кнопок: N.». Невалидная цель
  (удалена/деактивирована) — `mailing_button_skipped`, «Пропущено невалидных кнопок: N.».
- Промпт цели кнопки — «Отправьте ID цели:» (UUID цели; порядок шагов «тип → UUID цели → название»).

## Индикатор очереди модерации (F11)

«Настройки магазина» показывает строку «Ожидает одобрения: N» (неопубликованные AVAILABLE-единицы,
право `stock.manage`); N=0 или нет права — строка скрыта. Ждущие «🕓» единицы при выключении
модерации автоматически НЕ публикуются (решение владельца 1): одобрить через
«Каталог → Очередь одобрения» или «Одобрить» в карточке единицы.

Смежные документы: [tenant-log-streams.md](tenant-log-streams.md) (поток catalog — сообщение на
пакет загрузки), [mailings.md](mailings.md) (кнопки рассылок в каталог), [orders-redelivery.md](orders-redelivery.md).
