"""Маленький веб-сервер рядом с ботом — принимает webhook оплаты от Mollie.

Mollie после оплаты дёргает POST /mollie-webhook с полем id=<payment_id>.
Мы проверяем платёж и публикуем/продлеваем размещение. Также есть health-check
на GET / (нужен Railway).
"""
import html as html_lib
import json
import logging
import re
from pathlib import Path
from datetime import datetime

from aiohttp import web
from sqlalchemy import or_, select

import config
from database.db import get_session
from database.models import AdLead, Listing, Specialist, Submission
from handlers.selfadd import on_payment_paid
from utils.contact_links import parse_contact_links
from utils.geo import CATEGORIES, specialist_matches_category
from utils.reviews import rating_badge, ratings_for, specialist_key
from utils.payments import get_payment
from utils import allo_web, allo_v2

log = logging.getLogger(__name__)


async def _health(request: web.Request) -> web.Response:
    return web.Response(text="ok")


_PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#eef2f8;
  margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center}}
 .card{{background:#fff;max-width:440px;margin:20px;padding:32px 28px;border-radius:18px;
  box-shadow:0 12px 34px rgba(0,0,0,.08);text-align:center}}
 img.logo{{max-width:180px;height:auto;margin-bottom:14px}}
 .ico{{font-size:54px;line-height:1}}
 h1{{font-size:22px;margin:12px 0 6px;color:#111}}
 p{{color:#555;line-height:1.55;margin:6px 0}}
 a.btn{{display:inline-block;margin-top:22px;background:#2aabee;color:#fff;text-decoration:none;
  padding:13px 24px;border-radius:12px;font-weight:600}}
</style></head>
<body><div class="card">
 {logo}
 <div class="ico">{ico}</div>
 <h1>{title}</h1>
 {body}
 <a class="btn" href="{bot}">Вернуться в Telegram</a>
</div></body></html>"""


def _render(title: str, ico: str, body_html: str) -> str:
    logo = f'<img class="logo" src="{config.LOGO_URL}" alt="logo">' if config.LOGO_URL else ""
    return _PAGE.format(title=title, ico=ico, body=body_html, logo=logo, bot=config.BOT_URL)


_DOC_PAGE = """<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#eef2f8;margin:0;padding:24px}}
 .wrap{{max-width:720px;margin:0 auto;background:#fff;padding:28px 30px;border-radius:16px;
  box-shadow:0 8px 24px rgba(0,0,0,.06)}}
 img.logo{{max-width:150px;margin-bottom:10px}}
 h1{{font-size:24px;margin:8px 0 4px}} h2{{font-size:18px;margin:22px 0 6px}}
 p,li{{color:#333;line-height:1.6}} .upd{{color:#888;font-size:13px;margin-bottom:10px}} a{{color:#2aabee}}
 .lang{{font-size:14px;margin:0 0 6px}}
</style></head><body><div class="wrap">{logo}{switch}{body}{company}</div></body></html>"""


def _company_block(lang: str) -> str:
    label = "Bedrijfsgegevens" if lang == "nl" else "Реквизиты"
    return (
        f"<h2>{label}</h2><p>{config.COMPANY_NAME}<br>{config.COMPANY_ADDRESS}<br>"
        f"KVK: {config.COMPANY_KVK} &middot; BTW: {config.COMPANY_BTW}<br>"
        f'<a href="mailto:{config.COMPANY_EMAIL}">{config.COMPANY_EMAIL}</a></p>'
    )


def _switch(page: str, lang: str) -> str:
    ru = "<b>Русский</b>" if lang == "ru" else f'<a href="/{page}?lang=ru">Русский</a>'
    nl = "<b>Nederlands</b>" if lang == "nl" else f'<a href="/{page}?lang=nl">Nederlands</a>'
    return f'<p class="lang">{ru} &nbsp;|&nbsp; {nl}</p>'

_PRIVACY_RU = """
<h1>Политика конфиденциальности</h1>
<p class="upd">Обновлено: 13.09.2026</p>
<p>Эта политика объясняет, как сервис podslushano.nl
(Telegram-бот @podslushano_nl_bot) обрабатывает персональные данные.
Ответственный за обработку (verwerkingsverantwoordelijke) — компания,
указанная в реквизитах внизу страницы.</p>

<h2>Какие данные мы обрабатываем</h2>
<ul>
 <li>данные Telegram: ваш ID, имя и имя пользователя;</li>
 <li>настройки добровольных подборок и уведомлений: выбранный город, радиус,
  темы, частота и включённые виды уведомлений;</li>
 <li>содержимое, которое вы присылаете: истории, вопросы, видео, заявки на
  рекламу и размещение, а также указанные вами контакты;</li>
 <li>объявления на доске: заголовок, описание, фото, цена, город, контакт;</li>
 <li>карточки специалистов/бизнеса: данные специалиста, контакты, e-mail для
  счёта и статус оплаты;</li>
 <li>отзывы и оценки, которые вы оставляете;</li>
 <li>данные об оплате: статус и идентификатор платежа. Платежи проходят через
  Mollie; данные банковских карт мы не получаем и не храним;</li>
 <li>технические и аналитические события (например, факт поиска или заявки),
  а также журнал доставки уведомлений без содержимого ваших сообщений.</li>
</ul>

<h2>Цели и правовые основания (GDPR/AVG)</h2>
<ul>
 <li>показ специалистов, объявлений и афиши — исполнение договора (ст. 6(1)(b));</li>
 <li>модерация, безопасность и связь с вами — законный интерес (ст. 6(1)(f));</li>
 <li>обработка оплаты и выставление счёта — исполнение договора и юридическая
  обязанность по налоговому учёту (ст. 6(1)(b), 6(1)(c));</li>
 <li>ответы ИИ-ассистента — законный интерес/ваше согласие (ст. 6(1)(a),(f));</li>
 <li>подготовка и публикация присланных видео с указанным авторством — ваше
  явное согласие, которое можно отозвать до публикации;</li>
 <li>анонсы и рассылки — ваше согласие, его можно отозвать в любой момент;</li>
 <li>аналитика для улучшения сервиса — законный интерес.</li>
</ul>

<h2>Кому мы передаём данные (процессоры)</h2>
<p>Только тем, кто нужен для работы сервиса, по договорам обработки:</p>
<ul>
 <li>Telegram — мессенджер, через который работает бот;</li>
 <li>Mollie — обработка платежей;</li>
 <li>Anthropic — ИИ-ассистент (обработка ваших вопросов для ответа);</li>
 <li>Resend и/или Google (Gmail) — отправка счетов на e-mail;</li>
 <li>Railway — хостинг (серверы в ЕС);</li>
 <li>Meta (Instagram) — публикация видео, которые вы добровольно отправили
  и разрешили опубликовать;</li>
 <li>Google (Places) — фотографии мест для постов; ваши персональные данные
  при этом не передаются.</li>
</ul>
<p>Мы не продаём ваши данные и не используем их для рекламы третьих лиц.</p>

<h2>Передача за пределы ЕЭЗ</h2>
<p>Часть сервисов (например, Anthropic) находится в США. Передача защищена
стандартными договорными условиями ЕС (SCC) и дополнительными мерами.</p>

<h2>Сроки хранения</h2>
<ul>
 <li>заявки и переписка для модерации — до 12 месяцев;</li>
 <li>активные карточки и объявления — пока они размещены, затем разумный срок;</li>
 <li>счета и данные о платежах — 7 лет (налоговое требование Нидерландов);</li>
 <li>отзывы — пока актуальны или до вашего запроса об удалении;</li>
 <li>аналитика — в обезличенном виде.</li>
</ul>

<h2>Ваши права</h2>
<p>Вы вправе: получить доступ к своим данным, исправить их, удалить, ограничить
обработку, на переносимость, возразить против обработки и отозвать согласие.
Чтобы воспользоваться — напишите боту или нам на почту (реквизиты внизу).</p>
<p>Вы также можете подать жалобу в надзорный орган — Autoriteit Persoonsgegevens
(<a href="https://autoriteitpersoonsgegevens.nl">autoriteitpersoonsgegevens.nl</a>).</p>

<h2>Автоматические решения</h2>
<p>Мы не принимаем юридически значимых решений автоматически и не занимаемся
профилированием.</p>

<h2>Дети</h2>
<p>Сервис не предназначен для лиц младше 16 лет. Если вам меньше 16, пользуйтесь
сервисом только с согласия родителя или опекуна.</p>

<h2>ИИ-ассистент</h2>
<p>Свободные вопросы и присланные фото документов обрабатываются ИИ-сервисом
(Anthropic) только для формирования ответа и <b>не сохраняются</b> нами. Не
присылайте чувствительные или чужие персональные данные без согласия. Ответы
носят справочный характер и не являются юридической консультацией.</p>

<h2>Cookies и безопасность</h2>
<p>На наших страницах нет рекламных или трекинговых cookies. Мы принимаем
разумные технические и организационные меры для защиты данных.</p>

<h2>Изменения</h2>
<p>Мы можем обновлять эту политику; актуальная дата указана сверху.</p>
"""

_PRIVACY_NL = """
<h1>Privacyverklaring</h1>
<p class="upd">Laatst bijgewerkt: 13-09-2026</p>
<p>Deze verklaring legt uit hoe de dienst «Podslushano in Nederland»
(Telegram-bot @podslushano_nl_bot) persoonsgegevens verwerkt. De
verwerkingsverantwoordelijke is het bedrijf vermeld in de bedrijfsgegevens
onderaan deze pagina.</p>

<h2>Welke gegevens we verwerken</h2>
<ul>
 <li>Telegram-gegevens: je ID, naam en gebruikersnaam;</li>
 <li>instellingen voor vrijwillige overzichten en meldingen: gekozen stad,
  afstand, onderwerpen, frequentie en ingeschakelde meldingstypen;</li>
 <li>inhoud die je instuurt: verhalen, vragen, video's, advertentie- en
  vermeldingsaanvragen en de door jou opgegeven contactgegevens;</li>
 <li>advertenties op het prikbord: titel, omschrijving, foto, prijs, plaats, contact;</li>
 <li>vermeldingen van specialisten/bedrijven: gegevens, contact, factuur-e-mail
  en betaalstatus;</li>
 <li>beoordelingen en waarderingen die je achterlaat;</li>
 <li>betaalgegevens: status en betaal-ID. Betalingen lopen via Mollie; wij
  ontvangen of bewaren geen kaartgegevens;</li>
 <li>technische en analytische gebeurtenissen (zoals een zoekopdracht of
  aanvraag) en bezorglogboeken van meldingen zonder inhoud van je berichten.</li>
</ul>

<h2>Doelen en grondslagen (AVG/GDPR)</h2>
<ul>
 <li>tonen van specialisten, advertenties en agenda — uitvoering overeenkomst (art. 6(1)(b));</li>
 <li>moderatie, veiligheid en communicatie — gerechtvaardigd belang (art. 6(1)(f));</li>
 <li>betalingen en facturen — uitvoering overeenkomst en wettelijke (fiscale)
  verplichting (art. 6(1)(b), 6(1)(c));</li>
 <li>antwoorden van de AI-assistent — gerechtvaardigd belang/toestemming (art. 6(1)(a),(f));</li>
 <li>voorbereiding en publicatie van ingestuurde video's met naamsvermelding —
  je uitdrukkelijke toestemming, die je vóór publicatie kunt intrekken;</li>
 <li>aankondigingen en mailings — je toestemming, die je altijd kunt intrekken;</li>
 <li>analyse ter verbetering van de dienst — gerechtvaardigd belang.</li>
</ul>

<h2>Met wie we gegevens delen (verwerkers)</h2>
<p>Alleen waar nodig voor de dienst, op basis van verwerkersovereenkomsten:</p>
<ul>
 <li>Telegram — het berichtenplatform van de bot;</li>
 <li>Mollie — betalingsverwerking;</li>
 <li>Anthropic — AI-assistent (verwerkt je vragen om te antwoorden);</li>
 <li>Resend en/of Google (Gmail) — verzenden van facturen per e-mail;</li>
 <li>Railway — hosting (servers in de EU);</li>
 <li>Meta (Instagram) — publicatie van video's die je vrijwillig hebt ingestuurd
  en waarvoor je toestemming hebt gegeven;</li>
 <li>Google (Places) — foto's van locaties voor posts; je persoonsgegevens
  worden hierbij niet gedeeld.</li>
</ul>
<p>We verkopen je gegevens niet en gebruiken ze niet voor advertenties van derden.</p>

<h2>Doorgifte buiten de EER</h2>
<p>Sommige diensten (zoals Anthropic) bevinden zich in de VS. Doorgifte is
beschermd met EU-modelcontractbepalingen (SCC) en aanvullende maatregelen.</p>

<h2>Bewaartermijnen</h2>
<ul>
 <li>aanvragen en correspondentie voor moderatie — tot 12 maanden;</li>
 <li>actieve vermeldingen en advertenties — zolang ze geplaatst zijn, daarna een
  redelijke termijn;</li>
 <li>facturen en betaalgegevens — 7 jaar (Nederlandse fiscale bewaarplicht);</li>
 <li>beoordelingen — zolang relevant of tot je verzoek om verwijdering;</li>
 <li>analyse — in geanonimiseerde vorm.</li>
</ul>

<h2>Je rechten</h2>
<p>Je hebt recht op inzage, correctie, verwijdering, beperking van de verwerking,
dataportabiliteit, bezwaar en het intrekken van toestemming. Stuur hiervoor een
bericht in de bot of mail ons (gegevens onderaan).</p>
<p>Je kunt ook een klacht indienen bij de Autoriteit Persoonsgegevens
(<a href="https://autoriteitpersoonsgegevens.nl">autoriteitpersoonsgegevens.nl</a>).</p>

<h2>Geautomatiseerde besluiten</h2>
<p>We nemen geen besluiten met rechtsgevolg op puur geautomatiseerde wijze en doen
niet aan profilering.</p>

<h2>Kinderen</h2>
<p>De dienst is niet bedoeld voor personen jonger dan 16 jaar. Ben je jonger dan
16, gebruik de dienst dan alleen met toestemming van een ouder of voogd.</p>

<h2>AI-assistent</h2>
<p>Vrije vragen en ingestuurde foto's van documenten worden door een AI-dienst
(Anthropic) uitsluitend verwerkt om te antwoorden en worden door ons <b>niet
bewaard</b>. Deel geen gevoelige of andermans persoonsgegevens zonder toestemming.
Antwoorden zijn informatief en vormen geen juridisch advies.</p>

<h2>Cookies en beveiliging</h2>
<p>Onze pagina's gebruiken geen reclame- of trackingcookies. We nemen redelijke
technische en organisatorische maatregelen om gegevens te beschermen.</p>

<h2>Wijzigingen</h2>
<p>We kunnen deze verklaring bijwerken; de actuele datum staat bovenaan.</p>
"""

_TERMS_RU = """
<h1>Условия использования</h1>
<p class="upd">Обновлено: 23.06.2026</p>
<p>Эти условия регулируют пользование сервисом podslushano.nl
(Telegram-бот @podslushano_nl_bot), который предоставляет компания, указанная в
реквизитах внизу страницы.</p>

<h2>Услуги</h2>
<p>Гайд специалистов, доска объявлений, афиша мероприятий, отзывы, ИИ-ассистент и
личный кабинет специалиста для управления карточкой и подпиской.</p>

<h2>Правила использования</h2>
<ul>
 <li>указывайте достоверные данные и только те контакты, на которые имеете право;</li>
 <li>запрещены незаконный, оскорбительный, мошеннический контент и спам;</li>
 <li>не публикуйте чужие персональные данные без согласия владельца.</li>
</ul>
<p>Мы вправе проверять, отклонять, скрывать или удалять контент и ограничивать
доступ при нарушении правил.</p>

<h2>Размещение специалистов и кабинет</h2>
<p>Размещение карточки платное; цена и срок (месяц, полгода или год) указаны в боте и
включают BTW. Каждая заявка проходит проверку до публикации. Размещение
действует выбранный период и прекращается без продления новой оплатой; перед
окончанием мы пришлём напоминание. В личном кабинете специалист управляет своей
карточкой и подпиской; <b>каждая правка карточки вступает в силу только после
одобрения модератором</b>.</p>

<h2>Доска и афиша</h2>
<p>Объявления и мероприятия проходят модерацию. Часть опций (например, «поднять»
объявление или размещение в афише) платная — условия показаны в боте.</p>

<h2>Отзывы</h2>
<p>Отзывы должны быть честными и основанными на личном опыте. Мы можем удалять
фейковые, оскорбительные или вводящие в заблуждение отзывы.</p>

<h2>Оплата и счета</h2>
<p>Оплата проходит через Mollie (в т.ч. iDEAL, карты). Цены включают BTW 21%;
после оплаты мы присылаем счёт с разбивкой BTW на e-mail.</p>

<h2>Право на отказ и возвраты</h2>
<p>У бизнес-клиентов нет законного «права на отказ». У потребителей есть 14 дней
на отказ от договора; соглашаясь и запуская услугу сразу, вы даёте согласие на
немедленное исполнение. Если заявку отклонили — мы возвращаем сумму.</p>

<h2>Интеллектуальная собственность</h2>
<p>Бренд, оформление и материалы сервиса принадлежат нам. Присылая контент, вы
разрешаете показывать его в рамках сервиса; ответственность за этот контент
остаётся на вас.</p>

<h2>Ответственность</h2>
<p>Гайд и материалы носят информационный характер; мы не являемся стороной
договорённостей между пользователями и специалистами и не гарантируем результат.
Ответы ИИ — справочные и не заменяют профессиональную консультацию. Наша
ответственность ограничена суммой, которую вы оплатили за соответствующую услугу.</p>

<h2>Прекращение</h2>
<p>Мы можем приостановить или прекратить доступ при нарушении этих условий.</p>

<h2>Конфиденциальность</h2>
<p>Обработка персональных данных описана в нашей Политике конфиденциальности.</p>

<h2>Применимое право и споры</h2>
<p>Применяется право Нидерландов; споры рассматривает компетентный суд
Нидерландов. Жалобу можно направить нам на почту. Потребители из ЕС также могут
использовать платформу ЕС для разрешения споров онлайн (ODR):
<a href="https://ec.europa.eu/consumers/odr">ec.europa.eu/consumers/odr</a>.</p>

<h2>Изменения</h2>
<p>Мы можем обновлять эти условия; актуальная дата указана сверху.</p>
"""

_TERMS_NL = """
<h1>Algemene voorwaarden</h1>
<p class="upd">Laatst bijgewerkt: 23-06-2026</p>
<p>Deze voorwaarden gelden voor het gebruik van de dienst «Podslushano in
Nederland» (Telegram-bot @podslushano_nl_bot), aangeboden door het bedrijf
vermeld in de bedrijfsgegevens onderaan deze pagina.</p>

<h2>Diensten</h2>
<p>Specialistengids, prikbord, evenementenagenda, beoordelingen, AI-assistent en
een persoonlijk account voor specialisten om hun vermelding en abonnement te
beheren.</p>

<h2>Gebruiksregels</h2>
<ul>
 <li>verstrek juiste gegevens en alleen contactgegevens waarover je mag beschikken;</li>
 <li>onwettige, beledigende of frauduleuze inhoud en spam zijn verboden;</li>
 <li>plaats geen persoonsgegevens van anderen zonder hun toestemming.</li>
</ul>
<p>We mogen inhoud controleren, weigeren, verbergen of verwijderen en toegang
beperken bij overtreding.</p>

<h2>Vermeldingen en account</h2>
<p>Een vermelding is betaald; prijs en looptijd (maand of jaar) staan in de bot en
zijn inclusief btw. Elke aanvraag wordt vóór publicatie gecontroleerd. De
vermelding geldt voor de gekozen periode en stopt zonder verlenging via een nieuwe
betaling; vóór het einde sturen we een herinnering. In het account beheert de
specialist zijn vermelding en abonnement; <b>elke wijziging van de vermelding
wordt pas actief na goedkeuring door een moderator</b>.</p>

<h2>Prikbord en agenda</h2>
<p>Advertenties en evenementen worden gemodereerd. Sommige opties (zoals een
advertentie «omhoog» of plaatsing in de agenda) zijn betaald — de voorwaarden
staan in de bot.</p>

<h2>Beoordelingen</h2>
<p>Beoordelingen moeten eerlijk zijn en op eigen ervaring gebaseerd. We kunnen
valse, beledigende of misleidende beoordelingen verwijderen.</p>

<h2>Betaling en facturen</h2>
<p>Betalingen verlopen via Mollie (o.a. iDEAL, kaart). Prijzen zijn inclusief 21%
btw; na betaling sturen we een factuur met btw-specificatie per e-mail.</p>

<h2>Herroeping en restitutie</h2>
<p>Zakelijke klanten hebben geen wettelijk herroepingsrecht. Consumenten hebben in
beginsel 14 dagen herroepingsrecht; door akkoord te gaan en de dienst direct te
laten ingaan, stem je in met onmiddellijke uitvoering. Wordt je aanvraag afgewezen,
dan betalen we het bedrag terug.</p>

<h2>Intellectueel eigendom</h2>
<p>Het merk, de vormgeving en materialen van de dienst zijn van ons. Door inhoud in
te sturen geef je ons toestemming die binnen de dienst te tonen; je blijft zelf
verantwoordelijk voor die inhoud.</p>

<h2>Aansprakelijkheid</h2>
<p>De gids en materialen zijn informatief; wij zijn geen partij bij afspraken
tussen gebruikers en specialisten en garanderen geen resultaat. AI-antwoorden zijn
informatief en vervangen geen professioneel advies. Onze aansprakelijkheid is
beperkt tot het bedrag dat je voor de betreffende dienst hebt betaald.</p>

<h2>Beëindiging</h2>
<p>We kunnen toegang opschorten of beëindigen bij overtreding van deze voorwaarden.</p>

<h2>Privacy</h2>
<p>De verwerking van persoonsgegevens staat in onze Privacyverklaring.</p>

<h2>Toepasselijk recht en geschillen</h2>
<p>Nederlands recht is van toepassing; geschillen worden voorgelegd aan de bevoegde
Nederlandse rechter. Een klacht kun je ons mailen. EU-consumenten kunnen ook het
EU-platform voor onlinegeschillenbeslechting (ODR) gebruiken:
<a href="https://ec.europa.eu/consumers/odr">ec.europa.eu/consumers/odr</a>.</p>

<h2>Wijzigingen</h2>
<p>We kunnen deze voorwaarden bijwerken; de actuele datum staat bovenaan.</p>
"""


def _doc(title: str, lang: str, switch: str, body: str) -> str:
    logo = f'<img class="logo" src="{config.LOGO_URL}" alt="logo">' if config.LOGO_URL else ""
    return _DOC_PAGE.format(
        lang=lang, title=title, logo=logo, switch=switch, body=body,
        company=_company_block(lang),
    )


def _lang(request: web.Request) -> str:
    return "nl" if request.query.get("lang") == "nl" else "ru"


async def _privacy(request: web.Request) -> web.Response:
    lang = _lang(request)
    title = "Privacyverklaring" if lang == "nl" else "Политика конфиденциальности"
    body = _PRIVACY_NL if lang == "nl" else _PRIVACY_RU
    return web.Response(
        text=_doc(title, lang, _switch("privacy", lang), body), content_type="text/html"
    )


async def _terms(request: web.Request) -> web.Response:
    lang = _lang(request)
    title = "Algemene voorwaarden" if lang == "nl" else "Условия размещения"
    body = _TERMS_NL if lang == "nl" else _TERMS_RU
    return web.Response(
        text=_doc(title, lang, _switch("terms", lang), body), content_type="text/html"
    )


async def _thanks(request: web.Request) -> web.Response:
    """Страница после оплаты: показывает реальный статус платежа."""
    title, ico, body = (
        "Спасибо!",
        "🙌",
        "<p>Мы обрабатываем ваш платёж. Статус придёт вам в Telegram.</p>",
    )
    sid = request.query.get("sid")
    if sid and sid.isdigit():
        try:
            async with get_session() as session:
                sp = await session.get(Specialist, int(sid))
            payment = await get_payment(sp.payment_id) if sp and sp.payment_id else None
            status = (payment or {}).get("status")
            if status == "paid":
                title, ico = "Оплата прошла успешно!", "✅"
                body = (
                    "<p>Спасибо! Ваша анкета отправлена на проверку.</p>"
                    "<p>Как только мы её одобрим, карточка появится в гайде — "
                    "бот напишет вам в Telegram.</p>"
                )
            elif status in ("failed", "canceled", "expired"):
                title, ico = "Оплата не завершена", "⚠️"
                body = (
                    "<p>Похоже, оплата не прошла. Ничего страшного — "
                    "можно попробовать ещё раз прямо в боте.</p>"
                )
        except Exception as e:  # noqa: BLE001 — страница не должна падать
            log.warning("Ошибка на странице оплаты: %s", e)
    return web.Response(text=_render(title, ico, body), content_type="text/html")


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya",
}


def _slugify(name: str) -> str:
    """Чистый slug для коротких ссылок: «Fancy Beauty Space» → «fancy-beauty-space»,
    «Стилист Анна» → «stilist-anna». Транслитерируем кириллицу, остальное чистим."""
    out = []
    for ch in (name or "").strip().lower():
        if ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        elif ch.isascii() and ch.isalnum():
            out.append(ch)
        elif ch in " _-/.,&":
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return slug or "spec"


async def _active_specialists() -> list[Specialist]:
    """Все активные (видимые) специалисты, без дублей одного человека."""
    now = datetime.utcnow()
    async with get_session() as session:
        rows = (
            await session.scalars(
                select(Specialist)
                .where(
                    Specialist.status == "active",
                    or_(Specialist.paid_until.is_(None), Specialist.paid_until > now),
                )
                .order_by(Specialist.category, Specialist.name)
            )
        ).all()
    seen: set[tuple[str, str]] = set()
    uniq: list[Specialist] = []
    for s in rows:
        key = (s.name.strip().lower(), (s.contact or "").strip().lower())
        if key in seen:
            continue
        seen.add(key)
        uniq.append(s)
    return uniq


def _premium_now(s) -> bool:
    """Премиум показываем только до конца оплаченного срока (premium_until): в день окончания
    подпись «Рекомендуем» пропадает сама, даже если фоновая задача ещё не сняла флаг."""
    until = getattr(s, "premium_until", None)
    return bool(s.is_premium) and (until is None or until > datetime.utcnow())


async def _api_specialists(request: web.Request) -> web.Response:
    """JSON со всеми активными специалистами (для сайта). CORS открыт."""
    rows = await _active_specialists()
    ratings = await ratings_for([specialist_key(s.name, s.contact) for s in rows])
    data = []
    for s in rows:
        r = ratings.get(specialist_key(s.name, s.contact))
        data.append({
            "id": s.id,
            "slug": _slugify(s.name),
            "name": s.name,
            "category": s.category,
            "city": s.city or "",
            "province": s.province or "",
            "online": bool(s.is_online),
            "premium": _premium_now(s),
            "description": s.description or "",
            "contact": s.contact or "",
            "links": parse_contact_links(s.contact),
            "photo": _photo_url(s),
            "card_color": getattr(s, "card_color", None),
            "rating": r[0] if r else None,
            "reviews": r[1] if r else 0,
        })
    resp = web.json_response({"count": len(data), "specialists": data})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-store"  # сайт должен брать всегда свежие данные
    return resp


_GUIDE_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Гайд специалистов — Подслушано в Нидерландах</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#eef2f8;margin:0;padding:20px;color:#222}}
 .wrap{{max-width:760px;margin:0 auto}}
 .top{{text-align:center;margin-bottom:14px}} .top img{{max-width:160px}}
 h1{{font-size:22px;margin:6px 0}} h2{{font-size:17px;margin:24px 0 8px;color:#2a6}}
 input{{width:100%;box-sizing:border-box;padding:12px 14px;border:1px solid #cfd6e4;border-radius:12px;font-size:15px;margin-bottom:8px}}
 .card{{background:#fff;border-radius:14px;padding:14px 16px;margin:8px 0;box-shadow:0 4px 14px rgba(0,0,0,.05)}}
 .ph{{width:100%;max-height:260px;object-fit:cover;border-radius:10px;margin-bottom:8px}}
 .nm{{font-weight:700}} .ds{{color:#555;margin:4px 0 8px;font-size:14px;line-height:1.45}}
 .lnks a{{display:inline-block;margin:4px 6px 0 0;padding:7px 12px;background:#2aabee;color:#fff;
  text-decoration:none;border-radius:10px;font-size:14px}}
 .muted{{color:#888;font-size:13px;text-align:center;margin-top:18px}}
</style></head><body><div class="wrap">
 <div class="top">{logo}<h1>Гайд специалистов 🇳🇱</h1></div>
 <input id="q" placeholder="Поиск: профессия, имя или город…" oninput="flt()">
 <div id="list">{body}</div>
 <p class="muted">Обновляется автоматически · podslushano.nl</p>
</div>
<script>
function flt(){{var v=document.getElementById('q').value.toLowerCase();
 document.querySelectorAll('#list .card').forEach(function(c){{
  c.style.display=c.innerText.toLowerCase().indexOf(v)>-1?'':'none';}});
 document.querySelectorAll('#list h2').forEach(function(h){{var n=h.nextElementSibling,s=false;
  while(n&&n.tagName!=='H2'){{if(n.classList.contains('card')&&n.style.display!=='none')s=true;n=n.nextElementSibling;}}
  h.style.display=s?'':'none';}});}}
</script>
</body></html>"""


def _guide_card(s: Specialist, badge: str = "") -> str:
    where = "онлайн" if s.is_online else (s.city or s.province or "")
    name = ("🌟 " if s.is_premium else "") + html_lib.escape(s.name)
    head = name + (f" · {html_lib.escape(where)}" if where else "")
    if badge:
        head += f' <span class="rt">{html_lib.escape(badge)}</span>'
    desc = (
        f'<div class="ds">{html_lib.escape(s.description)}</div>' if s.description else ""
    )
    links = parse_contact_links(s.contact)
    btns = "".join(
        f'<a href="{html_lib.escape(l["url"])}" target="_blank" rel="noopener">{l["label"]}</a>'
        for l in links
    )
    purl = _photo_url(s)
    photo = f'<img class="ph" src="{html_lib.escape(purl)}" alt="" loading="lazy">' if purl else ""
    return f'<div class="card">{photo}<div class="nm">{head}</div>{desc}<div class="lnks">{btns}</div></div>'


async def _guide(request: web.Request) -> web.Response:
    rows = await _active_specialists()
    ratings = await ratings_for([specialist_key(s.name, s.contact) for s in rows])
    groups: dict[str, list[Specialist]] = {}
    for s in rows:
        groups.setdefault(s.category, []).append(s)
    parts: list[str] = []
    for cat in sorted(groups):
        parts.append(f"<h2>{html_lib.escape(cat).capitalize()}</h2>")
        # премиум — вперёд внутри категории
        cat_specs = sorted(groups[cat], key=lambda s: 0 if _premium_now(s) else 1)
        parts.extend(
            _guide_card(s, rating_badge(ratings.get(specialist_key(s.name, s.contact))))
            for s in cat_specs
        )
    body = "".join(parts) or "<p>Пока пусто.</p>"
    logo = f'<img src="{config.LOGO_URL}" alt="logo"><br>' if config.LOGO_URL else ""
    return web.Response(
        text=_GUIDE_PAGE.format(logo=logo, body=body), content_type="text/html"
    )


_CONTACT_PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;background:#eef2f8;margin:0;padding:24px;color:#222}}
 .wrap{{max-width:440px;margin:0 auto}} .top{{text-align:center;margin-bottom:12px}} .top img{{max-width:150px}}
 .card{{background:#fff;border-radius:14px;padding:16px 18px;box-shadow:0 6px 20px rgba(0,0,0,.07)}}
 .ph{{width:100%;max-height:300px;object-fit:cover;border-radius:10px;margin-bottom:8px}}
 .nm{{font-weight:700;font-size:18px}} .ds{{color:#555;margin:6px 0 10px;font-size:14px;line-height:1.5}}
 .lnks a{{display:inline-block;margin:4px 6px 0 0;padding:8px 13px;background:#2aabee;color:#fff;
  text-decoration:none;border-radius:10px;font-size:14px}}
 .more{{display:block;text-align:center;margin-top:16px;color:#2aabee;text-decoration:none}}
</style></head><body><div class="wrap"><div class="top">{logo}</div>{card}
 <a class="more" href="{guide}">Все специалисты в гайде →</a></div></body></html>"""


async def _contact_page(request: web.Request) -> web.Response:
    """Чистая короткая страница одного контакта: /c/<slug> или /s/<id>."""
    key = request.match_info.get("key", "")
    rows = await _active_specialists()
    target = None
    if key.isdigit():
        target = next((s for s in rows if s.id == int(key)), None)
    if target is None:
        target = next((s for s in rows if _slugify(s.name) == key.lower()), None)
    logo = f'<img src="{config.LOGO_URL}" alt="logo">' if config.LOGO_URL else ""
    guide = config.GUIDE_URL or "/guide"
    if target is None:
        body = '<div class="card"><div class="nm">Контакт не найден</div>' \
               '<div class="ds">Возможно, он снят с публикации.</div></div>'
        html_page = _CONTACT_PAGE.format(title="Контакт не найден", logo=logo, card=body, guide=guide)
        return web.Response(text=html_page, content_type="text/html", status=404)
    ratings = await ratings_for([specialist_key(target.name, target.contact)])
    badge = rating_badge(ratings.get(specialist_key(target.name, target.contact)))
    card = _guide_card(target, badge)
    html_page = _CONTACT_PAGE.format(title=target.name, logo=logo, card=card, guide=guide)
    return web.Response(text=html_page, content_type="text/html")


async def _contact_action(request: web.Request) -> web.Response:
    """HTTPS-мост для кнопок телефона и почты в Telegram-карточке."""
    try:
        sid = int(request.match_info.get("sid", ""))
    except ValueError:
        raise web.HTTPNotFound()
    kind = request.match_info.get("kind", "")
    if kind not in {"phone", "email"}:
        raise web.HTTPNotFound()
    rows = await _active_specialists()
    specialist = next((row for row in rows if row.id == sid), None)
    if not specialist:
        raise web.HTTPNotFound()
    link = next(
        (item for item in parse_contact_links(specialist.contact) if item["type"] == kind),
        None,
    )
    if not link:
        raise web.HTTPNotFound()
    raise web.HTTPFound(location=link["url"])


async def _listing_contact_action(request: web.Request) -> web.Response:
    """HTTPS-мост для телефона и почты из Telegram-объявления."""
    try:
        listing_id = int(request.match_info.get("lid", ""))
    except ValueError:
        raise web.HTTPNotFound()
    kind = request.match_info.get("kind", "")
    if kind not in {"phone", "email"}:
        raise web.HTTPNotFound()
    async with get_session() as session:
        listing = await session.get(Listing, listing_id)
    if (not listing or listing.status != "approved"
            or (listing.expires_at and listing.expires_at <= datetime.utcnow())):
        raise web.HTTPNotFound()
    link = next(
        (item for item in parse_contact_links(listing.contact) if item["type"] == kind),
        None,
    )
    if not link:
        raise web.HTTPNotFound()
    raise web.HTTPFound(location=link["url"])


async def _ig_slide(request: web.Request) -> web.Response:
    """Отдаёт готовый слайд Instagram-карусели (нарисован ботом, лежит в памяти)."""
    from utils.slides import get_slide
    sid = request.match_info.get("sid", "").removesuffix(".jpg")
    data = get_slide(sid)
    if not data:
        return web.Response(status=404, text="not found")
    resp = web.Response(body=data, content_type="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


async def _mollie_webhook(request: web.Request) -> web.Response:
    try:
        data = await request.post()
        payment_id = data.get("id")
        bot = request.app["bot"]
        if payment_id:
            await on_payment_paid(bot, payment_id)
    except Exception as e:  # noqa: BLE001 — Mollie всегда ждёт 200, иначе ретраит
        log.warning("Ошибка обработки webhook Mollie: %s", e)
    return web.Response(text="ok")


def _photo_url(s: Specialist) -> str | None:
    """Абсолютный URL фото карточки (через наш прокси), или None."""
    from utils import specialist_photo
    if not getattr(s, "photo_file_id", None) and not specialist_photo.exists(s.id):
        return None
    return f"{config.WEBHOOK_BASE_URL or ''}/sp-photo/{s.id}"


async def _sp_photo(request: web.Request) -> web.Response:
    """Отдаёт фото карточки: тянем файл из Telegram по file_id и стримим как картинку."""
    sid_s = request.match_info.get("sid", "")
    if not sid_s.isdigit():
        return web.Response(status=404, text="not found")
    async with get_session() as session:
        sp = await session.get(Specialist, int(sid_s))
    from utils import specialist_photo
    if sp is None or (not sp.photo_file_id and not specialist_photo.exists(sp.id)):
        return web.Response(status=404, text="no photo")
    if not sp.photo_file_id:   # фото из анкеты на сайте, ещё не отправленное в Telegram
        data = specialist_photo.read(sp.id)
    else:
        bot = request.app["bot"]
        try:
            f = await bot.get_file(sp.photo_file_id)
            buf = await bot.download_file(f.file_path)
            data = buf.read()
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось отдать фото #%s: %s", sid_s, e)
            return web.Response(status=404, text="no photo")
    if not data:
        return web.Response(status=404, text="no photo")
    resp = web.Response(body=data, content_type="image/jpeg")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# Карта granular-категорий бота → 8 укрупнённых групп виджета каталога на сайте
_SITE_GROUP = {
    # Здоровье
    "нутрициолог": "Здоровье", "психолог": "Здоровье", "коуч": "Здоровье",
    "стоматолог": "Здоровье", "врач": "Здоровье",
    # Красота и уход
    "массаж": "Бьюти", "парикмахер": "Бьюти", "косметолог": "Бьюти",
    "мастер маникюра": "Бьюти", "брови и ресницы": "Бьюти",
    "перманентный макияж": "Бьюти", "визажист": "Бьюти", "эпиляция": "Бьюти",
    "тату и пирсинг": "Бьюти", "стилист": "Бьюти",
    # Дом
    "риелтор": "Дом", "дизайнер": "Дом", "ремонт": "Дом",
    "мастер на час": "Дом", "клининг": "Дом", "переезды": "Дом",
    # Образование
    "репетитор": "Образование", "языковые курсы": "Образование",
    "музыкальные занятия": "Образование", "автошкола": "Образование",
    # Еда
    "кондитер": "Вкус", "кейтеринг": "Вкус", "продукты и магазины": "Вкус",
    # Дети
    "няня": "Дети", "детские занятия": "Дети", "аниматор": "Дети",
    # Впечатления
    "ведущий": "Впечатления", "музыкант и диджей": "Впечатления",
    "организация мероприятий": "Впечатления", "декор": "Впечатления",
    "фотограф": "Впечатления", "видеограф": "Впечатления", "гид": "Впечатления",
    "фитнес": "Впечатления", "творчество": "Впечатления",
    # Услуги
    "юрист": "Услуги", "бухгалтер": "Услуги", "переводчик": "Услуги",
    "it и веб": "Услуги", "маркетинг": "Услуги",
    "бизнес-консалтинг": "Услуги", "карьерный консультант": "Услуги",
    "автосервис": "Услуги",
}


# Эмодзи и пиктограммы (для очистки текста в фиде каталога на сайте)
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002190-\U000021FF"
    "\U00002300-\U000023FF\U00002B00-\U00002BFF\U0000FE00-\U0000FE0F\U0000200D]+",
    flags=re.UNICODE,
)


def _clean(t: str) -> str:
    """Убирает эмодзи и схлопывает лишние пробелы (переносы строк сохраняет)."""
    t = _EMOJI_RE.sub("", t or "")
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip(" ·\t\n")


# Платформы онлайн-записи → ссылка показывается словом «Записаться»
_BOOKING_RE = re.compile(r"alteg\.io|altegio|yclients|dikidi|n-?bron|booking", re.I)


def _contacts_html(contact: str | None) -> str:
    """Готовые корректные ссылки контактов с понятными подписями (для сайта)."""
    if not contact:
        return ""
    links = parse_contact_links(contact)
    # сайт без http:// (www.…) parse не ловит — добавим вручную
    if not any(l["type"] == "website" for l in links):
        wm = re.search(r"\b(www\.[^\s·,)]+)", contact)
        if wm:
            links.append({"type": "website", "url": "https://" + wm.group(1).rstrip(".")})
    parts = []
    for l in links:
        t, url = l["type"], l["url"]
        if t == "whatsapp":
            continue  # не добавляем новых кнопок — номер ниже как «Позвонить»
        if t == "instagram":
            lab = "Instagram"
        elif t == "telegram":
            lab = "Telegram"
        elif t == "phone":
            pm = re.search(r"\+?\d[\d\s\-]{7,}\d", contact)
            lab = pm.group(0).strip() if pm else url.replace("tel:", "")
        elif t == "email":
            lab = url.replace("mailto:", "")
        elif t == "website":
            lab = "Записаться" if _BOOKING_RE.search(url) else "Сайт"
        else:
            lab = "Ссылка"
        parts.append(
            f'<a href="{html_lib.escape(url)}" target="_blank" rel="noopener">'
            f"{html_lib.escape(lab)}</a>"
        )
    return " · ".join(parts)


async def _api_guide(request: web.Request) -> web.Response:
    """JSON-фид для кастомного виджета каталога на сайте (KG_DATA_URL).

    Формат: массив [{name, desc, prov, cat}] — ровно то, что понимает виджет.
    Контакты идут в desc, виджет сам делает ссылки кликабельными.
    """
    rows = await _active_specialists()
    rows = sorted(rows, key=lambda s: (0 if _premium_now(s) else 1, s.category, s.name))
    data = []
    for s in rows:
        site_categories = list(dict.fromkeys(
            _SITE_GROUP[category]
            for category in CATEGORIES
            if specialist_matches_category(s, category)
        ))
        primary_site_category = _SITE_GROUP.get(s.category, "Услуги")
        if primary_site_category not in site_categories:
            site_categories.insert(0, primary_site_category)
        descr = _clean(s.description or "")
        # контакты — в одну строку через · (как было), отдельно от описания
        cparts = [_clean(p) for p in re.split(r"\s*·\s*|\n+", s.contact or "")]
        contact = " · ".join(p for p in cparts if p)
        # plain-версия (для поиска по карточкам)
        desc = "\n\n".join(p for p in [descr, contact] if p)
        # готовый HTML: описание + корректные ссылки контактов
        descr_html = html_lib.escape(descr).replace("\n", "<br>")
        contacts_html = _contacts_html(s.contact)
        if not contacts_html and contact:  # ссылок не нашли — покажем текст контактов
            contacts_html = html_lib.escape(contact)
        if descr_html and contacts_html:
            rich = descr_html + "<br><br>" + contacts_html
        else:
            rich = descr_html or contacts_html
        data.append({
            "id": s.id,
            "slug": _slugify(s.name),
            "name": _clean(s.name) or s.name,
            "desc": desc,
            "html": rich,
            "prov": "онлайн" if s.is_online else (s.province or ""),
            "cat": primary_site_category,
            "cats": site_categories,
            "premium": _premium_now(s),
            "photo": _photo_url(s) or "",
        })
    resp = web.json_response(data)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Cache-Control"] = "no-store"
    return resp


_ADS_CSS = """
:root{--accent:#e8722a;--accent-soft:#fbe9da;--ink:#26303a;--muted:#6b7682;
--bg:#fbf4ee;--card:#fff;--line:#ede3d9;--radius:18px;--free:#e9f6ec;--free-bd:#bfe3c6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;line-height:1.55}
.wrap{max-width:1080px;margin:0 auto;padding:40px 18px 60px}
h1{font-size:30px;text-align:center;margin:0 0 8px}
.sub{text-align:center;color:var(--accent);font-weight:600;margin-bottom:28px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:20px}
@media(max-width:760px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
padding:24px;position:relative}
.card.flag{border-color:var(--accent);box-shadow:0 10px 30px rgba(232,114,42,.10)}
.badge{position:absolute;top:-12px;left:22px;background:var(--accent);color:#fff;
font-size:12px;font-weight:700;padding:5px 12px;border-radius:20px}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:10px}
.title{font-size:20px;font-weight:800;margin:0}
.price{font-size:20px;font-weight:800;color:var(--accent);white-space:nowrap}
.price small{display:block;font-size:12px;font-weight:600;color:var(--muted);text-align:right}
.lead{color:var(--muted);margin:8px 0 8px}
.opts{font-size:14px;color:var(--ink);margin:0 0 8px}.opts b{color:var(--accent)}
.faq{margin-top:34px}.faq h2{font-size:22px;margin:0 0 8px}
.faq details{border-bottom:1px solid var(--line);padding:10px 0}
.faq summary{cursor:pointer;font-weight:700}
.faq p{color:#444;margin:8px 0 0}
.contact{background:var(--accent-soft);border-radius:var(--radius);padding:20px;margin-top:24px;text-align:center}
.contact a{color:var(--accent);font-weight:700;text-decoration:none}
.guide{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:24px;margin-top:24px}
.guide h2{margin:0 0 8px;font-size:22px}.guide p{color:var(--muted);margin:6px 0}
.gcta{display:inline-block;margin-top:12px;background:var(--ink);color:#fff;text-decoration:none;padding:12px 18px;border-radius:12px;font-weight:700}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:0 0 6px}
@media(max-width:560px){.stats{grid-template-columns:repeat(2,1fr)}}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;text-align:center}
.snum{font-size:22px;font-weight:800;color:var(--accent)}
.slbl{font-size:13px;color:var(--muted);margin-top:2px}
.snote{text-align:center;color:var(--muted);font-size:12px;margin:6px 0 24px}
.card ul{margin:6px 0 0;padding-left:20px}.card li{margin:4px 0}
.who{color:var(--muted);font-size:14px;margin-top:12px}
.lbl{font-weight:700;margin:14px 0 6px}
.book{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
padding:24px;margin-top:34px}
.book h2{margin:0 0 6px;font-size:23px}
label{display:block;font-weight:700;margin:14px 0 6px}
select,input,textarea{width:100%;padding:12px;border:1px solid var(--line);border-radius:12px;
font-size:16px;background:#fff;color:var(--ink)}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
@media(max-width:560px){.row2{grid-template-columns:1fr}}
.seg{display:flex;gap:10px;margin-top:6px}
.seg label{flex:1;margin:0;border:1px solid var(--line);border-radius:12px;padding:12px;
text-align:center;cursor:pointer;font-weight:600}
.seg input{display:none}.seg input:checked+span{color:var(--accent)}
.seg label:has(input:checked){border-color:var(--accent);background:var(--accent-soft)}
button{margin-top:22px;width:100%;background:var(--accent);color:#fff;border:0;
padding:15px;border-radius:12px;font-weight:800;font-size:17px;cursor:pointer}
.err{background:#fde8e8;color:#a12;padding:10px 14px;border-radius:10px;margin:12px 0}
.note{color:var(--muted);font-size:13px;margin-top:12px}
.cal{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-top:8px}
@media(max-width:820px){.cal{grid-template-columns:1fr}}
.mon h4{margin:0 0 6px;text-align:center;font-size:15px}
.days{display:grid;grid-template-columns:repeat(7,1fr);gap:4px}
.dh{font-size:11px;color:var(--muted);text-align:center;padding:2px 0}
.d{aspect-ratio:1;display:flex;align-items:center;justify-content:center;
border-radius:8px;font-size:13px;user-select:none}
.d.off{color:#c8cdd2}
.d.taken{background:#f3eee9;color:#bcae9f;text-decoration:line-through}
.d.free{background:var(--free);border:1px solid var(--free-bd);cursor:pointer;font-weight:600}
.d.free:hover{filter:brightness(.97)}
.d.sel{background:var(--accent);color:#fff;border-color:var(--accent)}
.legend{display:flex;gap:16px;font-size:13px;color:var(--muted);margin:10px 0 0;flex-wrap:wrap}
.legend i{display:inline-block;width:14px;height:14px;border-radius:4px;vertical-align:-2px;margin-right:5px}
.sum{background:var(--accent-soft);border-radius:12px;padding:12px 14px;margin-top:16px;font-weight:600}
details.terms{margin-top:16px;border:1px solid var(--line);border-radius:12px;padding:8px 14px}
details.terms summary{cursor:pointer;color:var(--accent);font-weight:700;padding:6px 0}
details.terms h5{margin:12px 0 2px;font-size:14px}details.terms p{margin:0 0 8px;font-size:13px;color:#444}
.chk{display:flex;gap:10px;align-items:flex-start;margin-top:14px;font-size:14px}
.chk input{width:auto;margin-top:3px}
"""

_WD_HEAD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
_MON_NAMES = ["", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
              "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]


def _calendar_html(taken: set) -> str:
    """3 месяца от текущего: свободные/занятые/недоступные дни."""
    import calendar as _cal
    from datetime import date as _date, timedelta as _td
    today = _date.today()
    lo, hi = today + _td(days=1), today + _td(days=90)
    months = []
    y, m = today.year, today.month
    for _ in range(3):
        weeks = _cal.Calendar(firstweekday=0).monthdayscalendar(y, m)
        heads = "".join(f'<div class="dh">{w}</div>' for w in _WD_HEAD)
        cells = []
        for week in weeks:
            for dnum in week:
                if dnum == 0:
                    cells.append('<div class="d off"></div>')
                    continue
                d = _date(y, m, dnum)
                iso = d.isoformat()
                if d < lo or d > hi:
                    cells.append(f'<div class="d off">{dnum}</div>')
                elif iso in taken:
                    cells.append(f'<div class="d taken">{dnum}</div>')
                else:
                    cells.append(f'<div class="d free" data-date="{iso}">{dnum}</div>')
        months.append(
            f'<div class="mon"><h4>{_MON_NAMES[m]} {y}</h4>'
            f'<div class="days">{heads}{"".join(cells)}</div></div>'
        )
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return f'<div class="cal">{"".join(months)}</div>'


def _ads_html(taken: set, error: str = "") -> str:
    import json
    cards = []
    effective_formats = config.ad_formats()
    for key, f in effective_formats.items():
        if f.get("private"):
            continue
        badge = f'<span class="badge">{html_lib.escape(f["badge"])}</span>' if f.get("badge") else ""
        flag = " flag" if key == "expert" else ""
        opts = f["options"]
        head_price = f'от €{opts[0]["price"]}' if len(opts) > 1 else f'€{opts[0]["price"]}'
        opts_line = (
            '<div class="opts">'
            + " · ".join(f'<b>€{o["price"]}</b> — {html_lib.escape(o["label"])}' for o in opts)
            + "</div>" if len(opts) > 1 else "")
        addon_line = (
            f'<div class="opts">доп.: <b>+€{f["addon"]["price"]}</b> — '
            f'{html_lib.escape(f["addon"]["label"])}</div>' if f.get("addon") else "")
        bullets = "".join(f"<li>{html_lib.escape(b)}</li>" for b in f.get("details", []))
        cards.append(
            f'<div class="card{flag}">{badge}<div class="head">'
            f'<h3 class="title">{html_lib.escape(f["name"])}</h3>'
            f'<div class="price">{head_price}</div></div>'
            f'<p class="lead">{html_lib.escape(f["lead"])}</p>{opts_line}{addon_line}'
            f'<div class="lbl">Что входит:</div><ul>{bullets}</ul>'
            f'<div class="who"><b>Кому подходит:</b> {html_lib.escape(f["who"])}.</div></div>'
        )
    public_formats = {k: f for k, f in effective_formats.items() if not f.get("private")}
    fmt_opts = "".join(f'<option value="{k}">{html_lib.escape(f["name"])}</option>'
                       for k, f in public_formats.items())
    fmap = {k: {"name": f["name"], "options": f["options"], "addon": f.get("addon"),
                "dates": f.get("dates", 1)}
            for k, f in public_formats.items()}
    faq_html = "".join(
        f"<details><summary>{html_lib.escape(q)}</summary><p>{html_lib.escape(a)}</p></details>"
        for q, a in config.AD_FAQ)
    contact_html = (
        '<div class="contact">Остались вопросы? Напишите нам — '
        f'<a href="{config.BOT_URL}">Telegram</a> · '
        '<a href="https://instagram.com/podslushano.nl">Instagram</a> · '
        f'<a href="mailto:{config.COMPANY_EMAIL}">{config.COMPANY_EMAIL}</a></div>')
    _cur = config.LISTING_CURRENCY
    guide_html = (
        '<div class="guide"><h2>Гайд специалистов</h2>'
        '<p>Не разовая реклама, а постоянное присутствие: ваша карточка в нашем '
        'каталоге специалистов — вас находят те, кто прямо сейчас ищет услугу. '
        'Поиск по категориям, отзывы, продвижение.</p>'
        f'<p><b>Размещение от {config.LISTING_PRICE_MONTH} {_cur}/мес или '
        f'{config.LISTING_PRICE_YEAR} {_cur}/год.</b> Премиум — выше в выдаче и с бейджем.</p>'
        f'<a class="gcta" href="{config.BOT_URL}">Добавиться в гайд — в боте →</a></div>')
    stats_html = (
        '<div class="stats">'
        + "".join(f'<div class="stat"><div class="snum">{html_lib.escape(n)}</div>'
                  f'<div class="slbl">{html_lib.escape(l)}</div></div>'
                  for n, l in config.AD_STATS)
        + '</div>'
        f'<div class="snote">Данные аудитории на {html_lib.escape(config.AD_STATS_UPDATED)}</div>')
    terms_html = (
        f"<p><b>Исполнитель:</b><br>{config.ad_company_block_html()}</p>"
        + "".join(f"<h5>{html_lib.escape(t)}</h5><p>{html_lib.escape(b)}</p>"
                  for t, b in config.AD_TERMS)
    )
    err = f'<div class="err">{html_lib.escape(error)}</div>' if error else ""
    cal = _calendar_html(taken)
    fmap_js = json.dumps(fmap, ensure_ascii=False)
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Реклама — podslushano.nl</title><style>{_ADS_CSS}</style>\n<script src="/ads-static/i18n.js" defer></script></head><body>
<div class="wrap">
<h1>Реклама на podslushano.nl</h1>
<div class="sub">Нативное продвижение для услуг, экспертов и мероприятий в Нидерландах</div>
{stats_html}
<div class="grid">{''.join(cards)}</div>

{guide_html}

<div class="book"><h2>Забронировать дату и формат</h2>{err}
<form method="post" action="/ads/book" id="bf">
  <label>Формат</label>
  <select name="fmt" id="fmt">{fmt_opts}</select>
  <label>Длительность / вариант</label>
  <select name="opt" id="opt"></select>
  <label class="chk" id="addonRow" style="display:none"><input type="checkbox" name="addon" id="addon"><span id="addonLbl"></span></label>

  <label>Выберите свободную дату</label>
  {cal}
  <div class="legend">
    <span><i style="background:var(--free);border:1px solid var(--free-bd)"></i>свободно</span>
    <span><i style="background:#f3eee9"></i>занято</span>
    <span><i style="background:var(--accent)"></i>выбрано</span>
  </div>
  <input type="hidden" name="dates" id="dates">

  <label>Кто оплачивает</label>
  <div class="seg">
    <label><input type="radio" name="client_type" value="person" checked><span>Физлицо</span></label>
    <label><input type="radio" name="client_type" value="business"><span>Компания</span></label>
  </div>
  <div class="note">Все данные для счёта вводите латиницей, как в документах (напр. Alex Mair).</div>

  <div id="gPerson">
    <label>Имя и фамилия</label>
    <input name="buyer_name" placeholder="Иван Иванов">
  </div>
  <div id="gBusiness" style="display:none">
    <label>Название компании</label><input name="company" placeholder="Bedrijf B.V.">
    <div class="row2">
      <div><label>BTW-номер (необязательно)</label><input name="btw" placeholder="NL000000000B00"></div>
      <div><label>KVK-номер (необязательно)</label><input name="kvk" placeholder="12345678"></div>
    </div>
    <label>Телефон (необязательно)</label><input name="phone" placeholder="+31 6 ...">
  </div>

  <div class="row2">
    <div><label>Адрес</label><input name="address" placeholder="Straat 1, Stad" required></div>
    <div id="gPost" style="display:none"><label>Почтовый индекс</label><input name="postcode" placeholder="1234 AB"></div>
  </div>
  <label>E-mail для счёта</label>
  <input type="email" name="email" placeholder="mail@example.com" required>

  <div class="sum" id="sum">Выберите формат и дату.</div>

  <details class="terms"><summary>Условия сотрудничества</summary>{terms_html}</details>
  <label class="chk"><input type="checkbox" name="terms" id="terms" required>
    <span>Я ознакомился(ась) и принимаю условия сотрудничества. Оплата означает полное согласие с ними.</span></label>

  <button type="submit">Перейти к оплате</button>
  <div class="note">Онлайн-оплата. 100% предоплата, дата
    фиксируется только после оплаты. Счёт (factuur) придёт на e-mail. Все цены включают BTW 21%.</div>
</form></div>

<div class="faq"><h2>Частые вопросы</h2>{faq_html}</div>
{contact_html}
</div>
<script>
const F={fmap_js};
const fmt=document.getElementById('fmt'),opt=document.getElementById('opt'),
datesI=document.getElementById('dates'),sum=document.getElementById('sum'),
addon=document.getElementById('addon'),addonRow=document.getElementById('addonRow'),
addonLbl=document.getElementById('addonLbl');
let sel=[],need=1;
function fillOpt(){{opt.innerHTML='';F[fmt.value].options.forEach(o=>{{
  const e=document.createElement('option');e.value=o.key;e.textContent=o.label+' — €'+o.price;
  e.dataset.price=o.price;opt.appendChild(e);}});
  const a=F[fmt.value].addon;
  if(a){{addonRow.style.display='flex';addonLbl.textContent=a.label+' (+€'+a.price+')';addon.dataset.price=a.price;}}
  else{{addonRow.style.display='none';addon.checked=false;}}
  need=F[fmt.value].dates||1;sel=[];datesI.value='';
  document.querySelectorAll('.d.sel').forEach(x=>x.classList.remove('sel'));
  updateSum();}}
function updateSum(){{const o=opt.selectedOptions[0];
  let p=o?parseFloat(o.dataset.price):0;
  if(addon.checked&&F[fmt.value].addon)p+=parseFloat(addon.dataset.price);
  const dt=sel.length?sel.join(', '):('выберите '+need+(need>1?' даты':' дату'));
  sum.textContent=F[fmt.value].name+(o?' · '+o.textContent:'')+(addon.checked&&F[fmt.value].addon?' + повтор':'')+' · '+dt+' · €'+p.toFixed(2);}}
fmt.onchange=fillOpt;opt.onchange=updateSum;addon.onchange=updateSum;
document.querySelectorAll('.d.free').forEach(c=>c.onclick=()=>{{
  const ds=c.dataset.date,i=sel.indexOf(ds);
  if(i>-1){{sel.splice(i,1);c.classList.remove('sel');}}
  else{{
    if(sel.length>=need){{
      if(need===1){{document.querySelectorAll('.d.sel').forEach(x=>x.classList.remove('sel'));sel=[];}}
      else{{alert('Нужно выбрать '+need+' даты. Сначала снимите лишнюю.');return;}}
    }}
    sel.push(ds);c.classList.add('sel');
  }}
  datesI.value=sel.join(',');updateSum();}});
function toggleType(){{const b=document.querySelector('input[name=client_type]:checked').value==='business';
  document.getElementById('gBusiness').style.display=b?'block':'none';
  document.getElementById('gPerson').style.display=b?'none':'block';
  document.getElementById('gPost').style.display=b?'block':'none';
  document.querySelector('[name=buyer_name]').required=!b;
  ['company','postcode'].forEach(n=>document.querySelector('[name='+n+']').required=b);}}
document.querySelectorAll('input[name=client_type]').forEach(r=>r.onchange=toggleType);
document.getElementById('bf').onsubmit=e=>{{if(sel.length!==need){{e.preventDefault();
  alert('Выберите '+need+(need>1?' даты в календаре (минимум 14 дней между ними).':' дату в календаре.'));}}}};
fillOpt();toggleType();
</script>
</body></html>"""


def _numr_campaign_html(taken: set[str], error: str = "") -> str:
    """Afgeschermde maatwerkpagina voor de NUMR-campagne."""
    campaign = config.AD_FORMATS["numr_campaign"]
    option = config.ad_option("numr_campaign", "std") or {"price": "299.00"}
    details = "".join(
        f"<li>{html_lib.escape(item)}</li>" for item in campaign["details"]
    )
    terms_html = (
        f"<p><b>Opdrachtnemer:</b><br>{config.ad_company_block_html()}</p>"
        + "".join(
            f"<h5>{html_lib.escape(title)}</h5><p>{html_lib.escape(body)}</p>"
            for title, body in config.AD_TERMS
        )
    )
    err = f'<div class="numr-error">{html_lib.escape(error)}</div>' if error else ""
    cal = _calendar_html(taken)
    return f"""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>NUMR-campagne — podslushano.nl</title>
<link rel="stylesheet" href="/ads-static/assets/index-BJrffRbQ.css">
<style>
body{{background:#f5f1ec;color:#181718}}.numr-shell{{max-width:1040px;margin:auto;padding:24px 16px 64px}}
.numr-top{{display:flex;justify-content:space-between;align-items:center;padding:10px 2px 24px;font-weight:850}}
.numr-label{{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#f47446}}
.numr-card{{display:grid;grid-template-columns:1.1fr .9fr;background:#fff;border:1px solid #ddd5ce;border-radius:30px;overflow:hidden;box-shadow:0 22px 60px #3a251414}}
.numr-copy{{padding:clamp(28px,5vw,58px)}}.numr-copy h1{{font-size:clamp(42px,7vw,76px);line-height:.96;letter-spacing:-.065em;margin:12px 0 20px;max-width:720px}}
.numr-lead{{color:#6d655f;font-size:17px;max-width:650px}}.numr-copy ul{{padding-left:20px;margin:26px 0 0}}.numr-copy li{{margin:10px 0}}
.numr-price{{background:#f47446;color:#fff;padding:clamp(28px,5vw,58px);display:flex;flex-direction:column;justify-content:space-between;min-height:470px}}
.numr-price b{{font-size:clamp(64px,10vw,112px);line-height:.9;letter-spacing:-.07em}}.numr-price span{{font-size:14px;opacity:.86}}.numr-price p{{font-size:22px;line-height:1.2;margin:0}}
.numr-book,.numr-materials{{background:#fff;border:1px solid #ddd5ce;border-radius:30px;margin-top:26px;padding:clamp(22px,5vw,48px)}}
.numr-book h2{{font-size:clamp(34px,5vw,52px);letter-spacing:-.045em;margin:0 0 8px}}.numr-intro{{color:#6d655f;margin:0 0 24px}}
.numr-materials h2{{font-size:clamp(30px,4.5vw,46px);letter-spacing:-.04em;margin:0 0 8px}}.numr-materials ul{{display:grid;grid-template-columns:1fr 1fr;gap:9px 28px;padding-left:20px;margin:22px 0}}.numr-materials li{{padding-left:3px}}.numr-materials .numr-note{{margin:18px 0 0}}
.numr-book label{{display:block;font-weight:750;margin:17px 0 7px}}.numr-book input{{width:100%;border:1px solid #d8d0c9;border-radius:13px;padding:13px 14px;font:inherit}}
.numr-two{{display:grid;grid-template-columns:1fr 1fr;gap:14px}}.numr-seg{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}
.numr-seg label{{margin:0;border:1px solid #d8d0c9;border-radius:13px;padding:13px;text-align:center;cursor:pointer}}.numr-seg input{{width:auto;margin-right:8px}}
.numr-note{{font-size:13px;color:#766e68;margin-top:9px}}.numr-summary{{background:#fff1ea;border-radius:14px;padding:15px 16px;margin-top:18px;font-weight:750}}
.numr-error{{background:#fde8e8;color:#9e2930;border-radius:13px;padding:13px 15px;margin:16px 0}}
.numr-book button{{width:100%;border:0;border-radius:999px;background:#181718;color:#fff;padding:16px 20px;margin-top:20px;font-size:16px;font-weight:850;cursor:pointer}}
.numr-book details{{border:1px solid #ddd5ce;border-radius:14px;padding:10px 14px;margin-top:18px}}.numr-book summary{{cursor:pointer;font-weight:750}}
.numr-book .chk{{display:flex;gap:10px;align-items:flex-start;font-weight:500}}.numr-book .chk input{{width:auto;margin-top:4px}}
.numr-book .cal{{display:grid;grid-template-columns:repeat(3,1fr);gap:18px;margin-top:10px}}.numr-book .days{{display:grid;grid-template-columns:repeat(7,1fr);gap:4px}}
.numr-book .mon h4{{text-align:center;margin:0 0 8px}}.numr-book .dh{{font-size:11px;color:#827a74;text-align:center}}.numr-book .d{{aspect-ratio:1;display:grid;place-items:center;border-radius:8px;font-size:13px}}
.numr-book .d.off{{color:#ccc4bd}}.numr-book .d.taken{{background:#eee9e4;color:#b8aea6;text-decoration:line-through}}.numr-book .d.free{{background:#e5f3ea;border:1px solid #b8ddc5;cursor:pointer}}.numr-book .d.sel{{background:#f47446;color:#fff;border-color:#f47446}}
.numr-legend{{display:flex;gap:16px;flex-wrap:wrap;color:#766e68;font-size:13px;margin-top:10px}}.numr-legend i{{display:inline-block;width:13px;height:13px;border-radius:4px;margin-right:5px;vertical-align:-2px}}
@media(max-width:760px){{.numr-card{{grid-template-columns:1fr}}.numr-price{{min-height:260px}}.numr-two,.numr-materials ul{{grid-template-columns:1fr}}.numr-book .cal{{grid-template-columns:1fr}}}}
body.numr-private .pnl-language-switcher{{display:none!important}}
</style><script src="/ads-static/i18n.js" defer></script></head><body class="numr-private"><main class="numr-shell">
<div class="numr-top"><span>podslushano.nl</span><span class="numr-label">Campagnevoorstel</span></div>
<section class="numr-card"><div class="numr-copy"><p class="numr-label">Exclusief maatwerkpakket</p>
<h1>Campagne van 2 maanden</h1><p class="numr-lead">{html_lib.escape(campaign['lead'])}</p><ul>{details}</ul></div>
<aside class="numr-price"><div><span>Totale campagneprijs<br>inclusief 21% btw</span></div><b>€299</b><p>2 maanden<br>4 Reels · 12 Stories</p></aside></section>

<section class="numr-materials"><p class="numr-label">Na de betaling</p><h2>Benodigde materialen</h2>
<p class="numr-intro">Om de Reels en Stories te maken, ontvangen we graag de beschikbare bronmaterialen en informatie:</p>
<ul><li>logo en huisstijlbestanden</li><li>links naar de App Store en Google Play</li><li>screenshots van de app</li><li>foto's, video's en animaties</li><li>toegang tot een testaccount (indien nodig)</li><li>belangrijkste functies, feiten en voordelen</li><li>links en call-to-action die gepromoot moeten worden</li><li>eventuele verplichte teksten of voorwaarden</li></ul>
<p class="numr-note">Deze materialen hoeven niet op deze pagina te worden geüpload. Na de betaling nemen we contact op en spreken we af hoe jullie alles het gemakkelijkst kunnen aanleveren. Voor publicatie sturen we de content ter controle van de feitelijke informatie.</p></section>

<section class="numr-book"><p class="numr-label">Boeking en betaling</p><h2>Plan de campagne</h2>
<p class="numr-intro">Kies vier publicatiedata, vul de factuurgegevens in en rond de betaling veilig online af.</p>{err}
<form method="post" action="/ads/numr/book?lang=nl" id="numrForm">
<input type="hidden" name="dates" id="numrDates"><input type="hidden" name="fmt" value="numr_campaign"><input type="hidden" name="opt" value="std">
<label>Kies 4 publicatiedata</label>{cal}
<div class="numr-legend"><span><i style="background:#e5f3ea;border:1px solid #b8ddc5"></i>beschikbaar</span><span><i style="background:#eee9e4"></i>bezet</span><span><i style="background:#f47446"></i>gekozen</span></div>
<p class="numr-note">Tussen twee publicaties zitten minimaal 14 dagen.</p>

<label>Wie betaalt?</label><div class="numr-seg">
<label><input type="radio" name="client_type" value="business" checked>Bedrijf</label>
<label><input type="radio" name="client_type" value="person">Particulier</label></div>
<p class="numr-note">Vul de factuurgegevens met Latijnse letters in, zoals ze officieel geregistreerd staan.</p>

<div id="numrBusiness"><label>Bedrijfsnaam</label><input name="company" autocomplete="organization" placeholder="NUMR" required>
<div class="numr-two"><div><label>Btw-nummer (optioneel)</label><input name="btw" placeholder="NL000000000B00"></div><div><label>KVK-nummer (optioneel)</label><input name="kvk" placeholder="12345678"></div></div></div>
<div id="numrPerson" hidden><label>Voor- en achternaam</label><input name="buyer_name" autocomplete="name"></div>
<div class="numr-two"><div><label>Adres</label><input name="address" autocomplete="street-address" required></div><div><label>Postcode</label><input name="postcode" autocomplete="postal-code" required></div></div>
<div class="numr-two"><div><label>E-mailadres voor de factuur</label><input type="email" name="email" autocomplete="email" required></div><div><label>Telefoonnummer (optioneel)</label><input name="phone" autocomplete="tel"></div></div>

<div class="numr-summary" id="numrSummary">Campagne van 2 maanden · kies 4 data · €{option['price']}</div>
<details><summary>Samenwerkingsvoorwaarden</summary>{terms_html}</details>
<label class="chk"><input type="checkbox" name="terms" required><span>Ik heb de samenwerkingsvoorwaarden gelezen en ga ermee akkoord. De betaling geldt als volledige aanvaarding.</span></label>
<button type="submit">Betaal €299 →</button><p class="numr-note">100% vooruitbetaling · 21% btw inbegrepen. De data worden pas na een geslaagde betaling vastgelegd.</p>
</form></section></main>
<script>
(function(){{
  const selected=[];const dateInput=document.getElementById('numrDates');const summary=document.getElementById('numrSummary');
  function render(){{dateInput.value=selected.join(',');summary.textContent='Campagne van 2 maanden · '+(selected.length?selected.join(' · '):'kies 4 data')+' · €299.00';}}
  document.querySelectorAll('.d.free').forEach(function(cell){{cell.addEventListener('click',function(){{
    const value=cell.dataset.date;const index=selected.indexOf(value);
    if(index>=0){{selected.splice(index,1);cell.classList.remove('sel');render();return;}}
    if(selected.length>=4){{alert('Kies precies vier publicatiedata. Verwijder eerst een gekozen datum.');return;}}
    const candidate=new Date(value+'T12:00:00');
    if(selected.some(function(item){{return Math.abs(candidate-new Date(item+'T12:00:00'))/86400000<14;}})){{alert('Tussen twee publicaties moeten minimaal 14 dagen zitten.');return;}}
    selected.push(value);selected.sort();cell.classList.add('sel');render();
  }});}});
  document.querySelectorAll('input[name="client_type"]').forEach(function(radio){{radio.addEventListener('change',function(){{
    if(!radio.checked)return;const business=radio.value==='business';document.getElementById('numrBusiness').hidden=!business;document.getElementById('numrPerson').hidden=business;
    document.querySelector('[name="company"]').required=business;document.querySelector('[name="postcode"]').required=business;document.querySelector('[name="buyer_name"]').required=!business;
  }});}});
  document.getElementById('numrForm').addEventListener('submit',function(event){{if(selected.length!==4){{event.preventDefault();alert('Kies vier publicatiedata.');}}}});render();
}})();
</script></body></html>"""


_ADS_SITE_DIR = Path(__file__).resolve().parent.parent / "static" / "ads-site"


def _find_ads_promo_bundle() -> Path | None:
    """Find the generated storefront chunk that contains the ad formats."""
    for path in (_ADS_SITE_DIR / "assets").glob("page-*.js"):
        try:
            if 'badge:"−€30 · 7 дней"' in path.read_text(encoding="utf-8"):
                return path
        except OSError:
            continue
    return None


_ADS_PROMO_BUNDLE = _find_ads_promo_bundle()


def _ads_promo_bundle_source(now: datetime | None = None) -> str:
    """Return the storefront bundle with the promotion state fixed server-side.

    The exported storefront was built with the temporary €150 promotion baked
    into its React state. Once the deadline passes, change that state before it
    reaches the browser so React cannot restore the stale promotional price.
    """
    if _ADS_PROMO_BUNDLE is None:
        raise FileNotFoundError("Ads promotion bundle was not found")
    source = _ADS_PROMO_BUNDLE.read_text(encoding="utf-8")
    if config.ad_promotion_active(now):
        return source
    replacements = {
        'badge:"−€30 · 7 дней"': 'badge:""',
        'price:150,originalPrice:180': 'price:180',
        'className:"product-card "+("promo"===e?"sale-card":"")':
            'className:"product-card "',
        'className:"modal-price "+("promo"===x?"sale-modal-price":"")':
            'className:"modal-price "',
    }
    for old, new in replacements.items():
        source = source.replace(old, new)
    return source


async def _ads_promo_bundle_asset(request: web.Request) -> web.Response:
    """Serve the generated storefront state using the server's promo clock."""
    return web.Response(
        text=_ads_promo_bundle_source(),
        content_type="application/javascript",
        charset="utf-8",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _ads_site_page(filename: str) -> web.FileResponse:
    """Serve the redesigned booking flow from the Railway /ads URL."""
    return web.FileResponse(_ADS_SITE_DIR / filename, headers={
        "Cache-Control": "no-cache",
        "X-Content-Type-Options": "nosniff",
    })


async def _ads(request: web.Request) -> web.StreamResponse:
    """Страница рекламы с серверным ограничителем срока акции.

    Сборка витрины статическая, поэтому после дедлайна добавляем маленький
    runtime-guard: он убирает акционные плашки и возвращает €180 даже при
    повторном рендере React. Сумма Mollie независимо проверяется в ad_option().
    """
    page = (_ADS_SITE_DIR / "index.html").read_text(encoding="utf-8")
    promotion_active = config.ad_promotion_active()
    if not promotion_active:
        # Do not ship the expired offer in the server-rendered first screen.
        # The CSS also prevents a flash if React hydrates before its bundle is
        # replaced with the regular €180 state by _ads_promo_bundle_asset().
        page = re.sub(
            r'<button class="sale-banner".*?</button>', "", page,
            count=1, flags=re.DOTALL,
        )
        page = page.replace(
            "</head>",
            "<style>.sale-banner,.sale-strip{display:none!important}</style></head>",
            1,
        )
    deadline = json.dumps(config.AD_PROMO_END_ISO)
    countdown = json.dumps(
        config.ad_promotion_countdown_label(), ensure_ascii=False
    )
    countdown_badge = json.dumps(
        f"−€30 · {config.ad_promotion_countdown_label().lower()}",
        ensure_ascii=False,
    )
    guard = f"""<script>
(function(){{
  var deadline=new Date({deadline});
  var countdown={countdown};
  var countdownBadge={countdown_badge};
  var active=Number.isFinite(deadline.getTime())&&new Date()<=deadline&&countdown;
  function updateCountdown(root){{
    var walker=document.createTreeWalker(root||document.body,NodeFilter.SHOW_TEXT);
    var node;
    while(node=walker.nextNode()){{
      if(!node.nodeValue)continue;
      if(node.nodeValue.indexOf('Только 7 дней')>=0){{
        node.nodeValue=node.nodeValue.replace(/Только 7 дней/g,countdown);
      }}
      if(node.nodeValue.indexOf('−€30 · 7 дней')>=0){{
        node.nodeValue=node.nodeValue.replace(/−€30 · 7 дней/g,countdownBadge);
      }}
    }}
  }}
  function restore(root){{
    (root||document).querySelectorAll('.sale-banner,.sale-strip').forEach(function(x){{x.remove();}});
    (root||document).querySelectorAll('.sale-card').forEach(function(x){{x.classList.remove('sale-card');}});
    var walker=document.createTreeWalker(root||document.body,NodeFilter.SHOW_TEXT);
    var node;
    while(node=walker.nextNode()){{
      if(node.nodeValue&&node.nodeValue.indexOf('€150')>=0){{
        node.nodeValue=node.nodeValue.replace(/€150(?:\\.00)?/g,'€180');
      }}
      if(node.nodeValue&&node.nodeValue.indexOf('−€30')>=0&&node.parentElement){{
        node.parentElement.remove();
      }}
    }}
    (root||document).querySelectorAll('s').forEach(function(x){{
      if((x.textContent||'').indexOf('€180')>=0)x.remove();
    }});
  }}
  document.addEventListener('DOMContentLoaded',function(){{
    if(active)updateCountdown(document);else restore(document);
    new MutationObserver(function(list){{
      list.forEach(function(change){{
        change.addedNodes.forEach(function(node){{
          if(node.nodeType===1){{
            if(active)updateCountdown(node);else restore(node);
          }}
        }});
      }});
    }}).observe(document.body,{{childList:true,subtree:true}});
  }});
}})();
</script>"""
    page = page.replace("</body>", guard + "</body>")
    return web.Response(
        text=page, content_type="text/html",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


async def _ads_questions(request: web.Request) -> web.StreamResponse:
    return _ads_site_page("questions.html")


async def _ads_payment_success(request: web.Request) -> web.Response:
    """Verify the Mollie result before showing the final payment state."""
    from database.models import AdBooking
    from handlers.ads import on_ad_payment_paid

    bid = request.query.get("booking_id", "")
    booking = None
    payment = None
    if bid.isdigit():
        async with get_session() as session:
            booking = await session.get(AdBooking, int(bid))
        if booking and booking.payment_id:
            payment = await get_payment(booking.payment_id)

    status = (payment or {}).get("status")
    if status == "paid" and booking:
        try:
            await on_ad_payment_paid(request.app["bot"], booking.payment_id, payment)
        except Exception as exc:  # final page must remain available
            log.warning("Не обработал рекламную оплату на return URL: %s", exc)
        icon, eyebrow = "✓", "Оплата подтверждена"
        title = "Спасибо за оплату!"
        text = ("Дата закреплена за вами. Оплаченная фактура будет отправлена "
                "на e-mail, указанный при оформлении.")
    elif status in ("failed", "canceled", "expired"):
        icon, eyebrow = "!", "Оплата не завершена"
        title = "Платёж не прошёл"
        text = "Деньги не списаны, дата не закреплена. Вернитесь и попробуйте ещё раз."
    else:
        icon, eyebrow = "…", "Проверяем платёж"
        title = "Оплата обрабатывается"
        text = ("Платёж ещё подтверждается. Обновите эту страницу через "
                "несколько секунд.")

    is_numr = bool(booking and booking.fmt == "numr_campaign")
    if is_numr:
        nl_copy = {
            "Оплата подтверждена": "Betaling bevestigd",
            "Спасибо за оплату!": "Bedankt voor uw betaling!",
            "Дата закреплена за вами. Оплаченная фактура будет отправлена на e-mail, указанный при оформлении.":
                "De gekozen data zijn vastgelegd. De betaalde factuur wordt naar het opgegeven e-mailadres gestuurd.",
            "Оплата не завершена": "Betaling niet voltooid",
            "Платёж не прошёл": "De betaling is mislukt",
            "Деньги не списаны, дата не закреплена. Вернитесь и попробуйте ещё раз.":
                "Er is niets afgeschreven en de data zijn niet vastgelegd. Ga terug en probeer het opnieuw.",
            "Проверяем платёж": "Betaling controleren",
            "Оплата обрабатывается": "Betaling wordt verwerkt",
            "Платёж ещё подтверждается. Обновите эту страницу через несколько секунд.":
                "De betaling wordt nog bevestigd. Vernieuw deze pagina over enkele seconden.",
        }
        eyebrow, title, text = nl_copy.get(eyebrow, eyebrow), nl_copy.get(title, title), nl_copy.get(text, text)
    lang = "nl" if is_numr else "ru"
    back_href = "/ads/numr" if is_numr else "/ads"
    back_label = "Terug naar de campagne" if is_numr else "Вернуться на рекламную страницу"
    questions_label = "Vragen?" if is_numr else "Есть вопросы?"

    page = f"""<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{title} — podslushano.nl</title>
<link rel="stylesheet" href="/ads-static/assets/index-BJrffRbQ.css">\n<script src="/ads-static/i18n.js" defer></script></head>
<body><main class="standalone-shell"><div class="standalone-top">
<span>podslushano.nl</span></div><section class="success payment-success-page">
<div class="success-icon">{icon}</div><p class="eyebrow">{eyebrow}</p>
<h1>{title}</h1><p>{text}</p><div class="success-actions">
<a class="primary" href="{back_href}">{back_label}</a>
<a class="secondary" href="/ads/questions">{questions_label}</a>
</div></section></main></body></html>"""
    return web.Response(
        text=page, content_type="text/html",
        headers={"Cache-Control": "no-store"})


async def _ads_availability(request: web.Request) -> web.Response:
    from handlers.ads import _taken
    return web.json_response(
        {"taken": sorted(await _taken())},
        headers={"Cache-Control": "no-store"},
    )


async def _ads_book(request: web.Request) -> web.Response:
    from handlers.ads import book_and_pay, _taken
    data = await request.post()
    fields = {k: (data.get(k) or "").strip() for k in (
        "email", "buyer_name", "company", "btw", "kvk", "address", "postcode", "phone")}
    fields["client_type"] = data.get("client_type")
    fields["terms"] = bool(data.get("terms"))
    fields["addon"] = bool(data.get("addon"))
    dates = [s.strip() for s in (data.get("dates") or "").split(",") if s.strip()]
    checkout, err = await book_and_pay(
        (data.get("fmt") or "").strip(), (data.get("opt") or "").strip(),
        dates, fields)
    # The redesigned /ads modal submits via fetch. Return an actionable JSON
    # error without replacing the entire page (and losing the Q4 discount).
    wants_json = "application/json" in request.headers.get("Accept", "")
    if checkout:
        if wants_json:
            return web.json_response(
                {"ok": True, "checkout_url": checkout},
                headers={"Cache-Control": "no-store"},
            )
        # Mollie refuses to render inside embedded frames. Instead of returning
        # a bare 302 (which produces "content blocked" in those browsers), show
        # a short hand-off page that escapes the frame and includes a reliable
        # new-tab fallback.
        checkout_href = html_lib.escape(checkout, quote=True)
        checkout_json = json.dumps(checkout)
        page = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Переход к оплате — podslushano.nl</title>
<link rel="stylesheet" href="/ads-static/assets/index-BJrffRbQ.css">\n<script src="/ads-static/i18n.js" defer></script></head>
<body><main class="standalone-shell"><div class="standalone-top">
<span>podslushano.nl</span></div><section class="success payment-success-page">
<div class="success-icon">↗</div><p class="eyebrow">Безопасная оплата</p>
<h1>Открываем оплату</h1><p>Платёжная страница откроется отдельно.</p>
<div class="success-actions"><a class="primary" href="{checkout_href}"
target="_blank" rel="noopener">Открыть оплату</a>
<a class="secondary" href="/ads">Вернуться назад</a></div>
</section></main><script>
(function(){{
  var url={checkout_json};
  try {{
    if (window.top && window.top !== window.self) window.top.location.href=url;
    else window.location.replace(url);
  }} catch (e) {{}}
}})();
</script></body></html>"""
        return web.Response(
            text=page, content_type="text/html",
            headers={"Cache-Control": "no-store"})
    message = err or "Не удалось оформить бронь."
    if wants_json:
        return web.json_response(
            {"ok": False, "error": message},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    # Non-JavaScript fallback: never send the retired tariff selector after
    # a failed checkout. Customers should not be offered undiscounted prices.
    safe_message = html_lib.escape(message)
    page = f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Не удалось оформить заказ — Podslushano.nl</title>
<style>body{{margin:0;background:#f5f1e9;color:#202523;font:16px/1.55 system-ui,-apple-system,sans-serif}}
main{{max-width:560px;margin:9vh auto;padding:32px;background:#fff;border:1px solid #e1d8c9;border-radius:24px}}
h1{{font-size:clamp(24px,5vw,36px);line-height:1.15}}p{{color:#5f615f}}
a{{display:inline-block;margin-top:16px;padding:13px 24px;color:#fff;background:#bf7149;border-radius:30px;text-decoration:none;font-weight:700}}
@media(max-width:600px){{main{{margin:20px 12px;padding:25px}}}}</style></head>
<body><main><h1>Не удалось перейти к оплате</h1><p>{safe_message}</p>
<a href="/ads">Вернуться к оформлению</a></main></body></html>"""
    return web.Response(
        text=page, content_type="text/html", status=400,
        headers={"Cache-Control": "no-store"},
    )


async def _ads_numr(request: web.Request) -> web.Response:
    """Private NUMR campaign page with one fixed offer."""
    from handlers.ads import _taken
    if request.query.get("lang") != "nl":
        raise web.HTTPFound(location="/ads/numr?lang=nl")
    return web.Response(
        text=_numr_campaign_html(await _taken()),
        content_type="text/html",
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


async def _ads_numr_book(request: web.Request) -> web.Response:
    """Book the server-controlled NUMR package and hand off to Mollie."""
    from handlers.ads import book_and_pay, _taken
    data = await request.post()
    fields = {k: (data.get(k) or "").strip() for k in (
        "email", "buyer_name", "company", "btw", "kvk", "address", "postcode", "phone")}
    fields["client_type"] = data.get("client_type")
    fields["terms"] = bool(data.get("terms"))
    fields["addon"] = False
    dates = [s.strip() for s in (data.get("dates") or "").split(",") if s.strip()]
    checkout, err = await book_and_pay("numr_campaign", "std", dates, fields)
    if checkout:
        checkout_href = html_lib.escape(checkout, quote=True)
        checkout_json = json.dumps(checkout)
        page = f"""<!doctype html><html lang="nl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Veilige betaling — podslushano.nl</title><link rel="stylesheet" href="/ads-static/assets/index-BJrffRbQ.css"></head>
<body><main class="standalone-shell"><div class="standalone-top"><span>podslushano.nl</span></div>
<section class="success payment-success-page"><div class="success-icon">↗</div><p class="eyebrow">Veilige betaling</p>
<h1>Mollie wordt geopend</h1><p>De betaalpagina wordt afzonderlijk geopend.</p><div class="success-actions">
<a class="primary" href="{checkout_href}" target="_blank" rel="noopener">Open de Mollie-betaling</a>
<a class="secondary" href="/ads/numr">Terug</a></div></section></main>
<script>(function(){{var url={checkout_json};try{{if(window.top&&window.top!==window.self)window.top.location.href=url;else window.location.replace(url);}}catch(e){{}}}})();</script>
</body></html>"""
        return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})
    return web.Response(
        text=_numr_campaign_html(await _taken(), err or "De boeking kon niet worden verwerkt."),
        content_type="text/html", status=400,
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


def _reklama_html(error: str = "") -> str:
    stats = "".join(
        f'<div class="stat"><div class="snum">{html_lib.escape(n)}</div>'
        f'<div class="slbl">{html_lib.escape(l)}</div></div>' for n, l in config.AD_STATS)
    formats = " · ".join(
        html_lib.escape(f["name"])
        for f in config.AD_FORMATS.values()
        if not f.get("private")
    )
    err = f'<div class="err">{html_lib.escape(error)}</div>' if error else ""
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Реклама — podslushano.nl</title><style>{_ADS_CSS}</style>\n<script src="/ads-static/i18n.js" defer></script></head><body>
<div class="wrap">
<h1>Реклама в podslushano.nl</h1>
<div class="sub">Доходим до русскоязычных в Нидерландах — нативно, без рекламного шума</div>
<div class="stats">{stats}</div>
<div class="snote">Данные аудитории на {html_lib.escape(config.AD_STATS_UPDATED)}</div>
<div class="guide"><h2>Что мы можем</h2>
<p>Форматы: {formats}. Подберём под вашу задачу индивидуально — расскажите, что
хотите прорекламировать, и мы пришлём форматы и условия.</p></div>
<div class="book"><h2>Оставить заявку</h2>{err}
<form method="post" action="/reklama/submit">
  <label>Имя</label><input name="name" required>
  <label>Бизнес / проект</label><input name="business" placeholder="Название" required>
  <label>Instagram</label><input name="instagram" placeholder="@username или ссылка">
  <label>Telegram</label><input name="telegram" placeholder="@username или ссылка">
  <div class="note">Укажите хотя бы один — Instagram или Telegram (второй по желанию).</div>
  <label>Что хотите прорекламировать?</label>
  <textarea name="message" rows="3" placeholder="Кратко о задаче"></textarea>
  <button type="submit">Отправить заявку</button>
  <div class="note">Мы свяжемся с вами и пришлём форматы и условия под вашу задачу.</div>
</form></div>
</div>
<script>
document.querySelector('form').onsubmit=function(e){{
  var ig=document.querySelector('[name=instagram]').value.trim();
  var tg=document.querySelector('[name=telegram]').value.trim();
  if(!ig&&!tg){{e.preventDefault();alert('Укажите хотя бы один контакт — Instagram или Telegram.');}}
}};
</script>
</body></html>"""


def _reklama_thanks() -> str:
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Заявка отправлена</title><style>{_ADS_CSS}</style></head><body>
<div class="wrap"><h1>Спасибо! 🙌</h1>
<div class="sub">Заявка получена</div>
<div class="guide"><p>Мы свяжемся с вами в ближайшее время и пришлём форматы и
условия под вашу задачу.</p>
<a class="gcta" href="{config.SITE_URL}">На сайт podslushano.nl →</a></div>
</div></body></html>"""


async def _reklama(request: web.Request) -> web.Response:
    return web.Response(text=_reklama_html(), content_type="text/html")


async def _reklama_submit(request: web.Request) -> web.Response:
    data = await request.post()
    name = (data.get("name") or "").strip()
    business = (data.get("business") or "").strip()
    ig = (data.get("instagram") or "").strip()
    tg = (data.get("telegram") or "").strip()
    message = (data.get("message") or "").strip()
    if not name or not (ig or tg):
        return web.Response(
            text=_reklama_html("Укажите имя и хотя бы один контакт — Instagram или Telegram."),
            content_type="text/html", status=400)
    contact = " · ".join(p for p in (
        f"Instagram: {ig}" if ig else "", f"Telegram: {tg}" if tg else "") if p)
    async with get_session() as session:
        session.add(AdLead(name=name, business=business or None,
                           contact=contact, message=message or None))
        await session.commit()
    bot = request.app["bot"]
    txt = ("📨 <b>Новая заявка на рекламу</b>\n\n"
           f"Имя: {html_lib.escape(name)}\n"
           f"Бизнес: {html_lib.escape(business or '—')}\n"
           f"Контакт: {html_lib.escape(contact)}\n"
           f"Сообщение: {html_lib.escape(message or '—')}")
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, txt)
        except Exception as e:  # noqa: BLE001
            log.warning("Не уведомил админа о заявке: %s", e)
    return web.Response(text=_reklama_thanks(), content_type="text/html")


async def start_webserver(bot) -> web.AppRunner:
    """Запускает веб-сервер на нужном порту (для webhook оплаты и health-check)."""
    # Постеры афиши и фото кабинета с сайта бывают до 8 МБ (по умолчанию aiohttp пускает 1 МБ)
    app = web.Application(client_max_size=10 * 1024 * 1024)
    app["bot"] = bot
    from utils.tg_portal import install_routes as install_telegram_portal
    install_telegram_portal(app)
    from utils.deals_bridge import install_routes as install_deals_bridge
    install_deals_bridge(app)
    from utils.morning_bridge import install_routes as install_morning_routes
    install_morning_routes(app)
    from utils.news_bridge import install_routes as install_news_routes
    install_news_routes(app)
    from am_reviews import install_routes as install_review_routes
    from utils.authors_web import install_routes as install_author_routes
    install_review_routes(app)
    install_author_routes(app)
    from utils.ns_trains import install_routes as install_ns_routes
    install_ns_routes(app)
    from utils.site_api import install_routes as install_site_routes
    install_site_routes(app)
    from utils.afisha_site import install_routes as install_afisha_site_routes
    install_afisha_site_routes(app)
    from utils.newsletter import install_routes as install_newsletter_routes
    install_newsletter_routes(app)
    from utils.waitlist import install_routes as install_waitlist_routes
    install_waitlist_routes(app)
    from utils.savings import install_routes as install_savings_routes
    install_savings_routes(app)
    from handlers.tax_guide import install_routes as install_tax_guide_routes
    install_tax_guide_routes(app)
    from utils.app_api import install_routes as install_app_routes
    install_app_routes(app)
    from utils.app_account import install_routes as install_account_routes
    install_account_routes(app)
    from utils.shop import install_routes as install_shop_routes
    install_shop_routes(app)
    from utils.push import install_routes as install_push_routes
    install_push_routes(app)
    from utils.app_ics import install_routes as install_ics_routes
    install_ics_routes(app)
    from utils.auto_events import install_routes as install_auto_events_routes
    install_auto_events_routes(app)
    from utils.nl_dates import install_routes as install_dates_routes
    install_dates_routes(app)
    from utils.community import install_routes as install_community_routes
    install_community_routes(app)
    from utils.feed import install_routes as install_feed_routes
    install_feed_routes(app)
    from utils.app_geo import install_routes as install_geo_routes
    install_geo_routes(app)
    from utils.billing import install_routes as install_billing_routes
    install_billing_routes(app)
    from utils.items import install_routes as install_items_routes
    install_items_routes(app)
    from utils.app_market import install_routes as install_market_routes
    install_market_routes(app)
    from utils.media import install_routes as install_media_routes
    install_media_routes(app)
    from utils.pulse import install_routes as install_pulse_routes
    install_pulse_routes(app)
    from utils.stories import install_routes as install_stories_routes
    install_stories_routes(app)
    from utils.dm import install_routes as install_dm_routes
    install_dm_routes(app)
    from utils.social import install_routes as install_social_routes
    install_social_routes(app)
    from utils.realtime import install_routes as install_realtime_routes
    install_realtime_routes(app)
    app.router.add_get("/", _health)
    app.router.add_get("/thanks", _thanks)
    app.router.add_get("/privacy", _privacy)
    app.router.add_get("/terms", _terms)
    app.router.add_get("/guide", _guide)
    app.router.add_get("/sp-photo/{sid}", _sp_photo)
    app.router.add_get("/ig-slide/{sid}", _ig_slide)
    app.router.add_get("/api/specialists.json", _api_specialists)
    app.router.add_get("/api/guide.json", _api_guide)
    app.router.add_get("/c/{key}", _contact_page)   # короткая ссылка по slug
    app.router.add_get("/s/{key}", _contact_page)   # короткая ссылка по id
    app.router.add_get("/contact-action/{sid}/{kind}", _contact_action)
    app.router.add_get("/listing-contact/{lid}/{kind}", _listing_contact_action)
    app.router.add_get("/ads", _ads)            # рекламная страница и бронь
    app.router.add_get("/ads/numr", _ads_numr)
    app.router.add_post("/ads/numr/book", _ads_numr_book)
    app.router.add_get("/ads/questions", _ads_questions)
    app.router.add_get("/ads/payment-success", _ads_payment_success)
    app.router.add_get("/ads/availability", _ads_availability)
    app.router.add_get("/api/availability", _ads_availability)
    if _ADS_PROMO_BUNDLE is not None:
        app.router.add_get(
            f"/ads-static/assets/{_ADS_PROMO_BUNDLE.name}",
            _ads_promo_bundle_asset,
        )
    app.router.add_static("/ads-static/", _ADS_SITE_DIR, show_index=False)
    app.router.add_post("/ads/book", _ads_book)  # оформление брони → оплата Mollie
    app.router.add_get("/reklama", _reklama)            # публичная заявка на рекламу (без цен)
    app.router.add_post("/reklama/submit", _reklama_submit)
    app.router.add_get("/allo-walks", allo_web.page)
    app.router.add_get("/allo-walks/success", allo_web.success)
    app.router.add_get("/api/allo-walks", allo_web.api_walks)
    app.router.add_post("/allo-walks/waitlist", allo_web.waitlist)
    app.router.add_post("/allo-walks/book", allo_web.book)
    app.router.add_get("/allo-walks/v2", allo_v2.page)
    app.router.add_get("/allo-walks/v2/return", allo_v2.payment_return)
    app.router.add_get("/api/allo/v2/events", allo_v2.catalog)
    app.router.add_post("/api/allo/v2/book", allo_v2.book)
    app.router.add_post("/api/allo/v2/gift", allo_v2.buy_gift)
    app.router.add_get("/api/allo/v2/orders/{token}", allo_v2.sale_status)
    for path in ("/api/allo/v2/events", "/api/allo/v2/book", "/api/allo/v2/gift",
                 "/api/allo/v2/orders/{token}"):
        app.router.add_route("OPTIONS", path, allo_v2.options)
    # Картинки для писем (логотип, лосёнок, иконки соцсетей) — PNG, чтобы показывались везде
    app.router.add_static("/email-assets/", Path(__file__).resolve().parent.parent / "static" / "email")
    # Веб-превью мобильного приложения podslushano (сборка mobile/: npm run export:bot)
    app_dir = Path(__file__).resolve().parent.parent / "static" / "app"
    if app_dir.is_dir():
        app.router.add_static("/app/_expo/", app_dir / "_expo")
        app.router.add_static("/app/assets/", app_dir / "assets")

        async def _app_page(request: web.Request) -> web.StreamResponse:
            name = request.match_info.get("tail", "")
            f = app_dir / name
            if name and "/" not in name and f.is_file():
                return web.FileResponse(f)
            return web.FileResponse(app_dir / "index.html", headers={"Cache-Control": "no-cache"})

        app.router.add_get("/app", _app_page)
        app.router.add_get("/app/{tail:.*}", _app_page)
    app.router.add_static("/allo-assets/", Path(__file__).resolve().parent.parent / "assets" / "allo")
    app.router.add_static("/allo-fonts/", Path(__file__).resolve().parent.parent / "assets" / "fonts")
    app.router.add_post("/mollie-webhook", _mollie_webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.PORT)
    await site.start()
    log.info("Веб-сервер запущен на порту %s", config.PORT)
    return runner
