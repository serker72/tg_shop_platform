# Рассылки покупателям (task 13b, R-II.19 / S-II.18)

Внутренние рассылки магазина от бота магазина. Панель: карточка магазина →
«🔘 Кнопки рассылок» / «📨 Рассылки» (право `mailings.manage`, tenant-scoped; серверная
проверка в каждом handler). Запуск атомарен: snapshot кнопок + заморозка получателей
(`PENDING`) + `QUEUED` + команда в общем transactional outbox в одной SQL-транзакции.

## Поток запуска

1. `MailingService.launch` одной транзакцией: обновляет `buttons_snapshot` из текущих
   шаблонов, создаёт `mailing_deliveries` со статусом `PENDING` для всех активных
   покупателей тенанта (R4-а — заморозка получателей на момент launch),
   `total_recipients = count(PENDING)`, статус `QUEUED`, команда в `outbox_messages`
   (`queue="bot.mailings"`, `idempotency_key=mailing_id`). Повторный запуск не дублирует.
2. `SharedOutboxRelay` публикует команду в durable shared-очередь `bot.mailings`
   (не fanout; competing consumers — одну рассылку обрабатывает одна реплика).
3. Consumer `app/entrypoints/bot_worker/mailings.py` регистрируется до `broker.start()`
   и **не** зависит от гейта `bot_runtime`.

## Claim и восстановление (R2-а)

- Захват: условный `UPDATE mailings SET status='RUNNING', claimed_at=now() WHERE
  status='QUEUED' OR (status='RUNNING' AND claimed_at протух > CLAIM_TTL_SECONDS=120с)
  RETURNING`. Чужой живой claim не отбирается — команда no-op (ack).
- Heartbeat `claimed_at` каждый батч; после краша реплика переподхватывает рассылку по
  истечении TTL (без janitor). При bounded requeue claim сбрасывается (`claimed_at=NULL`),
  чтобы повторный захват не ждал TTL.
- Получатели итерируются из `PENDING` (не из live-таблицы `customers`): добавленный после
  launch покупатель не получает, деактивированный — остаётся в заморозке.

## Очереди и DLQ

- `bot.mailings` — durable, classic, `x-dead-letter-exchange=""`,
  `x-dead-letter-routing-key=bot.mailings.dlq`.
- `bot.mailings.dlq` — durable, объявляется до старта брокера. Некорректный payload
  отклоняется без requeue (`RejectMessage`) → DLQ.
- Transient-исключения (сеть / `TelegramServerError` / `RestartingTelegram` / storage /
  Redis / БД) → **bounded requeue**: команда переиздаётся с заголовком
  `x-mailing-attempt` (cap `TRANSIENT_MAX_ATTEMPTS=3`); после cap остаток `PENDING` →
  `FAILED`, рассылка `FAILED` + отчёт создателю. Неясный исход сети **не** помечается
  `SENT`. Инфраструктурное исключение вне send (storage.get до цикла, БД) — та же политика,
  не вечный `RUNNING`.

## Доставка

- Отправитель фиксирован при создании (`mailings.bot_id`, T3-а): отдельная `Bot`-сессия с
  расшифрованным токеном и прокси бота (`build_bot_session`, `TENANTS_USE_PROXY`); сессия
  закрывается после обработки. SendMessage не конфликтует с polling (409 только при
  параллельном getUpdates).
- Короткие транзакции (F9): чтение батча и запись deliveries/deactivation — отдельные
  commit; DB-транзакция не держится через сетевой send.
- Кнопки (F19): из `buttons_snapshot` в боевую рассылку идут `link` (URL) и каталогные
  category/subcategory/product — коллбэки `sf:mc:`/`sf:ms:`/`sf:mp:` (тип → UUID цели);
  вход из рассылки клиентский бот рендерит НОВЫМ сообщением (рассылка не редактируется),
  «Назад» экрана входа — `sf:mb`. Удалённый шаблон (tombstone) и невалидная цель не
  доставляются («Пропущено удалённых/невалидных кнопок: N.» в отчёте). Полный контракт —
  `docs/ops/master-bot-catalog.md`, раздел «Кнопки рассылок в каталог». Заглушки
  `preview_btn:{type}:{target}` (`show_alert=True`) — только в UI шаблонов «Кнопки
  рассылок» (предпросмотр цели), не в боевой рассылке.

## Лимитер (R2-а)

`MailingRateLimiter` — распределённый **sliding window** на атомарном Lua (паттерн
`redis_scripts.py`): sorted set на `telegram_bot_id`, `ZREMRANGEBYSCORE` + `ZCARD`; под
лимитом — `ZADD`, иначе скрипт возвращает ожидание до выхода старейшей записи из окна.
Атомарно между репликами. `MAILING_RATE_PER_SECOND` (default 20) — устойчивая скорость;
окно допускает короткий burst до лимита (оговорка: пиковая мгновенная скорость может
кратковременно достигать лимита, sustained — не выше). Redis down = transient-политика.

## Классификация ошибок

| Исход | Действие |
|---|---|
| Успех | delivery `SENT` + `sent_at` |
| `TelegramRetryAfter` | пауза `retry_after`, повтор; cap `RETRY_AFTER_MAX_ATTEMPTS=3` → `FAILED` (F11) |
| `TelegramForbiddenError` с «bot was blocked by the user» / «user is deactivated» | delivery `BLOCKED`, `customers.is_active=false` (R1-а); `/start` реактивирует |
| прочие `TelegramForbiddenError` (403) | delivery `FAILED` **без** деактивации |
| прочие `TelegramBadRequest` | delivery `FAILED` без деактивации |
| `TelegramUnauthorizedError` (invalid token) | остаток `PENDING` → `FAILED`, рассылка `FAILED` + `finished_at`, фатально |
| transient (сеть/server/storage/Redis/БД) | bounded requeue (cap 3); неясный исход не `SENT`; после cap рассылка `FAILED` |

Идемпотентность: `UNIQUE(mailing_id, customer_id)`; settle только `PENDING` → терминал
(повтор не перезаписывает терминал и не раздувает счётчики). Счётчики агрегируются из
`mailing_deliveries`. Терминал: `COMPLETED` (или `FAILED`) + `finished_at`.

## Медиа

- Создание: сотрудник шлёт медиа в Master Bot; UI pre-check `file_size ≤ 20 МБ` (лимит Bot
  API getFile, R5-а) до download; байты `StorageService.save("mailings/<tenant>/<mailing>/<filename>")`
  **вне** DB-транзакции (компенсация delete при rollback, F16); ключ в `mailings.media_ref`.
  Сервисные лимиты: photo ≤ 10 МБ, video/animation/document ≤ 50 МБ.
- Доставка: `StorageService.get(media_ref)` → `BufferedInputFile` от имени бота магазина;
  `file_id` первой успешной отправки кэшируется на (батч, бот); при сбое первой отправки
  кэш не отравляется. `file_id` Master Bot боту магазина не передаётся.
- Смена/обнуление медиа: best-effort delete старого объекта после commit (F16, сироты MinIO).

## Отчёты (T4-a / R6-а)

После терминального статуса создателю (`created_by` → `users.telegram_user_id`) уходит
прямой send из `bot_worker` через отдельный `Bot(MASTER_BOT_TOKEN, master proxy)`:
отправлено / заблокировано / ошибок из total. Текст через gettext + локаль создателя
(`tenant.default_language_code`, fallback `ru`). Сбой отчёта только логируется
(`mailing_report_failed`) и не роняет consumer. В панели отчёт — карточка рассылки
(история newest-first).

## Метрики и алерты (R3-а)

- `mailings_total{result=COMPLETED|FAILED}` — терминальные исходы рассылок.
- `mailing_send_errors_total{reason=blocked|forbidden_other|bad_request|retry_after_exhausted|invalid_token|transient}`.
- Алерты: `MailingsFailing` (рост FAILED за 15м), `MailingSendErrorsTransient` (рост
  transient за 15м). Подтверждение — Prometheus API + promtool (`make test-alerts`).

## Конфигурация

| Переменная | Default | Назначение |
|---|---|---|
| `MAILING_BATCH_SIZE` | 100 | получателей на батч (короткие транзакции, scope file_id-кэша) |
| `MAILING_RATE_PER_SECOND` | 20 | устойчивый лимит отправок на бота (sliding window) |

Секция `MailingSettings` (`app/core/config.py`), не секреты. Смежные документы:
`docs/ops/bot-runtime.md` (прокси, сессии ботов).

## Runbook

- **DLQ**: `rabbitmqctl list_queues name messages | grep bot.mailings` (или management UI).
  Разбор `bot.mailings.dlq`: проверить payload/логи `mailing_*`; после исправления вернуть
  сообщение в `bot.mailings` (shovel/manual republish). Poison payload (нет `mailing_id`)
  не обрабатывается автоматически.
- **Зависшая RUNNING**: claim-heartbeat протухает за 120с — следующая команда/реплика
  переподхватит по TTL (re-claim). `QUEUED` без команды — проверить `outbox_messages`
  (`queue='bot.mailings'`) и relay. Не запускать janitor: восстановление по TTL.
- **Повторная доставка команды**: безопасна для уже терминальных получателей (settle только
  `PENDING`), но **не** для незавершённых `PENDING` при неясном сетевом исходе — возможен
  повторный send (exactly-once Telegram не обещается). Счётчики от повтора не растут.
- Логи: `mailing_queued`, `mailing_claim_skipped`, `mailing_finished`, `mailing_retry_after`,
  `mailing_transient_requeue`, `mailing_transient_exhausted`, `mailing_invalid_token`,
  `mailing_report_failed`.
