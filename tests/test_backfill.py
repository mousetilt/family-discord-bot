"""Восстановление истории: войс из журнала действий → запись войса и статистика (без двойного счёта)."""
import time
import unittest

from core import backfill as bf
from core import stats, voicelog as vl
from core.db import DB

J = """CREATE TABLE IF NOT EXISTS member_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER, actor_id INTEGER,
    kind TEXT NOT NULL, text TEXT, ts INTEGER NOT NULL);"""


class Backfill(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.db.c.executescript(J)
        self.t0 = int(time.time()) - 5 * 3600

    def put(self, dt, uid, kind, text, gid=5):
        self.db.q("INSERT INTO member_log(guild_id, user_id, kind, text, ts) VALUES(?,?,?,?,?)",
                  gid, uid, kind, text, self.t0 + dt)

    def test_journal_to_record(self):
        self.put(0, 1, "voice", "📥 <@1> 'Даша' зашёл в <#100> (микро выкл)")
        self.put(10, 2, "voice", "📥 <@2> 'Саша' зашёл в <#100>")
        self.put(60, 1, "mic", "🎙 <@1> 'Даша' включил микрофон в <#100>")
        self.put(120, 2, "mic", "🔇 <@2> 'Саша' выключил звук в <#100>")
        self.put(130, 2, "mic", "🖥 <@2> 'Саша' начал стрим в <#100>")
        self.put(600, 1, "voice", "🔀 <@1> 'Даша' <#100> → <#200>, пробыл 10 мин")
        self.put(3000, 2, "mic", "🛑 <@2> 'Саша': серверный мут микрофона — <@9> 'Глава'")
        self.put(3600, 2, "voice", "📤 <@2> 'Саша' отключён от <#100>, пробыл 1 ч — <@9> 'Глава'")
        self.put(4000, 1, "voice", "📤 <@1> 'Даша' вышел из <#200>, пробыл 1 ч")
        self.put(4100, 3, "voice", "📥 <@3> 'Ваня' зашёл в <#300>")  # не вышел до начала записи
        self.put(50, 7, "members", "✏️ <@7>: ник")  # другие записи журнала не трогаем
        self.put(20, 1, "voice", "📥 <@1> зашёл в <#999>", gid=6)  # чужая семья
        vl.ensure(self.db)
        cutoff = self.t0 + 4200
        self.db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, flags, ts) VALUES(5,0,NULL,'snap',0,?)",
                  cutoff)
        n, s = bf.voice_from_journal(self.db, 5)
        self.assertTrue(n >= 10)
        kinds = [r["kind"] for r in self.db.all(
            "SELECT kind FROM voice_ev WHERE guild_id=5 AND kind NOT IN ('snap','here') ORDER BY ts, id")]
        self.assertEqual(kinds[:4], ["join", "join", "unmute", "deaf"])
        self.assertIn("smute", kinds)
        # момент: Даша в 200 с открытым микро, Саша в 100 в наушниках-выкл, со стримом и серверным мутом
        st = vl.state_at(self.db, 5, self.t0 + 3100)
        self.assertEqual(st[1], [200, 0])
        self.assertEqual(st[2][0], 100)
        self.assertTrue(st[2][1] & vl.DEAF and st[2][1] & vl.STREAM and st[2][1] & vl.SMUTE)
        self.assertNotIn(1, vl.state_at(self.db, 5, self.t0 + 4050))
        # сессии: Даша 100 (600 c) + 200 (3400 c), Саша 3590 c, Ваня — до начала записи (100 c)
        tot = stats.totals(self.db, 5, self.t0 - 10, cutoff + 10)
        self.assertEqual(tot[1]["voice"], 4000)
        self.assertEqual(tot[2]["voice"], 3590)
        self.assertEqual(tot[3]["voice"], 100)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM voice_ev WHERE guild_id=6")["n"], 0)
        # снимки раз в 30 минут есть, повторный запуск ничего не добавляет
        self.assertTrue(self.db.one("SELECT COUNT(*) n FROM voice_ev WHERE guild_id=5 AND kind='snap'")["n"] >= 2)
        before = self.db.one("SELECT COUNT(*) n FROM voice_ev")["n"]
        self.assertEqual(bf.voice_from_journal(self.db, 5), (0, 0))
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM voice_ev")["n"], before)

    def test_only_before_recording(self):
        vl.ensure(self.db)
        self.put(0, 1, "voice", "📥 <@1> зашёл в <#100>")
        self.db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, flags, ts) VALUES(5,0,NULL,'snap',0,?)",
                  self.t0 + 100)
        self.put(200, 1, "voice", "📤 <@1> вышел из <#100>")  # это уже записано «вживую»
        bf.voice_from_journal(self.db, 5, afk_id=None)
        tot = stats.totals(self.db, 5, self.t0 - 10, self.t0 + 1000)
        self.assertEqual(tot[1]["voice"], 100)  # до начала записи, дальше — живая запись
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM voice_ev WHERE kind='leave'")["n"], 0)

    def test_afk_skipped_and_since(self):
        vl.ensure(self.db)
        self.put(0, 1, "voice", "📥 <@1> зашёл в <#50>")
        self.put(500, 1, "voice", "📤 <@1> вышел из <#50>")
        bf.voice_from_journal(self.db, 5, afk_id=50)
        self.assertEqual(stats.totals(self.db, 5, 0, time.time()), {})
        t = bf.stats_since(self.db, 5)
        self.assertEqual(bf.stats_since(self.db, 5), t)


if __name__ == "__main__":
    unittest.main()
