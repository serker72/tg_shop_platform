# Follow-up кампания перед ручной приёмкой вехи III (утверждено пользователем полностью)

Объём: пункты 1–19 группы 1 (список сверки в чат-сессии). Группы 2 (живое окружение) и 3 (утверждённые решения «как есть») НЕ трогаем. Перенос truncate_caption в shared_kernel — официально согласован. Push — только после подтверждения пользователя. Каждая волна: code → тесты → Review x2 → triage → fix → верификация; общий тестовый стек; shell pipefail + только &&; миграции строго линейны (re-parent, не merge heads), upgrade/downgrade проверяются.

## Волны (порядок утверждён)

### W1 — п.12: flaky DeadlockDetected в teardown clean_db (ПЕРВЫМ — стабильный стек для остальных волн)
- Расследовать корень: tests/integration/conftest.py teardown TRUNCATE (ACCESS EXCLUSIVE) vs удерживаемые локи другими сессиями/пулом; гипотезы: порядок таблиц, CASCADE, незакрытые сессии тестов, фоновые таски в тестах.
- Фикс с evidence + стресс-подтверждение: 3 последовательных полных прогона make test-integration зелёные. Поведение тестов не менять.

### W2 — п.1: ADJUSTMENT полноценно
- Сервис billing: атомарная корректировка ± (FOR UPDATE баланса), ledger adjustment:<uuid> (тип уже есть models.py:62,72 — проверить CHECK/constraints; при необходимости НОВАЯ линейная ревизия), обновление balances, обязательный audit_logs (actor, tenant/customer, сумма, знак, причина, опц. payment_id) через SqlAuditLogger.
- UI Master Bot: экран ручной корректировки строго Owner (is_superuser серверно в каждом getter/handler), визард+подтверждение, защита от ухода в минус при списании.
- Тесты: позитив/негатив, не-суперадмин отказ (вкл. forged callback), минус-защита, аудит-поля, атомарность, инвариант balance==SUM(ledger).

### W3 — пп.3,4,5,6: хвосты 01c/01b (Binance)
- п.3 C3-2: fencing терминальных UPDATE retry-пути (WHERE status='RETRYING' [+updated_at claim]).
- п.4 C3-6: UI re-claim зависшего RETRYING — ОБЯЗАТЕЛЬНО восстанавливать bo_amount/bo_address_id из stored params (иначе регресс Гр.3 cycle-2); сервисный lease сам не пустит свежий claim.
- п.5 C3-7: перф guard-скана withdraw() — SQL-фильтр по таргету и/или partial index НОВОЙ линейной ревизией (после userbot_sessions); upgrade/downgrade проверить; кэш-маркер «сверено пусто» — по цене.
- п.6 косметика 01b: проигравший параллельный submit при уже PAID — точный текст вместо «ожидает подтверждений».
- Тесты к каждому пункту.

### W4 — пп.7,8,9,10: хвосты task-03 (userbot)
- п.7 write-back access_hash в worker (после fallback-прогрева сохранять резолв в chat_access).
- п.8 UI-путь re-claim зависшего userbot-lease (runbook-процедура есть; серверные guard'ы).
- п.9 compensating-чистка орфанных MinIO-объектов при отмене wizard (адаптация паттерна items.py: реестр media/token + cleanup).
- п.10 CI-guard po/mo в make check (unit test_i18n_catalog есть — поднять до гейта).
- Тесты к каждому пункту.

### W5 — пп.13,14,15,16,17,18: мелкие хвосты II/III [ЗАКРЫТА: da4a595 + 91c78a0, integration 860/0, ждёт push; артефакты followups/w5-*.md]
- п.13 дубль _on_close в items.py; logs choices-стрелки.
- п.14 truncate_caption → app/shared_kernel (СОГЛАСОВАНО) + UTF-16-учёт лимитов caption (catalog.py ~966, mailings/service.py ~183; общепроектный паттерн).
- п.15 унификация msgid «Покупка не удалась…» ×2; спам-ответы при аварии Redis на тексты; nx без продления TTL.
- п.16 conftest-чистка order:redeliver:skip:* (DB15); redelivery batch=6 → конфигурируемый knob (env); + Info из review W1: logger.warning на retry-попытках clean_db teardown (conftest.py:290-294, перед asyncio.sleep).
- п.17 Info-тест RetryAfter→stale file_id (task-08); req-маркеры R-III.* в tests/traceability.py; EXPLAIN-тест purchase_pick (проверить наличие, добрать).
- п.18 preview кнопок рассылок через реальный feed_update+DI (тяжёлый харнесс).

### W6 — пп.11,19: наблюдаемость + cutover [ЗАКРЫТА: 14cf556 + 61233aa + 445ea9e + a47898f, integration 865/0, ждёт push; артефакты followups/w6-*.md]
- п.11 Loki-алерты: binance_op_error/unreconciled, userbot-ошибки, поллинг платежей; таблица алертов в docs/ops/observability.md.
- п.19 reserved_by cutover: удаление колонки-дубля proxies.reserved_by, полный переход на sessions.proxy_id UNIQUE; НОВАЯ линейная ревизия ПОСЛЕ ревизии W3; upgrade/downgrade проверить; код пула перевести без dual-write.

### W7 — п.2: документация (ПОСЛЕДНЕЙ, по финальному состоянию кода) [ЗАКРЫТА: 8d4dbd4 + 6afbe99 (docs-fix 6 TP), make check 2285/0; артефакты followups/w7-*.md; «5 правок сверки» = 5 архитектурных фактов по уточнению пользователя]
- docs/ops/cryptobot-topup.md (per-tenant токен/URL, testnet-pay @CryptoTestnetBot, fiat-инвойс/accepted_assets, expires 2700, cryptobot_late, URL-allowlist, mismatch-разбор).
- docs/ops/btcpay-topup.md (Greenfield per-tenant, polling, PaidLate авто / PaidPartial+ADJUSTMENT UI, mismatch/drift, TTL 60м/25ч, rejected-streak 5, webhook_secret зарезервирован).
- docs/ops/topup-operations.md (поток плательщика, выбор шлюза sf:topupgw, пресеты/ручной ввод, sf:topupchk, реквизиты Binance: точная сумма С хвостом + обязательный txid, XLM memo, late-механики всех трёх, Redis-ключи topup:inflight/topup:input/purchase:confirm, ADJUSTMENT UI, 5 правок сверки).
- README: ссылки на runbooks; design-plan.md/delivery-milestones.md: фиксация расхождения ТЗ rev3 (только BTCPay) с составом III.
- docs/ops/userbot-mailings.md (требование W4-fix, находки W4-3/W4-4): оговорка UI re-claim lease (зависший >70с владелец без heartbeat вытесняется, узкое окно AUTH_KEY_DUPLICATED) + процедура чистки орфанов MinIO `userbot/` (крэш между save и commit; ориентир — лог userbot_draft_media_cleanup_failed).
- p.19 cutover upgrade-заметка (W6 F7): аудит-запрос marker-only резерваций перед drop — `SELECT p.id FROM proxies p WHERE p.reserved_by IS NOT NULL AND NOT EXISTS (SELECT 1 FROM tenant_userbot_sessions s WHERE s.proxy_id = p.id AND NOT s.is_deleted)`; legacy-резервации II без сессии теряются при drop (реальных воркеров в II не было, риск низкий). Задокументировать в upgrade-доке cutover + процедура purge tombstone-сессий перед сменой purpose (composite FK RESTRICT, W6-fix F6).

## Финал кампании
[ВЫПОЛНЕН 2026-12-26: полная верификация на HEAD 6afbe99 — unit 2285/0 (2 skipped), integration 865/0, единственный head proxy_reserved_by_cutover, i18n зелёный. Осталось: push 8d4dbd4+6afbe99 по подтверждению → ручная приёмка.]
Полная верификация (make check + test-integration + линейность миграций + i18n) → STOP GATE → обновление PLAN.md/памяти → push по подтверждению → ручная приёмка по acceptance-iii-checklist.md (дополнить чек-лист новыми экранами ADJUSTMENT/re-claim).

## Known constraints
- Миграции: head сейчас userbot_sessions; W3 и W6 добавляют ревизии строго линейно; запушенные ревизии не править.
- Не переоткрывать группу 3: claimed PENDING без retirement, convert без порога, partial redeem без UI, at-least-once без sent_chats, без backoff, cooldown-runbook, F7 предикат, QR не генерируется.
- Живое окружение (группа 2) не трогаем: Binance live-сверка, testnet-приёмка, Telethon живой номер.
