# CryptoBot-пополнение (task-01a): per-tenant токен, fiat-инвойсы, late-политика

Сквозной поток плательщика, callback-контракт витрины и ручная корректировка —
[topup-operations.md](topup-operations.md). Стиль и общие механики поллинга —
как у [binance-topup.md](binance-topup.md) и [btcpay-topup.md](btcpay-topup.md).

## Настройка (per-tenant токен и URL)

- Каждый магазин хранит СВОИ `api_key` + `base_url` в `tenant_payment_settings`
  (provider='cryptobot'), колонки **EncryptedString** (ключ — `ENCRYPTION_KEY`
  из env). Управление — Master Bot → магазин → «Настройки оплаты»
  (`billing/presentation/tg_master/settings.py`); там же `is_enabled` и
  `fee_percent`.
- Токен получается у [@CryptoBot](https://t.me/CryptoBot) (Crypto Pay API,
  раздел Crypto Pay → Create App). Секреты не попадают в логи, FSM и тексты
  ошибок; секрет-сообщения удаляются после ввода.
- **URL-allowlist (SSRF-guard, fix-1 TP3)**: `base_url` обязан быть `https` и
  указывать на `pay.crypt.bot` или `testnet-pay.crypt.bot`:
  - дефолт `DEFAULT_BASE_URL = https://pay.crypt.bot/api`;
  - testnet `TESTNET_BASE_URL = https://testnet-pay.crypt.bot/api`.
  Валидация `is_allowed_url` в провайдере + дублирующий guard в конструкторе
  (отказ `ProviderRejectedError`); UI-валидация при upsert отклоняет прочее
  с кодом `invalid_url` и текстом «https://pay.crypt.bot/api или
  https://testnet-pay.crypt.bot/api».
- **Testnet для приёмки**: `https://testnet-pay.crypt.bot/api` + токен от
  **@CryptoTestnetBot** — реальные инвойсы без реальных средств.

## Создание инвойса (сумма, fee, TTL)

- Метод API `createInvoice`: `currency_type=fiat`, `fiat=<валюта магазина>`,
  `amount`, `accepted_assets`, `expires_in=2700` (**45 минут** —
  `INVOICE_EXPIRES_SECONDS`), `payload=<payment_id>` (атрибуция платежа).
- **Конверсия фиат→крипта — на стороне CryptoBot API**: платформа крипто-сумму
  не считает. Плательщик может оплатить любым активом из
  `ACCEPTED_ASSETS = "USDT,TON,BTC,ETH,LTC,BNB,TRX,USDC"`.
- Fee — общая формула (`billing/providers/base.py`):
  `fee = (amount * fee_percent / 100).quantize(0.01, ROUND_HALF_UP)`.
  **Инвойс = amount + fee; леджер зачисляет ровно amount.**
- Ссылка на оплату — `bot_invoice_url` из ответа API.
- Auth-заголовок `Crypto-Pay-API-Token`.

## Поллинг и TTL

Поллинг `billing.invoice_poll` (`app/modules/billing/tasks.py`) — общий для
CryptoBot и BTCPay; запрос статуса — `getInvoices?invoice_ids=<id>`.

| Константа | Значение | Смысл |
|---|---|---|
| `BILLING_INVOICE_POLL_SECONDS` | 60 (env, min 5) | период поллинга |
| `POLL_BATCH_LIMIT` | 100 | платежей за тик, `ORDER BY random()` (tenant fairness) |
| `PENDING_TTL_HOURS` | 25 | общий zombie-TTL: инвойс CryptoBot 45м / BTCPay 60м + ~24ч запас → FAILED |
| `REJECTED_STREAK_LIMIT` | 5 | подряд permanent-отказов → FAILED (`raw_payload.rejected_streak`, событие `invoice_poll_rejected_failed`) |
| `EXPIRED_POLL_WINDOW_HOURS` | 25 | окно re-poll EXPIRED от `updated_at` (late-политика) |

- STATUS_MAP: `active→PENDING`, `paid→PAID`, `expired→EXPIRED`. Неизвестный
  статус → warning `cryptobot_unknown_status` + PENDING (не фейлится).
- Неизвестный invoice id (API не отдаёт 404) → `ProviderRejectedError` —
  учитывается в rejected-streak.
- Классификация ошибок: HTTP 429/5xx → transient (поллинг повторит), 4xx →
  permanent; envelope `ok:false`: code 429/≥500 → transient, иначе permanent.
- Общий zombie-TTL 25ч (инвойс CryptoBot 45м / BTCPay 60м + ~24ч запас):
  «zombie» `pending:%` гасится в FAILED локально (followup W1).

### Отказ провайдера: формат `payments.raw_payload.error` (F21)

Как у BTCPay — только санитированная строка `"<label> HTTP|API <status> <code>"`.
Для HTTP 4xx с JSON-конвертом `code` — символьное имя из `error.name`
(`CryptoBot HTTP 400 REQUEST_ERROR`); для конверта `ok:false` при HTTP 200 — числовой
код в сообщении плюс имя (`CryptoBot API 422 REQUEST_ERROR`), `status_code` у
исключения при этом `None`. Символы вне `[A-Za-z0-9_.-]` заменяются на `_` (≤ 64);
тело, `message` и metadata не логируются и не хранятся. Без кода — как раньше
(`CryptoBot HTTP 400`, `CryptoBot API 400`).

## Late-политика (cryptobot_late, решение B1-A)

EXPIRED-платёж ре-поллится в окне 25ч. Если инвойс стал `paid`:

- `invoice.amount == amount + fee` **точно** и валюта инвойса совпала с
  зафиксированной → **авто-зачёт EXPIRED→PAID**.
- Любое несовпадение → warning **`topup_cryptobot_paid_late_mismatch`** +
  raw-снапшот инвойса в `payments.raw_payload` для ручного разбора; зачисления
  НЕТ. Raw пишется только если отличается от уже сохранённого — идемпотентный
  skip без дрейфа `updated_at` (иначе EXPIRED не выйдет из 25ч окна re-poll).
- `additional_status=None`, `paid_amount=None`: крипто-сумма НЕ сравнивается
  с фиатом; `paid_asset` / `paid_amount` / `paid_fiat_rate` сохраняются только
  в raw для разбора.

## Mismatch-разбор

Общие guard'ы сверки (`billing/topup.py`) — блокируют зачисление и пишут
warning + raw: `topup_invoice_mismatch` (сумма/валюта инвойса ≠ ожидаемым),
`topup_paid_partial` (недоплата), `topup_currency_drift` (валюта магазина
сменилась после создания платежа). Ручное урегулирование — Owner-only
ADJUSTMENT через Master Bot (`bp_adj`): процедура и лимиты —
[topup-operations.md](topup-operations.md#adjustment-ручная-корректировка-owner-only).

## Эксплуатация и ограничения

- Уведомление покупателя о зачислении — best effort: сбой доставки только
  логируется (`billing_notify_failed`), НЕ ретраится; очередь событий —
  `billing.events` (DLQ `billing.events.dlq`).
- TTL инвойса CryptoBot — 45 мин (в отличие от BTCPay 60 мин); после EXPIRED
  late-окно 25ч, затем платёж финален.
- Ключи/URL проверяются при сохранении и при каждом создании инвойса;
  отозванный токен даёт permanent-отказы — после 5 подряд платёж FAILED.
