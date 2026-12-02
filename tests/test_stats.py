"""Подробная статистика сайта: сессии войса, сообщения по дням, «с кем был», периоды."""
import time
import unittest

from core import stats
from core.db import DB

H = 3600


class Stats(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        stats.ensure(self.db)
        self.now = int(time.time())
        t = self.now - 2 * 86400
        stats.add_voice(self.db, 5, 1, 100, t, t + 2 * H)          # 1 и 2 вместе час в канале 100
        stats.add_voice(self.db, 5, 2, 100, t + H, t + 3 * H)
        stats.add_voice(self.db, 5, 3, 200, t, t + 5 * H)          # 3 — в другом канале
        stats.add_voice(self.db, 5, 1, 100, t, t + 2)              # перескок — не пишется
        stats.add_voice(self.db, 6, 1, 100, t, t + 9 * H)          # чужая семья
        for _ in range(3):
            stats.add_msg(self.db, 5, 1, 50, t)
        stats.add_msg(self.db, 5, 1, 51, t)

    def test_totals(self):
        frm, to, _ = stats.period("week", now=self.now)
        tot = stats.totals(self.db, 5, frm, to)
        self.assertEqual(tot[1]["voice"], 2 * H)
        self.assertEqual(tot[1]["msgs"], 4)
        self.assertEqual(tot[3]["voice"], 5 * H)
        self.assertNotIn(6, tot)

    def test_together(self):
        frm, to, _ = stats.period("week", now=self.now)
        self.assertEqual(stats.together(self.db, 5, 1, frm, to), [(2, H)])
        self.assertEqual(stats.together(self.db, 5, 3, frm, to), [])

    def test_clip_to_period(self):
        tot = stats.totals(self.db, 5, self.now - 2 * 86400 + H, self.now)
        self.assertEqual(tot[1]["voice"], H)  # половина сессии — до начала периода

    def test_channels_and_daily(self):
        frm, to, _ = stats.period("month", now=self.now)
        ch = stats.by_channel(self.db, 5, 1, frm, to)
        self.assertEqual(ch[100]["voice"], 2 * H)
        self.assertEqual((ch[50]["msgs"], ch[51]["msgs"]), (3, 1))
        days = stats.daily(self.db, 5, 1, frm, to)
        self.assertEqual(sum(v for _, v, _ in days), 2 * H)
        self.assertEqual(sum(n for _, _, n in days), 4)

    def test_periods(self):
        a, b, label = stats.period("custom", "2026-11-01", "2026-11-30", now=self.now)
        self.assertEqual(label, "01.11.2026 — 30.11.2026")
        self.assertEqual(b - a, 30 * 86400)
        self.assertEqual(stats.period("custom", "плохо", "", now=self.now)[2], "7 дней")
        self.assertEqual(stats.period("all", now=self.now)[0], 0)
        self.assertEqual(stats.hours(5400), "1 ч 30 мин")

    def test_heatmap(self):
        import datetime as dt
        t = int(dt.datetime(2026, 11, 30, 21, 30, tzinfo=stats.MSK).timestamp())  # понедельник 21:30 МСК
        stats.add_voice(self.db, 7, 1, 1, t, t + H)  # 21:30–22:30
        grid = stats.heatmap(self.db, 7, t - 86400, t + 86400)
        self.assertEqual((grid[0][21], grid[0][22]), (1800, 1800))
        self.assertEqual(sum(map(sum, grid)), H)

    def test_prune(self):
        stats.add_voice(self.db, 5, 9, 1, 1000, 5000)
        stats.prune(self.db)
        self.assertIsNone(self.db.one("SELECT * FROM voice_sess WHERE user_id=9"))


if __name__ == "__main__":
    unittest.main()
