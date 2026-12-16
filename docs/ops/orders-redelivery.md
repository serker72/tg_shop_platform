# Повторная выдача заказов (task-10 §7, orders.redeliver)

Фоновая scheduler-задача `orders.redeliver` (`app/modules/orders/tasks.py`,
`bot_worker`, период `ORDERS_REDELIVERY_POLL_SECONDS`, default 300 с) доносит медиа
оплаченных, но не выданных заказов: скан `status='PAID' AND delivered_at IS NULL AND
delivery_attempts < 10 AND created_at < now() - 300 с` (grace против гонки с
UI-выдачей `buy_confirm`), ORDER BY created_at. Успешная выдача в UI ставит
`orders.delivered_at`; миграция `orders_redelivery` backfill-ит исторические заказы
`delivered_at = created_at`.

## Бюджет пасса и RetryAfter (fix-волна 2)

Фактический ограничитель длительности пасса — **жёсткий дедлайн**
`REDELIVERY_PASS_BUDGET_SECONDS=540`: проверяется между заказами И перед каждым
`storage.get`, каждым Telegram send и каждым сном внутри циклов файлов/попыток.
Многофайловый заказ, пересёкший дедлайн, abort-ится как транзиентный сбой пасса
(уже отправленные файлы остаются отправленными — at-least-once); попытка не
инкрементится сверх первой отправки за проход. `TelegramRetryAfter` спится только
до `REDELIVERY_RETRY_AFTER_MAX_SECONDS=30` и только в рамках дедлайна; больше —
сбой пасса без сна, ретрай следующим слотом (политика mailings). Дедлайн + bounded
sleep держат любой пассаж под lock TTL 600 с (`Schedule.every(300)`);
`REDELIVERY_BATCH_LIMIT=6` — только knob пропускной способности, не доказательство
бюджета.

## Анти-голодание: окно скана и skip-маркеры (fix-волна 2)

Скан читает увеличенное окно `REDELIVERY_SCAN_WINDOW=50` по created_at, затем
фильтрует заказы с Redis-маркером `order:redeliver:skip:<order_id>` и обрабатывает
до `REDELIVERY_BATCH_LIMIT=6` немаркированных — «застрявшая» голова не блокирует
хвост. Маркер ставится (`SETNX EX 1800`, только Redis, кросс-воркерно) в двух
случаях: skip (нет Customer / активного ShopBot) и транзиентный abort с нулём
отправок (в т.ч. `StorageUnavailableError` до первой отправки). Заказ с сожжённой
попыткой (частичные отправки) НЕ маркируется — у него приоритет и прогресс через
cap. Ошибка Redis при чтении/записи маркера — fail-open (warning
`order_redelivery_skip_marker_failed`, поведение как без маркеров).

## Семантика attempts

Customer/активный ShopBot резолвятся первыми — skip не жжёт попытку.
`delivery_attempts` инкрементится атомарным
`UPDATE ... +1 WHERE delivered_at IS NULL RETURNING` ровно один раз за проход, в
момент первой фактической отправки Telegram; skip и zero-send транзиент cap не
жгут. Перманентные per-file ошибки (`StorageObjectNotFoundError`,
`TelegramBadRequest`) — пропуск файла без ретрая; если транзиентных сбоев не
осталось, заказ помечается выданным с финальным error-логом
`order_redelivery_permanent_files_failed` (до cap не доводится). Частичная
транзиентная неудача — 1 attempt за проход, следующий слот переотправляет всё
(at-least-once: редкий дубль допустим).

## Runbook

- **Алерт `OrderRedeliveryAttemptsExhausted`** (Loki ruler,
  `ops/observability/loki/rules/orders-redelivery.yml`): заказ исчерпал 10 попыток
  выдачи и выпал из скана. Найти `order_id` в Loki:
  `{service="bot_worker"} |= "order_redelivery_attempts_exhausted"`; посмотреть
  предшествующие `order_redelivery_attempt_failed` / `order_redelivery_file_transient`
  (причина: сеть/Telegram/storage). После устранения причины выдать заказ вручную
  (медиа единиц `order_items` через StorageService) либо разрешить повторный скан:
  `UPDATE orders SET delivery_attempts = 0 WHERE id = '<order_id>'` (delivered_at
  остаётся NULL; задача переотправит на следующем слоте). Дубль отправки клиенту
  допустим (at-least-once), деньги не двигаются — заказ уже PAID.
- **Заказы «застряли» без алерта**: проверить `order_redelivery_skipped` (нет
  активного бота тенанта — реактивировать бота) и `order_redelivery_storage_unavailable`
  (MinIO/S3 недоступен — проверить storage). Попытки при этом не растут; заказ
  получает skip-маркер и повторяется после истечения TTL маркера (до 30 мин) либо
  сразу, если маркер не поставлен (Redis down). После восстановления причины
  доносится автоматически; для немедленного повтора удалить маркер:
  `DEL order:redeliver:skip:<order_id>`.
- **Перманентно битые файлы**: `order_redelivery_permanent_files_failed` (error) —
  заказ помечен выданным, но часть файлов клиент не получил; ключи в поле `keys`.
  Восстановить объекты в storage и связаться с покупателем вручную; автоматического
  ретрая нет (объект отсутствует/Telegram отверг файл).
- **Дедлайн пасса**: `order_redelivery_pass_budget_exhausted` — пассаж упёрся в
  бюджет 540 с, остаток заказов переносится на следующий слот (не ошибка).
- Логи (сверено с кодом): `order_redelivery_skipped`,
  `order_redelivery_storage_unavailable`, `order_redelivery_file_permanent`,
  `order_redelivery_file_transient`, `order_redelivery_attempt_failed`,
  `order_redelivery_attempts_exhausted`, `order_redelivery_permanent_files_failed`,
  `order_redelivery_pass_budget_exhausted`, `order_redelivery_skip_marker_failed`,
  `order_redelivery_failed` (необработанное исключение заказа в пассе),
  `scheduled_task_done{task=orders.redeliver}`, `scheduled_task_failed`.
  Смежные документы: `docs/ops/mailings.md` (DLQ-паттерн рассылок),
  `docs/ops/observability.md` (Loki ruler).

## Как воспроизвести сбой выдачи (и что делать при нём)

- **Штатный способ** — испортить в MinIO объект ОДНОЙ единицы покупаемого
  товара (ключ — `product_items.media->files[].key`): переименовать или удалить
  объект, затем купить товар. Покупка завершается (деньги списаны, заказ
  `PAID`), клиент получает «Оплата прошла, но товар не доставлен…», у заказа
  `delivered_at IS NULL`, в логах — ошибка отправки при покупке и события
  `order_redelivery_*`. После восстановления объекта (вернуть имя/объект)
  задача `orders.redeliver` доносит файл сама: скан берёт заказы старше
  5 мин (`REDELIVERY_GRACE_SECONDS = 300`), окно 50, до 6 заказов за пасс.
  Если объект не восстановить — файл перманентно битый: заказ помечается
  выданным (`order_redelivery_permanent_files_failed`), клиенту пишут вручную.
- **Альтернатива — остановить MinIO** на время покупки: отправка падает с
  транзиентной ошибкой ДО первой отправки (zero-send) — попытка не сгорает, заказ
  получает skip-маркер `order:redeliver:skip:<order_id>` (SETNX, TTL 1800 с) и
  повторяется после истечения TTL (до 30 мин). Немедленный повтор после
  восстановления MinIO — `DEL order:redeliver:skip:<order_id>` в Redis.

## Известные пределы дизайна (осознанные)

- **Redis down → fail-open**: маркеры не читаются/не пишутся, поведение как до
  fix-2 — «застрявшая» голова может голодать хвост на время простоя Redis.
- **Окно 50**: если промаркированных голов больше 50, хвост глубже окна не виден
  до истечения TTL маркеров.
- **Ожидание TTL маркера**: заказ с zero-send транзиентом после устранения причины
  ждёт до 30 мин (TTL 1800 с); немедленный повтор — удалить маркер вручную.
