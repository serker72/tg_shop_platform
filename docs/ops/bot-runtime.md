# Среда выполнения ботов (bot runtime): пул прокси

## Контракт task-09: bounded dispatch

`app/entrypoints/bot_worker/commands.py` принимает dedupe claim с TTL 120 секунд и
ограничивает один вызов runtime adapter таймаутом 100 секунд (запас 20 секунд).
Превышение лимита отменяет adapter task, освобождает только claim своего owner и
возвращает transient `NackMessage(requeue=True)`. Поэтому обычная повторная
доставка не получает новый claim до завершения bounded dispatch. Продление claim
(heartbeat/renewal) намеренно не реализуется в task-09 и относится к task-10/11.


Боты магазинов (и, опционально, Master Bot) обращаются к Telegram через прокси (proxy), чтобы бан
одного IP не останавливал все боты. Код: `app/modules/bot_manager/proxy_service.py`
(`ProxyPoolService`), `proxy_health.py` (`ProxyHealthTracker`, `probe_handshake`),
`sessions.py` (`build_bot_session`), настройки `ProxySettings` (`app/core/config.py`).

## Пул и назначение
- Прокси хранятся в таблице `proxies` (URL зашифрован, уникальность по `url_hash`), управляются в
  панели Master Bot (право `proxies.manage`): добавить / забанить / активировать. Схемы: `socks5`,
  `socks4`, `http` (`scheme://[user:pass@]host:port`, порт обязателен; схема и хост
  приводятся к нижнему регистру до хеширования, поэтому `SOCKS5://Host:1` и `socks5://host:1` — один прокси);
  прокси `https://` не поддерживаются `aiohttp-socks`/`python-socks`.
- Бот привязывается через `bots.proxy_id`; нагрузка прокси — `COUNT` его живых ботов (не
  хранится). `assign_proxy` блокирует строку прокси (`FOR UPDATE`) и пересчитывает, поэтому
  effective-лимит `LEAST(PROXY_MAX_BOTS_PER_IP, proxies.max_bindings)` соблюдается при
  параллельных назначениях (env-переменная остаётся глобальным IP-cap). Привязка липкая (sticky):
  ACTIVE-прокси, не превысивший лимит, сохраняется. Порядок выбора: меньше страйков (strikes), затем меньше нагрузка, затем id.

### Назначение и ёмкость (task 13a, R-II.18)
- `proxies.purpose` — `store_bot` (боты магазинов, default) или `userbot` (выделенное
  подключение юзербота, строго 1:1). Подбор/выдача ботов магазинов видит только `store_bot`
  ACTIVE; корреляция сбоев (`report_failure`) и `proxy_free_capacity` — тоже только `store_bot`.
- `proxies.max_bindings` — ёмкость прокси (CHECK `>= 1`; для `userbot` CHECK строго `= 1`).
  Новые строки получают default 1; миграция backfill существующих строк — `max_bindings=20`
  (действовавший лимит), привязки `bots.proxy_id` не сбрасываются.
- Резервирование userbot (W6 cutover: источник истины — живая сессия, маркер
  `proxies.reserved_by` удалён ревизией `proxy_reserved_by_cutover`):
  `UserbotService.start_onboarding` атомарно захватывает свободный ACTIVE userbot-прокси
  (`SELECT … WHERE purpose='userbot' AND status='active' AND NOT EXISTS(живая сессия)
  AND NOT is_deleted ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED`) и создаёт строку
  `tenant_userbot_sessions`. Занятость = наличие живой сессии; partial UNIQUE
  `uq_tenant_userbot_sessions_proxy_id WHERE NOT is_deleted` — финальный гарант 1:1.
  Конкурентные захваты дают ровно один успех.
- Освобождение (`revoke_session`/tombstone сессии) и `ban` занятого userbot-прокси
  (tombstone сессии + `quarantine`, Q5-A) переводят прокси в `quarantine` БЕЗ автоактивации:
  плановый `rehabilitate` работает только со `store_bot`, вернуть userbot-прокси в ACTIVE
  можно лишь вручную. Legacy `reserve_userbot_proxy`/`release_userbot_proxy` удалены.
- Редактирование в панели: смена `purpose` у занятого прокси (живые боты или живая
  userbot-сессия) запрещена; уменьшение `max_bindings` ниже фактической занятости запрещено.
  Все операции — с серверной проверкой `proxies.manage`.
- Нет свободного ACTIVE-прокси -> `NoProxyAvailableError` (бот не запускается).
- Логи, ошибки и `repr` показывают только `scheme://host:port` (`mask_proxy_url`).

### Освобождение привязки
- Остановка бота (STOP, `is_active=false`) привязку **сохраняет** (`BotControlService.stop`
  не трогает `proxy_id`): при следующем старте бот возвращается на тот же прокси, пока тот
  ACTIVE и не превысил лимит (липкая привязка, см. выше).
- Привязку освобождают: soft-delete бота (`BotControlService.deactivate` — `proxy_id=None`),
  карантин прокси по страйкам (`register_strike` -> `release_bots`, см. ниже) и ручной бан
  прокси (`ProxyPoolService.ban` тоже отвязывает всех его ботов).
- Деактивация магазина (`stop_tenant(reason="tenant_inactive")`): боты переводятся в
  `stopped` (`last_error=tenant_inactive`), привязки **сохраняются** — после активации
  магазина reconcile поднимает ботов на их прежних прокси.
- Удаление магазина (`stop_tenant(reason="tenant_deleted")`): боты останавливаются
  (`last_error=tenant_deleted`) и их прокси освобождаются (`release_proxy` в той же
  транзакции). После restore магазина боты снова включаются и при запуске получают прокси
  заново: воркер вызывает `assign_proxy` (сохранившаяся привязка переиспользуется,
  отсутствующая назначается).
- **Бан прокси, на котором уже работают боты** (ручной бан в панели «Прокси» или карантин по
  страйкам): сам бан только отвязывает ботов (`proxy_id=NULL`, `is_active` и статус не меняются).
  Уже запущенный раннер продолжает поллинг через этот прокси до следующей сверки — окно
  до `BOT_RECONCILE_INTERVAL_SECONDS` (10 с) плюс остановка раннера (до 10 с), т.е. ≤ ~20 с.
  Сверка видит расхождение (привязка пуста или прокси не ACTIVE) → останавливает раннер →
  запускает бот заново с автоназначением свободного прокси (`assign_proxy_in_transaction`), без
  действия оператора. Если свободного прокси нет — бот остаётся активным со статусом `error` и
  `last_error=no_proxy_available`, каждая сверка повторяет попытку: как только прокси добавят или
  активируют, бот запустится сам. Карточка бота в это время показывает «Прокси: —» с подсказкой.
  Действия оператора: добавить прокси, «Активировать» забаненный или увеличить ёмкость
  («✏️ Изменить»).

### Панель «Прокси» (Master Bot)

Пользовательский интерфейс пула; код —
`app/modules/bot_manager/presentation/tg_master/proxies.py`.

- Вход — кнопка «Прокси» в главном меню по праву `proxies.manage`; сначала выбор пула:
  «Боты магазина» (`store_bot`) или «Подключение аккаунта Telegram (1 сессия)» (`userbot`).
- Строка списка: 🟢/⚪ (ACTIVE или нет), маркер бана (— / ⛔ banned / ⚠️ карантин), имя
  (длиннее 24 символов обрезается), ⚡страйки, занятость `used/max`.
- «➕ Добавить прокси»: имя (до 60 символов: буквы, цифры, пробел, дефис, подчёркивание;
  URL в поле имени отвергается, сообщение с URL/кредами удаляется) -> ёмкость (только
  `store_bot`: кнопка «Использовать N» — снимок `PROXY_MAX_BOTS_PER_IP`, либо ручной ввод
  числа ≥ 1; у userbot строго 1, шаг пропускается) -> URL с кредами
  (`scheme://[user:pass@]host:port`). Сообщение с URL удаляется до сохранения; если удалить
  не удалось — ввод не принимается, сообщение нужно удалить вручную и повторить. В карточке
  адрес показывается маскированным (`scheme://host:port`).
- Карточка построчно: назначение; 🟢/⚪ + имя; маскированный адрес; «штрафы: N»;
  «боты: used/max» (для userbot — «сессии: used/max»); «бан: дата UTC» или «—».
- «Заблокировать» (если не banned) — с подтверждением «Да»; предупреждение «все назначенные
  боты будут отвязаны» показывается только при привязанных ботах. «Активировать» (если не
  ACTIVE) — тоже с подтверждением; возвращает в ACTIVE со сбросом страйков. При параллельном
  изменении — «Карточка прокси устарела. Повторите действие.»
- «✏️ Изменить» — назначение и ёмкость (запреты занятого прокси и ёмкости ниже занятости —
  см. «Назначение и ёмкость» выше); «Использовать N» — снимок `PROXY_MAX_BOTS_PER_IP` для
  целевого типа `store_bot`; перевод в userbot выставляет ёмкость 1.

## Сбои, страйки, сбой Telegram (outage)
- Поллер (poller) отмечает успех (`proxy:ok:{id}`) и, после `PROXY_FAILURE_THRESHOLD`
  ошибок подряд, сбой (`proxy:fail:{id}`) в Redis с TTL
  `PROXY_STRIKE_WINDOW_SECONDS`, затем вызывает `report_failure`.
- `report_failure` смотрит на ДРУГИЕ активные прокси:
  - ни один из них не был успешен в окне, или доля сбойных
    `>= PROXY_OUTAGE_RATIO` -> **outage** (недоступен Telegram/сеть, а не прокси): без
    страйка, gauge `telegram_outage=1` (сбрасывается первым успехом), лог уровня warning;
  - иначе -> **страйк** сообщившего прокси (не более одного за окно: Redis
    `proxy:strike:{id}` `SET NX EX`; без Redis — по `last_strike_at`).
  - Redis недоступен -> вердикт `error`, без страйка (fail-closed).
- **Пул из одного прокси не получает автоматических страйков**: вердикт `single_proxy`, только
  метрика/алерт; решение принимает оператор (забанить / заменить прокси).
- `strike_count >= PROXY_STRIKES_TO_QUARANTINE` -> `quarantine`, `last_ban_at=now`, все его
  боты отвязываются (их id возвращаются для перезапуска с другим прокси).
- `rehabilitate` (задача планировщика, task 03b) возвращает **store_bot**-прокси, находящиеся в
  карантине дольше `PROXY_QUARANTINE_DAYS`, в ACTIVE с `strike_count=0` (идемпотентно).
  Освобождённые userbot-прокси остаются в карантине до ручного решения. `banned` — только вручную.
- `probe_handshake` отличает мёртвый прокси (`proxy_dead`: не удаётся подключение/авторизация на прокси) от
  блокировки Telegram (`telegram_blocked`: туннель открыт, TLS/HTTP к `api.telegram.org` не проходит).

401 от Telegram — невалидный токен, никогда не страйк прокси.

## Метрики: какой процесс что экспортирует
| Серия | Процесс | Источник | Агрегация |
|---|---|---|---|
| `proxy_failure_verdicts_total{verdict}` (`strike`, `outage`, `single_proxy`, `deduplicated`, `error`) | `bot_worker` (каждая реплика) | счётчик в процессе | `sum by (verdict) (rate(...))` |
| `proxy_probe_total{result}` (`ok`, `proxy_dead`, `telegram_blocked`) | `bot_worker` | счётчик в процессе | `sum by (result) (rate(...))` |
| `telegram_outage` (0/1) | только `master_bot` | кеш в памяти результата `EXISTS proxy:outage`, опрос каждые 15 с | `max(telegram_outage)` |
| `worker_heartbeat_live{component}` (`bot_worker`, `scheduler`; 0/1) | только `master_bot` | кеш `has_live_heartbeat` (ZCOUNT), опрос каждые 15 с | `max by (component)` |
| `proxies{status,purpose}` (`active`, `quarantine`, `banned` × `store_bot`, `userbot`) | только `master_bot` | read-only SELECT пула (`ProxyRepository.list_with_load`), опрос каждые 15 с | `max by (status, purpose)` |
| `proxy_free_capacity` | только `master_bot` | сумма свободных слотов active **store_bot**-прокси (`LEAST(PROXY_MAX_BOTS_PER_IP, max_bindings) − load`, clamp ≥ 0 на прокси) | `max` |
| `bots{status}` (`stopped`, `starting`, `running`, `invalid_token`, `error`) | только `master_bot` | read-only `COUNT` bots по статусам (not deleted), тот же цикл 15 с | `max by (status)` |

Все значения меток экспортируются с `0`. Состояние outage общее: любой воркер устанавливает
`proxy:outage` (TTL `PROXY_STRIKE_WINDOW_SECONDS`) при вердикте `outage`, первый
успешный `mark_ok` любого воркера удаляет его. Ключи дедупликации страйков хранят токен владельца
(uuid4): неудачный страйк освобождает только свой ключ (Lua compare-and-delete). `master_bot` опрашивает ключ в фоновой задаче каждые 15 с (один асинхронный `EXISTS`, таймаут
2 с) и кеширует `(value, checked_at)`; `/metrics` только читает кеш и никогда не ждёт
Redis. Успешной проверки ещё не было или кеш старше 30 с (Redis недоступен) ->
`telegram_outage` не выводится (используйте `absent(telegram_outage)`), остальной `/metrics` работает.
Задача отменяется при остановке. Gauge может «мигать» (ключ outage установлен и снят
в пределах периода опроса или переустановлен следующим сбоем): `for:` правила
`TelegramUnreachable` (task 13) должен покрывать несколько периодов опроса.
Gauge пула из PostgreSQL (`proxies{status}`, `proxy_free_capacity`) и `worker_heartbeat_live`
экспортирует `master_bot` (task 13): фоновые мониторы опрашивают PG/Redis каждые 15 с и
кешируют снапшот; `/metrics` только читает кеш. Успешного опроса ещё не было или кеш старше
30 с -> серия не выводится (`absent(...)`), остальной `/metrics` работает. Свежий опрос без
живого heartbeat даёт `worker_heartbeat_live = 0` (например, `scheduler` при выключенном
планировщике). Алерты не фильтруют по `instance`: старые статические значения
(`master_bot:8080`) остаются в retention, новые — имена compose-контейнеров.

## Масштабирование (task 13)

```bash
docker compose up -d --scale bot_worker=N   # container_name у bot_worker нет
```

- Alloy scrape'ит реплики через `discovery.docker` (docker-socket-proxy): keep по
  compose-сервисам `master_bot|bot_worker` и сети `${PROJECT_NAME}_default`; лейбл
  `service` = имя compose-сервиса (совместимость дашбордов/правил), `instance` = имя
  контейнера (`tg_shop_platform-bot_worker-2`), `__address__` = IP контейнера:8080.
  Каждый таргет виден в `up{job="app"}`; статический fallback не нужен.
- Heartbeat: каждая реплика пишет `heartbeat:bot_worker` (ZSET, member `hostname:pid`,
  score — unix ts) каждые `OBSERVABILITY_HEARTBEAT_TTL_SECONDS / 3`; при двух репликах в
  ZSET два instance. `master_bot` регистрирует heartbeat как некритичный (Q20): нет живого
  бита -> `/health/ready` = `degraded`, HTTP 200 (не fail); `worker_heartbeat_live{component="bot_worker"}`
  = 0 и алерт `WorkerHeartbeatMissing` (for 1m = 2 × TTL).
- Lease/reconcile: захват `bot:lease:<uuid>` живёт `BOT_LEASE_TTL_SECONDS` (30 с); после
  остановки реплики её lease истекает, и другая реплика перехватывает бота на ближайшей
  сверке (`BOT_RECONCILE_INTERVAL_SECONDS`, 10 с). Штатная остановка освобождает lease
  сразу после завершения runner.
- Проверка: `sum(active_bots{service="bot_worker"})` = числу running-ботов в БД;
  `docker compose ps bot_worker` — все реплики healthy.

## Алерты bot runtime (task 13, `platform.yml`, группа `bot_runtime`)

| Алерт | expr | severity | for |
|---|---|---|---|
| `AppMetricsAbsent` | `absent(up{job="app", service="master_bot"})` | critical | 5m |
| `WorkerHeartbeatMissing` | `max by (env, host) (worker_heartbeat_live{component="bot_worker"}) == 0` или `count by (env, host) (up{service="master_bot"} == 1) unless on (env, host) count by (env, host) (worker_heartbeat_live{component="bot_worker"})` | critical | 1m |
| `ProxyPoolExhausted` | `proxy_free_capacity == 0 and on (env, host, instance) (proxies{status="active", purpose="store_bot"} > 0)` или `sum by (env, host, service) (increase(bots_no_proxy_total[5m])) > 0` | critical | 2m |
| `ProxyQuarantined` | `proxies{status="quarantine", purpose!="userbot"} > 0` (вечный карантин освобождённых userbot-прокси не алертит) | warning | 5m |
| `SchedulerTaskFailing` | `sum by (env, host, task) (increase(scheduler_runs_total{result="error"}[5m])) > 0` | warning | — |
| `TelegramUnreachable` | `max by (env, host) (telegram_outage) == 1` | critical | 5m |

Пустой пул при `TENANTS_USE_PROXY=false` не алертит: ветка ёмкости требует `active > 0`,
ветка блокировок растёт только при реальных отказах запуска (`bots_no_proxy_total`).
promtool-тесты: `ops/observability/prometheus/tests/rules_test.yml` (`make test-alerts`).

## Порядок блокировок
Сначала строка прокси, затем строка бота (`assign_proxy`, `register_strike`, `ban`): нет взаимоблокировки (deadlock)
между параллельным назначением и карантином/баном. Ошибка БД внутри `report_failure` даёт
вердикт `error` (логируется, учитывается в метрике), а не исключение в поллер.

## Параметры (`.env`)
| Переменная | По умолчанию | Назначение |
|---|---|---|
| `MASTER_BOT_USE_PROXY` | `false` | Master Bot через `MASTER_BOT_PROXY_URL` |
| `MASTER_BOT_PROXY_URL` | пусто | секрет (`APP_SECRETS`), обязателен при включённом флаге |
| `LOG_BOT_TOKEN` | пусто | секрет (`APP_SECRETS`), сервис-бот лог-каналов магазинов (`docs/ops/tenant-log-streams.md`); пусто = потоки отключены, сервисы стартуют штатно; прокси — как у Master Bot |
| `TENANTS_USE_PROXY` | `false` | боты магазинов через пул `proxies` |
| `PROXY_MAX_BOTS_PER_IP` | `20` | глобальный IP-cap; effective-лимит прокси = `LEAST(env, proxies.max_bindings)` |
| `PROXY_STRIKES_TO_QUARANTINE` | `2` | страйков до карантина |
| `PROXY_QUARANTINE_DAYS` | `7` | длительность карантина |
| `PROXY_STRIKE_WINDOW_SECONDS` | `3600` | окно дедупликации страйков и TTL отметок состояния |
| `PROXY_FAILURE_THRESHOLD` | `5` | ошибок бота подряд до `mark_fail` |
| `PROXY_OUTAGE_RATIO` | `0.5` | доля сбойных других прокси, означающая outage |

## Планировщик (scheduler; периодические задачи, только `bot_worker`)
Механизм: `app/core/scheduler` (`Schedule`, `ScheduledTask`, `TaskRegistry`,
`SchedulerRunner`); задачи и обработчики живут в модулях (`app/modules/bot_manager/tasks.py`).
Каждые `SCHEDULER_TICK_SECONDS` каждая реплика вычисляет плановый слот
`schedule.previous_fire(now)` (UTC) и выполняет `SET sched:lock:<task>:<slot ISO>Z <token> NX EX <ttl>`
(TTL = период + min(период, 1 ч); для ежедневных -> 25 ч). Победитель публикует
`{"task", "scheduled_at", "payload"}` в durable-очередь `tasks.<task>` (persistent-сообщение,
publisher confirms, `message_id=<task>:<slot>`); остальные учитывают `skipped`.

Добавление задачи:
1. В модуле: `registry.register(ScheduledTask(name, Schedule.daily_at("HH:MM") | Schedule.every(s), task_queue(name), payload_factory=..., catch_up=...))`.
2. Подписчик на ту же очередь: `broker.subscriber(RabbitQueue(task_queue(name), durable=True), ack_policy=AckPolicy.REJECT_ON_ERROR)`.
3. Подключить регистрацию в `app/entrypoints/bot_worker/scheduler.py`.

Гарантии — обработчики ОБЯЗАНЫ быть идемпотентными:
- не более одной успешной публикации на слот среди всех реплик; конкурирующие потребители (competing consumers) —
  сообщение обрабатывает одна реплика;
- ошибка публикации или отмена (остановка) -> блокировка снимается (compare-and-delete по токену),
  следующий тик повторяет попытку;
- таймаут подтверждения (confirm) -> сообщение может уже быть в очереди, повтор добавит дубликат;
- неоднозначный `SET` (записан, ответ потерян) -> слот остаётся заблокированным до истечения TTL: потерян (at-most-once);
- ошибка Redis (в т. ч. `OOM command not allowed` при `noeviction`) -> fail closed: без
  публикации, `log.error`, `result="error"`;
- `catch_up=True`: при старте публикуется уже прошедший слот (тот же ключ блокировки). Без него
  runner ждёт следующего слота. `every(s)` при `s < tick` пропускает слоты (warning при старте).
- Политика подтверждения `REJECT_ON_ERROR`: сбой обработчика логируется (`scheduled_task_failed` с
  `scheduled_at`), а сообщение отбрасывается — без цикла повторной доставки; следующий слот повторит работу.

Метрики (`bot_worker`): `scheduler_runs_total{task,result=published|skipped|error}` (все с
`0`; суммировать по репликам), `scheduler_last_success_timestamp_seconds{task}` — только на
реплике, выполнившей публикацию, используйте `max by (task) (...)`. Heartbeat `heartbeat:scheduler`
(некритичный, понижает readiness) каждые `OBSERVABILITY_HEARTBEAT_TTL_SECONDS / 3`.
Циклы планировщика контролируются `run_service`: упавший цикл останавливает процесс (exit 1), и
контейнер перезапускается. Остановка: циклы отменяются, затем брокер (`graceful_timeout` 15 с);
в compose `stop_grace_period: 30s`.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `SCHEDULER_ENABLED` | `true` | включение/выключение цикла тиков (подписчики потребляют в любом случае) |
| `SCHEDULER_TICK_SECONDS` | `30` | период тика |
| `PROXY_REHABILITATE_AT` | `03:00` | ежедневный `proxy.rehabilitate`, UTC (catch_up включён) |

## Распределение polling и переход RabbitMQ

Реплика подписывается на `bot.commands` через отдельную `exclusive`, `auto-delete`
очередь. `bot.commands.dlq` остаётся durable. Не-владелец подтверждает только свою
копию; состояние выполнения команд другой реплики от него не зависит. Если
подписчиков нет, `mandatory` и publisher confirms возвращают публикацию relay,
который повторяет её по политике SQL outbox. После подтверждённой публикации
исчезнувшей реплике изменения восстановит reconcile с БД.

Если в **проверенном test-окружении** осталась старая durable-очередь `bot.commands`,
перед проверкой остановите старые воркеры, проверьте имя test-vhost в RabbitMQ
Management и удалите **только очередь** `bot.commands` в этом vhost. Старый backlog
не переносится. Не удаляйте одноимённый fanout exchange, `bot.commands.dlq` и очереди
планировщика. Затем запустите новые реплики и проверьте отдельные bindings и readiness.
Иначе старая очередь продолжит принимать публикации, маскируя отсутствие живых
подписчиков. Воркер никогда не делает purge/delete при запуске; dev этим переходом
не затрагивается.

Захват живёт `BOT_LEASE_TTL_SECONDS` (по умолчанию 30), продлевается отдельно от
сверки (`BOT_RECONCILE_INTERVAL_SECONDS`, по умолчанию 10). Значение
`bot:lease:<uuid>` остаётся `hostname:pid`; приватный ключ поколения с тем же TTL
проверяется атомарно вместе с ним и защищает от повторного использования owner.
При потере lease воркер прерывает polling, а при штатной остановке освобождает lease
только после завершения runner. При отсутствии прокси попытку отмечает
`bots_no_proxy_total`; следующая сверка повторяет назначение.
