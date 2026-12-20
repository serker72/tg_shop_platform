"""Registry of milestone I/II requirements and acceptance scenarios (traceability matrix).

Sources: ``.tasks/tg-shop-platform-tasks/PLAN.md`` sections 3.1 (R1-R8) / 3.3 (S1-S6) / 6A,
``.tasks/tg-shop-platform-tasks/milestone-2/PLAN.md`` (R-II/S-II) and the criteria of
``docs/delivery-milestones.md``. Tests reference these codes with
``@pytest.mark.req("R2", ...)``; ``tests/unit/test_traceability.py`` keeps markers and the
registry in sync, ``ops/scripts/test_report.py`` renders the customer report from both.

Only the standard library is used here: the report script imports this module directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Status = Literal["auto", "manual", "deferred"]

#: ``auto`` - must be covered by at least one test; ``manual`` - checked by hand during the demo;
#: ``deferred`` - outside milestone I (``scope_note`` says when).
STATUSES: frozenset[str] = frozenset({"auto", "manual", "deferred"})


@dataclass(frozen=True, slots=True)
class Requirement:
    id: str
    title: str
    customer_text: str
    scope_note: str = ""
    status: Status = "auto"


_ITEMS: tuple[Requirement, ...] = (
    Requirement(
        "R1",
        "Фундамент разворачивается одной командой",
        "Серверная инфраструктура в Docker разворачивается одной командой; миграции базы данных "
        "применяются автоматически при каждом развёртывании.",
        "Автотесты: миграции на пустой БД (migrate.sh, alembic head, модели = миграции) и "
        "готовность сервисов. Развёртывание на чистом хосте — ручная проверка (MAN-HOST).",
    ),
    Requirement(
        "R2",
        "Разделение данных между магазинами (tenant-изоляция)",
        "Данные магазинов разделены: операции с данными одного магазина не видят и не меняют "
        "данные другого.",
    ),
    Requirement(
        "R3",
        "Централизованные права доступа (RBAC)",
        "Ядро прав доступа: роли, персональные права, разделение по магазинам, быстрая проверка "
        "прав через кэш, отчёт «фактические права пользователя» с источником права.",
        "Экран «фактические права» в Telegram — веха II; в вехе I проверен сервис отчёта.",
    ),
    Requirement(
        "R4",
        "Шифрование токенов ботов",
        "Токены ботов хранятся в зашифрованном виде, с возможностью сменить ключ шифрования.",
    ),
    Requirement(
        "R5",
        "Файловое хранилище независимо от реализации",
        "Файловое хранилище MinIO подключено через общий интерфейс: переход на S3 не требует "
        "изменений в программе.",
    ),
    Requirement(
        "R6",
        "Финансовая неизменяемость",
        "Баланс и бухгалтерия: все операции фиксируются в неизменяемом журнале, повторная оплата "
        "одного и того же исключена.",
        "Веха III task-08: test_purchase_service.py (append-only леджер, UNIQUE reference, "
        "balance==SUM(ledger), аудит в транзакции), test_billing_orders_models.py / "
        "test_orders_billing_models.py (схема). Возвраты/кейсы — IV.",
    ),
    Requirement(
        "R7",
        "Логи не ломают работу и не теряются",
        "Журналы действий пользователей и аудит разбиты по месяцам и автоматически очищаются по "
        "истечении срока хранения; аудит архивируется в хранилище.",
        "Рамка вехи I: LogBuffer, файловые логи, партиции заранее, logs_dropped_total и алерты. "
        "Просмотр/фильтры/экспорт TXT — веха II; «сбой логов не валит покупку» — веха III.",
    ),
    Requirement(
        "R8",
        "Наблюдаемость и восстановимость",
        "Проверки работоспособности всех компонентов, сбор логов и метрик, оповещения о сбоях, "
        "проверка воспроизводимости восстановления.",
        "Проверено на одном хосте; алерт PgPartmanBgwDown — тест promtool. Контракт heartbeat "
        "воркеров готов и проверен; публикация heartbeat воркерами и алерт "
        "WorkerHeartbeatMissing — веха II; backup по расписанию — Этап IV; VPS 2 и "
        "Telegram-алерты — DEF-VPS2. OOM-мониторинг: HostOomKill — тест promtool, sidecar "
        "docker-events — unit-тесты; Loki-правила ContainerOomKilled/ContainerExit137/"
        "ContainerRestartLoop — ручная проверка на демо (CLI проверки правил в образе Loki нет). "
        "Ресурсы хоста (лимиты памяти, профиль PostgreSQL, срок хранения urgentry) — конфигурация, "
        "проверяется вручную по docs/ops/requirements.md.",
    ),
    Requirement(
        "S1",
        "Чистый хост: всё healthy, партиции созданы",
        "После развёртывания все сервисы работают, миграции прошли, помесячные разделы журналов "
        "созданы на 3 месяца вперёд.",
        "Автотесты: migrate.sh на пустой БД, part_config и заранее созданные партиции. "
        "Прогон «cp .env.example → make up» на чистом хосте — ручной (MAN-HOST).",
    ),
    Requirement(
        "S2",
        "Граница месяца и DEFAULT-партиция",
        "Событие в последнюю секунду месяца попадает в раздел этого месяца; событие с датой вне "
        "диапазона не теряется.",
    ),
    Requirement(
        "S3",
        "Защита срока хранения аудита",
        "Отключить автоочистку/архивирование аудита в обход правил нельзя: база и скрипт "
        "синхронизации отвергают испорченные настройки и ничего не пишут.",
    ),
    Requirement(
        "S4",
        "Шифрование и смена ключа",
        "В базе токен хранится не открытым текстом; после смены ключа старые значения читаются, "
        "новые пишутся новым ключом.",
    ),
    Requirement(
        "S5",
        "Отказоустойчивость логирования и прав",
        "Сбой записи журнала не ломает работу (потеря учитывается в метрике), а проверка прав "
        "работает и при недоступном кэше Redis.",
        "Суженная рамка вехи I: сбой БД/файла/очереди LogBuffer + fallback PermissionService на "
        "PostgreSQL. Сценарий «покупка при сбое логгера» — веха III.",
    ),
    Requirement(
        "S6",
        "Воспроизводимость восстановления",
        "Пустая база данных поднимается миграциями, тестовый файл читается из хранилища — "
        "процедура восстановления воспроизводима.",
        "Smoke-проверка процедуры (docs/ops/recovery.md); полноценный backup по расписанию — "
        "Этап IV.",
    ),
    Requirement(
        "SEC1",
        "Защищённый доступ к мониторингу",
        "Доступ к дашбордам и журналу ошибок — только по HTTPS и логину/паролю; ошибки "
        "приложения отправляются по внутренней сети.",
        "Автотесты: генерация Basic Auth (make obs-auth), запрет публичного DSN, конфигурация "
        "CrowdSec/catch-all (ключ bouncer, whitelist, Caddyfile). Вход в UI через Caddy и бан "
        "сканеров — ручная проверка на демо.",
    ),
    Requirement(
        "MAN-HOST",
        "Развёртывание на чистом хосте",
        "На чистом сервере платформа поднимается командами make env / make up, все сервисы "
        "здоровы (make ready).",
        "Ручная проверка перед демо и на демо (docs/reports/milestone-I-demo.md, шаг 1).",
        "manual",
    ),
    Requirement(
        "MAN-UI",
        "Дашборды и журнал ошибок",
        "Доступны дашборды Grafana, трассировка запросов (Tempo) и журнал ошибок urgentry.",
        "Ручная проверка UI на демо (шаги 3–4): дашборды platform_overview/datastores/logs, "
        "трейс make otel-smoke в Tempo/RED, логи по trace_id и событие urgentry с тем же trace_id. "
        "Конфигурация покрыта автотестами: tests/unit/test_telemetry.py, test_observability.py, "
        "test_obs_bootstrap_script.py, test_obs_crowdsec.py, test_otel_smoke_script.py, "
        "promtool-правило TempoDown.",
        "manual",
    ),
    Requirement(
        "DEF-VPS2",
        "Мониторинг на отдельном сервере",
        "Мониторинг на отдельном сервере, оповещения о сбоях в Telegram.",
        "Стек готов к отдельному серверу и проверен на одном хосте; развёртывание на VPS 2 через "
        "VPN и доставка алертов в Telegram — при появлении сервера (PLAN.md 6A).",
        "deferred",
    ),
    Requirement(
        "R-II.1",
        "CLI-инсталлятор суперпользователя",
        "Консольная команда проверяет базовые права и создаёт (восстанавливает) первого "
        "суперпользователя или снимает флаг; изменения пишутся в журнал аудита.",
        "Веха II: python -m app.entrypoints.cli.superuser, make superuser.",
    ),
    Requirement(
        "R-II.2",
        "IAM: управление магазинами, сотрудниками, ролями и правами",
        "Магазины (с настройками), сотрудники, роли и их права, персональные разрешения и "
        "запреты, назначение модераторов магазинам; каждое изменение проверяет права, "
        "сотрудник с доступом ко всем магазинам (старший модератор, суперпользователь) к "
        "магазинам не привязывается — его привязки снимаются с записью в аудит; "
        "пишется в журнал аудита и сразу применяется.",
        "Веха II: сервисы записи IAM; экраны панели — задачи 05/06.",
    ),
    Requirement(
        "R-II.3",
        "Каркас Master Bot",
        "Панель управления в Telegram: вход только для сотрудников с правами и "
        "суперпользователя (остальным бот не отвечает), режим техработ с пропуском "
        "администраторов настроек, главное меню по правам, журнал действий с Telegram ID "
        "Master Bot, работа через прокси.",
        "Веха II: app/entrypoints/master_bot (задача 04); разделы — задачи 05-09.",
    ),
    Requirement(
        "R-II.4",
        "Панель IAM в Master Bot",
        "Управление магазинами (с настройками), сотрудниками (добавление по Telegram ID), "
        "привязкой модераторов к магазинам, ролями, персональными правами и просмотр "
        "фактических прав с источником; список магазинов виден по правам сотрудника.",
        "Веха II: диалоги магазинов/сотрудников/модераторов (задача 05); роли и права — 06.",
    ),
    Requirement(
        "R-II.5",
        "Системные настройки платформы",
        "Режим техработ, время жизни кэша прав и сроки хранения журналов меняются из панели "
        "только с правом настроек; сроки хранения журналов сразу применяются к хранилищу "
        "журналов (небезопасная конфигурация отклоняется без изменений), каждое изменение "
        "пишется в журнал аудита.",
        "Веха II: SystemSettingsService и диалог «Настройки» Master Bot (задача 07).",
    ),
    Requirement(
        "S-II.3",
        "Сценарий: панель IAM",
        "В Master Bot создаётся магазин с настройками и сотрудник по Telegram ID, сотрудник "
        "привязывается к магазину; назначаются роли и персональные права со сроком, видны "
        "фактические права с источником; выдача прав самому себе и переопределение "
        "глобального права для магазина отклоняются.",
        "Веха II: магазины/сотрудники/модераторы — задача 05; роли, права, отчёт — задача 06.",
    ),
    Requirement(
        "S-II.2",
        "Сценарий: вход в Master Bot",
        "Суперпользователь по /start получает меню; неизвестному и деактивированному "
        "бот не отвечает; в режиме техработ сотрудник без права настроек видит заглушку; "
        "действие записано в журнал с Telegram ID Master Bot.",
        "Веха II: middleware Master Bot (задача 04); живая проверка — демо-сценарий.",
    ),
    Requirement(
        "R-II.6",
        "Просмотр и экспорт логов активности",
        "Сотрудник с правом просмотра фильтрует и листает журнал в пределах своего доступа "
        "и может выгрузить выбранные события в TXT.",
        "Веха II: репозиторий, диалог и экспорт логов активности (задача 08).",
    ),
    Requirement(
        "R-II.7",
        "Боты магазинов и покупатели магазина",
        "Боты магазина хранятся с зашифрованным токеном и статусом; в журналах действий бот "
        "указывается его Telegram ID; покупатели магазина учитываются по Telegram ID.",
        "Веха II: таблицы bots / customers, telegram_bot_id в логах (задача 03).",
    ),
    Requirement(
        "R-II.8",
        "Команды управления ботами магазина",
        "Добавление и управление ботами магазина с проверкой прав, getMe, прокси и "
        "публикацией команд через RabbitMQ.",
        "Веха II: BotControlService, BotsSG и BotCommand (задача 09).",
    ),
    Requirement(
        "R-II.9",
        "Polling ботов магазинов",
        "Каждый бот получает обновления своим циклом; сбой одного бота не останавливает другие.",
        "Веха II: BotRunner и BotSupervisor (задача 10); задача 11 — Redis lease, "
        "RabbitMQ fanout, сверка с PostgreSQL и lifecycle bot_worker.",
    ),
    Requirement(
        "R-II.10",
        "Клиентский бот-заготовка",
        "Бот магазина отвечает на /start, учитывает покупателя и его язык (кнопки выбора "
        "языка, сохранение в customers), в режиме техработ покупатели получают заглушку; "
        "действия пишутся в журнал с Telegram ID бота магазина.",
        "Веха II: app/modules/storefront/presentation/tg_client, iam/language_resolver "
        "(задача 12).",
    ),
    Requirement(
        "R-II.11",
        "Heartbeat воркеров и наблюдаемость runtime",
        "Воркеры публикуют heartbeat; отсутствие heartbeat делает готовность master_bot "
        "degraded (HTTP не fail); метрики worker_heartbeat_live и пула прокси экспортируются "
        "без блокировки /metrics.",
        "Веха II: задача 13 — worker_heartbeat_forever, HeartbeatMonitor, ProxyPoolMonitor "
        "(proxies/proxy_free_capacity/bots), алерты bot_runtime, Grafana-панели и стендовая "
        "проверка firing/resolved реализованы.",
    ),
    Requirement(
        "R-II.14",
        "Пул прокси для ботов",
        "Боты работают через пул прокси: лимит ботов на IP, штрафы только при сбое одного "
        "прокси (общий сбой Telegram не штрафует), карантин с отвязкой ботов и автоматическим "
        "возвратом; логины/пароли прокси не попадают в логи.",
        "Веха II: ProxyPoolService, ProxyHealthTracker, ProxySettings (задача 03a).",
    ),
    Requirement(
        "R-II.15",
        "Фоновые задачи по расписанию",
        "Периодические задачи ставятся в очередь не более одного раза за плановый слот при "
        "любом числе реплик; сбой постановки повторяется на следующем тике, недоступность "
        "Redis не приводит к постановке и учитывается в метриках.",
        "Веха II: app/core/scheduler, задача proxy.rehabilitate в bot_worker (задача 03b).",
    ),
    Requirement(
        "R-II.16",
        "Автоостановка ботов магазина",
        "Деактивация или удаление магазина останавливает его ботов; при удалении прокси "
        "освобождаются. Включённые боты вновь доступны для запуска после активации "
        "или восстановления магазина.",
        "Веха II: транзакционная остановка в задаче 09b; задача 11 — reconcile при "
        "потерянном STOP и после activate/restore, включая новое назначение прокси.",
    ),
    Requirement(
        "R-II.17",
        "Основа часовых поясов Global / IANA",
        "Проверка IANA, UTC по умолчанию, безопасная конверсия и настройки часовых поясов "
        "сотрудников, магазинов и покупателей без изменения хранения событий.",
        "Веха II: основа в 03d; профили, настройки и просмотр логов в 05a, 08a, 12a.",
    ),
    Requirement(
        "R-II.18",
        "Назначение и ёмкость пула прокси",
        "Пул прокси разделён на ботов магазинов и юзерботов (1:1); ёмкость прокси "
        "ограничивает выдачу вместе с глобальным лимитом; освобождение юзербот-прокси "
        "переводит его в карантин без автоматического возврата; назначение и занятость "
        "видны в панели.",
        "Веха II: задача 13a — purpose/max_bindings, изоляция пулов, UI и метрики; "
        "резервирование userbot — маркер reserved_by (веха II), с вехи III (task-03, "
        "cutover W6) занятость определяется живой сессией tenant_userbot_sessions.proxy_id.",
    ),
    Requirement(
        "S-II.17",
        "Сценарий: раздельный пул прокси",
        "Бот магазина не получает юзербот-прокси и наоборот; конкурентное резервирование "
        "юзербот-прокси даёт ровно одну привязку; освобождение переводит прокси в карантин; "
        "занятость видна в панели.",
        "Веха II: задача 13a — интеграционные тесты пула и unit-тесты диалога.",
    ),
    Requirement(
        "R-II.19",
        "Внутренние рассылки покупателям",
        "Сотрудник собирает рассылку (текст, медиа, кнопки) и запускает её от выбранного "
        "бота магазина; получают только активные покупатели своего магазина; итоги "
        "доставки агрегируются, повтор команды не раздувает счётчики; подтверждённая "
        "блокировка деактивирует покупателя.",
        "Веха II: задача 13b — модуль mailings, outbox bot.mailings, консьюмер bot_worker, "
        "UI в карточке магазина; opt-out отложен до III (T1-a).",
    ),
    Requirement(
        "S-II.18",
        "Сценарий: рассылка доходит до покупателей магазина",
        "Запуск атомарно фиксирует snapshot кнопок, статус QUEUED и команду в outbox; "
        "доставка идёт батчами с лимитом на бота; RetryAfter пауза, блокировка BLOCKED, "
        "прочие ошибки FAILED; чужой tenant не получает; создатель получает отчёт.",
        "Веха II: задача 13b — интеграционные тесты схемы/доставки и unit-тесты сервиса/UI.",
    ),
    Requirement(
        "R-II.12",
        "CI — непрерывная интеграция",
        "Автоматическая сборка и прогон тестов в CI.",
        "Отложено вместе с задачами 14–17 (CI/CD): закрывается позже по команде пользователя "
        "(PLAN.md вехи II).",
        "deferred",
    ),
    Requirement(
        "R-II.13",
        "CD — доставка и правила репозитория",
        "Автоматический деплой, зеркало gitflic и rulesets защиты веток.",
        "Отложено вместе с задачами 14–17 (CI/CD): закрывается позже по команде пользователя "
        "(PLAN.md вехи II).",
        "deferred",
    ),
    Requirement(
        "S-II.1",
        "Сценарий: первый суперпользователь через CLI",
        "superuser create завершается успешно, повторный запуск не создаёт дубликат и "
        "фиксируется в аудите; revoke снимает флаг.",
        "Веха II: tests/integration/test_cli_superuser.py (идемпотентность, аудит, revoke, "
        "восстановление удалённого).",
    ),
    Requirement(
        "S-II.4",
        "Сценарий: техработы и сроки хранения из панели",
        "Режим техработ переключается из панели и действует на Master Bot и клиентские боты; "
        "сроки хранения журналов сразу синхронизируются с partman.part_config.",
        "Веха II: test_system_settings_service.py (maintenance/retention/guard); заглушка "
        "техработ проверена в test_master_bot_middlewares.py и test_client_bot.py. "
        "Живое переключение — демо.",
    ),
    Requirement(
        "S-II.5",
        "Сценарий: просмотр и экспорт журнала активности (UI)",
        "Click-log: компактный список с пагинацией, панели draft/Apply/Cancel/Clear, "
        "scoped-селекторы, обе сортировки, двусторонний keyset, TXT документом по applied.",
        "Логика экранов покрыта автотестами (test_dialog_logs.py, test_activity_query.py, "
        "test_activity_export.py — R-II.6); живой UI в Telegram — ручная проверка на демо "
        "(docs/reports/milestone-II-demo.md), по образцу MAN-UI вехи I.",
        "manual",
    ),
    Requirement(
        "S-II.6",
        "Сценарий: добавление бота магазина и живой ответ",
        "Бот добавляется (getMe, шифротекст в БД), START_BOT доставляется через RabbitMQ, "
        "бот отвечает в bot_worker, язык покупателя учитывается, событие несёт Telegram ID "
        "бота; STOP_BOT; невалидный токен не ломает остальные боты.",
        "Цепочка добавление→outbox→START/STOP и невалидный токен покрыты автотестами "
        "(test_bot_control_service.py, test_bot_worker_distribution.py, test_shared_outbox.py); "
        "живой бот в Telegram — ручная проверка на демо (docs/reports/milestone-II-demo.md).",
        "manual",
    ),
    Requirement(
        "S-II.7",
        "Сценарий: распределение ботов по репликам",
        "При --scale bot_worker=2 бот работает у одной реплики; после сбоя реплики вторая "
        "перехватывает бота по истечении TTL; sum(active_bots) соответствует running.",
        "Веха II: test_bot_worker_distribution.py (lease, crash/TTL, fanout, reconcile); "
        "метрика active_bots — unit test_bot_runtime.py. sum(active_bots) по репликам — "
        "стендовая проверка (демо).",
    ),
    Requirement(
        "S-II.8",
        "Сценарий: тишина воркеров — degraded и алерт",
        "При остановке всех bot_worker готовность master_bot становится degraded (HTTP не "
        "падает), алерт WorkerHeartbeatMissing срабатывает.",
        "Веха II: test_worker_heartbeat.py (TTL, degraded); правило WorkerHeartbeatMissing — "
        "promtool; firing/resolved подтверждены на dev-стенде (задача 13).",
    ),
    Requirement(
        "S-II.9",
        "Сценарий: CI/CD",
        "Конвейер CI/CD собирает, тестирует и разворачивает платформу.",
        "Отложено вместе с R-II.12/R-II.13 (задачи 14–17): закрывается позже по команде "
        "пользователя.",
        "deferred",
    ),
    Requirement(
        "S-II.10",
        "Сценарий: свежий клон — все автотесты зелёные",
        "На свежем клоне make test-report даёт ✅ по всем auto-требованиям вехи II "
        "(кроме deferred).",
        "Процедура проверяется вручную на изолированном клоне (отдельный PROJECT_NAME, "
        "порты +40000, PROJECT_DATA_DIR=/tmp); результат фиксируется в "
        "docs/reports/milestone-II-demo.md (P2 приёмки task-18).",
        "manual",
    ),
    Requirement(
        "S-II.11",
        "Сценарий: штрафы, карантин и лимиты прокси",
        "Боты получают прокси с соблюдением лимита; сбой одного прокси даёт strike, два "
        "strike — карантин и переназначение ботов; общий сбой Telegram и пул из одного "
        "прокси не штрафуют; пустой пул — error и ProxyPoolExhausted; 401 не штрафует прокси.",
        "Веха II: test_proxy_pool.py (strike/quarantine/correlation/лимиты, пустой пул — "
        "exhausted), test_bot_worker_distribution.py; 401 без штрафа — unit "
        "test_bot_runtime.py; алерты ProxyPoolExhausted/ProxyQuarantined — тесты promtool. "
        "Живая часть (2 реальных прокси, добавление в панели, MASTER_BOT_PROXY_URL) — "
        "ручная проверка на демо; реальные прокси не подтверждены (P4 приёмки task-18).",
    ),
    Requirement(
        "S-II.12",
        "Сценарий: планировщик при двух репликах",
        "proxy.rehabilitate ставится не более одного раза за слот; просроченный карантин "
        "возвращается в active; сбой публикации снимает lock; недоступность Redis даёт "
        "scheduler_runs_total{result=error}.",
        "Веха II: test_scheduler.py, test_proxy_rehabilitate_task.py; unit "
        "test_scheduler.py / test_scheduler_runtime.py (R-II.15).",
    ),
    Requirement(
        "S-II.13",
        "Сценарий: Telegram ID бота в логах и уникальность токена",
        "События Master Bot и бота магазина пишутся с telegram_bot_id (БД и файлы "
        "bots/bot_<id>/); замена токена на токен другого бота отклоняется; повторное "
        "добавление удалённого бота восстанавливает строку.",
        "Веха II, авто-часть: test_bot_models.py (модель bots, шаблоны партиций логов), "
        "test_bot_control_service.py (identity токена, аудит, lifecycle/outbox). Имя бота "
        "в просмотре и живые события — ручная проверка (MAN-II-LIVE, демо).",
    ),
    Requirement(
        "S-II.14",
        "Сценарий: раздел «Боты» в карточке магазина (UI)",
        "Раздел доступен только из карточки магазина и только с bots.manage: список со "
        "статусами, добавление через инструкцию BotFather и токен (сообщение удаляется), "
        "запуск/остановка со сменой статусов; модератор не видит чужие боты, в т. ч. "
        "подменой callback.",
        "Логика диалогов и RBAC покрыты автотестами (test_dialog_bots.py, "
        "test_bot_control_service.py — R-II.8); живой UI и реальный бот — ручная проверка "
        "на демо (docs/reports/milestone-II-demo.md).",
        "manual",
    ),
    Requirement(
        "S-II.15",
        "Сценарий: автоостановка ботов магазина",
        "Деактивация/удаление магазина останавливает его ботов и освобождает прокси; после "
        "активации/восстановления боты снова доступны (прокси назначаются заново); "
        "потерянная STOP_BOT компенсируется reconcile.",
        "Веха II, авто-часть: test_tenant_bots_autostop.py (транзакционная остановка, "
        "прокси), test_bot_worker_distribution.py (reconcile). «Бот перестал отвечать» "
        "вживую и подтверждение в UI — ручная проверка (MAN-II-LIVE, демо).",
    ),
    Requirement(
        "S-II.16",
        "Сценарий: часовые пояса",
        "Валидные IANA-значения и UTC-fallback; настройки сотрудника/магазина и профиль "
        "покупателя без /start; эффективная зона покупатель→магазин→default; логи и TXT "
        "в зоне сотрудника; миграция, DST и границы UTC.",
        "Веха II: test_timezones.py (DST/UTC), test_timezone_migration.py, "
        "test_customer_timezone.py; отображение/фильтр/TXT — test_dialog_logs.py / "
        "test_activity_export.py (R-II.17). Живые профили — демо.",
    ),
    Requirement(
        "MAN-II-LIVE",
        "Живые проверки ботов и автоостановки (S-II.13/S-II.15)",
        "В Telegram подтверждено: имя бота в просмотре логов, события живого бота с его "
        "Telegram ID, бот реально перестаёт отвечать при деактивации магазина и "
        "возобновляет работу после активации.",
        "Ручная часть сценариев S-II.13/S-II.15: шаги демо в "
        "docs/reports/milestone-II-demo.md (по образцу MAN-UI вехи I); авто-часть учтена "
        "в S-II.13/S-II.15.",
        "manual",
    ),
    Requirement(
        "R-III.1",
        "Торговый контур: каталог, витрина, покупка",
        "Каталог управляется в Master Bot с правами и tenant-изоляцией; витрина продаёт "
        "товары с оплатой из баланса; покупка атомарна, леджер идемпотентен.",
        "Веха III: task-04 — схема (test_catalog_models.py); task-05 — админка каталога "
        "(test_catalog_admin.py, test_dialog_catalog.py, test_catalog_service.py); "
        "task-07 — витрина (test_storefront_service.py, test_storefront_catalog.py); "
        "task-08 — покупка/леджер (test_purchase_service.py, test_storefront_purchase.py); "
        "BTCPay — task-09.",
    ),
    Requirement(
        "R-III.4",
        "Мультиязычность каталога (задел под IV)",
        "Локализуемые поля каталога — JSONB {lang: text}; запись идёт в ключ дефолтного "
        "языка магазина, чтение — через get_localized; включение переводов в IV не "
        "требует миграций таблиц каталога.",
        "Веха III: test_localization.py (get_localized), test_catalog_models.py (JSONB "
        "i18n-схема), test_catalog_admin.py / test_catalog_service.py (запись в дефолтный "
        "ключ), test_storefront_service.py / test_storefront_catalog.py (чтение витрины "
        "через get_localized). UI переводов и автоперевод — IV.",
    ),
    Requirement(
        "S-III.1",
        "Сценарий: покупка с внутреннего баланса",
        "Покупка N единиц одной позиции атомарна: баланс проверяется и списывается через "
        "неизменяемый леджер в одной транзакции, конечные единицы переходят в SOLD; "
        "unlimited-товар выдаёт одну единицу без SOLD (quantity=1); при нехватке средств "
        "предлагается пополнение; сбой click-log не ломает покупку.",
        "Веха III task-08: test_purchase_service.py (атомарность, конкурентная покупка, "
        "SKIP LOCKED vs админ-блокировка, EXPLAIN purchase_pick, unlimited, S5), "
        "test_storefront_purchase.py (UI покупки/баланса). Пополнение — task-09.",
    ),
    Requirement(
        "R-III.2",
        "Пополнение баланса через BTCPay (polling)",
        "Инвойс создаётся через BTCPay Greenfield и подтверждается поллингом без вебхуков: "
        "PENDING→PAID зачисляется через неизменяемый леджер в одной транзакции с outbox "
        "billing.events (idempotency_key=payment); EXPIRED/FAILED без кредита; ключи "
        "магазина зашифрованы; пополнение не оплачивает заказ.",
        "Веха III task-09: test_btcpay_provider.py (mock httpx: успех/таймаут/4xx/5xx, "
        "статусы, fee-округление), test_billing_payments.py (идемпотентный PAID, "
        "атомарность с outbox, EXPIRED, polling, tenant-изоляция, шифрование, FK RESTRICT), "
        "test_storefront_topup.py (UI), test_shared_outbox.py (relay billing.events), "
        "test_orders_billing_models.py (model_check).",
    ),
    Requirement(
        "R-III.3",
        "Внешние Telegram-уведомления в подключённые группы",
        "Внешние Telegram-уведомления: подтверждённое администратором подключение группы, "
        "отзыв согласия, tenant-изоляция, сессия и прокси 1:1, одна активная задача на "
        "сессию, ошибки ограничений платформы отрабатываются без обхода.",
        "Веха III task-03: test_userbot_ui.py (подключение/отзыв согласия, tenant-изоляция), "
        "test_userbot_mailings.py (доставка, одна активная задача на сессию, лимиты платформы), "
        "test_userbot_fixes.py / test_userbot_fixes2.py / test_userbot_w4.py (lease, access_hash, "
        "чистка черновиков). Живой номер Telethon — ручная приёмка.",
    ),
    Requirement(
        "S-III.2",
        "Сценарий: пополнение через CryptoBot/Binance/BTCPay без двойного зачисления",
        "CryptoBot, Binance и BTCPay Server работают через PaymentProvider для пополнения "
        "баланса. Повторный txid или webhook не зачисляет средства повторно; пополнение само "
        "по себе не оплачивает заказ и не выдаёт товар. Операции Binance ограничены allowlist, "
        "фиксированным egress, ролями и аудитом.",
        "Веха III task-01/09: test_billing_payments.py, test_storefront_topup.py (BTCPay); "
        "test_billing_cryptobot.py (CryptoBot); test_binance_topup.py (Binance txid); "
        "test_binance_ops.py (allowlist, роли, аудит); test_storefront_gateway.py (единый UX). "
        "Провайдеры (mock httpx): test_btcpay_provider.py, test_cryptobot_provider.py, "
        "test_binance_provider.py, test_binance_ops_provider.py.",
    ),
    Requirement(
        "S-III.3",
        "Сценарий: внешнее уведомление в подтверждённую группу",
        "Подключение группы подтверждается администратором, отзыв согласия прекращает "
        "отправку; отправка идёт в рамках tenant через сессию с прокси 1:1; одна активная "
        "задача на сессию; ограничения платформы отрабатываются без обхода.",
        "Веха III task-03: test_userbot_mailings.py (доставка и лимиты), test_userbot_ui.py "
        "(подтверждение/отзыв), test_userbot_w4.py (lease/разблокировка зависших сессий). "
        "Живой номер Telethon — ручная приёмка.",
    ),
    Requirement(
        "S-III.4",
        "Сценарий: локализуемый каталог без миграций при включении IV",
        "Локализуемые поля каталога — JSONB {lang: text}; запись идёт в ключ дефолтного "
        "языка магазина, чтение — всегда через get_localized; включение переводов и "
        "автоперевода в IV не требует миграций таблиц каталога и переписывания запросов.",
        "Веха III task-04/05/07: test_localization.py (get_localized), test_catalog_models.py "
        "(JSONB i18n-схема), test_catalog_admin.py / test_catalog_service.py (запись в "
        "дефолтный ключ), test_storefront_service.py / test_storefront_catalog.py (чтение "
        "витрины через get_localized).",
    ),
    Requirement(
        "R-III.5",
        "Просмотр только своего стока (stock.view_own)",
        "Право stock.view_own (группа «Сток», per-shop) даёт продавцу просмотр только "
        "своих загруженных единиц стока: списки/пагинация и карточка по ID фильтруются "
        "по автору (uploaded_by) в SQL, чужие и legacy-единицы отдаются как "
        "item_not_found. stock.view или is_superuser — весь сток; удаление/экспорт и "
        "покупательская витрина не фильтруются; uploaded_by — FK users.id "
        "ON DELETE SET NULL, legacy NULL без бэкфилла.",
        "Веха III stock-view-own: test_stock_view_own.py (видимость, SQL-фильтр до "
        "окна, item_not_found, SET NULL, заполнение uploaded_by), "
        "test_stock_view_own_migration.py (ring: право+выдачи+колонка+индекс, "
        "guard-счётчики), test_catalog_items_service.py (OR-гейт, юнит), "
        "test_catalog_models.py (model_check с users).",
    ),
    Requirement(
        "R-III.6",
        "Каптча при первом входе в клиентский бот",
        "Новый клиент при первом /start (для магазина включён тумблер) проходит проверку "
        "картинкой с арифметическим примером до регистрации: 6 кнопок со случайной позицией "
        "ответа и одноразовыми токенами, неверный ответ перегенерирует задание, после трёх "
        "ошибок подряд — блокировка на 5 минут; payload /start сохраняется и передаётся в "
        "штатную регистрацию, остальные сообщения и кнопки блокируются с напоминанием; "
        "зарегистрированные клиенты проходят без проверки.",
        "Веха III captcha-first-start: tests/unit/test_captcha.py (генерация, случайная "
        "позиция ответа, middleware-гейт, Redis fail-open/fail-closed), "
        "tests/integration/test_captcha.py (TTL/одноразовость/cooldown, existence-SELECT, "
        "ring миграции tenant_captcha).",
    ),
    Requirement(
        "R-III.7",
        "3 TG-потока логов тенанта + счётчик покупок",
        "«Логи магазина» в Master Bot: три потока (clients|catalog|ops) с chat_id, опциональным "
        "топиком и флагом включения (UNIQUE(tenant, stream)), «Тест-отправка» (при пустом "
        "LOG_BOT_TOKEN — «сервис-бот логов не настроен»); покупка → сообщение с номером покупки "
        "(COUNT по tenant+customer, включая текущую), загрузка стока/модерация → одно сообщение "
        "на пакет, настройки/изменения → сообщения; выключенный поток ничего не получает; "
        "rate-limit без потери, RetryAfter → задержка и доставка, недоступная группа одного "
        "тенанта не блокирует другого; permanent-ошибка → авто-выключение канала + уведомление "
        "админу, сетевой сбой — нет; текст >4096 разбит, caption ≤1024.",
        "Веха III tenant-log-streams: tests/unit/test_tenant_log_events.py, "
        "test_tenant_log_wiring.py, test_tenant_log_consumer.py, "
        "test_tenant_log_outbox_serialization.py, test_dialogs_log_channels.py; "
        "tests/integration/test_tenant_log_events.py, test_tenant_log_sources.py, "
        "test_tenant_log_consumer.py, test_tenant_log_migration.py, "
        "test_tenant_log_staff_delete.py, test_tenant_log_limiter_redis.py; точечные маркеры: "
        "test_purchase_service.py (номера покупок), test_shared_outbox.py (relay tenant.logs), "
        "test_master_bot.py (test_dialog_log_channels_real_db), unit test_scheduler_runtime.py. "
        "Живые отправки в Telegram — ручная приёмка (acceptance-iii-checklist §18).",
    ),
    Requirement(
        "R-IV.1",
        "RBAC-дельта: массовое назначение ролей и источник права в отчёте",
        "В Master Bot роль назначается сразу нескольким сотрудникам пакетом: дубли ID "
        "отбрасываются, уже назначенные пропускаются, каждое изменение пишется в аудит, "
        "кэш прав сбрасывается, а отчёт «фактические права» показывает роль или "
        "персональное право как источник права.",
        "Веха IV milestone-4/task-01: tests/unit/test_iam_bulk_roles.py (контракт "
        "BulkRoleResult, отображение источника права), tests/integration/test_iam_bulk_roles.py "
        "(массовое назначение/снятие, атомарность, аудит, инвалидация кэша, анти-эскалация, "
        "отчёт effective_permissions). Массовое снятие роли доступно на уровне сервиса "
        "(AccessAdminService.revoke_role_bulk); в интерфейсе Master Bot — только массовое "
        "назначение. ТЗ §46.7.",
    ),
    Requirement(
        "R-IV.2",
        "Муты, санкции и ограничение частоты запросов",
        "За нарушение правил сотрудник или клиент получает санкцию или мут, а частые запросы "
        "ограничиваются по скорости без потери важных действий.",
        "Веха IV milestone-4/task-02; ТЗ §28.",
        "deferred",
    ),
    Requirement(
        "R-IV.3",
        "Скидки и реферальная программа",
        "Магазин настраивает скидки и реферальную программу: приглашённые клиенты и "
        "пригласившие получают бонусы, начисления идут через неизменяемый леджер.",
        "Веха IV milestone-4/task-03; ТЗ §46.1.",
        "deferred",
    ),
    Requirement(
        "R-IV.4",
        "Розыгрыши и кнопки contest во внутренних рассылках",
        "Магазин запускает розыгрыши и лотереи, а во внутренних рассылках клиентам доступна "
        "кнопка участия в конкурсе (contest).",
        "Веха IV milestone-4/task-04; ТЗ §25.",
        "deferred",
    ),
    Requirement(
        "R-IV.5",
        "Предзаказы единым flow",
        "Предзаказ оформляется одним сценарием: текст и медиа показываются клиенту одной "
        "карточкой, как в обычной покупке.",
        "Веха IV milestone-4/task-05; ТЗ §46.4.",
        "deferred",
    ),
    Requirement(
        "R-IV.6",
        "Отзывы, кейсы и споры со списаниями через леджер",
        "Клиенты оставляют отзывы (включая предзаказы), обращения и споры разбираются с "
        "возвратами и заменами, любые списания проходят через неизменяемый леджер.",
        "Веха IV milestone-4/task-06, task-07; ТЗ §26, §46.2, §46.3, §46.5.",
        "deferred",
    ),
    Requirement(
        "R-IV.7",
        "Выплаты модераторам по статусам",
        "Модератор запрашивает выплату заработанных средств, а одобрение и выплата идут по "
        "статусам и защищены от двойного одобрения и двойной выплаты.",
        "Веха IV milestone-4/task-08; ТЗ §46.6.",
        "deferred",
    ),
    Requirement(
        "R-IV.8",
        "Мультиязычность, оставшиеся уведомления, аналитика и прогноз остатков",
        "Интерфейс и каталог переводятся на несколько языков (автоперевод через "
        "LibreTranslate), доставляются оставшиеся уведомления, ведётся аналитика продаж и "
        "прогнозирование остатков.",
        "Веха IV milestone-4/task-09, task-10, task-11; ТЗ §27, §29, §34.",
        "deferred",
    ),
    Requirement(
        "R-IV.9",
        "Автобэкапы, умное восстановление и перенос данных старого бота",
        "Резервные копии создаются по расписанию, восстановление помогает выбрать нужный "
        "момент, а данные старого бота переносятся со сверкой до вывода в production.",
        "Веха IV milestone-4/task-12, task-13; ТЗ §30, §31, §46.8–46.10.",
        "deferred",
    ),
    Requirement(
        "DEF-BACKUP",
        "Резервное копирование по расписанию",
        "Автоматическое резервное копирование базы данных и файлов, проверенная процедура "
        "восстановления.",
        "Этап IV; в вехе I — только проверка воспроизводимости восстановления (S6).",
        "deferred",
    ),
)

REQUIREMENTS: dict[str, Requirement] = {item.id: item for item in _ITEMS}

#: Requirements additionally covered by the promtool alert-rule tests (WorkerHeartbeatMissing,
#: ProxyPoolExhausted/ProxyQuarantined); the report attributes the promtool result to each code.
PROMTOOL_REQS: tuple[str, ...] = ("R8", "S-II.8", "S-II.11")
