# -*- coding: utf-8 -*-
"""Аватар бота на сервере семьи: рисунок в стиле темы, свой герб, своя картинка, понятные отказы и страница сайта."""
import asyncio
import io
import json
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from PIL import Image

from core import botface, design
from core.db import DB
from tests.discord_stand import fail
from tests.test_web import OWNER, STRANGER, Pages, w


def png(color=(0, 200, 0), size=(600, 400)):
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "PNG")
    return b.getvalue()


def theme(name):
    return design.full(False, None, design.PRESETS[name][1])


def opened(data):
    return Image.open(io.BytesIO(data)).convert("RGB")


class Draw(unittest.TestCase):
    def test_theme_and_emblem(self):
        neon, light = (opened(botface.draw(theme(k), size=256)) for k in ("neon", "light"))
        self.assertEqual(neon.size, (256, 256))
        self.assertLess(sum(neon.getpixel((128, 6))), sum(light.getpixel((128, 6))))  # фон — темы, а не общий
        own = opened(botface.draw(theme("neon"), png(), 256))
        self.assertEqual(own.getpixel((128, 128)), (0, 200, 0))
        self.assertEqual(own.getpixel((128, 6)), neon.getpixel((128, 6)))
        self.assertEqual(botface.draw(theme("neon"), b"not a picture", 256), botface.draw(theme("neon"), None, 256))

    def test_hat_is_visible_on_dark(self):
        """Тёмные поля цилиндра на тёмном круге: вокруг — светлый край."""
        im = opened(botface.draw(theme("neon")))
        row = [design.light(im.getpixel((x, 310))) for x in range(110, 200)]
        self.assertGreater(max(row), 0.15)

    def test_upload(self):
        data, err = botface.from_upload(png())
        self.assertEqual((opened(data).size, err), ((512, 512), None))
        self.assertIn("не картинка", botface.from_upload(b"<html>")[1])
        self.assertIn("маленькая", botface.from_upload(png(size=(40, 40)))[1])


class Apply(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = NS(db=DB(":memory:"))
        self.g = NS(id=5, name="t", me=NS(edit=AsyncMock()))

    async def test_once_in_ten_minutes(self):
        self.assertIsNone(await botface.apply(self.bot, self.g, b"x"))
        self.assertEqual(self.g.me.edit.await_args.kwargs["avatar"], b"x")
        self.assertIn("подожди ещё 10 мин", await botface.apply(self.bot, self.g, None))
        other = NS(id=6, name="o", me=NS(edit=AsyncMock()))
        self.assertIsNone(await botface.apply(self.bot, other, None))  # у каждого сервера свой счёт
        self.bot.db.gset(5, botface.AT, int(time.time()) - botface.GAP - 1)
        self.assertIsNone(await botface.apply(self.bot, self.g, None))
        self.assertEqual(self.g.me.edit.await_count, 2)

    async def test_refusals(self):
        for error, words in ((fail(403), "не разрешил"), (fail(400, 50035, "AVATAR_RATE_LIMIT: too fast"), "подождать"), (fail(400, 50035, "Invalid image"), "не принял"),
                             (fail(503), "сбой"), (OSError("x"), "нет связи")):
            self.g.me.edit = AsyncMock(side_effect=error)
            self.assertIn(words, await botface.apply(self.bot, self.g, b"x"))
            self.assertIsNone(self.bot.db.gget(5, botface.AT))  # не вышло — ждать 10 минут не заставляем

        async def silent(**k):
            await asyncio.sleep(5)
        self.g.me.edit = silent
        with patch.object(botface, "WAIT", 0.02):
            self.assertIn("не отвечает", await botface.apply(self.bot, self.g, b"x"))

    async def test_double_click(self):
        gate = asyncio.Event()

        async def slow(**k):
            await gate.wait()
        self.g.me.edit = slow
        first = asyncio.create_task(botface.apply(self.bot, self.g, b"x"))
        await asyncio.sleep(0.01)
        self.assertIn("уже меняется", await botface.apply(self.bot, self.g, b"x"))
        gate.set()
        self.assertIsNone(await first)


class Site(unittest.TestCase):
    run_app = Pages.run_app

    def test_page(self):
        async def fn(c, bot, cog):
            g = bot.home_guilds[0]
            bot.is_home = lambda x: False
            g.me = NS(edit=AsyncMock(), guild_avatar=None, display_avatar=NS(url="https://cdn/a.png"))
            g.icon = MagicMock()
            g.icon.replace.return_value.read = AsyncMock(return_value=png())
            bot.db.gset(5, design.BASE, json.dumps({"bg": "#112233"}))
            sess = {"k": "s", "u": OWNER, "n": "Глава", "e": int(time.time()) + 600}
            html = cog.avatar_block(g, sess)
            for x in ("https://cdn/a.png", "В стиле панелей", "Свой герб", "Загрузить", "Обычный", 'action="/g/5/face"'):
                self.assertIn(x, html)

            async def post(who=sess, **data):
                bot.db.gdel(5, botface.AT)
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(who)})
                r = await c.post("/g/5/face", data={"csrf": w.csrf_of(who), **data}, allow_redirects=False)
                return r.headers["Location"]
            for do in ("style", "emblem"):
                self.assertIn("saved=", await post(do=do))
                self.assertEqual(opened(g.me.edit.await_args.kwargs["avatar"]).size, (512, 512))
            self.assertIn("saved=", await post(do="reset"))
            self.assertIsNone(g.me.edit.await_args.kwargs["avatar"])
            form = aiohttp.FormData()
            form.add_field("csrf", w.csrf_of(sess))
            form.add_field("do", "upload")
            form.add_field("file", png((9, 9, 200)), filename="a.png", content_type="image/png")
            bot.db.gdel(5, botface.AT)
            r = await c.post("/g/5/face", data=form, allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(opened(g.me.edit.await_args.kwargs["avatar"]).getpixel((9, 9)), (9, 9, 200))
            self.assertIn("подожди", cog.avatar_block(g, sess))
            done = g.me.edit.await_count
            self.assertIn("err=", await post(do="upload"))      # файл не выбран
            self.assertIn("err=", await post(do="wat"))
            self.assertIn("err=", await post(do="style", csrf="плохой"))
            stranger = {**sess, "u": STRANGER}
            self.assertEqual(await post(stranger, do="style"), "/?no=family")  # не руководство
            self.assertEqual(g.me.edit.await_count, done)
            r = await c.get("/g/5/face?kind=style", allow_redirects=False)
            self.assertEqual((r.status, r.headers["Location"]), (302, "/?no=family"))
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            r = await c.get("/g/5/face?kind=style")
            self.assertEqual((r.status, r.content_type), (200, "image/png"))
            self.assertEqual((await c.get("/g/5/face?kind=../../x")).status, 404)
        self.run_app(fn)


if __name__ == "__main__":
    unittest.main()
