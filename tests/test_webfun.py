"""Приветствие сайта: подкол по реальным цифрам, сводка, одинаковая фраза в течение дня."""
import time
import unittest
from unittest.mock import MagicMock

from core import stats, webfun
from core.db import DB


def make(voice_me=0, voice_other=0, warn=False, fine=0):
    bot = MagicMock()
    bot.db = DB(":memory:")
    stats.ensure(bot.db)
    bot.voice_sessions = {}
    g = MagicMock()
    g.id = 5
    me, other = MagicMock(), MagicMock()
    me.id, me.display_name = 1, "Даша"
    other.id, other.display_name = 2, "Саша"
    g.get_member.side_effect = lambda u: {1: me, 2: other}.get(int(u))
    bot.family_members.return_value = [me, other]
    now = time.time()
    if voice_me:
        stats.add_voice(bot.db, 5, 1, 100, now - voice_me - 100, now - 100)
    if voice_other:
        stats.add_voice(bot.db, 5, 2, 100, now - voice_other - 100, now - 100)
    if warn:
        bot.db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at, active) VALUES(5,1,2,'x','',1)")
    if fine:
        bot.db.q("INSERT INTO fines(guild_id, user_id, actor_id, amount, reason, paid, ts) VALUES(5,1,2,?,'x',0,?)",
                 fine, int(now))
    return bot, g


class Greeting(unittest.TestCase):
    def test_absent(self):
        bot, g = make()
        gr = webfun.greeting(bot, g, 1, "Даша")
        self.assertTrue(gr["hello"].endswith("Даша"))
        self.assertIn("войсе", gr["jab"])
        self.assertEqual(dict(gr["chips"])["🏆 Место в семье"], "—")

    def test_top_and_buddy(self):
        bot, g = make(voice_me=5 * 3600, voice_other=2 * 3600)
        f = webfun.facts(bot, g, 1)
        self.assertEqual((f["place"], f["of"]), (1, 2))
        self.assertEqual(f["buddy"][0], 2)
        gr = webfun.greeting(bot, g, 1, "Даша")
        self.assertEqual(dict(gr["chips"])["🤝 Чаще всего с"], "Саша")
        self.assertEqual(gr, webfun.greeting(bot, g, 1, "Даша"))  # в течение дня — та же фраза

    def test_fine_first(self):
        bot, g = make(voice_me=3600, fine=50000, warn=True)
        lines = webfun.jabs(webfun.facts(bot, g, 1), lambda u: "кто-то")
        self.assertIn("штраф", lines[0])
        self.assertIn("выговоров", lines[1])

    def test_badges(self):
        bot, g = make(voice_me=21 * 3600, voice_other=3600)
        names = [b[1] for b in webfun.badges(webfun.facts(bot, g, 1))]
        self.assertIn("Король войса", names)
        self.assertIn("Живёт в войсе", names)
        bot, g = make()
        self.assertEqual([b[1] for b in webfun.badges(webfun.facts(bot, g, 1))], ["Призрак"])

    def test_part_of_day(self):
        self.assertEqual(webfun.part_of_day(1764565200 + 3600), "Доброе утро")  # 08:00 МСК


if __name__ == "__main__":
    unittest.main()
