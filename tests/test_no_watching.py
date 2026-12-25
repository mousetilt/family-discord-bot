# -*- coding: utf-8 -*-
"""Записи слежки за онлайном и журнал Telegram стёрты по решению владельца (25.12.2026): таблиц нет, следов в файле — тоже."""
import os
import sqlite3
import tempfile
import unittest

from core.db import DB

MARK = "СЛЕД_СЛЕЖКИ_" + "x" * 40


class NoWatching(unittest.TestCase):
    def test_gone_for_good(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "f.db")
            DB(path).c.close()
            c = sqlite3.connect(path)
            for t in ("presence_log", "watch_targets", "tg_sessions", "tg_state", "tg_gaps"):
                c.execute(f"CREATE TABLE {t}(id INTEGER PRIMARY KEY, what TEXT)")
                c.executemany(f"INSERT INTO {t}(what) VALUES(?)", [(MARK,)] * 200)
            c.executemany("INSERT INTO settings(key, value) VALUES(?,?)", [("presence:alive", "1"), ("watch:sent:5", MARK), ("home_guild", "7")])
            c.execute("INSERT INTO guild_settings(guild_id, key, value) VALUES(7, 'ch:forumwatch', '99')")
            c.commit()
            c.close()
            for _ in range(2):  # второй запуск — как обычно
                db = DB(path)
                tables = {r["name"] for r in db.all("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertFalse(tables & {"presence_log", "watch_targets", "tg_sessions", "tg_state", "tg_gaps"})
                self.assertEqual([r["key"] for r in db.all("SELECT key FROM settings WHERE key LIKE 'watch:%' OR key LIKE 'presence:%'")], [])
                self.assertEqual((db.get("home_guild"), db.gget(7, "ch:forumwatch")), ("7", "99"))  # чужое не тронуто
                self.assertEqual(db.one("PRAGMA integrity_check")[0], "ok")
                db.c.close()
            for f in os.listdir(d):
                with open(os.path.join(d, f), "rb") as h:
                    self.assertNotIn(MARK.encode(), h.read(), f)
