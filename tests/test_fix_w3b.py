# -*- coding: utf-8 -*-
"""Исправления после ревью, участок w3b: имя рядом с фамилией, копия базы, наборы SoundCloud, новости дела, соседи тестов."""
import asyncio
import datetime as dt
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import daily, maintenance
from core import family, ytworker
from core.db import DB
from core.forum import analyze, find_person, surname_rx
from tests.test_fix_d3 import Cycle, folk
from tests.test_fix_d4 import music_cog

RX = surname_rx("Ульянов")


class NameBeside(Cycle):
    """Р-4: имя, отделённое от фамилии запятой, скобкой или прозвищем, — всё ещё имя этого человека."""
    ALL = folk("Ваня", "Никита", "Иван", "Роман")

    def who(self, text, title="Жалоба"):
        r = analyze(title, text, "Чужой", RX, self.ALL)
        return r["who"] and r["who"]["name"].split()[0]

    def test_separated_names(self):
        for text in ("Ответчик: Ваня «Ваньок» Ульянов", "Ник нарушителя: Ульянов, Ваня", "Ответчик: Ваня (Ульянов)",
                     "Ответчик: Ваня [Ульянов]", "Ответчик: Ваня-Ульянов", 'Ответчик: Ваня "Тигр" Ульянов', "Ответчик: Ваня, Ульянов",
                     "Ответчик: Ваня (Тигр) Ульянов", "Ответчик: Ульянов (Ваня)", "Ответчик: Ульянов «Тигр» Ваня", "Ответчик: «Ваня» Ульянов",
                     "Ответчик: Ulyanov, Vanya | 64524", "Ответчик Ульянов, Ваня Петрович", "Ответчик: Ваня Петрович «Тигр» Ульянов",
                     "Ответчик: Ульянов – Ваня", "Ответчик: сотрудник ФСБ Ульянов, позывной Тигр" + "\nНик нарушителя: Ульянов Ваня",
                     "Ник нарушителя: Ваня, сотрудник ФСБ, Ульянов", "Прошу наказать Ульянова, Ваню за ДТП"):
            self.assertEqual(self.who(text), "Ваня", text)
            self.assertEqual((find_person(self.ALL, text.split("\n")[-1], RX) or {}).get("name"), "Ваня Ульянов", text)

    def test_other_people_are_not_taken(self):
        for text in ("Ответчик: Сергей «Ваня» Ульянов", "Ответчик: Сергей Ульянов, Ваня", "Ответчик: Ульянов, Иван Кротов",
                     "Ответчик: Ульянов, Кротов Иван", "Прошу наказать Ульянова, Иванова, Петрова", "Ответчик: Ульянов, свидетель Иван",
                     "Ответчик: Ульянов, истец: Иван", "Ответчик: Кротов Иван (Ульянов)", "Прошу наказать Ульянова, Иван мне всё рассказал",
                     "Истец Мавроди Иван - Ульянов", "Ответчик: Ульянов, на видео Иван Кротов", "Ответчик: Романов-Ульянов",
                     "Ответчик: Ульянов, Романов", "Ответчик: Ульянов, Ivanov"):
            self.assertIsNone(self.who(text), text)

    def ask(self, title, body, **case):
        self.db.q("DELETE FROM forum_cases")
        row = dict(guild_id=5, thread_id=77, title=title, url="u", kind="иск", role="defendant", defendant="Ульянов", applicant="Чужой",
                   status="pending", body=body, updated_ts=1, **case)
        self.db.q(f"INSERT INTO forum_cases({', '.join(row)}) VALUES({', '.join('?' * len(row))})", *row.values())
        for k in ("forum:last", "forum:last_ok"):
            self.db.gset(5, k, int(time.time()))
        return self.fw.person_report(self.g, self.person)

    def setUp(self):
        super().setUp()
        self.person = type("M", (), {"id": 11, "display_name": "Ваня Ульянов"})()

    def test_old_unlinked_case_is_found(self):
        """Дело уже лежит в базе без привязки — человек его всё равно видит."""
        for body in ("Ответчик: Ваня «Ваньок» Ульянов", "Ник нарушителя: Ульянов, Ваня", "Ответчик: Ваня (Ульянов)"):
            r = self.ask("Исковое заявление", body)
            self.assertIn("Исковое заявление", r, body)
            self.assertNotIn("Чисто", r)
            self.assertNotIn("озможно", r)

    def test_nameless_case_is_maybe_yours(self):
        r = self.ask("Исковое заявление", "Ответчик: Ульянов")
        self.assertNotIn("Чисто", r)
        self.assertIn("Возможно, про тебя", r)
        self.assertIn("Исковое заявление", r)

    def test_someone_elses_case_stays_clean(self):
        for body, case in (("Ответчик: Сергей Ульянов", {}), ("Ответчик: Ульянов", {"member_id": 99}), ("Ответчик: Ульянов", {"head": 1})):
            self.assertIn("Чисто", self.ask("Иск", body, **case), body)
        self.assertNotIn("Чисто", self.ask("Иск", "Ответчик: Ульянов"))
        self.person.display_name = "Пётр Кротов"
        self.db.q("DELETE FROM forum_people")
        self.assertIn("Чисто", self.ask("Иск", "Ответчик: Ульянов"))  # человек с другой фамилией тут ни при чём


class BackupSpace(unittest.TestCase):
    """Р-5: копия для ЛС собирается рядом с базой, не съедает диск и не пропадает молча."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "live.db")
        self.db = DB(self.path)
        self.addCleanup(self.db.c.close)
        self.folder = os.path.join(self.dir.name, "backups")

    def test_works_next_to_the_base_and_takes_little_space(self):
        self.db.c.execute("CREATE TABLE junk(guild_id INTEGER, t TEXT)")
        self.db.c.executemany("INSERT INTO junk VALUES(5, ?)", [(os.urandom(500).hex(),) for _ in range(12000)])
        self.db.c.execute("CREATE TABLE msg_cache(message_id INTEGER PRIMARY KEY, guild_id INTEGER, text TEXT, ts INTEGER)")
        self.db.c.executemany("INSERT INTO msg_cache(message_id, guild_id, text, ts) VALUES(?, 5, ?, 1)",
                              [(i, "х" * 400) for i in range(4000)])
        self.db.c.commit()
        self.db.c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        live, peak = os.path.getsize(self.path), 0

        def measure(*_):
            nonlocal peak
            peak = max(peak, sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(self.folder) for f in fs))

        real, statements = sqlite3.connect, []

        def connect(*a, **k):
            c = real(*a, **k)
            c.set_trace_callback(lambda q: (statements.append(q), measure()))
            c.set_progress_handler(measure, 2000)
            return c
        with patch.object(daily.sqlite3, "connect", connect), \
                patch.object(tempfile, "gettempdir", side_effect=AssertionError("системная временная папка")):
            buf = daily.make_backup(self.path)
        self.assertGreater(peak, live * 0.5)  # работали действительно здесь
        self.assertLess(peak, live * 2.1)
        self.assertTrue(any(q.startswith("VACUUM INTO") for q in statements))
        self.assertFalse([q for q in statements if q.strip().upper() == "VACUUM"])
        self.assertEqual(os.listdir(self.folder), [])  # за собой прибрали
        with zipfile.ZipFile(buf) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), ["family.db"])

    @unittest.skipUnless(daily.LZMA, "Python без LZMA")
    def test_lzma_is_light(self):
        """Архив распаковывает обычный zipfile, а словарь (память и процессор хостинга) — маленький."""
        buf = daily.make_backup(self.path)
        with zipfile.ZipFile(buf) as z:
            i = z.infolist()[0]
            self.assertEqual(i.compress_type, zipfile.ZIP_LZMA)
            raw = buf.getvalue()[i.header_offset + 30 + len(i.filename):]
            self.assertLessEqual(int.from_bytes(raw[5:9], "little"), 4 << 20)
            self.assertEqual(z.read(i)[:15], b"SQLite format 3")

    def test_foreign_family_copy(self):
        self.db.gset(5, "set:warn_days", "30")
        self.db.gset(6, "set:warn_days", "77")
        self.db.set("home_guild", "6")
        path = daily.unpack_upload(daily.make_backup(self.path, 5).getvalue(), self.dir.name)
        c = sqlite3.connect(path)
        self.addCleanup(c.close)
        self.assertEqual(c.execute("SELECT guild_id FROM guild_settings").fetchall(), [(5,)])
        self.assertEqual(c.execute("SELECT * FROM settings").fetchall(), [])

    def cog(self):
        c = daily.Daily.__new__(daily.Daily)
        c.bot = MagicMock(db=self.db, log=AsyncMock())
        c.bot.is_home.return_value = False
        c.owner = AsyncMock(return_value=SimpleNamespace(id=1))
        return c, discord.Object(5)

    def test_failure_is_retried_and_told_once(self):
        c, g = self.cog()
        day = [dt.datetime(2026, 12, 25, 3, tzinfo=dt.timezone.utc)]
        for err in (sqlite3.OperationalError("database or disk is full"), OSError(28, "No space left")):
            self.db.q("DELETE FROM guild_settings")
            with patch.object(daily, "make_backup", side_effect=err) as mk, patch.object(daily, "now", lambda: day[0]), \
                    patch.object(daily, "safe_dm", AsyncMock(return_value=True)) as dm, self.assertLogs("family-bot.daily", "ERROR"):
                for _ in range(6):
                    asyncio.run(c.backup(g))
                self.assertEqual(mk.call_count, 3)
                self.assertEqual(dm.await_count, 1)
                self.assertIn("не сделана", dm.await_args.args[1])
                day[0] += dt.timedelta(days=1)  # назавтра — заново
                asyncio.run(c.backup(g))
                self.assertEqual(mk.call_count, 4)

    def test_second_try_succeeds(self):
        c, g = self.cog()
        with patch.object(daily, "make_backup", side_effect=[OSError("нет места"), io.BytesIO(b"zip")]) as mk, \
                patch.object(daily, "now", lambda: dt.datetime(2026, 12, 25, 3, tzinfo=dt.timezone.utc)), \
                patch.object(daily, "safe_dm", AsyncMock(return_value=True)) as dm, self.assertLogs("family-bot.daily", "ERROR"):
            for _ in range(4):
                asyncio.run(c.backup(g))
        self.assertEqual(mk.call_count, 2)
        self.assertEqual(["file" in x.kwargs for x in dm.await_args_list], [False, True])

    def test_manual_copy_tells_about_failure(self):
        c, _ = self.cog()
        inter = MagicMock(response=AsyncMock(), followup=AsyncMock())
        inter.user.id = inter.guild.owner_id = 1
        with patch.object(daily, "make_backup", side_effect=OSError("нет места")), self.assertLogs("family-bot.daily", "ERROR"):
            asyncio.run(daily.Daily.backup_cmd.callback(c, inter))
        self.assertIn("не сделана", inter.followup.send.await_args.args[0])

    def test_leftovers_are_swept(self):
        os.makedirs(os.path.join(self.folder, daily.TMP_PREFIX + "abc"))
        for f in (daily.TMP_PREFIX + "abc/family.db", "family-2026-12-01.db.tmp", "family-2026-12-01.db", "family-pc-2026.zip"):
            with open(os.path.join(self.folder, f), "w") as h:
                h.write("x")
        daily.sweep(self.folder)
        self.assertEqual(sorted(os.listdir(self.folder)), ["family-2026-12-01.db", "family-pc-2026.zip"])
        daily.sweep(os.path.join(self.folder, "нет такой"))
        c, _ = self.cog()
        c.bot.wait_until_ready = AsyncMock()
        with patch.object(daily, "sweep") as sw:
            asyncio.run(c._before())
        sw.assert_called_once()


class Sets(unittest.IsolatedAsyncioTestCase):
    """Р-6: набор SoundCloud берём списком — сами треки разбираются перед проигрыванием, по одному."""
    SET = "https://soundcloud.com/chill/sets/planet-wild"

    def setUp(self):
        self.mod, self.m = music_cog()
        self.m.bot.spawn = lambda c, name=None: asyncio.get_running_loop().create_task(c)  # как настоящий: возвращает задачу
        self.m.show_panel = AsyncMock()
        self.vc = MagicMock(is_playing=lambda: True, is_paused=lambda: False)
        self.m.join = AsyncMock(return_value=self.vc)
        self.inter = MagicMock(response=MagicMock(defer=AsyncMock()), followup=MagicMock(send=AsyncMock()))
        self.inter.guild.id, self.inter.user.id = 5, 7

    async def ops(self, query, assistant=False):
        """Каким способом ушёл запрос помощнику yt-dlp."""
        self.m.yt = ytworker.Pool()
        self.m.yt.request = AsyncMock(return_value={"entries": []})
        self.m.turns.clear()
        if assistant:
            self.m.dn = MagicMock()
            self.m.recording = lambda *a: None
            self.m.vc = lambda g: None
            self.m.dn.get_channel.return_value.connect = AsyncMock(return_value=self.vc)
            await self.m.enqueue(self.inter.guild, self.inter.user, query)
        else:
            await self.mod.Music.play.callback(self.m, self.inter, query)
        return self.m.yt.request.await_args.args[0]

    async def test_mode(self):
        video = "https://www.youtube.com/watch?v=x&list=PL1"
        for q, play, speech in ((self.SET, "flat", "flat"), ("https://on.soundcloud.com/AbC", "flat", "flat"), (video, "flat", "extract"),
                                ("https://www.youtube.com/playlist?list=PL1", "flat", "flat"), ("кино", "extract", "extract")):
            self.assertEqual(await self.ops(q), play, q)
            self.assertEqual(await self.ops(q, assistant=True), speech, q)

    def test_worker_options(self):
        seen = []

        class Y:
            def __init__(self, opts):
                seen.append(opts)
            __enter__ = lambda s: s
            __exit__ = lambda s, *a: None
            extract_info = lambda s, q, download: {"entries": []}
        with patch.dict(sys.modules, {"yt_dlp": SimpleNamespace(YoutubeDL=Y)}):
            ytworker.handle({"op": "flat", "q": self.SET, "limit": 25})
            ytworker.handle({"op": "flat", "q": "https://youtu.be/x?list=PL1"})
            ytworker.handle({"op": "extract", "q": self.SET})
        self.assertEqual([(o.get("extract_flat"), o.get("playlistend"), o["noplaylist"]) for o in seen],
                         [("in_playlist", 25, True), ("in_playlist", 25, False), (None, None, True)])

    async def test_names(self):
        """SoundCloud в списке не отдаёт названий: до проигрывания — из ссылки, потом — настоящее."""
        self.m.yt = MagicMock(extract=AsyncMock(return_value={"title": "Planet Wild", "entries": [
            {"url": "https://soundcloud.com/some-artist/night-drive_2?in=x"}, {"url": "https://api-v2.soundcloud.com/tracks/123"},
            {"url": "https://soundcloud.com/a/b", "title": "Есть имя"}]}))
        await self.mod.Music.play.callback(self.m, self.inter, self.SET)
        q = list(self.m.player(self.inter.guild).queue)
        self.assertEqual([t.title for t in q], ["night drive 2", "Planet Wild — №2", "Есть имя"])
        self.m.yt = MagicMock(extract=AsyncMock(return_value={"url": "https://cdn.example/1.mp3", "title": "Night Drive (Remix)"}))
        with patch.object(self.mod, "disnake", MagicMock()), patch.object(self.mod, "Overlay", MagicMock(), create=True):
            for t in q:
                await self.m.source(self.inter.guild, t, 0.5)
        self.assertEqual([t.title for t in q], ["Night Drive (Remix)", "Night Drive (Remix)", "Есть имя"])


class NotesInParts(Cycle):
    """Р-18: накопленные новости дела доходят все, частями, от старых к новым; отправленное второй раз не уходит."""

    def setUp(self):
        super().setUp()
        self.db.q("INSERT INTO forum_cases(guild_id, thread_id, title, url, role, defendant) VALUES(5, 7, 'Дело', 'u', 'defendant', 'x')")
        for n in ("dthread", "card_message"):
            setattr(self.fw, n, AsyncMock(return_value=None))
        self.notes = [f"новость {i}: " + "о" * 400 for i in range(9)] + ["РЕШЕНИЕ СУДА: штраф"]

    def test_all_parts_arrive(self):
        for n in self.notes:
            asyncio.run(self.fw.refresh_card(self.g, 1, n))
        ch = MagicMock(send=AsyncMock(side_effect=[None, discord.HTTPException(MagicMock(status=500), "сбой")]))
        self.bot.ch.return_value = ch
        asyncio.run(self.fw.resend_notes(self.g))
        left = self.db.one("SELECT unsent FROM forum_cases")[0]
        self.assertNotIn("новость 0", left)  # первая часть ушла и из очереди убрана
        self.assertTrue(left.startswith("новость "), left[:30])  # режем между новостями, а не посреди слова
        self.assertIn("РЕШЕНИЕ СУДА", left)
        ch.send.side_effect = None
        asyncio.run(self.fw.resend_notes(self.g))
        self.assertIsNone(self.db.one("SELECT unsent FROM forum_cases")[0])
        sent = [x.args[0] for i, x in enumerate(ch.send.await_args_list) if i != 1]  # второй вызов упал
        self.assertTrue(all(len(x) <= 1900 for x in sent))
        whole = "\n".join(sent)
        places = [whole.index(n) for n in self.notes]
        self.assertEqual(places, sorted(places))
        self.assertTrue(all(whole.count(n) == 1 for n in self.notes))

    def test_one_huge_note(self):
        self.bot.ch.return_value = ch = MagicMock(send=AsyncMock())
        asyncio.run(self.fw.refresh_card(self.g, 1, "я" * 4000 + "КОНЕЦ"))
        self.assertEqual("".join(x.args[0] for x in ch.send.await_args_list).count("я"), 4000)
        self.assertIn("КОНЕЦ", ch.send.await_args.args[0])
        self.assertIsNone(self.db.one("SELECT unsent FROM forum_cases")[0])


class Neighbours(unittest.TestCase):
    """Р-19: тесты не создают и не трогают family.db в папке проекта — там лежит настоящая база."""
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def state(self):
        p = os.path.join(self.ROOT, "family.db")
        return os.path.exists(p) and (os.path.getsize(p), os.path.getmtime(p))

    def python(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in ("DB_PATH", "DISCORD_TOKEN")}
        env["PYTHONUTF8"] = "1"
        return subprocess.run([sys.executable, "-W", "ignore", *args], cwd=self.ROOT, env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=60)

    def test_project_base_is_untouched(self):
        was = self.state()
        for args in (("-m", "unittest", "discover", "-s", "tests", "-p", "test_revision3.py"),
                     ("-m", "unittest", "tests.test_context_names", "tests.test_claude")):  # первый базу себе не задаёт
            r = self.python(*args)
            self.assertEqual(r.returncode, 0, r.stderr[-1500:])
            self.assertEqual(self.state(), was, args)

    def test_guard(self):
        """Новый тест, который полезет в базу проекта, упадёт сразу и с понятной причиной — в любом порядке запуска."""
        was = self.state()
        with self.assertRaisesRegex(AssertionError, "настоящую базу"):
            DB(os.path.join(self.ROOT, "family.db"))
        self.assertEqual(self.state(), was)
        r = self.python("-c", "import tests; from core import config; print(config.DB_PATH)")
        self.assertNotEqual(os.path.dirname(r.stdout.strip()), self.ROOT, r.stderr)


class Hosting(unittest.TestCase):
    """Р-20: тариф хостинга помесячный — без настройки считаем 30 дней, заданное владельцем не трогаем."""

    def setUp(self):
        self.db = DB(":memory:")
        self.cog = maintenance.Maintenance.__new__(maintenance.Maintenance)
        self.cog.bot = MagicMock(db=self.db)
        self.cog.home, self.cog.host_dm = MagicMock(), AsyncMock()

    def test_words_and_default(self):
        self.assertNotIn("бесплатн", family.MODULES["service"][1]["hosting"].lower())
        self.assertEqual(self.cog.host_days(), 30)
        self.assertEqual(maintenance.HostDays.days.placeholder, "30")
        self.db.set("host:days", 4)
        self.assertEqual(self.cog.host_days(), 4)

    def test_reminder_comes_after_old_countdown(self):
        """Прежний четырёхдневный отсчёт уже «отнапоминал» — месячный срок всё равно не пройдёт молча."""
        now = int(time.time())
        self.db.set("host:renewed", now - 5 * 86400)
        self.db.set("host:warned", 3)
        asyncio.run(self.cog.host_check())
        self.cog.host_dm.assert_not_awaited()
        self.db.set("host:renewed", now - 30 * 86400 + 20 * 3600)
        for _ in range(3):
            asyncio.run(self.cog.host_check())
        self.assertEqual(self.cog.host_dm.await_count, 1)
