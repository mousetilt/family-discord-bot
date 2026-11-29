"""Протокол собрания: запись в базу, расшифровка, отчёт по частям, авто-запись на «📋 Собрание»."""
import asyncio
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

from cogs import hub, jarvis
from core import config
from core import minutes as mins
from core.db import DB
from core.family import MODULES


def db():
    d = DB(":memory:")
    d.c.executescript(mins.SCHEMA)
    return d


class FakeAI:
    on = True

    def __init__(self):
        self.calls = []

    async def ask(self, system, prompt, max_tokens=800, smart=False, **kw):
        self.calls.append((system, prompt))
        return f"ответ {len(self.calls)}"


class Store(unittest.TestCase):
    def test_lines_people_transcript(self):
        d = db()
        mid = mins.open_meeting(d, 1, 50, 7, True, [7, 8])
        t = 1_800_000_000
        mins.add_line(d, mid, 1, 7, "Начинаем собрание.", t)
        mins.add_line(d, mid, 1, 7, "Первый вопрос — казна.", t + 5)
        mins.add_line(d, mid, 1, 8, "Я за.", t + 10)
        mins.add_people(d, mid, [9, 7])
        row = d.one("SELECT * FROM meetings WHERE id=?", mid)
        self.assertEqual(mins.people(row), [7, 8, 9])
        raw = mins.transcript(mins.lines(d, mid), {7: "Глава", 8: "Петя"}.get)
        self.assertEqual(raw.count("\n"), 1)  # две фразы Главы подряд склеены
        self.assertIn("Глава: Начинаем собрание. Первый вопрос — казна.", raw)
        self.assertIn("Петя: Я за.", raw)
        self.assertIn("Были в войсе:", mins.header(row, lambda u: str(u), t + 3600))

    def test_cleanup_keeps_open_and_fresh(self):
        d = db()
        old = mins.open_meeting(d, 1, 50, 7, False)
        d.q("UPDATE meetings SET started_at=?, status='done' WHERE id=?", int(time.time()) - 100 * 86400, old)
        mins.add_line(d, old, 1, 7, "x")
        fresh = mins.open_meeting(d, 1, 50, 7, False)
        mins.cleanup(d)
        self.assertIsNone(d.one("SELECT 1 FROM meetings WHERE id=?", old))
        self.assertFalse(d.all("SELECT 1 FROM meeting_lines WHERE meeting_id=?", old))
        self.assertTrue(d.one("SELECT 1 FROM meetings WHERE id=?", fresh))

    def test_lines_have_guild_for_foreign_backup(self):
        d = db()
        cols = {r[1] for r in d.c.execute("PRAGMA table_info(meeting_lines)")}
        self.assertIn("guild_id", cols)


class Report(unittest.TestCase):
    def test_chunks(self):
        text = "\n".join(f"строка {i} " + "x" * 50 for i in range(100))
        parts = mins.chunks(text, 500)
        self.assertTrue(all(len(p) <= 500 for p in parts))
        self.assertEqual("\n".join(parts), text)
        self.assertEqual(mins.chunks("y" * 1200, 500), ["y" * 500, "y" * 500, "y" * 200])

    def test_short_one_call_long_by_parts(self):
        ai = FakeAI()
        self.assertEqual(asyncio.run(mins.report(ai, "Ульяновы", "[20:00] Глава: привет", budget=1000)), "ответ 1")
        ai = FakeAI()
        raw = "\n".join(f"[20:{i:02d}] Глава: " + "слово " * 40 for i in range(60))
        asyncio.run(mins.report(ai, "Ульяновы", raw, budget=2000, max_parts=10))
        self.assertGreater(len(ai.calls), 2)
        self.assertIn("конспекты", ai.calls[-1][0])  # итог — из конспектов, а не из хвоста расшифровки
        self.assertLessEqual(len(ai.calls), 11)

    def test_no_ai(self):
        self.assertIsNone(asyncio.run(mins.report(NS(on=False), "x", "текст")))


class Wiring(unittest.TestCase):
    def test_module_and_panel(self):
        self.assertIn("minutes", MODULES["voice"][1])
        self.assertIn("meet_rec", hub.LEAD_SECTIONS["meeting"][3])
        self.assertEqual(hub.ACTIONS["meet_rec"][2], "собрание запись")

    def test_queue_keeps_all_phrases_in_minutes(self):
        li = jarvis.Listener.__new__(jarvis.Listener)
        li.todo, li.wake, li.skipped = [], asyncio.Event(), 0
        li.minutes, li.owner, li.capture = [], 1, None
        li.priority = lambda uid: 2
        for i in range(30):
            li.enqueue(5, b"\0" * 10)
        self.assertEqual(len(li.todo), 30)
        self.assertEqual(li.skipped, 0)
        li.minutes = None
        li.enqueue(5, b"\0")
        self.assertEqual(len(li.todo), 1)  # без протокола у рядовых — только последняя фраза


class AutoStart(unittest.TestCase):
    def make(self, members):
        bot = MagicMock()
        bot.db = db()
        guild = MagicMock()
        guild.id = 1
        ch = MagicMock()
        ch.id = 50
        ch.members = members
        ch.send = AsyncMock()
        bot.ch.side_effect = lambda g, k: ch if k == "meeting" else None
        bot.is_family.return_value = True
        bot.feature.return_value = True
        bot.has.side_effect = lambda m, keys: getattr(m, "lead", False) and keys == config.LEAD
        cog = jarvis.Jarvis.__new__(jarvis.Jarvis)
        cog.bot, cog.listeners, cog.asking = bot, {}, set()
        cog.meet_fail, cog.meet_paused = {}, set()
        cog.minutes_start = AsyncMock(return_value="ok")
        return cog, guild, ch

    def person(self, lead=False):
        return NS(bot=False, lead=lead, id=id(object()))

    def test_starts_with_council_and_one_more(self):
        cog, g, ch = self.make([self.person(True), self.person()])
        asyncio.run(cog._meeting_check(g))
        cog.minutes_start.assert_awaited_once()
        self.assertTrue(cog.minutes_start.call_args.kwargs["auto"])

    def test_no_start_without_council_or_alone(self):
        for members in ([self.person(), self.person()], [self.person(True)]):
            cog, g, ch = self.make(members)
            asyncio.run(cog._meeting_check(g))
            cog.minutes_start.assert_not_awaited()

    def test_paused_until_everyone_leaves(self):
        cog, g, ch = self.make([self.person(True), self.person()])
        cog.meet_paused.add(1)
        asyncio.run(cog._meeting_check(g))
        cog.minutes_start.assert_not_awaited()
        ch.members = [self.person(True)]
        asyncio.run(cog._meeting_check(g))
        self.assertNotIn(1, cog.meet_paused)

    def test_module_off(self):
        cog, g, ch = self.make([self.person(True), self.person()])
        cog.bot.feature.return_value = False
        asyncio.run(cog._meeting_check(g))
        cog.minutes_start.assert_not_awaited()


class NoSilentLoss(unittest.TestCase):
    """Отчёт не пропадает: бот не уходит из идущего протокола, пустая запись — всё равно сообщение с причиной."""

    def cog(self):
        bot = MagicMock()
        bot.db = db()
        cog = jarvis.Jarvis.__new__(jarvis.Jarvis)
        cog.bot, cog.listeners, cog.asking = bot, {}, set()
        cog.whisper_fail_since, cog.whisper_fail_reason = None, ""
        cog.whisper_key = lambda g: "k"
        return cog

    def test_start_refuses_while_recording(self):
        cog = self.cog()
        g = MagicMock()
        g.id = 1
        cog.listeners[1] = NS(minutes=[], channel_id=50)
        old = jarvis.READY
        jarvis.READY = True
        try:
            music = MagicMock()
            music.dn.is_ready.return_value = True
            cog.bot.get_cog.return_value = music
            m = MagicMock()
            res = asyncio.run(cog.start(g, m))
        finally:
            jarvis.READY = old
        self.assertIn("протокол собрания", res)

    def test_empty_meeting_still_reported(self):
        cog = self.cog()
        g = MagicMock()
        g.id = 1
        owner = MagicMock()
        owner.bot, owner.id = False, 9
        owner.send = AsyncMock()
        g.owner = owner
        g.get_member.return_value = None
        g.get_channel.return_value = None
        cog.bot.ch.return_value = None
        cog.bot.role.return_value = None
        mid = mins.open_meeting(cog.bot.db, 1, 50, 9, True)
        res = asyncio.run(cog.finish(g, mid, "тест", diag="звук из войса не приходил вообще"))
        self.assertIn("ЛС (1)", res)
        owner.send.assert_awaited()
        body = cog.bot.embed.call_args.args[1]
        self.assertIn("звук из войса не приходил", body)
        self.assertEqual(cog.bot.db.one("SELECT status FROM meetings WHERE id=?", mid)["status"], "done")

    def test_stuck_meeting_closed_by_report_command(self):
        cog = self.cog()
        g = MagicMock()
        g.id = 1
        cog.finish = AsyncMock(return_value="📝 ок")
        mid = mins.open_meeting(cog.bot.db, 1, 50, 9, True)
        res = asyncio.run(cog.last_report(g, MagicMock(display_name="Глава")))
        self.assertEqual(res, "📝 ок")
        self.assertEqual(cog.finish.call_args.args[1], mid)


if __name__ == "__main__":
    unittest.main()
