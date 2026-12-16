# -*- coding: utf-8 -*-
"""Временный запуск на ПК: без настоящей базы не стартуем, свежую копию берём из «Загрузок»."""
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from tools import run_pc


class RunPc(unittest.TestCase):
    def copy(self, folder, day, rows=20):
        p = os.path.join(folder, "x.db")
        c = sqlite3.connect(p)
        c.execute("CREATE TABLE settings(key, value)")
        c.execute("CREATE TABLE guild_settings(guild_id, key, value)")
        c.execute("INSERT INTO settings VALUES('home_guild','1')")
        c.executemany("INSERT INTO guild_settings VALUES(1,?,1)", [(i,) for i in range(rows)])
        c.commit()
        c.close()
        with zipfile.ZipFile(os.path.join(folder, f"family-{day}.zip"), "w") as z:
            z.write(p, "family.db")
        os.remove(p)

    def test_take_db(self):
        with tempfile.TemporaryDirectory() as d, patch.object(run_pc, "DB", os.path.join(d, "family.db")):
            self.assertIn("нет базы", run_pc.take_db(d))
            self.copy(d, "2020-01-01")
            self.assertIn("старая", run_pc.take_db(d))
            self.copy(d, dt.date.today().isoformat(), rows=0)
            self.assertIn("нет данных", run_pc.take_db(d))
            self.copy(d, dt.date.today().isoformat())
            self.assertIsNone(run_pc.take_db(d))
            self.assertTrue(run_pc.good_db(run_pc.DB))

    def test_token(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"DISCORD_TOKEN": ""}):
            p = os.path.join(d, ".env")
            self.assertFalse(run_pc.has_token(p))
            open(p, "w").write("DISCORD_TOKEN=\n")
            self.assertFalse(run_pc.has_token(p))
            open(p, "w").write("DISCORD_TOKEN=" + "x" * 70)
            self.assertTrue(run_pc.has_token(p))


if __name__ == "__main__":
    unittest.main()
