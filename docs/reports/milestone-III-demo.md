# Веха III — сценарий ручной приёмки (демо в Telegram + сверка БД/логов/метрик)

Формат — как [milestone-II-demo.md](milestone-II-demo.md): подготовка, затем пронумерованные шаги
(«Шаги» → «Ожидаемый результат» → чек-бокс). Шаги разделены на **«Шаги в Telegram»** (повторяемы
заказчиком без доступа к серверу) и **«Сверка исполнителя»** (SQL/Redis/LogQL/PromQL — делает
исполнитель после блока оператора). Источники: операторские сценарии приёмки (W1 §1–5+§17,
W2–W3 §6–§12+§14, W4 §14–§18), чек-лист приёмки §1–18, реестр замечаний F1–F28 и журнал
прогона 16.12–18.12.2026. Отчёт автотестов принимаемой версии —
[milestone-III-tests.md](milestone-III-tests.md).

**Принято по автотестам (решение владельца 17.12.2026):** §12 Telethon (внешние группы, живой
номер) и живой Binance (пополнение/вывод) — на локальном стенде не проверяются (нет личного
аккаунта Telegram и корпоративного доступа Binance); живые прогоны остаются на приёмке заказчика.

## Подготовка

1. **Стенд — основной dev-стек** `/home/serg/projects/tg_shop_platform` (`tg_shop_platform-*`,
   данные в `/data/tg_shop_platform`, `bot_worker` scale=2 c overlay single-host). Подъём — по
   утверждённой процедуре: `make init-dirs` → `make obs-up` → `make up` → `make agent-up` →
   `bot_worker` ×2 → `make ready` → `btcpay-test` → **generate 1 regtest block** (иначе BTCPay
   отвечает 400 «Full node not available» — см. [btcpay-topup.md](../ops/btcpay-topup.md#test-stand-regtest)).
   После смены кода — `make build` (run-цели не пересобирают).
2. Ключевые адреса (секреты не выводить): BTCPay regtest `http://192.168.88.238:49392`
   (Store `2vG9Fz…`, ключ тенанта canviewinvoices+cancreateinvoice); CryptoBot testnet
   `https://testnet-pay.crypt.bot` (токен от @CryptoTestnetBot); Grafana/Prometheus/Loki —
   obs-стек dev (`make obs-up`), доступ через Caddy.
3. Сверки выполнять из каталога стенда:
   `docker compose exec -T postgres psql -U tg_shop_platform -d tg_shop_platform -c "<SQL>"`;
   Redis — `docker compose exec -T redis redis-cli`; логи — `docker compose logs --since 30m bot_worker`
   или Loki `{service="bot_worker"} |= "<событие>"`.
4. Аккаунты: суперадмин Master Bot (`make superuser TG_ID=<id>`, в прогоне — serker72/421250556);
   тенант «Магазин №1» (RUB, язык `ru`, магазин открыт, `is_buy_enabled`, captcha вкл/выкл по шагу);
   ShopBot тенанта с токеном @BotFather через прокси пула; **покупатель** — отдельный аккаунт,
   клиентский бот `/start`; testnet-монеты CryptoBot — @CryptoTestnetBot → Wallet → Deposit (актив TRX).
5. Master Bot — @ksk_shop_platform_master_bot. Работать в нижнем (последнем) сообщении диалога;
   при «молчании» кнопок — `/start` (устаревшая клавиатура, F10 не подтвердился).
6. Предусловия живых платежей: BTCPay-нода в Ready (после generate 1 block — ~8 с, инвойсы
   принимаются через ~10 с); суммы инвойса ≥ 100 RUB (on-chain без Lightning: < ~50 RUB ниже dust).

## Ход приёмки

### Шаги в Telegram (повторяемы заказчиком)

#### 1. Подготовка данных: Master Bot, магазин, валюта, бот (§1–2)
**Шаги:**
- `/start` в Master Bot суперадмином → главное меню («Магазины», «Сотрудники», «Роли», «Логи»,
  «Прокси», «Операции», «Настройки»). «Магазины» → создать магазин, «Настройки магазина»: валюта
  RUB (BF1 — выбор валюты), язык по умолчанию `ru`, `is_buy_enabled` вкл, модерация выкл.
- Карточка магазина → «Боты» → добавить токен ShopBot → ▶️ Запустить → 🟢 running.
- Покупатель: `/start` в боте магазина → приветствие/язык → «Каталог» виден, баланс 0.
**Ожидаемый результат:** тенант с `tenant_settings.currency=RUB`, `default_language_code=ru`,
бот running, клиент зарегистрирован.
Статус 2026-12-16/17: A.1–A.5, A.3-доп (язык), C.1 ✅ (сверка); валюта заблокирована guard после
первого платежа (B.6 — по автотестам).
- [x] Пройдено

#### 2. Каптча первого /start (§17)
**Шаги:** новый аккаунт `/start` → PNG-пример + 6 кнопок 2×3; текст до ответа → «Сначала пройдите
проверку.»; неверный ответ → новая картинка; просрочка (4 мин) → «Задание устарело»; 3 ошибки →
cooldown 5 мин; верный ответ → регистрация; существующий покупатель проходит без капчи.
**Ожидаемый результат:** клик-лог `result="captcha"`, `client_bot_captcha_issued/answer`, POSTоронний
callback — отказ (автотесты).
Статус 2026-12-16: B.1–B.10 ✅ (сверка).
- [x] Пройдено

#### 3. Админка каталога (§3)
**Шаги:** разделы → категории (переименование, перенос) → подкатегории (M2M) → 10 товаров → 12
размещений; override цен/описания по валюте и сброс «-»; «Порядок» размещения; копирование в
подкатегории; массовое редактирование товаров и размещений (bulk «- - -» сбрасывает цены).
Неверный текст в поле «Порядок» (`abc`) → «Некорректный порядок: целое число от 0 до 1000000.».
**Ожидаемый результат:** всё в `audit_logs`, в витрине — override при наличии, иначе базовые цены.
Статус 2026-12-16/17: D.1–D.11 ✅ (сверка). Находка F6: отказ на текст показывался только notice —
исправлен финальной волной (reply на ввод, повтор — п. П4).
- [x] Пройдено

#### 4. Единицы и модерация (§4)
**Шаги:** «Каталог → Товары → карточка → Единицы → ➕ Загрузить»: одно фото → единица
`is_published=true` (модерация выкл); «только текст» → отказ «Нужно фото или видео.»;
магазинный тумблер → новая единица «🕓» → «Одобрить»/«Отклонить»; глобальный тумблер (суперадмин)
перекрывает магазинный (OR, индикатор); `is_fixed`, архивация.
**Ожидаемый результат:** «Доступно: N» в карточке считается по опубликованным AVAILABLE-единицам;
«🕓» после выключения модерации не публикуется автоматически (решение 1; строка «Ожидает одобрения: N»
в «Настройки магазина» — после финальной волны).
Статус 2026-12-17: одиночные фото/видео ✅ (обход: 4 единицы «Товар 1»), E.2–E.5, E.4-доп ✅.
**Альбомы «3 фото» / «2 фото + видео» — ❌ на прогоне (F7/F8), исправлены финальной волной — повтор П1.**
- [x] Пройдено (кроме альбомов — П1)

#### 5. Витрина клиентского бота (§5)
**Шаги:** `/start` → «Каталог» → разделы → категории → подкатегории → товары (2 страницы,
пейджер `1/‹/N/M/›`) → карточка; «Назад» по уровням (Redis `sf:nav`); unlimited без единиц —
«Нет в наличии»; закрытый магазин — «Каталог» недоступен.
**Ожидаемый результат:** цены/описания = override размещения, иначе базовые (язык магазина).
Статус 2026-12-17: F.1–F.6 ✅ (сверка). Находки F12 (нет «В меню» из корня каталога → добавлена
кнопка, после финальной волны), F13 (ответ на «Подтвердить» до выдачи — после волны).
- [x] Пройдено

#### 6. ADJUSTMENT — корректировка баланса Owner-only (§14)
**Шаги:** Owner UI «Операции → ADJUSTMENT» (ранее «Корректировка баланса»): выбор покупателя,
сумма + причина; `+1000`, `+50`; `-25` при достаточном балансе; `-25` при 5.00 → отказ
(минус-защита); повторный submit → одна операция.
**Ожидаемый результат:** леджер `adjustment:<uuid>`, баланс = SUM(леджер), аудит одной транзакцией.
Статус 2026-12-17: A.1–A.4 ✅ (P.5: −25 → 5.00 → «Недостаточно средств»); A.5 — автотесты.
- [x] Пройдено

#### 7. Пополнение через BTCPay regtest (§6)
**Шаги:** карточка магазина → «💳 Платежные системы» → BTCPay: URL, Store ID, ключ (сообщение
удаляется), fee 1 %, «Включить». Покупатель: «Пополнить баланс» → пресеты 100/500/1000 или
«Ввести сумму»: отказы `0`, `-5`, `abc`; `1` → dust-отказ on-chain; `100` → checkout-ссылка
(QR нет) → оплата на странице BTCPay regtest → «Проверить оплату» ×3 → «Баланс пополнен!».
Неоплаченный инвойс 500 → через 60 мин «Инвойс истёк. Создайте новый.» In-flight: при живом
локе второе пополнение → «Пополнение уже обрабатывается…».
**Ожидаемый результат:** платёж PAID поллером (≤60 с), `DEPOSIT` ровно `amount` (fee не зачисляется),
уведомление «Баланс пополнен!», дублей нет.
Статус 2026-12-18: B.1 ✅; B.2 ✅ после устранения IBD regtest (блок 195, 13:08); B.3 ✅ после F22
(`a07ae53f` PAID 14:40:12, DEPOSIT 100.00, баланс 105.00); B.4 ✅ (3 клика, дублей нет);
B.5/C.4 ✅ (15:17–15:21); B.5-повтор `d2ccd934` 500 → B.8 ✅ 16:48 «Инвойс истёк»; B.6/B.7 — автотесты.
Находки: F15 (`begin()`+commit → тишина), F16, F21 (лог отказа), F22 (ceil сатов), F23 (текст
недоплаты), F24 (media-карточка), B2 «Назад», F17, F14 — закрыты `366131e`, `411e053` и финальной волной.
- [x] Пройдено

#### 8. Покупка с внутреннего баланса (§7)
**Шаги:** карточка → «Купить» → количество 1…min(available,5) → «Подтвердить» → медиа +
success-экран; unlimited «Ключ VIP»: quantity=1, две покупки подряд; P.4 смена цены (override 120)
→ reconfirm; P.8 `is_buy_enabled` off → отказ; P.5 недостаточно средств → отказ целиком.
**Ожидаемый результат:** заказ PAID, леджер PURCHASE `order:<id>`, единицы AVAILABLE→SOLD
(сначала is_fixed, затем FIFO), delivered_at проставлен.
Статус 2026-12-17: P.0, P.1–P.8 ✅ (6 заказов PAID/delivered, дублей нет; баланс 650 → 5.00 после
ADJUSTMENT −25). P.3 «двойной клик» вручную невоспроизводим — автотесты (GETDEL-токен).
- [x] Пройдено

#### 9. Рассылки, кнопки каталога, redelivery (§8)
**Шаги:** «Кнопки рассылок» → 3 кнопки category/subcategory/product («тип → UUID цели →
название», промпт «Отправьте ID цели:»); «Рассылки» → текст + медиа + кнопки → предпросмотр →
«🚀 Запустить»; покупатель получает рассылку с кнопками, нажимает категорию/подкатегорию/товар;
деактивация цели → кнопка пропущена («Пропущено невалидных кнопок: 1.»); отчёт создателю в ЛС.
P.9→M.6: агент прячет MinIO-объект единицы «Ключ VIP» → покупка 250 → «Оплата прошла, но товар
не доставлен…» → агент возвращает объект → redelivery доносит медиа + «Ваш заказ доставлен.»
**Ожидаемый результат:** рассылка COMPLETED, deliveries SENT, снимок кнопок; клик-лог `sf:mc:…`/
`sf:ms:…`/`sf:mp:…`/`sf:mb` (после финальной волны); redelivery: тик `orders.redeliver` ≤5 мин
после покупки, `delivered_at`, `delivery_attempts=1`.
Статус 2026-12-17/18: M.1 ✅, M.2 ✅ (COMPLETED 1/0/0), M.3/M.5 частично (контент рассылки
«поглощался» первым кликом — F19, исправлен финальной волной: П6), M.4 ✅ (`mailing_button_skipped`),
M.6 ✅ 18:05 (тик 15:05:00Z, delivered 15:05:07Z, attempts=1 — после сброса `delivered_at`),
M.7 — автотесты. Находка F28 (первый прогон M.6: «Ваш заказ доставлен.» без медиа) — исправлена
финальной волной; урок — возвращать объект до первого eligible-слота (≤5 мин).
- [x] Пройдено (M.3/M.5 полностью — П6)

#### 10. Пополнение через CryptoBot testnet (§9)
**Шаги:** «💳 Платежные системы» → CryptoBot: testnet-токен, URL `https://testnet-pay.crypt.bot`
(чужой хост/http → отказ), fee 0.00, «Включить»; «Пополнить баланс» → шлюзы BTCPay + CryptoBot;
пресет 500 → fiat-инвойс (expires 45 мин, accepted_assets USDT/TON/BTC/ETH/LTC/BNB/TRX/USDC);
в @CryptoTestnetBot → Wallet → Deposit взять TRX → оплатить инвойс по ссылке → «Проверить оплату».
**Ожидаемый результат:** PAID поллером, DEPOSIT 500.00, `paid_asset TRX`, `paid_amount`,
`paid_fiat_rate` в `raw_payload`, `expiration_date = created + 2700 с`.
Статус 2026-12-18: C.1 ✅ 15:13; C.2 ✅ 15:14; C.3 ✅ 16:12:04 (`e148b6e3`, TRX 21.474314 × 23.2836
→ 500.00 RUB, баланс 605.00, оплата за 2 мин 58 с до истечения); C.4 ✅ (in-flight, 15:17–15:21);
C.5 cryptobot_late — автотесты.
- [x] Пройдено

#### 11. Binance-пополнение (§10) — моки/UI; живой Binance — по автотестам
**Шаги:** «Настройки» → «Binance (платформа)»: ключи (удаляются, шифротекст), «Включить» без
ключей → отказ; фиат-курсы USD→RUB/EUR (RUB=90, аудит `binance_fiat_rates_update`); в «Платежные
системы» магазина → Binance: только `is_enabled` + fee_percent (1.00); котировки/хвост суммы/txid —
только автотесты (testnet.binance.vision без SAPI).
**Ожидаемый результат:** N.1 ✅ 17.12 (RUB=90; «Включить» без ключей не включил), N.2 ✅
(`tenant_payment_settings` binance enabled, fee 1.00); N.3/N.4 — автотесты/Production (runbook
`binance-topup.md` § Need more data).
**Принято по автотестам (решение владельца 17.12):** живой Binance не проверяется.
- [x] Пройдено (UI) / принято по автотестам (живой)

#### 12. Binance management — Owner-only (§11)
**Шаги:** «Операции» (верхний раздел главного меню, только суперадмин; после финальной волны —
ранее «Binance (платформа)») → Allowlist: `USDT TRX <T…> <label>`, `XLM XLM <G…> <label>`
(алиасы `TRC20`→`TRX`, `Stellar`→`XLM` нормализуются; неверная пара/формат → отказ в окне);
клик по адресу → карточка («Удалить»/«Назад»); «Вывод» → «Монета вывода» → сумма → подтверждение;
redeem/convert — экраны без вызовов API.
**Ожидаемый результат:** аудит `binance_allowlist_add/delete`, отказы видны в окне.
Статус 2026-12-17: O.1 ✅, O.2 ✅ (CRUD/аудит: 5 add, 4 delete; итог 1 строка XLM), O.3 ⚠️ тупик
(F20 дефект 2: `TRC20`/`Stellar` не совпадали с сетями `TRX`/`XLM`) — исправлен финальной волной
(task-02), повтор П7. Реальные выводы средств не выполнялись.
- [x] Пройдено (O.3 — П7)

#### 13. Внешние группы Telethon (§12) — принято по автотестам
**Шаги:** «Настройки» → «Платформенные ключи Telegram» (экран открыт — G.1 ✅ 17.12,
`userbot_platform_settings` 0 строк); onboarding сессии, группы, рассылки от аккаунта, отзыв —
**по автотестам** (unit + integration).
**Принято по автотестам (решение владельца 17.12):** личный аккаунт Telegram не используется.
- [x] Принято по автотестам

#### 14. Follow-up W6: Loki/Alertmanager (§14)
**Шаги (агент):** Grafana → Alerting → правила Loki ruler; Prometheus rules; `reserved_by`
cutover — автотесты (бан прокси отпустил бы оба бота стенда).
**Ожидаемый результат:** правила активны; Alertmanager 0.28.1 **не имеет** `/api/v2/rules` (404) —
смотреть Loki `/loki/api/v1/rules` и Prometheus `/api/v1/rules`.
Статус 2026-12-18 15:50: D.1/D.3/D.4/D.22 ✅ автотесты; D.5 ✅ (Loki 5 групп/10 правил — после
финальной волны 11, Prometheus 6/25, 1 firing low disk `/`); D.6 — автотесты.
- [x] Пройдено

#### 15. Build/run split (§15)
**Шаги (агент):** `make build` отдельно; `make up` без BUILD не пересобирает; `make ready` rc 0;
`docker stats` против per-service `*_MEM_LIMIT`; `make i18n-check` rc 0.
Статус 2026-12-18: D.7 ✅ (image до = после, `make up` 8 с, scale→1 вернул overlay ×2), D.8 ✅
(лимиты 5/5, использование 70–79 %), D.24 ✅ (`make i18n-check` rc 0).
- [x] Пройдено

#### 16. «Лог-каналы»: 3 потока логов магазина (§18)
**Шаги:** карточка магазина → «📋 Лог-каналы»: для clients/catalog/ops «Задать chat_id»
(`-1005855271132`), «Задать топик» (5/7/9), «Включить», «Тестовая отправка» → сообщение в
группе/топике; при пустом `LOG_BOT_TOKEN` → «Сервис-бот логов не настроен»; «Выключить»/«Включить».
**Ожидаемый результат:** `tenant_log_channels` 3 строки enabled, аудит `iam.tenant.log_channel_set`,
`tenant_log_test_sent`; повторный ввод того же chat_id — топик сохраняется (F26, после финальной волны).
Статус 2026-12-18: D.9 ✅ 17.12 (15:57 по часам хоста), D.10–D.12 ✅ (W4-1 16:40: тест-отправки ×3,
`tenant_log_test_send_failed` ×1 на несуществующем топике — канал не отключился). Находка F26
(повторный ввод того же chat_id сбросил топик clients 5→NULL) — исправлен финальной волной (П8);
обход: «Задать топик» → 5. F25 (оформление окна/промпта) — после волны.
- [x] Пройдено (повтор ввода того же chat_id — П8)

#### 17. stock.view_own и «В меню» (§16)
**Шаги:** «Каталог → Товары → карточка → Единицы»: суперадмин видит весь сток (Товар 1 = 6,
Товар 2 = 2, «Ключ VIP» = 1 → 9); «Фактические права» — «Все права (суперпользователь)»; на 13
экранах внизу [Назад][В меню] (каталог, сток, рассылки, кнопки, настройки магазина, визарды) →
«В меню» → главное меню; confirm «Деактивировать магазин?» → [Да][Нет][В меню]; «В меню» из
глубины → пустой `dialog_data`.
**Ожидаемый результат:** клик-лог `wiz_menu`, cleanup-failed 0; счётчик «Доступно» = БД.
Статус 2026-12-18: D.13 ✅ (17:20), D.15 ✅, D.16 ✅ (13 экранов, `wiz_menu` ×8(+3), 0 ошибок),
D.17 а–г ✅; D.14 — автотесты. Находка F27 (confirm [Да][Назад], метки «Закрыть» у корней) —
исправлена финальной волной (П9).
- [x] Пройдено (confirm «Нет»/корни — П9)

#### 18. Доставка событий в потоки логов (§18)
**Шаги:** «Каталог → Товары → Товар 2 → Единицы → ➕ Загрузить → одно фото» → сообщение в catalog;
две покупки → «🛒 Покупка #7», «#8» в clients; «Настройки магазина» → тумблер «Уведомления»
выкл→вкл (16 переключений) → поток ops, не чаще 15/мин; «Выключить» поток → ничего не приходит;
исключить сервис-бота из группы → канал авто-выключается + уведомление админу в ЛС.
**Ожидаемый результат:** `tenant_log_sent` 22 = purchase 3 / stock_upload 1 / settings_change 18;
лимит 15/60 с без потерь; `tenant_log_channel_disabled`.
Статус 2026-12-18: D.18 ✅ (17:33), D.19 ✅ (пути уточнены), D.20 ✅ (16/16, 16-е через 42.3 с),
D.21 ✅ (`tenant_log_channel_disabled`, ops thread 9→154), D.22 — автотесты; §18 закрыт 17:58.
- [x] Пройдено

### Сверка исполнителя (SQL / Redis / LogQL / PromQL)

Выполняется одной волной после блока оператора; числа — из журнала прогона 16.12–18.12.2026.

#### V1. Стенд и данные (§1–2, §15)
- `SELECT t.name, t.is_active, s.currency, s.default_language_code, s.is_store_open, s.is_buy_enabled FROM tenants t JOIN tenant_settings s ON s.tenant_id=t.id;`
  → «Магазин №1», RUB, `ru`, открыт, покупка вкл. `SELECT status, count(*) FROM bots GROUP BY 1;` → running.
- `make ready` rc 0; `docker compose ps` — healthy, `bot_worker` ×2 в сетях `default + obs_default`; `APP_COMMIT` в контейнерах = ожидаемому.
- Факт 18.12 (D.7/D.8): image до = после `make up` (8 с, без сборки), scale→1 вернул overlay ×2; лимиты памяти 5/5 контейнеров, использование 70–79 %.
- [x] Сверено (17–18.12)

#### V2. Клик-лог, капча, аудит каталога (§17, §3, §4)
- `SELECT to_timestamp(created_at), action_type, left(callback_data,40) FROM user_activity WHERE telegram_user_id=421250556 ORDER BY created_at DESC LIMIT 20;`
  (Master Bot пишет с `tenant_id=NULL`; клиентский бот — `source='client_bot'`, `result='captcha'` для капчи).
- structlog `client_bot_captcha_issued/answer` (WRONG/CORRECT/EXPIRED); Redis `sf:captcha:*` (deep-link payload — до верного ответа).
- `SELECT count(*) FILTER (WHERE is_published) AS published, count(*) AS total FROM product_items WHERE tenant_id=… AND status='AVAILABLE' AND is_deleted=false;`
  — D.13 (18.12): Товар 1 = 6, Товар 2 = 2, «Ключ VIP» = 1 → 9 = сток (legacy 0).
- `SELECT action, created_at FROM audit_logs WHERE created_at > now() - interval '1 hour' ORDER BY created_at DESC LIMIT 30;` — мутации каталога, настроек, ADJUSTMENT.
- [x] Сверено (17–18.12; альбомы — П1)

#### V3. Пополнения BTCPay / CryptoBot (§6, §9)
- `SELECT provider, status, amount, fee, external_id, raw_payload->>'error' AS err, raw_payload->>'paid_asset' AS asset, raw_payload->>'paid_amount' AS paid, created_at, updated_at FROM payments ORDER BY created_at DESC LIMIT 5;`
  — факты 18.12: `a07ae53f` btcpay PAID (DEPOSIT 100.00, `topup_overpaid` 101.00/101.07); `d2ccd934` 500 → EXPIRED (TTL); `5453a344` FAILED `BTCPay HTTP 400` (regtest IBD); `e148b6e3` cryptobot PAID 16:12:04 (`paid_asset TRX 21.474314`, rate 23.2836, `expiration_date = created + 2700 с`); zombie `4011d8ac` → FAILED `invoice_poll_ttl_failed`.
- `SELECT amount, balance_after FROM balance_transactions WHERE reference LIKE 'topup:%' ORDER BY created_at DESC LIMIT 3;` + `SELECT amount FROM balances …;` — леджер = баланс (605.00 после C.3).
- Redis: `topup:inflight:<bot>:<customer>` — лок ставится на время сценария (TTL 900 с в прогоне), снимается в `finally`; после отказа — ключа нет.
- Loki: `{service="bot_worker"} |~ "topup_paid_partial|topup_overpaid|topup_provider_rejected|billing_event_received"`.
- nbxplorer: `GET /v1/cryptos/btc/status` → `isFullySynced=true` после generate 1 block.
- [x] Сверено (18.12; тексты F17/F23 и лог F21 — П2)

#### V4. Покупки (§7)
- `SELECT id, status, total_amount, delivered_at, delivery_attempts, created_at FROM orders ORDER BY created_at DESC;` — 17.12: 6 PAID/delivered, attempts 0; 18.12: `bcd0c0c5` (Ключ VIP, 250) до-доставлен (`delivered_at=15:05:07Z`, attempts=1).
- `SELECT o.id, count(i.*) FROM orders o JOIN order_items i ON i.order_id=o.id GROUP BY 1;` — N единиц SOLD (is_fixed первым, затем FIFO); unlimited — единица остаётся AVAILABLE.
- `SELECT amount, reference FROM balance_transactions WHERE reference LIKE 'order:%' OR reference LIKE 'adjustment:%' ORDER BY created_at;` — леджер = баланс.
- Redis `purchase:confirm:<bot>:<customer>:<placement>:<qty>` — GETDEL-токен TTL 60 с (двойной клик — автотесты).
- [x] Сверено (17–18.12)

#### V5. Рассылки и кнопки (§8)
- `SELECT status, total_recipients, sent, blocked, failed, jsonb_array_length(buttons_snapshot) AS buttons FROM mailings ORDER BY created_at DESC LIMIT 3;`
  `SELECT status, count(*) FROM mailing_deliveries GROUP BY 1;` — M.2: COMPLETED 1/0/0, SENT ×1, снимок 3 кнопки; M.4: `mailing_button_skipped` (product «Товар 5» деактивирован).
- Клик-лог: `SELECT callback_data FROM user_activity WHERE callback_data LIKE 'sf:c:%' OR callback_data LIKE 'sf:sub:%' OR callback_data LIKE 'sf:mc:%' OR callback_data LIKE 'sf:ms:%' OR callback_data LIKE 'sf:mp:%' OR callback_data='sf:mb';`
  — 17.12: `sf:c:…:1` единственный клик (F19); после финальной волны — `sf:mc:/sf:ms:/sf:mp:` (П6).
- Loki: `{service="bot_worker"} |~ "mailing_queued|mailing_finished|mailing_button_skipped|mailing_buttons_dropped"`.
- [x] Сверено (17.12; новые префиксы — П6)

#### V6. Redelivery P.9→M.6 (§8)
- Подготовка (агент): MinIO-объект единицы «Ключ VIP» `catalog/items/<item>/…/0.jpg` → `0.jpg.p9-bak` (`mc mv`, alias p9); покупка → `purchase_delivery_failed` (`StorageObjectNotFoundError`) → `purchase_delivery_failed_final`, клиенту «Оплата прошла, но товар не доставлен…», `delivered_at IS NULL`.
- **Объект вернуть ДО первого eligible-слота** (≤5 мин: poll 300 с + grace 300 с). В прогоне 18.12 restore завершён 14:48:00Z — позже тика 14:45:05Z → сработала permanent-ветка (F28). После финальной волны отсутствие объекта = transient: `order_redelivery_file_transient`, attempts +1 за слот, cap 10 ≈ 50 мин → `OrderRedeliveryAttemptsExhausted`; «Ваш заказ доставлен.» без медиа не отправляется; после restore — доставка на следующем слоте.
- `SELECT id, delivered_at, delivery_attempts FROM orders WHERE id='bcd0c0c5-09bd-4d03-a549-3657ddca6a60';` — после `UPDATE … SET delivered_at=NULL, delivery_attempts=0` тик 15:05:00Z → `delivered_at=15:05:07Z`, attempts=1.
- Loki: `{service="bot_worker"} |~ "order_redelivery_|scheduled_task_done"`; Redis `order:redeliver:skip:<order_id>` (нет);alert `OrderRedeliveryPermanentFilesFailed` (после финальной волны).
- [x] Сверено (18.12; новая семантика — П9)

#### V7. Binance UI (§10–11)
- `SELECT provider, is_enabled, fee_percent, (api_key <> '') AS key_set FROM tenant_payment_settings WHERE tenant_id=…;` — binance enabled, fee 1.00 (N.2).
- `SELECT coin, network, left(address,6), label FROM binance_allowlist;` — O.2: 5 add / 4 delete, итог 1 строка XLM; аудит `binance_allowlist_add/delete`, `binance_fiat_rates_update` (RUB=90).
- `SELECT count(*) FROM userbot_platform_settings;` → 0 (G.1 — только экран).
- [x] Сверено (17.12; алиасы/карточка адреса/«Операции» — П3)

#### V8. «Лог-каналы» и доставка событий (§18)
- `SELECT stream, chat_id, message_thread_id, is_enabled FROM tenant_log_channels WHERE tenant_id=…;` — clients t5, catalog t7, ops t9 → t154 (D.21), одна группа `-1005855271132`.
- `SELECT action, created_at, payload FROM audit_logs WHERE action LIKE 'iam.tenant.log_channel_%' ORDER BY created_at;` — 6× `log_channel_set`, `log_channel_enabled` (t→f системой, reason thread not found).
- Loki: `{service="bot_worker"} |~ "tenant_log_sent|tenant_log_test_send_failed|tenant_log_channel_disabled|tenant_log_retry_after_wait|tenant_log_skipped_disabled"`;
  `tenant_log_sent` 22 = purchase 3 / stock_upload 1 / settings_change 18; RabbitMQ `tenant.logs` — DLQ 0, outbox 0.
- `SELECT count(*) FROM outbox_messages WHERE queue='tenant.logs';` → 0.
- [x] Сверено (18.12; повторный ввод того же chat_id — П8)

#### V9. Наблюдаемость (§14)
- Loki ruler: `curl -s http://127.0.0.1:3100/loki/api/v1/rules` (через Caddy/порт obs-стека) — 5 групп / 10 правил (после финальной волны — 11: `OrderRedeliveryPermanentFilesFailed`).
- Prometheus: `/api/v1/rules` — 6 групп / 25 правил; `ALERTS` — 1 firing (low disk `/` 8.6 % free → telegram).
- Alertmanager 0.28.1 **не имеет** `/api/v2/rules` (404) — для правил использовать Loki/Prometheus; `/api/v2/alerts` — 1.
- `make i18n-check` rc 0 (997/997).
- [x] Сверено (18.12)

## Повтор после финальной волны (чекбоксы пустые до пересборки стенда)

Код финальной волны F6–F28 слит в `feature/milestone-3` (`69c8c6f`), стенд приёма работал на образах
`cd90c90`/`366131e`/`411e053`. Шаги ниже проверяются оператором после `make build` → пересборка стенда
→ generate 1 regtest block; сверки — те же V1–V9 с новыми ожиданиями.

| № | Что повторить в Telegram | Ожидаемый результат после волны |
|---|---|---|
| П1 | §4 E.1: окно загрузки → альбом «3 фото»; затем «2 фото + видео». F.3 — пересчёт «Доступно». E.4-доп: «Настройки магазина» при ждущей «🕓» | каждая группа → ОДНА единица с N файлами; части удаляются по приходе; окно «Единицы» через ≤1 с (макс 5 с); `catalog_album_flush parts=3`; «Ожидает одобрения: 1» (после одобрения строка скрыта) |
| П2 | §6 B.2: `abc`/`-5` → следующий текст; `1` (dust) → текст; «Пополнить баланс» из карточки с фото; «Назад» из окна шлюза; «Пополнить баланс» в «Профиле»; недоплата → «Проверить оплату» | «Создаю инвойс…»; «Сумма ниже минимальной для этого способа оплаты. Укажите сумму больше или выберите другой способ пополнения.»; «Нажмите «Ввести сумму» ещё раз» (~60 с); media-карточка заменяется окном шлюза; «Назад» → карточка (из Профиля → Профиль); кнопка под балансом; «Оплата неполная — обратитесь в поддержку.» |
| П3 | §11 O.1–O.3: «Операции» в главном меню; Allowlist `USDT TRC20 …`/`XLM Stellar …`; клик по адресу; Withdraw; §12 G.1 «Платформенные ключи Telegram» в «Настройки»; карточка магазина «💳 Платежные системы» | раздел только у суперадмина; алиасы нормализуются в `TRX`/`XLM`, неверная пара/формат → alert в окне; карточка адреса («Удалить»/«Назад»); «Монета вывода» — полные имена монет с адресами; окно выбора провайдера → параметры, «Назад» — список |
| П4 | §3 D.8: `abc` в «Порядок»; §16 D.16: confirm «Деактивировать магазин?», корни («Внешние группы», Binance, ADJUSTMENT) | reply-сообщение на ввод + notice; верный ввод — без сообщений; [Да][Нет][В меню] («Нет» → карточку); корни — [Назад] |
| П5 | §5 F.6 «Каталог» → «В меню»; §7 P.3 «Подтвердить» | главное меню (клик-лог `profile:back`); ответ на кнопку до выдачи медиа (без «крутящегося» ожидания) |
| П6 | §8 M.3/M.5: рассылка с 3 кнопками → категория/подкатегория/товар → «Назад»; M.4: удалить кнопку-шаблон после черновика, запустить | входы НОВЫМ сообщением (клик-лог `sf:mc:`/`sf:ms:`/`sf:mp:`), рассылка остаётся; «Назад» (`sf:mb`) убирает экран; warning `mailing_buttons_dropped`, в ЛС и карточке «Пропущено удалённых кнопок: 1.» |
| П7 | §18 D.10: повторно ввести тот же chat_id; «Убрать топик» / `-`; окно потока и промпт (F25, F31-A) | топик сохраняется (аудит без изменений); «Убрать топик»/`-` → сброс; окно потока — структурированный блок подсказки (3 пункта + строка про сервис-бота, без `<quote>`); промпт chat_id без изменений (4 строки, `<b>`/`<code>`) |
| П8 | P.9→M.6 повтор: спрятать объект → купить → вернуть объект до первого слота | `order_redelivery_file_transient`, attempts +1, клиенту текст НЕ шлётся (без «Ваш заказ доставлен.» без медиа); после restore — медиа + «Ваш заказ доставлен.» следующим слотом; permanent + 0 отправок — заказ не помечен, текст не шлётся, `order_redelivery_permanent_files_failed` (sent=0); частичный permanent → `delivered_at` + «Часть товаров не удалось доставить — обратитесь в поддержку.» |
| П9 | §14 D.5: Loki ruler | 11 правил, включая `OrderRedeliveryPermanentFilesFailed`; события `topup_provider_rejected`/`topup_inflight_busy` в Loki |

- [ ] П1 — [ ] П9: не выполнено (стенд не пересобран на `69c8c6f`)

## Журнал результатов

| Дата (MSK) | Блок | Результат |
|---|---|---|
| 2026-12-16 | A.1–A.5, A.3a, B.1–B.10 (каптча), C.1 (валюта), D.1–D.10 (D.8 → замечание F6), D.9/W4 (пустой `LOG_BOT_TOKEN`, 15:57 по часам хоста) | ✅ оператор; BF1+BF2 закоммичены `cd90c90` и запушены (origin+gitflic), стенд пересобран |
| 2026-12-17 11:08–14:28 | W1: A.3-доп/D.7-доп; E.1 альбомы ❌ (F7/F8, 11:22), решение 11:30 — обход одиночными медиа; E.1 ✅ 11:40 (4 единицы «Товар 1»); E.3/E.4 ✅ 13:02–13:12 (F10 не подтверждён, F11); E.4-доп/E.5/A.5/F.1–F.4 ✅ 13:25 (F12); F.5/F.6/D.11 ✅ 14:28 | ✅ W1 закрыт (кроме альбомов — П1) |
| 2026-12-17 15:42–15:59 | W2-1: P.0, A.1–A.4 (ADJUSTMENT +1000/+50), P.1–P.3 (3 покупки, −200/−100/−100 → 650), P.4 (reconfirm 120), P.6 (unlimited ×2), P.8 (`is_buy_enabled` off), P.5 (−25 → 5.00 → «Недостаточно средств») | ✅ 6 заказов PAID/delivered, леджер = баланс; F13 (спиннер «Подтвердить» — автотесты) |
| 2026-12-17 16:45–18:40 | B.1 ✅; B.2 `1` → тишина = **F15** (`begin()`+commit); решение 17:00 — мини-волна; M.1–M.5 сверены 17:25 (F19); патч F15/F16 17:55; Review x2 → fix-волна 18:35 → мини-fix 18:40 (unit 2627, integration 924) | ✅ F15/F16 готовы к коммиту; N.1/N.2/O.1/O.2/G.1 ✅ 18:50, O.3 — тупик (F20), решение 18:55 — вариант A |
| 2026-12-18 12:30–13:10 | F15/F16 закоммичены `366131e`, образ 0.1.2.217, стенд поднят 12:38 (11 контейнеров healthy); B.2 `100` → «Не удалось создать инвойс» — **regtest IBD** (tip 47 ч, `CoreSynching`, 400 «Full node not available»); блок 195 сгенерирован 13:08:48 (10:08:48Z), nbxplorer Ready 13:08:56, Greenfield 200 | ✅ стенд, причина — не код; решение 15:00 — «generate 1 block» в процедуре подъёма (A), F21/F23 — финальная волна |
| 2026-12-18 13:40–14:42 | B.2 ✅ (инвойс 100 RUB, fee 1 % → 101.00); B.3 ❌ **F22** (ceil сатов: paid 101.07 ≠ 101.00 → `topup_paid_partial`); мини-волна F22 14:05 → коммит `411e053` 14:42 (Review x2 + fix-волна TP B-1…B-8, B-2: `topup_overpaid_large` > 1 % / > 1.00), стенд пересобран 0.1.2.218 | ✅ `a07ae53f` авто-зачёт поллером 14:40:12 (PAID, DEPOSIT 100.00, баланс 105.00) |
| 2026-12-18 15:17–15:40 | B.4 ✅ (3 клика, дублей нет), B.3-уведомление ✅, C.1 ✅ 15:13, C.2 ✅ 15:14; B.5/C.4 ✅ 15:17–15:21 (лок TTL 900 с, «Пополнение уже обрабатывается…»); B.5-повтор `d2ccd934` 500 PENDING, C.3 инвойс `919932` ✅; **F24** (media-карточка → «Пополнить баланс» не открывает окно) | ✅ решения 16:00: F24+F18/B2 — финальная волна; C.3 — попробовать Deposit/JET |
| 2026-12-18 15:50 | W4 агентская волна: D.1/D.3/D.4/D.22 — автотесты; D.5 ✅ (Loki 5/10, Prometheus 6/25, AM `/api/v2/rules` — 404); D.7/D.8 ✅; D.24 ✅ (i18n-check rc 0) | ✅ стенд готов к W4 |
| 2026-12-18 16:14 | C.3 ✅: `e148b6e3` cryptobot **PAID 16:12:04** поллером — TRX 21.474314 (rate 23.2836 → 500.00 RUB), `expiration_date = created + 2700 с` (оплата за 2 мин 58 с), DEPOSIT 500.00, баланс 605.00, лог-поток clients «💰 Пополнение баланса» | ✅ §6 (B.1–B.5, B.8) и §9 (C.1–C.4) закрыты; монеты — @CryptoTestnetBot → Wallet → Deposit |
| 2026-12-18 16:40–17:20 | W4-1 ✅ (тест-отправки ×3, `tenant_log_test_send_failed` ×1 на t999999); **F26** — повторный ввод того же chat_id сбросил топик clients 5→NULL (решение 16:45 — A); F25 — оформление окна; B.8 ✅ 16:48 («Инвойс истёк. Создайте новый.»); P.9 подготовлен 16:50 (MinIO `0.jpg.p9-bak`); W4-2/W4-3 ✅ 17:20 (D.13: 6/2/1 → 9; D.16: 13 экранов, `wiz_menu` ×8(+3); **F27** confirm [Да][Назад]) | ✅ D.17 а–г ✅; F27 → A (17:35) |
| 2026-12-18 17:35–18:05 | D.18 ✅ (17:33, «Покупка #7», «#8»); P.9 ✅ / M.6 ❌ тайминг → **F28** (restore 14:48:00Z позже тика 14:45:05Z → permanent-ветка, «Ваш заказ доставлен.» без медиа); W4-4/W4-5 ✅ 17:58 (`tenant_log_sent` 22, лимит 15/60 с, D.20 16/16, D.21 авто-выключение ops); решение 18:05 — сброс `delivered_at` заказа `bcd0c0c5` → M.6 ✅ 18:05 (тик 15:05:00Z, delivered 15:05:07Z, attempts=1) | ✅ прогон приёмки завершён 18:10; F28 → A+B+C |
| 2026-12-18 18:25–20:10 | План-пакет финальной волны (R1–R39), волна 1 в worktree: task-06 (8179edd+050fa06), task-03 (+must-fix), task-04 (9fdca05…7520703), task-01 (9f95026…a8f05c2), task-02 (e8be35a…2590f7b), task-05 (31e34cd+efebc57); решения Q5 (попытка сжигается при ObjectNotFound), F6/BF3 → (a) reply, task-04 — `AlbumPartMiddleware`, Stellar `S…` — отказ | ✅ слито в `feature/milestone-3` → `69c8c6f` (unit 2746 / integration 974 / i18n 997/997) |

### Найденные дефекты и их закрытие

| Замечание | Что найдено | Закрытие |
|---|---|---|
| F1–F5 | нет UI валюты; текст в окне загрузки молча; `sort_order` не редактируется; сброс описания «-»; отказы кнопок «Лог-каналов» незаметны | BF1+BF2, коммит `cd90c90` (73 файла), запушен |
| F6 | отказ на текстовый ввод — только notice (D.8) | финальная волна task-01 `facd4c4`+`03f1a98`: reply + notice (модальный alert в Bot API только для callback) |
| F7+F8 (Error) | альбомы не создают единицу молча (`_flush_album` после `close_manager`), режутся до 1 части | task-04: `AlbumPartMiddleware` буферизует все части, `create_task` с manager = 0 |
| F9/F11 | тихий отказ медиа; «🕓» без подсказки | task-01 R6 (лог причины), task-04 F11 («Ожидает одобрения: N») |
| F10 | «мёртвые кнопки» карточки | не подтверждён (клики — штатная навигация); runbook-правило: работать в нижнем сообщении |
| F12/F13/F14/F17/F18 | нет «В меню» из корня каталога; спиннер «Подтвердить»; тишина после снятого маркера; нет ответа на время HTTP/dust; нет «Пополнить баланс» в «Профиле» | task-03 `ef5f854`+`401d35a`+`2dc438b` |
| F15/F16 (Error) | `session_factory.begin()` + внутренние `commit()` → `InvalidRequestError`, тишина покупателю | `366131e` (handler без `begin()`, лог с текстом/стеком), Review x2 + fix-волна |
| F19 | контент рассылки «поглощается» кликом; тексты «доступно позже»; молчаливое исчезновение кнопок | task-05: `sf:mc:/sf:ms:/sf:mp:`, `sf:mb`, `mailing_buttons_dropped` |
| F20 | Allowlist: отказы не видны, `TRC20`/`Stellar` ≠ `TRX`/`XLM`, IA меню | task-02 `e8be35a`+fix-волны: «Операции», «Платежные системы», алиасы, карточка адреса |
| regtest IBD | после рестарта/>24 ч простоя BTCPay 400 «Full node not available» | процедура подъёма: generate 1 block; [btcpay-topup.md](../ops/btcpay-topup.md#test-stand-regtest) |
| F22 (Error) | ceil сатов → `paid_amount` > expected → зачисление заблокировано (D5A буквально) | `411e053`: блок только недоплаты, переплата → ровно `amount`, `topup_overpaid_large` |
| F21/F23 | отказ провайдера без лога; «Ожидает оплаты…» при недоплате | task-06 `ProviderRejectedError(status_code, code)`, `dust_threshold`/`node_unavailable`; task-03 «Оплата неполная — обратитесь в поддержку.» |
| F24/B2 | «Пополнить баланс» из media-карточки — `edit_text` на media; «Назад» шлюза → Профиль | task-03: `_render`, контекстный `sf:topup:p:<hex>` |
| CryptoBot testnet | «Нет монет», faucet не описан | @CryptoTestnetBot → Wallet → Deposit (TRX); C.3 ✅ 16:12:04 |
| F25/F26/F27 | оформление окон лог-каналов; повторный ввод chat_id сбрасывал топик; confirm [Да][Назад], «Закрыть» у корней | task-01: sentinel `UNSET`, `confirm_nav_row` «Нет», корни «Назад» |
| F28 / M.6 | permanent-ветка: «Ваш заказ доставлен.» без медиа; restore позже слота | task-06: ObjectNotFound → transient, A+B+C, Loki `OrderRedeliveryPermanentFilesFailed`; M.6 до-доставлен сбросом `delivered_at` 18:05 |

**Итог (2026-12-18):** прогон приёмки III завершён — §1–§11, §14–§18 ✅ (частично по автотестам:
B.6/B.7, P.3, M.7, C.5, N.3/N.4, D.1/D.3/D.4/D.6/D.14/D.22), §12 Telethon и живой Binance приняты по
автотестам (решение владельца 17.12); замечания F1–F28 закрыты коммитами `cd90c90`, `366131e`,
`411e053` и финальной волной `69c8c6f`. Шаги П1–П9 повторяются после пересборки стенда на `69c8c6f`.
