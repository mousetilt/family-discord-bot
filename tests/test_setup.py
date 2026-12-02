"""Мастер «Настроить сервер» на сайте: анализ, разбор ИИ (только существующие id), шаги, сборка, подключение."""
import asyncio
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import web as w  # noqa: E402
from core import setupwiz  # noqa: E402
from tests.test_web import LEAD, make_bot  # noqa: E402


def role(rid, name, pos, members=1, **perms):
    r = MagicMock()
    r.id, r.name, r.position, r.managed = rid, name, pos, False
    r.is_default.return_value = False
    r.members = [1] * members
    r.permissions = discord.Permissions(**perms)
    r.colour.value = 0
    return r


def chan(cid, name, voice=False):
    c = MagicMock()
    c.id, c.name, c.position, c.category = cid, name, cid, None
    c.type = discord.ChannelType.voice if voice else discord.ChannelType.text
    return c


class Analyze(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        self.bot.intents.members = True
        self.r = {1: role(1, "Босс", 50, 2, administrator=True), 2: role(2, "Модеры", 40, 15, ban_members=True),
                  3: role(3, "Капитан", 30, 4)}
        self.g.roles = list(self.r.values())
        self.g.get_role.side_effect = lambda rid: self.r.get(rid)
        self.c = {10: chan(10, "правила"), 11: chan(11, "Кухня", True)}
        self.g.channels = list(self.c.values())
        self.g.get_channel.side_effect = lambda cid: self.c.get(cid)
        self.g.default_role.permissions = discord.Permissions(mention_everyone=True)
        self.g.me.guild_permissions = discord.Permissions(manage_roles=True)
        self.g.me.top_role.position = 45

    def test_findings(self):
        f = setupwiz.analyze(self.bot, self.g)
        titles = [t for _, t, _ in f]
        self.assertEqual(f[0][0], setupwiz.BAD)  # опасное — первым
        self.assertIn("У @everyone опасные права", titles)
        self.assertIn("Боту не хватает прав", titles)
        self.assertIn("Слишком широкие права", titles)  # баны у 15 человек

    def test_clean_ai(self):
        raw = {"roles": [{"id": "3", "lvl": "senior", "acc": ["treasurer", "hack"], "why": "капитан"},
                         {"id": "999", "lvl": "leader"}, {"id": "2", "lvl": "god"}],
               "channels": [{"id": "10", "key": "rules"}, {"id": "11", "key": "news"}, {"id": "11", "key": "kitchen"},
                            {"id": "12", "key": "chat"}],
               "advice": ["Убери @everyone у всех", 5]}
        res = setupwiz.clean(self.bot, self.g, raw)
        self.assertEqual(res["roles"], {"3": {"lvl": "senior", "acc": ["treasurer"], "why": "капитан"}})
        self.assertEqual({k: v["key"] for k, v in res["channels"].items()}, {"10": "rules", "11": "kitchen"})
        self.assertEqual(res["advice"], ["Убери @everyone у всех"])
        self.assertIn("Капитан", setupwiz.prompt(self.bot, self.g))

    def test_ai_scan(self):
        ai = MagicMock()
        ai.on = True
        ai.ask_json = AsyncMock(return_value={"roles": [{"id": "3", "lvl": "senior"}], "channels": [], "advice": []})
        self.bot.ai_for.return_value = ai
        res = asyncio.run(setupwiz.ai_analyze(self.bot, self.g))
        self.assertEqual(res["roles"]["3"]["lvl"], "senior")
        self.assertEqual(setupwiz.saved(self.bot, self.g)["roles"]["3"]["lvl"], "senior")
        # подсказка ИИ — на вкладке «Роли»
        cog = w.Web(self.bot)
        cog.q = {}
        html = cog.t_roles(self.g, {"u": LEAD, "e": 9e9})
        self.assertIn('data-sug="senior"', html)
        self.assertIn("🤖", html)


class Wizard(unittest.TestCase):
    def run_app(self, fn):
        async def go():
            bot, g = make_bot()
            g.channels, g.voice_channels, g.text_channels, g.categories = [], [], [], []
            bot.intents.members = True
            cog = w.Web(bot)
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            async with TestClient(TestServer(cog.make_app())) as c:
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                await fn(c, bot, cog, g, sess)
        asyncio.run(go())

    def test_steps_render_and_next(self):
        async def fn(c, bot, cog, g, sess):
            for step in ("scan", "profile", "ai", "roles", "channels", "modules", "build", "done"):
                r = await c.get(f"/g/5?tab=setup&step={step}")
                self.assertEqual(r.status, 200, step)
            t = await (await c.get("/g/5?tab=setup&step=modules")).text()
            self.assertIn('name="next" value="/g/5?tab=setup&amp;step=build"', t)
            # сохранение из мастера ведёт на следующий шаг
            data = {"csrf": w.csrf_of(sess), "next": "/g/5?tab=setup&step=build"}
            r = await c.post("/g/5/modules", data=data, allow_redirects=False)
            self.assertTrue(r.headers["Location"].startswith("/g/5?tab=setup&step=build"))
            # чужой next — игнорируется
            data["next"] = "https://evil.example/"
            r = await c.post("/g/5/modules", data=data, allow_redirects=False)
            self.assertTrue(r.headers["Location"].startswith("/g/5?tab=modules"))
        self.run_app(fn)

    def test_build_from_site(self):
        async def fn(c, bot, cog, g, sess):
            setup = MagicMock()

            async def run_build(guild, progress, *a):
                await progress("✅ Роли (3)")
                await progress("✅ Панели отправлены")
            setup.run_build = run_build
            bot.get_cog.side_effect = lambda name: setup if name == "ServerSetup" else None
            tasks = []
            bot.spawn.side_effect = lambda coro, name=None: tasks.append(asyncio.ensure_future(coro))
            cog.announce = AsyncMock()
            r = await c.post("/g/5/build", data={"csrf": w.csrf_of(sess)}, allow_redirects=False)
            self.assertEqual(r.status, 302)
            await asyncio.gather(*tasks)
            j = await (await c.get("/g/5/build.json")).json()
            self.assertEqual(j["state"], "done")
            self.assertIn("✅ Панели отправлены", j["lines"])
            self.assertEqual((await c.post("/g/5/build", data={"csrf": "x"}, allow_redirects=False)).status, 302)
        self.run_app(fn)

    def test_connect_page(self):
        async def fn(c, bot, cog, g, sess):
            other = MagicMock()
            other.id, other.name, other.owner_id, other.member_count = 77, "Новая", LEAD, 10
            bot.get_guild.side_effect = lambda gid: {5: g, 77: other}.get(gid)
            bot.is_family.side_effect = lambda guild: guild is g
            fam = MagicMock()
            fam.site_connect = AsyncMock(return_value="sent")
            bot.get_cog.side_effect = lambda name: fam if name == "Families" else None
            t = await (await c.get("/setup/77")).text()
            self.assertIn("Подключить семью", t)
            r = await c.post("/setup/77/connect", data={"csrf": w.csrf_of(sess)}, allow_redirects=False)
            self.assertEqual(r.headers["Location"], "/setup/77?st=sent")
            fam.site_connect.assert_awaited_once()
            other.owner_id = 1  # не владелец — подключить нельзя
            t = await (await c.get("/setup/77")).text()
            self.assertIn("только владелец", t)
        self.run_app(fn)


class Approve(unittest.TestCase):
    def test_site_connect_and_resolve(self):
        from cogs.families import Families
        bot, g = make_bot()
        fam = Families.__new__(Families)
        fam.bot = bot
        other = MagicMock(spec=discord.Guild)
        other.id, other.name = 77, "Новая"
        home = MagicMock()
        home.id = 5
        bot.home_id = 5
        bot.get_guild.side_effect = lambda gid: {5: home, 77: other}.get(gid)
        bot.is_family.return_value = False
        fam.send_request = AsyncMock(return_value=True)
        fam.enable_family = AsyncMock()
        # по умолчанию — сразу, без заявки и без сообщений владельцу бота
        self.assertEqual(asyncio.run(fam.site_connect(other, MagicMock())), "ok")
        fam.send_request.assert_not_awaited()
        self.assertEqual(bot.db.gget(77, "family:approved"), "1")
        # владелец бота отключил семью → повторно только по заявке
        bot.is_home.return_value = False
        bot._synced_ids = set()
        fam.sync_foreign = AsyncMock()
        asyncio.run(fam.revoke(other, "тест"))
        self.assertIsNone(bot.db.gget(77, "family:approved"))
        self.assertEqual(asyncio.run(fam.site_connect(other, MagicMock())), "sent")
        bot.db.gdel(77, "family:denied")
        bot.db.gdel(77, "family:requested")
        # ручной режим у владельца бота — тоже заявка
        bot.db.set("fam:manual", "1")
        self.assertEqual(asyncio.run(fam.site_connect(other, MagicMock())), "sent")
        bot.db.gset(77, "family:requested", int(time.time()))
        self.assertEqual(asyncio.run(fam.site_connect(other, MagicMock())), "pending")
        other.owner = None
        fam._fetch = AsyncMock(return_value=None)
        other.system_channel = None
        asyncio.run(fam.resolve(other, True, "тест"))
        self.assertEqual(bot.db.gget(77, "family:approved"), "1")
        self.assertEqual(fam.enable_family.await_count, 2)  # авто + после одобрения
        self.assertIsNone(bot.db.gget(77, "family:denied"))
        json.dumps({})


if __name__ == "__main__":
    unittest.main()
