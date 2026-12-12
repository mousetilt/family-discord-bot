# -*- coding: utf-8 -*-
"""Картинки «Швейцар, нарисуй…» (core/imagine, cogs/pictures) и живые ответы по справке (core/alive)."""
import asyncio
import io
import json
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from core import alive, config, imagine  # noqa: E402
from core.db import DB  # noqa: E402


def ai(reply):
    return MagicMock(on=True, ask_json=AsyncMock(return_value=reply))


def jpeg(w=1024, h=1024):
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (w, h), (30, 60, 90)).save(b, "JPEG")
    return b.getvalue()


class Alive(unittest.TestCase):
    FACTS = "**Ваня** — Член семьи\n🎙 В войсе: 12 ч 30 мин · 💬 1 200 сообщ. · был в сети: <t:1765500000:R>"

    def ask(self, reply, q="как там Ваня?"):
        return asyncio.run(alive.answer(ai(reply), DB(":memory:"), 5, q, self.FACTS))

    def test_honest_answer_passes(self):
        t = self.ask({"answer": "Ваня живой: 12 часов в войсе и 1200 сообщений, был <t:1765500000:R>.", "list": False})
        self.assertIn("Ваня живой", t)
        self.assertNotIn("Член семьи", t)

    def test_list_adds_facts(self):
        self.assertIn(self.FACTS, self.ask({"answer": "Держи.", "list": True}))

    def test_invented_is_dropped(self):
        for bad in ("Ваня сидел 15 часов", "Спроси у <@999>", "Был <t:1:R>", "@everyone смотрите"):
            self.assertIsNone(self.ask({"answer": bad}), bad)

    def test_number_from_question_ok(self):
        self.assertTrue(self.ask({"answer": "За 7 дней данных нет."}, "что за 7 дней?"))

    def test_ai_down(self):
        bad = MagicMock(on=True, ask_json=AsyncMock(side_effect=RuntimeError("лимит")))
        self.assertIsNone(asyncio.run(alive.answer(bad, DB(":memory:"), 5, "?", self.FACTS)))
        self.assertIsNone(asyncio.run(alive.answer(MagicMock(on=False), DB(":memory:"), 5, "?", self.FACTS)))

    def test_suits(self):
        self.assertTrue(alive.suits([{"type": "top"}]))
        self.assertFalse(alive.suits([{"type": "top"}, {"type": "law"}]))
        self.assertFalse(alive.suits([]))


class Compose(unittest.TestCase):
    def go(self, reply, text="нарисуй кортеж", base=None):
        return asyncio.run(imagine.compose(ai(reply), text, base))

    def test_ok(self):
        d = self.go({"ok": True, "prompt": "black cars <@123456789> 137700 at night", "shape": "bad", "title": "Кортеж"})
        self.assertEqual((d["prompt"], d["shape"]), ("black cars at night", "wide"))

    def test_refused(self):
        for r in ({"ok": False, "why": "это реальный человек"}, {"prompt": "x"}, {"ok": True, "prompt": "nude woman"},
                  {"ok": True, "prompt": ""}, "мусор"):
            with self.assertRaises(imagine.ImageError):
                self.go(r)

    def test_no_ai(self):
        with self.assertRaises(imagine.ImageError):
            asyncio.run(imagine.compose(MagicMock(on=False), "кот"))

    def test_edit_keeps_base(self):
        a = ai({"ok": True, "prompt": "p", "shape": "tall", "title": "t"})
        asyncio.run(imagine.compose(a, "сделай ночь", "old prompt"))
        self.assertIn("old prompt", a.ask_json.await_args.args[1])


class Service(unittest.TestCase):
    def test_creds_encrypted(self):
        db, acc = DB(":memory:"), "a" * 32
        db.gset(5, imagine.KEY, imagine.pack(acc, "tok_" + "x" * 30))
        self.assertNotIn("tok_", db.gget(5, imagine.KEY))
        self.assertEqual(imagine.creds(db, 5), (acc, "tok_" + "x" * 30))
        self.assertIsNone(imagine.creds(db, 6))
        self.assertTrue(imagine.check_creds("../x", "t" * 30))
        self.assertIsNone(imagine.check_creds(acc, "t" * 30))
        from cogs.daily import SECRET_GUILD_KEYS
        self.assertIn(imagine.KEY, SECRET_GUILD_KEYS)

    def test_fit(self):
        from core import uploads
        for shape, (w, h) in imagine.SHAPES.items():
            a, b = uploads.dims(imagine.fit(jpeg(), shape))
            self.assertAlmostEqual(a / b, w / h, delta=0.01)

    def test_cloudflare_real_http(self):
        """Настоящий HTTP на локальном сервере: картинка, дневной лимит, плохой ключ."""
        import base64
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        mode = {"v": "ok"}

        async def h(request):
            self.assertEqual(request.headers["Authorization"], "Bearer tok")
            self.assertEqual(set(await request.json()), {"prompt", "steps"})
            if mode["v"] == "limit":
                return web.json_response({"errors": [{"code": 3036}]}, status=429)
            if mode["v"] == "key":
                return web.json_response({"errors": [{"code": 10000}]}, status=401)
            return web.json_response({"result": {"image": base64.b64encode(jpeg()).decode()}, "success": True})

        async def go():
            app = web.Application()
            app.router.add_post("/{acc}", h)
            async with TestServer(app) as srv:
                with patch.object(imagine, "CF_URL", str(srv.make_url("/")) + "{acc}"):
                    self.assertTrue((await imagine.cloudflare("acc", "tok", "cat")).startswith(b"\xff\xd8"))
                    mode["v"] = "key"
                    with self.assertRaises(imagine.ImageError):
                        await imagine.cloudflare("acc", "tok", "cat")
                    self.assertNotIn("acc", imagine._cool)
                    mode["v"] = "limit"
                    with self.assertRaises(imagine.Limited):
                        await imagine.cloudflare("acc", "tok", "cat")
                    self.assertGreater(imagine._cool.pop("acc"), time.time())
        asyncio.run(go())

    def test_fallback(self):
        with patch.object(imagine, "cloudflare", AsyncMock(side_effect=imagine.Limited("x"))), \
                patch.object(imagine, "pollinations", AsyncMock(return_value=b"pic")):
            self.assertEqual(asyncio.run(imagine.draw("cat", "wide", ("a", "b"))), (b"pic", "Pollinations"))


class Retry(unittest.TestCase):
    def go(self, *codes):
        """Настоящий HTTP: сервис отвечает кодами по очереди → (результат, сколько запросов, сколько раз предупредили)."""
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        left, told = list(codes), []

        async def h(_request):
            c = left.pop(0)
            return web.Response(body=jpeg(64, 64), content_type="image/jpeg") if c == 200 else web.Response(status=c)

        async def warn(n):
            told.append(n)

        async def run():
            app = web.Application()
            app.router.add_get("/{p}", h)
            async with TestServer(app) as srv:
                with patch.object(imagine, "POLL_URL", str(srv.make_url("/"))), patch.object(imagine, "POLL_GAP", 0.01), \
                        patch.dict(imagine._poll, {"last": 0.0, "wait": 0, "lock": None}):
                    try:
                        return await imagine.pollinations("cat", "wide", warn)
                    except imagine.ImageError as e:
                        return str(e)
        return asyncio.run(run()), len(codes) - len(left), told

    def test_retries(self):
        data, n, told = self.go(503, 429, 200)
        self.assertEqual((data[:2], n, told), (b"\xff\xd8", 3, [2, 3]))
        text, n, _ = self.go(503, 503, 503, 200)
        self.assertIn("перегружен", text)
        self.assertEqual(n, 3)
        self.assertIn("отклонил", self.go(400, 200)[0])  # просьбу не приняли — не долбим


class Cog(unittest.TestCase):
    def setUp(self):
        from cogs.pictures import Pictures
        self.bot = b = MagicMock(home_id=5)
        b.db = DB(":memory:")
        b.num.side_effect = lambda g, k: {"image_daily": 3, "image_person": 2}[k]
        b.feature.return_value = True
        b.plan.return_value = "free"
        self.boss = False
        b.has.side_effect = lambda m, keys: list(keys) == list(config.FAMILY_PLUS) or self.boss
        self.cog = Pictures(b)
        self.g = MagicMock(id=5)
        self.m = MagicMock(id=11, guild=self.g, display_name="Ваня")

    def paint(self, **kw):
        ch = MagicMock()
        ch.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
        jobs = []
        self.bot.spawn.side_effect = jobs.append
        import discord
        self.bot.embed.side_effect = lambda t, d, c, g: discord.Embed(title=t, description=d, color=c)
        self.bot.ai_for.return_value = ai(kw.get("reply") or {"ok": True, "prompt": "cars", "shape": "wide", "title": "К"})
        line = self.cog.start(ch, self.m, "кортеж")
        if jobs:
            async def run():
                with patch.object(imagine, "draw", AsyncMock(return_value=(jpeg(), "Cloudflare"))):
                    await jobs[0]
            asyncio.run(run())
        return line, ch

    def test_draw_and_limits(self):
        line, ch = self.paint()
        self.assertTrue(line.startswith("🎨"))
        kw = ch.send.return_value.edit.await_args.kwargs
        self.assertEqual(len(kw["view"].children), 4)
        self.assertEqual(self.bot.db.one("SELECT prompt FROM pictures")["prompt"], "cars")
        self.assertEqual(imagine.used(self.bot.db, 5, 11), 1)
        self.paint()
        self.assertIn("лимит", self.paint()[0])        # личный — 2
        self.boss = True
        self.paint()                                   # руководству личный лимит не мешает
        self.assertIn("кончились", self.paint()[0])    # семейный — 3

    def test_refusal_returns_quota(self):
        _, ch = self.paint(reply={"ok": False, "why": "нельзя"})
        self.assertIn("Такое не рисую", ch.send.return_value.edit.await_args.kwargs["content"])
        self.assertEqual(imagine.used(self.bot.db, 5), 0)
        self.assertFalse(self.cog.busy)

    def test_host_key_only_for_paid(self):
        self.bot.db.gset(5, imagine.KEY, imagine.pack("a" * 32, "t" * 30))
        other = MagicMock(id=6)
        self.assertEqual(self.cog.creds(other), (None, False))
        self.bot.plan.return_value = "plus"
        self.assertEqual(self.cog.creds(other)[0], ("a" * 32, "t" * 30))
        self.assertTrue(self.cog.creds(self.g)[1])

    def test_publish_needs_rights(self):
        inter = MagicMock()
        inter.response.send_message = AsyncMock()
        self.bot.get_guild.return_value = self.g
        asyncio.run(self.cog.publish(inter, {"guild_id": 5, "title": "t"}))
        self.assertIn("⛔", inter.response.send_message.await_args.args[0])


class Speech(unittest.TestCase):
    def test_action_wired(self):
        from cogs import assistant as a
        self.assertTrue("image" in a.PERMS and "image" in a.LABEL and "image" in a.SAFE and "image" in a.FOR_ALL)
        self.assertIn("- image:", a.SYSTEM_LITE)
        self.assertTrue(alive.TYPES <= a.ASK)

    def test_proceed_answers_in_own_words(self):
        from cogs.assistant import INFO, Assistant
        bot = MagicMock()
        bot.db = DB(":memory:")
        bot.feature.return_value = True
        bot.brand.side_effect = lambda g, t: t
        bot.ai_for.return_value = ai({"answer": "Ваня впереди всех.", "list": False})
        cog = Assistant(bot)
        cog.analyse = AsyncMock(return_value=None)  # аналитик не справился — готовая справка своими словами
        cog.run = AsyncMock(return_value=[INFO + "1. Ваня — 🎙 5 ч"])
        ctx, send = MagicMock(), AsyncMock()
        ctx.guild.id = 5
        asyncio.run(cog.proceed(ctx, "кто самый активный?", send, [{"type": "top"}], ""))
        self.assertEqual(send.await_args_list[0].kwargs["content"], "Ваня впереди всех.")
        bot.feature.return_value = False
        send.reset_mock()
        asyncio.run(cog.proceed(ctx, "кто самый активный?", send, [{"type": "top"}], ""))
        self.assertIn("5 ч", send.await_args_list[0].kwargs["content"])


class SiteKey(unittest.TestCase):
    def test_save_cf(self):
        from cogs.web import Web
        bot = MagicMock()
        bot.db = DB(":memory:")
        w, g = Web.__new__(Web), MagicMock(id=5)
        w.bot = bot
        good = {"cf:account": "a" * 32, "cf:token": "t" * 30}
        with patch.object(imagine, "cloudflare", AsyncMock(side_effect=imagine.Limited("Ключ не подходит"))):
            self.assertIn("не подходит", asyncio.run(w.save_cf(g, good))[1])
        self.assertIsNone(imagine.creds(bot.db, 5))
        with patch.object(imagine, "cloudflare", AsyncMock(return_value=b"x")):
            self.assertIsNone(asyncio.run(w.save_cf(g, good))[1])
        self.assertTrue(imagine.creds(bot.db, 5))
        self.assertNotIn("t" * 30, w.cf_block(g) + json.dumps(bot.db.gget(5, imagine.KEY)))
        self.assertEqual(asyncio.run(w.save_cf(g, {})), (None, None))
        asyncio.run(w.save_cf(g, {"cf:account": "-"}))
        self.assertIsNone(imagine.creds(bot.db, 5))


if __name__ == "__main__":
    unittest.main()
