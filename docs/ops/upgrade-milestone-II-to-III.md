# Обновление с Вехи II на Веху III

Общий порядок обновления — [README](../../README.md#установка-обновлений);
здесь — специфика вехи III: cutover резерваций прокси (followup W6 F7),
purge tombstone-сессий и порядок build/run split.

## Предусловия

1. **Build/run split**: после `git pull` run-цели (`make up` / `agent-up`)
   НЕ пересобирают образ — обязательны `make build` / `make obs-build` /
   `make agent-build` (в dev допустимо `BUILD=1` у run-цели), иначе молча
   запустится старый образ. Тег версии — `git fetch --tags`
   ([versioning.md](versioning.md)).
2. **Бэкап БД перед миграцией** (`pg_dump`, порядок —
   [recovery.md](recovery.md)): миграция `proxy_reserved_by_cutover`
   безвозвратно удаляет колонку `proxies.reserved_by`.
3. **Аудит marker-only резерваций** (ниже) — ДО запуска, на схеме вехи II.
4. `make env` идемпотентно дольёт новые ключи `.env`; заполните недостающие
   значения (`make env FORCE=1` не используйте). Ключи платёжных провайдеров
   (CryptoBot / BTCPay / Binance) в `.env` НЕ хранятся — вводятся в Master Bot
   и лежат в БД шифрованными ([cryptobot-topup.md](cryptobot-topup.md),
   [btcpay-topup.md](btcpay-topup.md), [binance-topup.md](binance-topup.md)).

Команды ниже используют дефолты из `.env.example`: `POSTGRES_USER=tg_shop_platform`,
`POSTGRES_DB=tg_shop_platform`. **Если меняли эти значения в `.env` — подставьте свои.**

## Аудит ДО миграции (на схеме II): marker-only резервации

Миграция `proxy_reserved_by_cutover` (ревизия после `binance_guard_perf`)
удаляет legacy-маркер резервации:

```sql
-- upgrade (выполняет db_update автоматически):
ALTER TABLE proxies DROP CONSTRAINT IF EXISTS ck_proxies_reserved_by_userbot_only;
ALTER TABLE proxies DROP COLUMN IF EXISTS reserved_by;
```

Занятость userbot-прокси теперь определяется ЖИВОЙ строкой сессии
(`tenant_userbot_sessions.proxy_id`, partial UNIQUE `WHERE NOT is_deleted` +
`FOR UPDATE SKIP LOCKED`), которую пишут оба пути онбординга начиная с task-03.

**Риск (принят, W6 F7)**: резервации «только маркером» (`reserved_by` заполнен,
живой сессии нет) при drop теряются. В вехе II реальных userbot-воркеров не
было, риск низкий. Проверка на схеме II до обновления:

```sql
SELECT id, purpose FROM proxies WHERE reserved_by IS NOT NULL;
```

На схеме II таблицы сессий нет (создаётся в вехе III), поэтому любой заполненный reserved_by — marker-only резервация, теряемая при drop.

Пусто — миграция безопасна. Есть строки — это брошенные/незавершённые
резервации: после обновления прокси станет свободен; при необходимости
занять его снова — через «Внешние группы» → «Добавить сессию».

Downgrade миграции возвращает колонку + CHECK и **backfill** маркера из живых
сессий (Q6-A); потерянные marker-only резервации downgrade не восстанавливает.

## Purge tombstone-сессий перед сменой purpose прокси

Сменить `purpose` прокси с `userbot` на другой мешает тройная защита:

- composite FK `fk_userbot_sessions_proxy_purpose` (`proxy_id`,
  `proxy_purpose`) → `proxies` **ON DELETE RESTRICT** + CHECK
  `proxy_purpose = 'userbot'` в сессиях;
- guard **`PROXY_IN_USE`** (W6-fix F6): смена purpose блокируется, если на
  прокси есть ХОТЯ БЫ ОДНА строка сессии — **живая ИЛИ tombstone**
  (`has_session_refs`), либо прокси занят ботами/выдачей.

Поэтому tombstone-строки нужно удалить из БД. Порядок (только на хосте с БД):

1. **Живую сессию сначала отозвать через UI**: «Внешние группы» → карточка
   сессии → «Отозвать сессию» (tombstone + прокси → QUARANTINE). DELETE живых
   строк напрямую запрещён — Telegram-сеанс останется живым.
2. **Проверка FK рассылок**: `userbot_mailings` ссылается на сессию composite
   FK `fk_userbot_mailings_session_tenant` (`session_id`, `tenant_id`)
   **ON DELETE RESTRICT** — DELETE сессии с рассылками упадёт в FK. Сверить:

   ```sql
   SELECT id, status, is_deleted FROM userbot_mailings WHERE session_id = '<session_uuid>';
   ```

3. Если строки есть — сохранить их (выгрузка/дамп: это история рассылок
   отозванной сессии; `audit_logs` не затрагиваются и НЕ удаляются), затем
   удалить рассылки этой сессии:

   ```sql
   DELETE FROM userbot_mailings WHERE session_id = '<session_uuid>';
   ```

4. Удалить **только tombstone**-сессии прокси:

   ```sql
   DELETE FROM tenant_userbot_sessions WHERE proxy_id = '<proxy_uuid>' AND is_deleted = true;
   ```

5. Активировать прокси из карантина (право `proxies.manage`, авто-возврата
   нет) и сменить purpose — guard `PROXY_IN_USE` больше не сработает.

## Режим 1 VPS

```bash
cd /opt/tg_shop_platform

# 1. Остановка (порядок важен: агент → стек → observability)
make agent-down && make down && make obs-down

# 2. Код + теги
git pull && git fetch --tags

# 3. Аудит marker-only резерваций и purge tombstone (секции выше) — на схеме II,
#    ДО запуска. Бэкап БД — обязательно.

# 4. Новые переменные
make env
make env-check TEST_ENV_FILE=.env

# 5. Сборка и запуск (миграции, включая proxy_reserved_by_cutover,
#    применяет сервис db_update автоматически)
make obs-build && make obs-up
make agent-build && make agent-up

# 6. Проверка готовности
make ready
```

В dev допустимо `make agent-up BUILD=1` (пересборка при запуске). Если
`make up` упал на миграции — `docker compose --env-file .env logs --tail 50 db_update`.

## Режим 2 VPS

На каждом хосте команды выполняются из `cd /opt/tg_shop_platform`.

1. **Остановка:** VPS1 — `make agent-down && make down`; VPS2 — `make obs-down`.
2. **Код и теги:** `git pull && git fetch --tags` на обоих хостах.
3. **Аудит / purge / бэкап** — только на **VPS1** (там база данных).
4. **Переменные:** `make env` на КАЖДОМ хосте независимо + заполнить значения
   (общие несекретные — согласованно на обоих). Затем VPS1 —
   `make env-role ROLE=app`; VPS2 — `make env-role ROLE=obs`.
   **НЕ копировать `.env` между хостами при обновлении** — после `env-role`
   файлы содержат разные секреты (копирование допустимо только при первичной
   установке). Если в `.env` уже записан `URGENTRY_BUILD_GOPROXY` с запятыми —
   замените их на `|` вручную (в кавычках): `make env` существующие значения
   не перезаписывает ([observability.md](observability.md)).
5. **Сборка и запуск:** VPS2 — `make obs-build && make obs-up` → VPS1 —
   `make agent-build && make agent-up`. Без сборки пойдут старые образы.
6. **Проверка:** `make ready` на VPS1.

## Откат

`git checkout <предыдущий тег>` + повторный запуск по порядку выше. Миграции
автоматически **не откатываются** — ручной downgrade и восстановление в
[recovery.md](recovery.md). Downgrade `proxy_reserved_by_cutover` вернёт
`reserved_by` + CHECK и заполнит маркер из живых сессий; потерянные при
upgrade marker-only резервации не восстанавливаются (источника нет).
