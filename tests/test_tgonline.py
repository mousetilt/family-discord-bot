# -*- coding: utf-8 -*-
"""Журнал онлайна Telegram: приём с ПК, подсчёты, доступ."""
import asyncio
import datetime as dt
import os
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from core import presence as pr, tgonline as tg, webapi
from core.db import DB
from tests.test_web import LEAD, OWNER, make_bot, w

NOW = dt.datetime(2026, 12, 16, 12, 0, tzinfo=pr.MSK).timestamp()


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.db = DB(self.path)
        tg.ensure(self.db)
        pr.ensure(self.db)

    def tearDown(self):
        self.db.c.close()
        self.tmp.cleanup()

    def push(self, sessions=(), gaps=(), beat=NOW, now=NOW):
        return tg.push(self.db, 1, {"sessions": [list(s) for s in sessions], "gaps": [list(g) for g in gaps],
                                    "beat": beat}, now)

    def test_resend_and_close(self):
        a = NOW - 100
        self.assertEqual(self.push([(a, None)]), (None, True))
        self.assertEqual(self.push([(a, None)]), (None, False))  # повтор — не новый заход
        self.assertEqual(tg.have(self.db, 1)["sessions"], 0)     # открытую пришлют ещё раз
        rep = tg.report(self.db, 1, 1, NOW)
        self.assertTrue(rep["live"])
        self.assertEqual(int(rep["total"]), 100)
        self.push([(a, NOW - 40, "")])
        rep = tg.report(self.db, 1, 1, NOW)
        self.assertEqual((rep["count"], int(rep["total"]), rep["live"]), (1, 60, None))
        self.assertEqual(tg.have(self.db, 1)["sessions"], a)
        self.push([(a, None)])  # запоздалый старый запрос не открывает сессию снова
        self.assertFalse(tg.report(self.db, 1, 1, NOW)["live"])

    def test_midnight_and_gaps(self):
        mid = tg.day_start(NOW)
        self.push([(mid - 600, mid + 300, "")], [(mid + 3600, mid + 7200)])
        rep = tg.report(self.db, 1, 7, NOW)
        self.assertEqual(int(rep["days"]["2026-12-15"]["sec"]), 600)
        self.assertEqual(int(rep["days"]["2026-12-16"]["sec"]), 300)
        self.assertEqual(rep["count"], 1)
        self.assertEqual(int(rep["gap"]), 3600)
        self.assertEqual(int(rep["avg"]), 450)  # журналу два дня, а не семь
        one = tg.report(self.db, 1, 1, NOW)
        self.assertEqual(int(one["total"]), 300)

    def test_program_lost(self):
        self.push([(NOW - 7200, None)], beat=NOW - 3600)
        rep = tg.report(self.db, 1, 1, NOW)
        self.assertFalse(rep["alive"] or rep["live"])
        self.assertEqual(int(rep["total"]), 3600 + tg.BEAT_PAD)  # не «в сети» до бесконечности
        self.assertIn("не на связи", tg.now_line(self.db, 1, rep, NOW)[0])
        self.assertIn("не работала", tg.render(self.db, 1, 1, now=NOW))

    def test_groups_and_zone(self):
        tg.push(self.db, 1, {"tz": 120, "beat": NOW}, NOW)
        z = tg.zone(self.db, 1)
        self.assertEqual((tg.zone_name(z), tg.hm(NOW, z)), ("UTC+2", "11:00"))
        a = tg.day_start(NOW) + 1800  # 00:30 МСК = 23:30 вчера у владельца
        self.push([(a, a + 60, ""), (a + 300, a + 420, ""), (a + 5000, a + 5010, "")])
        rep = tg.report(self.db, 1, 2, NOW)
        self.assertEqual([d["n"] for d in rep["days"].values()], [2, 1])
        gs = tg.groups(rep["sessions"])
        self.assertEqual([(len(g["items"]), int(g["sec"])) for g in gs], [(2, 180), (1, 10)])
        self.assertEqual(tg.group_line(gs[0], z), ("23:30 – 23:37", "в сети 3 мин 00 с · 2 захода"))
        for bad in (True, "120", 99999, 1.5):
            tg.push(self.db, 1, {"tz": bad}, NOW)
        self.assertEqual(tg.state(self.db, 1)["tz"], 120)
        self.assertEqual([tg.times(n) for n in (1, 3, 11, 22, 25)],
                         ["1 заход", "3 захода", "11 заходов", "22 захода", "25 заходов"])

    def test_discord_together(self):
        self.push([(NOW - 3600, NOW - 3000, "")])
        pr.add(self.db, 1, 50)
        pr.log(self.db, 50, "online", "desktop", "", now=int(NOW - 3300))
        pr.log(self.db, 50, "idle", "desktop", "Игра", now=int(NOW - 3000))
        pr.log(self.db, 50, "offline", now=int(NOW - 2700))
        rep = tg.report(self.db, 1, 1, NOW)
        d = rep["days"]["2026-12-16"]
        self.assertEqual((rep["ids"], int(d["sec"]), int(d["dsec"]), int(d["all"]), d["dn"]), ([50], 600, 600, 900, 1))
        self.assertEqual(int(sum(rep["hours"])), 900)
        self.assertEqual(rep["dsessions"][0][3], "ПК, 🎮 Игра")
        self.assertIn("не в сети", tg.discord_now(self.db, rep, NOW)[0])
        t = tg.render(self.db, 1, 7, now=NOW)
        self.assertIn("🎧 `", t)
        self.assertIn("TG 10 мин · DS 10 мин", t)
        pr.add(self.db, 1, 60)  # ещё один в слежке — сам собой в «мои» не попадает
        self.assertEqual(tg.discord_ids(self.db, 1), [50])
        pr.log(self.db, 60, "online", now=int(NOW - 3100))
        tg.set_discord(self.db, 1, [50, 60, 999])  # не из списка — нельзя
        rep = tg.report(self.db, 1, 1, NOW)
        self.assertEqual((rep["ids"], int(rep["all"])), ([50, 60], 3600))
        self.assertTrue(rep["dsessions"][-1][2])
        pr.mark_down(self.db, int(NOW - 600), [60])
        self.assertEqual(tg.discord_gaps(self.db, [60], NOW - 7200, NOW), [(NOW - 600, NOW)])
        tg.set_discord(self.db, 1, [])
        self.assertEqual(tg.discord_ids(self.db, 1), [])  # снял все — не подставляем

    def test_past_day_not_live(self):
        """Открытая сессия видна «сейчас» только в сегодняшнем дне."""
        mid = tg.day_start(NOW)
        self.push([(mid - 600, None)])
        self.assertFalse(tg.sessions(self.db, 1, mid - 86400, mid, NOW)[0][2])
        self.assertTrue(tg.sessions(self.db, 1, mid, NOW, NOW)[0][2])

    def test_bad_input(self):
        for s in ([["x", 1]], [[NOW, NOW - 5]], [[True, None]], [[float("nan"), None]], "abc", [[NOW + 9999, None]], [5]):
            err, _ = tg.push(self.db, 1, {"sessions": s}, NOW)
            self.assertTrue(err, s)
        self.assertFalse(self.db.all("SELECT * FROM tg_sessions"))

    def test_render_limits(self):
        self.push([(NOW - 86400 * d - 500, NOW - 86400 * d - 100, "") for d in range(90)])
        for d in (1, 7, 90):
            self.assertLessEqual(len(tg.render(self.db, 1, d, "https://x.y", NOW)), 1900)
        self.assertIn("Данных ещё нет", tg.render(self.db, 2, 7, now=NOW))

    def test_not_in_family_backups(self):
        from cogs.daily import strip_foreign
        self.push([(NOW - 50, NOW, "")], [(NOW - 90, NOW - 60)])
        self.db.c.commit()
        conn = sqlite3.connect(self.path)
        strip_foreign(conn, 777)
        for t in tg.TABLES:
            self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0], 0)
        conn.close()


class Site(unittest.TestCase):
    def test_owner_only_flow(self):
        async def go():
            bot, _ = make_bot()
            cog = w.Web(bot)
            cog.owner_ids = lambda: {LEAD}
            bot.db.set(webapi.HASH, webapi.token_hash("shv_test"))
            bot.db.set(webapi.USER, LEAD)
            h = {"Authorization": "Bearer shv_test"}
            now = time.time()
            async with TestClient(TestServer(cog.make_app())) as c:
                r = await c.post("/api/v1/tg", json={"beat": now}, headers={"Authorization": "Bearer shv_no"})
                self.assertEqual(r.status, 401)
                r = await c.post("/api/v1/tg", json={"beat": now, "sessions": [[now - 90000, now - 86000, "<b>обрыв</b>"],
                                                                              [now - 60, None, ""]]}, headers=h)
                self.assertAlmostEqual((await r.json())["have"]["sessions"], now - 90000, places=3)
                self.assertEqual((await c.post("/api/v1/tg", json={"sessions": [["x"]]}, headers=h)).status, 400)
                r = await c.get("/admin/tg", allow_redirects=False)
                self.assertNotEqual(r.status, 200)  # без входа
                for uid, ok in ((OWNER, False), (LEAD, True)):
                    sess = {"k": "s", "u": uid, "n": "Я", "e": int(now) + 600}
                    c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                    r = await c.get("/admin/tg?d=7", allow_redirects=False)
                    self.assertEqual(r.status, 200 if ok else 302)
                t = await r.text()
                self.assertIn("🟢 Сейчас в сети", t)
                self.assertIn("Вчера", t)
                t = await (await c.get("/admin/tg", params={"day": tg.day_of(now - 90000)})).text()
                self.assertIn("&lt;b&gt;обрыв", t)
                for d in ("7", "30", "90", "мусор"):
                    self.assertEqual((await c.get("/admin/tg", params={"d": d, "day": "2020-01-01"})).status, 200)
                pr.ensure(bot.db)
                pr.add(bot.db, LEAD, 77)
                pr.log(bot.db, 77, "online", "mobile", "<i>", now=int(now - 50))
                bot.get_cog.side_effect = lambda n: None
                t = await (await c.get("/admin/tg")).text()
                self.assertIn("Discord</span>", t)
                self.assertIn('value="77" checked', t)
                self.assertNotIn("<i>)", t)
                await c.post("/admin/tg", data={"csrf": w.csrf_of(sess), "act": "discord"})
                self.assertEqual(tg.discord_ids(bot.db, LEAD), [])
                await c.post("/admin/tg", data={"csrf": "плохой", "notify": "1"})
                self.assertFalse(tg.state(bot.db, LEAD)["notify"])
                await c.post("/admin/tg", data={"csrf": w.csrf_of(sess), "notify": "1"})
                self.assertTrue(tg.state(bot.db, LEAD)["notify"])
                bot.spawn.reset_mock()
                await c.post("/api/v1/tg", json={"sessions": [[now - 5, None, ""]]}, headers=h)
                self.assertEqual(bot.spawn.call_count, 1)
                bot.spawn.call_args.args[0].close()
        with patch.object(webapi, "FAIL_PAUSE", 0):
            asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
