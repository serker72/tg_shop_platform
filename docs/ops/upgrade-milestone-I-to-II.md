# Обновление с Вехи I на Веху II (v0.1.2.118)

Два обязательных условия перед запуском:

1. **Миграция `bots` требует пустую `user_activity`.** Click-логи Вехи I нужно сохранить
   в дамп и очистить (`TRUNCATE`). Строки `audit_logs` **не удаляются** — обнуляется только
   колонка `bot_id` (подробный runbook: [recovery.md](recovery.md#guard-ревизии-bots-upgrade-и-downgrade)).
2. **Сборке нужен тег `milestone-2`** — обязателен `git fetch --tags`, иначе сборка образа
   упадёт с ошибкой «tag milestone-2 not found».

Команды ниже используют дефолты из `.env.example`: `POSTGRES_USER=tg_shop_platform`,
`POSTGRES_DB=tg_shop_platform`. **Если меняли эти значения в `.env` — подставьте свои.**

## Режим 1 VPS

```bash
cd /opt/tg_shop_platform

# 1. Остановка (порядок важен: агент → стек → observability)
make agent-down && make down && make obs-down

# 2. Код + теги
git pull && git fetch --tags

# 3. Бэкап и очистка click-логов Вехи I (подробности docs/ops/recovery.md)
docker compose --env-file .env exec -T postgres pg_dump -U tg_shop_platform -d tg_shop_platform -t 'public.user_activity*' > user_activity_milestone1.sql
docker compose --env-file .env exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c 'TRUNCATE public.user_activity;'

# 3a. Проверка audit_logs: 0 → пропустить UPDATE; >0 → выполнить UPDATE ниже.
# Строки audit_logs НЕ удаляются — обнуляется только колонка bot_id.
docker compose --env-file .env exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c 'SELECT count(*) FROM audit_logs WHERE bot_id IS NOT NULL;'
docker compose --env-file .env exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c 'UPDATE audit_logs SET bot_id = NULL WHERE bot_id IS NOT NULL;'

# 4. Новые переменные (20 ключей дольются автоматически)
make env
```

**Заполнить в `.env`** (значения — см. таблицу «Данные для тестирования» ниже):

* `MASTER_BOT_TOKEN` — обязательно, токен Master Bot от @BotFather;
* `MASTER_BOT_USE_PROXY` / `MASTER_BOT_PROXY_URL` — если Telegram недоступен напрямую;
* `TENANTS_USE_PROXY=true` — боты магазинов ходят через прокси (сами прокси добавляются
  в панели «Прокси»);
* `ALERT_TELEGRAM_BOT_PROXY_URL` — прокси для доставки алертов в Telegram;
* `PROMETHEUS_EXTERNAL_URL` — публичный адрес Prometheus на проде.

```bash
make env-check TEST_ENV_FILE=.env

# 5. Сборка и запуск (миграции применяются автоматически сервисом db_update)
make obs-build && make obs-up
make agent-build && make agent-up

# 6. Первый суперпользователь (НОВОЕ в Вехе II; без него панель молчит на /start)
make superuser TG_ID=<числовой Telegram ID> TG_USERNAME=<username>

# 7. Проверка готовности
make ready
```

### Если `make up` упал на миграции

Смотреть лог сервиса миграций:

```bash
docker compose --env-file .env logs --tail 50 db_update
```

Возможные guard-ошибки ревизии `bots` (дословно) и что делать:

1. Ошибка:

   ```text
   bots: public.user_activity is not empty, column bot_id cannot be converted (no uuid/bigint cast)
   HINT:  The click-log table must be empty: back it up and run TRUNCATE public.user_activity (docs/ops/recovery.md, revision bots).
   ```

   → выполнить шаг 3 (бэкап `pg_dump` + `TRUNCATE public.user_activity`), затем повторить
   `make up`.

2. Ошибка:

   ```text
   bots: public.audit_logs has rows with bot_id IS NOT NULL, the column cannot be converted (no uuid/bigint cast)
   HINT:  Back up audit_logs and run UPDATE public.audit_logs SET bot_id = NULL WHERE bot_id IS NOT NULL; never delete audit_logs rows (docs/ops/recovery.md, revision bots).
   ```

   → выполнить UPDATE из шага 3a (строки `audit_logs` **не удалять**), затем повторить
   `make up`.

## Режим 2 VPS

На каждом хосте команды выполняются из `cd /opt/tg_shop_platform`.

1. **Остановка:** VPS1 — `make agent-down && make down`; VPS2 — `make obs-down`.
2. **Код и теги:** `git pull && git fetch --tags` на обоих хостах.
3. **Бэкап / TRUNCATE / проверка `audit_logs`** (шаги 3 и 3a режима 1 VPS) — только на
   **VPS1** (там база данных).
4. **Переменные:** `make env` на каждом хосте независимо + заполнить значения (общие
   несекретные — согласованно на обоих). Затем VPS1 — `make env-role ROLE=app`;
   VPS2 — `make env-role ROLE=obs`. **НЕ копировать `.env` между хостами** при обновлении.
   Если в `.env` уже записан `URGENTRY_BUILD_GOPROXY` с запятыми — замените их на `|` вручную
   (в кавычках): `make env` существующие значения не перезаписывает
   ([observability.md](observability.md#сборка-образа-caddy-и-зеркала-go)).
5. **Сборка и запуск:** VPS2 — `make obs-build && make obs-up` → VPS1 —
   `make agent-build && make agent-up`.
6. **Суперпользователь:** `make superuser TG_ID=<числовой Telegram ID> TG_USERNAME=<username>`
   на VPS1; затем `make ready`.

## Откат

`git checkout v0.1.1.69` + повторный запуск. Миграции автоматически **не откатываются** —
ручной downgrade и восстановление описаны в [recovery.md](recovery.md).

## Данные для тестирования Вехи II

| Что подготовить | Куда подставить |
| --- | --- |
| Токен Master Bot (создать у @BotFather) | `MASTER_BOT_TOKEN` в `.env` |
| Числовой Telegram ID (+ username) первого администратора | `make superuser TG_ID=… TG_USERNAME=…` |
| 1–2 токена ботов магазинов (@BotFather) | Панель: Магазин → Боты |
| Минимум 2 рабочих прокси socks5/http (2 нужны для автокарантина; пул из одного работает без автоштрафов); опционально отдельный прокси для userbot | Панель «Прокси» |
| Прокси-URL, если Telegram блокируется с сервера | `MASTER_BOT_PROXY_URL`, `ALERT_TELEGRAM_BOT_PROXY_URL` |
| Токен бота алертов и chat ID | `ALERT_TELEGRAM_BOT_TOKEN`, `ALERT_TELEGRAM_CHAT_ID` |
| Второй аккаунт Telegram (сотрудник) и аккаунт покупателя | Проверка ролей и клиентских сценариев |
| Фото товара + валидный https-URL | Тест рассылок |
| IANA-зоны магазинов/сотрудников (например, `Europe/Moscow`) | Настройки магазина и профиля |
