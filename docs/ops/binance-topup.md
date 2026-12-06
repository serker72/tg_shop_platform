# Binance-пополнение (task-01b): настройка аккаунта платформы

## Egress (решение 5a)
- Все запросы к Binance идут **напрямую с IP хоста** (httpx, прокси-код НЕ используется).
- В настройках Binance-аккаунта (API Management) добавьте **статический IP VPS**
  в whitelist ключа («Restrict access to trusted IPs only»). Без этого SAPI
  отвечает 401/-2015 → платёж отклоняется (ProviderRejectedError).
- Для task-01c (withdraw) включите **enableWithdrawalsWhitelist** и заполните
  адресный allowlist в аккаунте; вывод вне allowlist Binance отклонит.

## Ключи
- Платформенные `api_key` + `api_secret` хранятся в таблице
  `platform_payment_settings` (provider='binance') в колонках **EncryptedString**
  (шифротекст gAAAA…, ключ шифрования — `ENCRYPTION_KEY` из env).
- Управление — Master Bot → Системные настройки → «Binance (платформа)»,
  **только суперадмин** (`is_superuser`, серверная проверка в каждом действии).
- Per-tenant строка `tenant_payment_settings` (provider='binance') содержит
  только `is_enabled` + `fee_percent` — ключи в магазины НЕ дублируются.
- Секреты не попадают в логи, FSM и тексты ошибок; секрет-сообщения в Master Bot
  удаляются после ввода.

## Атрибуция депозитов (решение 3a)
- Один аккаунт на все магазины: адрес депозита общий, per-tenant memo API не даёт.
- Каждый PENDING получает **уникальный хвост крипто-суммы** — partial UNIQUE
  `(coin, crypto_amount) WHERE provider='binance' AND status='PENDING'`.
- txid заявляется клиентом и клеймится **глобально** — partial UNIQUE
  `(provider, external_id) WHERE provider='binance'`: один txid не может
  зачислиться двум tenant'ам.
- Зачисление только при совпадении coin + ТОЧНОЙ crypto_amount + адреса
  аккаунта + статус hisrec 1 (success) или 6 (credited).

## Автотесты
- **testnet.binance.vision НЕ поддерживает /sapi/*** — реальные интеграционные
  тесты SAPI невозможны. Все автотесты используют httpx.MockTransport /
  monkeypatch `build_provider`; реальные API-вызовы в автотестах запрещены.
- Приёмка на живом аккаунте — вручную, малыми суммами, с whitelisted IP.

## Фиат-курсы (вариант A, утверждено)
- Депозит считается через USDT: `usdt_amount = (amount_fiat + fee) / rate`,
  `crypto_amount = usdt_amount / price(coinUSDT)` + уникальный хвост.
- `rate` — единиц валюты магазина за 1 USD — задаёт **суперадмин вручную** в
  Master Bot → Системные настройки → Binance (платформа) → Курс RUB/EUR.
  Источник — НЕ внешний API; USD = 1 неявно. Каждое изменение курса пишется в
  append-only audit_logs (`binance_fiat_rates_update`, payload без секретов).
- Курс отсутствует/≤0/не-finite → binance-шлюз недоступен для валюты магазина
  (кнопка не показывается, серверный отказ при создании).
- Смена курса после создания платежа НЕ влияет на зачисление: фиат-сумма
  зафиксирована в payment, леджер зачисляет ровно amount_fiat.

## Делимость сетей (хвост)
Шаг хвоста = минимальная единица фиксированной сети монеты:
| Монета | Сеть | Decimals | Источник |
|---|---|---|---|
| BTC | BTC | 8 | satoshi, Bitcoin core |
| ETH | ERC20 | 18 | wei, EIP-20 |
| TRX | TRC20 | 6 | sun, TRON |
| USDT | TRC20 | 6 | контракт Tether TRC20 (decimals=6) |
| ZEC | ZEC | 8 | zatoshi, Zcash |
| XLM | Stellar | 7 | stroops, Stellar |
| ADA | Cardano | 6 | lovelace, Cardano |

Хвост 1e-8 для USDT/TRC20 не пережил бы округление сети — поэтому шаг
 networks-specific. При смене сети сверять config/getall networkList.

## Кэш адресов и ротация (fix-1)
- Адреса депозита кэшируются в `platform_payment_settings.address_cache`
  (JSONB `coin:network → {address, memo, fetched_at}`, TTL 24ч, last-write-wins).
- Если hisrec.address не совпадает с адресом платежа — запись кэша
  инвалидируется, следующее создание перезапросит deposit/address (ротация).
- Платёж сверяется с адресом, ЗАФИКСИРОВАННЫМ при создании (raw_payload).

## binance_late (утверждено)
- EXPIRED binance-платёж с заявленным txid ре-поллится в окне 25ч от
  updated_at; точное совпадение hisrec (coin+crypto_amount+адрес+статус 1/6)
  → авто-зачёт EXPIRED→PAID (аналог cryptobot_late). Несовпадение — warning
  `binance_deposit_mismatch` + raw-снапшот для ручного разбора.
- Claimed-txid НЕ фейлится по zombie-TTL 25ч; платформа выключена/ключей нет →
  transient (без rejected-streak), in-flight платежи ждут включения.

## Need more data (проверить на живом аккаунте)
- **ETH/ERC20 точность hisrec**: сколько знаков возвращает amount для ETH —
  сверить с делимостью 18 на живом депозите (хвост квантуется по 18 знакам).
- **Минималки депозита сетей**: config/getall (`depositMin`/networkList) —
  значения не захардкожены (не верифицированы); проверить для всех 7 монет
  и зафиксировать здесь. Сейчас guard только crypto_amount>0 и overflow
  Numeric(36,18); слишком малый депозит Binance может не зачислить.

## Эксплуатация
- Котировка действует `BINANCE_QUOTE_TTL_MINUTES = 60` минут: PENDING без txid
  по истечении TTL переходит в EXPIRED (поллинг `billing.invoice_poll`).
- PENDING с txid и статусом 0 (pending) перепроверяется тем же поллингом.
- 429 → backoff на стороне Binance; 418 (бан IP) трактуется как transient —
  поллинг повторит; при длительном бане проверьте whitelist IP.
