# Лог-каналы магазина: 3 Telegram-потока событий (milestone III, tenant-log-streams)

Каждый магазин может получать свои события в три отдельных чата (группы, каналы или темы
форума) через **сервис-бот логов** платформы (`LOG_BOT_TOKEN`): покупки/пополнения, изменения
каталога и стока, операции персонала. Панель: карточка магазина → «📋 Лог-каналы» (право
`tenants.manage`, глобальное; серверная проверка в каждом окне). Бизнес-обработчики только
публикуют событие в transactional outbox — никакой синхронной отправки в Telegram внутри
транзакции покупки или загрузки стока.

## Потоки и события

| Поток | События (`type` конверта) |
|---|---|
| `clients` — «Клиенты» | `purchase` (номер покупки клиента включая текущую, товар, количество, сумма, баланс), `topup` (провайдер, сумма, баланс, txid) |
| `catalog` — «Каталог» | `catalog_change` (вкл/выкл, создание, правка…), `stock_upload` (единиц, медиа), `stock_item_change` (одобрение/отклонение/правка/архив) |
| `ops` — «Операции» | `settings_change`, `role_change`, `staff_change`, `balance_adjustment`, `mailing_started`, `mailing_finished` |

### События `settings_change` о модерации

- Локальный флаг модерации магазина (`tenant.requires_moderation`) — одно событие по магазиу,
  флаг которого переключили; повторная установка того же значения — без события.
- Глобальный флаг (`global_requires_moderation`) — по одному событию на каждый **активный**
  (не удалённый) магазин; `changes.global_requires_moderation = {before, after}`,
  `actor_display` — кто переключил, `shop_name` — имя магазина события. Активных магазинов нет —
  событий нет.
- Ошибка записи событий (outbox недоступен и т. п.) не показывается администратору: транзакция
  событий откатывается, пишется warning `global_moderation_log_failed` (actor, enabled, error);
  настройка считается сохранённой.

В событии `topup` для Binance `txid` — заявленный клиентом on-chain txid (`Payment.external_id` после `submit_txid`); плейсхолдер `pending:<id>` в лог не попадает.

Настройка — таблица `tenant_log_channels` (одна строка на `(tenant_id, stream)`: `chat_id`,
опциональный `message_thread_id`, `is_enabled`). Контракт события и маршрутизация —
`app/shared_kernel/infrastructure/tenant_log_events.py` (`LogStream` — единственный источник
истины; `TenantLogPublisher.publish` возвращает `False` и не пишет outbox, если у тенанта нет
включённого канала этого потока). Глобальные iam-события (персонал, роли) публикуются по одному
событию на каждый магазин сотрудника из `tenant_moderators`; нет магазина — нет события.

## Настройка

1. Создать сервис-бота у @BotFather (`/newbot`) и скопировать токен.
2. `LOG_BOT_TOKEN=<token>` в `.env` (`make env` доливает ключ идемпотентно, `make env-check`).
   Переменная **опциональна**: пусто → потоки отключены, все сервисы стартуют штатно, консьюмер
   ACK-ает сообщения с предупреждением раз в час, «Тестовая отправка» в Master Bot сообщает
   «Сервис-бот логов не настроен». `.env.test` обнуляет ключ (`make env-test`), секция `APP_SECRETS`
   (`ops/scripts/env_role.sh`). Прокси — как у Master Bot (`MASTER_BOT_USE_PROXY` /
   `MASTER_BOT_PROXY_URL`), отдельных ключей нет. После смены токена — `make up` (compose
   пересоздаст app-контейнеры) либо адресно `docker compose up -d --no-deps --force-recreate
   master_bot bot_worker`: `Settings` читаются на старте процесса, поэтому пересоздавать надо оба
   сервиса; `make build` не нужен (меняется только env). При отклонённом токене повтор логина —
   тоже только после пересоздания.
3. Добавить сервис-бота в группу или канал тенанта: в группу — обычным участником с правом
   отправки, в канал — администратором с правом «Пост сообщений», для отправки в темы форума —
   с правом управления темами.
4. Узнать `chat_id` (например, через @getidsbot; группы/каналы — отрицательные числа вида
   `-100…`) и, если нужен топик, `message_thread_id` (id темы форума — id её первого сообщения).
   Положительный `chat_id` парсер принимает, но это личный чат: сервис-бот логов не может писать
   первым («Тестовая отправка» → Forbidden) — используйте группу или канал.
5. Master Bot → «Магазины» → карточка магазина → «📋 Лог-каналы»: список трёх потоков со
   состоянием (✅ включён / ⛔ выключен — chat_id и «топик #N», ⚪ не настроен). В окне потока:
   «Задать chat_id» (обязателен; очистить нельзя — поток выключается кнопкой «Выключить»),
   «Задать топик» / «Убрать топик» («Убрать топик» и `-` в поле ввода — явный сброс топика, аудит
   пишется), «Включить» / «Выключить», «Тестовая отправка». **Повторный ввод ТОГО ЖЕ chat_id — топик
   сохраняется** (F26, sentinel `UNSET`: без изменений и без аудита); **смена chat_id — сброс топика**
   (id темы относится к старому чату). Изменение chat_id или топика включает поток (осознанно настроенный канал
   считается включённым). При смене chat_id топик сбрасывается (id темы относится к старому чату) —
   задайте его заново при необходимости. Все изменения пишут аудит (`iam.tenant.log_channel_set`,
   `iam.tenant.log_channel_enabled`).
6. «Тестовая отправка» — синхронно из диалога тем же сервис-ботом: сообщение с потоком, магазином
   и временем; работает и для выключенного канала (включённость не меняется). Ошибка Telegram
   показывает описание и подсказку (Forbidden/chat not found → добавить бота в чат с правами;
   thread not found → проверить id темы); канал при ошибке теста **не** выключается. Логин и
   отправка ограничены таймаутом 15 с каждый («Telegram не отвечает, повторите позже»).

## Доставка

1. Бизнес-обработчик в своей транзакции вызывает `TenantLogPublisher.publish(...)` → строка
   `outbox_messages` (`queue="tenant.logs"`, `idempotency_key` события). Для повторяемых событий
   (каталог, сток, настройки, роли, персонал) ключ обязан содержать уникальную компоненту — иначе
   повтор с тем же ключом молча игнорируется (`timer_conflict="ignore"`).
2. `SharedOutboxRelay` публикует конверт в durable-очередь `tenant.logs`
   (`{"v":1,"tenant_id","stream","type","occurred_at","payload":{...}}`, заголовок `x-event-type`).
3. Консьюмер `app/entrypoints/bot_worker/tenant_logs.py` (подписчик с `AckPolicy.REJECT_ON_ERROR`,
   ACK строго после отправки → **at-least-once**: редкий дубль при краше между send и ACK возможен,
   дедупа нет). Выключенный/удалённый канал → ACK без отправки. Пустой `LOG_BOT_TOKEN` → ACK +
   `tenant_log_skipped_no_token` (warning раз в час на процесс). **Порядок**: доставки одного
   потока магазина обрабатываются строго по очереди (`(tenant_id, stream)`-лок — первый `await`
   доставки). Гарантия действует **внутри одного процесса** `bot_worker` (compose — 1 реплика);
   при >1 реплике порядок между репликами не гарантируется (competiting consumers). Медиа грузятся
   из MinIO только после захвата лока, непосредственно перед отправкой.
5. **Soft-deleted магазин** логи не получает: гейт публикации и доставка пропускают каналы, у
   которых `tenants.is_deleted = true`; маршрутизация глобальных iam-событий — только по живым
   магазинам сотрудника.
4. Текст — на языке тенанта (`tenant_settings.default_language_code`; каталог только `ru`), время
   в часовом поясе тенанта последней строкой каждого сообщения. Схема текстов — в `tenant_logs.py`
   (`render_event`), заголовки потоков — `stream_title` («Клиенты» / «Каталог» / «Операции»).

## Лимитер

Per-chat Lua sliding window (`rate_limit.py`): 15 сообщений в минуту на чат, ключ
`log:rate:<chat_id>`, окно 60 с, атомарно между репликами. Токены = фактический размер отправки:
1 за текст, `len(media)` за альбом (переполнение — ожидание без потери). Ожидание изолировано
per-chat (`asyncio.Lock` FIFO): медленный чат не блокирует остальные тенанты.

## Очереди, RetryAfter, повтор и DLQ

Окно повтора (B8): авто-выключение канала фиксируется commit до рассылки уведомлений админам — если
transient-ошибка возникла уже после commit, повтор обработки не откатывает выключение: сообщение
принимается с warning и ACK, DM админам за эту попытку не отправляется.

- `tenant.logs` — durable, classic, `x-dead-letter-exchange=""`,
  `x-dead-letter-routing-key=tenant.logs.dlq`; DLQ объявляется до старта брокера
  (`declare_tenant_log_topology`). Топология — в `app/entrypoints/bot_worker/scheduler.py`.
- `TelegramRetryAfter` — `asyncio.sleep(min(retry_after+1, 120 с))`, суммарно не более 15 минут на
  доставку; исчерпано → транзиентная политика (ниже).
- Транзиент (сеть, `TelegramServerError`, `RestartingTelegram`, Redis, БД, storage, ошибка логина
  сервис-бота, RetryAfter исчерпан) — сообщение переиздаётся в `tenant.logs` с заголовком
  `x-tenant-log-attempt` (+1), оригинал ACK-ается (`NackMessage(requeue=True)` не меняет заголовки);
  3-я неудача → `RejectMessage(requeue=False)` → DLQ (`tenant_log_dead_letter
  reason=transient_exhausted`). Перед каждым повтором — backoff `min(2·2^attempt, 10)` с
  (2 / 4 / 8 с; per-task, другие доставки не ждут); худший случай ≈ 3 × 15 мин + 14 с до DLQ.
  Канал **не** выключается. Транзиентная ошибка внутри авто-выключения (БД уже после
  commit выключения) → тоже повтор, не DLQ; при повторе канал уже выключен → ACK без отправки.
- Невалидный конверт (`v≠1`, неизвестный `stream`/`type`, тип чужого потока) → сразу DLQ
  (`reason=invalid_envelope`). Прочий `TelegramBadRequest` (ошибка конкретного сообщения) → DLQ
  после попыток (`reason=telegram_api_error`), канал не выключается.
- **Невалидный токен** (`LOG_BOT_TOKEN` отклонён Telegram — 401 на `get_me`) → состояние «сервис-бот
  логов не настроен»: каждая доставка ACK-ается без отправки, warning
  `tenant_log_skipped_misconfigured_token` раз в час на процесс, в DLQ **не** идёт, канал не
  выключается. Повтор логина — после исправления токена и перезапуска `bot_worker`.
  `TelegramUnauthorizedError` уже после логина (токен отозван в ходе доставки) → DLQ
  (`reason=telegram_api_error`).
- Медиа стока отсутствует в MinIO (`StorageObjectNotFoundError`) → warning `tenant_log_media_missing`,
  текст отправляется без этого файла (остальные файлы альбома — как есть).
- **Медиа рассылки** (`mailing_started` с `media_ref`/`media_type`: `photo` / `video` / `animation` /
  `document` — каждый через свой метод бота; текст — подписью, если он ≤ 1024 UTF-16-единиц):
  файл читается из MinIO целиком, поэтому один файл ограничен 20 МБ
  (`TENANT_LOG_MEDIA_MAX_BYTES` — защита памяти `bot_worker`): больше — warning
  `tenant_log_media_too_large` и текст без медиа; отсутствует — `tenant_log_media_missing`;
  любая другая ошибка хранилища (таймаут, недоступность — не `StorageObjectNotFoundError`) —
  warning `tenant_log_media_unavailable` и текст без медиа. Событие при этом не падает и не идёт
  в DLQ. Старые события без ключей медиа хранилище не читают.
- **Окно shutdown**: если процесс останавливается между commit авто-выключения канала и личным
  сообщением админам — уведомление не досылается (повтор видит уже выключенный канал → ACK);
  состояние канала видно в карточке магазина → «Лог-каналы». То же окно при transient-ошибке на
  самом `commit()` выключения (in-doubt commit: разрыв соединения) — повтор видит канал уже
  выключенным → ACK без DM; DM не досылается (принято).
- **Shutdown дольше `graceful_timeout` (15 с)**: in-flight доставки не отменяются. Сообщение,
  ждущее `RetryAfter` в момент `aclose()` сессии лог-бота, падает с «Session is closed» → DLQ;
  восстановление — ручной повтор из DLQ (раздел ниже).
- Неизвестное исключение → `REJECT_ON_ERROR` → DLQ. Не-JSON тело (без content-type) падает на
  валидации сигнатуры обработчика (`body: dict`) до его вызова → тот же reject → DLQ
  (бесконечного redelivery нет).

## Классификация ошибок и авто-выключение

| Исход | Действие | Канал |
|---|---|---|
| `TelegramForbiddenError` (бот исключён, нет прав) | `TenantLogChannelService.disable_by_system` + уведомление админам + ACK | выключен |
| `TelegramBadRequest` «chat not found» / «message thread not found» | то же | выключен |
| сеть / сервер / Redis / БД / storage | повтор (backoff 2/4/8 с) с attempt-header ≤3 → DLQ | включён |
| 401 на `get_me` (невалидный токен) | ACK-skip + warning раз/час | включён |
| RetryAfter | ожидание ≤15 мин → повтор | включён |

Авто-выключение — **только** на permanent-ошибках. Уведомление — личное сообщение через
Master Bot всем активным держателям `tenants.manage` (роль `admin` + суперпользователи,
подтверждённые `PermissionService.check`): поток, магазин, причина, «настройте канал в карточке
магазина → Лог-каналы». Сбой уведомления только логируется (`tenant_log_admin_notify_failed`).
После исправления чата включите поток вручную («Включить») — авто-включения нет.

## Медиа

Только `stock_upload`: ключи `media_keys` (≤10) перекачиваются из MinIO (`StorageService.get` →
`BufferedInputFile`); `file_id` из БД/витрины не используется (он валиден только для бота магазина).
Весь текст ≤1024 UTF-16 единиц с медиа → одно сообщение с caption (1 файл — photo/video, 2–10 —
`sendMediaGroup`); иначе полный текст частями (`split_text`, ≤4096) и затем медиа без caption.
Лишние ключи сверх 10 игнорируются. `message_thread_id` подставляется во все отправки.

## Ручной повтор из DLQ

Сообщения в `tenant.logs.dlq` никто не читает автоматически. После устранения причины (сеть / БД /
Redis восстановлены, битое медиа исправлено, «плохое» сообщение оценено и исправлено) верните их
в `tenant.logs` любым способом — повтор безопасен (at-least-once, возможен редкий дубль):

1. **Management UI** (RabbitMQ): Queues → `tenant.logs.dlq` → «Move messages» → назначение
   `tenant.logs` (выполняется shovel-плагином; в образе включён). Для одного сообщения —
   «Get message» → «Publish message» в `tenant.logs` с тем же payload и заголовками.
2. **CLI**: `rabbitmqadmin --host 127.0.0.1 --port <mgmt-порт> --username <user> --password <pass>
   move queue source=tenant.logs.dlq destination=tenant.logs` (все сообщения, заголовки сохраняются).
3. **Shovel**: динамический shovel `tenant.logs.dlq → tenant.logs` (`rabbitmq_shovel`, `src-uri` /
   `dest-uri`), удалить после опустошения.

Заголовок `x-tenant-log-attempt` сохраняется при перемещении: сообщение, попавшее в DLQ по
`transient_exhausted` (attempt = 2), при повторе уйдёт в DLQ уже со следующей транзиентной ошибки.
Если нужна полная серия попыток — перед повтором опубликуйте сообщение без этого заголовка
(способ 1, «Publish message»). Отдельный инструмент повтора — не реализуется (follow-up).

## Наблюдаемость

structlog-события (`bot_worker`): `tenant_log_sent` (info; message_id, traceparent),
`tenant_log_skipped_disabled` (info; бывший debug не проходил root-уровень INFO и не
доходил до Loki — task-06), `tenant_log_skipped_no_token` (warning, раз/час),
`tenant_log_skipped_misconfigured_token` (warning, раз/час), `tenant_log_media_missing` (warning),
`tenant_log_media_too_large` (warning; size, limit), `tenant_log_media_unavailable` (warning; error),
`tenant_log_retry_after_wait` (info), `tenant_log_requeue_transient` (warning; backoff),
`tenant_log_dead_letter` (error; message_id, traceparent),
`tenant_log_channel_disabled` (error; reason, changed, holders), `tenant_log_admin_notify_failed`
(warning). Master Bot («Тестовая отправка»): `tenant_log_test_sent` (info),
`tenant_log_test_send_failed` (warning; во всех ветках отказа — тип ошибки и её описание ≤200,
без текста сообщения). Payload событий
в логи не пишется. DLQ-очередь `tenant.logs.dlq` — через management UI или
`rabbitmqctl list_queues name messages | grep tenant.logs`.

## Конфигурация

| Переменная | Default | Назначение |
|---|---|---|
| `LOG_BOT_TOKEN` | пусто | токен сервис-бота логов (секрет, `APP_SECRETS`); пусто = потоки отключены, сервисы стартуют штатно |

Константы консьюмера (`tenant_logs.py`): `TENANT_LOG_CHAT_LIMIT_PER_MINUTE=15`,
`RETRY_AFTER_SINGLE_WAIT=120 с`, `RETRY_AFTER_TOTAL_WAIT=900 с`, `TRANSIENT_MAX_ATTEMPTS=3`,
`MEDIA_MAX=10`, backoff повтора `min(2·2^attempt, 10) с`, prefetch подписчика `20` unacked
(`Channel(prefetch_count)`: ограничение параллельных доставок, медиа грузятся только внутри лока). Смежные документы: `docs/ops/bot-runtime.md` (параметры, прокси Master Bot).

## Устранение проблем

- **Сообщения не приходят**: поток включён? (карточка → «Лог-каналы»); `LOG_BOT_TOKEN` задан
  (`make env-check`, `bot_worker` перезапущен); «Тестовая отправка» — она проверяет токен, chat_id,
  топик и права бота за один шаг. В логах `bot_worker` — `tenant_log_skipped_no_token` или
  `tenant_log_channel_disabled`.
- **Канал выключился сам**: `tenant_log_channel_disabled` с причиной (Forbidden / chat not found /
  thread not found) и личное сообщение держателям `tenants.manage`. Вернуть бота в чат/топик,
  проверить топик, затем «Включить» в карточке.
- **Очередь растёт / DLQ не пуста**: `tenant_log_dead_letter` с `reason`; при
  `telegram_api_error` — конкретное сообщение (например, битое медиа стока) можно потерять после
  исправления; при `transient_exhausted` — после восстановления сети вернуть сообщение из DLQ в
  `tenant.logs` (shovel/republish) — повтор безопасен (at-least-once).
- **Много RetryAfter**: чат получает более 15 сообщений за минуту — лимитер сам ждёт; если
  ожидание превышает 15 минут суммарно, доставка уйдёт в повтор (до 3 раз).
- **Кириллица/время в сообщениях**: текст — на языке тенанта (`default_language_code`), время — в
  часовом поясе магазина (`format_dt`).
