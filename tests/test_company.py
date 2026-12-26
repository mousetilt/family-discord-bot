# -*- coding: utf-8 -*-
"""Компания семьи: счёт контрактов, перерывы, рейтинг (core/company)."""
import datetime as dt
import unittest

from core import company as co
from core.db import DB
from core.parse import parse_left, parse_span

T = 1_798_200_000
H = 3600


def extra(db, gid, key, uid, now):
    """Лишняя сдача посреди перерыва: так их записывала прежняя версия («Сдали ещё раз»), в живой базе они есть."""
    num = db.q("INSERT INTO company_done(guild_id, contract, ts, by_id) VALUES(?,?,?,?)", gid, key, now, uid).lastrowid
    db.q("INSERT INTO company_who(done_id, guild_id, user_id, ts) VALUES(?,?,?,?)", num, gid, uid, now)
    return num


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
        self.assertEqual(co.done(self.db, 1, "fish", 12, now=T + 200 + co.REST)["what"], "same")
        self.assertEqual(co.xp(self.db, 1), 48 + 3 * 8)
        self.assertEqual(co.top(self.db, 1, T), [(11, 2), (10, 1), (12, 1)])  # поровну — выше тот, кто набрал раньше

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

    # ---------- перерыв, поставленный руками ----------
    def ready(self, at, key="fish"):
        return co.ready_at(self.db, 1, key, at)

    def test_rest_of_a_marked_contract(self):
        """Перерыв шёл: новое время — к той же сдаче, кто нажмёт следом — участник; новая сдача считает 8 часов заново."""
        a = co.done(self.db, 1, "fish", 10, now=T + 100)
        co.set_rest(self.db, 1, "fish", T + 5000, now=T + 200)
        self.assertEqual((self.ready(T + 201), self.ready(T + 4999), self.ready(T + 5000)), (T + 5000, T + 5000, 0))
        b = co.done(self.db, 1, "fish", 11, now=T + 300)
        self.assertEqual((b["what"], b["id"], b["ready"], b["xp"]), ("mate", a["id"], T + 5000, 56))
        c = co.done(self.db, 1, "fish", 11, now=T + 5001)  # по расчёту перерыв ещё шёл бы
        self.assertEqual((c["what"], c["ready"], c["xp"]), ("new", T + 5001 + co.REST, 64))
        self.assertEqual(co.state(self.db, 1, T + 5002)["contracts"][0]["ready"], T + 5001 + co.REST)
        # ошибся: вернулось то, что было до нажатия, — «можно брать», а не старый расчёт
        co.undo(self.db, 1, c["id"], 11)
        self.assertEqual(self.ready(T + 5002), 0)
        # дольше восьми часов — тоже к той же сдаче
        d = co.done(self.db, 1, "city", 10, now=T + 100)
        co.set_rest(self.db, 1, "city", T + 100 + 12 * 3600, now=T + 100 + 7 * 3600)
        self.assertEqual(co.done(self.db, 1, "city", 11, now=T + 100 + 9 * 3600)["id"], d["id"])

    def test_rest_of_a_forgotten_contract(self):
        """Кнопку забыли: первый нажавший записывает сдачу, время руководства остаётся, остальные — участники."""
        co.set_rest(self.db, 1, "fish", T + 9000, now=T + 100)
        self.assertEqual((self.ready(T + 101), co.xp(self.db, 1), co.recent(self.db, 1)), (T + 9000, 48, []))
        self.assertEqual(self.ready(T + 101, "herbs"), 0)
        a = co.done(self.db, 1, "fish", 10, now=T + 200)
        self.assertEqual((a["what"], a["ready"], a["xp"]), ("new", T + 9000, 56))
        self.assertEqual(co.done(self.db, 1, "fish", 10, now=T + 201)["what"], "same")
        b = co.done(self.db, 1, "fish", 11, now=T + 300)
        self.assertEqual((b["what"], b["id"], b["ready"]), ("mate", a["id"], T + 9000))
        co.undo(self.db, 1, a["id"], 10)
        self.assertEqual(self.ready(T + 301), T + 9000)  # второй участник остался — остаётся и время
        co.undo(self.db, 1, a["id"], 11)
        # отметка была ошибкой, но время руководство поставило раньше неё: в игре перерыв идёт, сдача снова «забытая»
        self.assertEqual((self.ready(T + 301), co.xp(self.db, 1)), (T + 9000, 48))
        self.assertEqual(co.done(self.db, 1, "fish", 12, now=T + 400)["what"], "new")

    def test_misclick_now_is_corrected(self):
        """«Сейчас» по ошибке и тут же «ещё 5 часов»: это та же сдача, следующий — участник, а не лишние +8."""
        a = co.done(self.db, 1, "fish", 10, now=T + 1)
        co.set_rest(self.db, 1, "fish", T + 60, now=T + 60)
        co.set_rest(self.db, 1, "fish", T + 18_000, now=T + 90)
        b = co.done(self.db, 1, "fish", 11, now=T + 100)
        self.assertEqual((b["what"], b["id"], b["xp"], b["ready"]), ("mate", a["id"], 56, T + 18_000))

    def test_lead_edits_after_the_mark(self):
        """Забытая сдача отмечена, руководство поправило время ещё раз, отметку отменили — время руководства остаётся."""
        co.set_rest(self.db, 1, "fish", T + 9000, now=T)
        a = co.done(self.db, 1, "fish", 10, now=T + 10)
        co.set_rest(self.db, 1, "fish", T + 7000, now=T + 20)
        self.assertTrue(co.drop(self.db, 1, a["id"]))
        self.assertEqual(self.ready(T + 30), T + 7000)

    def test_only_the_first_one_moves_the_time(self):
        """Перерыв общий: сдвигает его тот, кто отметил сдачу первым, а не каждый участник."""
        a = co.done(self.db, 1, "fish", 10, now=T + 40_000)
        co.done(self.db, 1, "fish", 11, now=T + 40_010)
        self.assertEqual((co.shift(self.db, 1, a["id"], 11, 300), co.shift(self.db, 1, a["id"], 10, 30)), ("gone", ""))
        co.undo(self.db, 1, a["id"], 10)
        self.assertEqual(co.shift(self.db, 1, a["id"], 11, 5), "")  # первый себя убрал — теперь он

    def test_rest_right_after_the_end(self):
        """Перерыв только что кончился, контракт снова сдали и забыли нажать: это новая сдача, а не участие в прошлой."""
        a = co.done(self.db, 1, "fish", 10, now=T + 1)
        end = T + 1 + co.REST
        co.set_rest(self.db, 1, "fish", end + 7000, now=end)
        b = co.done(self.db, 1, "fish", 11, now=end + 5)
        self.assertEqual((b["what"], b["ready"], b["xp"]), ("new", end + 7000, 64))
        self.assertTrue(co.drop(self.db, 1, b["id"]))
        self.assertEqual(self.ready(end + 6), end + 7000)  # время руководство поставило раньше отметки
        self.assertEqual(co.last(self.db, 1, "fish")["id"], a["id"])

    def test_rest_now(self):
        co.set_rest(self.db, 1, "fish", T, now=T + 5)  # перерыва и не было
        self.assertIsNone(self.db.gget(1, "company:rest:fish"))
        co.done(self.db, 1, "fish", 10, now=T + 10)
        for at in (T + 20, T + 30):  # второе «сейчас» не возвращает расчётный перерыв
            co.set_rest(self.db, 1, "fish", at, now=at)
            self.assertEqual(self.ready(at + 1), 0)
        co.set_rest(self.db, 1, "fish", T + 4000, now=T + 900)  # потом сдали и забыли
        self.assertEqual(self.ready(T + 901), T + 4000)
        self.assertEqual(co.done(self.db, 1, "fish", 10, now=T + 950)["what"], "new")
        co.set_rest(self.db, 1, "herbs", T + 4000, now=T + 40)
        co.set_rest(self.db, 1, "herbs", T + 60, now=T + 60)
        self.assertEqual((self.ready(T + 61, "herbs"), co.done(self.db, 1, "herbs", 10, now=T + 70)["ready"]), (0, T + 70 + co.REST))

    def test_rest_and_once_more(self):
        a = co.done(self.db, 1, "fish", 10, now=T + 1)
        co.set_rest(self.db, 1, "fish", T + 9000, now=T + 2)
        b = extra(self.db, 1, "fish", 10, T + 700)
        self.assertEqual(self.ready(T + 700), T + 700 + co.REST)
        co.undo(self.db, 1, b, 10)
        self.assertEqual(self.ready(T + 701), T + 9000)  # прошлая сдача и её время на месте
        co.drop(self.db, 1, a["id"])
        self.assertEqual((self.ready(T + 701), self.db.gget(1, "company:rest:fish")), (0, None))

    def test_rest_limits_and_other_family(self):
        self.assertRaises(ValueError, co.set_rest, self.db, 1, "fish", T + co.REST_MAX + 1, T)
        self.assertRaises(ValueError, co.set_rest, self.db, 1, "нет", T + 1, T)
        co.set_rest(self.db, 1, "fish", T + co.REST_MAX, T)
        self.assertEqual((self.ready(T + 1), co.ready_at(self.db, 2, "fish", T + 1)), (T + co.REST_MAX, 0))
        for bad in ("мусор", "5", "", "1:2:3:x", "9999999999:77"):
            self.db.gset(2, "company:rest:fish", bad)
            self.assertEqual(co.ready_at(self.db, 2, "fish", T + 1), 0, bad)

    def test_rest_after_the_old_version(self):
        """Откатились на прежнюю версию (она о настройке не знает), там сдали, вернулись: верен расчёт по новой сдаче."""
        for did in (0, 1):
            db = DB(":memory:")
            co.ensure(db)
            if did:
                co.done(db, 1, "fish", 10, now=T)
            co.set_rest(db, 1, "fish", T + 9000, now=T + 1)
            db.q("INSERT INTO company_done(guild_id, contract, ts, by_id) VALUES(1,'fish',?,10)", T + 100)
            self.assertEqual(co.ready_at(db, 1, "fish", T + 101), T + 100 + co.REST)
            db.c.close()

    def test_shift(self):
        a = co.done(self.db, 1, "fish", 10, now=T + 40_000)
        self.assertEqual([co.shift(self.db, *x) for x in ((1, a["id"], 11, 5), (2, a["id"], 10, 5), (1, 99, 10, 5), (1, a["id"], 10, 0),
                                                          (1, a["id"], 10, 721))], ["gone", "gone", "gone", "range", "range"])
        self.assertEqual(co.shift(self.db, 1, a["id"], 10, 40), "")
        self.assertEqual((co.last(self.db, 1, "fish")["ts"], self.ready(T + 40_001)), (T + 37_600, T + 37_600 + co.REST))
        b = {"id": extra(self.db, 1, "fish", 11, T + 41_000)}
        self.assertEqual((co.shift(self.db, 1, a["id"], 10, 5), co.shift(self.db, 1, b["id"], 11, 60)), ("old", "before"))
        self.assertEqual(co.shift(self.db, 1, b["id"], 11, 50), "")
        self.assertEqual(co.last(self.db, 1, "fish")["id"], b["id"])
        co.set_rest(self.db, 1, "fish", T + 60_000, now=T + 41_001)  # руководство поставило точно — участник не сбивает
        co.shift(self.db, 1, b["id"], 11, 3)
        self.assertEqual(self.ready(T + 41_002), T + 60_000)

    # ---------- в работе ----------
    def step(self, at, key="fish"):
        """Состояние контракта, как его видит панель."""
        c = next(c for c in co.state(self.db, 1, at)["contracts"] if c["key"] == key)
        return "перерыв" if c["ready"] else "в работе" if c["work"] else "свободен"

    def test_three_steps(self):
        self.assertEqual(self.step(T), "свободен")
        a = co.take(self.db, 1, "fish", 10, now=T + 10)
        self.assertEqual((a["what"], a["till"], self.step(T + 11), co.xp(self.db, 1)), ("taken", T + 10 + co.WORK, "в работе", 48))  # взяли — ещё не XP
        b = co.take(self.db, 1, "fish", 11, now=T + 20)
        self.assertEqual((b["what"], b["id"], b["by"], b["till"]), ("busy", a["id"], 10, a["till"]))
        d = co.done(self.db, 1, "fish", 11, now=T + H)
        self.assertEqual((d["what"], d["xp"], d["ready"], self.step(T + H)), ("new", 56, T + H + co.REST, "перерыв"))
        self.assertEqual((co.take(self.db, 1, "fish", 10, now=T + 2 * H)["what"], co.done(self.db, 1, "fish", 10, now=T + 2 * H)["what"]), ("rest", "mate"))
        self.assertEqual(self.step(T + H + co.REST), "свободен")  # хотя сутки с первого взятия ещё не прошли
        self.assertEqual(co.take(self.db, 1, "fish", 10, now=T + H + co.REST)["what"], "taken")
        self.assertIsNone(co.work(self.db, 2, "fish", T + 11))

    def test_real_case_six_extra_presses(self):
        """Живой случай 25.12: на пять настоящих сдач люди нажали ещё шесть раз, и рейтинг ушёл вперёд игры (88). Теперь лишних XP нет."""
        at = T
        for i, key in enumerate(("fish", "herbs", "city", "build", "fish")):
            at = T + i * 600 + (co.REST + H if i == 4 else 0)
            co.take(self.db, 1, key, 10, now=at)       # раньше это нажатие и засчитывалось как сдача
            self.assertEqual(co.done(self.db, 1, key, 10, now=at + 300)["what"], "new")
        self.assertEqual(co.xp(self.db, 1), 88)
        for i, sec in enumerate((60, 900, 1200, 1500, 3600, co.REST - 301)):  # участники той же сдачи, через 15–25 минут и позже
            self.assertIn(co.done(self.db, 1, "fish", 10 + i, now=at + 300 + sec)["what"], ("same", "mate"))
        self.assertEqual((co.xp(self.db, 1), len(co.recent(self.db, 1, 50))), (88, 5))

    def test_a_day_is_over(self):
        co.take(self.db, 1, "fish", 10, now=T)
        self.assertEqual((self.step(T + co.WORK - 1), self.step(T + co.WORK), co.xp(self.db, 1)), ("в работе", "свободен", 48))
        self.assertEqual(co.take(self.db, 1, "fish", 11, now=T + co.WORK)["what"], "taken")
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM company_work")["n"], 1)  # старое взятие не копится

    def test_untake(self):
        a = co.take(self.db, 1, "fish", 10, now=T)["id"]
        self.assertFalse(co.untake(self.db, 1, "fish", a, 11, now=T + 1))  # чужое
        self.assertFalse(co.untake(self.db, 2, "fish", a, 10, now=T + 1))
        self.assertTrue(co.untake(self.db, 1, "fish", a, 10, now=T + 1))
        self.assertFalse(co.untake(self.db, 1, "fish", a, 10, now=T + 1))
        b = co.take(self.db, 1, "fish", 11, now=T + 2)["id"]
        self.assertFalse(co.untake(self.db, 1, "fish", a, now=T + 3))  # окно было о прошлом взятии
        self.assertTrue(co.untake(self.db, 1, "fish", b, now=T + 3))   # руководство — любое
        self.assertEqual(self.step(T + 4), "свободен")

    def test_sale_was_a_mistake(self):
        """Сдачу отменили — контракт снова в работе: его же взяли."""
        co.take(self.db, 1, "fish", 10, now=T)
        d = co.done(self.db, 1, "fish", 11, now=T + 60)
        co.undo(self.db, 1, d["id"], 11)
        self.assertEqual((self.step(T + 61), co.xp(self.db, 1)), ("в работе", 48))

    def test_heads_rest_ends_the_work(self):
        """Взяли, сдали и забыли нажать: руководство ставит перерыв — и после него контракт свободен, а не «в работе»."""
        co.take(self.db, 1, "fish", 10, now=T)
        co.set_rest(self.db, 1, "fish", T + 3 * H, now=T + H)
        self.assertEqual((self.step(T + H), self.step(T + 3 * H)), ("перерыв", "свободен"))
        co.set_rest(self.db, 1, "herbs", T + 5 * H, now=T)
        co.set_rest(self.db, 1, "herbs", T + H, now=T + H)  # «можно брать сейчас» — и тут же взяли
        self.assertEqual(co.take(self.db, 1, "herbs", 10, now=T + H)["what"], "taken")
        co.set_rest(self.db, 1, "herbs", T + 2 * H, now=T + 2 * H)  # перерыва нет — работу не сбивает
        self.assertEqual(self.step(T + 2 * H, "herbs"), "в работе")

    # ---------- взяли раньше срока ----------
    def test_early_take_and_back(self):
        """Верим человеку, а не счёту; сняли с работы — прежний перерыв вернулся сам."""
        a = co.done(self.db, 1, "fish", 10, now=T)
        end = T + co.REST
        self.assertEqual(co.take(self.db, 1, "fish", 11, now=end - 2 * H)["what"], "rest")  # на слово — только в последний час
        w = co.take(self.db, 1, "fish", 11, now=end - 2 * H, sure=True)
        self.assertEqual((w["what"], w["early"], w["till"], self.step(end - H), self.ready(end - H)), ("taken", 2 * H, end - 2 * H + co.WORK, "в работе", 0))
        self.assertEqual(self.step(end + H), "в работе")
        self.assertEqual(co.take(self.db, 1, "fish", 12, now=end - H, sure=True)["what"], "busy")
        self.assertTrue(co.untake(self.db, 1, "fish", w["id"], 11, now=end - H))
        self.assertEqual((self.step(end - H), self.ready(end - H), co.last(self.db, 1, "fish")["id"]), ("перерыв", end, a["id"]))
        self.assertEqual(co.take(self.db, 1, "fish", 12, now=end - 1800)["early"], 1800)

    def test_early_take_then_sale(self):
        end = co.done(self.db, 1, "fish", 10, now=T + 1)["ready"]
        co.take(self.db, 1, "fish", 11, now=end - 600)
        d = co.done(self.db, 1, "fish", 11, now=end - 300)
        self.assertEqual((d["what"], d["xp"], d["ready"], self.step(end - 299)), ("new", 64, end - 300 + co.REST, "перерыв"))
        co.undo(self.db, 1, d["id"], 11)  # сдачу отменили — снова в работе, а не на перерыве
        self.assertEqual((self.step(end - 200), co.xp(self.db, 1)), ("в работе", 56))

    def test_early_take_and_the_lead(self):
        co.done(self.db, 1, "fish", 10, now=T)
        end, at = T + co.REST, T + 7 * H
        def again():
            self.db.gdel(1, "company:rest:fish")
            return co.take(self.db, 1, "fish", 11, now=at, sure=True)
        again()
        co.set_rest(self.db, 1, "fish", end + 1200, now=at + 60)  # нет, ещё не открылся: та же сдача
        self.assertEqual((self.step(at + 61), co.rest(self.db, 1, "fish")), ("перерыв", (end + 1200, 1)))
        again()
        co.set_rest(self.db, 1, "fish", end, now=at + 60)  # то же самое время — тоже «нет»
        self.assertEqual(self.step(at + 61), "перерыв")
        w = again()
        co.set_rest(self.db, 1, "fish", at + 60, now=at + 60)  # «можно брать сейчас» — работу не сбивает, а снимут — перерыва нет
        self.assertEqual(self.step(at + 61), "в работе")
        self.assertTrue(co.untake(self.db, 1, "fish", w["id"], now=at + 62))
        self.assertEqual(self.step(at + 62), "свободен")
        again()
        co.set_rest(self.db, 1, "fish", at + 60 + 7 * H, now=at + 60)  # взяли, сдали и забыли нажать
        d = co.done(self.db, 1, "fish", 11, now=at + 70)
        self.assertEqual((d["what"], d["ready"]), ("new", at + 60 + 7 * H))

    def test_early_take_survives_edits_of_the_past_sale(self):
        a = co.done(self.db, 1, "fish", 10, now=T)["id"]
        end = T + co.REST
        w = co.take(self.db, 1, "fish", 11, now=end - 1800)["id"]
        self.assertEqual(co.shift(self.db, 1, a, 10, 10), "")
        self.assertEqual(self.step(end - 1700), "в работе")
        co.untake(self.db, 1, "fish", w, now=end - 1700)
        self.assertEqual(self.ready(end - 1700), end - 600)
        co.take(self.db, 1, "fish", 11, now=end - 1600)
        co.drop(self.db, 1, a)
        self.assertEqual(self.step(end - 1500), "в работе")

    def test_early_take_and_the_old_version(self):
        """Прежняя версия признака не знает: у неё перерыв дойдёт до конца. Взяла по-своему — наш признак к тому взятию не подходит."""
        co.done(self.db, 1, "fish", 10, now=T)
        end = T + co.REST
        co.take(self.db, 1, "fish", 11, now=end - 600)
        self.assertEqual(co.counted(self.db, 1, "fish"), (end, 1))
        self.db.q("DELETE FROM company_work")
        self.db.q("INSERT INTO company_work(guild_id, contract, ts, by_id, after_id) VALUES(1,'fish',?,12,1)", end + 5)
        self.assertEqual((self.step(end + 6), co.early(self.db, 1, "fish")), ("в работе", 0))
        for bad in ("мусор", "1", ":", "9:x"):
            self.db.gset(1, "company:early:herbs", bad)
            self.assertEqual(self.step(T, "herbs"), "свободен", bad)

    def test_old_version_and_back(self):
        """Обновились с 2026.12.25.8 (таблицы взятий нет), откатились, сдали там, вернулись — всё сходится само."""
        self.db.c.execute("DROP TABLE company_work")
        extra(self.db, 1, "herbs", 10, T + 1)
        co.ensure(self.db)
        self.assertEqual((self.step(T + 2, "herbs"), self.step(T + 2), co.xp(self.db, 1)), ("перерыв", "свободен", 56))
        co.take(self.db, 1, "fish", 10, now=T + 5)
        extra(self.db, 1, "fish", 10, T + 100)  # прежняя версия о взятии не знает: просто записала сдачу
        self.assertEqual((self.step(T + 101), self.step(T + 100 + co.REST), co.xp(self.db, 1)), ("перерыв", "свободен", 64))

    def test_span_and_text(self):
        self.assertEqual([co.span(x) for x in (1, 60, 2400, 3600, 7830)], ["1 мин", "1 мин", "40 мин", "1 ч", "2 ч 11 мин"])
        self.assertEqual(co.rest_text("fish", T + 7800, T), f"⏳ «Дары реки»: снова можно брать в <t:{T + 7800}:t>, через 2 ч 10 мин.")
        self.assertIn("можно брать сейчас", co.rest_text("fish", T, T))

    def test_through_how_long(self):
        base = dt.datetime(2026, 12, 25, 16, 0, tzinfo=dt.timezone.utc)  # 19:00 МСК
        for text, minutes in (("3 часа 20 минут", 200), ("3ч 20м", 200), ("3:20", 200), ("40", 40), ("40 мин", 40), ("1.5 часа", 90), ("1,5 ч", 90),
                              ("в 21:30", 150), ("до 21:30", 150), ("сейчас", 0), ("0", 0), ("полчаса", 30), ("полтора часа", 90), ("час 20", 80),
                              ("через 2 часа", 120), ("ещё двадцать пять минут", 25), ("3 с половиной часа", 210), ("02:15:00", 135), ("в 18:50", 0),
                              ("завтра в 9:00", 840), ("25 часов", 1500),
                              ("3", None), ("21:30", None), ("рыба", None), ("", None), ("-5", None), ("3-4 часа", None), ("скоро", None), ("завтра", None)):
            sec = parse_left(text, base)
            self.assertEqual(None if sec is None else sec / 60, minutes, text)
        self.assertIsNone(parse_span("в 21:30"))

    def test_pace(self):
        for i, k in enumerate(("fish", "herbs", "city", "build")):
            co.done(self.db, 1, k, 10, now=T + 1 + i * 60)
        per, eta = co.pace(self.db, 1, T + 86401)
        self.assertEqual(per, 4.0)
        self.assertEqual(round((eta - T - 86401) / 86400), 13)  # 53 контракта по четыре в день

    def test_texts(self):
        r = co.done(self.db, 1, "fish", 10, now=T + 1)
        self.assertEqual(co.done_text(r, "fish"), f"✅ «Дары реки» сдан: +8 XP, теперь **56** из 500. Снова можно брать примерно в <t:{T + 1 + co.REST}:t>.")
        self.assertIn("уже отметили", co.done_text(co.done(self.db, 1, "fish", 11, now=T + 2), "fish", stamp=False))
        self.assertEqual(co.clock(T + 1, T), co.clock(T, T))
        self.assertIn(" в ", co.clock(T + 2 * 86400, T))
