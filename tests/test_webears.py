# -*- coding: utf-8 -*-
"""«Слушать войс» на пульте (core/webears): доступ, обязательное предупреждение людей, звук, уступка голосовому Швейцару."""
import array
import asyncio
import importlib
import struct
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from aiohttp import WSMsgType

from cogs import web as w
from core import webears
from tests.test_web import LEAD, OWNER
from tests.test_webdm import PETYA, Base, perms

Jarvis = Listener = Radio = None
PCM = array.array("h", [1000, 1000] * 960).tobytes()  # 20 мс, 48 кГц, стерео


class Listen(Base):
    def setUp(self):
        super().setUp()
        self.jv = MagicMock(listeners={})
        self.jv.can_hear.return_value = True
        self.jv.tap.side_effect = lambda g, c, cb: cb(PETYA, PCM)
        self.vc = MagicMock(disconnect=AsyncMock())
        self.vc.channel.id, self.vc.channel.name = 20, "войс"
        self.music.vc.return_value = self.vc
        self.bot.get_cog.side_effect = {"Music": self.music, "Jarvis": self.jv}.get
        self.note = MagicMock(edit=AsyncMock())
        self.voice.send = AsyncMock(return_value=self.note)
        self.voice.edit = AsyncMock()
        self.jobs = []
        self.bot.is_closed.return_value = False
        self.bot.spawn.side_effect = lambda c, name=None: self.jobs.append(c)

    def tearDown(self):
        for c in self.jobs:
            c.close()

    def key(self, x):
        return w.csrf_of(w.unsign(x.c.session.cookie_jar.filter_cookies(x.c.make_url("/"))[w.COOKIE].value))

    def test_hear_after_warning(self):
        async def fn(x):
            async with x.c.ws_connect("/admin/console/listen?g=5&c=20") as ws:
                await ws.send_str(self.key(x))
                self.assertEqual((await ws.receive(timeout=3)).data, "ok")
                m = await ws.receive(timeout=3)
                self.assertEqual(m.type, WSMsgType.BINARY)
                self.assertEqual(struct.unpack_from("<Q", m.data)[0], PETYA)
                self.assertAlmostEqual((len(m.data) - 8) / 2, 480, delta=2)  # 20 мс моно 24 кГц
                self.assertGreater(abs(struct.unpack_from("<h", m.data, 8 + 400)[0]), 900)
                # люди предупреждены ДО звука: сообщением, статусом и голосом
                self.voice.send.assert_awaited_once_with(webears.NOTE)
                self.assertEqual(self.voice.edit.await_args.kwargs, {"status": webears.STATUS})
                self.assertEqual(self.music.announce.await_args.kwargs["text"], webears.SAY)
            for _ in range(40):
                if not self.cog.ears:
                    break
                await asyncio.sleep(0.1)
            self.assertFalse(self.cog.ears)
            self.jv.untap.assert_called_once()
            with patch.object(webears, "KEEP_SEC", 0):
                await self.jobs.pop()
            self.note.edit.assert_awaited_once_with(content=webears.DONE)
            self.assertEqual(self.voice.edit.await_args.kwargs, {"status": None})
        self.run_as(OWNER, fn)

    def test_no_warning_no_listening(self):
        async def fn(x):
            self.voice.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="x"), "x")
            self.music.announce.return_value = False
            async with x.c.ws_connect("/admin/console/listen?g=5&c=20") as ws:
                await ws.send_str(self.key(x))
                await ws.receive(timeout=3)
                self.assertIn("предупредить", (await ws.receive(timeout=3)).data)
            self.jv.tap.assert_not_called()
        self.run_as(OWNER, fn)

    def test_access(self):
        async def fn(x):
            self.see[OWNER] = perms(view_channel=True)  # сам зайти не может — и слушать нельзя
            async with x.c.ws_connect("/admin/console/listen?g=5&c=20") as ws:
                await ws.send_str(self.key(x))
                await ws.receive(timeout=3)
                self.assertIn("недоступен", (await ws.receive(timeout=3)).data)
            async with x.c.ws_connect("/admin/console/listen?g=5&c=20") as ws:
                await ws.send_str("не тот ключ")
                self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)
            r = await x.c.get("/admin/console/listen?g=5&c=20", headers={"Origin": "https://evil.com"})
            self.assertEqual(r.status, 403)
            self.assertEqual((await x.post("listen", csrf="нет", g="5", c="20"))[0], 400)
            self.jv.tap.assert_not_called()
        self.run_as(OWNER, fn)

        async def other(x):
            self.assertEqual((await x.get("listen?g=5&c=20"))[0], 403)
            self.assertEqual((await x.post("listen", g="5", c="20"))[0], 403)
        self.run_as(LEAD, other)

    def test_fallback_stream(self):
        async def fn(x):
            r = await x.c.post("/admin/console/listen", data={"g": "5", "c": "20"}, headers={"X-CSRF": self.key(x)})
            for _ in range(3):
                n = struct.unpack("<I", await r.content.readexactly(4))[0]
                data = await r.content.readexactly(n)
                if data:
                    break
            self.assertEqual(struct.unpack_from("<Q", data)[0], PETYA)
            self.music.vc.return_value = None  # бота выгнали — человеку приходит причина
            while True:
                n = struct.unpack("<I", await asyncio.wait_for(r.content.readexactly(4), 5))[0]
                data = await r.content.readexactly(n & 0x7FFFFFFF)
                if n >> 31:
                    break
            self.assertIn("вышел", data.decode("utf-8"))
        self.run_as(OWNER, fn)

    def test_lost_connection_is_restored(self):
        async def fn(x):
            self.vc.is_connected.return_value = False

            async def back(g, ch):
                self.vc.is_connected.return_value = True
            self.music.go.side_effect = back
            async with x.c.ws_connect("/admin/console/listen?g=5&c=20") as ws:
                await ws.send_str(self.key(x))
                await ws.receive(timeout=3)
                await ws.receive(timeout=3)
                self.assertEqual(self.music.go.await_count, 1)  # связи не было — поднял до предупреждения
                self.vc.is_connected.return_value = False
                for _ in range(60):
                    if self.music.go.await_count > 1:
                        break
                    await asyncio.sleep(0.1)
                self.assertEqual(self.music.go.await_count, 2)
                self.assertNotIn(5, self.music.hold)  # канал тот же: настройку «сидеть» не трогаем
        self.run_as(OWNER, fn)

    def test_newcomer_is_warned_aloud_without_status(self):
        ear = webears.Ear(20)
        ear.speak, ear.said = True, 0
        self.cog.ears[5] = ear
        self.petya.guild = self.g
        go = lambda: asyncio.run(self.cog.ear_newcomer(self.petya, MagicMock(channel=None), MagicMock(channel=self.voice)))  # noqa: E731
        go()
        go()
        self.music.announce.assert_awaited_once()

    def test_reconnect_keeps_warning(self):
        self.cog.ear_notes[20] = (self.note, True)
        self.cog.ears[5] = webears.Ear(20)  # вернулся раньше, чем сняли предупреждение
        with patch.object(webears, "KEEP_SEC", 0):
            asyncio.run(self.cog.ear_done(self.g, self.voice))
        self.note.edit.assert_not_awaited()
        self.assertIn(20, self.cog.ear_notes)


class Source(unittest.IsolatedAsyncioTestCase):
    """Откуда берётся звук: свой Radio или слушатель голосового Швейцара — но не оба сразу."""

    async def asyncSetUp(self):
        global Jarvis, Listener, Radio  # загрузка когов в других тестах подменяет модуль — берём текущий
        jarvis = importlib.import_module("cogs.jarvis")
        Jarvis, Listener, Radio = jarvis.Jarvis, jarvis.Listener, jarvis.Radio
        human, bot = types.SimpleNamespace(id=7, bot=False), types.SimpleNamespace(id=8, bot=True)
        self.g = MagicMock(id=5)
        self.g.get_channel.return_value = types.SimpleNamespace(members=[human, bot])
        self.jv = Jarvis.__new__(Jarvis)
        self.jv.bot = MagicMock()
        self.jv.bot.get_cog.return_value = None
        self.jv.listeners, self.jv.radios, self.jv.asking = {}, {}, set()

    async def asyncTearDown(self):
        self.jv.cog_unload()

    async def test_radio_then_jarvis_takes_over(self):
        cb = MagicMock()
        self.jv.tap(self.g, 20, cb)
        r = self.jv.radios[5]
        self.assertIsInstance(r, Radio)
        self.assertEqual([r.allowed(u) for u in (7, 8, 9)], [True, False, False])  # люди в войсе, не боты и не чужие
        self.jv.tap(self.g, 20, cb)
        self.assertIs(self.jv.radios[5], r)
        li = self.jv.listeners[5] = Listener(self.jv, self.g, 20, 7)
        self.assertFalse(self.jv.radios)
        self.assertFalse(r.running)
        self.jv.tap(self.g, 20, cb)
        self.assertIs(li.tap, cb)
        self.assertFalse(self.jv.radios)
        self.jv.untap(self.g)
        self.assertIsNone(li.tap)

    async def test_radio_keeps_nothing(self):
        cb = MagicMock()
        self.jv.tap(self.g, 20, cb)
        r = self.jv.radios[5]
        r.users[1] = 7
        with patch("cogs.jarvis.parse_rtp", return_value=(1, b"abcdef")), patch("cogs.jarvis.safe_decode", return_value=PCM), \
                patch("cogs.jarvis.Decoder", create=True):
            r.packet(types.SimpleNamespace(secret_key=b"", dave=None), b"x")
        cb.assert_called_once_with(7, PCM)
        self.assertFalse(r.buf)


if __name__ == "__main__":
    unittest.main()
