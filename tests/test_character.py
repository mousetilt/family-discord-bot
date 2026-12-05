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

    def test_hard(self):
        store = {}
        db = MagicMock()
        db.gget.side_effect = lambda gid, k, d=None: store.get(k, d)
        self.assertEqual(character.rules(db, 1), character.SAFETY)
        store[character.HARD_KEY] = "1"
        r = character.rules(db, 1)
        self.assertIn("ЖЁСТКИЙ РЕЖИМ", r)
        self.assertIn(character.ADULT_OFF, r)
        self.assertIn("несовершеннолетн", character.rules(db, 1, nsfw=True))
        self.assertIn(character.ADULT_ON, character.apply("x " + character.MARK, db, 1, nsfw=True))
        self.assertNotIn(character.SAFETY, character.apply("x " + character.MARK, db, 1))
        store[character.KEY] = "ХАРАКТЕР: грубый боцман, ругается как сапожник"
        self.assertIn(character.ADULT_OFF, character.voice(db, 1))  # в войсе 18+ нет

    def test_presets(self):
        for k, (title, text) in character.PRESETS.items():
            self.assertTrue(text.startswith("ХАРАКТЕР:"), k)
            self.assertLessEqual(len(text), character.MAX)


class Site(unittest.TestCase):
    def test_tab(self):
        from tests.test_web import Pages, LEAD, OWNER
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
            # жёсткий режим: Глава (не владелец сервера) — нельзя
            r = await c.post("/g/5/persona_hard", data={"csrf": w.csrf_of(sess), "hard": "1", "agree": "1"},
                             allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            self.assertFalse(character.hard(bot.db, 5))
            self.assertIn("Включает и выключает только", await (await c.get("/g/5?tab=persona")).text())
            own = {"k": "s", "u": OWNER, "n": "Владелец", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(own)})
            r = await c.post("/g/5/persona_hard", data={"csrf": w.csrf_of(own), "hard": "1"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])  # без галочки согласия
            self.assertFalse(character.hard(bot.db, 5))
            r = await c.post("/g/5/persona_hard", data={"csrf": w.csrf_of(own), "hard": "1", "agree": "1"},
                             allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertTrue(character.hard(bot.db, 5))
            self.assertIn("Выключить жёсткий режим", await (await c.get("/g/5?tab=persona")).text())
            await c.post("/g/5/persona_hard", data={"csrf": w.csrf_of(own), "hard": "0"}, allow_redirects=False)
            self.assertFalse(character.hard(bot.db, 5))
        p.run_app(fn)


if __name__ == "__main__":
    unittest.main()
