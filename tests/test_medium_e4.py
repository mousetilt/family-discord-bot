# -*- coding: utf-8 -*-
"""Средние и мелкие находки аудита, участок e4: объявления, ретранслятор, форум, игра, голос, юрист, слежка, картинки. Без сети."""
import asyncio
import io
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import imagine, newsart, uploads
from tests.discord_stand import GID, fail
from tests.test_medium_e2 import People


def picture(w, h, fmt="PNG", **kw):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (w, h), (40, 90, 160)).save(out, fmt, **kw)
    return out.getvalue()


def text_channel(cid=70, name="новости"):
    c = MagicMock(spec=discord.TextChannel, id=cid, mention=f"<#{cid}>")
    c.name = name
    c.send = AsyncMock()
    c.permissions_for.return_value = discord.Permissions.all()
    return c


def press(user, **kw):
    """Нажатие кнопки: ответы бота — в .said."""
    i = MagicMock(user=user, **kw)
    i.said = []
    for box, names in ((i.response, ("send_message", "edit_message", "defer", "send_modal")), (i.followup, ("send",)),
                       (i, ("edit_original_response",))):
        for n in names:
            async def say(*a, _n=n, **k):
                i.said.append(str(a[0] if a else k.get("content")))
            setattr(box, n, AsyncMock(side_effect=say))
    return i


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = People()
        self.bot, self.g = self.p.bot, self.p.g
        self.news = text_channel()
        self.bot.db.gset(GID, "ch:news", 70)
        self.g.get_channel.side_effect = lambda i: self.news if i == 70 else None
        self.g.me = MagicMock()
        self.bot.get_guild = lambda i: self.g if i == GID else None
        self.lead, self.boy = self.p.add(1, "leader"), self.p.add(2, "member")
        for p in (patch.object(type(self.bot), "home_guilds", [self.g]), patch.object(self.bot, "is_family", lambda g: True)):
            p.start()
            self.addCleanup(p.stop)
        self.bot.log = AsyncMock()

    async def bg(self):
        for t in list(self.bot.__dict__.get("_bg_tasks", ())):
            await asyncio.wait([t])


class Announce(Base):
    def setUp(self):
        super().setUp()
        from cogs import automation
        self.mod = automation
        with patch.object(automation.tasks.Loop, "start"):
            self.au = automation.Automation(self.bot)

    async def tick(self, ago, **kw):
        rid = self.bot.db.q("INSERT INTO scheduled(guild_id, author_id, title, text, ping_all, voice, run_at) VALUES(?,?,?,?,?,?,?)",
                            GID, 1, "Сбор сегодня", "в 20:00", 1, kw.get("voice", 0), int(time.time()) - ago).lastrowid
        await self.au.sched_loop.coro(self.au)
        return rid, self.status(rid)

    def status(self, rid):
        return self.bot.db.one("SELECT status FROM scheduled WHERE id=?", rid)["status"]

    async def test_late_asks_author(self):
        """С-119: опоздало больше чем на два часа — само не выходит, решает автор; второе нажатие ничего не публикует."""
        rid, st = await self.tick(3 * 3600)
        self.news.send.assert_not_awaited()
        self.assertEqual(st, "late")
        self.assertIn("не вышло", self.lead.send.await_args.args[0])
        ids = [c.custom_id for c in self.lead.send.await_args.kwargs["view"].children]
        self.assertEqual(ids, [f"schl:pub:{rid}", f"schl:del:{rid}"])
        no = press(self.boy)
        await self.au.late_decide(no, "pub", rid)
        self.assertIn("⛔", no.said[0])
        yes = [press(self.lead), press(self.lead)]
        await asyncio.gather(*(self.au.late_decide(i, "pub", rid) for i in yes))
        self.news.send.assert_awaited_once()
        self.assertEqual(self.status(rid), "done")
        self.assertEqual((await self.tick(3600))[1], "done")  # час — ещё выходит само

    async def test_module_off_and_gather(self):
        self.bot.db.gset(GID, "mod:auto:schedule", "0")
        self.assertEqual((await self.tick(5))[1], "late")
        self.news.send.assert_not_awaited()
        self.au.fire_reminder = AsyncMock()
        for kind, ago in (("gather", 1200), ("remind", 1200)):
            self.au.remind_later(self.g, kind, time.time() - ago, user_id=2)
        await self.au.sched_loop.coro(self.au)
        self.assertEqual([c.args[0]["kind"] for c in self.au.fire_reminder.await_args_list], ["remind"])

    async def test_voice_apart(self):
        """С-120: озвучка не держит очередь и не портит вышедшее объявление."""
        music = MagicMock(voice_targets=lambda g: [])
        gate = asyncio.Event()

        async def slow(*a, **k):
            await gate.wait()
            raise RuntimeError("голос упал")
        music.announce = slow
        self.bot.get_cog = lambda n: music if n == "Music" else None
        rid, st = await asyncio.wait_for(self.tick(5, voice=1), 2)
        self.assertEqual(st, "done")
        gate.set()
        with self.assertLogs("family-bot", "ERROR"):
            await self.bg()
            await asyncio.sleep(0)
        self.assertEqual(self.status(rid), "done")

    async def test_failure_says_why(self):
        self.news.send.side_effect = fail(400, 50035, "Invalid Form Body")
        with self.assertLogs("family-bot.auto", "ERROR"):
            _, st = await self.tick(5)
        self.assertEqual(st, "fail")
        self.assertIn("Invalid Form Body", self.bot.log.await_args.args[1])
        self.assertIn("Invalid Form Body", self.lead.send.await_args.args[0])

    async def test_feed_address(self):
        """С-10: внутренний адрес хостинга лентой не станет."""
        self.assertIsNone(await self.au.fetch_feed("http://127.0.0.1:26076/rss"))

    async def test_relay_isolated(self):
        """С-207: сбой и медленный ИИ одной семьи не останавливают остальных."""
        fams = [discord.Object(i) for i in range(1, 5)]
        seen, gate = [], asyncio.Event()
        self.bot.db.gset(2, "relay:rss", "https://x")
        self.bot.feature = lambda g, k: True

        async def catchup(g, until):
            if g.id == 1:
                await gate.wait()
            if g.id == 2:
                raise OSError("нет места")
            seen.append(g.id)
        self.au.relay_catchup, self.au.fetch_feed = catchup, AsyncMock(side_effect=OSError("диск"))
        with patch.object(type(self.bot), "home_guilds", fams), self.assertLogs("family-bot.auto", "ERROR") as logs:
            t = asyncio.create_task(self.au.rss_loop.coro(self.au))
            await asyncio.sleep(0.05)
            self.assertEqual(seen, [3, 4])
            gate.set()
            await t
        self.assertEqual((sorted(seen), len(logs.records)), ([1, 3, 4], 2))

    async def test_cover_without_place(self):
        """С-207: на диске нет места — новость выходит без обложки."""
        with patch.object(newsart, "cover", AsyncMock(return_value=b"png")), \
                patch.object(uploads, "save_post", side_effect=OSError("нет места")), self.assertLogs("family-bot.auto", "ERROR"):
            self.assertIsNone(await self.au.make_cover(self.g, "т", "т"))

    async def test_long_queue(self):
        """М-54: длинная очередь помещается и листается."""
        for i in range(45):
            self.bot.db.q("INSERT INTO scheduled(guild_id, author_id, title, text, run_at) VALUES(?,?,?,'',?)", GID,
                          10 ** 18, "Очень длинный заголовок объявления о сборе " * 3, int(time.time()) + 100 + i)
        i = press(self.lead, guild=self.g)
        await self.au.c_sched_list.callback(self.au, i)
        kw = i.response.send_message.await_args.kwargs
        self.assertLessEqual(len(kw["embed"].description), 4096)
        self.assertIn("страница 1 из 3", kw["embed"].footer.text)
        await kw["view"].children[2].callback(i)
        self.assertIn("страница 2 из 3", i.response.edit_message.await_args.kwargs["embed"].footer.text)

    async def test_draft_cover_in_time(self):
        """М-72: рисунок не успел — обложка без него; черновик устарел — кнопки сняты и сказано, что делать."""
        async def cover(bot, g, title, text, mode, **kw):
            if mode == "ai":
                await asyncio.sleep(5)
            return mode.encode()
        with patch.object(self.mod, "COVER_SEC", 0.01), patch.object(newsart, "cover", cover):
            self.assertEqual(await self.au.cover_png(self.g, "т", "т", "ai"), b"plain")
        v = self.mod.DraftView(self.au, 1, "pr", "т", "т", "т")
        v.last = press(self.lead)
        await v.on_timeout()
        self.assertIn("/черновик", v.last.said[0])


class Pictures(Base):
    def setUp(self):
        super().setUp()
        from cogs.pictures import Pictures as Cog
        self.cog = Cog(self.bot)

    def row(self, **kw):
        return {"id": 1, "guild_id": GID, "user_id": 2, "prompt": "cat", "shape": "wide", "title": "Кот", "src_msg": None, **kw}

    async def test_fast_presses(self):
        """С-197: быстрые нажатия — одна картинка и одно место в лимите; отказали в ответе — место вернулось."""
        self.cog.paint = AsyncMock()

        async def slow(*a, **k):
            await asyncio.sleep(0)
        clicks = [press(self.boy) for _ in range(5)]
        for c in clicks:
            c.response.send_message = AsyncMock(side_effect=slow)
        await asyncio.gather(*(self.cog.again(c, self.row()) for c in clicks))
        await self.bg()
        self.assertEqual((self.cog.paint.await_count, imagine.used(self.bot.db, GID, 2)), (1, 1))
        self.cog.busy.clear()
        bad = press(self.boy)
        bad.response.send_message = AsyncMock(side_effect=fail(404, 10062))
        with self.assertRaises(discord.NotFound):
            await self.cog.again(bad, self.row())
        self.assertEqual((self.cog.busy, imagine.used(self.bot.db, GID)), (set(), 1))

    async def test_covers_share_limit(self):
        """С-197: обложки тратят общий лимит семьи и без него не рисуются."""
        self.bot.get_cog = lambda n: self.cog
        self.bot.db.gset(GID, "set:image_daily", 2)
        draw = AsyncMock(return_value=(picture(64, 64), "x"))  # слишком мелкая — просит ещё попытку
        info = {}
        with patch.object(imagine, "compose", AsyncMock(return_value={"prompt": "p"})), patch.object(imagine, "draw", draw):
            await newsart.ai_background(self.bot, self.g, "Т", "т", info=info)
        self.assertEqual((draw.await_count, imagine.used(self.bot.db, GID)), (2, 2))
        self.assertIn("картинки семьи на сегодня кончились", info["notes"])
        self.assertIn("кончились", self.cog.deny(self.g, self.boy))

    def test_huge_pictures(self):
        """С-139: предел по числу точек — до распаковки; узкая полоса не раздувается."""
        big = picture(7700, 7700)
        self.assertLess(len(big), 1_000_000)
        from PIL import Image
        with patch.object(Image.Image, "convert", side_effect=AssertionError("распаковали")), \
                self.assertRaisesRegex(imagine.ImageError, "огромная"):
            imagine.prepare(big)
        with self.assertRaises(ValueError):
            newsart._cover_crop(Image.open(io.BytesIO(picture(20, 1500))))
        phone = Image.open(io.BytesIO(picture(7000, 5000, "JPEG")))
        self.assertLessEqual(max(uploads.shrink(phone, 1024).size), 2048)
        self.assertEqual(newsart._cover_crop(Image.open(io.BytesIO(picture(900, 1600)))).size, (newsart.W, newsart.H))


if __name__ == "__main__":
    unittest.main()
