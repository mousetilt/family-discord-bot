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

    def test_peak_hours(self):
        h = [0] * 24
        h[20] = h[21] = h[22] = 3000
        self.assertEqual(pr.peak_hours(h), "20–23")


if __name__ == "__main__":
    unittest.main()
