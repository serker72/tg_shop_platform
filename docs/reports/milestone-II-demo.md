# Веха II — сценарий ручной приёмки (демо в Telegram + сверка БД/метрик)

Формат — как [milestone-I-demo.md](milestone-I-demo.md): подготовка, затем пронумерованные шаги
(«Шаги» → «Ожидаемый результат» → чек-бокс). Источник сценариев —
`.tasks/tg-shop-platform-tasks/milestone-2/PLAN.md` (S-II.1–S-II.8, S-II.11–S-II.18; CI/CD S-II.9 — deferred).
S-II.1 (CLI superuser) и S-II.10 (`make test-report` на свежем клоне) уже закрыты агентом —
повторяются ниже как шаг 0 и пункт подготовки.

## Подготовка

1. **Стенд — клон** `/tmp/tg_shop_ii_acceptance2` (`PROJECT_NAME=tg_shop_ii_acceptance`,
   порты = dev+40000). Стек запущен: `master_bot` + `bot_worker`×2 healthy, obs-стек клона отдельный.
   **Все команды ниже выполнять из каталога клона** (`cd /tmp/tg_shop_ii_acceptance2`), если не сказано иное.
   Polling Master Bot сейчас на клоне — на dev `master_bot`/`bot_worker` остановлены, не запускать.
2. Ключевые адреса клона (значения из его `.env`, секреты не выводить):
   - Grafana через Caddy: `https://127.0.0.1:40443/grafana/` (self-signed; Basic Auth — логин/пароль из `.env` клона).
     HTTP `:40080` на offset-портах не работает: авторедирект на HTTPS теряет порт; `Host localhost` при `CADDY_MODE=ip` обрывается;
   - Prometheus: `http://127.0.0.1:49090`; Alertmanager: `http://127.0.0.1:49093`;
   - PostgreSQL: `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "<SQL>"`
     (порт хоста 45432); Redis 46379, RabbitMQ mgmt 55672, MinIO 49000/49001 — при необходимости.
   - Readiness сервиса: `docker compose exec -T master_bot python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/health/ready").read().decode())'`.
3. `make ready` в клоне — `master_bot` и `bot_worker` отвечают 200; `docker compose ps -a` — healthy,
   `db_update` `Exited (0)`. Свежий `make test-report` (MILESTONE=II) уже принят агентом (unit 1704 /
   integration 423 / promtool 25 правил) — повторный прогон по желанию.
4. Подготовить аккаунты и материалы (в документ **не вписывать**, только плейсхолдеры):
   - основной Telegram-аккаунт суперпользователя **421250556** (на клоне ещё не создан — шаг 0);
   - второй аккаунт «посторонний» (не сотрудник) и третий — «покупатель магазина A»; по желанию
     четвёртый — «покупатель магазина B» (для S-II.18);
   - токен нового демо-бота магазина от @BotFather — `<TOKEN_BOT_A>`; второй токен (для проверки
     подмены и 401) — `<TOKEN_BOT_B>`;
   - 2 рабочих прокси для ботов магазинов — `<PROXY_URL_1>`, `<PROXY_URL_2>` (socks5/http, доступ
     к ним можно перекрыть на стороне прокси-сервера), 1 прокси типа userbot — `<PROXY_URL_UB>`.
   - `TENANTS_USE_PROXY=true` и `MASTER_BOT_USE_PROXY=true` уже заданы в `.env` клона;
     `PROXY_MAX_BOTS_PER_IP=20`, `PROXY_STRIKES_TO_QUARANTINE=2`, `PROXY_STRIKE_WINDOW_SECONDS=3600`,
     `PROXY_FAILURE_THRESHOLD=5`, `PROXY_QUARANTINE_DAYS=7`, `BOT_LEASE_TTL_SECONDS=30`.
5. Master Bot — **@ksk_shop_platform_master_bot** (тот же токен, что на dev). Заранее открыть вкладки
   Grafana (дашборд Platform overview, Alerting → Alert rules) и терминал в каталоге клона.
6. Для ускорения шага 6 (strike-окно 1 час) **только на клоне** можно временно задать в `.env`
   `PROXY_STRIKE_WINDOW_SECONDS=60` и перезапустить воркеры
   (`docker compose up -d --no-deps --no-build --scale bot_worker=2 bot_worker`).
   Это демо-отклонение — после приёмки вернуть 3600.

## Ход приёмки

### 0. Суперпользователь на клоне (S-II.1, повтор)
**Шаги:**
- В клоне: `make superuser TG_ID=421250556` → rc 0; повторить команду — идемпотентно, без дубликата.
- Сверка: `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT telegram_user_id, is_superuser, is_active FROM users WHERE telegram_user_id=421250556;"`
- В Telegram: `/start` @ksk_shop_platform_master_bot.

**Ожидаемый результат:** одна строка `is_superuser=t`; в AuditLog есть запись о создании;
свежесозданному superuser без timezone первым штатно приходит onboarding-экран выбора зоны
(task-05a, `menu.py::_start`), после выбора зоны бот присылает главное меню.
- [x] Пройдено

### 1. Меню, тишина, private-only, click-log Master Bot (S-II.2)
**Шаги:**
- Под суперпользователем: меню содержит «Магазины», «Сотрудники», «Роли», «Логи», «Прокси», «Настройки».
- С «постороннего» аккаунта `/start` → **тишина**. Добавить его сотрудником (шаг 2), затем деактивировать
  в «Сотрудники» → `/start` снова → **тишина**.
- Написать боту в группу/добавить в группу → апдейты не из личного чата игнорируются.
- Нажать несколько кнопок меню, затем сверить click-log:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT telegram_bot_id, action_type, created_at FROM user_activity ORDER BY created_at DESC LIMIT 5;"`

**Ожидаемый результат:** меню только у активного сотрудника с правами; неизвестный/деактивированный —
тишина; группы игнорируются; в `user_activity` события с `telegram_bot_id` = Telegram ID Master Bot
(числовая часть до «:`»` его токена), без свободного текста сообщений.

Статус 2026-12-01: меню полное ✅; посторонний /start — тишина ✅; группа — тишина ✅;
деактивированный → тишина ✅ (687561396: deactivate 12:41:50 / activate 12:43:11, аудит на месте).
- [x] Пройдено

### 2. Панель IAM: магазин, сотрудник, модераторы, роли, overrides, фактические права (S-II.3)
**Шаги:**
- «Магазины» → создать магазин A («Демо-магазин A») — карточка с настройками (TenantSettings);
  по желанию магазин B для S-II.18.
- «Сотрудники» → добавить сотрудника по Telegram ID (третий аккаунт или отдельный тестовый),
  выдать роль `moderator`; «Модераторы» в карточке магазина A → привязать сотрудника.
- «Роли» → создать кастомную роль, отметить права чекбоксами, сохранить; системные роли защищены.
- В карточке сотрудника → «Персональные права» → добавить override с `expires_at` в будущем
  (календарь); «Фактические права» — список с **источником** (роль / персональное / superuser).
- Антиэскалация: штатный UI конструктивно не даёт выполнить запрещённое — в своей карточке и карточке
  superuser кнопки «Персональные права»/«Роли» скрыты (staff.py:230–239); для глобальных прав шаг выбора
  магазина не показывается (overrides.py:412–421). Видимый отказ — только при подмене callback
  («Нет доступа», «Глобальное право нельзя переопределить для магазина.»). Серверные запреты
  `ensure_not_self` (self_modification_forbidden) и `validate_override_scope`
  (global_permission_tenant_override) покрыты тестами: test_iam_admin_rules.py:89/60,
  test_iam_admin_service.py:165/178, test_dialogs_rbac.py:333/344.
- Мутации сотрудников (добавление/отключение/удаление) под аккаунтом без `users.manage` — недоступны
  (раздел «Сотрудники» виден только с `users.view`, мутации только `admin`).
- Сверка: `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT t.name, t.is_active FROM tenants t;" -c "SELECT count(*) FROM user_permission_overrides;"`

**Ожидаемый результат:** магазин/сотрудник/роль/override созданы, фактические права показывают источник;
self-grant и tenant-override глобального права недоступны в штатном UI (при подмене callback — отказ,
серверные запреты покрыты тестами); все мутации в AuditLog.

Статус 2026-12-01: магазины A/B ✅; сотрудник 687561396 moderator+привязка A ✅; роль test-role-a ✅;
override cases.view до 2026-12-10 ✅; аудит цепочки ✅; антиэскалация — UI-запрет вручную ✅ + тесты ✅;
«Назад» зависал из-за сетевого таймаута Telegram (не дефект, после /start работает ✅).
источники фактических прав ✅; меню модератора без админ-разделов ✅.
- [x] Пройдено

### 3. Maintenance и retention из панели (S-II.4)
**Шаги:**
- «Настройки» → включить maintenance. Под аккаунтом сотрудника **без** `settings.manage` нажать любую
  кнопку Master Bot → заглушка «технические работы». Проверка заглушки клиентского бота перенесена
  в шаг 5 (выполняется после появления бота магазина).
- Выключить maintenance → меню/бот снова работают (кэш гейта ≤5 с).
- «Настройки» → retention `user_activity`: уменьшить значение → запрос подтверждения (необратимое
  удаление партиций); подтвердить. Сверка:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT parent_table, retention FROM partman.part_config WHERE parent_table='public.user_activity';"`

**Ожидаемый результат:** maintenance действует на Master Bot и клиентские боты; `partman.part_config`
retention синхронизирован с настройкой; изменения в AuditLog.

Статус 2026-12-01: maintenance вкл → заглушка у 687561396 ✅; выкл → работа ✅;
уменьшение retention с подтверждением ✅ (3→2 мес.); partman.part_config retention='2 months' ✅;
аудит ✅ (system.settings.maintenance ×2 + retention, actor 421250556, success);
заглушка клиентского бота — выполнена в шаге 5 ✅.
- [x] Пройдено

### 4. Логи: draft/Apply, keyset, сортировки, TXT-экспорт (S-II.5)
**Шаги:**
- «Логи» → компактный HTML-список `page/pages`. «Фильтры» → изменить 2–3 фильтра — заголовок
  «Изменения вступят в силу после применения» (draft), список **не изменился**; «Применить» → список
  перестроился; «Отмена» — черновик сброшен; «Очистить» — фильтры сняты после применения.
- Scoped-селекторы («Магазин», «Бот магазина», «Модератор») — с пагинацией; окна «Начало периода»/
  «Конец периода» — ввод времени (в зоне сотрудника, см. шаг 12).
- Переключить «Показать сначала новые» ↔ «Показать сначала старые» — обе сортировки работают.
- Пролистать вперёд и назад (keyset двусторонний) — страницы согласованы, без дублей/пропусков.
- «Экспорт TXT» → бот присылает документ. Открыть: шапка «Часовой пояс: <зона сотрудника>», строки
  формата 47.3 + UUID события; содержимое соответствует **applied**-фильтрам (не черновику).

**Ожидаемый результат:** фильтры применяются только по «Применить»; keyset в обе стороны; обе
сортировки; TXT-документ по applied-фильтрам в зоне сотрудника.

Статус 2026-12-01: draft/Apply/Cancel/Clear ✅; scoped-селекторы/окна периода ✅; обе сортировки ✅;
keyset двусторонний ✅; TXT-документ получен, шапка зоны Europe/Moscow, формат 47.3+UUID,
по applied-фильтрам ✅ (подтверждено пользователем визуально); событие экспорта в click-log:
13:50:17 UTC, action_type=callback, callback_data `HQvVsQ\x1Dexport` (упакованный callback), staff/421250556.
- [x] Пройдено

### 5. Ввод прокси и ботов (S-II.6 + вводная часть S-II.11)
**Шаги:**
- **a) Добавление прокси и лимит.** «Прокси» → «Боты магазина» → «➕ Добавить прокси» → название →
  «Использовать N» (глобальный `PROXY_MAX_BOTS_PER_IP=20`) или своё число ≥1 → отправить URL
  `<PROXY_URL_1>` и `<PROXY_URL_2>` — **сообщение с URL удаляется** перед сохранением; адрес в
  списке/карточке замаскирован, креды не в логах; статус 🟢 active, занятость **used/max**.
  Ручная блокировка/снятие блокировки из карточки (BANNED/ACTIVE — «подтверждаемая смена статуса»,
  без карантина): перевести прокси в banned и вернуть в active. Сверка (URL не выводить):
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT label, purpose, status, max_bindings FROM proxies;"`
  Лимит на прокси — `LEAST(PROXY_MAX_BOTS_PER_IP=20, max_bindings)`.
- Предусловие бота: при `TENANTS_USE_PROXY=true` нужен хотя бы один активный прокси назначения
  store_bot (добавлены выше); иначе добавление бота отклоняется с «Нет свободного прокси.» —
  штатный guard.
- **b) Бот магазина.** Карточка магазина A → «Боты» → «➕ Добавить бота» → инструкция с кнопкой-ссылкой
  на @BotFather и копированием `/newbot`. Создать бота, прислать токен `<TOKEN_BOT_A>` —
  **сообщение с токеном удаляется**.
- Бот в списке ⚪ «выкл» → «▶️ Запустить» → 🟡 → 🟢 (статусы: 🟢 running, 🟡 starting, ⚪ stopped,
  🔑 invalid_token, 🔴 error). При `TENANTS_USE_PROXY=true` запущенный бот получает прокси:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT b.telegram_bot_id, b.proxy_id, p.status, p.strike_count, p.max_bindings FROM bots b LEFT JOIN proxies p ON p.id=b.proxy_id;"`
- Покупатель (третий аккаунт) пишет боту `/start` → приветствие + выбор языка; выбрать язык.
- Сверки (в клоне):
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT telegram_bot_id, status, is_active, left(encrypted_token,7) AS enc FROM bots;" -c "SELECT * FROM customers ORDER BY created_at DESC LIMIT 3;" -c "SELECT count(*) FROM outbox_messages;"`
- «⏹ Остановить» → ⚪, бот покупателю не отвечает. Снова ▶️ → 🟢.
- Невалидный токен: добавить бота с испорченным токеном → отказ ещё на `getMe` (бот не сохраняется);
  остальные боты продолжают работать.
- Добивка S-II.4: включить maintenance в «Настройках» → покупатель пишет боту магазина → заглушка
  «технические работы» → выключить maintenance (заглушка клиентского бота из шага 3).

**Ожидаемый результат:** прокси добавлены (🟢 active, used/max, URL маскирован), ручные BANNED/ACTIVE
с подтверждением работают; назначение и лимит соблюдены; токен в БД — шифротекст `gAAAA…`
(не открытый текст); START/STOP прошли через outbox/RabbitMQ; бот отвечает в `bot_worker`; язык
покупателя записан в `customers`; событие click-log с `telegram_bot_id` бота магазина.

Статус 2026-12-01: первая попытка без прокси → отказ «Нет свободного прокси.» (штатный guard,
пул пуст — подтверждено БД); после добавления прокси повтор успешен. Прокси: demo-proxy-1
(удалённый socks5, active, strike 0); demo-proxy-2 (localhost) заблокирован вручную и заменён
на demo-proxy-3 (http://172.19.0.1:10808, v2ray переведён на 0.0.0.0 — локальный клиент слушал
только loopback; active, соединение из контейнера OK); ручные BANNED/ACTIVE с подтверждением ✅.
Бот магазина A 9277247574 @ksk_shop_platform_ta_ba_bot running через demo-proxy-1; шифротокен
gAAAAAB… (Fernet) ✅; STOP/START через outbox (audit bot.stop 15:25:21 / bot.start 15:25:47,
bot_command_done в воркере, outbox вычерпан relay) ✅; покупатель 687561396: приветствие+язык,
customers.language_code=ru, first_bot_id=бот A ✅; click-log customer-события
с telegram_bot_id=9277247574 ✅. UX языка (экран не изменился + мелькнуло сообщение) — дизайн:
toast «Язык сохранён.» + подавление message_not_modified (router.py:301–330/250–257);
🟡 в списке — транзиентный starting ~1,5 с, после переоткрытия 🟢. Невалидный токен → отказ
«Telegram отклонил токен.» на getMe, бот не сохранён (аудит только на успех, service.py:138) ✅.
Maintenance-заглушка клиентского бота ✅ (добивка S-II.4).
- [x] Пройдено

### 6. Работа ботов и прокси (runtime S-II.11 + S-II.12)
Прокси добавлены в шаге 5. Напоминание: для ускорения strike-окна на клоне задан
`PROXY_STRIKE_WINDOW_SECONDS=60` (подготовка п. 6; после приёмки вернуть 3600).

**Шаги:**
- **a) Сбой одного при живом втором → strike → карантин.** Перекрыть доступ к прокси-серверу №1
  (остановить сервис прокси на его хосте). Бот на нём сыплет сетевые ошибки; после
  `PROXY_FAILURE_THRESHOLD=5` ошибок в окне при успешном втором прокси — **strike**
  (`strike_count=1`, `last_strike_at`). Второй strike — в следующем окне (3600 с; для демо —
  подготовка п. 6: окно 60 с) → `status=quarantine`, боты **переназначены** на прокси №2 и продолжают
  отвечать; алерт `ProxyQuarantined`. Сверка тем же SQL назначения из шага 5 +
  `curl -sG http://127.0.0.1:49090/api/v1/query --data-urlencode 'query=ALERTS{alertname="ProxyQuarantined"}'`.
- **b) Сбой обоих → без strike + TelegramUnreachable.** Перекрыть и прокси №2 (предварительно
  вернув №1 в active через карточку). Сбои у всех ACTIVE-прокси → общий сбой: `strike_count`
  **не растёт**, gauge `telegram_outage`=1, через `for: 5m` — алерт `TelegramUnreachable`:
  `curl -sG http://127.0.0.1:49090/api/v1/query --data-urlencode 'query=ALERTS{alertname="TelegramUnreachable"}'`.
  Пул из одного активного прокси — тот же случай общего сбоя, без автоштрафа.
  Восстановить оба прокси.
  Примечание (demo): при `PROXY_STRIKE_WINDOW_SECONDS=60` ключ outage истекает раньше `for: 5m`
  — для firing продлить ключ вручную (`SET proxy:outage … EX 600`) либо использовать окно 3600.
- **c) Пустой пул → error + ProxyPoolExhausted.** Перевести оба прокси в banned вручную из карточки
  (ручные статусы — шаг 5) → запустить/перезапустить бота → 🔴 `error` + алерт
  `ProxyPoolExhausted` (аналогичный curl-запрос). Вернуть прокси в active.
- **d) 401 не штрафует.** Отозвать токен `<TOKEN_BOT_A>` через @BotFather (`/revoke`) → RESTART бота
  в панели → 🔑 `invalid_token`; `strike_count` прокси **не изменился**. Вернуть боту рабочий токен
  (новый токен того же бота — identity совпадает).
  Примечание (demo): после успешной замены токена бот перезапускается АВТОМАТИЧЕСКИ — сервис сам
  публикует RESTART_BOT (`service.py:344`, identity-проверка `getMe().id == telegram_bot_id` на
  строках 336–337); нажимать RESTART после замены не нужно.
- Master Bot на клоне работает через `MASTER_BOT_PROXY_URL` (`MASTER_BOT_USE_PROXY=true`) — меню
  отвечает всё это время.
- **e) Планировщик: proxy.rehabilitate один раз за слот при 2 репликах (S-II.12).** Расписание
  `daily_at 03:00 UTC` + `catch_up`. Инженерная подготовка: состарить карантин прокси №1
  (после п. a он в quarantine):
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "UPDATE proxies SET last_ban_at = now() - interval '8 days' WHERE status='quarantine' AND purpose='store_bot';"`
- Перезапустить обе реплики после 03:00 UTC: `docker compose restart bot_worker` → catch-up слот.
  Примечание: если слот уже исполнен сегодня (catch-up при старте) — DEL Redis-lock **недостатен**,
  runner помечает слот done в памяти (`_done`) — нужен рестарт воркеров.
- Сверка «один раз за слот»:
  `curl -sG http://127.0.0.1:49090/api/v1/query --data-urlencode 'query=sum by (result) (increase(scheduler_runs_total{task="proxy.rehabilitate"}[1h]))'`
  — суммарно **1** успешный запуск (не 2); в логах публикация у одного лидера:
  `docker compose logs --since 10m bot_worker | grep -i rehabilitate`.
- Результат: прокси №1 снова `active`, `strike_count=0` (SQL назначения из шага 5).

**Ожидаемый результат:** strike только при корреляции пула; 2 strike → карантин с переназначением;
общий сбой (в т.ч. пул из одного прокси) — без strike, `TelegramUnreachable`; пустой пул — `error` +
`ProxyPoolExhausted`; 401 — без штрафа; Redis-lock даёт одного лидера на слот; просроченный карантин
(>7 дней) реабилитирован идемпотентно; `scheduler_runs_total` растёт один раз.

Статус 2026-12-01: **a ✅** — сбой demo-proxy-1 симулирован подменой URL в БД (панель URL менять
не умеет); первая попытка — outage_suspected (корреляция требует ok-марков реального трафика
другого ACTIVE-прокси → добавлен бот B 9115592868 на demo-proxy-3); strike 1 в 15:58:15;
после повторного RESTART: strike 2 в 16:11:33 → quarantine (released_bots=1), бот A переназначен
на demo-proxy-3 за ~1 с, оба бота running; ProxyQuarantined pending 16:32:17 → firing 16:32:47.
ДЕФЕКТ-КАНДИДАТ (triage после демо, follow-up раунд 3 п.3): строгое равенство порогу
runtime.py:163–166 → один report_failure за серию, автокарантин при постоянно мёртвом прокси
недостижим. **e ✅** — карантин состарен (last_ban_at 2026-11-23); один запуск за слот:
лидер worker-1 опубликовал 16:35:31.132, worker-2 — slot_taken 16:35:42 без второй публикации;
scheduler_runs_total published=1.007 (экстраполяция increase), error/skipped=0; demo-proxy-1 →
active, strike_count=0; ProxyQuarantined resolved; URL demo-proxy-1 остаётся мёртвым для п. b.
Стенд: в Prometheus клона не было app-метрик (.env унаследовал двуххостовые OBS_* 10.10.0.2) —
починено не кодом: OBS_* → docker-имена, ALLOY_SINGLE_HOST=1, alloy/master_bot/bot_worker
пересозданы с overlay compose.single-host.yml; caddy-резолв и urgentry-доставка восстановлены;
up: app×3 + postgres/redis/rabbitmq/node.
**b ✅** — остановлен v2ray (demo-proxy-3), demo-proxy-1 уже с мёртвым URL → общий сбой:
органический вердикт 16:55:11 outage_suspected ok_others=0, strike_count всех прокси 0 на всём
окне, gauge telegram_outage=1, боты running (bounded retry). Нюанс demo-конфига: TTL ключа
proxy:outage = PROXY_STRIKE_WINDOW_SECONDS=60 < `for: 5m` — .pending сбрасывался, firing при
demo-окне невозможен (в production 3600 — успевает; не дефект кода). Суррогат (утверждён):
продление proxy:outage ex 600 в 17:18:45 → pending 17:19:05 → FIRING 17:24:06 → TG-доставка
17:24:46 (notifications 3→4) → DEL ключа → resolved 17:25:01 → resolved-доставка 17:29:31
(задержка до group_interval=5m — дизайн AM, не дефект); failed=0. Органический вердикт без
strike подтверждён отдельно. Стенд: TG-доставка хаком (ALERT_TELEGRAM_* из dev .env + proxy_url
в /tmp/alertmanager.yml + reload); правильный фикс ALERT_TELEGRAM_PROXY_URL — батч после демо
(follow-up раунд 3 п.4).
**c ✅** — все три прокси banned (proxy.ban 17:36:46/54) → боты error/no_proxy_available
(B 17:36:59 при отвязке баном, A 17:37:38 после RESTART 17:37:29 — runtime-ветка worker.py:355);
ProxyPoolExhausted pending ~17:37:38 → firing 17:39:29 → TG-доставка 17:39:49 (notifications 5→6).
Восстановление: proxy.activate 17:48:10/18 → боты running БЕЗ явного RESTART (reconcile,
17:48:42/44), оба на demo-proxy-1 (выбор ORDER BY strike_count, load, id при равных strike/load;
capacity 20 вмещает обоих). Алерт гаснет штатно: capacity-ветка сразу false, ветка
`increase(bots_no_proxy_total[5m])>0` держит firing до ~5 мин после последнего blocked-start →
resolved ~17:53–17:54 (проверено: ALERTS пусто).
**d ✅** — /revoke у BotFather → RESTART 17:52:35 (audit bot.restart) → 🔑 invalid_token,
strike demo-proxy-1 = 0 (401 не штрафует); новый токен того же бота 17:54:17 (audit
bot.token_replaced, actor 421250556) → AUTO-RESTART без нажатия RESTART: сервис сам публикует
RESTART_BOT (service.py:328–346, команда на строке 344; identity-проверка getMe().id ==
telegram_bot_id, строки 336–337 — дизайн R-II.7), bot_command_done 17:54:18.06 в обоих воркерах
без отдельного audit bot.restart → бот running 17:54:53, telegram_bot_id=9277247574 не изменился,
restart_revision=6. invalid_token-фаза отдельно не аудируется (только смена статуса).
Шаг 6 закрыт: a/b/c/d/e ✅.
- [x] Пройдено

### 7. Масштабирование: scale=2, перехват lease, sum(active_bots) (S-II.7)
**Шаги (команды клона):**
- Убедиться в 2 репликах: `docker compose ps bot_worker` (при необходимости:
  `docker compose up -d --no-deps --no-build --scale bot_worker=2 bot_worker`).
- Найти владельца бота по метрике (instance = имя контейнера):
  `curl -sG http://127.0.0.1:49090/api/v1/query --data-urlencode 'query=active_bots'`
  — у одной реплики значение 1, у другой 0.
- Остановить реплику-владельца: `docker stop tg_shop_ii_acceptance-bot_worker-<N>` (N из instance выше).
- Подождать TTL lease (30 с) + reconcile (~до минуты); написать боту магазина `/start`.
- Сверка: `curl -sG http://127.0.0.1:49090/api/v1/query --data-urlencode 'query=sum(active_bots)'`
  = числу ботов в статусе running:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT count(*) FROM bots WHERE status='running';"`
- Вернуть реплику: `docker start tg_shop_ii_acceptance-bot_worker-<N>`.

**Ожидаемый результат:** бот закреплён ровно за одной репликой; после остановки владельца вторая
реплика перехватывает бота после TTL, бот снова отвечает; `sum(active_bots)` = числу running.

Статус 2026-12-01: владелец worker-1 (active_bots=2) остановлен 17:58:54 → перехват worker-2
за ~16 с (graceful shutdown освобождает lease, оба lease у worker-2 в 17:59:10) → /start боту A
answered (click-log: command 18:02:51, callback 18:03:20, user 421250556) → sum(active_bots)=2=
running (БД count=2) → worker-1 возвращён 18:03:52, обе реплики healthy; боты остались на
worker-2 (штатно, ребалансировки нет, lease не перетягивается).
- [x] Пройдено

### 8. Heartbeat: WorkerHeartbeatMissing и degraded ready (S-II.8, повтор — уже проверено агентом)
**Шаги:**
- `docker compose stop bot_worker` (обе реплики).
- Через ~30–60 с: `curl -sG http://127.0.0.1:49090/api/v1/query --data-urlencode 'query=ALERTS{alertname="WorkerHeartbeatMissing"}'`
  → `alertstate="firing"` (в Grafana — Alerting → Alert rules).
- Readiness master_bot: `docker compose exec -T master_bot python -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8080/health/ready").read().decode())'`
  → HTTP 200, JSON `degraded` (bot_runtime не ok).
- Запустить: `docker compose up -d --no-deps --no-build --scale bot_worker=2 bot_worker` → алерт
  resolved, ready снова 200/ok.

**Ожидаемый результат:** firing при остановленных воркерах, degraded readiness, resolved после запуска.

Статус 2026-12-01 (повтор агентом): stop обеих реплик 18:05:46 → WorkerHeartbeatMissing
pending 18:06:27 → firing 18:07:27 (for:1m) → TG-доставка 18:08:07 (notifications 7→8);
readiness master_bot HTTP 200: `{"status": "degraded", "ready": true, … "heartbeat:bot_worker":
{"status": "degraded", "error": "HeartbeatMissingError"}}` (остальные checks ok) → compose up
--scale bot_worker=2 (с overlay) 18:08:08, обе healthy ~18:08:25 → alert resolved 18:08:33,
sum(active_bots)=2, readiness 200 ok, боты A/B running на demo-proxy-1 (ok-марк свежий);
resolved-уведомление в TG ожидается с задержкой до group_interval=5m (~18:13).
- [x] Пройдено

### 9. Логи ботов: telegram_bot_id, файлы, имя бота, подмена токена, restore (S-II.13)
**Шаги:**
- После активности Master Bot и бота магазина:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT DISTINCT telegram_bot_id FROM user_activity ORDER BY 1;"`
  — оба Telegram ID; файлы: `docker compose exec -T master_bot ls /app/logs/bots` — каталоги
  `bot_<telegram_bot_id>` для обоих.
- «Логи» → в просмотре событий источник — **имя бота** / «Master Bot» (не UUID).
- Карточка бота магазина → замена токена на `<TOKEN_BOT_B>` (чужой бот) → **отказ**
  (`bot_identity_mismatch`), бот продолжает работать со старым токеном.
- Удалить бота магазина (soft-delete) → «➕ Добавить бота» с тем же токеном → строка **восстановлена**:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT id, telegram_bot_id, status, deleted_at FROM bots;"`
  — тот же `id`/`telegram_bot_id`, `deleted_at` пуст.

**Ожидаемый результат:** события и файлы по `telegram_bot_id`; имя бота в просмотре; чужой токен
отклонён; повторное добавление — restore, не дубликат.

Статус 2026-12-01: п.1 ✅ — DISTINCT telegram_bot_id 9260725304/9277247574/9115592868
(468/14/5 событий), каталоги bot_<id> с 2026-12-01.log, источник именем бота / «Master»
(logs.py:113–129, строка 115); п.2 ✅ — подмена токена бота A на токен B → отказ
bot_identity_mismatch (service.py:336–337, отказ не аудируется), бот A running со старым
токеном (id 5961609b… не изменился); п.3 ✅ — soft-delete бота B (audit bot.deleted 18:15:53)
→ повторное добавление с тем же токеном → audit bot.restored 18:16:09, тот же id d29143ab… /
telegram_bot_id 9115592868, is_deleted=f (restore-механизм service.py:266–283,
_save_unbound_bot, аудит bot.restored/bot.added на строке 283); после restore бот B stopped
— для работы нужен START.
- [x] Пройдено

### 10. Раздел «Боты» — только в карточке магазина, изоляция модератора (S-II.14)
**Шаги:**
- Главное меню суперпользователя: кнопки «Боты» **нет**.
- Карточка магазина A → «Боты» (право `bots.manage` в scope магазина) → список со статусами.
- Под сотрудником-модератором магазина A: «Боты» видны только в карточке A; магазин B (не его)
  недоступен — чужие боты не видны (подмена callback закрыта серверной проверкой, покрыто тестами
  `test_dialog_bots`).

**Ожидаемый результат:** размещение и права соответствуют решениям 2026-11-15 (3); moderator не видит
чужие боты.

Статус 2026-12-01: ✅ главное меню суперпользователя без кнопки «Боты» (menu.py — кнопки нет);
раздел в карточке магазина, серверная изоляция модератора bots.py:55 (common.load_tenant,
проверка доступа к магазину; подмена callback закрыта, тесты test_dialog_bots); callback
модератора 687561396 в click-log 18:38–18:46 (Master Bot 9260725304 + бот A 9277247574);
визуальное подтверждение пользователя (10++).
- [x] Пройдено

### 11. Автоостановка ботов при деактивации/удалении магазина (S-II.15)
**Шаги:**
- Бот магазина A запущен (🟢). Карточка A → деактивировать → подтверждение
  «Деактивировать магазин? Боты магазина (1) будут остановлены.» → подтвердить.
- Покупатель пишет боту → тишина; сверка:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT status, last_error, is_active FROM bots;"`
  → `stopped` / `tenant_inactive`, `is_active` бота **не изменился**.
- Активировать магазин A → бот поднимается **сам** (reconcile), без ручного ▶️ → 🟢, отвечает.
- Удалить магазин A (подтверждение «Удалить магазин? Его можно будет восстановить. Боты магазина (1)
  будут остановлены, прокси освобождены.») → `proxy_id` у бота NULL (SQL назначения шага 5).
- Восстановить магазин A → прокси **назначен заново**, бот снова работает.

**Ожидаемый результат:** подтверждение с числом ботов; stopped/tenant_inactive; автоподъём после
активации; освобождение прокси при удалении и повторное назначение при restore.

Статус 2026-12-01: ✅ audit iam.tenant.deactivate 18:31:13 → activate 18:32:05 → delete 18:35:52
→ restore 18:36:25 (actor 421250556, все success); подтверждение «(2)» корректно — оба бота
принадлежат магазину A (tenant_id e3b11e7e… у 9277247574 и 9115592868); финал: оба running,
is_active=t не менялся при деактивации, proxy_id не NULL (A→demo-proxy-1, B→demo-proxy-3) —
прокси освобождён при delete и назначен заново при restore; автоподъём reconcile и тишина
покупателя подтверждены пользователем (11+++).
- [x] Пройдено

### 12. Часовые зоны: сотрудник, магазин, покупатель, effective, логи (S-II.16)
**Шаги:**
- Онбординг сотрудника: при добавлении — шаг выбора зоны; пропуск → `DEFAULT_TIMEZONE=UTC`.
  Сотрудник меняет свою зону в профиле (без `users.view`).
- Карточка магазина A → настройки → зона магазина (например `Europe/Riga`), запись требует
  `tenants.manage`.
- Покупатель: в боте МАГАЗИНА A (@ksk_shop_platform_ta_ba_bot, клиентский бот в bot_worker)
  под приветствием кнопка «Профиль» → пресеты зоны — **без нового `/start`-шага**.
- Effective-приоритет customer → tenant → default: покупатель без зоны получает время в зоне
  магазина; после выбора своей зоны — в своей.
- «Логи»: шапка «Часовой пояс: <зона сотрудника>», окна ввода периода — в его зоне; TXT-экспорт —
  в зоне сотрудника (UTC-префикс и UUID сохранены). Неоднозначный/несуществующий локальный ввод
  (DST) — понятная ошибка.
- Сверка: `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT telegram_user_id, timezone FROM users WHERE telegram_user_id=421250556;" -c "SELECT name, timezone FROM tenants;" -c "SELECT telegram_user_id, timezone FROM customers LIMIT 5;"`

**Ожидаемый результат:** валидные IANA-значения, UTC-fallback; effective-приоритет соблюдён; логи и
экспорт в зоне сотрудника.

Статус 2026-12-01: частично — users.timezone: 421250556=UTC (сменена при проверке),
687561396=Europe/Moscow; tenants: A=Europe/Riga (iam.tenant.update 18:41:05), B=UTC;
effective-приоритет и логи/экспорт в зоне сотрудника подтверждены пользователем визуально
(12++); код: effective_customer_timezone shared_kernel/timezones.py:66, project_for_display
logging/time_display.py:8 (используется в logs.py:118–121).
Профиль покупателя ✅ (остаток закрыт): customers.timezone 687561396 = **Europe/Moscow**
(была NULL), language_code=ru; до выбора профиль показывал effective-зону магазина
Europe/Riga (customer NULL → tenant), после выбора — свою Europe/Moscow, заголовок
обновляется (_profile_text/_profile_view router.py:232–241/328, choose_timezone перерисовывает
профиль после set_timezone); effective customer→tenant→default —
effective_customer_timezone shared_kernel/timezones.py:66–72. Штатное поведение.
- [x] Пройдено

### 13. Прокси-подменю по типам, used/max, userbot 0/1 (S-II.17)
**Шаги:**
- «Прокси» → выбор типа: «Боты магазина» / «Подключение аккаунта Telegram (1 сессия)» — раздельные
  списки; карточка построчно: тип, имя, маскированный адрес, штрафы, занятость **used/max**, бан.
- Добавить `<PROXY_URL_UB>` с типом userbot → занятость **0/1** (`max_bindings=1`); store-подбор
  его **не занимает** (изоляция пулов).
- Инженерная сверка (резервирование userbot выполняет механизм подключения аккаунта — веха III;
  конкурентная 1:1-привязка и release→карантин покрыты интеграционными тестами `test_proxy_pool`):
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT purpose, status, max_bindings, reserved_by FROM proxies;"`
- Освобождение userbot-прокси → `quarantine` **без автоактивации**; плановая реабилитация
  (шаг 6) его **не трогает** — `proxy.rehabilitate` только для `store_bot`. При ручной проверке:
  перевести userbot-прокси в карантин через карточку, состарить `last_ban_at` (SQL шага 6, заменив
  `purpose='store_bot'` на `purpose='userbot'`) и убедиться, что после слота реабилитации он остался
  в quarantine.

**Ожидаемый результат:** раздельные пулы и списки; used/max виден; userbot 0/1; карантин userbot
не реабилитируется автоматически.

Статус 2026-12-01: ✅ demo-userbot-1 purpose=userbot, max_bindings=1, reserved_by NULL,
used 0/1 (ботов на нём нет); store-подбор исключает userbot (proxy_repository.py:81/94
_available purpose==store_bot; тест test_store_selection_never_sees_userbot:731); подменю
по типам и карточки построчно — визуально 13++. Инженерная проверка
карантин-не-реабилитация: userbot → quarantine + last_ban_at 8 дней (19:02:52) → DEL lock
+ docker restart воркеров → слот: лидер worker-1 published 19:02:57.024, scheduled_task_done
**rehabilitated=0**, worker-2 slot_taken 19:02:58; demo-userbot-1 ОСТАЛСЯ quarantine
(rehabilitate фильтрует purpose==store_bot — proxy_repository.py:185, tasks.py
proxy.rehabilitate); scheduler_runs_total published=1.008 (≈1), error/skipped=0; возвращён
в active 19:03:49. Тесты 1:1/release→quarantine: test_parallel_userbot_reservation_single_winner:763,
test_userbot_release_quarantine_without_auto_activation:796. Нюанс: compose up без изменения
конфига не пересоздаёт контейнеры («Running») — для сброса in-memory _done нужен docker restart.
- [x] Пройдено

### 14. Рассылки: кнопка-link, предпросмотр, медиа, доставка, отчёт (S-II.18)
**Шаги:**
- Карточка магазина A → «Кнопки рассылок» → создать кнопку типа **link** (текст + URL).
- «Рассылки» → создать рассылку: текст, медиа (картинка), кнопка из шаблона → «Предпросмотр» —
  бот присылает предпросмотр отдельным сообщением, затем «Предпросмотр отправлен выше. Запустить
  рассылку?» → «🚀 Запустить».
- Покупатель магазина A получает сообщение с медиа и кнопкой-ссылкой; покупатель магазина B
  (другой магазин) — **ничего**.
- Отчёт создателю рассылки: счётчики доставлено/заблокировано/ошибки. Сверка:
  `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "SELECT status, count(*) FROM mailing_deliveries GROUP BY status;" -c "SELECT status FROM mailings ORDER BY created_at DESC LIMIT 1;"`

**Ожидаемый результат:** snapshot+QUEUED+outbox атомарны; доставка только покупателям своего магазина
(SENT/BLOCKED/FAILED в `mailing_deliveries`); отчёт сотруднику соответствует счётчикам.

Статус 2026-12-01: частично — кнопка link localhost:8000 → предпросмотр падал быстрым
TelegramAPIError (BUTTON_URL_INVALID-кандидат; исключение глотается без лога mailings.py:457–459);
новая кнопка test-link https://example.com → предпросмотр ✅ → запуск 19:26:36 → QUEUED
(mailing_queued 19:26:50, total_recipients=2, snapshot+outbox атомарны). Изоляция B:
покупателей магазина B нет (0) — тривиальная. **БЛОКЕР: доставка не идёт** — outbox-строка
id=17 queue='bot.mailings' висит attempts_count=0 (relay её не забирает): SharedOutboxRelay
создан без queues (scheduler.py:132–137) → fetch только OUTBOX_QUEUE='bot.commands'
(outbox.py:33/109); очередь bot.mailings messages=0 consumers=2. ДЕФЕКТ-КАНДИДАТ
(task-13b, triage): relay не сконфигурирован на очередь bot.mailings — рассылки навсегда QUEUED.
Старая DRAFT fff3953e с localhost-кнопкой оставлена (не запускать).
ФИКС: relay RELAY_QUEUES=(bot.commands,bot.mailings) закоммичен 6c6aab7 (review x2 зелёный,
integration 55 / unit 1705+2skip / mypy / Ruff), деплой на клон (git pull → 6c6aab7, образ
пересобран, воркеры пересозданы с overlay, healthy 19:56:21) → outbox id=17 доставлен →
рассылка 3be8affc COMPLETED 19:56:17 (sent=2, blocked=0, failed=0; mailing_finished/mailing_done
в логах), mailing_deliveries SENT×2 (покупатели магазина A), отчёт создателю ✅ (нет
mailing_report_failed/skipped в логах, отправка через Master Bot). Изоляция B тривиальная
(покупателей B нет, 0). Боты A/B снова running 19:56:45/46.
- [x] Пройдено

## Журнал результатов

| Сценарий | Результат (✅/❌) | Комментарий |
|---|---|---|
| S-II.1 (шаг 0) | ✅ | 2026-12-01: make superuser rc 0, повтор идемпотентен (1 активный superuser); audit iam.superuser.grant actor=system telegram_bot_id=NULL (по дизайну CLI); /start в click-log (staff/command, telegram_bot_id=9260725304); onboarding зоны пройден, users.timezone=Europe/Moscow, главное меню получено |
| S-II.2 (шаг 1) | ✅ | 2026-12-01: меню 6 разделов ✅; посторонний — тишина ✅; группы игнорируются ✅; click-log только staff/421250556, telegram_bot_id=9260725304, без свободного текста; деактивированный сотрудник → тишина ✅ (2026-12-01) |
| S-II.3 (шаг 2) | ✅ | 2026-12-01: магазины A/B ✅; сотрудник 687561396 moderator+привязка A ✅; роль test-role-a ✅; override cases.view до 2026-12-10 ✅; аудит цепочки (actor 421250556, все success) ✅; антиэскалация — UI-запрет вручную ✅ + тесты ✅; «Назад» — сетевой таймаут Telegram, не дефект; источники фактических прав ✅; меню модератора без админ-разделов ✅ |
| S-II.4 (шаг 3) | ✅ | 2026-12-01: maintenance вкл → заглушка у 687561396 ✅, выкл → работа ✅; retention 3→2 мес. с подтверждением ✅, partman.part_config='2 months' ✅; аудит maintenance ×2 + retention (actor 421250556, success) ✅; заглушка клиентского бота подтверждена в шаге 5 ✅ (2026-12-01) |
| S-II.5 (шаг 4) | ✅ | 2026-12-01: draft/Apply/Cancel/Clear ✅; scoped-селекторы/окна периода ✅; обе сортировки ✅; keyset двусторонний ✅; TXT-документ (шапка Europe/Moscow, 47.3+UUID, applied-фильтры) ✅; экспорт в click-log 13:50:17 UTC callback «HQvVsQ\x1Dexport» (отдельного action_type=export нет); всего событий 211 |
| S-II.6 (шаг 5) | ✅ | 2026-12-01: прокси demo-proxy-1 (socks5, active) + demo-proxy-3 (v2ray на 0.0.0.0, заменил loopback demo-proxy-2), ручные BANNED/ACTIVE с подтверждением ✅; бот 9277247574 running через demo-proxy-1, Fernet-токен ✅; STOP/START через outbox (audit bot.stop 15:25:21 / bot.start 15:25:47, relay вычерпан) ✅; покупатель 687561396: language_code=ru, first_bot_id, customer click-log ✅; UX языка и 🟡 starting — дизайн; невалидный токен отклонён на getMe ✅; maintenance-заглушка клиентского бота ✅ |
| S-II.7 (шаг 7) | ✅ | 2026-12-01: владелец worker-1 (active_bots=2) остановлен 17:58:54 → перехват worker-2 за ~16 с (graceful shutdown освобождает lease); /start боту A answered на выжившей реплике (click-log command 18:02:51); sum(active_bots)=2=running; worker-1 возвращён 18:03:52, обе healthy, боты остались на worker-2 (штатно) |
| S-II.8 (шаг 8) | ✅ | 2026-12-01 повтор агентом: stop обеих реплик 18:05:46 → WorkerHeartbeatMissing firing 18:07:27 (for:1m) → TG 18:08:07 (notif 7→8); readiness 200 degraded (heartbeat:bot_worker HeartbeatMissingError, ready=true) → restart 18:08:08 → resolved 18:08:33, ready ok, sum=2, боты running; resolved-TG ожидается до group_interval 5m |
| S-II.9 | — | CI/CD deferred (нет договорённостей с заказчиком) |
| S-II.10 | ✅ | make test-report на клоне принят агентом |
| S-II.11 (шаги 5–6) | ✅ | добавление прокси — шаг 5; вводная часть выполнена ✅ (шаг 5), runtime — шаг 6 закрыт a/b/c/d/e; a ✅ (strike→карантин→переназначение, ProxyQuarantined firing→resolved; дефект-кандидат runtime.py:163–166 — triage после демо); b ✅ (outage без strike, TelegramUnreachable firing→resolved, доставка в TG-группу; суррогат TTL: demo-окно 60 с < for:5m); c ✅ (banned-пул → error/no_proxy_available → ProxyPoolExhausted firing 17:39:29 → TG 17:39:49; восстановление ACTIVE+reconcile, боты на demo-proxy-1, алерт гаснет через 5m-ветку bots_no_proxy_total); d ✅ (401 без strike; замена токена → auto-RESTART service.py:344, identity совпал, running); суррогаты: подмена URL для сбоя, proxy:outage ex 600 для firing |
| S-II.12 (шаг 6) | ✅ | 2026-12-01: один лидер/один запуск за слот (публикация worker-1 16:35:31, второй воркер slot_taken 16:35:42); scheduler_runs_total published=1, error/skipped=0; идемпотентная реабилитация demo-proxy-1 → active, strike_count=0; ProxyQuarantined resolved; примечание: слот в памяти воркера (_done) — DEL lock недостаточен, нужен рестарт |
| S-II.13 (шаг 9) | ✅ | 2026-12-01: п.1 telegram_bot_id в click-log (3 id) и файлах bot_<id>, источник именем (logs.py:115); п.2 чужой токен → bot_identity_mismatch (service.py:336–337), бот A работает; п.3 soft-delete B 18:15:53 → restore тем же id d29143ab… 18:16:09 (bot.restored, service.py:266–283), не дубликат; после restore B stopped (нужен START) |
| S-II.14 (шаг 10) | ✅ | 2026-12-01: главное меню без «Боты» (menu.py), раздел в карточке магазина; изоляция модератора bots.py:55 (load_tenant) + test_dialog_bots; callback 687561396 в click-log 18:38–18:46; визуально 10++ |
| S-II.15 (шаг 11) | ✅ | 2026-12-01: iam.tenant.deactivate 18:31:13 → activate 18:32:05 → delete 18:35:52 → restore 18:36:25 (success); «(2)» — оба бота магазина A; is_active не менялся, прокси освобождён/назначен заново (A→proxy-1, B→proxy-3), автоподъём reconcile; визуально 11+++ |
| S-II.16 (шаг 12) | ✅ | 2026-12-01: users 421250556=UTC/687561396=Europe/Moscow, магазин A=Europe/Riga (update 18:41:05); effective и логи/экспорт в зоне сотрудника подтверждены (12++); профиль покупателя ✅: customers.timezone 687561396=Europe/Moscow (effective Riga→своя Moscow, заголовок обновляется, timezones.py:66–72) |
| S-II.17 (шаг 13) | ✅ | 2026-12-01: demo-userbot-1 userbot max_bindings=1 used 0/1, изоляция store-подбора (proxy_repository.py:81/94, тест:731); подменю/карточки визуально 13++; карантин userbot + 8 дней → слот реабилитации rehabilitated=0, остался quarantine (store-only filter proxy_repository.py:185), published=1; возвращён active; тесты 1:1/release:763/796 |
| S-II.18 (шаг 14) | ✅ | 2026-12-01: предпросмотр ✅ с test-link https://example.com (localhost-кнопка давала быстрый TelegramAPIError — BUTTON_URL_INVALID-кандидат); запуск QUEUED 19:26:36, snapshot+outbox атомарны; БЛОКЕР-ДЕФЕКТ relay (fetch только bot.commands) найден в приёмке и исправлен: RELAY_QUEUES=(bot.commands,bot.mailings), коммит 6c6aab7, деплой на клон → outbox id=17 доставлен, рассылка COMPLETED 19:56:17, deliveries SENT×2, отчёт создателю ✅; изоляция B тривиальная (0 покупателей); старая DRAFT fff3953e оставлена (не запускать) |

После приёмки: вернуть `PROXY_STRIKE_WINDOW_SECONDS=3600` в `.env` клона (если менялся), снять
демо-данные по договорённости; результаты сверки БД/метрик фиксирует агент.

**Демо завершено 2026-12-01: шаги 0–14 ✅, S-II.1–8/10–18 ✅, S-II.9 deferred (CI/CD);
критический дефект relay bot.mailings найден и исправлен в ходе приёмки (коммит 6c6aab7).**

## Follow-up раунды 3–6 (2026-12-02)

Замечания пользователя по итогам демо; все пункты исправлены и **подтверждены пользователем вручную**.

| Раунд | Пункты | Коммиты |
|---|---|---|
| Раунд 3 (10/10) | пп. 1, 3, 4, 5; пп. 2, 6, 7 (logs last — обратный keyset, offset удалён); пп. 8, 9, 10 | `0d95fa4`, `da4f392`, `9f3e699` |
| Pager-фикс | hide_on_single_page в зоне сотрудника (дефект «1 ‹ 1 › 1») | `cff22d5` |
| Раунд 4 | профиль клиентского бота (2 кнопки «Язык»/«Часовой пояс»), полный edit кнопки рассылки (префилл + «Оставить текущее»), «Редактировать» в DRAFT, notice BUTTON_URL_INVALID, заглушка пустого списка, notice START; единый текстовый pager во всех окнах (choices-фильтр logs — со стрелками, подтверждено) | `c39ea4e`, `a3388da` |
| Раунд 5 | edit рассылки: промпт текста с текущим значением + «Оставить текущее», шаг бота «Оставить текущего»; notice невалидного URL кнопки; быстрый START (~1–2 с вместо ~31 с) | `cd98933` |
| Раунд 6 | медиа-гигиена: поздние фото/альбом удаляются, «первое медиа» сохраняется | `11490ae`, `215bcad` |
| Docs | «Освобождение привязки» (bot-runtime.md), гайд «Панель „Прокси“», ALERT_TELEGRAM_BOT_PROXY_URL / PROMETHEUS_EXTERNAL_URL / TENANTS_USE_PROXY | `76f2b34` |

Произвольная timezone вне пресетов — отложена к вехе III (решение пользователя, 2026-12-02).
Демо-отклонение `PROXY_STRIKE_WINDOW_SECONDS=60` возвращено к `3600` перед финальным отчётом.

**Веха II принята.**
