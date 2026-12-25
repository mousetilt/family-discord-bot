# -*- coding: utf-8 -*-
"""Компания семьи: счёт контрактов, перерывы, рейтинг (core/company)."""
import unittest

from core import company as co
from core.db import DB

T = 1_798_200_000


class Core(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        co.ensure(self.db)
        co.set_xp(self.db, 1, 48, T)

    def test_numbers_from_the_game(self):
        self.assertEqual((co.pay("fish"), co.pay("herbs"), co.pay("city"), co.pay("build")), (52_500, 71_250, 48_750, 41_250))
        self.assertEqual({k: co.ceiling(k) for k in ("fish", "herbs", "scrap", "crop", "shroom", "ore", "wood", "city")},
                         {"fish": 1500, "herbs": 1096, "scrap": 843, "crop": 870, "shroom": 318, "ore": 225, "wood": 918, "city": None})
        self.assertEqual((co.rank(48), co.left(48)), (("C−", "C", 500), 57))
        self.assertEqual((co.rank(500)[0], co.rank(1749)[0], co.rank(9000), co.left(9000)), ("C", "C+", ("B", None, None), 0))

    def test_one_contract_many_people(self):
        a = co.done(self.db, 1, "fish", 10, now=T + 100)
        self.assertEqual((a["what"], a["xp"], a["ready"]), ("new", 56, T + 100 + co.REST))
        self.assertEqual(co.done(self.db, 1, "fish", 10, now=T + 200)["what"], "same")
        b = co.done(self.db, 1, "fish", 11, now=T + 300)
        self.assertEqual((b["what"], b["id"], b["xp"]), ("mate", a["id"], 56))  # участник, а не второй контракт
        self.assertEqual(co.done(self.db, 1, "herbs", 11, now=T + 300)["xp"], 64)
        self.assertEqual(co.done(self.db, 1, "fish", 12, now=T + 100 + co.REST)["what"], "new")  # перерыв прошёл
        self.assertEqual(co.done(self.db, 1, "fish", 12, again=True, now=T + 200 + co.REST)["what"], "new")
        self.assertEqual(co.xp(self.db, 1), 48 + 4 * 8)
        self.assertEqual(co.top(self.db, 1, T), [(11, 2), (12, 2), (10, 1)])  # поровну — выше тот, кто набрал раньше

    def test_other_family_is_separate(self):
        co.done(self.db, 1, "fish", 10, now=T + 1)
        self.assertEqual((co.xp(self.db, 2), co.ready_at(self.db, 2, "fish", T + 2), co.recent(self.db, 2)), (0, 0, []))
        self.assertIsNone(co.undo(self.db, 2, 1, 10))
        self.assertFalse(co.drop(self.db, 2, 1))

    def test_mistake_and_head_number(self):
        a = co.done(self.db, 1, "city", 10, now=T + 1)
        co.done(self.db, 1, "city", 11, now=T + 2)
        self.assertEqual(co.undo(self.db, 1, a["id"], 10), "city")
        self.assertEqual((co.mates(self.db, a["id"]), co.xp(self.db, 1)), ([11], 56))
        co.undo(self.db, 1, a["id"], 11)
        self.assertEqual((co.last(self.db, 1, "city"), co.xp(self.db, 1)), (None, 48))
        co.done(self.db, 1, "build", 10, now=T + 5)
        co.set_xp(self.db, 1, 120, T + 10)  # число из игры: прошлые отметки в нём уже есть
        self.assertEqual(co.xp(self.db, 1), 120)
        self.assertEqual(co.done(self.db, 1, "fish", 10, now=T + 20)["xp"], 128)
        self.assertTrue(co.drop(self.db, 1, co.last(self.db, 1, "fish")["id"]))
        self.assertEqual(co.xp(self.db, 1), 120)

    def test_licences_and_open(self):
        self.assertEqual(co.opened(self.db, 1), ["fish", "herbs", "city", "build"])
        self.assertEqual(co.licences(self.db, 1), [])
        co.set_xp(self.db, 1, 510, T)
        self.assertEqual(co.licences(self.db, 1), [("scrap", 675_000), ("crop", 725_000)])
        co.set_opened(self.db, 1, ["crop", "fish", "что-то"])
        self.assertEqual((co.opened(self.db, 1), co.licences(self.db, 1)[0][0]), (["fish", "crop"], "herbs"))

    def test_words(self):
        for text, key in (("мы сдали рыбу", "fish"), ("закрыли Травы и ягоды", "herbs"), ("отвёз такси", "city"), ("карьер готов", "build"),
                          ("сдал руду", "ore"), ("лесозаготовка", "wood"), ("грибы сдали", "shroom"), ("вторсырьё", "scrap"),
                          ("сдали контракт", None), ("рыбу и травы", None), ("трудный день", None), ("", None)):
            self.assertEqual(co.find(text), key, text)

    def test_prices_and_state(self):
        self.assertEqual(co.offers(self.db, 1, "herbs"), [])  # данных игры нет
        self.db.c.execute("CREATE TABLE IF NOT EXISTS game_prices(guild_id INTEGER NOT NULL, kind TEXT NOT NULL, item TEXT NOT NULL, name TEXT, "
                          "day TEXT NOT NULL, avg INTEGER, low INTEGER, high INTEGER, sold INTEGER, PRIMARY KEY(guild_id, kind, item, day))")
        for name, day, avg, sold in (("Травы", "2026-12-24", 900, 5000), ("Травы", "2026-12-25", 699, 5000), ("Клубника", "2026-12-25", 711, 5000),
                                     ("Язь", "2026-12-25", 88, 5000), ("Жерех", "2026-12-25", 10, 3)):
            self.db.q("INSERT INTO game_prices(guild_id, kind, item, name, day, avg, sold) VALUES(1,'items',?,?,?,?,?)", name, name, day, avg, sold)
        self.assertEqual(co.offers(self.db, 1, "herbs"), [("Травы", 699, 25_815), ("Клубника", 711, 25_035)])
        self.assertEqual(co.offers(self.db, 1, "fish"), [("Язь", 88, None)])  # редкий товар не советуем
        co.done(self.db, 1, "fish", 10, now=T + 1)
        s = co.state(self.db, 1, T + 2)
        self.assertEqual((s["xp"], s["cls"], s["next"], s["left"], s["today"], s["pace"]), (56, "C−", "C", 56, 1, None))
        self.assertEqual([(c["key"], bool(c["ready"]), c["mates"]) for c in s["contracts"][:2]], [("fish", True, [10]), ("herbs", False, [])])
        self.assertEqual(s["contracts"][1]["offer"], ("Травы", 699, 25_815))

    def test_pace(self):
        for i, k in enumerate(("fish", "herbs", "city", "build")):
            co.done(self.db, 1, k, 10, now=T + 1 + i * 60)
        per, eta = co.pace(self.db, 1, T + 86401)
        self.assertEqual(per, 4.0)
        self.assertEqual(round((eta - T - 86401) / 86400), 13)  # 53 контракта по четыре в день

    def test_texts(self):
        r = co.done(self.db, 1, "fish", 10, now=T + 1)
        self.assertEqual(co.done_text(r, "fish"), f"✅ «Дары реки» сдан: +8 XP, теперь **56** из 500. Снова можно брать в <t:{T + 1 + co.REST}:t>.")
        self.assertIn("уже отметили", co.done_text(co.done(self.db, 1, "fish", 11, now=T + 2), "fish", stamp=False))
        self.assertEqual(co.clock(T + 1, T), co.clock(T, T))
        self.assertIn(" в ", co.clock(T + 2 * 86400, T))
