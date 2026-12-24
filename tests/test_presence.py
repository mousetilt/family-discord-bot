# -*- coding: utf-8 -*-
"""Слежка за онлайном (core/presence.py): запись только смен, отчёт по отрезкам, простой бота, личность списков."""
import os
import sqlite3
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import presence as pr  # noqa: E402
from core.db import DB  # noqa: E402

T0 = 1_765_000_000  # какой-то день, МСК


class Presence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = DB(os.path.join(self.tmp, "t.db"), home_gid=1)
        pr.ensure(self.db)

    def test_log_only_changes(self):
        self.assertTrue(pr.log(self.db, 5, "online", "desktop", "", now=T0))
        self.assertFalse(pr.log(self.db, 5, "online", "desktop", "", now=T0 + 10))
        self.assertTrue(pr.log(self.db, 5, "online", "desktop", "Russia Online", now=T0 + 20))
        self.assertEqual(len(self.db.all("SELECT * FROM presence_log")), 2)

    def test_report(self):
        pr.log(self.db, 5, "online", "desktop", "", now=T0)
        pr.log(self.db, 5, "idle", "desktop", "", now=T0 + 3600)
        pr.log(self.db, 5, "offline", now=T0 + 5400)
        pr.log(self.db, 5, "online", "mobile", "Игра", now=T0 + 9000)
        pr.log(self.db, 5, "offline", now=T0 + 9600)
        rep = pr.report(self.db, 5, T0 - 100, T0 + 20000)
        self.assertEqual(rep["online"], 5400 + 600)
        self.assertEqual(rep["sessions"], 2)
        self.assertEqual(rep["longest"], 5400)
        self.assertEqual(rep["games"], {"Игра": 600})
        self.assertEqual(rep["devices"], {"desktop": 5400, "mobile": 600})
        self.assertEqual(rep["last_on"], T0 + 9600)
        self.assertEqual(sum(rep["days"].values()), 6000)
        self.assertEqual(sum(rep["hours"]), 6000)
        text = pr.render("Петя", ("offline", "", ""), rep, 1, now=T0 + 20000)
        self.assertIn("Петя", text)
        self.assertIn("заходов 2", text)

    def test_downtime_not_counted(self):
        pr.log(self.db, 5, "online", now=T0)
        pr.mark_down(self.db, T0 + 600, {5})
        pr.log(self.db, 5, "online", now=T0 + 4200)
        rep = pr.report(self.db, 5, T0, T0 + 4800)
        self.assertEqual(rep["online"], 600 + 600)
        self.assertEqual(rep["unknown"], 3600)
        self.assertEqual(rep["sessions"], 2)

    def test_targets_private_and_cleanup(self):
        pr.add(self.db, 1, 5)
        pr.add(self.db, 2, 6)
        pr.add(self.db, 2, 5)
        self.assertEqual([r["user_id"] for r in pr.targets(self.db, 1)], [5])
        self.assertEqual(pr.watched(self.db), {5, 6})
        pr.log(self.db, 5, "online", now=T0)
        pr.remove(self.db, 1, 5)
        self.assertTrue(self.db.all("SELECT * FROM presence_log WHERE user_id=5"))  # 2-й ещё следит
        pr.remove(self.db, 2, 5)
        self.assertFalse(self.db.all("SELECT * FROM presence_log WHERE user_id=5"))
        pr.set_notify(self.db, 2, 6, True)
        self.assertEqual(pr.notify_whom(self.db, 6), [2])

    def test_state_of(self):
        act = types.SimpleNamespace(type=types.SimpleNamespace(name="playing"), name="Russia Online")
        m = types.SimpleNamespace(status="dnd", desktop_status="offline", mobile_status="dnd", web_status="offline",
                                  activities=[act])
        self.assertEqual(pr.state_of(m), ("dnd", "mobile", "Russia Online"))
        m.status = "invisible"
        self.assertEqual(pr.state_of(m), ("offline", "", "Russia Online"))
        self.assertTrue(pr.came_online("offline", "idle"))
        self.assertFalse(pr.came_online("online", "idle"))

    def test_not_in_family_backups(self):
        from cogs.daily import strip_foreign
        pr.add(self.db, 1, 5)
        pr.log(self.db, 5, "online", now=T0)
        self.db.c.commit()
        conn = sqlite3.connect(os.path.join(self.tmp, "t.db"))
        strip_foreign(conn, 777)
        for t in pr.TABLES:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], 0)
        conn.close()

    def test_event_kinds(self):
        pr.add(self.db, 1, 5)
        pr.set_events(self.db, 1, 5, ["voice", "delete", "мусор"])
        self.assertEqual(pr.notify_whom(self.db, 5, "voice"), [1])
        self.assertEqual(pr.notify_whom(self.db, 5, "online"), [])
        pr.set_notify(self.db, 1, 5, True)
        row = dict(self.db.one("SELECT * FROM watch_targets"))
        self.assertEqual(pr.events_of(row), ["online", "voice", "delete"])
        pr.set_events(self.db, 1, 5, [])
        self.assertEqual(pr.notify_whom(self.db, 5, "voice"), [])

    def test_old_bell_migrates(self):
        db = DB(os.path.join(self.tmp, "old.db"), home_gid=1)
        db.c.executescript("CREATE TABLE watch_targets(watcher_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
                           "added_ts INTEGER NOT NULL, notify INTEGER DEFAULT 0, PRIMARY KEY(watcher_id, user_id));"
                           "INSERT INTO watch_targets VALUES(1, 5, 0, 1);")
        pr.ensure(db)
        pr.ensure(db)  # повторно — без ошибок
        self.assertEqual(pr.notify_whom(db, 5, "online"), [1])

    def test_only_visible_channels(self):
        import asyncio
        from cogs.onlinewatch import OnlineWatch

        class Perm:
            def __init__(self, ok):
                self.view_channel = self.read_message_history = ok

        class Chan:
            def __init__(self, ok):
                self.ok, self.mention, self.name = ok, "#к", "к"

            def permissions_for(self, m):
                return Perm(self.ok)

        from core import tgonline
        tgonline.ensure(self.db)
        guild = types.SimpleNamespace(name="Сервер", get_member=lambda uid: object() if uid == 1 else None)
        other = types.SimpleNamespace(name="Чужой", get_member=lambda uid: None)
        cog = OnlineWatch.__new__(OnlineWatch)
        cog.bot, cog.queue, cog.ids = types.SimpleNamespace(
            db=self.db, home_id=1, get_guild=lambda g: types.SimpleNamespace(owner_id=1)), {}, {5}
        pr.add(self.db, 1, 5)
        pr.set_events(self.db, 1, 5, ["message"])
        author = types.SimpleNamespace(id=5, bot=False, display_name="Петя")

        def msg(g, ch):
            return types.SimpleNamespace(author=author, guild=g, channel=ch, content="привет", attachments=[],
                                         jump_url="https://discord.com/x")
        asyncio.run(cog.on_message(msg(guild, Chan(True))))
        asyncio.run(cog.on_message(msg(guild, Chan(False))))   # скрытый от следящего канал
        asyncio.run(cog.on_message(msg(other, Chan(True))))    # сервер, где следящего нет
        self.assertEqual(len(cog.queue.get(1, [])), 1)
        self.assertIn("привет", cog.queue[1][0])

    def test_peak_hours(self):
        h = [0] * 24
        h[20] = h[21] = h[22] = 3000
        self.assertEqual(pr.peak_hours(h), "20–23")


if __name__ == "__main__":
    unittest.main()
