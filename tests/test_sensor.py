# -*- coding: utf-8 -*-
"""«🔎 Пробить» (core/sensor): разбор ответов, отказ сайта, список плохих серверов, кнопка и сайт."""
import asyncio
import os
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

from cogs import applications as ap  # noqa: E402
from core import sensor  # noqa: E402
from core.db import DB  # noqa: E402
from core.webverify import COOKIE_V  # noqa: E402
from tests import test_quest  # noqa: E402
from tests.test_web import OWNER  # noqa: E402

INFO = {"username": "x", "role_guilds": [{"id": "1", "name": "Семья Орловых", "staff_roles": ["Рекрутёр"], "admin_roles": []}],
        "owner_guilds": [{"id": "2", "name": "Мой"}], "friends": [{"id": "9", "name": "Друг"}]}
MUTUAL = {"data": {"guilds": [{"guild_id": "1", "guild_name": "Семья Орловых"}, {"guild_id": "3", "guild_name": "Чит Хаб"}]}}
HIST = {"events": [{"guild_id": "4", "guild_name": "Старый"}, {"guild_id": "1", "guild_name": "Семья Орловых"}]}


class Sensor(unittest.TestCase):
    def setUp(self):
        sensor.reset()

    def serve(self, fn, status=200, headers=None):
        calls = []

        async def go():
            async def h(r):
                calls.append((r.path, r.headers["User-Agent"]))
                if status != 200:
                    return web.Response(status=status, headers=headers, text="Just a moment")
                return web.json_response(INFO if "user-info" in r.path else MUTUAL if "mutual" in r.path else HIST)
            app = web.Application()
            app.router.add_get("/{p:.*}", h)
            async with TestServer(app) as srv:
                with patch.object(sensor, "BASE", str(srv.make_url("")).rstrip("/")):
                    await fn(calls)
        asyncio.run(go())

    def test_lookup_merges_and_caches(self):
        async def fn(calls):
            r = await sensor.lookup(7)
            self.assertEqual([g["name"] for g in r["now"]], ["Семья Орловых", "Чит Хаб", "Мой"])  # друзья — не серверы
            self.assertEqual(r["now"][0]["marks"], {"staff_roles": ["Рекрутёр"]})
            self.assertIn("owner", r["now"][2]["marks"])
            self.assertEqual([g["name"] for g in r["past"]], ["Старый"])
            await sensor.lookup(7)
            self.assertEqual(len(calls), 3)
            self.assertTrue(all(ua == "ShveicarBot/1.0" for _, ua in calls))  # представляемся собой
            with self.assertRaises(sensor.SensorError):
                await sensor.lookup(8)  # слишком часто
        self.serve(fn)

    def test_refusal_is_respected(self):
        async def fn(calls):
            for _ in range(2):
                with self.assertRaises(sensor.Closed):
                    await sensor.lookup(7)
            self.assertEqual(len(calls), 1)  # отказали — больше не стучимся
        self.serve(fn, 403, {"cf-mitigated": "challenge"})

    def test_no_network(self):
        s = MagicMock()
        s.get.side_effect = aiohttp.ClientError()
        with self.assertRaises(sensor.SensorError):
            asyncio.run(sensor.lookup(7, session=s))

    def test_bad_list_and_match(self):
        db = DB(":memory:")
        db.gset(5, sensor.BAD_KEY, "чит | читы\n123456789012345678 | враги\nаб\nЧИТ")
        for gid, st, fam in ((5, "war", "Орловых"), (5, "ally", "Друзья"), (6, "war", "Чужая")):
            db.q("INSERT INTO relations(guild_id, family, status) VALUES(?,?,?)", gid, fam, st)
        bad = sensor.bad_list(db, 5)
        self.assertEqual([b[0] for b in bad], ["чит", "123456789012345678", "Орловых"])
        self.assertEqual(sensor.match({"id": "3", "name": "Чит Хаб"}, bad), "читы")
        self.assertIsNone(sensor.match({"id": "3", "name": "Читальня"}, bad))
        self.assertEqual(sensor.match({"id": "123456789012345678", "name": "?"}, bad), "враги")
        g = {"id": "3", "name": "Чит Хаб", "marks": {}}
        hit, head, f = sensor.report({"now": [g] * 99, "past": []}, bad)
        self.assertTrue(hit)
        self.assertTrue(all(len(x) <= 1024 for _, x in f))
        self.assertIn("не значит", sensor.report({"now": [], "past": []}, bad)[1])
        self.assertIn("пуст", sensor.report({"now": [g], "past": []}, [])[1])

    def test_button(self):
        async def go():
            self.assertEqual(len(ap.app_view(1).children), 4)
            self.assertEqual(len(ap.app_view(1, probe=True).children), 5)
            self.assertEqual(len(ap.app_view(1, True, True).children), 0)
            cog = types.SimpleNamespace(bot=MagicMock())
            i = MagicMock()
            i.guild.id = 5
            i.response.send_message = AsyncMock()
            with patch.object(sensor, "show", AsyncMock()) as show:
                cog.bot.has.return_value = False
                await ap.Applications.act(cog, i, "probe", 1)
                cog.bot.has.return_value = True
                cog.bot.db.one.return_value = {"guild_id": 6, "user_id": 7, "nick": "А"}  # заявка чужой семьи
                await ap.Applications.act(cog, i, "probe", 1)
                show.assert_not_called()
                cog.bot.db.one.return_value = {"guild_id": 5, "user_id": 7, "nick": "А"}
                await ap.Applications.act(cog, i, "probe", 1)
                show.assert_awaited_once_with(i, 7, "А", cog.bot.db.one.return_value)
        asyncio.run(go())

    def test_show_when_closed(self):
        async def go():
            i = MagicMock()
            i.response.defer, i.followup.send = AsyncMock(), AsyncMock()
            with patch.object(sensor, "lookup", AsyncMock(side_effect=sensor.Closed("не пускает"))):
                await sensor.show(i, 777, "А")
            self.assertIn("777", i.followup.send.call_args.args[0])
            self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
        asyncio.run(go())

    def test_paste(self):
        bad = [("чит", "читы"), ("123456789012345678", "враги")]
        n, hits = sensor.check_text("Чит Хаб\n\n  Читальня \nЧит Хаб\n123456789012345678", bad)
        self.assertEqual((n, hits), (3, [("Чит Хаб", "читы"), ("123456789012345678", "враги")]))

        async def go():
            db = DB(":memory:")
            db.gset(5, sensor.BAD_KEY, "чит | читы")
            for text, want in (("Чит Хаб\n" * 3, "Совпадений: 1"), ("Орлы", "совпадений нет")):
                i = MagicMock()
                i.client.db, i.guild.id, i.response.send_message = db, 5, AsyncMock()
                m = sensor.PasteModal("А")
                m.text._value = text
                await m.on_submit(i)
                self.assertIn(want, i.response.send_message.call_args.args[0])
                self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])
        asyncio.run(go())


class Site(unittest.TestCase):
    def test_save_and_test(self):
        async def fn(x):
            self.assertIn("Плохие серверы", await (await x.c.get("/g/5?tab=recruit")).text())
            self.assertIn("saved", await x.post("sensor", on="1", bad="чит | читы"))
            self.assertEqual((x.db.gget(5, "mod:hr:sensor"), x.db.gget(5, sensor.BAD_KEY)), ("1", "чит | читы"))
            with patch.object(sensor, "lookup", AsyncMock(side_effect=sensor.Closed("не пускает"))):
                self.assertIn("err=", await x.post("sensor", on="1", bad="чит | читы", do="test"))
            with patch.object(sensor, "lookup", AsyncMock(return_value={"now": [], "past": []})):
                self.assertIn("saved=", await x.post("sensor", on="1", bad="чит | читы", do="test"))
        test_quest.Site("test_page_and_stages").run_as(OWNER, fn)


class Verify(unittest.TestCase):
    """«Подтвердить Discord»: по желанию, только свой аккаунт, храним только итог."""

    def run_site(self, fn):
        async def wrap(x):
            x.db.gset(5, "mod:hr:sensor", "1")
            x.db.gset(5, sensor.BAD_KEY, "чит | читы")
            x.db.q("INSERT INTO applications(id, guild_id, user_id, nick, status, created_at) VALUES(3,5,77,'А','new','2026-12-16')")
            x.bot.application_id = 123
            x.cog.client_secret = lambda: "s"
            x.app = lambda: x.db.one("SELECT * FROM applications WHERE id=3")
            x.path = "/verify/" + x.cog.verify_link(x.app()).rsplit("/", 1)[1]

            async def back(user, guilds, **q):
                r = await x.c.post(x.path, allow_redirects=False)
                state = parse_qs(urlsplit(r.headers["Location"]).query)["state"][0]
                # кука secure — по http тест-клиент её не вернёт, отдаём сами
                cookie = {COOKIE_V: r.cookies[COOKIE_V].value}
                with patch.object(x.cog, "oauth_user", AsyncMock(return_value=(user, guilds))):
                    r = await x.c.get("/callback", params={"state": state, **(q or {"code": "c"})}, cookies=cookie)
                return r, await r.text()
            x.back = back
            await fn(x)
        test_quest.Site("test_page_and_stages").run_as(OWNER, wrap)

    def test_match_only_is_stored(self):
        async def fn(x):
            self.assertIn("по желанию", await (await x.c.get(x.path)).text())
            r, t = await x.back({"id": "77"}, [{"id": "1", "name": "Чит Хаб"}, {"id": "2", "name": "Секретный клуб"}])
            self.assertEqual(r.status, 200)
            raw = x.app()["sensor"]
            self.assertIn("Чит Хаб", raw)
            self.assertNotIn("Секретный", raw)
            self.assertIn("Совпадений со списком: 1", sensor.verdict(raw))
            self.assertNotIn("shv_s=", str(r.cookies))
        self.run_site(fn)

    def test_refusals(self):
        async def fn(x):
            r, _ = await x.back({"id": "78"}, [])  # чужой аккаунт
            self.assertEqual(r.status, 403)
            r, _ = await x.back({"id": "77"}, None)  # серверы не пришли — «чисто» не пишем
            self.assertEqual(r.status, 502)
            r, t = await x.back({"id": "77"}, [], error="access_denied")
            self.assertIn("без проверки", t)
            self.assertEqual((await x.c.get("/callback", params={"state": "v.x", "code": "c"})).status, 400)
            self.assertEqual((await x.c.get(x.path + "0")).status, 400)
            self.assertIsNone(x.app()["sensor"])
            x.db.q("UPDATE applications SET status='denied'")
            self.assertEqual((await x.c.get(x.path)).status, 400)
        self.run_site(fn)

    def test_verdict(self):
        self.assertIsNone(sensor.verdict(None))
        self.assertIsNone(sensor.verdict('{"asked": 5}'))
        self.assertIn("✅", sensor.verdict('{"n": 4, "hits": [], "bad": 2}'))
        self.assertIn("пуст", sensor.verdict('{"n": 4, "hits": [], "bad": 0}'))

    def test_ask(self):
        async def go():
            db = DB(":memory:")
            db.q("INSERT INTO applications(id, guild_id, user_id, status, created_at) VALUES(3,5,77,'new','2026-12-16')")
            m = MagicMock()
            m.send = AsyncMock()
            cog = types.SimpleNamespace(bot=types.SimpleNamespace(db=db), verify_view=lambda g, a: "view")
            g = types.SimpleNamespace(id=5, name="С", get_member=lambda i: m)
            self.assertIn("✅", await ap.Applications.ask_verify(cog, g, 3))
            self.assertIn("недавно", await ap.Applications.ask_verify(cog, g, 3))
            m.send.assert_awaited_once()
            self.assertIn("закрыта", await ap.Applications.ask_verify(cog, types.SimpleNamespace(id=6), 3))
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
