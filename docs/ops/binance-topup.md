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

## Эксплуатация
- Котировка действует `BINANCE_QUOTE_TTL_MINUTES = 60` минут: PENDING без txid
  по истечении TTL переходит в EXPIRED (поллинг `billing.invoice_poll`).
- PENDING с txid и статусом 0 (pending) перепроверяется тем же поллингом.
- 429 → backoff на стороне Binance; 418 (бан IP) трактуется как transient —
  поллинг повторит; при длительном бане проверьте whitelist IP.
