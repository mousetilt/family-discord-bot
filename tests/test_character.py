import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from core import character


class Character(unittest.TestCase):
    def test_prompt(self):
        from cogs import assistant
        self.assertIn(character.MARK, assistant.SYSTEM)
        self.assertIn(character.MARK, assistant.SYSTEM_LITE)
        db = MagicMock()
        db.gget.return_value = None
        s = character.apply(assistant.SYSTEM_LITE, db, 1)
        self.assertNotIn(character.MARK, s)
        self.assertIn("дерзкий, языкастый", s)
        self.assertIn(character.SAFETY, s)
        db.gget.return_value = "ХАРАКТЕР: вежливый дворецкий ```код``` " + character.MARK
        s = character.apply(assistant.SYSTEM_LITE, db, 1)
        self.assertIn("вежливый дворецкий", s)
        self.assertNotIn("дерзкий, языкастый", s)
        self.assertNotIn("```", s)
        self.assertLess(s.index("вежливый"), s.index(character.SAFETY))  # правила — после характера
        self.assertIsNotNone(character.voice(db, 1))

    def test_presets(self):
        for k, (title, text) in character.PRESETS.items():
            self.assertTrue(text.startswith("ХАРАКТЕР:"), k)
            self.assertLessEqual(len(text), character.MAX)


class Site(unittest.TestCase):
    def test_tab(self):
        from tests.test_web import Pages, LEAD
        from cogs import web as w
        p = Pages()

        async def fn(c, bot, cog):
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            page = await (await c.get("/g/5?tab=persona")).text()
            self.assertIn("Характер Швейцара", page)
            self.assertIn("Вежливый дворецкий", page)
            r = await c.post("/g/5/persona", data={"csrf": w.csrf_of(sess), "character": "коротко"},
                             allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            r = await c.post("/g/5/persona", data={"csrf": w.csrf_of(sess),
                                                   "character": "ХАРАКТЕР: добрый дед, рассказывает байки"},
                             allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(character.get(bot.db, 5), "ХАРАКТЕР: добрый дед, рассказывает байки")
            ai = MagicMock(on=True)
            ai.ask = AsyncMock(return_value="ХАРАКТЕР: мафиози, говорит загадками и любит пасту")
            bot.ai_for = MagicMock(return_value=ai)
            r = await c.post("/g/5/persona_ai", data={"csrf": w.csrf_of(sess), "do": "gen", "wish": "мафиози"},
                             allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertIn("мафиози", await (await c.get("/g/5?tab=persona")).text())
            self.assertEqual(character.get(bot.db, 5), "ХАРАКТЕР: добрый дед, рассказывает байки")  # черновик не сохранён
            r = await c.post("/g/5/persona_ai", data={"csrf": w.csrf_of(sess), "do": "gen", "wish": "ещё"},
                             allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])  # чаще раза в 15 с — нельзя
            r = await c.post("/g/5/persona", data={"csrf": w.csrf_of(sess), "reset": "1"}, allow_redirects=False)
            self.assertIsNone(character.get(bot.db, 5))
        p.run_app(fn)


if __name__ == "__main__":
    unittest.main()
