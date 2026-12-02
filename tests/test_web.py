"""Сайт-панель: подпись сессии, доступ, сохранение модулей/чисел/текстов/профиля, CSRF, страницы рендерятся."""
import asyncio
import os
import time
import unittest
from unittest.mock import MagicMock

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import web as w  # noqa: E402
from core import family as fam  # noqa: E402
from core.db import DB  # noqa: E402

OWNER, LEAD, STRANGER = 10, 11, 12


def make_bot():
    bot = MagicMock()
    bot.db = DB(":memory:")
    g = MagicMock()
    g.id, g.name, g.member_count, g.icon, g.owner_id = 5, "Тест <сервер>", 42, None, OWNER
    role = MagicMock()
    role.id, role.name, role.position, role.managed = 300, "Главный", 5, False
    role.is_default.return_value = False
    g.roles = [role]
    g.get_role.side_effect = lambda rid: role if rid == 300 else None
    g.get_channel.return_value = None
    g.get_member.side_effect = lambda uid: MagicMock() if uid in (OWNER, LEAD) else None
    bot.home_guilds = [g]
    bot.guilds = [g]
    bot.home_id = 5
    bot.get_guild.side_effect = lambda gid: g if gid == 5 else None
    bot.has.side_effect = lambda m, keys: True  # у LEAD есть роль Главы (get_member вернул участника)
    bot.family.side_effect = lambda guild: fam.profile(bot.db, 5)
    bot.num.side_effect = lambda guild, k: fam.number(bot.db, 5, k)
    bot.family_members.return_value = []
    bot.ai_for.return_value.on = False
    bot.user.display_name = "Швейцар"
    bot.application_id = 777
    bot.spawn.side_effect = lambda coro, name=None: coro.close()
    bot.rules_text.return_value = "правила"
    bot.welcome_text.return_value = "о семье"
    bot.checklist.return_value = ["пункт"]
    bot.situational.return_value = [("Вопрос 1", "п"), ("Вопрос 2", "п")]
    return bot, g


class Sign(unittest.TestCase):
    def test_roundtrip_and_tamper(self):
        s = {"u": 1, "n": "a", "e": int(time.time()) + 60}
        v = w.sign(s)
        self.assertEqual(w.unsign(v)["u"], 1)
        self.assertIsNone(w.unsign(v[:-1] + ("0" if v[-1] != "0" else "1")))
        self.assertIsNone(w.unsign(w.sign({"u": 1, "e": int(time.time()) - 1})))  # просрочена
        self.assertIsNone(w.unsign("мусор"))


class NewNumbers(unittest.TestCase):
    def test_hours_window(self):
        self.assertTrue(fam.in_hours(23, 8, 2))
        self.assertTrue(fam.in_hours(1, 8, 2))
        self.assertFalse(fam.in_hours(4, 8, 2))
        self.assertTrue(fam.in_hours(10, 9, 18))
        self.assertFalse(fam.in_hours(18, 9, 18))
        self.assertTrue(fam.in_hours(3, 5, 5))  # одинаковые — круглые сутки

    def test_groups_fit_modal(self):
        for _, keys in fam.NUMBER_GROUPS.values():
            self.assertLessEqual(len(keys), 5)  # окно Discord — максимум 5 полей
        self.assertIn("follow_sec", fam.NUMBER_GROUPS["persona"][1])

    def test_safe_num(self):
        bot = MagicMock()
        bot.num.side_effect = RuntimeError
        self.assertEqual(fam.safe_num(bot, None, "alone_min"), 20)


class Logic(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        self.cog = w.Web(self.bot)

    def test_access(self):
        self.assertTrue(self.cog.can_manage(self.g, OWNER))
        self.assertTrue(self.cog.can_manage(self.g, LEAD))
        self.assertFalse(self.cog.can_manage(self.g, STRANGER))

    def test_modules(self):
        data = {f"m:{m}": "1" for m in fam.MODULES}
        data.update({f"a:{m}:{a}": "1" for m, (_, acts) in fam.MODULES.items() for a in acts
                     if f"{m}:{a}" not in fam.DEFAULT_OFF})
        data.pop("m:jobs")
        data.pop("a:persona:tease")
        out, err = self.cog.save_modules(self.g, data)
        self.assertIsNone(err)
        self.assertFalse(fam.module_on(self.bot.db, 5, "jobs"))
        self.assertFalse(fam.action_on(self.bot.db, 5, "persona", "tease"))
        self.assertTrue(fam.module_on(self.bot.db, 5, "forum"))  # был выкл по умолчанию — включили
        self.assertEqual(len(out), 3)
        self.assertEqual(self.cog.save_modules(self.g, data)[0], [])  # повтор — без изменений

    def test_numbers_clamp(self):
        out, err = self.cog.save_numbers(self.g, {"n:warn_limit": "999", "n:exam_time": "abc"})
        self.assertIn("не число", err)
        out, err = self.cog.save_numbers(self.g, {"n:warn_limit": "999"})
        self.assertEqual(fam.number(self.bot.db, 5, "warn_limit"), 10)

    def test_texts(self):
        out, err = self.cog.save_texts(self.g, {"t:rules": "Новые правила", "t:welcome": "о семье"})
        self.assertEqual(self.bot.db.gget(5, "text:rules"), "Новые правила")
        self.assertIsNone(self.bot.db.gget(5, "text:welcome"))  # не трогали — не сохраняем
        _, err = self.cog.save_texts(self.g, {"t:situational": "один вопрос"})
        self.assertIn("2 вопроса", err)

    def test_profile(self):
        data = {f"p:{k}": "X" for k in fam.FIELDS}
        out, err = self.cog.save_profile(self.g, data)
        self.assertIsNone(err)
        self.assertEqual(self.bot.db.gget(5, "family:name"), "X")
        data["p:name"] = " "
        self.assertIn("обязательное", self.cog.save_profile(self.g, data)[1])

    def test_secret_url(self):
        os.environ.pop("DISCORD_CLIENT_SECRET", None)
        self.assertIsNone(self.cog.client_secret())
        from core import secret
        self.bot.db.set("web:secret", secret.encrypt("abc"))
        self.assertEqual(self.cog.client_secret(), "abc")
        self.assertEqual(self.cog.redirect_uri(), w.DEFAULT_URL + "/callback")


class Pages(unittest.TestCase):
    def run_app(self, fn):
        async def go():
            bot, g = make_bot()
            cog = w.Web(bot)
            from aiohttp import web
            app = web.Application(middlewares=[cog.guard])
            app.router.add_get("/", cog.h_index)
            app.router.add_get("/admin", cog.h_admin)
            app.router.add_get("/g/{gid}", cog.h_guild)
            app.router.add_post("/g/{gid}/{what}", cog.h_save)
            app.router.add_get("/magic", cog.h_magic)
            app.router.add_get("/g/{gid}/export", cog.h_export)
            async with TestClient(TestServer(app)) as c:
                await fn(c, bot, cog)
        asyncio.run(go())

    def test_flow(self):
        async def fn(c, bot, cog):
            r = await c.get("/")
            self.assertIn("Панель управления", await r.text())
            sess = {"k": "s", "u": LEAD, "n": "Глава", "a": None, "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/")
            t = await r.text()
            self.assertIn("/g/5", t)
            self.assertIn("Тест &lt;сервер&gt;", t)  # экранирование
            self.assertNotIn("/admin", t)  # не владелец бота
            for tab, _, _ in w.TABS:
                r = await c.get(f"/g/5?tab={tab}")
                self.assertEqual(r.status, 200, tab)
            r = await c.post("/g/5/numbers", data={"csrf": "плохой", "n:warn_limit": "5"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            r = await c.post("/g/5/numbers", data={"csrf": w.csrf_of(sess), "n:warn_limit": "5"},
                             allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(fam.number(bot.db, 5, "warn_limit"), 5)
            r = await c.get("/g/6", allow_redirects=False)  # чужой сервер
            self.assertEqual(r.status, 302)
            r = await c.get("/admin", allow_redirects=False)
            self.assertEqual(r.status, 302)
            r = await c.post("/g/5/roles", data={"csrf": w.csrf_of(sess), "r:leader": "300"}, allow_redirects=False)
            self.assertEqual(bot.db.gget(5, "role:leader"), "300")
            self.assertEqual(bot.db.gget(5, "rolemap:leader"), "1")
            r = await c.get("/g/5/export")
            self.assertIn("settings", await r.text())
        self.run_app(fn)

    def test_magic_link(self):
        async def fn(c, bot, cog):
            m = MagicMock()
            m.id, m.display_name, m.display_avatar.url = LEAD, "Глава", "https://cdn/x.png"
            link = w.magic_link("https://site", m)
            path = link.replace("https://site", "")
            r = await c.get(path, allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertIn(w.COOKIE, r.cookies)
            sess = w.unsign(r.cookies[w.COOKIE].value)
            self.assertEqual((sess["k"], sess["u"]), ("s", LEAD))
            r = await c.get(path, allow_redirects=False)
            self.assertEqual(r.status, 400)  # одноразовая
            # токен ссылки — не сессия: в куку его не подсунуть
            tok = path.split("t=", 1)[1]
            c.session.cookie_jar.clear()
            c.session.cookie_jar.update_cookies({w.COOKIE: tok})
            r = await c.get("/")
            self.assertIn("Панель управления", await r.text())
        self.run_app(fn)

    def test_servers_to_add(self):
        async def fn(c, bot, cog):
            cog.uguilds[STRANGER] = {"t": time.time(), "list": w.manageable([
                {"id": "5", "name": "Семья", "icon": None, "owner": False, "permissions": "8"},
                {"id": "77", "name": "Мой <сервер>", "icon": "abc", "owner": True, "permissions": "0"},
                {"id": "88", "name": "Чужой", "icon": None, "owner": False, "permissions": "1024"}])}
            sess = {"k": "s", "u": STRANGER, "n": "x", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            t = await (await c.get("/")).text()
            self.assertIn("Мой &lt;сервер&gt;", t)
            self.assertIn("guild_id=77", t)  # кнопка «Добавить» сразу на этот сервер
            self.assertNotIn("Чужой", t)  # не админ — не предлагаем
            self.assertIn("/семья подключить", t)  # бот на «Семья», но STRANGER — не руководство семьи
            self.assertNotIn('href="/g/5"', t)
        self.run_app(fn)

    def test_invite_url(self):
        u = w.invite_url(777, 5)
        self.assertIn("client_id=777", u)
        self.assertIn("scope=bot+applications.commands", u)
        self.assertIn("disable_guild_select=true", u)

    def test_stranger(self):
        async def fn(c, bot, cog):
            sess = {"k": "s", "u": STRANGER, "n": "x", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/g/5", allow_redirects=False)
            self.assertEqual(r.status, 302)
        self.run_app(fn)


if __name__ == "__main__":
    unittest.main()
