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


## Операции Owner (task-01c)
- Раздел «Binance операции» — «Операции» главного меню (отдельный верхний суперадмин-раздел,
  IA меню A от 17.12); ключи API, курсы и тумблер — «Настройки» → «Binance (платформа)». Доступ
  и каждое действие — ТОЛЬКО `is_superuser` (серверная проверка в каждом getter/handler); новых
  слагов прав нет (6a).
- **Allowlist** (вывод только на адрес из списка): формат ввода `COIN NETWORK ADDRESS LABEL [TAG]`.
  Монета и сеть нормализуются (`NETWORK_ALIASES`: `TRC20`→`TRX`, `Stellar`→`XLM`, `ERC20`→`ETH`,
  `BEP20`→`BSC` — алиас распознаётся, но пара `BSC` не входит в `COIN_NETWORKS`, поэтому всегда
  отказ `network_mismatch`; монеты `COIN_ALIASES`: `Stellar`→`XLM`, `Tether`→`USDT`) и проверяются по
  `COIN_NETWORKS` (иная пара → отказ `network_mismatch` / `unsupported_coin`); адрес — по форме
  сети (`ADDRESS_PATTERNS`): TRON `T` + 33 base58-символа, Stellar `G` + 55 (только публичный
  ключ; `S…` — секретный seed и отклоняется), EVM `0x` + 40 hex, BTC/ZEC/ADA — по регулярным
  выражениям в коде. Отказ виден alert'ом/notice в окне Allowlist (оператор остаётся в окне),
  успешное добавление — строкой «Адрес добавлен в allowlist.» в списке. Клик по адресу открывает
  карточку адреса («Удалить» — отдельный шаг подтверждения, «Назад»); «Монета вывода» показывает
  только монеты, у которых есть адрес (полные имена: `USDT TRX`, `XLM`).
- **Allowlist** (`addresses_withdraw`): вывод возможен ТОЛЬКО на адрес из allowlist
  (coin+network+address, UNIQUE). CRUD аудируется (binance_allowlist_add/delete).
  Формат добавления сообщением: `COIN NETWORK ADDRESS LABEL [TAG]`.
- **Guard-реестр** (`binance_operations`): UUID операции = PK = withdrawOrderId;
  запись коммитится ДО вызова API; повторный submit (двойной клик) упирается в PK
  и НЕ создаёт второй вызов. Строгая идемпотентность withdrawOrderId у Binance
  не заявлена — локальный guard обязателен.
- **Withdraw**: минималка из config/getall (networkList.withdrawMin); отдельный экран
  подтверждения; XLM — обязательный memo/tag адреса (без него отказ + аудит).
  Кнопка «Статус операции» на экране результата вызывает refresh из withdraw/history
  (0 Email Sent / 2 Awaiting Approval / 3 Rejected / 4 Processing / 6 Completed) —
  статус обновляется в реестре и аудируется. Ручная сверка статуса:
  GET /sapi/v1/capital/withdraw/history?withdrawOrderId=<uuid операции>.
- **ERROR-операции (таймаут/transport)**: вывод мог быть принят Binance несмотря на
  ошибку. Кнопка «Повторить вывод» переиспользует ТОТ ЖЕ withdrawOrderId и сначала
  сверяет history: запись найдена → статус обновлён, повторный apply запрещён;
  history пуст → ре-валидация (allowlist/memo/минималка) и повторный apply с тем же
  id (эксклюзивный claim ERROR→RETRYING; зависший RETRYING пере-клеимится только
  через RETRY_CLAIM_STALE_SECONDS=180с). Новый UUID для того же coin+network+address
  серверно блокируется до сверки всех ERROR/RETRYING операций этого таргета
  (недоступная сверка → отказ, новая операция НЕ создаётся). ВАЖНО: пустая history
  не гарантирует, что apply не был получен (лаг записи Binance) — при сомнениях
  выждите ≥60с и повторите сверку. Отказы до регистрации (allowlist/минималка/memo/
  дубль) аудируются отдельной tx.
- **In-flight guard (fix-3)**: новый UUID для того же coin+network+address отвергается
  с кодом `in_progress`, пока по таргету есть СВЕЖАЯ CREATED (apply ещё выполняется)
  или свежая RETRYING (активный retry другого воркера, updated_at ≥ now()-180с) —
  БЕЗ вызова history: пустая history в этот момент не доказывает неполучение apply.
  Пустая history считается безопасной только для ERROR; протухшая RETRYING сначала
  гасится в ERROR (fenced UPDATE), затем новый UUID допускается.
- **Re-claim зависшей RETRYING (C3-6, followup W3: UI-кнопка есть)**: если воркер умер
  после claim, операция висит в RETRYING. Через RETRY_CLAIM_STALE_SECONDS=180с на
  экране результата появляется кнопка «Переподхватить вывод (re-claim)» (structlog
  `binance_withdraw_reclaim`): она восстанавливает STORED-параметры операции
  (amount/coin/network/адрес allowlist — никогда не текущие параметры экрана) и
  ведёт в подтверждение с ТЕМ ЖЕ withdrawOrderId; серверный claim остаётся
  stale-only. Свежая RETRYING кнопку не показывает, forged-клик отклоняется
  claim'ом (duplicate_operation). Аварийная SQL-процедура сохраняется:
  1) сверить GET /sapi/v1/capital/withdraw/history?withdrawOrderId=<uuid>; 2) если
  запись найдена — обновить статус реестра по истории (повторный apply запрещён);
  3) если пуста и прошло >180с — `UPDATE binance_operations SET status='ERROR',
  updated_at=now() WHERE id='<uuid>' AND status='RETRYING' AND updated_at <
  now()-interval '180 seconds'`, затем повторить операцию с тем же id из UI.
- **Fencing финальных записей retry (C3-2, followup W3; W3-fix R1)**: терминальные
  UPDATE retry-пути выполняются с условием `WHERE status='RETRYING' AND
  updated_at=<время claim>` (поколение claim захватывается через RETURNING);
  «оживший» воркер не затирает ни состояние новой попытки, ни её ЖИВОЙ claim
  (rowcount=0 → no-op, structlog `binance_op_fence_noop`). Аудит пишет историю
  попыток честно в любом случае. Обычный apply-путь не fence-ится (там guard — PK).
- **Guard-скан и кэш-маркер (C3-7, followup W3)**: фильтр таргета в guard выполняется
  в SQL (partial expression index `ix_binance_operations_withdraw_guard`, ревизия
  `binance_guard_perf`: ключи (params->>'coin'), (params->>'network'),
  (params->>'address'), predicate op_type='withdraw' AND status IN
  ('CREATED','ERROR','RETRYING')). ERROR, сверенная с ПУСТОЙ history, помечается
  `params.reconciled_empty=true` + `reconciled_empty_mature` — зрелость
  ФИКСИРУЕТСЯ В МОМЕНТ пустой сверки (updated_at < now()-600с на момент записи,
  W3-fix2 I1/I2); guard пропускает повторные history-вызовы ТОЛЬКО при
  mature=true; незрелый/legacy-маркер переспрашивает history и перезаписывает
  зрелость. Маркер снимается при каждом re-claim (оба ключа); запись маркера
  fenced по status='ERROR' (W3-fix R2) и НЕ бампит updated_at; retire stale
  RETRYING при no-op отказывает новому UUID с in_progress (W3-fix S3).
- **Косметика 01b (followup W3)**: проигравший параллельный submit txid, чей платёж
  уже зачислен победителем (тот же txid), видит «Пополнение уже зачислено.»
  (результат `already_credited`, structlog `binance_submit_already_credited`),
  а не «ожидает подтверждений». Txid нормализуется в lower на входе submit
  (W3-fix2 I3) — claim/UNIQUE видят каноническое значение; лог пишется и в
  ранней последовательной ветке (W3-fix2 I5).
- **Redeem**: POST /sapi/v1/simple-earn/flexible/redeem (productId, redeemAll=true,
  destAccount=SPOT) — по позиции/все позиции; подтверждение обязательно.
- **Convert**: POST /sapi/v1/convert/getQuote (fromAsset, toAsset USDT/USDC, fromAmount,
  walletType=SPOT, validTime=30s) → POST /sapi/v1/convert/acceptQuote (quoteId).
  Выбран convert, НЕ dust-convert: dust конвертирует только в BNB, а задача — в USDT/USDC.
- Аудит каждого действия (успех И ошибка): audit_logs, actions binance_withdraw /
  binance_redeem / binance_convert; append-only партиции + retention detach→archive→
  верифицированный экспорт S3 до DROP — долговечно для финансового аудита.
- Сети вывода в UI — фиксированная карта 01b (COIN_NETWORKS); allowlist принимает только
  поддерживаемые пары COIN_NETWORKS: алиасы нормализуются и хранятся канонично. Строки,
  добавленные до валидации с алиасными сетями (например, `TRC20`, `Stellar`), не видны
  в «Монете вывода» до пересоздания.
