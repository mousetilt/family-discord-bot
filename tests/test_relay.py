# -*- coding: utf-8 -*-
"""Ретранслятор новостей: фиксы — тоже новость, сбой ИИ не теряет пост, пропуск виден руководству."""
import asyncio
import datetime as dt
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import automation as au
from core.db import DB

FIX = "Фиксы багов: при первой аренде автомобиля в квесте новичка транспорт будет с полным баком бензина."


class Relay(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.db.c.executescript(au.SCHEMA)
        for c in ("image", "cover", "raw", "source", "reason", "tries", "shown"):
            self.db.c.execute(f"ALTER TABLE relay_posts ADD COLUMN {c}")
        self.cmd, self.news = MagicMock(send=AsyncMock()), MagicMock(send=AsyncMock())
        self.ai = types.SimpleNamespace(on=True, ask_json=AsyncMock(return_value={"title": "Фиксы", "text": "• бак"}))
        bot = MagicMock()
        bot.db = self.db
        bot.user.id = 1
        bot.ai_for.return_value = self.ai
        bot.brand = lambda g, t: t
        bot.embed = lambda t, d, c, g: discord.Embed(title=t, description=d)
        bot.ch = lambda g, k: {"botcmd": self.cmd, "news": self.news}.get(k)
        self.cog = au.Automation.__new__(au.Automation)
        self.cog.bot, self.cog._relay_busy = bot, set()
        self.cog.make_cover = AsyncMock(return_value=None)
        self.g = MagicMock(spec=discord.Guild, id=5)

    def go(self, **k):
        async def f():
            return await self.cog.relay_process(self.g, 77, FIX, "#новости", **k)
        return asyncio.run(f())

    def row(self):
        return self.db.one("SELECT * FROM relay_posts WHERE message_id=77")

    def test_unseen_draft_is_sent_from_base(self):
        """Находка 6: черновик не дошёл, а в источнике новости уже нет — досылаем из базы (не старше недели)."""
        self.g.owner = MagicMock(send=AsyncMock())
        self.cmd.send.side_effect = discord.HTTPException(MagicMock(status=403, reason="x"), "нет прав")
        self.assertEqual(self.go(), "lost")
        self.cmd.send.side_effect = None
        self.cmd.send.reset_mock()

        def family():
            asyncio.run(self.cog.relay_family(self.g))
            return self.cmd.send.await_count
        for change in ("shown=NULL", f"shown=-1, ts={int(time.time()) - au.RELAY_RESEND - 60}"):
            self.db.q(f"UPDATE relay_posts SET {change}")
            self.assertEqual(family(), 0, change)  # черновики прежних версий и старше недели не трогаем
        self.db.q("UPDATE relay_posts SET ts=?", int(time.time()) - 3 * 86400)
        self.assertEqual((family(), family()), (1, 1))
        self.assertEqual(self.row()["shown"], 1)
        self.assertEqual(self.ai.ask_json.await_count, 1)

    def test_resend_is_one_try_per_pass(self):
        """Новость ещё видна в источнике — за один проход черновик пробуем один раз, а не дважды."""
        self.g.owner = MagicMock(send=AsyncMock())
        self.cmd.send.side_effect = discord.HTTPException(MagicMock(status=403, reason="x"), "нет прав")
        msg = MagicMock(id=77, attachments=[], embeds=[], content=FIX, clean_content=FIX)
        self.cog.relay_recent = AsyncMock(return_value=[msg])
        asyncio.run(self.cog.relay_family(self.g))
        self.assertEqual((self.row()["shown"], self.cmd.send.await_count), (-1, 1))
        asyncio.run(self.cog.relay_family(self.g))
        self.assertEqual((self.row()["shown"], self.cmd.send.await_count), (-2, 2))

    def test_draft_and_auto(self):
        self.assertEqual(self.go(), "draft")
        self.assertEqual(self.cmd.send.await_count, 1)
        self.assertEqual(self.go(), "done")            # второй раз то же самое не шлём
        self.assertEqual(self.cmd.send.await_count, 1)
        self.db.q("DELETE FROM relay_posts")
        self.db.gset(5, "relay:mode", "auto")
        self.assertEqual(self.go(), "posted")
        self.assertEqual(self.news.send.await_count, 1)
        self.assertIn("ТОЖЕ новость", self.ai.ask_json.await_args.args[0])

    def test_ai_down_is_retried(self):
        self.ai.ask_json.side_effect = RuntimeError("лимит")
        self.assertEqual(self.go(), "wait")
        self.assertEqual(self.row()["status"], "new")
        self.ai.ask_json.side_effect = None
        self.assertEqual(self.go(), "draft")

    def test_ai_down_gives_up_loudly(self):
        self.ai.ask_json.side_effect = RuntimeError("лимит")
        self.assertEqual([self.go() for _ in range(au.RELAY_TRIES)][-1], "skip")
        self.assertEqual(self.cmd.send.await_count, 1)

    def test_skip_is_visible_and_redo(self):
        self.ai.ask_json.return_value = {"skip": True}
        self.assertEqual(self.go(), "skip")
        self.assertIn("не опубликована", self.cmd.send.await_args.kwargs["embed"].title)
        self.assertEqual(self.go(), "done")
        self.ai.ask_json.return_value = {"title": "Фиксы", "text": "• бак"}
        self.assertEqual(self.go(force=True), "draft")

    def test_auto_without_rights_becomes_draft(self):
        self.db.gset(5, "relay:mode", "auto")
        self.news.send.side_effect = discord.HTTPException(MagicMock(status=403, reason="x"), "нет прав")
        self.assertEqual(self.go(), "draft")
        self.assertEqual(self.cmd.send.await_count, 1)

    def msg(self, mid, age):
        m = MagicMock(id=mid, content=FIX, embeds=[], attachments=[], message_snapshots=[])
        m.author.id = 2
        m.created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age)
        m.channel.name = "новости"
        m.jump_url = "https://discord.com/x"
        return m

    def source(self, *msgs):
        async def hist(limit=10):
            for m in msgs:
                yield m
        c = MagicMock(history=hist, mention="#новости")
        c.name = "новости"
        self.g.get_channel.return_value = c
        self.db.gset(5, "relay:src", 9)

    def test_catchup(self):
        self.source(self.msg(77, 2), self.msg(76, 30))
        asyncio.run(self.cog.relay_catchup(self.g))
        self.assertEqual(self.row()["title"], "Фиксы")
        self.assertIsNone(self.db.one("SELECT 1 FROM relay_posts WHERE message_id=76"))  # старше суток не трогаем

    def test_check_command_makes_old_skip(self):
        self.source(self.msg(77, 2))
        self.db.q("INSERT INTO relay_posts(guild_id, message_id, status, ts) VALUES(5,77,'skip',1)")
        self.cog.on = lambda g, a: True
        inter = MagicMock(guild=self.g)
        inter.response.defer, inter.edit_original_response = AsyncMock(), AsyncMock()
        asyncio.run(au.Automation.relay_check.callback(self.cog, inter))
        self.assertIn("Черновик", inter.edit_original_response.await_args.kwargs["content"])
        self.assertIn("Делаю сейчас", inter.edit_original_response.await_args_list[0].kwargs["content"])
        self.assertTrue(self.row()["text"])

    def test_slow_picture_does_not_hold_news(self):
        from core import newsart, uploads
        modes = []

        async def slow(bot, g, title, text, mode, photo=None, kind=""):
            modes.append(mode)
            if mode == "ai":
                await asyncio.sleep(30)
            return b"png"
        self.cog.on = lambda g, a: True
        with patch.object(newsart, "cover", slow), patch.object(au, "COVER_SEC", 0.05), \
                patch.object(uploads, "save_post", return_value=("a.png", None)):
            self.assertEqual(asyncio.run(au.Automation.make_cover(self.cog, self.g, "т", "т")), "a.png")
        self.assertEqual(modes, ["ai", "plain"])

    def test_forwarded_text(self):
        snap = types.SimpleNamespace(content=FIX, embeds=[])
        self.assertEqual(au.message_text(types.SimpleNamespace(content="", embeds=[], message_snapshots=[snap])), FIX)


if __name__ == "__main__":
    unittest.main()
