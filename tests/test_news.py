# -*- coding: utf-8 -*-
"""Обложки новостей (core/newsart), фото из ретрансляции и RSS, API объявлений для Claude (core/webapi)."""
import asyncio
import io
import os
import time
import types
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from core import newsart, webapi  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402


class Poster(unittest.TestCase):
    def test_poster_sizes(self):
        from PIL import Image
        png = newsart.poster("📢 Сбор в субботу в 20:00 — **всем быть**", "Ульяновы", "ОБЪЯВЛЕНИЕ")
        self.assertEqual(Image.open(io.BytesIO(png)).size, (newsart.W, newsart.H))
        bg = io.BytesIO()
        Image.new("RGB", (300, 900), (10, 200, 30)).save(bg, "JPEG")
        png = newsart.poster("Очень длинный заголовок " * 12, background=bg.getvalue(), accent="#ff0000")
        self.assertEqual(Image.open(io.BytesIO(png)).size, (newsart.W, newsart.H))
        png = newsart.poster("x", background=b"not an image")  # битый фон — градиент
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_clean_title_and_color(self):
        self.assertEqual(newsart.clean_title("📢 **Сбор** <@&123> сегодня"), "Сбор сегодня")
        self.assertEqual(newsart._rgb("#102030"), (16, 32, 48))
        self.assertEqual(newsart._rgb("мусор"), newsart.GOLD)

    def test_cover_falls_back_without_ai(self):
        bot = MagicMock()
        bot.family.return_value = {"name": "Ульяновы"}
        bot.db.gget.return_value = None
        g = types.SimpleNamespace(id=5)
        with patch.object(newsart, "ai_background", AsyncMock(return_value=None)):
            png = asyncio.run(newsart.cover(bot, g, "Новость", "текст", "ai"))
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertIsNone(asyncio.run(newsart.cover(bot, g, "Новость", "", "none")))

    def test_fetch_image_only_https(self):
        self.assertIsNone(asyncio.run(newsart.fetch_image("http://example.com/a.png")))
        self.assertIsNone(asyncio.run(newsart.fetch_image("file:///etc/passwd")))


class RelayPhoto(unittest.TestCase):
    def test_message_image(self):
        from cogs.automation import message_image
        att = types.SimpleNamespace(content_type="image/png", url="https://cdn.discordapp.com/a.png")
        self.assertEqual(message_image(types.SimpleNamespace(attachments=[att], embeds=[])), att.url)
        emb = types.SimpleNamespace(image=types.SimpleNamespace(url="https://x/y.jpg"), thumbnail=None)
        self.assertEqual(message_image(types.SimpleNamespace(attachments=[], embeds=[emb])), "https://x/y.jpg")
        self.assertIsNone(message_image(types.SimpleNamespace(attachments=[], embeds=[])))

    def test_feed_image(self):
        from cogs.automation import parse_feed
        xml = ('<rss xmlns:media="http://search.yahoo.com/mrss/"><channel>'
               '<item><guid>1</guid><title>A</title><description>t</description>'
               '<enclosure url="https://x/1.jpg" type="image/jpeg"/></item>'
               '<item><guid>2</guid><title>B</title><description>&lt;img src="https://x/2.png"&gt; текст</description></item>'
               '<item><guid>3</guid><title>C</title><media:content url="https://x/3.jpg" medium="image"/></item>'
               '<item><guid>4</guid><title>D</title><description>без фото</description></item>'
               '</channel></rss>')
        items = parse_feed(xml)
        self.assertEqual([i[3] for i in items], ["https://x/1.jpg", "https://x/2.png", "https://x/3.jpg", None])
        ET.fromstring(xml)


class Api(unittest.TestCase):
    def run_app(self, fn):
        async def go():
            bot, g = make_bot()
            cog = w.Web(bot)
            cog.owner_ids = lambda: {LEAD}
            async with TestClient(TestServer(cog.make_app())) as c:
                await fn(c, bot, cog, g)
        with patch.object(webapi, "FAIL_PAUSE", 0):
            asyncio.run(go())

    def test_flow(self):
        async def fn(c, bot, cog, g):
            import tempfile
            from pathlib import Path
            from core import uploads
            tmp = tempfile.TemporaryDirectory()
            old = uploads.DIR
            uploads.DIR = Path(tmp.name)
            try:
                await self.flow(c, bot, cog, g)
            finally:
                uploads.DIR = old
                tmp.cleanup()
        self.run_app(fn)

    async def flow(self, c, bot, cog, g):
        sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
        c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
        r = await c.get("/admin")
        self.assertIn("Ключ для Claude", await r.text())
        r = await c.post("/admin/apikey", data={"csrf": w.csrf_of(sess), "a": "new"})
        self.assertIn("attachment", r.headers["Content-Disposition"])
        token = (await r.text()).splitlines()[0]
        self.assertTrue(token.startswith("shv_"))
        self.assertNotIn(token, bot.db.get(webapi.HASH))  # в базе только отпечаток
        c.session.cookie_jar.clear()
        r = await c.get("/api/v1/me", headers={"Authorization": "Bearer shv_wrong"})
        self.assertEqual(r.status, 401)
        h = {"Authorization": "Bearer " + token}
        # канал объявлений и участники
        news = MagicMock(spec=w.discord.TextChannel)
        news.id, news.name = 900, "объявления"
        news.permissions_for.return_value.send_messages = True
        sent = MagicMock()
        sent.jump_url = "https://discord.com/channels/5/900/1"
        news.send = AsyncMock(return_value=sent)
        g.text_channels = [news]
        g.get_channel.side_effect = lambda cid: news if cid == 900 else None
        bot.ch.side_effect = lambda guild, key: news if key == "news" else None
        bot.embed.side_effect = lambda t, d, col, guild: w.discord.Embed(title=t, description=d)
        bot.get_guild.side_effect = lambda gid: g if gid == 5 else None
        bot.get_user.return_value = None  # ЛС не шлём в тесте
        r = await c.get("/api/v1/me", headers=h)
        me = await r.json()
        self.assertEqual(me["families"][0]["news_channel_id"], 900)
        r = await c.post("/api/v1/drafts", json={"guild_id": 6, "title": "x"}, headers=h)
        self.assertEqual(r.status, 400)  # чужой сервер
        r = await c.post("/api/v1/drafts", json={"guild_id": "5", "title": "Сбор в 20:00", "text": "Всем быть",
                                                 "image": "plain", "ping": "everyone"}, headers=h)
        d = (await r.json())["draft"]
        self.assertTrue(d["has_image"])
        self.assertEqual((d["channel_id"], d["status"]), (900, "draft"))
        r = await c.get(f"/api/v1/drafts/{d['id']}/image", headers=h)
        self.assertTrue((await r.read()).startswith(b"\x89PNG"))
        r = await c.post(f"/api/v1/drafts/{d['id']}/edit", json={"ping": "бог"}, headers=h)
        self.assertEqual(r.status, 400)
        r = await c.post(f"/api/v1/drafts/{d['id']}/edit", json={"text": "Всем быть в войсе"}, headers=h)
        self.assertEqual((await r.json())["draft"]["text"], "Всем быть в войсе")
        r = await c.post(f"/api/v1/drafts/{d['id']}/publish", json={}, headers=h)
        res = await r.json()
        self.assertEqual(res["url"], sent.jump_url)
        kw = news.send.await_args.kwargs
        self.assertEqual(kw["content"], "@everyone")
        self.assertIn("file", kw)
        r = await c.post(f"/api/v1/drafts/{d['id']}/publish", json={}, headers=h)
        self.assertEqual(r.status, 409)  # дважды не публикуем
        self.assertEqual(news.send.await_count, 1)
        # ключ отключили — не работает
        c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
        await c.post("/admin/apikey", data={"csrf": w.csrf_of(sess), "a": "off"}, allow_redirects=False)
        c.session.cookie_jar.clear()
        r = await c.get("/api/v1/me", headers=h)
        self.assertEqual(r.status, 401)
        # ключ не владельца бота
        bot.db.set(webapi.HASH, webapi.token_hash(token))
        bot.db.set(webapi.USER, OWNER)
        r = await c.get("/api/v1/me", headers=h)
        self.assertEqual(r.status, 401)


if __name__ == "__main__":
    unittest.main()
