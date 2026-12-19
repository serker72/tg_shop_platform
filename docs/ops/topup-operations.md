# Пополнение баланса: сквозной поток, callback-контракт и операции

Провайдерные runbooks: [CryptoBot](cryptobot-topup.md),
[BTCPay](btcpay-topup.md), [Binance](binance-topup.md). Здесь — общий поток
плательщика, точные callback-data витрины, Redis-ключи, late-механики и
ручная корректировка ADJUSTMENT.

## End-to-end поток плательщика

1. Витрина клиентского бота → «Пополнить баланс» (`sf:topup`).
2. **Выбор шлюза** (`sf:topupgw:<provider>`): показываются включённые
   провайдеры магазина. Один шлюз — шаг пропускается. Binance скрыт, если
   для валюты магазина нет фиат-курса (курс задаёт суперадмин, см.
   [binance-topup.md](binance-topup.md)).
3. **Сумма**: пресеты **100 / 500 / 1000** (`sf:topupamt:<provider>:<amount>`)
   или ручной ввод (`sf:topupinput:<provider>`): диапазон
   **1.00–100000.00**, обязателен `is_finite` (NaN/Inf отклоняются).
4. CryptoBot / BTCPay: создаётся инвойс (**amount + fee**), покупатель получает
   ссылку оплаты (`bot_invoice_url` / `checkoutLink`); зачисление — поллингом
   `billing.invoice_poll`, леджер зачисляет ровно amount.
5. Binance: выбор монеты (`sf:topupcoin:<coin>:<amount_raw>`) → экран
   реквизитов: «Переведите РОВНО…» точную крипто-сумму с уникальным хвостом
   (НЕ круглую), предупреждение учитывать комиссию отправителя (сеть
   удерживает её сверх суммы перевода), для XLM обязателен memo, ориентир
   ≈USDT, котировка действует **60 минут** → покупатель присылает txid
   (`sf:topuptxid:<payment_hex>`) → `submit_txid` клеймит депозит.
6. Кнопка **«Проверить оплату»** (`sf:topupchk:<provider>:<payment_hex>`) —
   ручной refresh статуса платежа.
7. Зачисление: одна транзакция (леджер + баланс FOR UPDATE + outbox + аудит
   `balance_change`) → уведомление покупателя (best effort, не ретраится).

## Callback-data витрины (точные имена)

| Callback | Смысл |
|---|---|
| `sf:topup` | вход в пополнение |
| `sf:topupgw:<provider>` | выбор шлюза (пропускается при одном) |
| `sf:topupamt:<provider>:<amount>` | пресет суммы |
| `sf:topupinput:<provider>` | ручной ввод суммы |
| `sf:topupcoin:<coin>:<amount_raw>` | выбор монеты Binance |
| `sf:topuptxid:<payment_hex>` | ввод txid Binance |
| `sf:topupchk:<provider>:<payment_hex>` | «Проверить оплату» (54 байта) |

Legacy bare-варианты (без префикса провайдера) поддерживаются для старых
сообщений: bare amount = btcpay, bare input = btcpay, bare hex-хвост
topupchk распознаётся по формату.

## Redis-ключи (паттерны и TTL)

| Ключ | Паттерн | TTL | Семантика |
|---|---|---|---|
| in-flight | `topup:inflight:<bot>:<customer>` | 120 с | SETNX owned-uuid + compare_and_delete, fail-closed: один активный сценарий пополнения на клиента |
| ввод суммы | `topup:input:<bot>:<customer>` | 300 с | set + refresh, GETDEL one-shot |
| ввод txid | `topup:txid:<bot>:<customer>` | 600 с | SET (перезапись, last-payment-wins) + refresh TTL 600 с, GETDEL one-shot |
| подтверждение покупки | `purchase:confirm:<bot>:<customer>:<placement_hex>:<qty>` | 60 с | SETNX value=total, same-total refresh TTL (followup W5 п.15в), GETDEL one-shot |

## submit_txid (Binance)

- Txid нормализуется в **lower** на входе, длина ≤ 128; claim **глобальный**
  (`FOR UPDATE` + partial UNIQUE `(provider, external_id)`) — один txid не
  может зачислиться двум магазинам.
- Результаты: `paid` (зачислено), `pending` (депозит ещё не подтверждён —
  поллинг продолжит), `already_used` (txid занят другим платежом),
  `already_credited` (параллельный submit того же txid уже зачислен
  победителем), `expired` (котировка истекла), `mismatch` (сумма/монета/адрес
  не совпали — warning `binance_deposit_mismatch` + raw), `not_found_tx`
  (история депозитов по txid пуста), `failed` (hisrec 2/7/8 → платёж FAILED),
  `invalid` (пустой/длиннее 128), `not_found` (платёж не найден или не Binance).
- Отложенное зачисление — событие `binance_credit_deferred`.

## Late-механики трёх провайдеров (авто-зачёт поздних оплат)

Все три ветки требуют **точного совпадения**; несовпадение → блок +
warning + raw (BTCPay — только при PaidLate; EXPIRED+PAID без PaidLate
пропускается молча). Исключение BTCPay (D5A, уточнение F22): точной остаётся
сумма **инвойса**, а `paidAmount` блокирует только **недоплату** (`< expected`);
переплата — в т.ч. систематическая от округления сатов вверх (≤ 1 сата) —
зачисляется ровно `amount` (верхней границы нет), info `topup_overpaid`; излишек
> 1 % от expected или > 1.00 ед. валюты — warning `topup_overpaid_large`
([btcpay-topup.md](btcpay-topup.md)).

| Провайдер | Условие авто-зачёта EXPIRED→PAID | Окно | Mismatch-событие |
|---|---|---|---|
| BTCPay (D5A) | `additionalStatus=PaidLate` + точная сумма/валюта инвойса | 25ч от updated_at | `topup_paid_partial`, `topup_invoice_mismatch`; `topup_overpaid_large` — warning, зачисление то же |
| CryptoBot (B1-A) | инвойс `paid` + `invoice.amount == amount+fee` + валюта совпала | 25ч от updated_at | `topup_cryptobot_paid_late_mismatch` |
| Binance | заявленный txid + точный hisrec: coin + crypto_amount + адрес + статус 1/6 | claimed-txid re-poll 25ч | `binance_deposit_mismatch` |

TTL до EXPIRED: CryptoBot **45 мин** (`expires_in=2700`), BTCPay **60 мин**
(`checkout.expirationMinutes`), котировка Binance **60 мин**
(`BINANCE_QUOTE_TTL_MINUTES`; PENDING без txid → EXPIRED, событие
`invoice_poll_quote_expired`).

Сверка при зачислении: `invoice.amount == amount + fee` (инвойс включает
комиссию, леджер — ровно amount); смена валюты магазина после создания
платежа блокируется guard'ом **`topup_currency_drift`**.

## ADJUSTMENT: ручная корректировка (Owner-only)

Штатный способ урегулировать PaidPartial / mismatch / подтверждённый вне
системы платёж (реализовано в кампании follow-up W2). Прямая правка БД не
нужна.

- Вход: Master Bot → superuser-меню → кнопка **`bp_adj`**. Только
  `is_superuser`; **серверный re-check в каждом getter/handler** визарда
  (клиентская кнопка не является защитой).
- Ввод: магазин → покупатель (telegram_user_id или UUID) → сумма → причина →
  опциональная ссылка на payment (проверяется принадлежность магазину).
- Валидация суммы: знаковый **ненулевой** Decimal, ≤ 2 знаков после запятой,
  `is_finite`, лимит **|amount| ≤ 1 000 000** (`ADJUSTMENT_MAX_AMOUNT`).
  Причина обязательна, ≤ 500 символов (`REASON_MAX_LENGTH`).
- Идемпотентность: reference **`adjustment:<operation_id>`** (UUID визарда);
  повтор упирается в UNIQUE `(tenant_id, reference)` → `duplicate_reference`,
  деньги дважды не двигаются.
- Атомарность: леджер `ADJUSTMENT` + баланс + аудит **`balance_adjustment`**
  (payload: reason, payment_id, new_balance) — ОДНОЙ транзакцией; любой сбой
  откатывает всё.
- **Минус-защита**: `BalanceService.append` берёт баланс `FOR UPDATE`
  (`populate_existing`) и отклоняет операцию, если остаток станет < 0 —
  `DomainError(code="insufficient_funds")` (`billing/service.py:139`),
  событие `balance_adjustment_refused`. Сбой записи →
  `balance_adjustment_failed` → код `adjustment_failed`.

## Актуальная архитектура платёжного контура (по итогам сверки с кодом)

1. **BTCPay и QR**: платформа QR НЕ генерирует — отдаёт только
   `checkoutLink`; адрес, сумма и QR отображаются на внешней странице BTCPay.
2. **ADJUSTMENT** (реализован в кампании W2): штатный поток — ручная
   корректировка через Owner-only UI Master Bot (атомарная транзакция
   FOR UPDATE, `adjustment:<uuid>` в ledger и audit_logs);
   PaidPartial/недоплата блокируется и логируется с raw_payload для разбора;
   переплата `paidAmount` (округление сатов BTCPay) зачисляется ровно `amount`
   с info-событием `topup_overpaid` (F22); излишек > 1 % / > 1.00 ед. валюты —
   warning `topup_overpaid_large` (зачисление то же).
3. **Хранение криптовалюты в БД**: леджер и балансы строго в фиате; в БД
   сохраняется котировка Binance (`payments.crypto_amount`, `coin`,
   `network`) — как котировка, не как средства.
4. **Поток оплаты Binance**: покупатель переводит ТОЧНУЮ сумму с уникальным
   хвостом (не круглую; предупреждение учитывать комиссию отправителя) и
   обязан прислать txid (`submit_txid`); поллер сверяет депозит по
   заявленному txid (`find_deposit`), НЕ сканирует всю историю.
5. **Разделение Redis SETNX и защиты БД**: `purchase:confirm:*`
   SETNX/GETDEL TTL 60 с — one-shot токен подтверждения от повторного клика;
   от двойного списания защищает БД (FOR UPDATE баланса +
   UNIQUE `(tenant_id, reference)`); для депозитов — Redis owned-лок
   `topup:inflight:*` (SETNX TTL 120 с + compare_and_delete, fail-closed).

## Отказы провайдера и события витрины (F21, F14, F17, F23 — финальная волна III)

- `payments.raw_payload.error` при отказе создания инвойса — только санитированная строка
  `"<label> HTTP <status> <code>"`; у BTCPay известные причины классифицируются по белому списку
  фраз: **`dust_threshold`** («Amount below the dust threshold» — сумма ниже dust-минимума
  on-chain) и **`node_unavailable`** («Full node not available» — нода/regtest в IBD, см.
  [btcpay-topup.md](btcpay-topup.md#test-stand-regtest)); иначе машинный `code`. Тело ответа не
  хранится и не логируется. Те же `status_code`/`code` — на `ProviderRejectedError`.
- Переплата: info `topup_overpaid`, warning `topup_overpaid_large` (излишек > 1 % или > 1.00 ед.) —
  зачисление ровно `amount`; недоплата — warning `topup_paid_partial`, зачисления нет.
- События (`service="bot_worker"`): `topup_provider_rejected` (warning; provider, payment_id,
  status_code, code — отказ провайдера в `_do_topup`/`topup_check`, в `_do_topup` payment_id=None);
  `topup_inflight_busy` (warning; provider, bot_id, user_id/customer_id — отказ in-flight-лока);
  `topup_underpaid_check` (info; provider, payment_id, paid_amount, amount — «Проверить оплату» по
  недоплате); `topup_input_used_redis_failed` (warning, best-effort — Redis-флаг подсказки ввода).
- Тексты покупателю: отказ dust → «Сумма ниже минимальной для этого способа оплаты. Укажите сумму
  больше или выберите другой способ пополнения.»; недоплата/PaidPartial (в т.ч. истёкший с оплатой) →
  «Оплата неполная — обратитесь в поддержку.»; истёкший без оплат → «Инвойс истёк. Создайте новый.»;
  текст в течение ~60 с после отказа суммы/провайдера/«Пополнение сейчас недоступно.» → «Нажмите
  «Ввести сумму» ещё раз»; перед HTTP — промежуточное «Создаю инвойс…» (удаляется).
- «Назад» окна шлюза контекстный (B2): из карточки — в карточку, из Профиля/экрана нехватки — в Профиль.
6. **Сессии в handler'ах (правило F15):** handler открывает `session_factory()`
   **без** `begin()`, если сервис коммитит сам (`TopupService.create_topup`,
   `confirm_paid`, `mark_final`, `PurchaseService.purchase`, …);
   `session_factory.begin()` допустим только если код внутри блока никогда не вызывает
   `commit()`/`rollback()` сам (чтения, upsert через репозиторий с commit на выходе
   из блока, прямые `execute()`); конструкция `*Service(...)`, коммитящего внутри,
   запрещена. HTTP-вызов провайдера — вне открытой транзакции: чтения →
   короткий `begin()` (выход = commit), затем HTTP, затем мутации в
   `session_factory()` (пример — `topup_check`). Нарушение: второй `commit()`
   внутри `begin()` даёт `InvalidRequestError` («Can't operate on closed
   transaction inside context manager») — платёж оставался `PENDING` с
   `external_id='pending:…'`, пользователь не получал ни ссылку, ни отказ
   (F15, `_do_topup` / `topup_check`). Статический guard —
   `tests/unit/test_session_wrapper_guard.py` (allowlist сайтов `begin()`,
   запрет `*Service(` внутри блока).
