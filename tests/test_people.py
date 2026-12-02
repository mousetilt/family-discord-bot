"""Сайт для каждого: мои настройки (визиты, пересказ, «забудь меня»), рекомендации; «Люди семьи» — только старшим.
Портрет: ярлыки строго по цифрам базы."""
import asyncio
import os
import time
import unittest
from unittest.mock import MagicMock

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import web as w  # noqa: E402
from core import portrait, stats  # noqa: E402
from tests.test_web import LEAD, make_bot  # noqa: E402


def ctx(**kw):
    base = {"now": time.time(), "v_top": 0, "m_top": 0}
    base.update(kw)
    return base


def facts(**kw):
    f = {"voice7": 0, "msgs7": 0, "days7": 0, "voice30": 0, "msgs30": 0, "last": time.time(), "partners": 0,
         "warns": 0, "fines": 0, "violations": 0, "conflicts": 0, "persona": 0, "vacation": False, "newbie": False}
    f.update(kw)
    return f


class Tags(unittest.TestCase):
    def test_rules(self):
        self.assertIn("conflict", portrait.tags_of(facts(conflicts=2), ctx()))
        self.assertIn("spat", portrait.tags_of(facts(violations=1), ctx()))
        self.assertIn("calm", portrait.tags_of(facts(days7=4), ctx()))
        self.assertIn("motor", portrait.tags_of(facts(voice7=6 * 3600), ctx(v_top=3600)))
        self.assertNotIn("motor", portrait.tags_of(facts(voice7=6 * 3600), ctx(v_top=9 * 3600)))
        self.assertIn("gone", portrait.tags_of(facts(last=time.time() - 6 * 86400), ctx()))
        self.assertNotIn("gone", portrait.tags_of(facts(last=time.time() - 6 * 86400, vacation=True), ctx()))
        self.assertIn("fading", portrait.tags_of(facts(voice30=20 * 3600, voice7=600), ctx()))
        self.assertIn("soul", portrait.tags_of(facts(partners=9), ctx()))
        self.assertIn("lone", portrait.tags_of(facts(voice30=4 * 3600, partners=0), ctx()))
        self.assertIn("debtor", portrait.tags_of(facts(fines=1), ctx()))

    def test_partners(self):
        bot, g = make_bot()
        stats.ensure(bot.db)
        t = int(time.time()) - 5000
        stats.add_voice(bot.db, 5, 1, 100, t, t + 3600)
        stats.add_voice(bot.db, 5, 2, 100, t + 600, t + 1800)
        stats.add_voice(bot.db, 5, 3, 200, t, t + 3600)      # другой канал
        stats.add_voice(bot.db, 5, 4, 100, t + 3500, t + 4000)  # пересеклись на 100 с — не считается
        p = portrait.partners(bot.db, 5, t - 10, t + 9000)
        self.assertEqual(p, {1: {2}, 2: {1}})


class Pages(unittest.TestCase):
    def run_app(self, fn, lead=True):
        async def go():
            bot, g = make_bot()
            g.voice_channels = []
            bot.role.return_value = None
            if not lead:
                bot.has.side_effect = lambda m, keys: False
            cog = w.Web(bot)
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            m = g.get_member(LEAD)
            m.roles = []
            g.get_member.side_effect = lambda uid: m if uid == LEAD else None
            bot.family_members.return_value = [m]
            async with TestClient(TestServer(cog.make_app())) as c:
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                await fn(c, bot, cog, g, sess)
        asyncio.run(go())

    def test_prefs(self):
        async def fn(c, bot, cog, g, sess):
            per = MagicMock()
            per.get.return_value = (-40, [{"d": "01.12", "s": "любит шаурму"}])
            bot.db.q("INSERT INTO persona(guild_id, user_id, score, notes) VALUES(5,?,-40,'[]')", LEAD)
            bot.get_cog.side_effect = lambda n: per if n == "Persona" else None
            t = await (await c.get("/me/5")).text()
            self.assertIn("Мои настройки", t)
            self.assertIn("любит шаурму", t)
            self.assertIn("Швейцар на тебя обижен", t)  # рекомендация по отношению
            csrf = w.csrf_of(sess)
            await c.post("/me/5/prefs", data={"csrf": csrf, "a": "visits:off"}, allow_redirects=False)
            self.assertEqual(bot.db.gget(5, f"persona:novisit:{LEAD}"), "1")
            await c.post("/me/5/prefs", data={"csrf": csrf, "a": "catchup:on"}, allow_redirects=False)
            self.assertEqual(bot.db.gget(5, f"persona:catchup:{LEAD}"), "1")
            await c.post("/me/5/prefs", data={"csrf": csrf, "a": "forget"}, allow_redirects=False)
            per.forget.assert_called_once_with(5, LEAD)
            await c.post("/me/5/prefs", data={"csrf": "плохой", "a": "visits:on"}, allow_redirects=False)
            self.assertEqual(bot.db.gget(5, f"persona:novisit:{LEAD}"), "1")  # без CSRF — ничего
        self.run_app(fn)

    def test_team_for_staff(self):
        async def fn(c, bot, cog, g, sess):
            r = await c.get("/team/5")
            self.assertEqual(r.status, 200)
            self.assertIn("Люди семьи", await r.text())
        self.run_app(fn)

    def test_team_hidden_from_members(self):
        async def fn(c, bot, cog, g, sess):
            g.owner_id = 1  # не владелец и без ролей руководства/старшего состава
            r = await c.get("/team/5", allow_redirects=False)
            self.assertEqual(r.status, 302)
            t = await (await c.get("/me/5")).text()
            self.assertNotIn("/team/5", t)
            self.assertIn("Мои настройки", t)  # своё — можно
        self.run_app(fn, lead=False)


if __name__ == "__main__":
    unittest.main()
