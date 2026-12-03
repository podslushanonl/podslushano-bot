# Telegram portal: connected interface v2

Open: `https://t.me/podslushano_nl_bot?start=portal`, then **Открыть приложение**; or use the private bot menu **Открыть приложение**. `/app` also opens the launch button. Web view: `https://worker-production-ad76.up.railway.app/tg/`.

The existing bot and PostgreSQL host an independent buildless Telegram Mini App. Existing native app, WordPress, Mollie, subscriptions and publishing credentials remain compatible. The new portal does not send invitations, broadcasts or unsolicited match notifications.

## Delivered behavior

- Five sections: Главная, Город, Люди, Чаты, Моё. Catalog subnavigation unifies events, places and specialists; messages have a dedicated inbox.
- A first-run city choice explains how to use the app. Guest browsing has an explicit Telegram launch banner. The bot exposes launch in its persistent keyboard, first menu-card row, welcome text, command list and /app; /app also interrupts an unfinished bot flow.
- Event → publish a plan with Netherlands date/time, meeting point and capacity → another user requests a place → host accepts → a consented company chat opens with a link back to the plan. Plans and pending requests are shown in Моё; unread messages are marked in Чаты.
- A three-step profile wizard resumes the interrupted task after age consent and profile creation. Back navigation preserves the prior event, plan or conversation.
- Existing automatic event and specialist catalogs, editorial event/job content through a bounded cached server proxy.
- Places from the repository's Wikidata catalog. Only images with checked Commons attribution appear; `photos.json` includes creator, license and original file page. Image framing is presentation only.
- Telegram HMAC initData verification, maximum age one hour, duplicate-field rejection, constant-time hash comparison, opaque revocable seven-day sessions. Bot token is never returned to a client or persisted in assets. No email or phone number is requested.
- Account and optional discoverable profile are separate. Profiles include an optional server-reencoded JPEG photo with metadata removed, alias, self-declared adult age, interests, goal, gender/preference, age range and pause control. All discovery filters apply reciprocally.
- Real likes and mutual matches. An empty discovery pool remains empty; no artificial people or generated replies.
- A separate anonymous text queue by topic. Both participants confirm before sending. Anonymous API output has no peer account ID, Telegram ID, name, profile, contact or photo. Only message ownership booleans are returned.
- One active anonymous conversation per account, database-wide transaction locking in PostgreSQL, queue expiry after 90 seconds without heartbeat, five-minute expiry of unaccepted pairings. Requests use opaque conversation/profile IDs and verify account ownership on every read/write.
- Idempotent message sends, closing, directional blocking that excludes both directions in matching, reports with the last 20 messages, a moderator panel for configured ADMIN_IDS, seven-day ban control in the panel and 0–3650 day bans in the API.
- Server-side bookmarks, profile deletion, account deletion and ban-preserving keyed digests to prevent deletion from bypassing moderation.

## Scope of this first release

Company mode uses real event-linked plans and host-approved applications. It opens separate one-to-one planning conversations; it is not a shared group-chat implementation. Romantic discovery continues to use reciprocal profile preferences and likes. Country guides, housing and offers currently provide useful external resources; marketplace links to the project's existing app. There is no new paid subscription, checkout, group-chat implementation or identity-document verification. Adult access is explicit self-declaration and must not be presented as verified age.

The Telegram menu is configured at startup after the web server initializes successfully. `GET /api/tg/status` checks the new tables and exposes `menu_ready` after Telegram acknowledges the button. Enabling a Main Mini App profile shortcut through BotFather is a separate optional setting, not required for the verified menu and `/start portal` launch.

## Isolation and retention

New tables use the `tgportal_` prefix and a separate SQLAlchemy metadata collection. Startup only creates those tables; it performs no alteration or destructive migration of existing tables. The server process uses the existing session factory and database engine.

A PostgreSQL transaction advisory lock serializes mutations across processes. SQLite additionally uses a process lock for isolated tests. Reads and writes require a revocable portal session; moderator actions additionally require configured Telegram admin identity. Cookie sessions are HttpOnly, SameSite=Lax and Secure behind HTTPS. Client requests use the same origin. Static responses set CSP, no-sniff and referrer controls; private API responses use no-store.

Retention runs once a minute: expired queue entries and sessions are removed; closed anonymous chat messages older than 24 hours are removed; all messages and moderation evidence expire after 30 days. Report evidence has its own retention because it may need review after a chat closes. Closed conversation metadata remains without message text. Deleting an account removes its profile, saved items, sessions and messages in its conversations, closes them and removes its original Telegram identity from its account record. Existing report evidence remains for its documented maximum retention. Active ban digests remain until the restriction expires.

No end-to-end encryption or untraceability to the service operator is claimed. Users see these boundaries before anonymous chat and in **Правила и данные**.

## Checks

`python -m unittest discover -s tests -p test_tg_portal.py -q`

The suite uses signed test initData, a local database and test HTTP requests. It checks forged/stale/future/duplicate auth fields; profile boundaries and preference filtering; reciprocal likes; foreign conversation access; consent before messages; private anonymous DTOs; concurrent matchmaking; stale/cancelled queues; retry idempotency; blocking/rematching; real report review and bans; photo reencoding/auth; account deletion and session invalidation; bookmark ownership; static routes and acknowledged menu configuration. No test profile or message is created in production.

`node --check static/tg-portal/app.js` checks client syntax. An additional local DOM run covers navigation, guest login boundaries, age confirmation transitions, forms, genuine empty discovery and safe rendering of untrusted event titles/keys. Native Telegram/iPhone rendering still requires a client-device check after deployment.

## Primary references checked 3 December 2026

- https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
- https://core.telegram.org/bots/api#setchatmenubutton
- https://core.telegram.org/bots/widgets

This implementation is a Mini App. Production widgets presently work only in private bot chats and do not replace the portal or text-message interface.

## Visual direction and rollout checks, v2

The owner explicitly rejected orange. All Mini App surfaces, states and the logo now use a cool ink/cobalt direction; no orange token is permitted. Headers and text use Onest. A light and dark theme follow Telegram. The old orange-based shared brand tokens do not override this Mini App direction. See the scoped note in `brand/README.md`.

`?preview=phone` constrains the app to a 390 px container for browser visual QA. Container queries use the same layout rules as the normal narrow viewport. This is not a claim of native iOS verification.

New additive tables: `tgportal_meetups`, `tgportal_meetup_requests`, `tgportal_chat_contexts`, `tgportal_reads`. No column on an existing v1 table is changed. Event details are resolved server-side for plan creation; user-supplied titles/URLs cannot override source metadata. Time is explicitly Europe/Amsterdam and must lie within the event's dates and in the future. Capacity includes the host and is checked transactionally. Guest plan previews expose only the host's chosen alias, profile slug and photo-present flag; applicant lists are visible only to the host. Blocking releases a company place; leaving closes the planning conversation. Closing recruitment keeps existing accepted conversations usable. Profile/account deletion closes plans and relevant conversations.

A company chat contains only identities from opted-in profiles and a plan context. Anonymous chat never receives that context or a peer identity. Reading messages updates only that participant's read receipt after conversation ownership validation.


## Исправления 3 декабря: актуальные данные и обнаруженные пробелы

- Исходный олень вместо отвергнутой мельницы; цельная надпись без зазора перед `.nl`.
- Полный снимок PDOK/Kadaster от 2026-12-03: 2503 woonplaatsen, включая деревни
  и одноимённые места с разными ID/провинциями. `search-data.json` содержит
  существующие синонимы категорий из `utils.geo`, русские названия и бытовые
  альтернативы вроде Den Bosch / 's-Hertogenbosch и Den Haag / 's-Gravenhage.
- КонтактGuide ищет по названию, описанию, категории и синонимам. Сначала свой
  город, онлайн, известная удалённость, свой регион и остальные города.
  Расстояние по прямой, не время поездки. Рейтинги берутся только из живого API;
  продвижение отмечается отдельно и не выдаётся за проверку качества.
- `GET /api/tg/catalog` объединяет редакционную афишу сайта, утверждённые
  мероприятия из `content/tg-editorial.json` и локализованные автоматические
  события. Поля дат, цен, географии и ссылок сохраняются из источника. Фоновый
  перевод через уже настроенный клиент ограничен 24 событиями за цикл;
  неизменённые переводы кешируются на том же диске, что автоматическая афиша.
  До готового русского описания иностранная карточка не показывается.
- Киновечер и девичник 12 декабря: программы/цены взяты из плана команды
  от 1 декабря; частный адрес девичника не публикуется. Число мест — размер
  формата, не обещание остатка. Наличие и оплата подтверждаются командой.
- Заявка на мероприятие: явное согласие передаёт имя, комментарий и Telegram ID
  только организаторам. Запись сохраняется идемпотентно до уведомления, есть
  резервный список заявок администратора. Сбой уведомления не теряет заявку.
  Статус pending никогда не называется оплаченным билетом. Нужен Telegram-вход,
  анкета знакомств не нужна. Данные очищаются через 30 дней или при удалении
  аккаунта; обычный пользователь видит только свои заявки.
- Разделы новостей, справочника, вакансий и станций/отправлений NS повторно
  используют действующие источники основного приложения. Статьи читаются внутри
  Mini App как безопасный текст, оригинал доступен отдельно.
- Плашки на обложках вынесены из текстовых областей, у нижней навигации есть
  зарезервированное место и учёт Telegram safe areas. Проверяется также тёмная тема.

Регрессии: `python -m unittest discover -s tests -p 'test_tg_*.py' -q`.
DOM-проверки: `node tests/tg_portal_dom.cjs` с пакетом `linkedom` в NODE_PATH.
