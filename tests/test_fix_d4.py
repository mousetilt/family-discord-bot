# -*- coding: utf-8 -*-
"""Исправления аудита: музыка (К-6), голосовой Швейцар, протокол собраний, журнал, ошибки, заказы."""
import asyncio
import importlib
import os
import socket
import threading
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


class SlowSite:
    """Сайт, который отдаёт страницу по байту раз в полсекунды и никогда не заканчивает."""

    def __init__(self):
        self.stop, self.hits = False, 0
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while not self.stop:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            threading.Thread(target=self.drip, args=(c,), daemon=True).start()

    def drip(self, c):
        try:
            c.recv(4096)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n<html>")
            while not self.stop:
                c.sendall(b"x")
                time.sleep(0.5)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.stop = True
        self.sock.close()


def music_cog():
    mod = importlib.import_module("cogs.music")
    with patch.object(mod, "disnake", None):
        return mod, mod.Music(MagicMock())


class SlowLinks(unittest.IsolatedAsyncioTestCase):
    """К-6: медленные ссылки в /играть не занимают потоки бота и убиваются по сроку."""

    async def test_bot_alive_during_attack(self):
        yt = importlib.import_module("core.ytworker")
        site = SlowSite()
        self.addCleanup(site.close)
        pool = yt.Pool(timeout=4, local=True)
        n = min(32, (os.cpu_count() or 1) + 4)
        tasks = [asyncio.create_task(pool.extract(f"http://127.0.0.1:{site.port}/{i}")) for i in range(n)]
        end = time.monotonic() + 25
        while not site.hits and time.monotonic() < end:
            await asyncio.sleep(0.1)
        self.assertTrue(site.hits, "помощник не дошёл до сайта")
        self.assertEqual(await asyncio.wait_for(asyncio.to_thread(lambda: 7), 3), 7)
        r, w = await asyncio.wait_for(asyncio.open_connection("localhost", site.port), 3)  # имя — через пул потоков
        w.close()
        self.assertLessEqual(len(pool.workers), yt.WORKERS)
        done, _ = await asyncio.wait(tasks, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        self.assertTrue(done, "запрос не прервался по сроку")
        self.assertIsInstance(next(iter(done)).exception(), yt.YtError)
        procs = [x.proc for x in pool.workers]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await pool.close()
        self.assertTrue(all(p.returncode is not None for p in procs if p), "процессы не закрыты")
        self.assertFalse(pool.workers)
        with self.assertRaises(yt.YtError):
            await pool.extract("x")

    async def test_internal_addresses(self):
        yt = importlib.import_module("core.ytworker")
        for url in ("http://127.0.0.1/x", "http://10.0.0.5:8080/", "http://[::1]/", "http://169.254.169.254/latest",
                    "http://192.168.0.1", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/", "http://localhost:26076/",
                    "http://2130706433/", "http://127.1/", "http://x.local/", "file:///etc/passwd", "http:///"):
            with self.subTest(url):
                with self.assertRaises(yt.YtError):
                    yt.check_literal(url)
        for url in ("https://soundcloud.com/a/b", "https://youtu.be/xyz", "http://93.184.216.34/a.mp3"):
            yt.check_literal(url)
        # имя, которое ведёт внутрь, отсекает сам помощник — и при перенаправлениях тоже
        fake = [(2, 1, 6, "", ("10.0.0.1", 80))]
        with self.assertRaises(OSError):
            yt.guarded(lambda *a, **k: fake)("evil.example", 80)
        ok = [(2, 1, 6, "", ("93.184.216.34", 80))]
        self.assertEqual(yt.guarded(lambda *a, **k: fake + ok)("a.example", 80), ok)

    async def test_worker_refuses_internal(self):
        yt = importlib.import_module("core.ytworker")
        site = SlowSite()
        self.addCleanup(site.close)
        pool = yt.Pool(timeout=10)
        try:
            with self.assertRaises(yt.YtError):
                await pool.request("host", f"http://127.0.0.1:{site.port}/")
            with self.assertRaises(yt.YtError):
                await pool.request("extract", f"http://127.0.0.1:{site.port}/")
        finally:
            await pool.close()
        self.assertEqual(site.hits, 0)

    async def test_play_uses_helper(self):
        """/играть и помощник ищут через отдельный процесс, а не в потоке бота."""
        mod, m = music_cog()
        m.yt = MagicMock(extract=AsyncMock(return_value={"entries": [{"title": "Песня", "url": "https://s.example/1"}]}))
        vc = MagicMock(is_playing=lambda: True, is_paused=lambda: False)
        m.join, m.show_panel = AsyncMock(return_value=vc), AsyncMock()
        inter = MagicMock(response=MagicMock(defer=AsyncMock()), followup=MagicMock(send=AsyncMock()))
        inter.guild.id, inter.user.id = 5, 7
        await mod.Music.play.callback(m, inter, "кино группа крови")
        self.assertEqual(m.yt.extract.await_args.args[0], "scsearch1:кино группа крови")
        self.assertEqual([t.title for t in m.player(inter.guild).queue], ["Песня"])

    async def test_person_pause_and_guild_turn(self):
        mod, m = music_cog()
        live = [0, 0]

        async def slow(q, playlist=False):
            live[0] += 1
            live[1] = max(live)
            await asyncio.sleep(0.05)
            live[0] -= 1
            return {"entries": []}
        m.yt = MagicMock(extract=slow)
        g = types.SimpleNamespace(id=5)
        await asyncio.gather(*(m.search(g, uid, "x") for uid in (1, 2, 3)))
        self.assertEqual(live[1], 1, "на сервере — один поиск за раз")
        with patch.object(mod.asyncio, "sleep", AsyncMock()) as sl:
            m.turns[9] = time.monotonic() + mod.PERSON_GAP
            m.yt = MagicMock(extract=AsyncMock(return_value={"entries": []}))
            await m.search(g, 9, "y")
            self.assertGreater(sl.await_args.args[0], 3)
            for _ in range(3):
                m.turns[9] = m.turns.get(9, 0) + mod.PERSON_GAP
            with self.assertRaises(mod.YtError):
                await m.search(g, 9, "z")

    async def test_radio_internal_link(self):
        mod, m = music_cog()
        m.join, m.show_panel, m.play_next = AsyncMock(), AsyncMock(), AsyncMock()
        inter = MagicMock(response=MagicMock(defer=AsyncMock(), send_message=AsyncMock()),
                          followup=MagicMock(send=AsyncMock()))
        inter.guild.id, inter.user.id = 5, 7
        await mod.Music.radio.callback(m, inter, None, "http://127.0.0.1:26076/admin")
        m.play_next.assert_not_awaited()
        self.assertFalse(m.player(inter.guild).queue)


if __name__ == "__main__":
    unittest.main()
