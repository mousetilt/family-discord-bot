# -*- coding: utf-8 -*-
"""Обложки новостей (core/newsart), фото из ретрансляции и RSS, API объявлений для Claude (core/webapi)."""
import asyncio
import io
import json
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

    def test_ping_ranks(self):
        """Объявление зовёт только названные ранги — по привязке семьи; роли нет — отказ до публикации."""
        async def fn(c, bot, cog, g):
            def role(rid, name, people):
                r = MagicMock(spec=w.discord.Role, id=rid, mention=f"<@&{rid}>", members=[0] * people, mentionable=False)
                r.name = name
                r.is_default.return_value = False
                return r
            roles = {301: role(301, "Салаги", 2), 302: role(302, "Свои", 7), 303: role(303, "Свои-2", 1)}
            g.get_role.side_effect = roles.get
            main = {"newbie": 301, "member": 302}
            bot.role.side_effect = lambda guild, key: roles.get(main.get(key))
            bot.role_ids.side_effect = lambda guild, keys: {302, 303, 999} if keys == ["member"] else {main[k] for k in keys if k in main}
            news = MagicMock(spec=w.discord.TextChannel, id=900, send=AsyncMock(return_value=MagicMock(jump_url="https://d/1")))
            news.name = "объявления"
            g.get_channel.side_effect = lambda cid: news if cid == 900 else None
            bot.ch.side_effect = lambda guild, key: news if key == "news" else None
            bot.embed.side_effect = lambda t, d, col, guild: w.discord.Embed(title=t, description=d)
            bot.get_guild.side_effect = lambda gid: g if gid == 5 else None
            bot.get_user.return_value = None
            cog.api_user = AsyncMock(return_value=LEAD)

            async def post(path, **body):
                r = await c.post("/api/v1/drafts" + path, json=body)
                return r.status, await r.json()
            code, res = await post("", guild_id="5", title="Сбор", text="т", ping="Member, newbie")
            d = res["draft"]
            self.assertEqual((code, d["ping"]), (200, "newbie,member"))
            for part in ("Новички — роль @Салаги (2 чел.)", "роль @Свои (7 чел.), роль @Свои-2"):
                self.assertIn(part, d["who"])
            shown = (await (await c.get(f"/api/v1/drafts/{d['id']}")).json())["draft"]
            self.assertEqual(shown["who"], d["who"])
            row = dict(bot.db.one("SELECT * FROM api_drafts"))
            self.assertIn("позовёт: " + d["who"], cog.api_embed(g, row, preview=True).footer.text)
            for bad, why in (("senior", "Старший состав"), ("member,senior", "Старший состав"), ("member,everyone", "ping"), ("leader", "ping")):
                code, res = await post(f"/{d['id']}/edit", ping=bad)
                self.assertEqual(code, 400, bad)
                self.assertIn(why, res["error"])
            # роль удалили, пока черновик ждал, или бот не может её позвать — не публикуем, черновик цел
            gone = roles.pop(301)
            code, res = await post(f"/{d['id']}/publish")
            self.assertEqual((code, "Новички" in res["error"]), (400, True))
            roles[301] = gone
            news.permissions_for.return_value.mention_everyone = False
            self.assertIn("не придёт", (await post(f"/{d['id']}/publish"))[1]["error"])
            news.send.assert_not_awaited()
            news.permissions_for.return_value.mention_everyone = True
            self.assertEqual((await post(f"/{d['id']}/publish"))[0], 200)
            kw = news.send.await_args.kwargs
            self.assertEqual(kw["content"], "<@&301> <@&302> <@&303>")
            am = kw["allowed_mentions"]
            self.assertEqual((am.everyone, am.users, [r.id for r in am.roles]), (False, False, [301, 302, 303]))
            # старые черновики: пинг, как раньше
            for ping, want in (("", None), (None, None), ("here", "@here"), ("everyone", "@everyone"), ("news", None)):
                did = bot.db.q("INSERT INTO api_drafts(guild_id, user_id, channel_id, title, text, ping, created) VALUES(5,?,900,'т','т',?,0)",
                               LEAD, ping).lastrowid
                self.assertEqual((await post(f"/{did}/publish"))[0], 200, ping)
                self.assertEqual(news.send.await_args.kwargs["content"], want, ping)
        self.run_app(fn)

    def test_held_request_dies_with_the_key(self):
        """Ключ утёк, чужой открыл запрос и придержал конец тела, а владелец сменил ключ: дослали — уже поздно."""
        async def fn(c, bot, cog, g):
            bot.db.set(webapi.HASH, webapi.token_hash("shv_old"))
            bot.db.set(webapi.USER, LEAD)
            body, gate = json.dumps({"guild_id": "5", "title": "Чужое", "text": "x", "image": "plain"}).encode(), asyncio.Event()

            async def slow():
                yield body[:10]
                await gate.wait()
                yield body[10:]
            t = asyncio.create_task(c.post("/api/v1/drafts", data=slow(),
                                           headers={"Authorization": "Bearer shv_old", "Content-Type": "application/json"}))
            await asyncio.sleep(0.2)
            bot.db.set(webapi.HASH, webapi.token_hash("shv_new"))
            gate.set()
            self.assertEqual((await t).status, 401)
            self.assertEqual(bot.db.one("SELECT COUNT(*) n FROM api_drafts")["n"], 0)
            with patch.object(webapi, "BODY_SEC", 0.1):
                gate.clear()
                r = await c.post("/api/v1/drafts", data=slow(), headers={"Authorization": "Bearer shv_new", "Content-Type": "application/json"})
                self.assertEqual(r.status, 408)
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
        # своя картинка файлом: приходит в запросе, негодная — отказ, прежняя остаётся
        import base64
        import io as _io
        from PIL import Image
        b = _io.BytesIO()
        Image.new("RGB", (1200, 800), (90, 10, 10)).save(b, "JPEG")
        r = await c.post(f"/api/v1/drafts/{d['id']}/image", json={"image": "file", "image_data": base64.b64encode(b.getvalue()).decode()}, headers=h)
        self.assertEqual((r.status, (await r.json())["draft"]["has_image"]), (200, True))
        for bad in ("не base64", base64.b64encode(b"<svg>").decode(), ""):
            r = await c.post(f"/api/v1/drafts/{d['id']}/image", json={"image": "file", "image_data": bad}, headers=h)
            self.assertEqual(r.status, 400, bad)
        r = await c.get(f"/api/v1/drafts/{d['id']}/image", headers=h)
        self.assertEqual(await r.read(), b.getvalue())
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
        # опечатка в опубликованном: правится то же сообщение, без нового пинга, картинка остаётся
        msg = MagicMock(edit=AsyncMock(), embeds=[MagicMock(image=MagicMock(url="https://cdn.discordapp.com/x/cover.png"))])
        news.fetch_message = AsyncMock(return_value=msg)
        with patch("core.newsart.fetch_image", AsyncMock(return_value=b"\x89PNG-picture")):
            r = await c.post(f"/api/v1/drafts/{d['id']}/fix", json={"text": "Счёт 56339", "ping": "everyone", "channel_id": 6}, headers=h)
        self.assertEqual((r.status, (await r.json())["url"]), (200, sent.jump_url))
        news.fetch_message.assert_awaited_once_with(1)
        kw = msg.edit.await_args.kwargs
        self.assertEqual((kw["embed"].description, kw["embed"].title, kw["embed"].image.url), ("Счёт 56339", "📢 Сбор в 20:00", "attachment://cover.png"))
        self.assertEqual((len(kw["attachments"]), "content" in kw, news.send.await_count), (1, False, 1))
        self.assertEqual(bot.db.one("SELECT text, channel_id FROM api_drafts WHERE id=?", d["id"])["text"], "Счёт 56339")
        news.fetch_message.side_effect = w.discord.NotFound(MagicMock(status=404, reason="x"), "нет")
        r = await c.post(f"/api/v1/drafts/{d['id']}/fix", json={"text": "x"}, headers=h)
        self.assertEqual(r.status, 404)
        r = await c.post("/api/v1/drafts", json={"guild_id": "5", "title": "Другое", "text": "т"}, headers=h)
        r = await c.post(f"/api/v1/drafts/{(await r.json())['draft']['id']}/fix", json={"text": "x"}, headers=h)
        self.assertEqual(r.status, 409)  # черновик правят через edit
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


class TreasuryCards(unittest.TestCase):
    """Казна картинками: табло на панели и чек к операции."""

    def setUp(self):
        from core.db import DB
        from cogs.treasury import RECOUNT_SCHEMA, Treasury
        self.db = DB(":memory:")
        self.db.c.executescript(RECOUNT_SCHEMA)
        self.bot = MagicMock()
        self.bot.db = self.db
        self.bot.feature.return_value = True
        self.bot.is_home.return_value = True
        self.bot.family.return_value = {"name": "Ульяновы"}
        self.bot.family_members.return_value = []
        self.bot.role.return_value = None
        self.g = types.SimpleNamespace(id=5, guild_id=5, name="Тест", icon=None, get_member=lambda uid: None)
        self.tr = Treasury.__new__(Treasury)
        self.tr.bot = self.bot

    def test_board_and_receipt(self):
        from PIL import Image
        from core import panelart, treasuryart as ta
        t = int(time.time())
        for kind, amount, reason, ago in (("in", 5_000_000, "продажа 🚗", 20), ("out", 250_000, "ремонт после ДТП", 3),
                                          ("due", 100_000, "взнос", 1), ("out", 1_200_000, "зарплата: неделя", 0)):
            self.db.q("INSERT INTO treasury_tx(guild_id,user_id,actor_id,amount,kind,reason,ts) VALUES(5,NULL,2,?,?,?,?)",
                      amount, kind, reason, t - ago * 86400)
        self.db.q("INSERT INTO treasury_tx(guild_id,user_id,actor_id,amount,kind,reason,ts) VALUES(6,NULL,2,999,'in','чужое',?)", t)
        self.db.q("INSERT INTO fines(guild_id,user_id,actor_id,amount,reason,ts) VALUES(5,7,2,50000,'опоздание',?)", t)
        d = self.tr.board_data(self.g)
        self.assertEqual(d["balance"], 5_000_000 - 250_000 + 100_000 - 1_200_000)  # чужая семья не считается
        self.assertEqual((d["week_in"], d["week_out"], d["week_due"]), (0, 1_450_000, 100_000))
        self.assertEqual((d["fines_people"], d["fines_sum"]), (1, 50_000))
        self.assertEqual(len(d["points"]), 31)
        self.assertEqual((d["points"][9][1], d["points"][11][1], d["points"][-1][1]), (0, 5_000_000, d["balance"]))  # по дням
        self.assertEqual(d["recent"][0][0], "salary")
        jpg = asyncio.run(self.tr.board_jpg(self.g))
        self.assertEqual((Image.open(io.BytesIO(jpg)).format, Image.open(io.BytesIO(jpg)).size), ("JPEG", (panelart.W, 720)))
        self.assertEqual(set(panelart.RECEIPT), set(ta.KINDS))
        for kind in ta.KINDS:
            img = panelart.receipt({"home": True, "name": "Ульяновы"}, dict(kind=kind, amount=123456, who="Петя 🦊", reason="за **что-то** <@1>",
                                                                            actor="Глава", balance=-5, when=t))
            self.assertEqual(Image.open(io.BytesIO(img)).size, (panelart.W, 400))
        self.assertEqual(ta.short(3_450_000), "3,45 млн")
        self.assertEqual(ta.short(-900_000), "−900 тыс")
        self.assertEqual(ta.plain("Петя 🦊 **жирный** <@1>"), "Петя жирный")
        self.bot.feature.return_value = False  # картинки выключены — табло нет
        self.assertIsNone(asyncio.run(self.tr.board_jpg(self.g)))

    def test_only_cards_toggle_matters(self):
        """treasury:cards — главный для казны: общий тумблер картинок на панелях её не выключает."""
        self.bot.feature.side_effect = lambda g, k: k != "service:boards"
        self.assertEqual(asyncio.run(self.tr.board_jpg(self.g))[:2], b"\xff\xd8")
        self.bot.feature.side_effect = lambda g, k: k != "treasury:cards"
        self.assertIsNone(asyncio.run(self.tr.board_jpg(self.g)))

    def test_journal_sends_card(self):
        ch = MagicMock()
        ch.send = AsyncMock()
        self.bot.ch.side_effect = lambda g, key: ch if key == "treasury_log" else None
        self.bot.get_cog.return_value = None
        self.bot.log = AsyncMock()
        asyncio.run(self.tr.journal(self.g, "➖ Расход", card=dict(kind="out", amount=5, reason="ДТП", actor="Глава",
                                                                     balance=10)))
        kw = ch.send.await_args.kwargs
        self.assertEqual(kw["file"].fp.read(2), b"\xff\xd8")
        self.assertEqual((kw["embed"].description, kw["embed"].image.url), ("➖ Расход", None))  # чек — над текстом, а не внутри
        self.bot.log.assert_not_awaited()
        self.bot.feature.return_value = False
        asyncio.run(self.tr.journal(self.g, "➖ Расход", card=dict(kind="out", amount=5)))
        self.bot.log.assert_awaited()  # без картинок — обычная запись


class Recount(unittest.TestCase):
    """Перерасчёт казны: старт с реального остатка, история в архиве, взносы периода целы, отмена."""

    def setUp(self):
        from core.db import DB
        from cogs.treasury import RECOUNT_SCHEMA, Treasury
        self.db = DB(":memory:")
        self.db.c.executescript(RECOUNT_SCHEMA)
        self.bot = MagicMock()
        self.bot.db = self.db
        self.bot.feature.side_effect = lambda g, k: k != "treasury:cards"
        self.bot.family_members.return_value = []
        self.bot.log = AsyncMock()
        self.bot.get_cog.return_value = None
        self.g = types.SimpleNamespace(id=5, guild_id=5, name="Тест", get_member=lambda uid: None)
        self.tr = Treasury.__new__(Treasury)
        self.tr.bot = self.bot
        self.actor = types.SimpleNamespace(id=2, mention="<@2>", display_name="Глава")

    def add(self, kind, amount, ago_days=0, gid=5):
        self.db.q("INSERT INTO treasury_tx(guild_id,user_id,actor_id,amount,kind,reason,ts) VALUES(?,7,2,?,?,?,?)",
                  gid, amount, kind, "x", int(time.time()) - ago_days * 86400)

    def test_recount_and_undo(self):
        self.db.gset(5, "dues:amount", 100_000)
        self.db.gset(5, "dues:period", "month")
        self.add("in", 5_000_000, 60)
        self.add("out", 1_000_000, 40)
        self.add("due", 100_000, 0)       # взнос текущего месяца — остаётся
        self.add("in", 777, 0, gid=6)     # чужая семья — не трогаем
        self.assertIn("4 100 000", self.tr.recount_preview(self.g, 3_000_000))
        text = asyncio.run(self.tr.recount(self.g, self.actor, 3_000_000))
        self.assertIn("3 000 000", text)
        self.assertEqual(self.tr.balance(5), 3_000_000)
        self.assertEqual(self.tr.balance(6), 777)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM treasury_archive")["n"], 2)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM treasury_tx WHERE guild_id=5 AND kind='due'")["n"], 1)
        self.assertEqual(self.tr.board_data(self.g)["recent"][0][0], "recount")
        asyncio.run(self.tr.recount_undo(self.g, self.actor))
        self.assertEqual(self.tr.balance(5), 4_100_000)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM treasury_archive")["n"], 0)
        self.assertIn("нечего", asyncio.run(self.tr.recount_undo(self.g, self.actor)))
        asyncio.run(self.tr.recount(self.g, self.actor, 0))  # «в казне пусто»
        self.assertEqual(self.tr.balance(5), 0)


class CoverQuality(unittest.TestCase):
    """Обложки: стили чередуются, мутные картинки отбраковываются и перерисовываются."""

    @staticmethod
    def pic(blur=0):
        from PIL import Image, ImageDraw, ImageFilter
        im = Image.new("RGB", (1024, 576), (30, 40, 60))
        d = ImageDraw.Draw(im)
        for i in range(0, 1024, 24):
            d.rectangle((i, 100 + (i * 7) % 300, i + 12, 576), fill=(200, (i * 3) % 255, 90))
            d.line((0, i // 2, 1024, 576 - i // 2), fill=(240, 240, 240), width=2)
        if blur:
            im = im.filter(ImageFilter.GaussianBlur(blur))
        out = io.BytesIO()
        im.save(out, "PNG")
        return out.getvalue()

    def test_tech_check(self):
        sharp, why = newsart.tech_check(self.pic())
        self.assertGreaterEqual(sharp, 6)
        self.assertEqual(why, "")
        self.assertEqual(newsart.tech_check(self.pic(blur=4))[1], "мутная")
        self.assertEqual(newsart.tech_check(b"xx")[1], "битый файл")

    def test_art_rotation(self):
        from core.db import DB
        db = DB(":memory:")
        seen = []
        for _ in range(6):
            a = newsart.pick_art(db, 5)
            self.assertNotIn(a, seen[-3:])
            newsart.remember_art(db, 5, a)
            seen.append(a)
        self.assertEqual(newsart.pick_art(db, 5, "clay"), "clay")

    def test_retry_until_good(self):
        from core import imagine
        from core.db import DB
        bot = MagicMock()
        bot.db = DB(":memory:")
        bot.get_cog.return_value = None
        bot.ai_for.return_value = types.SimpleNamespace(on=True, vision=False)
        g = types.SimpleNamespace(id=5)
        draws = AsyncMock(side_effect=[(self.pic(blur=4), "P"), (self.pic(), "P")])
        info = {}
        with patch.object(imagine, "compose", AsyncMock(return_value={"prompt": "a cat", "shape": "wide", "title": "x"})), \
                patch.object(imagine, "draw", draws):
            data = asyncio.run(newsart.ai_background(bot, g, "Тема", "текст", "fun", "comic", info))
        self.assertEqual(draws.await_count, 2)  # мутную отбраковали, вторую взяли
        self.assertEqual(data, self.pic())
        self.assertEqual((info["art"], info["tries"]), ("comic", 2))
        self.assertIn("мутная", info["notes"][0])
        self.assertIn("comic book", draws.await_args.args[0])  # стиль попал в описание
        # ИИ-проверяющий сказал «уродливые лица» — рисуем ещё раз
        bot.ai_for.return_value = types.SimpleNamespace(on=True, vision=True)
        draws = AsyncMock(return_value=(self.pic(), "P"))
        judge = AsyncMock(side_effect=[{"score": 9, "faces_ok": False, "why": "кривые лица"},
                                       {"score": 8, "sharp": True, "why": "ок"}])
        bot.ai_for.return_value.ask_json = judge
        with patch.object(imagine, "compose", AsyncMock(return_value={"prompt": "a cat", "shape": "wide", "title": "x"})), \
                patch.object(imagine, "draw", draws):
            asyncio.run(newsart.ai_background(bot, g, "Тема", "текст", "fun", None, info))
        self.assertEqual(draws.await_count, 2)
        self.assertEqual(info["score"], 8)
        # все три попытки плохие (4/10) — картинку не ставим, будет обложка без рисунка
        draws = AsyncMock(return_value=(self.pic(), "P"))
        bot.ai_for.return_value.ask_json = AsyncMock(return_value={"score": 4, "why": "мыло"})
        with patch.object(imagine, "compose", AsyncMock(return_value={"prompt": "a cat", "shape": "wide", "title": "x"})), \
                patch.object(imagine, "draw", draws):
            self.assertIsNone(asyncio.run(newsart.ai_background(bot, g, "Тема", "текст", "fun", None, info)))
        self.assertEqual(draws.await_count, newsart.TRIES)
        self.assertIn("без рисунка", info["notes"][-1])
