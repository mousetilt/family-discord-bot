"""Альянс убран из бота: старая база при старте теряет его таблицы и настройки, ког не грузится."""
import os
import sqlite3
import tempfile
import unittest

from core import config
from core.db import DB


class NoAlliance(unittest.TestCase):
    def test_old_db_cleaned(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            DB(path).c.close()
            c = sqlite3.connect(path)
            c.execute("CREATE TABLE alliance_families(guild_id INTEGER PRIMARY KEY, family TEXT)")
            c.execute("CREATE TABLE alliance_bl(id INTEGER PRIMARY KEY, nick TEXT)")
            c.execute("INSERT INTO settings(key, value) VALUES('alliance_charter', 'устав')")
            c.execute("INSERT INTO settings(key, value) VALUES('hub:invite', 'x')")
            c.execute("INSERT INTO settings(key, value) VALUES('whisper:day', '1')")
            c.commit()
            c.close()
            db = DB(path)
            tables = {r[0] for r in db.c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertFalse({t for t in tables if t.startswith("alliance_")})
            keys = {r[0] for r in db.c.execute("SELECT key FROM settings")}
            self.assertNotIn("alliance_charter", keys)
            self.assertNotIn("hub:invite", keys)
            self.assertIn("whisper:day", keys)
            db.c.close()
        finally:
            for p in (path, path + "-wal", path + "-shm"):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def test_cog_gone(self):
        self.assertNotIn("cogs.alliance", config.EXTENSIONS)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(__file__), "..", "cogs", "alliance.py")))


if __name__ == "__main__":
    unittest.main()
