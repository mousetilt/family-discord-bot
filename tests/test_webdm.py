# -*- coding: utf-8 -*-
"""«Пульт бота» (core/webconsole, core/webdm): доступ, что скрыто, личка, каналы, войс, поиск старых переписок, экран."""
import asyncio
import datetime as dt
import os
import re
import shutil
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import aiohttp  # noqa: E402
import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from core import config, webdm  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402

BOT, PETYA = 900, 77
T0 = dt.datetime(2026, 12, 13, 10, 0, tzinfo=dt.timezone.utc)
ALL = discord.Permissions.all()


def who(uid, name="Петя <b>"):
    return types.SimpleNamespace(id=uid, display_name=name, name=name, bot=uid == BOT, color=discord.Color(0xFF0000))


def msg(author, text="", embeds=(), files=(), mid=1, kind=discord.MessageType.default):
    return types.SimpleNamespace(
        id=mid, author=who(author), content=text, system_content="system", embeds=list(embeds), attachments=list(files),
        components=[], created_at=T0, edited_at=None, type=kind, reference=None, pinned=False, stickers=[], reactions=[],
        edit=AsyncMock(), delete=AsyncMock())


def perms(**kw):
    p = discord.Permissions.none()
    p.update(**kw)
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        bot, g = self.bot, self.g
        bot.user.id = BOT
        bot.presences_on = False
        bot.get_cog.side_effect = lambda n: self.music if n == "Music" else None
        self.music = MagicMock(hold={}, announce=AsyncMock(return_value=True), go=AsyncMock(), locks={})
        self.music.vc.return_value = None
        self.music.player.return_value = MagicMock(current=None, queue=[], starting=False)
        self.petya, self.owner = who(PETYA, "Петя"), who(OWNER, "Владелец")
        g.members = [self.petya, self.owner]
        g.get_member.side_effect = lambda u: {PETYA: self.petya, OWNER: self.owner, LEAD: who(LEAD)}.get(u)
        self.see = {OWNER: ALL, BOT: ALL}
        g.me = who(BOT)
        self.history = [
            msg(BOT, embeds=[discord.Embed(title="✉️ Ответ руководства на твоё обращение №4", description="АНОНИМНОЕ")], mid=1),
            msg(PETYA, "привет <script>alert(1)</script> <@77> мой ключ gsk_abcdefghijklmnop123", mid=2),
            msg(BOT, "вход https://s.io/magic?t=TOKENTOKEN", mid=3, files=[types.SimpleNamespace(
                content_type="application/zip", url="https://cdn.discordapp.com/backup", filename="family.zip", size=5,
                width=None, height=None)])]
        self.dm = self.channel(discord.DMChannel, 700)
        self.dm.recipient = self.petya
        self.text = self.channel(discord.TextChannel, 10)
        self.voice = self.channel(discord.VoiceChannel, 20)
        self.voice.members = []
        self.text.type, self.voice.type = discord.ChannelType.text, discord.ChannelType.voice
        for c, n in ((self.text, "общий"), (self.voice, "войс")):
            c.guild, c.name, c.topic = g, n, None
            c.permissions_for.side_effect = lambda m: self.see.get(getattr(m, "id", 0), discord.Permissions.none())
        chans = {700: self.dm, 10: self.text, 20: self.voice}
        bot.get_channel.side_effect = chans.get
        g.get_channel.side_effect = chans.get
        g.by_category.return_value = [(None, [self.text, self.voice])]
        g.threads, g.channels, g.voice_channels, g.stage_channels = [], [self.text, self.voice], [self.voice], []
        bot.get_user.side_effect = lambda u: types.SimpleNamespace(
            id=PETYA, display_name="Петя", dm_channel=self.dm) if u == PETYA else None
        bot.create_dm = AsyncMock(return_value=self.dm)
        self.cog = w.Web(bot)

    def channel(self, spec, cid):
        c = MagicMock(spec=spec, id=cid)
        c.history = lambda limit, before=None: self._iter()
        c.send = AsyncMock(return_value=types.SimpleNamespace(created_at=T0))
        c.typing = AsyncMock()
        c.fetch_message = AsyncMock(side_effect=lambda i: next(m for m in self.history if m.id == i))
        return c

    async def _iter(self):
        for m in reversed(self.history):
            yield m

    def run_as(self, uid, fn):
        async def go():
            async with TestClient(TestServer(self.cog.make_app())) as c:
                sess = {"k": "s", "u": uid, "n": "Я", "a": None, "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})

                async def get(path):
                    r = await c.get("/admin/console/" + path)
                    return r.status, await (r.json() if r.content_type == "application/json" else r.text())

                async def post(path, csrf=w.csrf_of(sess), **data):
                    r = await c.post("/admin/console/" + path, data=data, headers={"X-CSRF": csrf})
                    return r.status, await (r.json() if r.content_type == "application/json" else r.text())
                await fn(types.SimpleNamespace(c=c, get=get, post=post))
        asyncio.run(go())


class Access(Base):
    def test_only_bot_owner(self):
        async def fn(x):
            r = await x.c.get("/admin/console", allow_redirects=False)
            self.assertEqual((r.status, r.headers["Location"]), (302, "/"))
            for p in ("boot", "dms", f"messages?c=u{PETYA}", "poll", "guild?id=5", "find?q=п"):
                self.assertEqual((await x.get(p))[0], 403, p)
            for p in ("send", "voice", "delete", "edit", "react", "typing"):
                self.assertEqual((await x.post(p, c="10", text="x"))[0], 403, p)
            self.text.send.assert_not_awaited()
        self.run_as(LEAD, fn)

    def test_channels_only_those_owner_sees(self):
        async def fn(x):
            self.assertEqual((await x.get("messages?c=10"))[0], 200)
            self.see[OWNER] = perms(view_channel=True, read_message_history=True)
            self.assertEqual((await x.get("messages?c=10"))[0], 200)
            s, j = await x.post("send", c="10", text="x")  # видит, но писать сам не может
            self.assertEqual(s, 400)
            self.see[OWNER] = discord.Permissions.none()
            self.assertEqual((await x.get("messages?c=10"))[0], 400)
            self.assertEqual((await x.get("guild?id=5"))[1]["cats"], [])
            self.see[OWNER] = ALL
            self.g.get_member.side_effect = lambda u: None  # на чужом сервере владельца бота нет
            self.assertEqual((await x.get("boot"))[1]["guilds"], [])
            for p in ("messages?c=10", "guild?id=5", "poll?g=5", "messages?c=u12345", "messages?c=zzz", "messages?c="):
                self.assertEqual((await x.get(p))[0], 400, p)
            self.text.send.assert_not_awaited()
        self.run_as(OWNER, fn)

    def test_csrf_and_unknown(self):
        async def fn(x):
            self.assertEqual((await x.post("send", csrf="нет", c="10", text="x"))[0], 400)
            self.text.send.assert_not_awaited()
            self.assertEqual((await x.get("nope"))[0], 404)
            self.assertEqual((await x.get("send"))[0], 404)
        self.run_as(OWNER, fn)


class Chat(Base):
    def test_dm_hides_secrets(self):
        async def fn(x):
            _, j = await x.get(f"messages?c=u{PETYA}")
            flat = str(j)
            self.assertEqual([m["id"] for m in j["msgs"]], ["2", "3"])
            for secret in ("АНОНИМНОЕ", "обращение №4", "gsk_abc", "TOKENTOKEN", "cdn.discordapp.com/backup"):
                self.assertNotIn(secret, flat)
            self.assertEqual(j["msgs"][1]["files"][0]["name"], "family.zip")
            self.assertEqual((j["msgs"][1]["mine"], j["msgs"][0]["mine"]), (True, False))
        self.run_as(OWNER, fn)

    def test_send_dm(self):
        async def fn(x):
            self.assertEqual((await x.post("send", c=f"u{PETYA}", text="  "))[0], 400)
            self.assertFalse(self.cog.dm_paused(PETYA))
            self.assertEqual((await x.post("send", c=f"u{PETYA}", text="Привет!"))[0], 200)
            self.assertEqual(self.dm.send.await_args.args, ("Привет!",))
            self.assertTrue(self.cog.dm_paused(PETYA))
            self.assertTrue((await x.get(f"messages?c=u{PETYA}"))[1]["paused"])
            self.dm.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="x"), {"code": 50007, "message": "x"})
            s, j = await x.post("send", c=f"u{PETYA}", text="ещё")
            self.assertEqual(s, 400)
            self.assertIn("закрыта личка", j["err"])
        self.run_as(OWNER, fn)

    def test_send_channel_with_file_and_everyone(self):
        async def fn(x):
            self.see[OWNER] = perms(view_channel=True, read_message_history=True, send_messages=True)
            form = aiohttp.FormData()
            form.add_field("c", "10")
            form.add_field("text", "@everyone гляньте")
            form.add_field("reply", "2")
            form.add_field("file", b"data", filename="a.txt")
            r = await x.c.post("/admin/console/send", data=form, headers={"X-CSRF": w.csrf_of(
                w.unsign(x.c.session.cookie_jar.filter_cookies(x.c.make_url("/"))[w.COOKIE].value))})
            self.assertEqual(r.status, 200, await r.text())
            kw = self.text.send.await_args.kwargs
            self.assertFalse(kw["allowed_mentions"].everyone)  # сам владелец @everyone не может — и бот за него тоже
            self.assertEqual(kw["files"][0].filename, "a.txt")
            self.assertEqual(kw["reference"].message_id, 2)
            self.assertFalse(self.cog.dm_human)
        self.run_as(OWNER, fn)

    def test_edit_delete_only_own(self):
        async def fn(x):
            theirs, mine = self.history[1], self.history[2]
            self.assertEqual((await x.post("delete", c="10", id="2"))[0], 400)
            theirs.delete.assert_not_awaited()
            self.assertEqual((await x.post("edit", c="10", id="3", text="новое"))[0], 200)
            mine.edit.assert_awaited_once_with(content="новое")
            self.assertEqual((await x.post("delete", c="10", id="3"))[0], 200)
            mine.delete.assert_awaited_once()
        self.run_as(OWNER, fn)

    def test_poll_versions(self):
        async def fn(x):
            v = (await x.get("poll?c=10&g=5"))[1]
            m = MagicMock()
            m.channel.id, m.author.id = 10, PETYA
            await self.cog.con_message(m)
            n = (await x.get("poll?c=10&g=5"))[1]
            self.assertEqual(n["v"], v["v"] + 1)
            self.assertEqual(n["ver"]["10"], n["v"])
            await self.cog.con_on_typing(self.text, self.petya, T0)
            self.assertEqual((await x.get("poll?c=10"))[1]["typing"], ["Петя"])
        self.run_as(OWNER, fn)

    def test_boot_guild_members_find(self):
        async def fn(x):
            self.bot.db.q("INSERT INTO dm_peers(user_id, last_ts, last_in) VALUES(?,5,5)", PETYA)
            b = (await x.get("boot"))[1]
            self.assertEqual((b["dms"][0]["id"], b["dms"][0]["new"]), (f"u{PETYA}", True))
            g = (await x.get("guild?id=5"))[1]
            self.assertEqual([c["type"] for c in g["cats"][0]["channels"]], ["text", "voice"])
            self.assertEqual((await x.get("find?q=пет"))[1]["people"][0]["id"], f"u{PETYA}")
            self.petya.roles = self.owner.roles = []
            self.see[PETYA] = ALL
            self.assertEqual(len((await x.get("members?c=10"))[1]["groups"][0]["people"]), 2)
        self.run_as(OWNER, fn)


class Voice(Base):
    def test_join_say_leave(self):
        async def fn(x):
            dch = self.music.dn.get_channel.return_value
            self.assertEqual((await x.post("voice", g="5", c="20", do="join"))[0], 200)
            self.music.go.assert_awaited_once_with(self.g, dch)
            self.assertEqual(self.music.hold[5], 20)
            vc = MagicMock(disconnect=AsyncMock())
            vc.channel.id, vc.channel.name = 20, "войс"
            self.music.vc.return_value = vc
            self.assertEqual((await x.post("voice", g="5", c="20", do="say", text="Всем привет"))[0], 200)
            self.assertEqual(self.music.announce.await_args.args[1], [20])
            self.assertEqual(self.music.announce.await_args.kwargs["text"], "Всем привет")
            self.assertEqual((await x.post("voice", g="5", c="20", do="say", text="я" * 401))[0], 400)
            self.assertEqual((await x.post("voice", g="5", do="leave"))[0], 200)
            vc.disconnect.assert_awaited_once()
            self.assertNotIn(5, self.music.hold)
        self.run_as(OWNER, fn)

    def test_does_not_break_meeting_or_music(self):
        async def fn(x):
            vc = MagicMock(disconnect=AsyncMock())
            vc.channel.id, vc.channel.name = 99, "Собрание"
            self.music.vc.return_value = vc
            jv = MagicMock(listeners={5: MagicMock(minutes=[])})
            self.bot.get_cog.side_effect = {"Music": self.music, "Jarvis": jv}.get
            for do in ("join", "say", "leave"):
                s, j = await x.post("voice", g="5", c="20", do=do, text="х")
                self.assertEqual(s, 400, do)
                self.assertIn("записывает собрание", j["err"])
            vc.disconnect.assert_not_awaited()
            self.music.announce.assert_not_awaited()
        self.run_as(OWNER, fn)

    def test_rights(self):
        async def fn(x):
            self.see[OWNER] = perms(view_channel=True)
            self.assertEqual((await x.post("voice", g="5", c="20", do="say", text="х"))[0], 400)
            self.see[OWNER], self.see[BOT] = ALL, perms(view_channel=True)
            self.assertIn("нет прав", (await x.post("voice", g="5", c="20", do="say", text="х"))[1]["err"])
        self.run_as(OWNER, fn)


class Log(Base):
    def incoming(self, uid, **kw):
        m = msg(uid, "привет", **kw)
        m.guild, m.channel = None, MagicMock(spec=discord.DMChannel)
        m.channel.recipient = self.petya
        m.channel.send = AsyncMock()
        asyncio.run(self.cog.dm_seen(m))
        return m.channel.send

    def test_notice_once_and_unread(self):
        self.incoming(PETYA).assert_awaited_once_with(webdm.NOTICE)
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
        with open(os.path.join(os.path.dirname(w.__file__), "appeals.py"), encoding="utf-8") as f:
            self.assertIn('f"✉️ Ответ руководства на твоё обращение №{self.aid}"', f.read())

    def test_listeners_registered(self):
        names = {fn.__name__ for _, fn in self.cog.get_listeners()}
        self.assertLessEqual({"dm_seen", "con_message", "con_edit", "con_delete", "con_on_typing"}, names)

    def test_scan_finds_old_and_sends_nothing(self):
        self.bot.db.q("INSERT INTO applications(guild_id, user_id) VALUES(5, 555)")  # ушёл с сервера
        self.assertEqual(self.cog.dm_left(), [555])  # С-177: не все подряд с серверов, а с кем бот мог переписываться
        self.bot.db.q("INSERT INTO applications(guild_id, user_id) VALUES(5, ?)", PETYA)
        with patch.object(webdm, "SCAN_GAP", 0):
            self.cog.scan = {"on": True, "done": 0, "total": 1, "found": 0}
            asyncio.run(self.cog.dm_scan([PETYA]))
        self.assertEqual((self.cog.scan["found"], self.cog.scan["on"]), (1, False))
        self.dm.send.assert_not_awaited()
        self.assertEqual(self.cog.dm_unread(), 0)  # старое не светится как новое
        self.assertNotIn(PETYA, self.cog.dm_left())

    def test_scan_only_by_button(self):
        """С-177: открыли пульт — поиска нет; кнопка проверяет не больше SCAN_DAY человек за сутки."""
        for u in range(1000, 1000 + webdm.SCAN_DAY + 5):
            self.bot.db.q("INSERT INTO applications(guild_id, user_id) VALUES(5, ?)", u)
        self.cog.dm_scan = MagicMock()

        async def fn(x):
            self.assertEqual((await x.c.get("/admin/console")).status, 200)
            self.cog.dm_scan.assert_not_called()
            self.assertEqual((await x.get("boot"))[1]["scan"]["left"], webdm.SCAN_DAY + 5)
            self.assertEqual((await x.post("scan", csrf="чужое".encode().hex()))[0], 400)
            self.cog.dm_scan.assert_not_called()
            self.assertTrue((await x.post("scan"))[1]["scan"]["on"])
        self.bot.spawn.side_effect = None
        self.run_as(OWNER, fn)
        self.assertEqual(len(self.cog.dm_scan.call_args.args[0]), webdm.SCAN_DAY)
        for u in range(1000, 1000 + webdm.SCAN_DAY):
            self.bot.db.q("INSERT INTO dm_scan VALUES(?,?)", u, int(time.time()))
        self.assertEqual(self.cog.dm_quota(), 0)

    def test_scan_empty_dm_not_listed(self):
        self.history = self.history[:1]  # только ответ на анонимное обращение
        with patch.object(webdm, "SCAN_GAP", 0):
            self.cog.scan = {"on": True, "done": 0, "total": 1, "found": 0}
            asyncio.run(self.cog.dm_scan([PETYA]))
        self.assertIsNone(self.bot.db.one("SELECT * FROM dm_peers"))
        self.assertIsNotNone(self.bot.db.one("SELECT * FROM dm_scan WHERE user_id=?", PETYA))

    def test_scan_stops_till_tomorrow(self):
        self.history = self.history[:1]  # только ответ на анонимное обращение
        err = discord.HTTPException(MagicMock(status=400, reason="x"), {"code": 40003, "message": "too fast"})
        self.bot.get_user.side_effect = lambda u: None
        self.bot.create_dm.side_effect = [err, self.dm]
        with patch.object(webdm, "SCAN_GAP", 0):
            self.cog.scan = {"on": True, "done": 0, "total": 1, "found": 0}
            asyncio.run(self.cog.dm_scan([PETYA, 555]))
        self.assertEqual(self.bot.create_dm.await_count, 1)
        self.assertEqual((self.cog.dm_quota(), self.cog.scan["on"]), (0, False))
        self.assertIsNone(self.bot.db.one("SELECT * FROM dm_peers"))

    def test_ai_silent_while_owner_talks(self):
        from cogs.assistant import Assistant
        a = Assistant(self.bot)
        a.relay_answer = AsyncMock(return_value=True)
        page = MagicMock()
        self.bot.get_cog.side_effect = lambda n: page if n == "Web" else None
        m = MagicMock(content="ок", reference=None, author=MagicMock(id=PETYA))
        for paused, calls in ((True, 0), (False, 1)):
            page.dm_paused.return_value = paused
            asyncio.run(a.on_dm(m))
            self.assertEqual(a.relay_answer.await_count, calls)


class Screen(unittest.TestCase):
    """Разметка сообщений — на настоящем JS страницы."""

    @unittest.skipUnless(shutil.which("node"), "нет node")
    def test_markdown_is_safe(self):
        html = (config.ASSETS / "console.html").read_text("utf-8")
        js = re.search(r"<script>(.*)</script>", html, re.S)[1]
        funcs = js[js.index("function esc("):js.index("function toast(")]
        check = funcs + r"""
const N={u:{"123456789012345678":"Петя <i>"},r:{},c:{}},A=require("assert");
const bad=md('<img src=x onerror=alert(1)> [x](javascript:alert(1)) https://a.io/"onmouseover="x',N);
A(!/<img|onerror=alert\(1\)>|href="javascript|" ?onmouseover/.test(bad),bad);
A.equal(md("**ж** *к* __п__ ~~з~~ ||с||",N),'<b>ж</b> <i>к</i> <u>п</u> <s>з</s> <span class="sp">с</span>');
A.equal(md("<@123456789012345678>",N),'<span class="men">@Петя &lt;i&gt;</span>');
A(md("`**не жирный** <b>`",N).includes("<code>**не жирный** &lt;b&gt;</code>"));
A(md("[сайт](https://a.io/x_y_z)",N).includes('href="https://a.io/x_y_z"'));
A(md("https://a.io/x_y_z.",N).endsWith("</a>."));
A.equal(md("# Заголовок\nтекст",N),"<h1>Заголовок</h1>текст");
A.equal(md("-# мелко",N),'<div class="sub">мелко</div>');
A(md("<t:1765600000:R>",N).includes("men"));
A.equal(md("snake_case_name и 2*3*4",N).includes("<i>case"),false);
"""
        with tempfile.TemporaryDirectory() as d:
            for name, code in (("all.js", js), ("md.js", check)):
                p = os.path.join(d, name)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(code)
                r = subprocess.run(["node", "--check", p] if name == "all.js" else ["node", p], capture_output=True)
                self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-900:])


if __name__ == "__main__":
    unittest.main()
