# BTCPay-пополнение (task-09): Greenfield per-tenant, поллинг, PaidLate

Сквозной поток плательщика, callback-контракт витрины и ручная корректировка —
[topup-operations.md](topup-operations.md).

## Настройка (Greenfield, per-tenant)

- Каждый магазин хранит СВОИ `url` + `store_id` + `api_key` в
  `tenant_payment_settings` (provider='btcpay'), секреты — **EncryptedString**.
  Управление — Master Bot → карточка магазина → «💳 Платежные системы» → BTCPay
  (`billing/presentation/tg_master/settings.py`); там же `is_enabled`,
  `fee_percent`. API-ключ — BTCPay UI → Account → Manage account → API Keys
  (Greenfield). Права ключа — только права магазина на инвойсы:
  `btcpay.store.canviewinvoices` (GET invoices — поллинг статусов) и
  `btcpay.store.cancreateinvoice` (POST invoices — создание инвойса); право можно
  ограничить конкретным магазином суффиксом `:STORE_ID`, например
  `btcpay.store.cancreateinvoice:<Store ID>`. Ручное создание — только через UI
  «Account > Manage account > API Keys» (оператор видит и копирует ключ). Для автоматизации
  интеграций есть `/api-keys/authorize?applicationName=<имя>&permissions=btcpay.store.cancreateinvoice&permissions=btcpay.store.canviewinvoices&selectiveStores=true&strict=true&redirect=<HTTPS-URL>`:
  при `redirect` сервер НЕ показывает ключ, а отправляет его form-POST на HTTPS-callback —
  для ручной настройки этот вариант не подходит.
  ПУСТОЙ список прав = ключ «unrestricted» (все права сервера) — НЕ использовать:
  инвойсы создаются от имени магазина, права на сервер и кошельки не нужны.
  Заголовок запросов: `Authorization: token <API_KEY>`. Официальная документация:
  https://docs.btcpayserver.org/Developers/api/authentication/ .
- URL сервера BTCPay **не ограничивается allowlist'ом** (в отличие от
  CryptoBot) — магазин может использовать свой инстанс. Auth-заголовок
  `token <API_KEY>`.
- **`webhook_secret` зарезервирован**: поле хранится и вводится в панели, но
  провайдером НЕ используется — статусы доставляются ТОЛЬКО поллингом,
  webhook-обработчика нет.
- Секреты не попадают в логи, FSM и тексты ошибок.

## Создание инвойса (сумма, fee, TTL)

- `POST /api/v1/stores/{storeId}/invoices`: `{amount, currency,
  metadata.paymentId, checkout.expirationMinutes: 60}` —
  **TTL инвойса 60 минут** (`INVOICE_EXPIRATION_MINUTES`).
- Fee — общая формула (`billing/providers/base.py`):
  `fee = (amount * fee_percent / 100).quantize(0.01, ROUND_HALF_UP)`.
  **Инвойс = amount + fee; леджер зачисляет ровно amount.**
- **QR платформа НЕ генерирует** — покупателю отдаётся только `checkoutLink`;
  адрес, сумма и QR отображаются на внешней странице BTCPay.

## Поллинг и TTL

Поллинг `billing.invoice_poll` (`app/modules/billing/tasks.py`), запрос —
`GET /api/v1/stores/{storeId}/invoices/{invoiceId}`.

| Константа | Значение | Смысл |
|---|---|---|
| `BILLING_INVOICE_POLL_SECONDS` | 60 (env, min 5) | период поллинга |
| `POLL_BATCH_LIMIT` | 100 | платежей за тик, `ORDER BY random()` (tenant fairness) |
| `PENDING_TTL_HOURS` | 25 | zombie-TTL: 1ч инвойса + 24ч grace → FAILED локально (followup W1) |
| `REJECTED_STREAK_LIMIT` | 5 | подряд permanent-отказов → FAILED (`raw_payload.rejected_streak`, событие `invoice_poll_rejected_failed`) |
| `EXPIRED_POLL_WINDOW_HOURS` | 25 | окно re-poll EXPIRED от `updated_at` (PaidLate) |

- STATUS_MAP: `New/Processing→PENDING`, `Settled→PAID`, `Expired→EXPIRED`,
  `Invalid→FAILED`. Неизвестный статус → warning `btcpay_unknown_status` +
  PENDING.
- `additionalStatus` (Greenfield): `None / PaidLate / PaidPartial / Marked /
  Invalid / PaidOver`; `paidAmount` сверяется с ожидаемой суммой инвойса
  (правило недоплаты/переплаты — см. «Недоплата / переплата» ниже).
- HTTP 429/5xx → transient (поллинг повторит), 4xx → permanent (streak).

### Отказ провайдера: формат `payments.raw_payload.error` (F21)

При отказе `create_invoice` платёж получает `status=FAILED`, а `raw_payload.error` —
только санитированную строку `"<label> HTTP <status> <code>"`, например
`BTCPay HTTP 400 dust_threshold`, `BTCPay HTTP 400 node_unavailable`,
`BTCPay HTTP 401 generic-error`; без кода — `BTCPay HTTP 400`. `code` — машинный `code`
из JSON 4xx (символы вне `[A-Za-z0-9_.-]` заменяются на `_`, длина ≤ 64). У BTCPay
`code` почти всегда `generic-error`, поэтому известные причины классифицируются по
белому списку фраз из `message`: **`dust_threshold`** («Amount below the dust threshold»
— сумма ниже dust-минимума on-chain) и **`node_unavailable`** («Full node not
available»). Само `message`, тело ответа и metadata **не логируются и не хранятся**
(могут содержать эхо запроса). 429/5xx/таймаут — `ProviderUnavailableError`, строка
без кода (`BTCPay HTTP 503`, `BTCPay timeout`). Те же `status_code`/`code` доступны
обработчикам витрины на исключении `ProviderRejectedError`.

## Late-политика (решение D5A)

EXPIRED-платёж ре-поллится в окне 25ч от `updated_at`:

- `additionalStatus = PaidLate` **и** совпадение суммы/валюты инвойса, **и**
  `paidAmount` отсутствует или `≥ expected` → **авто-зачёт EXPIRED→PAID**.
- `PaidPartial` / недоплата (`paidAmount < expected`) / несовпадение
  суммы-валюты инвойса → warning **`topup_paid_partial`** /
  **`topup_invoice_mismatch`** + raw ТОЛЬКО если
  `additionalStatus=PaidLate` (иначе EXPIRED-платёж пропускается молча,
  без warning/raw); зачисления НЕТ — ручной разбор и ADJUSTMENT.
- Переплата (`paidAmount > expected`, в т.ч. от округления сатов) →
  авто-зачёт ровно `amount`, info **`topup_overpaid`**; излишек > 1 % от
  expected или > 1.00 ед. валюты — warning **`topup_overpaid_large`**
  (зачисление то же, см. ниже).
- Валюта магазина сменилась после создания платежа →
  **`topup_currency_drift`**: блок без коммита raw (защита от зачисления
  в чужой валюте).

## Недоплата / переплата `paidAmount` (D5A, уточнение F22)

BTCPay приводит сумму к оплате к **целым сатам с округлением вверх**: инвойс
101.00 RUB при курсе 9 000 000 RUB/BTC (≈ 11.11 сат/RUB) — 101 × 11.11 =
1122.22 сата → к оплате 1123 сата = 101.07 RUB. Поэтому `paidAmount` почти
всегда **больше** ожидаемой суммы инвойса на ≤ 1 сата — это систематическая
переплата, а не ошибка платежа.

- **Переплата** (`paidAmount > expected`, `additionalStatus=None` / `PaidOver`)
  → зачисляется **ровно `amount`** (без fee и без излишка), верхней границы
  нет. Info-событие **`topup_overpaid`** (payment_id, expected, paid); при
  излишке > 1 % от expected или > 1.00 ед. валюты — warning
  **`topup_overpaid_large`** (+ excess_amount), зачисление то же. Излишек
  автоматически не возвращается; при необходимости — Owner-only ADJUSTMENT
  (см. Mismatch-разбор).
- **Недоплата** (`paidAmount < expected`) или `additionalStatus=PaidPartial`
  → warning **`topup_paid_partial`**, зачисления НЕТ, raw-снапшот сохранён —
  ручной ADJUSTMENT.
- Сверка `invoice.amount == amount + fee` и валюты остаётся **точной**
  (`topup_invoice_mismatch`).

## Mismatch-разбор

Три блокирующих события выше (`topup_paid_partial`, `topup_invoice_mismatch`,
`topup_currency_drift`) — сигнал к ручной сверке: raw-снапшот инвойса лежит в
`payments.raw_payload`. Штатное урегулирование: **недоплата** — ручной
ADJUSTMENT; **переплата** — авто-зачёт ровно `amount`, излишек автоматически
не возвращается (при необходимости — ручной ADJUSTMENT); излишек > 1 % от
expected или > 1.00 ед. валюты — warning **`topup_overpaid_large`**
(зачисление то же). Owner-only ADJUSTMENT через Master Bot (`bp_adj`), см.
[topup-operations.md](topup-operations.md#adjustment-ручная-корректировка-owner-only).
Прямая правка БД не нужна и не рекомендуется.

## Зачисление и уведомление

- Зачисление: ОДНА транзакция — леджер (ровно `amount`) + материализованный
  баланс (`FOR UPDATE`) + outbox `publish_transactional` + аудит
  `balance_change`. Повторное `(tenant_id, reference)` → `duplicate_reference`,
  деньги дважды не двигаются.
- Уведомление покупателя (`app/entrypoints/bot_worker/billing.py`, D4):
  сбой доставки только логируется (**`billing_notify_failed`**), НЕ requeue;
  нет клиента/чата → `billing_notify_skipped`. Прокси бота магазина
  учитывается при отправке (followup W3).
- DLQ — `billing.events.dlq`; transient-сбой БД при обработке → republish
  (persist=True, header `x-billing-attempt`, cap 3).

## Эксплуатация и ограничения

- Только поллинг: задержка обнаружения оплаты — до периода поллинга
  (60 с по умолчанию); webhook'ов нет (`webhook_secret` — задел).
- TTL инвойса 60 мин настраивается только константой провайдера; после
  EXPIRED late-окно 25ч, затем платёж финален.
- Недоступность магазина/ключа даёт permanent-отказы — после 5 подряд
  платёж FAILED; проверьте url/store_id/api_key в панели.

## Test stand (regtest)

Локальный стенд BTCPay — `/data/btcpay-test` (btcpayserver 2.5.0, nbxplorer 2.6.27,
bitcoind 32.1 **regtest**, Store `2vG9Fz…`, `http://192.168.88.238:49392`). Подъём —
`cd /data/btcpay-test && docker compose up -d` (~7 с до «Now listening»); rpcuser/rpcpassword —
в его `docker-compose.yml` (в вывод не попадают).

**После каждого рестарта стенда или >24 ч простоя — генерировать 1 regtest-блок ПЕРЕД живыми
шагами пополнения** (утверждённая процедура подъёма, вариант A от 18.12.2026; cron не нужен).

Цепочка отказа (д fact 18.12.2026 12:48 MSK, B.2 на `100` RUB):

1. tip-блок regtest старше `max_tip_age` (24 ч) → bitcoind после рестарта снова
   `initialblockdownload=true` (latch «IBD завершён» сбрасывается рестартом);
2. nbxplorer: `isSynched=false`/`isFullySynced=false`, состояние `CoreSynching` (не Ready);
3. BTCPay на любой `POST /invoices` отвечает **400** `generic-error`
   «Error BTC-CHAIN: Payment method unavailable (**Full node not available**)»; курс и ключ
   ни при чём. В приложении: платёж FAILED, `raw_payload.error = "BTCPay HTTP 400
   node_unavailable"`, warning `topup_provider_rejected`, покупателю «Не удалось создать
   инвойс, попробуйте позже.»

**Лечение** — сгенерировать 1 блок (кошелёк в bitcoind не загружен, `getnewaddress` недоступен,
coinbase уходит на burn-адрес — для синхронизации не важно). Адрес получают по дескриптору
с точкой генератора secp256k1 (приватный ключ неизвестен):

```
bitcoin-cli -regtest getdescriptorinfo 'wpkh(<G>)'          # → "descriptor": "wpkh(...)#<checksum>"
bitcoin-cli -regtest deriveaddresses 'wpkh(<G>)#<checksum>'  # → bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080
bitcoin-cli -regtest -rpcuser=<user> -rpcpassword=<pass> generatetoaddress 1 bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080
```

Порядок аргументов `generatetoaddress` — `nblocks address`; `deriveaddresses` без checksum
отвечает «Missing checksum». Проверка: `getblockchaininfo` → `initialblockdownload=false`
сразу; статус nbxplorer `GET /v1/cryptos/btc/status` (Basic-auth по cookie
`data/nbxplorer/RegTest/.cookie`) → `isFullySynced=true` через **~8 с** (лог `NBXplorerSynching =>
Ready`); BTCPay принимает инвойсы ещё через **~10 с** («Connected to WebSocket of NBXplorer»;
POST через 1 с после Ready — ещё 400). Диагностический POST инвойса ключом тенанта из
`bot_worker` → 200. Правило стенда: отказ «Full node not available» после простоя — это стенд,
не код (`b2-diagnosis.md`, журнал приёмки III).
