# Travelpayouts — этап 1 (автоматические уведомления)

Изолированная интеграция Links API. Источник цен не изменяется. По умолчанию выключена.
Перед включением проверить условия программы для Telegram-бота и актуальную маркировку в кабинете.
Копировать полный текст рекламодателя из Tools → Links, включая слово «Реклама». Не придумывать сведения.
Токен хранить только в защищённом серверном .env, не в GitHub.
PARTNER_PROJECT_ID и PARTNER_MARKER брать из кабинета; отдельный sub_id flyping_alert.
При сбое API или отсутствии erid — обычная ссылка без партнёрского marker, уведомление не блокируется.
Кеш в памяти 15 минут; после ошибок пауза 30 секунд. Проверять актуальность маркировки и erid.
Текущий этап охватывает только автоматические уведомления PriceChecker; ручные проверки и Mini App не подключены.
Перед production: pytest, smoke test с реальными датами, составом пассажиров, гибкими датами, проверить переходы и учёт в кабинете.
Проверить формат существующих query-based ссылок через Links API: ранее вручную проверен только path-based URL с одним взрослым.
Выплаты и фактические комиссии ещё не подтверждены.


## Stage 2: extended placements

PARTNER_LINKS_EXPANDED_ENABLED is false by default. It requires the existing
PARTNER_LINKS_ENABLED setting and all existing advertising credentials. The
automatic alert channel remains enabled by its existing configuration.

SubIDs: flyping_alert (alerts), flyping_manual (manual refresh), flyping_bot
(bot watch cards), flyping_created (new-watch confirmation), flyping_miniapp
(Mini App watch list), flyping_search (Mini App quote results).

Before enabling: run safe tests, verify generated query-based Aviasales URLs
with real future dates, return date and passenger counts (including children).
Confirm the Telegram project covers the Mini App and the advertiser data is
current. Verify each placement renders the disclosure, redirects correctly and
is attributed under its SubID. New bookings and commissions remain unverified
until observed. On failure disable PARTNER_LINKS_EXPANDED_ENABLED and restart
only FlyPing Backend; automatic alerts retain their existing configuration.


The bot and API share the checker link resolver in the normal process.
The resolver batches up to ten links per request, caches successful links for
15 minutes, spaces requests and returns direct URLs on failure or deadline.
The Mini App API keeps the legacy tickets_url field direct for old frontend
versions; new clients use partner_tickets_url only with tickets_ad_disclosure.
Marked URLs are not stored in the quote price cache. The watch list releases
its database session before calling the external link service.
