"""ИИ-справочная: поддержка (сначала ИИ, потом человек) и помощник семьи на сайте."""
import time
import urllib.parse
import unittest
from unittest.mock import AsyncMock, MagicMock

from core import helpdesk


class Render(unittest.TestCase):
    def test_render_and_kb(self):
        h = helpdesk.render("Открой [Модули](tab:modules) и **включи** <script>", 5)
        self.assertIn('<a href="/g/5?tab=modules">Модули</a>', h)
        self.assertIn("<b>включи</b>", h)
        self.assertNotIn("<script>", h)
        self.assertEqual(helpdesk.render("[x](tab:evil)", 5), "x")
        kb = helpdesk.knowledge(None, [("бот статус", "Статус", True)])
        self.assertIn("ЧАСТЫЕ ВОПРОСЫ", kb)
        self.assertIn("/бот статус", kb)


class Site(unittest.TestCase):
    def test_support_and_assistant(self):
        from tests.test_web import Pages, LEAD
        from cogs import web as w
        p = Pages()

        async def fn(c, bot, cog):
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            ai = MagicMock(on=True, name="Gemini")
            ai.ask_json = AsyncMock(return_value={"answer": "Зайди в [Модули](tab:modules)", "human": False})
            bot.ai_for = MagicMock(return_value=ai)
            cog.owner_ids = MagicMock(return_value=[])
            # поддержка: ответил ИИ → страница обращения с кнопками
            r = await c.post("/support", data={"csrf": w.csrf_of(sess), "topic": "setup", "text": "как включить музыку"},
                             allow_redirects=False)
            loc = r.headers["Location"]
            self.assertIn("/support/t/", loc)
            page = await (await c.get(loc)).text()
            self.assertIn("Ответ помощника", page)
            self.assertIn("позвать разработчика", page)
            await c.post(loc, data={"csrf": w.csrf_of(sess), "do": "human"}, allow_redirects=False)
            self.assertEqual(bot.db.one("SELECT status FROM web_tickets")["status"], "human")
            # «хочу человека» — ИИ не зовём
            ai.ask_json.reset_mock()
            cog.ticket_ts.clear()
            r = await c.post("/support", data={"csrf": w.csrf_of(sess), "topic": "bug", "text": "сломалось всё",
                                               "human": "1"}, allow_redirects=False)
            self.assertIn("sent=1", r.headers["Location"])
            ai.ask_json.assert_not_called()
            # помощник семьи
            self.assertIn("Помощник по настройке", await (await c.get("/g/5?tab=assistant")).text())
            r = await c.post("/g/5/ask", data={"csrf": w.csrf_of(sess), "q": "как включить музыку?"},
                             allow_redirects=False)
            self.assertNotIn("err=", r.headers["Location"], urllib.parse.unquote(r.headers["Location"]))
            page = await (await c.get("/g/5?tab=assistant")).text()
            self.assertIn("как включить музыку?", page)
            self.assertIn('href="/g/5?tab=modules"', page)
        p.run_app(fn)


if __name__ == "__main__":
    unittest.main()
