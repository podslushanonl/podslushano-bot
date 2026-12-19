"""Практические справки сайта: проверка ответа Claude, HTML, очередь тем, публикация и обновление."""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import config
from database.models import Base, SiteGuide
from utils import site_guides

LONG = "Это подробный абзац о том, как всё устроено и что нужно сделать читателю шаг за шагом. " * 16


def guide_json(sections=6, faq=5, steps=True):
    secs = []
    for i in range(sections):
        blocks = [["p", f"**Важно** {LONG}"], ["list", ["пункт один", "пункт два"]], ["tip", "Совет <b>с тегом</b>"]]
        if i == 1 and steps:
            blocks.append(["steps", [{"t": "Запишитесь", "d": "На сайте gemeente."}, {"t": "Придите", "d": "С паспортом."}]])
        if i == 2:
            blocks += [["check", ["Паспорт", "Договор аренды"]],
                       ["table", {"head": ["Что", "Срок"], "rows": [["BSN", "сразу"], ["DigiD", "5 дней", "лишнее"]]}],
                       ["bogus", "x"]]
        secs.append({"h": f"Раздел {i + 1}", "blocks": blocks})
    return {
        "title": "Как получить BSN в Нидерландах в 2026 году",
        "lead": "Пошагово: где оформить BSN, какие документы нужны и сколько ждать.",
        "summary": [["Где", "В gemeente"], ["Срок", "1–2 недели"]],
        "sections": secs,
        "faq": [{"q": f"Вопрос {i}?", "a": "Ответ на вопрос в двух предложениях. Ещё одно."} for i in range(faq)],
        "sources": [{"t": "Rijksoverheid", "url": "https://www.rijksoverheid.nl/bsn"},
                    {"t": "плохая", "url": "javascript:alert(1)"}],
    }


class ValidateTests(unittest.TestCase):
    def test_valid_guide_is_cleaned(self):
        g = site_guides.validate(guide_json())
        self.assertIsNotNone(g)
        self.assertEqual(len(g["sections"]), 6)
        table = [b for b in g["sections"][2]["blocks"] if b[0] == "table"][0][1]
        self.assertEqual(table["rows"][1], ["DigiD", "5 дней"])  # лишняя ячейка отрезана
        self.assertNotIn("bogus", [b[0] for s in g["sections"] for b in s["blocks"]])
        self.assertEqual([x["url"] for x in g["sources"]], ["https://www.rijksoverheid.nl/bsn"])

    def test_incomplete_guides_are_rejected(self):
        self.assertIsNone(site_guides.validate(guide_json(sections=3)))
        self.assertIsNone(site_guides.validate(guide_json(faq=2)))
        self.assertIsNone(site_guides.validate(guide_json(steps=False)))
        self.assertIsNone(site_guides.validate(guide_json(), min_words=100000))
        self.assertIsNone(site_guides.validate("text"))

    def test_web_search_citations_are_removed_before_html_and_excerpt(self):
        data = guide_json()
        data["lead"] = '<cite index="4-1:3,4-5">Как оформить документ.</cite>'
        data["sections"][0]["blocks"][0][1] = (
            '<cite index="1-1">**Важно**\n' + LONG + '</cite>'
        )
        data["sections"][2]["blocks"][-2][1]["rows"][0][1] = "<cite index='2-4'>5 дней</cite>"
        data["faq"][0]["a"] = '<cite index="2-5">Принесите паспорт.</cite>'
        guide = site_guides.validate(data)

        self.assertEqual(guide["lead"], "Как оформить документ.")
        self.assertEqual(guide["faq"][0]["a"], "Принесите паспорт.")
        h = site_guides.build_html(guide)
        self.assertIn("<strong>Важно</strong>", h)
        self.assertIn("<td>5 дней</td>", h)
        self.assertIn('href="https://www.rijksoverheid.nl/bsn"', h)
        self.assertNotIn("&lt;cite", h)
        self.assertNotIn("&lt;/cite", h)

    def test_html(self):
        h = site_guides.build_html(site_guides.validate(guide_json()), datetime(2026, 10, 21, 12, 0))
        self.assertTrue(h.startswith("<!-- wp:html -->"))
        for part in ('class="pg-sum"', 'class="pg-toc"', '<a href="#pg-1">', '<h2 id="pg-1">', 'class="pg-steps"',
                     'class="pg-check"', 'class="pg-table"', 'class="pg-note pg-tip"', 'class="pg-faq-i"',
                     'href="https://www.rijksoverheid.nl/bsn"', "Обновлено 21 октября 2026", "<strong>Важно</strong>"):
            self.assertIn(part, h)
        self.assertNotIn("<b>с тегом</b>", h)  # текст от модели экранируется
        self.assertIn("&lt;b&gt;с тегом&lt;/b&gt;", h)


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(self.tmp.name) / 't.db'}")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.patches = [
            patch.object(site_guides, "get_session", self.sessions),
            patch.object(site_guides, "TOPICS", [("bsn", "Как получить BSN"), ("digid", "Как получить DigiD")]),
            patch.object(site_guides, "_category_id", 7),
            patch.object(config, "ADMIN_IDS", [111]),
            patch.object(config, "SITE_GUIDES_INTERVAL", 8 * 3600),
            patch.object(config, "SITE_GUIDES_REFRESH_DAYS", 120),
        ]
        for p in self.patches:
            p.start()
        self.write = patch.object(site_guides, "write_guide", AsyncMock(return_value=site_guides.validate(guide_json())))
        self.write.start()
        self.bot = SimpleNamespace(send_message=AsyncMock())

    async def asyncTearDown(self):
        self.write.stop()
        for p in self.patches:
            p.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def rows(self):
        async with self.sessions() as s:
            return {g.key: g for g in (await s.scalars(select(SiteGuide))).all()}

    async def test_publishes_topics_in_order_once_per_interval(self):
        create = AsyncMock(return_value=({"id": 5, "link": "https://site/bsn/"}, ""))
        with patch.object(site_guides.wp, "create_post", create):
            now = site_guides._now()   # время попытки пишется по настоящим часам
            await site_guides.run_once(self.bot, now)
            await site_guides.run_once(self.bot, now + timedelta(hours=2))   # интервал не прошёл
            self.assertEqual(create.await_count, 1)
            await site_guides.run_once(self.bot, now + timedelta(hours=9))
        self.assertEqual(create.await_count, 2)
        args, kw = create.await_args_list[0]
        self.assertEqual(args[0], "Как получить BSN в Нидерландах в 2026 году")
        self.assertEqual(kw["category_ids"], [7])
        self.assertTrue(kw["slug"].startswith("kak-poluchit-bsn"))
        rows = await self.rows()
        self.assertEqual(rows["bsn"].status, "published")
        self.assertEqual(rows["bsn"].wp_post_id, 5)
        self.bot.send_message.assert_awaited()

    async def test_failed_topic_retried_next_day_and_stale_guide_refreshed(self):
        now = datetime(2026, 10, 21, 10)
        async with self.sessions() as s:
            s.add(SiteGuide(key="bsn", query="Как получить BSN", status="failed", tried_at=now - timedelta(hours=10)))
            s.add(SiteGuide(key="digid", query="Как получить DigiD", status="published", wp_post_id=9,
                            wp_link="https://site/digid/", updated_at=now - timedelta(days=200),
                            tried_at=now - timedelta(days=200)))
            await s.commit()
        job = await site_guides.next_job(now)
        self.assertEqual(job[0], "digid")   # BSN упал меньше суток назад — сначала обновление старой справки
        update = AsyncMock(return_value=({"id": 9}, ""))
        with patch.object(site_guides.wp, "update_post", update):
            self.assertTrue(await site_guides.publish(self.bot, *job))
        self.assertEqual(update.await_args.args[0], 9)
        self.assertIn("title", update.await_args.kwargs)
        rows = await self.rows()
        self.assertEqual(rows["digid"].updated_at.date(), datetime.now().date())
        job = await site_guides.next_job(now + timedelta(days=1))
        self.assertEqual(job[0], "bsn")

    async def test_failed_refresh_keeps_guide_stale_and_suggested_topic_retried(self):
        now = datetime(2026, 10, 21, 10)
        async with self.sessions() as s:
            for k in ("bsn", "digid"):
                s.add(SiteGuide(key=k, query=k, status="published", wp_post_id=1, updated_at=now, tried_at=now))
            s.add(SiteGuide(key="vog", query="Как получить VOG", status="failed", tried_at=now - timedelta(days=2)))
            s.add(SiteGuide(key="old", query="Старая", status="published", wp_post_id=3,
                            updated_at=now - timedelta(days=300), tried_at=now - timedelta(days=300)))
            await s.commit()
        self.assertEqual((await site_guides.next_job(now))[0], "vog")   # предложенная тема повторяется
        self.write.stop()
        with patch.object(site_guides, "write_guide", AsyncMock(return_value=None)):
            await site_guides.publish(self.bot, "vog", "Как получить VOG", None)
            await site_guides.publish(self.bot, "old", "Старая", (await self.rows())["old"])
        self.write.start()
        old = (await self.rows())["old"]
        self.assertEqual(old.status, "published")
        self.assertLess(old.updated_at, now - timedelta(days=200))   # срок свежести не сдвинулся
        later = site_guides._now() + timedelta(days=2)
        job = await site_guides.next_job(later)
        self.assertIn(job[0], ("vog", "old"))

    async def test_bad_answer_is_recorded_as_failed(self):
        self.write.stop()
        with patch.object(site_guides, "write_guide", AsyncMock(return_value=None)):
            self.assertFalse(await site_guides.publish(self.bot, "bsn", "Как получить BSN", None))
        self.write.start()
        self.assertEqual((await self.rows())["bsn"].status, "failed")

    async def test_new_topic_suggested_when_list_done(self):
        now = datetime(2026, 10, 21, 10)
        async with self.sessions() as s:
            for k in ("bsn", "digid"):
                s.add(SiteGuide(key=k, query=k, status="published", wp_post_id=1, updated_at=now))
            await s.commit()
        with patch.object(site_guides, "suggest_topic", AsyncMock(return_value=("vog", "Как получить VOG"))):
            self.assertEqual(await site_guides.next_job(now), ("vog", "Как получить VOG", None))
        with patch.object(site_guides, "suggest_topic", AsyncMock(return_value=("bsn", "дубль"))):
            self.assertIsNone(await site_guides.next_job(now))



class ManualGuideTests(RunTests):
    """/guide_write <тема>: справка только по команде админа, автоматика выключена."""

    def msg(self, args):
        return SimpleNamespace(bot=self.bot, chat=SimpleNamespace(id=111), answer=AsyncMock()), \
            SimpleNamespace(args=args)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.create = patch.object(site_guides.wp, "create_post",
                                   AsyncMock(return_value=({"id": 55, "link": "https://site/sprav"}, "")))
        self.update = patch.object(site_guides.wp, "update_post", AsyncMock(return_value=({"id": 55}, "")))
        for p in (self.create, self.update,
                  patch.object(site_guides.wp, "wp_enabled", return_value=True),
                  patch.object(site_guides, "ai_enabled", return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    async def run_command(self, args):
        message, command = self.msg(args)
        tasks = []
        with patch.object(site_guides.asyncio, "create_task", side_effect=lambda c: tasks.append(c)):
            await site_guides.guide_write(message, command)
        for c in tasks:
            await c
        return message

    def test_automatic_guides_off_by_default(self):
        # Отдельный процесс без этих переменных: перезагрузка config здесь сбила бы другие тесты
        import os
        import subprocess
        import sys
        env = {k: v for k, v in os.environ.items()
               if k not in ("SITE_GUIDES_ENABLED", "GOOD_NEWS_ENABLED", "TG_CATALOG_TRANSLATE")}
        env.setdefault("BOT_TOKEN", "123456:test")
        out = subprocess.run(
            [sys.executable, "-c", "import config; print(config.SITE_GUIDES_ENABLED, config.GOOD_NEWS_ENABLED,"
                                   " config.TG_CATALOG_TRANSLATE)"],
            cwd=str(Path(__file__).resolve().parent.parent), env=env, capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.split(), ["False", "False", "False"])

    async def test_command_writes_and_publishes_topic(self):
        topic = "Что меняется с 1 января 2027 года для жителей Нидерландов"
        message = await self.run_command(topic)
        site_guides.write_guide.assert_awaited_once_with(topic)
        self.assertIn("2–5 минут", message.answer.await_args.args[0])
        rows = await self.rows()
        key = site_guides.topic_key(topic)
        self.assertEqual(key, "chto-menyaetsya-s-1-yanvarya-2027-goda-dlya-zhiteley-niderlandov")
        self.assertEqual((rows[key].status, rows[key].wp_post_id), ("published", 55))
        self.assertIn("https://site/sprav", self.bot.send_message.await_args.args[1])  # ссылка админам

    async def test_same_topic_again_updates_instead_of_duplicate(self):
        topic = "Что меняется с 1 января 2027 года для жителей Нидерландов"
        await self.run_command(topic)
        await self.run_command(topic)
        site_guides.wp.create_post.assert_awaited_once()
        site_guides.wp.update_post.assert_awaited_once()

    async def test_short_or_empty_topic_shows_help_and_spends_nothing(self):
        for args in (None, "", "BSN"):
            message = await self.run_command(args)
            self.assertIn("/guide_write Что меняется", message.answer.await_args.args[0])
        site_guides.write_guide.assert_not_awaited()

    async def test_failure_is_reported(self):
        site_guides.write_guide.return_value = None
        message = await self.run_command("Новые правила аренды жилья с 2027 года")
        self.assertIn("не удалось", self.bot.send_message.await_args.args[1])
        self.assertEqual(message.answer.await_count, 1)

    async def test_second_request_while_writing_is_refused(self):
        await site_guides._MANUAL_LOCK.acquire()
        try:
            message = await self.run_command("Новые правила аренды жилья с 2027 года")
        finally:
            site_guides._MANUAL_LOCK.release()
        self.assertIn("Уже пишу", message.answer.await_args.args[0])
        site_guides.write_guide.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
