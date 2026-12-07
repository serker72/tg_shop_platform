# Userbot-рассылки во внешние Telegram-группы (task-03, III.2)

## Режим и риски

Доставка идёт с **пользовательского аккаунта сотрудника** (Telethon stable 1.45,
решение D1): сообщение выглядит как от «живого» аккаунта. Автоматизация
user-аккаунта прямо не запрещена ToS, но спам/фlood караются перманентным баном;
сторонние клиенты находятся «под наблюдением» Telegram.

Принятые остаточные допущения (не официальные лимиты):

- консервативная пауза **15 секунд** между чатами (`SEND_PAUSE_SECONDS`);
- прав администратора в группе не требуется (достаточно member);
- **1 аккаунт — 1 IP**: сессия подключается только через выделенный
  `purpose=userbot` прокси (1:1, UNIQUE `proxy_id`); два параллельных соединения
  одной сессии дают `AUTH_KEY_DUPLICATED` — отсюда single-worker + lease;
- ориентир **~5 логинов в день** на номер (официальный, «subject to change»).

Согласие (D4): группы подключаются явно (фиксируются в `chat_ids`), и воркер
**перед каждой отправкой** проверяет доступность чата (`get_entity`). Kick/403 →
рассылка `PAUSED`, отправка прекращается. Бан = остановка, **без ротации** и без
автовосстановления.

Секреты: код подтверждения, 2FA и StringSession не попадают в FSM, предпросмотры,
логи и отчёты. StringSession и `api_hash` хранятся только шифрованными
(`EncryptedString`, Fernet). Номер хранится маскированным (`mask_phone`:
`+CCC*****NN`).

## Архитектура

- `app/modules/userbot` — модели/репозиторий/сервис/lease/publisher.
- `app/entrypoints/userbot_worker` — изолированный FastStream-воркер
  (compose-сервис `userbot_worker`, тот же образ `x-app`): consumer
  `userbot.mailings`, shared outbox relay (`RELAY_QUEUES`), due-scan loop (D5).
- Планировщик: due `next_run_at <= NOW()`, `NOT EXISTS` QUEUED/RUNNING по сессии,
  `DISTINCT ON (session_id)`; ручная и плановая постановка сериализуются блокировкой
  строки сессии `FOR UPDATE` в PostgreSQL. QUEUED + новое время `frequency ±
  interval` + outbox — одна транзакция.
- Lease: `lock:userbot:session:{id}` SET NX EX 300, heartbeat 60 c проверкой
  владельца (Lua), stop при потере. Занятый lease → только конкретная
  неисполненная доставка becomes IDLE + перенос на минуту.
- Платформенные `api_id`/`api_hash` (D3): таблица `userbot_platform_settings`,
  управляет суперадмин (паттерн Binance-ключей billing).

## Onboarding (UI Master Bot, раздел «Внешние группы», право settings.manage)

1. «Внешние группы» → выбор магазина → «Добавить сессию»: сервер резервирует
   ACTIVE userbot-прокси 1:1 (`UserbotService.start_onboarding`, FOR UPDATE SKIP
   LOCKED) и создаёт сессию с маскированным номером.
2. Ввод номера → `send_code_request`; полный номер и phone_code_hash живут
   только в Redis one-shot (`userbot:login:<id>`, SETNX EX 600, GETDEL при
   использовании) — НЕ в FSM. Код приходит сервисным сообщением в другие
   сессии аккаунта (SMS сторонним приложениям недоступен).
3. Код вводится сообщением (сообщение удаляется), `sign_in`; при
   `SessionPasswordNeededError` — окно пароля 2FA (также удаляется).
   StringSession шифруется (`complete_login`). Ошибки пишутся в `last_error`,
   повтор — через «Добавить сессию».
4. Отзыв: карточка сессии → «Отозвать сессию» → подтверждение. Сервер вызывает
   Telegram-side `log_out` (best effort), затем `revoke_session`: tombstone,
   задания PAUSED, прокси → QUARANTINE (без автоактивации).

Платформенные `api_id`/`api_hash` (только суперадмин): «Внешние группы» →
«Платформенные ключи Telegram»; api_hash вводится сообщением (удаляется),
хранится шифрованным. Смена ключей — без audit-записи, единообразно с
Binance-ключами (`PlatformPaymentSettings.upsert`); аудит есть только у смены
курса Fiat.

Рассылки: карточка сессии → «Рассылки» → «Создать рассылку»: chat ID групп
(проверяются runtime `get_entity` — согласие D4), текст, медиа (опционально,
без кнопок), частота±разброс. Предпросмотр — отдельное сообщение; окно
управления `ShowMode.DELETE_AND_SEND`; предпросмотры удаляются при выходе и
по /start (реестр + CommandStart). «Отправить сейчас» идёт тем же
сериализуемым enqueue-путём, что и планировщик.

## Операционные процедуры

### Сессия INVALID (отзыв авторизации / `AUTH_KEY_UNREGISTERED`)

Сессия помечается INVALID, прокси quarantined, все задания PAUSED, администратор
получает push от Master Bot. Повторная авторизация — вручную через onboarding;
автоматического возобновления нет.

### Сессия BANNED (`USER_DEACTIVATED*`, `PeerFloodError`)

То же, но статус BANNED. **Не** пытаться продолжать доставку с другого
аккаунта/прокси (риск-политика D1). Апелляция: recover@telegram.org / @SpamBot.

### Зависший lease / зависшие QUEUED|RUNNING

Восстановление автоматическое: scan-loop возвращает строки без живого lease и
без изменений дольше TTL (300 c) в IDLE с переносом на минуту. Вручную:
`DEL lock:userbot:session:<id>` в Redis **только убедившись**, что воркер мёртв;
затем дождаться следующего scan-тика (10 c).

### Прокси в QUARANTINE

Освобождённый/аварийный userbot-прокси остаётся в карантине до явной активации
оператором (`ProxyPoolService.activate`, право `proxies.manage`); авто-возврата
нет (R-II.14). Перед активацией проверить IP на репутацию (@SpamBot).

### FloodWait

Короткий (`<= 60 c`) выдерживается на месте, длинный — рассылка переносится на
`e.seconds`. Расписание не используется для обхода лимитов.

## UI-lease, access_hash, cooldown (fix-2)

Любой UI-коннект Telethon берёт короткий lease сессии (TTL 60с) — scan_due и
воркер не начинают параллельную доставку (AUTH_KEY_DUPLICATED).

StringSession НЕ сохраняет entity-cache: `get_entity(marked channel ID)` на
свежей сессии падает (access_hash=0 fallback только для ботов). При фиксации
согласия UI прогревает `iter_dialogs` и сохраняет `access_hash` в
`userbot_mailings.chat_access`; воркер строит `InputPeerChannel(id, access_hash)`
без кэш-зависимости (fallback-прогрев для старых записей). Базовые Chat — без hash.

Cooldown запроса кода — per tenant+phone_hash (не per session): tombstone/reuse
не обходит ~5 логинов/день. FloodWaitError от send_code НЕ уничтожает сессию
(cooldown продлевается на e.seconds); transient-ошибки сохраняют сессию для reuse.

При ошибке Telegram-side `log_out` БД-ключ уже уничтожен, но сеанс может быть жив:
завершите его вручную — Telegram → Настройки → Конфиденциальность → Активные
сеансы (устройства).

## Гарантия доставки: at-least-once (утверждено)

Доставка — **at-least-once**: при crash / FloodWait-отложении / потере lease
после частичной отправки повторная доставка может отправить сообщение в чаты,
куда оно уже ушло (дубли в группы). Это приемлемо продуктово (решение
владельца): per-chat маркеры `sent_chats` НЕ ведутся. Планировщик и lease
гарантируют отсутствие конкурентной доставки одной сессии, но не exactly-once
по чатам.

## Onboarding: номер и cooldown

Сообщение с полным номером удаляется сразу (как и код/2FA); в БД номер только
маскированный, полный номер и phone_code_hash живут лишь в Redis one-shot
(`userbot:login:<id>`, TTL 600, GETDEL) и удаляются reset-хуком при выходе.
Запрос кода ограничен per-session cooldown 60 c (официальный ориентир ~5
логинов/день на номер). Незавершённая сессия (NULL StringSession) переиспользуется
при повторном вводе номера; брошенные старше 1 часа освобождают прокси; при
неудаче send_code прокси освобождается без карантина.

## UI и доставка

Любое UI-подключение Telethon (проверка согласия, отзыв) запрещено при живом
lease / QUEUED|RUNNING (вежливый отказ `userbot_session_busy`) — иначе
AUTH_KEY_DUPLICATED инвалидирует ключ активной доставки. Отзыв: сначала
БД-tombstone, затем Telegram `log_out` best-effort (ошибка log_out не откатывает
отзыв). Рассылки редактируются в окнах «Изменить чаты/частоту/текст»; chat ID —
только группы (отрицательные ID) с runtime-проверкой членства. Предпросмотр
отправляет реальный медиафайл (plain, без parse_mode).
