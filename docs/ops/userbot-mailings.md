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

## Onboarding (после ввода UI в следующем инкременте)

1. Зарезервировать ACTIVE userbot-прокси 1:1 (`UserbotService.create_session` /
   `ProxyPoolService.reserve_userbot_proxy`).
2. Номер телефона (хранится маскированным), `send_code_request` → код из
   сервисного сообщения Telegram (SMS сторонним приложениям недоступен) →
   `sign_in`; при `SessionPasswordNeededError` — `sign_in(password=...)`.
   Код/2FA вводятся one-shot SETNX/GETDEL вне FSM.
3. StringSession шифруется и сохраняется (`complete_login`).
4. Удаление/отключение сессии → `revoke_session`: tombstone, задания PAUSED,
   прокси → QUARANTINE (без автоактивации).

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
