# -*- coding: utf-8 -*-
"""«Личка бота» на сайте (core/webdm): доступ, что скрыто, отправка, пауза ИИ, предупреждение человеку."""
import asyncio
import datetime as dt
import os
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from core import webdm  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402

BOT, PETYA = 900, 77
T0 = dt.datetime(2026, 12, 13, 10, 0, tzinfo=dt.timezone.utc)


def msg(author, text="", embeds=(), files=()):
    return types.SimpleNamespace(author=types.SimpleNamespace(id=author, display_name="Петя <b>", bot=author == BOT),
                                 content=text, embeds=list(embeds), attachments=list(files), components=[], created_at=T0)


class Dm(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        self.bot.user.id = BOT
        petya = MagicMock(id=PETYA, display_name="Петя", bot=False)
        petya.name = "petya"
        self.g.members = [petya]
        self.g.get_member.side_effect = lambda u: petya if u == PETYA else None
        self.history = [
            msg(BOT, embeds=[discord.Embed(title="✉️ Ответ руководства на твоё обращение №4", description="АНОНИМНОЕ")]),
            msg(PETYA, "привет <script>alert(1)</script> мой ключ gsk_abcdefghijklmnop123"),
            msg(BOT, "вход https://s.io/magic?t=TOKENTOKEN", files=[types.SimpleNamespace(
                content_type="application/zip", url="https://cdn.discordapp.com/backup", filename="family.zip")])]
        self.ch = MagicMock()
        self.ch.history = lambda limit: self._iter()
        self.ch.send = AsyncMock(return_value=types.SimpleNamespace(created_at=T0))
        self.bot.get_user.side_effect = lambda u: MagicMock(dm_channel=self.ch, display_name="Петя") if u == PETYA else None
        self.cog = w.Web(self.bot)

    async def _iter(self):
        for m in reversed(self.history):
            yield m

    def run_as(self, uid, fn):
        async def go():
            async with TestClient(TestServer(self.cog.make_app())) as c:
                sess = {"k": "s", "u": uid, "n": "Я", "a": None, "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                await fn(c, w.csrf_of(sess))
        asyncio.run(go())

    def test_only_bot_owner(self):
        async def fn(c, csrf):
            for path in ("/admin/dm", f"/admin/dm/{PETYA}", f"/admin/dm/{PETYA}/new.json?v=0"):
                r = await c.get(path, allow_redirects=False)
                self.assertEqual((r.status, r.headers["Location"]), (302, "/"), path)
            r = await c.post(f"/admin/dm/{PETYA}/send", data={"csrf": csrf, "text": "x"}, allow_redirects=False)
            self.assertEqual(r.headers["Location"], "/")
            self.ch.send.assert_not_awaited()
        self.run_as(LEAD, fn)

    def test_view(self):
        async def fn(c, csrf):
            self.assertIn("/admin/dm", await (await c.get("/admin")).text())
            self.assertIn(f"/admin/dm/{PETYA}", await (await c.get("/admin/dm?q=пет")).text())
            t = await (await c.get(f"/admin/dm/{PETYA}")).text()
            self.assertIn("привет &lt;script&gt;", t)
            for secret in ("АНОНИМНОЕ", "обращение №4", "gsk_abc", "TOKENTOKEN", "cdn.discordapp.com/backup", "Петя <b>"):
                self.assertNotIn(secret, t)
            self.assertIn("family.zip", t)
            self.assertEqual((await c.get("/admin/dm/12345", allow_redirects=False)).headers["Location"], "/admin/dm")
        self.run_as(OWNER, fn)

    def test_send_and_pause(self):
        async def fn(c, csrf):
            url = f"/admin/dm/{PETYA}/send"
            r = await c.post(url, data={"csrf": "нет", "text": "x"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            r = await c.post(url, data={"csrf": csrf, "text": "  "}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            self.ch.send.assert_not_awaited()
            self.assertFalse(self.cog.dm_paused(PETYA))
            r = await c.post(url, data={"csrf": csrf, "text": "Привет!"}, allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.ch.send.assert_awaited_once_with("Привет!")
            self.assertTrue(self.cog.dm_paused(PETYA))
            stamp = self.cog.dm_stamp(PETYA)
            self.assertNotIn("html", await (await c.get(f"/admin/dm/{PETYA}/new.json?v={stamp}")).json())
            self.assertIn("привет", (await (await c.get(f"/admin/dm/{PETYA}/new.json?v=1")).json())["html"])
            self.ch.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="x"), "x")
            r = await c.post(url, data={"csrf": csrf, "text": "ещё"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
        self.run_as(OWNER, fn)

    def incoming(self, uid, **kw):
        m = msg(uid, "привет", **kw)
        m.guild, m.channel = None, MagicMock(spec=discord.DMChannel)
        m.channel.recipient = types.SimpleNamespace(id=PETYA)
        m.channel.send = AsyncMock()
        asyncio.run(self.cog.dm_seen(m))
        return m.channel.send

    def test_notice_once_and_unread(self):
        send = self.incoming(PETYA)
        send.assert_awaited_once_with(webdm.NOTICE)
        self.incoming(PETYA).assert_not_awaited()
        self.assertEqual(self.cog.dm_unread(), 1)
        self.cog.dm_mark(PETYA)
        self.assertEqual(self.cog.dm_unread(), 0)
        self.incoming(OWNER).assert_not_awaited()  # себе не напоминаем

    def test_anonymous_reply_leaves_no_trace(self):
        self.incoming(BOT, embeds=[discord.Embed(title="✉️ Ответ руководства на твоё обращение №4")])
        self.assertIsNone(self.bot.db.one("SELECT * FROM dm_peers"))

    def test_anon_marker_matches_appeals(self):
        """Заголовок ответа анониму в appeals.py поменяют — фильтр обязан это заметить."""
        src = open(os.path.join(os.path.dirname(w.__file__), "appeals.py"), encoding="utf-8").read()
        self.assertIn('f"✉️ Ответ руководства на твоё обращение №{self.aid}"', src)

    def test_listener_registered(self):
        self.assertIn("dm_seen", [fn.__name__ for _, fn in self.cog.get_listeners()])

    def test_ai_silent_while_owner_talks(self):
        from cogs.assistant import Assistant
        a = Assistant(self.bot)
        a.relay_answer = AsyncMock(return_value=True)
        page = MagicMock()
        self.bot.get_cog.side_effect = lambda n: page if n == "Web" else None
        m = MagicMock(content="ок", reference=None)
        for paused, calls in ((True, 0), (False, 1)):
            page.dm_paused.return_value = paused
            asyncio.run(a.on_dm(m))
            self.assertEqual(a.relay_answer.await_count, calls)


if __name__ == "__main__":
    unittest.main()
