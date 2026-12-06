# Повторная выдача заказов (task-10 §7, orders.redeliver)

Фоновая scheduler-задача `orders.redeliver` (`app/modules/orders/tasks.py`,
`bot_worker`, период `ORDERS_REDELIVERY_POLL_SECONDS`, default 300 с) доносит медиа
оплаченных, но не выданных заказов: скан `status='PAID' AND delivered_at IS NULL AND
delivery_attempts < 10 AND created_at < now() - 300 с` (grace против гонки с
UI-выдачей `buy_confirm`), батч `REDELIVERY_BATCH_LIMIT=6` ORDER BY created_at.
Успешная выдача в UI ставит `orders.delivered_at`; миграция `orders_redelivery`
backfill-ит исторические заказы `delivered_at = created_at`.

Политика попытки (fix-волна 1): Customer/активный ShopBot резолвятся первыми — skip
не жжёт попытку; `delivery_attempts` инкрементится атомарным
`UPDATE ... +1 WHERE delivered_at IS NULL RETURNING` ровно один раз за проход, в
момент первой фактической отправки Telegram. `StorageUnavailableError` — transient:
заказ пропускается до следующего слота без инкремента (если отправок ещё не было).
Перманентные per-file ошибки (`StorageObjectNotFoundError`, `TelegramBadRequest`) —
пропуск файла; если транзиентных сбоев не осталось, заказ помечается выданным с
финальным error-логом `order_redelivery_permanent_files_failed` (до cap не доводится).
`TelegramRetryAfter` спится только до `REDELIVERY_RETRY_AFTER_MAX_SECONDS=30`;
больше — сбой пасса, ретрай следующим слотом. Худший пассаж 6×3×30=540 с плюс
жёсткий бюджет `REDELIVERY_PASS_BUDGET_SECONDS=540` — под lock TTL 600 с
(`Schedule.every(300)`). Семантика at-least-once: редкий дубль допустим.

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
  (MinIO/S3 недоступен — проверить storage). Попытки при этом не растут, заказ
  остаётся в скане и доносится автоматически после восстановления.
- **Перманентно битые файлы**: `order_redelivery_permanent_files_failed` (error) —
  заказ помечен выданным, но часть файлов клиент не получил; ключи в поле `keys`.
  Восстановить объекты в storage и связаться с покупателем вручную; автоматического
  ретрая нет (объект отсутствует/Telegram отверг файл).
- Логи: `order_redelivery_skipped`, `order_redelivery_storage_unavailable`,
  `order_redelivery_file_permanent`, `order_redelivery_file_transient`,
  `order_redelivery_attempt_failed`, `order_redelivery_attempts_exhausted`,
  `order_redelivery_permanent_files_failed`, `order_redelivery_pass_budget_exhausted`,
  `scheduled_task_done{task=orders.redeliver}`. Смежные документы:
  `docs/ops/mailings.md` (DLQ-паттерн рассылок), `docs/ops/observability.md` (Loki ruler).
