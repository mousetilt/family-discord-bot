# -*- coding: utf-8 -*-
"""Исправления аудита: музыка (К-6), голосовой Швейцар, протокол собраний, журнал, ошибки, заказы."""
import asyncio
import importlib
import os
import re
import shutil
import socket
import subprocess
import tempfile
import textwrap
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
        # spawn — как настоящий: запускает и возвращает задачу
        return mod, mod.Music(MagicMock(spawn=lambda c, name=None: asyncio.get_running_loop().create_task(c)))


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


# ═════════════ голосовой Швейцар ═════════════
NS = types.SimpleNamespace


class Room:
    def __init__(self, cid):
        self.id, self.members, self.name, self.mention, self.sent = cid, [], str(cid), f"<#{cid}>", []

    async def send(self, *a, **k):
        self.sent.append(a or k)


class Man:
    bot = False

    def __init__(self, uid, room):
        self.id, self.display_name, self.sent, self.voice = uid, f"u{uid}", [], NS(channel=room)
        self.mention = f"<@{uid}>"
        room.members.append(self)

    async def send(self, **k):
        self.sent.append(k)


class Voice:
    """Голосовое соединение disnake: переход сразу приходит событием, выход — с настоящей паузой."""
    secret_key = socket = source = None

    def __init__(self, cog, guild, ch):
        self.cog, self.guild, self.channel, self.left = cog, guild, ch, False

    def is_connected(self):
        return not self.left

    def is_playing(self):
        return False

    async def move_to(self, ch):
        old, self.channel = self.channel, ch
        await self.cog.on_voice_state_update(NS(id=999, bot=True, guild=self.guild), NS(channel=old), NS(channel=ch))

    async def disconnect(self, force=False):
        await asyncio.sleep(0.01)
        self.left = True


class JarvisCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from core.db import DB
        self.J = importlib.import_module("cogs.jarvis")
        self.mins = importlib.import_module("core.minutes")
        self.db = DB(":memory:")
        self.M, self.music = music_cog()
        self.addAsyncCleanup(self.cleanup)
        self.bg = []
        bot = self.bot = MagicMock(db=self.db)
        bot.user.id = 999
        bot.spawn = lambda c, name=None: self.bg.append(asyncio.create_task(c)) or self.bg[-1]
        bot.has = lambda m, roles: m.id == 1
        self.jv = self.J.Jarvis(bot)
        self.music.bot = bot
        self.asst = MagicMock(awaiting=lambda *a: False)
        bot.get_cog = {"Jarvis": self.jv, "Music": self.music, "Assistant": self.asst}.get
        self.a, self.b = Room(10), Room(20)
        self.boss = Man(1, self.a)
        rooms, men = {10: self.a, 20: self.b}, {1: self.boss}
        self.g = NS(id=5, name="t", owner=self.boss, me=None, get_channel=rooms.get, get_member=men.get,
                    voice_channels=[self.a, self.b])
        self.men = men
        bot.ch = lambda g, k: self.a if k == "meeting" else None
        bot.role = lambda g, k: None
        bot.ai_for = lambda g: NS(on=False, keys={"groq": "k"})
        self.vc = Voice(self.jv, self.g, self.a)
        self.music.vc = lambda g: None if self.vc.left else self.vc
        self.music.dn = NS(is_ready=lambda: True, get_channel=rooms.get, close=AsyncMock())
        self.music.tts, self.said = AsyncMock(return_value="x.mp3"), []
        self.music._play_file = AsyncMock(side_effect=lambda vc, f: self.said.append(vc.channel.id))
        p = patch.object(self.M, "GO_SETTLE", 0)
        p.start()
        self.addCleanup(p.stop)

    async def cleanup(self):
        self.jv.cog_unload()
        for t in self.bg:
            t.cancel()
        await asyncio.gather(*self.bg, return_exceptions=True)

    def listen(self, meeting=False, auto=True):
        li = self.jv.listeners[5] = self.J.Listener(self.jv, self.g, 10, 1)
        self.music.hold[5] = 10
        if meeting:
            li.minutes, li.auto_meeting = [], auto
            li.meeting_id = self.mins.open_meeting(self.db, 5, 10, 1, auto, [1])
        return li

    def hears(self, text, delay=0):
        async def tr(guild, pcm, low=False, wait=False):
            if delay:
                await asyncio.sleep(delay)
            return text(pcm) if callable(text) else text
        self.jv.transcribe = tr

    def status(self, mid):
        return self.db.one("SELECT * FROM meetings WHERE id=?", mid)

    async def until(self, cond, sec=5):
        end = time.monotonic() + sec
        while not cond() and time.monotonic() < end:
            await asyncio.sleep(0.02)
        return cond()


class VoiceStop(JarvisCase):
    """В-37: остановка голосом не отменяет сама себя."""

    async def test_leave_by_voice(self):
        for phrase in ("Швейцар, выйди.", "Швейцар, больше не заходи ко мне."):
            with self.subTest(phrase):
                self.vc.left = False
                li = self.listen()
                self.hears(phrase)
                li.enqueue(1, b"\0" * 1000)
                self.assertTrue(await self.until(lambda: self.vc.left), "бот остался в войсе")
                self.assertNotIn(5, self.jv.listeners)

    async def test_minutes_stopped_by_voice(self):
        li = self.listen(meeting=True)
        mid = li.meeting_id
        self.mins.add_line(self.db, mid, 5, 1, "привет")
        self.hears("Швейцар, закончи протокол.")
        answer = []

        async def handle(ctx, cmd, send):  # ровно то, что делает действие protocol у помощника
            answer.append(await self.jv.minutes_stop(self.g, ctx.author))
            return answer[0]
        self.asst.handle = handle
        li.enqueue(1, b"\0" * 1000)
        self.assertTrue(await self.until(lambda: self.boss.sent), "отчёт не ушёл")
        self.assertEqual(self.status(mid)["status"], "done")
        self.assertTrue(await self.until(lambda: self.vc.left))
        self.assertTrue(answer, "команда помощника оборвалась на середине")


class StayAtMeeting(JarvisCase):
    """В-38: объявления и перенос не уводят бота с записи собрания, чужой войс в протокол не попадает."""

    async def test_announce_elsewhere_skipped(self):
        li = self.listen(meeting=True)
        self.assertFalse(await self.music.announce(self.g, [20], text="Напоминаю"))
        self.assertEqual((self.vc.channel.id, li.channel_id, self.music.hold[5], self.said), (10, 10, 10, []))
        self.assertTrue(await self.music.announce(self.g, [20, 10], text="Сбор"))
        self.assertEqual(self.said, [10], "говорим только там, где идёт запись")
        self.assertTrue(await self.music.announce(self.g, [20], text="Тревога", siren=True, priority=True))
        self.assertEqual(set(self.said), {10})

    async def test_alarm_answer_is_honest(self):
        self.listen(meeting=True)
        self.music.voice_targets = lambda g, limit=3: [self.b]
        self.bot.log = AsyncMock()
        inter = MagicMock(guild=self.g, response=MagicMock(send_message=AsyncMock()),
                          followup=MagicMock(send=AsyncMock()))
        inter.user = self.boss
        await self.M.Music.alarm_cmd.callback(self.music, inter, "налёт")
        self.assertIn("запис", inter.followup.send.await_args.args[0])

    async def test_commands_listener_returns(self):
        """Обычный слушатель: сходил сказать в чужой войс — вернулся к хозяину и слушает его."""
        li = self.listen()
        self.assertTrue(await self.music.announce(self.g, [20], text="Напоминаю"))
        self.assertEqual(self.said, [20])
        self.assertEqual((self.vc.channel.id, li.channel_id, self.music.hold[5]), (10, 10, 10))

    async def test_dragged_away_comes_back(self):
        li = self.listen(meeting=True)
        with patch.object(self.J, "RETURN_WAIT", 0):
            await self.vc.move_to(self.b)
            self.assertEqual((li.channel_id, self.music.hold[5]), (10, 10))
            self.assertTrue(await self.until(lambda: self.vc.channel.id == 10), "не вернулся на собрание")
            self.assertIsNotNone(li.minutes)

    async def test_cannot_return_closes_minutes(self):
        li = self.listen(meeting=True)
        mid = li.meeting_id
        self.music.back = AsyncMock()  # вернуться не вышло
        with patch.object(self.J, "RETURN_WAIT", 0):
            await self.vc.move_to(self.b)
            self.assertTrue(await self.until(lambda: self.boss.sent), "отчёт не ушёл")
        self.assertEqual(self.status(mid)["status"], "done")

    async def test_foreign_voice_not_recorded(self):
        li = self.listen(meeting=True)
        self.vc.channel, self.vc.secret_key = self.b, b"x"
        with patch.object(self.J, "parse_rtp", side_effect=AssertionError("звук чужого войса разобран")):
            li.packet(self.vc, b"data")

    async def test_second_minutes_elsewhere_keeps_first(self):
        li = self.listen(meeting=True)
        mid = li.meeting_id
        self.men[2] = Man(2, self.b)
        res = await self.jv.minutes_start(self.g, self.men[2])
        self.assertIn("протокол", res)
        self.assertEqual((li.meeting_id, li.channel_id), (mid, 10))


class VoiceConfirm(JarvisCase):
    """В-9: голосовое «нет» главнее «да», согласие — только короткая фраза целиком."""

    def test_words(self):
        for t in ("да", "Да, выполняй", "давай", "подтверждаю", "ок", "да-да", "ну давай", "да, делай", "окей", "выполняй",
                  "да, подтверждаю", "да конечно"):
            self.assertEqual(self.J.verdict(t), "yes", t)
        for t in ("нет", "нет, не выполняй", "нет, не делай", "не надо, давай потом", "отмена", "стоп", "не выполняй",
                  "да нет", "да, хотя нет, отмени", "не нужно", "не делай этого", "ок, отбой", "давай не будем", "погоди, не надо"):
            self.assertEqual(self.J.verdict(t), "no", t)
        for t in ("давай включи музыку", "да кто его знает", "", "давай", "что ты сказал", "ну"):
            self.assertEqual(self.J.verdict(t), "yes" if t == "давай" else "", t)

    async def test_dialog(self):
        li = self.listen()
        said = []
        self.jv.say = AsyncMock(side_effect=lambda g, t, reply=False: said.append(t))
        self.asst.run = AsyncMock(return_value=["ок"])
        self.asst.handle = AsyncMock(return_value="включил")
        plan = ("план", NS(author=NS(id=1)))

        async def tell(text):
            self.hears("Швейцар, " + text)
            await li.phrase(1, b"\0" * 1000)
        li.pending = (*plan, time.monotonic())
        await tell("нет, не выполняй")
        self.asst.run.assert_not_awaited()
        self.assertIsNone(li.pending)
        li.pending = (*plan, time.monotonic())
        await tell("давай включи музыку")  # не согласие и не отказ — переспрашиваем
        self.asst.run.assert_not_awaited()
        self.asst.handle.assert_not_awaited()
        self.assertEqual(said[-1], self.J.AGAIN)
        await tell("да, выполняй")
        self.asst.run.assert_awaited_once()
        self.assertIsNone(li.pending)
        li.pending = (*plan, time.monotonic())
        await tell("включи музыку")
        await tell("включи музыку")  # второй раз не о том — старый план забыт, это новая просьба
        self.asst.handle.assert_awaited_once()
        self.assertIsNone(li.pending)
        await tell("да")
        self.asst.run.assert_awaited_once()


class MinutesOrder(JarvisCase):
    """В-21: фразы протокола стоят по времени начала речи, а не по очереди распознавания."""

    async def test_order(self):
        li = self.listen(meeting=True)
        self.men[2] = Man(2, self.a)
        text = {b"a": "Кто за то, чтобы взять новичка?", b"b": "Я против", b"c": "Тогда вопрос закрыт", b"d": "Постойте"}
        self.hears(text.get, delay=0.1)
        for uid, pcm in ((1, b"a"), (2, b"b"), (1, b"c"), (2, b"d")):
            li.enqueue(uid, pcm)
            await asyncio.sleep(0.04)
        self.assertTrue(await self.until(lambda: len(self.mins.lines(self.db, li.meeting_id)) == 4))
        self.assertEqual([t for _, _, t in self.mins.lines(self.db, li.meeting_id)], list(text.values()))

    async def test_time_is_start_of_speech(self):
        li = self.listen(meeting=True)
        self.hears("длинная речь")
        real = time.time
        with patch.object(self.J, "parse_rtp", return_value=(1, b"\1\2\3\4")), \
                patch.object(self.J, "safe_decode", return_value=b"\x00\x20" * 1920), \
                patch.object(self.J, "Decoder", MagicMock()), patch.object(self.J.time, "time", lambda: real() - 600):
            li.users[1] = 1
            self.vc.dave = None
            self.vc.secret_key = b"k"
            for _ in range(50):
                li.packet(self.vc, b"x")
        start = real() - 600
        li.last[1] -= 10  # замолчал
        li.flush_once()
        self.assertTrue(await self.until(lambda: self.mins.lines(self.db, li.meeting_id)))
        self.assertAlmostEqual(self.mins.lines(self.db, li.meeting_id)[0][0], start, delta=3)


class MinutesTail(JarvisCase):
    """В-22: конец собрания не теряется — очередь дораспознаётся, несделанное честно указано в отчёте."""

    def tail(self, li, n=4):
        """Одна фраза в работе, n − 1 в очереди и недоговорённое в буфере."""
        for i in range(n):
            li.enqueue(2, b"%d" % i, 1000 + i)
        li.buf[1], li.last[1], li.began[1] = bytearray(b"9" * self.J.BYTES_PER_SEC), time.monotonic(), 2000

    def texts(self, mid):
        return [t for _, _, t in self.mins.lines(self.db, mid)]

    async def test_stop_recognises_tail(self):
        li = self.listen(meeting=True)
        mid = li.meeting_id
        self.hears(lambda pcm: "фраза " + pcm[:1].decode(), delay=0.05)
        self.tail(li)
        await asyncio.sleep(0.02)
        await self.jv.stop(self.g, "собрание закончилось")
        self.assertTrue(self.vc.left, "из войса выходим сразу, не дожидаясь распознавания")
        self.assertIn("аспозна", await self.jv.last_report(self.g, self.boss))  # пока идёт — не закрываем раньше срока
        self.assertEqual(self.status(mid)["status"], "open")
        self.assertTrue(await self.until(lambda: self.boss.sent))
        self.assertEqual(self.texts(mid), [f"фраза {i}" for i in (0, 1, 2, 3, 9)])
        self.assertEqual(self.status(mid)["skipped"], 0)

    async def test_command_recognises_tail(self):
        li = self.listen(meeting=True, auto=False)
        mid = li.meeting_id
        self.hears(lambda pcm: "фраза " + pcm[:1].decode(), delay=0.05)
        self.tail(li)
        await asyncio.sleep(0.02)
        res = await self.jv.minutes_stop(self.g, self.boss)
        self.assertIn("(5 фраз)", res)
        self.assertEqual(self.texts(mid), [f"фраза {i}" for i in (0, 1, 2, 3, 9)])
        self.assertIs(self.jv.listeners.get(5), li)  # включал человек — команды слушаем дальше

    async def test_not_in_time_is_counted(self):
        li = self.listen(meeting=True)
        mid = li.meeting_id
        self.hears("x", delay=30)
        self.tail(li)
        await asyncio.sleep(0.02)
        with patch.object(self.J, "TAIL_SEC", 0.1, create=True):
            await self.jv.stop(self.g, "меня отключили")
            self.assertTrue(await self.until(lambda: self.boss.sent))
        self.assertEqual(self.status(mid)["skipped"], 5)
        self.assertIn("распознано фрагментов речи: 5", self.bot.embed.call_args.args[1])

    async def test_reconnect_keeps_queue(self):
        li = self.listen(meeting=True)
        self.hears(lambda pcm: "фраза " + pcm[:1].decode(), delay=0.02)
        self.tail(li)
        li.reset()  # голосовое соединение сменилось посреди собрания
        self.assertTrue(await self.until(lambda: len(self.texts(li.meeting_id)) == 5, 2), "фразы пропали")


class WhoDidIt(unittest.IsolatedAsyncioTestCase):
    """В-27: автор действия в журнале — только наверняка. Discord копит отключения, переносы и удаления в одной записи
    аудита: время у неё старое, растёт только счётчик."""

    async def asyncSetUp(self):
        import datetime as dt
        from core.db import DB
        self.J = J = importlib.import_module("cogs.journal")
        self.db = DB(":memory:")
        bot = self.bot = MagicMock(db=self.db)
        bot.ch = lambda *a: None
        bot.has = lambda *a: False
        bot.wait_until_ready = asyncio.Event().wait  # фоновые циклы в тесте не нужны
        self.j = J.Journal(bot)
        self.addCleanup(self.j.cog_unload)
        self.j.suspect = AsyncMock()
        self.men = {i: NS(id=i, name=n, display_name=n, mention=f"<@{i}>", bot=False)
                    for i, n in ((1, "Mod"), (2, "A"), (3, "B"))}
        self.log = []
        self.can = True

        async def logs(limit=0, action=None):
            for e in [x for x in self.log if x.action == action]:
                yield e
        self.g = NS(id=10, owner_id=99, audit_logs=logs, get_member=self.men.get, get_channel=lambda i: None,
                    me=NS(guild_permissions=NS(view_audit_log=True)))
        bot.get_guild = lambda i: self.g
        for m in self.men.values():
            m.guild = self.g
        self.dt, self.ch = dt, NS(id=50, mention="<#50>")
        p = patch.object(J, "AUDIT_WAIT", 0.02, create=True)
        p.start()
        self.addCleanup(p.stop)
        if not hasattr(J.Journal, "merged"):  # прежний код ждал ровно 1.5 с
            p = patch.object(J.asyncio, "sleep", AsyncMock())
            p.start()
            self.addCleanup(p.stop)

    def entry(self, action, ago, count=1, target=None, channel=None):
        e = NS(id=len(self.log) + 1, action=action, user=self.men[1], user_id=1, target=target,
               created_at=self.dt.datetime.now(self.dt.timezone.utc) - self.dt.timedelta(seconds=ago),
               extra=NS(count=count, channel=NS(id=channel) if channel else None))
        self.log.insert(0, e)
        return e

    def last(self, n=1):
        return [r["text"] for r in self.db.all("SELECT text FROM member_log ORDER BY id DESC LIMIT ?", n)][::-1]

    @staticmethod
    def vs(ch):
        return NS(channel=ch, self_mute=False, self_deaf=False, self_video=False, self_stream=False, mute=False, deaf=False)

    async def move(self, uid, to=None):
        await self.j.on_voice_state_update(self.men[uid], self.vs(self.ch), self.vs(to))
        return self.last()[0]

    async def delete(self, uid, cached=True):
        msg = NS(author=self.men[uid], content="текст", attachments=[], channel=NS(id=60, mention="<#60>"))
        await self.j.on_raw_message_delete(NS(guild_id=10, channel_id=60, message_id=5, cached_message=msg if cached else None))
        return (self.last() or [""])[0]

    async def test_disconnect(self):
        A = self.J.A
        e = self.entry(A.member_disconnect, 0)
        self.assertIn("Mod", await self.move(2))
        self.assertNotIn("Mod", await self.move(3), "вышел сам, а записали на модератора")
        e.created_at -= self.dt.timedelta(minutes=2)
        e.extra.count = 2  # снова отключил — запись та же, счётчик вырос
        self.assertIn("Mod", await self.move(3))

    async def test_disconnect_unclear(self):
        """Один отключён, другой вышел сам в ту же секунду: кто из них — не знаем, автора не пишем."""
        self.entry(self.J.A.member_disconnect, 0)
        await asyncio.gather(self.move(2), self.move(3))
        self.assertFalse([t for t in self.last(2) if "Mod" in t])
        self.log[0].extra.count = 3  # а теперь отключил обоих
        await asyncio.gather(self.move(2), self.move(3))
        self.assertEqual(len([t for t in self.last(2) if "Mod" in t]), 2)

    async def test_move(self):
        to = NS(id=51, mention="<#51>")
        self.entry(self.J.A.member_move, 0, channel=51)
        self.assertIn("перенёс", await self.move(2, to))
        self.assertNotIn("перенёс", await self.move(3, to))

    async def test_delete(self):
        A = self.J.A
        self.assertIn("(сам)", await self.delete(2))
        e = self.entry(A.message_delete, 0, target=self.men[2], channel=60)
        self.assertIn("Mod", await self.delete(2))
        e.created_at -= self.dt.timedelta(seconds=40)
        for n in range(2, 7):
            e.extra.count = n
            self.assertIn("Mod", await self.delete(2), f"{n}-е удаление модератором")
        self.assertIn("(сам)", await self.delete(2))  # счётчик не вырос — удалил свой
        self.assertEqual(self.j.suspect.await_count, 6)

    async def test_delete_unknown(self):
        self.entry(self.J.A.message_delete, 40, count=6, target=self.men[2], channel=60)  # бот видит запись впервые
        t = await self.delete(2)
        self.assertNotIn("(сам)", t)
        self.assertNotIn("Mod", t)
        self.assertIn("неизвестно", t)
        self.assertIn("(сам)", await self.delete(2))
        await self.delete(2, cached=False)  # чужое удаление прошло мимо журнала — счётчик вырос не из-за нас
        self.log[0].extra.count = 7
        self.assertIn("неизвестно", await self.delete(2))
        self.g.me.guild_permissions.view_audit_log = False
        self.assertIn("неизвестно", await self.delete(2))


class PublicIssues(unittest.IsolatedAsyncioTestCase):
    """В-12: в публичную задачу GitHub не попадает ничего, что написал или как назвал себя человек."""
    SECRET = ("Привет", "Ivan_Test", "12-34-56", "Семья Секретная", "Users", os.path.expanduser("~"))

    async def asyncSetUp(self):
        from core.db import DB
        self.E = importlib.import_module("cogs.errorwatch")
        self.db = DB(":memory:")
        self.db.c.execute("CREATE TABLE bot_errors(sig TEXT PRIMARY KEY, title TEXT, sample TEXT, count INTEGER DEFAULT 1,"
                          " first_ts INTEGER, last_ts INTEGER, reported INTEGER DEFAULT 0, issue INTEGER, version TEXT)")
        bot = MagicMock(db=self.db)
        bot.wait_until_ready = asyncio.Event().wait
        self.dev = MagicMock(send=AsyncMock())
        bot.get_user.return_value = self.dev
        self.db.set("dev:user", 1)
        self.db.set("dev:gh_token", "t")
        self.cog = self.E.ErrorWatch(bot)  # база от прежней версии — колонка добавляется сама
        self.addCleanup(self.cog.cog_unload)
        self.sent = []

        async def gh(method, path, token, payload=None):
            self.sent.append(payload)
            return 201, {"number": 5}
        self.cog.gh = gh

    def record(self, msg, *args, exc=None):
        import logging
        return logging.LogRecord("family-bot.test", logging.ERROR, os.path.join(self.E.ROOT, "cogs", "applications.py"),
                                 77, msg, args, exc, "on_submit")

    async def test_issue_is_clean(self):
        import sys
        try:
            try:
                int("Привет, я @Ivan_Test 12-34-56")
            except ValueError as e:
                raise RuntimeError("Семья Секретная") from e
        except RuntimeError:
            self.cog.collector.emit(self.record("Окно заявки %s от %s", "Семья Секретная", "Ivan_Test", exc=sys.exc_info()))
        try:
            import json
            json.loads("{Привет Ivan_Test")  # падает в чужой библиотеке, путь — из домашней папки
        except ValueError:
            t, e, tb = sys.exc_info()
            self.cog.collector.emit(self.record("x", exc=(t, e, tb.tb_next)))
        self.cog.collector.emit(self.record("Семья Секретная: Привет от Ivan_Test"))  # текст собран заранее (f-строка)
        await self.cog.report()
        self.assertEqual(len(self.sent), 3)
        for p in self.sent:
            text = p["title"] + p["body"]
            for s in self.SECRET:
                self.assertNotIn(s, text)
        first = self.sent[0]["title"] + self.sent[0]["body"]
        for s in ("RuntimeError", "ValueError", "tests/test_fix_d4.py", "повторов: 1"):
            self.assertIn(s, first)
        self.assertIn("cogs/applications.py:77", self.sent[2]["title"])
        blob = self.dev.send.await_args.kwargs["file"].fp.read().decode()  # разработчику в ЛС — полностью
        self.assertIn("Привет, я @Ivan_Test", blob)

    async def test_old_rows(self):
        self.db.q("INSERT INTO bot_errors(sig, title, sample, first_ts, last_ts, version) VALUES(?,?,?,?,?,?)",
                  "log:x:Привет", "Ivan_Test", "Привет", 1, 1, "1")
        await self.cog.report()
        for s in self.SECRET:
            self.assertNotIn(s, self.sent[0]["title"] + self.sent[0]["body"])


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def workflow(name):
    with open(os.path.join(ROOT, ".github", "workflows", name), encoding="utf-8") as f:
        return f.read()


def job(text, name):
    """Кусок workflow с одним заданием (без разборщика YAML: лишняя библиотека боту не нужна)."""
    m = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  \w[\w-]*:\n|\Z)", text)
    return m.group(1) if m else ""


def script(text, step):
    """Текст «run: |» шага с этим именем."""
    m = re.search(rf"(?ms)^( +)- name: {re.escape(step)}\n.*?^\1  run: \|\n(.*?)(?=^\1- |^\1?\S|\Z)", text)
    return textwrap.dedent(m.group(2)) if m else ""


class OrderWorkflow(unittest.TestCase):
    """В-14: Claude на GitHub не может записать в репозиторий сам — ветку заказа отправляет отдельное задание."""

    def setUp(self):
        self.text = workflow("claude-request.yml")

    def test_claude_has_no_write_access(self):
        part = job(self.text, "implement")
        self.assertIn("anthropics/claude-code-action", part)
        self.assertRegex(part, r"(?m)^    permissions:\n      contents: read\n")
        self.assertNotRegex(part, r":\s*write\b")
        self.assertIn("persist-credentials: false", part)
        self.assertIn("github_token: ${{ github.token }}", part)  # иначе действие само получит ключ с правом записи
        self.assertNotIn("git push", part)

    def test_only_publish_writes(self):
        part = job(self.text, "publish")
        self.assertIn("contents: write", part)
        self.assertNotIn("claude-code-action", part)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", part)
        self.assertRegex(self.text, r"(?m)^permissions: \{\}$")
        checks = workflow("check.yml")  # тесты заказа выполняют его код — тоже без права записи
        self.assertRegex(checks, r"(?m)^permissions:\n  contents: read$")
        self.assertIn("persist-credentials: false", checks)

    def test_publish_script(self):
        code = script(self.text, "Проверить и отправить ветку")
        self.assertTrue(code)
        bash = shutil.which("bash")
        if not bash or "system32" in bash.lower() or not shutil.which("git"):
            self.skipTest("нет bash или git")
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.com", "BRANCH": "claude/req-7", "BASE": "main"}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            def git(*a, cwd):
                return subprocess.run(["git", *a], cwd=cwd, env=env, check=True, capture_output=True, text=True,
                                      encoding="utf-8").stdout.strip()

            def put(where, name, text):
                path = os.path.join(where, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
            hub, src = os.path.join(tmp, "hub.git"), os.path.join(tmp, "src")
            git("init", "-q", "--bare", "-b", "main", hub, cwd=tmp)
            git("clone", "-q", hub, src, cwd=tmp)
            git("checkout", "-q", "-b", "main", cwd=src)
            put(src, "bot.py", "1")
            put(src, "launcher.py", "1")
            git("add", "-A", cwd=src)
            git("commit", "-qm", "начало", cwd=src)
            git("push", "-q", "origin", "main", cwd=src)
            main_sha = git("rev-parse", "main", cwd=src)
            for n, (files, good) in enumerate(((("bot.py", "cogs/новое.py"), True), ((".github/workflows/x.yml",), False),
                                               (("bot.py", "launcher.py"), False), ((".github/ключ.yml",), False))):
                with self.subTest(files):
                    git("checkout", "-q", "-B", "claude/req-7", "main", cwd=src)
                    for f in files:
                        put(src, f, f"новое {n}")
                    git("add", "-A", cwd=src)
                    git("commit", "-qm", "заказ", cwd=src)
                    work = os.path.join(tmp, f"w{n}")
                    git("clone", "-q", hub, work, cwd=tmp)
                    before = git("ls-remote", hub, "refs/heads/claude/req-7", cwd=tmp)
                    git("bundle", "create", os.path.join(work, "request.bundle"), "main..claude/req-7", cwd=src)
                    p = subprocess.run([bash, "-e", "-o", "pipefail", "-c", code], cwd=work, env=env, capture_output=True,
                                       text=True, encoding="utf-8")
                    after = git("ls-remote", hub, "refs/heads/claude/req-7", cwd=tmp)
                    self.assertEqual(p.returncode == 0, good, p.stdout + p.stderr)
                    if good:
                        self.assertIn(git("rev-parse", "claude/req-7", cwd=src), after)
                    else:
                        self.assertEqual(before, after, "запрещённая правка ушла в репозиторий")
                    self.assertIn(main_sha, git("ls-remote", hub, "refs/heads/main", cwd=tmp))

    def test_bot_expects_same_branch(self):
        dr = importlib.import_module("cogs.devrequests")
        self.assertEqual(dr.branch("${{ github.event.issue.number }}"), re.search(r"BRANCH: (.+)", self.text).group(1))


class HostWatch(unittest.TestCase):
    """В-3: внешний сторож — одна задача на простой, без ложных тревог и повторов."""

    def setUp(self):
        self.W = importlib.import_module("tools.watch_host")
        self.issues, self.calls, self.hooks, self.now = [], [], [], 1_800_000_000

    def api(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if method == "GET":
            return [i for i in self.issues if i["state"] == "open"]
        if path == "/issues":
            self.issues.append({"number": len(self.issues) + 1, "state": "open", **payload})
            return self.issues[-1]
        n = int(path.split("/")[2])
        if method == "PATCH":
            self.issues[n - 1].update(payload)
        return {}

    def run_(self, *answers):
        """answers — итоги проверок по порядку: "" — жив, иначе причина."""
        left = list(answers)
        out = self.W.run(lambda: left.pop(0), self.api, self.hooks.append, clock=lambda: self.now,
                         sleep=lambda s: setattr(self, "now", self.now + s))
        self.assertFalse(left, "проверок меньше, чем ожидали")
        return out

    def test_story(self):
        self.run_("")
        self.run_("таймаут", "")  # моргнул — не тревожим
        self.assertFalse(self.issues)
        self.run_("таймаут", "ошибка 502")
        self.assertEqual(len(self.issues), 1)
        i = self.issues[0]
        self.assertRegex(i["title"], r"^Швейцар не отвечает с \d\d\.\d\d \d\d:\d\d МСК$")
        self.assertEqual(i["labels"], ["bot-down"])
        self.assertIn("502", i["body"])
        self.now += 600
        self.run_("ошибка 502")  # всё ещё лежит — второй задачи нет
        self.assertEqual((len(self.issues), len(self.hooks)), (1, 1))
        self.now += 3600
        self.run_("")
        self.assertEqual(i["state"], "closed")
        note = [p for m, u, p in self.calls if u == "/issues/1/comments"][0]["body"]
        self.assertIn("1 ч 14 мин", note)
        self.assertEqual(len(self.hooks), 2)
        self.run_("")
        self.assertEqual(len(self.hooks), 2)
        self.run_("таймаут", "таймаут")
        self.assertEqual(len(self.issues), 2)

    def test_check(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        replies, hits = [], []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                code, body = replies.pop(0) if len(replies) > 1 else replies[0]
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                """Тишина в выводе тестов."""
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url, ok = f"http://127.0.0.1:{srv.server_port}/health", (200, b'{"ok": true, "ready": true}')

        def check(*r):
            replies[:] = r
            return self.W.check(url, sleep=lambda s: None)
        self.assertEqual(check(ok), "")
        self.assertEqual(check((502, b""), (502, b""), ok), "")
        self.assertIn("502", check((502, b"")))
        self.assertIn("не Швейцар", check((200, b"<html>Server is offline</html>")))
        self.assertIn("Discord", check((200, b'{"ok": true, "ready": false}')))
        self.assertEqual(len(hits), 1 + 3 * 4)
        srv.shutdown()

    def test_workflow(self):
        t = workflow("watch.yml")
        for s in ("schedule:", "workflow_dispatch:", "issues: write", "contents: read", "tools/watch_host.py",
                  "WATCH_WEBHOOK: ${{ secrets.WATCH_WEBHOOK }}"):
            self.assertIn(s, t)
        self.assertNotIn("contents: write", t)


if __name__ == "__main__":
    unittest.main()
