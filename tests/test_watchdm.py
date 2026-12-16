# -*- coding: utf-8 -*-
"""Вся статистика слежки в ЛС (core/watchdm.py): длина сообщений, когда слать, «вышел из сети»."""
import asyncio
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import presence as pr, tgonline as tg, watchdm  # noqa: E402
from core.db import DB  # noqa: E402

NOW = 1_797_458_000


class WatchDM(unittest.TestCase):
    def setUp(self):
        self.db = DB(os.path.join(tempfile.mkdtemp(), "t.db"), home_gid=1)
        tg.ensure(self.db)
        pr.add(self.db, 1, 5, now=NOW - 9 * 86400)

    def fill(self, now=NOW):
        for i in range(200):
            pr.log(self.db, 5, "online" if i % 2 else "offline", "mobile" if i % 2 else "", "Игра" if i % 2 else "",
                   now=now - 200 * 900 + i * 900)
        err, _ = tg.push(self.db, 1, {"beat": now - 5, "tz": 120, "gaps": [], "sessions": [
            [now - 90000 + i * 1500, now - 90000 + i * 1500 + 300, ""] for i in range(59)]}, now=now)
        self.assertIsNone(err)

    def test_texts_fit_and_full(self):
        self.fill()
        out = watchdm.texts(self.db, 1, [("Петя", 5, ("offline", "", ""), lambda a, b: (3600, 7))], now=NOW)
        self.assertTrue(all(0 < len(t) <= 2000 for t in out), [len(t) for t in out])
        text = "\n".join(out)
        for x in ("Telegram", "За 90 дней", "сообщений 7", "По периодам".lower(), "телефон", "Игра", "каждый заход",
                  "5 мин 00 с"):
            self.assertIn(x, text)
        self.assertTrue(all(t.count("```") % 2 == 0 for t in out))

    def test_visits_and_file(self):
        self.fill()
        tg.push(self.db, 1, {"sessions": [[NOW - 60, None, ""]]}, now=NOW)
        log = watchdm.full_log(self.db, 1, [("Петя", 5)], now=NOW)
        for x in ("TELEGRAM", "DISCORD: Петя", "ещё в сети", "Смены статуса"):
            self.assertIn(x, log)
        self.assertEqual(log.split("DISCORD")[0].count("→ ") - 1, 60)  # каждый заход отдельно + строка-пояснение
        self.assertEqual([tg.hms(x) for x in (5, 155, 3755)], ["5 с", "2 мин 35 с", "1 ч 02 мин 35 с"])

    def test_empty(self):
        out = watchdm.texts(self.db, 1, [("Петя", 5, ("offline", "", ""), lambda a, b: (0, 0))], now=NOW)
        self.assertEqual(len(out), 1)
        self.assertIn("Данных пока нет", out[0])

    def test_due(self):
        day = tg.day_start(NOW)
        self.assertEqual(watchdm.due(None, pr.MSK, day + 60), pr.day_of(day - 60))  # ночью первый раз — и утром снова
        self.assertIsNone(watchdm.due(pr.day_of(day - 60), pr.MSK, day + 8 * 3600))
        self.assertEqual(watchdm.due(pr.day_of(day - 60), pr.MSK, day + 9 * 3600), pr.day_of(day))
        self.assertIsNone(watchdm.due(pr.day_of(day), pr.MSK, day + 20 * 3600))

    def test_run_start_and_just_left(self):
        pr.log(self.db, 5, "offline", now=NOW - 5000)
        pr.log(self.db, 5, "online", now=NOW - 4000)
        pr.log(self.db, 5, "idle", now=NOW - 3000)
        pr.log(self.db, 5, "offline", now=NOW - 10)
        self.assertEqual(pr.run_start(self.db, 5, NOW), NOW - 4000)
        tg.push(self.db, 1, {"sessions": [[NOW - 9000, NOW - 8000, ""], [NOW - 600, NOW - 20, ""]]}, now=NOW)
        self.assertEqual(tg.just_left(self.db, 1, 0, now=NOW), [(NOW - 600, NOW - 20)])
        self.assertEqual(tg.just_left(self.db, 1, NOW - 600, now=NOW), [])

    def cog(self):
        from cogs.onlinewatch import OnlineWatch
        cog = OnlineWatch.__new__(OnlineWatch)
        cog.queue, cog.ids = {}, {5}
        cog.bot = types.SimpleNamespace(db=self.db, home_id=1, guilds=[], home_guilds=[],
                                        get_guild=lambda g: types.SimpleNamespace(owner_id=1),
                                        get_user=lambda u: types.SimpleNamespace(id=u))
        return cog

    def test_offline_event(self):
        pr.set_events(self.db, 1, 5, ["offline"])
        pr.log(self.db, 5, "online", now=int(time.time()) - 600)
        m = types.SimpleNamespace(id=5, status="offline", activities=(), display_name="Петя")
        cog = self.cog()
        asyncio.run(cog.on_presence_update(None, m))
        self.assertRegex(cog.queue[1][0], r"зашёл \d\d:\d\d:\d\d, вышел \d\d:\d\d:\d\d, был \*\*10 мин 0\d с")

    def test_daily_only_owner_and_once(self):
        self.fill(time.time())
        cog = self.cog()
        with patch("cogs.onlinewatch.safe_dm", AsyncMock(return_value=True)) as dm:
            self.assertFalse(asyncio.run(cog.send_full(2)))
            with patch.dict(os.environ, {"SHVEICAR_PC": ""}):
                asyncio.run(cog.daily.coro(cog))
                self.assertEqual(dm.await_count, 0)
            with patch.dict(os.environ, {"SHVEICAR_PC": "1"}):
                asyncio.run(cog.daily.coro(cog))
                n = dm.await_count
                self.assertGreater(n, 2)
                self.assertIn("view", dm.await_args.kwargs)
                self.assertIn("file", dm.await_args.kwargs)
                self.db.set("watch:sent:1", "9999-01-01")
                asyncio.run(cog.daily.coro(cog))
                self.assertEqual(dm.await_count, n)


if __name__ == "__main__":
    unittest.main()
