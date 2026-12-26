# -*- coding: utf-8 -*-
"""Компания словами: фразы без ИИ, права, закрытый и непонятный контракт, откат, голос, по шагам, аналитик, стирание."""
import datetime as dt
import json
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cogs import assistant as A
from core import ai as ai_mod, analyst, company as co, companytalk as ct, config, livepanel, privacy, secret, steps, toolbox
from core.db import DB
from core.forum import forum_intent
from core.parse import parse_left
from tests import test_analyst
from tests.discord_stand import BOSS, CHAT, GID, Stand
from tests.test_jarvis_steps import said, text, use

HAND, FRIEND = 11, 12


class Phrases(unittest.TestCase):
    def test_done(self):
        for t, keys in (("мы сдали рыбу", ["fish"]), ("Закрыли перевозки!", ["city"]), ("сдал контракт травы и ягоды", ["herbs"]),
                        ("контракт на стройку закрыт", ["build"]), ("мы только что сдали дары реки", ["fish"]),
                        ("сдали рыбу и травы", ["fish", "herbs"]), ("отметь, что сдали рыбу", ["fish"]), ("выполнили городские службы", ["service"]),
                        ("закрыли тихую охоту", ["shroom"])):
            self.assertEqual(ct.intent(t), [{"type": "contract_done", "contract": k} for k in keys], t)
        self.assertEqual(ct.intent("сдали рыбу ещё раз"), [{"type": "contract_done", "contract": "fish"}])
        self.assertEqual(ct.intent("мы сдали контракт"), [{"type": "contract_done"}])

    def test_taken(self):
        for t, keys in (("взяли рыбу", ["fish"]), ("начали травы", ["herbs"]), ("Мы взяли перевозки в работу!", ["city"]), ("взял контракт на стройку", ["build"]),
                        ("начали делать дары реки", ["fish"]), ("взяли рыбу и травы", ["fish", "herbs"]), ("отметь, что взяли рыбу", ["fish"]),
                        ("взяли в работу урожай", ["crop"]), ("взяли контракт такси", ["city"])):
            self.assertEqual(ct.intent(t), [{"type": "contract_take", "contract": k} for k in keys], t)
        self.assertEqual(ct.intent("мы взяли контракт"), [{"type": "contract_take"}])
        for t in ("взяли рыбу?", "рыбу взяли", "кто взял рыбу", "мы не взяли рыбу", "взяли такси", "начал карьеру", "взял рыбу у Пети", "взяли и сдали рыбу",
                  "почти взяли рыбу", "начали сбор", "взяли взнос", "возьмём рыбу", "начали войну", "взял лес"):
            self.assertIsNone(ct.intent(t), t)
        self.assertIsNone(ct.intent("взяли рыбу", voice=True))  # на слух — и вопрос
        for t in ("мы взяли рыбу", "Взяли рыбу.", "взяли в работу рыбу"):
            self.assertEqual(ct.intent(t, voice=True), [{"type": "contract_take", "contract": "fish"}], t)

    def test_only_clear_words(self):
        """Лишняя отметка портит общий счёт: сомнительное без ИИ не засчитываем."""
        for t in ("мы почти сдали рыбу", "почти закрыли травы и перевозки", "мы почти закончили", "почти все сдали", "я закончил таксовать",
                  "закончил карьеру", "травма закрыта", "отметь на стройке", "стройка закрыта", "у нас рыба закрыта", "сделали лестницу", "лесник сдал",
                  "доставка у нас закрыта", "закончил службу", "сдал пожарных", "ну что рыбу сдали", "что рыбу сдали", "рыбу сдали", "рыбу сдадим завтра",
                  "отметь рыбу", "сдал экзамен", "сдали отчёт", "закрой комнату", "закрыли тему"):
            self.assertIsNone(ct.intent(t), t)
        # голос без знаков препинания: «сдали рыбу» может быть вопросом
        self.assertIsNone(ct.intent("сдали рыбу", voice=True))
        for t in ("мы сдали рыбу", "Сдали рыбу.", "сдали контракт на рыбу", "я закрыл перевозки"):
            self.assertEqual(ct.intent(t, voice=True)[0]["type"], "contract_done", t)

    def test_answer_which(self):
        for t, keys in (("рыбу", ["fish"]), ("контракт на травы", ["herbs"]), ("рыбу и травы", ["fish", "herbs"]), ("Стройка и шахта", ["build"]),
                        ("рыбу не сдавали", []), ("рыбу завтра сдадим", []), ("с Петей, не рыба", []), ("почём рыба?", []), ("рыбу?", []), ("отмена", [])):
            self.assertEqual(ct.answer(t), keys, t)

    def test_ask(self):
        for t, want in (("что по контрактам?", {}), ("Что у нас по контрактам", {}), ("какие контракты можно брать?", {}),
                        ("когда снова рыба?", {"contract": "fish"}), ("мы сдали рыбу?", None), ("когда можно брать перевозки", {"contract": "city"}),
                        ("сколько до класса C?", {"about": "class"}), ("какой класс у нашей компании?", {"about": "class"}),
                        ("почём брать траву для контракта?", {"contract": "herbs"}), ("что с контрактом на рыбу", {"contract": "fish"}),
                        ("кто сколько сдал контрактов за неделю?", {"about": "top"}), ("что по компании?", {})):
            self.assertEqual(ct.intent(t), None if want is None else [{"type": "company", **want}], t)

    def test_number(self):
        for t, n in (("у компании 120 XP", 120), ("у нашей компании сейчас 1 100 опыта", 1100), ("рейтинг компании 560", 560),
                     ("поставь компании 48 хр", 48)):
            self.assertEqual(ct.intent(t), [{"type": "company_set", "xp": n}], t)
        self.assertIsNone(ct.intent("у компании 120 XP?"))
        self.assertIsNone(ct.intent("у компании 120 машин"))

    def at(self, hour, minute=0):
        """Время на часах («до 21:30») фразы считают от настоящего «сейчас» — в тесте оно своё, иначе итог зависит от часа прогона."""
        base = dt.datetime(2026, 12, 25, hour, minute, tzinfo=co.MSK)
        return patch.object(ct, "parse_left", lambda s: parse_left(s, base))

    def test_rest_until_clock(self):
        """«До 21:30» — перерыв не длиннее 8 часов: ночью и утром та же фраза перерывом не считается, её разберёт ИИ."""
        for h, m, ok in ((19, 0, True), (13, 30, True), (13, 29, False), (3, 24, False), (23, 50, False)):
            with self.at(h, m):
                self.assertEqual(bool(ct.intent("поставь на рыбу кд до 21:30")), ok, (h, m))
        with self.at(23, 50):
            self.assertEqual(ct.intent("поставь на рыбу кд до 02:15"), [{"type": "company_rest", "contract": "fish", "at": "до 02:15"}])

    def test_rest(self):
        for t, key, want in (("поставь КД на рыбу 3 часа", "fish", {"minutes": 180}), ("Поставь кд на рыбу на 3 часа, пожалуйста", "fish", {"minutes": 180}),
                             ("поставь перерыв на травы и ягоды 3:20", "herbs", {"minutes": 200}), ("поставь на рыбу кд до 21:30", "fish", {"at": "до 21:30"}),
                             ("выставь КД у стройки 1.5 часа", "build", {"minutes": 90}), ("сними КД с рыбы", "fish", {"minutes": 0}),
                             ("отметь, что рыбу можно брать", "fish", {"minutes": 0})):
            for voice in (False, True):
                with self.at(19):
                    self.assertEqual(ct.intent(t, voice=voice), [{"type": "company_rest", "contract": key, **want}], t)
        for t, key, n in (("у трав КД ещё 40 минут", "herbs", 40), ("Рыбу можно брать сейчас.", "fish", 0)):
            self.assertEqual(ct.intent(t), [{"type": "company_rest", "contract": key, "minutes": n}], t)
            self.assertIsNone(ct.intent(t, voice=True), t)  # на слух это и вопрос
        for t in ("рыбу можно брать сейчас", "рыбу уже можно брать", "у трав КД ещё 40 минут?", "поставь КД на рыбу 3", "поставь КД на рыбу 30 часов",
                  "поставь кд на рыбу и травы 3 часа", "поставь кд 3 часа", "сделай перерыв на 40 минут", "у рыбы кд нет", "поставь кд на рыбу Пете"):
            self.assertIsNone(ct.intent(t), t)
        self.assertEqual(ct.intent("когда кончится кд у рыбы?"), None)
        self.assertEqual(ct.intent("что с кд у рыбы?"), [{"type": "company", "contract": "fish"}])

    def test_not_ours(self):
        for t in ("сдал рыбу Пете", "сдали рыбу на рынок", "я сдал взнос", "продаю рыбу", "почём рыба?", "сдал 100к в казну", "закрой комнату",
                  "что грозит за нарушение контракта?", "сколько контрактов сдали за месяц, сделай график", "закрыли рекрутов", "сдал экзамен",
                  "сдали рыбу, позови всех в войс", "мы не сдали рыбу", "когда сбор?", "что по делам на форуме?", "какой у меня класс?",
                  "закрой стройку", "сколько стоит Sultan", "отмени сбор", "", "что по жалобам"):
            self.assertIsNone(ct.intent(t), t)
        for t in ("что по контрактам?", "мы сдали рыбу", "закрыли перевозки"):
            self.assertIsNone(forum_intent(t))
            self.assertFalse(A.site_intent(t))
        self.assertTrue(ct.undo_words("Я ошибся, отмени"))
        self.assertFalse(ct.undo_words("отмени сбор"))


class Talk(unittest.TestCase):
    """Готовые тексты."""
    def setUp(self):
        self.db, self.now = DB(":memory:"), int(time.time())
        co.ensure(self.db)
        co.set_xp(self.db, 5, 48, self.now - 9 * 86400)

    def test_board(self):
        a = co.done(self.db, 5, "fish", 1, now=self.now - 60)
        co.done(self.db, 5, "fish", 987654, now=self.now - 50)
        out = ct.board(self.db, 5, {1: "Ваня"}.get)
        for x in ("**56** из 500", "класс **C−**", "До класса C — ещё 56 контрактов", f"<t:{a['ready']}:t>", "Травы и ягоды", "Ваня — 1"):
            self.assertIn(x, out)
        self.assertNotIn("None", out)  # ушедший не мешает
        self.assertNotIn("987654", out)
        self.assertNotIn("Ваня", ct.board(self.db, 5, {1: "Ваня"}.get, about="class"))
        voice = ct.board(self.db, 5, {1: "Ваня"}.get, voice=True)
        self.assertNotRegex(voice, r"<t:|\n|🎣")
        self.assertIn(co.at_clock(a["ready"]), voice)
        self.assertEqual((co.at_clock(1_798_200_000 + 36000, 1_798_200_000), co.at_clock(1_798_200_000, 1_798_200_000)), ("завтра в 01:00", "в 15:00"))

    def test_contract(self):
        out = ct.contract(self.db, 5, "herbs", {}.get)
        for x in ("65 трав", "71 250 ₽", "не дороже 1 096 ₽ за штуку", "прямо сейчас"):
            self.assertIn(x, out)
        with patch.object(co, "offers", return_value=[("Травы", 500, 38750)]):
            self.assertIn("Травы — 500 ₽ (останется 38 750 ₽)", ct.contract(self.db, 5, "herbs", {}.get))
        with patch.object(co, "offers", return_value=[("Травы", 2000, -58750)]):
            self.assertIn("покупать невыгодно", ct.contract(self.db, 5, "herbs", {}.get))
        self.assertIn("нужен класс C, лицензия стоит 725 000 ₽", ct.contract(self.db, 5, "crop", {}.get))
        co.done(self.db, 5, "herbs", 1, now=self.now - 60)
        self.assertIn(": Ваня.", ct.contract(self.db, 5, "herbs", {1: "Ваня"}.get))

    def test_in_work(self):
        w = co.take(self.db, 5, "fish", 1, now=self.now - 60)
        out = ct.board(self.db, 5, {1: "Ваня"}.get)
        self.assertIn(f"🔵 В работе: 🎣 Дары реки — до <t:{w['till']}:t>, взял Ваня.", out)
        self.assertNotIn("Можно брать: 🎣", out)
        loud = ct.board(self.db, 5, {}.get, voice=True)
        self.assertIn(f"В работе: Дары реки — до {co.clock(w['till'], w['till'])}.", loud)
        self.assertNotRegex(loud, "<t:|None|🔵")
        self.assertIn("Сейчас в работе до", ct.contract(self.db, 5, "fish", {1: "Ваня"}.get))

    def test_refuse(self):
        def why(**a):
            return ct.refuse(self.db, 5, a)
        self.assertEqual(why(type="contract_done"), "Какой именно контракт сдали: рыба, травы, перевозки или стройка?")
        self.assertIn("не открыт", why(type="contract_done", contract="руда"))
        self.assertIsNone(why(type="contract_done", contract="Дары реки"))
        self.assertIsNone(why(type="company_set", xp="1 100 XP"))
        for x in (None, "много", -5, 10 ** 9):
            self.assertIsNotNone(why(type="company_set", xp=x))


class Live(unittest.IsolatedAsyncioTestCase):
    """Всё настоящее, кроме Discord: сообщение в чате → отметка → ответ. ИИ не зовём (кроме шагов)."""
    async def asyncSetUp(self):
        s = self.s = Stand()
        s.person(BOSS, "Никита", ["leader"])
        s.person(HAND, "Ваня")
        s.person(FRIEND, "Гость", [])
        await s.start()
        self.addAsyncCleanup(s.stop)
        self.db = s.bot.db
        await s.bot.load_extension("cogs.assistant")
        self.cog = s.bot.get_cog("Assistant")
        self.db.gset(GID, "mod:company", "1")  # по умолчанию модуль выключен
        co.set_xp(self.db, GID, 48, int(time.time()) - 60)
        self.touched, self.asked = [], AsyncMock(return_value={"reply": "болтаю", "actions": []})
        for p in (patch.object(livepanel, "touch", lambda b, g, *n, **k: self.touched.append((g.id, *n))),
                  patch.object(ai_mod.AI, "ask_json", self.asked), patch.object(ai_mod.AI, "on", True)):
            p.start()
            self.addCleanup(p.stop)

    async def say(self, uid, words, voice=False):
        self.out = []

        async def send(**kw):
            self.out.append(kw.get("content") or "")
            return AsyncMock(id=1)
        me = self.s.guild.get_member(uid)
        ctx = types.SimpleNamespace(guild=self.s.guild, author=me, channel=self.s.guild.get_channel(CHAT), content=words, mentions=[],
                                    id=77, reference=None, attachments=[], voice=voice, pending=None, ran=False)
        self.ctx = ctx
        return await self.cog.handle(ctx, words, send)

    def rows(self):
        return [(r["contract"], r["by_id"]) for r in self.db.all("SELECT * FROM company_done WHERE guild_id=? ORDER BY id", GID)]

    async def test_message_in_chat(self):
        s = self.s
        s.event("message_create", {**s.message(CHAT, {"content": "Швейцар, мы сдали рыбу"}, author=HAND), "guild_id": str(GID),
                                   "member": {k: v for k, v in s.people[HAND].items() if k != "user"}})
        await s.settle(0.05)
        self.assertEqual(self.rows(), [("fish", HAND)])
        self.assertTrue(any("«Дары реки» сдан: +8 XP, теперь **56** из 500" in str(m["content"]) for m in s.messages.values()))
        self.assertEqual(self.touched, [(GID, "company")])
        self.asked.assert_not_awaited()

    async def test_mate_undo_and_voice(self):
        await self.say(BOSS, "сдали рыбу")
        loud = await self.say(HAND, "мы сдали рыбу", voice=True)
        self.assertIn("добавил тебя в участники", loud)
        self.assertNotRegex(loud, r"<t:|\*|🤝")
        self.assertEqual(dict(co.top(self.db, GID, 0)), {BOSS: 1, HAND: 1})
        self.assertIn("Ты уже отмечен", await self.say(HAND, "сдали рыбу"))
        await self.say(HAND, "отмени")  # рядовой — свою отметку
        self.assertIn("Отменил: отметку «Дары реки»", self.out[0])
        self.assertEqual(co.top(self.db, GID, 0), [(BOSS, 1)])
        self.assertFalse(self.cog.may(self.s.guild.get_member(HAND), "undo"))
        self.asked.assert_not_awaited()
        self.assertIn("Можно брать", await self.say(HAND, "что по контрактам?", voice=True))
        self.assertIn("перерыв", await self.say(HAND, "когда снова рыба?"))

    async def test_take_then_done(self):
        await self.say(HAND, "взяли рыбу")
        self.assertRegex(self.out[0], r"^▶️ «Дары реки» в работе до <t:\d+:t>")
        self.assertEqual((self.rows(), co.xp(self.db, GID), self.touched), ([], 48, [(GID, "company")]))
        await self.say(BOSS, "начали рыбу")
        self.assertIn(f"уже в работе до <t:{co.work(self.db, GID, 'fish')['ts'] + co.WORK}:t>, взял <@{HAND}>", self.out[0])
        self.assertIn("взял Ваня", await self.say(BOSS, "мы взяли рыбу", voice=True))
        await self.say(BOSS, "сдали рыбу")
        self.assertIn("сдан: +8 XP, теперь **56**", self.out[0])
        await self.say(HAND, "взяли рыбу")
        self.assertIn("на перерыве", self.out[0])
        self.assertRegex(self.out[0], r"примерно в <t:\d+:t>.*«В игре уже открылся, взяли»")
        self.assertIsNone(co.work(self.db, GID, "fish"))
        await self.say(HAND, "сдали травы")  # взятие не отмечали — сдача всё равно засчитана
        self.assertEqual((self.rows(), co.xp(self.db, GID)), ([("fish", BOSS), ("herbs", HAND)], 64))
        self.asked.assert_not_awaited()

    async def test_take_a_bit_too_early(self):
        """До конца перерыва меньше часа — «взяли» принимаем сразу; «отмени» возвращает прежний перерыв."""
        now = int(time.time())
        ready = co.done(self.db, GID, "fish", BOSS, now=now - co.REST + 1800)["ready"]
        self.assertIn("По нашему счёту перерыв шёл бы ещё 30 мин", await self.say(HAND, "мы взяли рыбу", voice=True))
        self.assertEqual((co.work(self.db, GID, "fish")["by_id"], co.ready_at(self.db, GID, "fish")), (HAND, 0))
        await self.say(HAND, "отмени")
        self.assertIn("Отменил", self.out[0])
        self.assertEqual((co.work(self.db, GID, "fish"), co.ready_at(self.db, GID, "fish")), (None, ready))
        self.assertIn("примерно", await self.say(HAND, "когда снова рыба?", voice=True))

    async def test_undo_of_the_lead_time_returns_the_early_take(self):
        now = int(time.time())
        co.done(self.db, GID, "fish", BOSS, now=now - co.REST + 1800)
        await self.say(HAND, "взяли рыбу")
        await self.say(BOSS, "поставь КД на рыбу 40 минут")
        self.assertIsNone(co.work(self.db, GID, "fish"))
        await self.say(BOSS, "отмени")
        self.assertEqual(co.work(self.db, GID, "fish")["by_id"], HAND)

    async def test_take_undo_and_which(self):
        await self.say(HAND, "мы взяли контракт")
        self.assertIn("Какой именно контракт взяли", self.out[0])
        await self.say(HAND, "рыбу")
        self.assertEqual((self.rows(), co.work(self.db, GID, "fish")["by_id"]), ([], HAND))
        await self.say(HAND, "отмени")  # рядовой — своё
        self.assertIn("Отменил", self.out[0])
        self.assertIsNone(co.work(self.db, GID, "fish"))
        await self.say(HAND, "взяли рыбу")
        co.done(self.db, GID, "fish", BOSS)
        await self.say(HAND, "отмени")
        self.assertIn("уже не в работе", self.out[0])
        self.assertEqual(len(self.rows()), 1)
        self.asked.assert_not_awaited()

    async def test_take_from_ai(self):
        self.asked.return_value = {"reply": "Готово!", "actions": [{"type": "contract_take", "contract": "рыбка"}]}
        await self.say(HAND, "мы там за рыбку принялись, пометь")
        self.assertIn("в работе до", self.out[0])
        self.assertIn("contract_take", self.asked.await_args.args[0])
        self.assertNotIn("again:", self.asked.await_args.args[0])
        self.assertEqual(self.cog.describe(self.s.guild, {"type": "contract_take", "contract": "рыбу"}), "▶️ Контракт в работе: Дары реки")

    async def test_same_thing_said_twice(self):
        """«Сдали ещё раз» — в перерыв не новые 8 XP, кто бы и когда это ни сказал: объясняем, кто правит перерыв."""
        await self.say(BOSS, "мы сдали рыбу")
        for uid in (HAND, BOSS, HAND):
            await self.say(uid, "мы сдали рыбу ещё раз")
            self.assertIn("Его поправят совет и старший состав", self.out[0])
        self.assertEqual((len(self.rows()), co.xp(self.db, GID)), (1, 56))
        self.db.gset(GID, "company:xp_ts", 0)
        self.db.q("UPDATE company_done SET ts=ts-3600")
        await self.say(HAND, "мы сдали рыбу ещё раз")
        await self.cog.run(self.ctx, [{"type": "contract_done", "contract": "рыбу", "again": True}])  # старая привычка модели
        self.assertEqual((len(self.rows()), co.xp(self.db, GID)), (1, 56))

    async def test_time_beats_minutes(self):
        self.assertEqual(ct.rest_sec(0, "2 часа"), 7200)  # модель прислала оба поля: верим названному времени
        self.assertEqual((ct.rest_sec(40, None), ct.rest_sec(None, None)), (2400, None))

    async def test_nothing_to_undo(self):
        await self.say(HAND, "мы сдали рыбу")
        co.drop(self.db, GID, co.last(self.db, GID, "fish")["id"])  # руководство уже убрало
        await self.say(HAND, "отмени")
        self.assertIn("этой отметки уже нет", self.out[0])

    async def test_which_and_closed(self):
        await self.say(HAND, "мы сдали контракт")
        self.assertIn("Какой именно контракт сдали: рыба, травы, перевозки или стройка?", self.out[0])
        self.assertEqual(self.rows(), [])
        await self.say(HAND, "травы")
        self.assertEqual(self.rows(), [("herbs", HAND)])
        await self.say(HAND, "закрыли руду")
        self.assertIn("не открыт", self.out[0])
        self.assertEqual(len(self.rows()), 1)
        self.asked.assert_not_awaited()

    async def test_number_only_lead(self):
        old = [self.db.gget(GID, k) for k in ("company:xp", "company:xp_ts")]
        await self.say(HAND, "у компании 120 XP")
        self.assertTrue(self.out[0].startswith("⛔"))
        self.assertEqual(co.xp(self.db, GID), 48)
        await self.say(BOSS, "у компании 120 XP")
        self.assertIn("**120** из 500", self.out[0])
        await self.say(BOSS, "отмени", )
        if co.xp(self.db, GID) == 120:  # «отмени» руководству разбирает ИИ
            await self.cog.run(self.ctx, [{"type": "undo"}])
        self.assertEqual([self.db.gget(GID, k) for k in ("company:xp", "company:xp_ts")], old)

    async def test_rest(self):
        await self.say(HAND, "поставь КД на рыбу 3 часа")
        self.assertTrue(self.out[0].startswith("⛔"))
        self.assertEqual(co.ready_at(self.db, GID, "fish"), 0)
        now = int(time.time())
        await self.say(BOSS, "поставь КД на рыбу 3 часа")
        self.assertRegex(self.out[0], r"^⏳ «Дары реки»: снова можно брать в <t:\d+:t>, через 3 ч\.$")
        self.assertAlmostEqual(co.ready_at(self.db, GID, "fish"), now + 10800, delta=3)
        self.assertIn((GID, "company"), self.touched)
        await self.say(BOSS, "отмени")
        self.assertIn("Отменил: перерыв «Дары реки»", self.out[0])
        self.assertEqual((co.ready_at(self.db, GID, "fish"), self.db.gget(GID, "company:rest:fish")), (0, None))
        loud = await self.say(BOSS, "поставь КД на рыбу 40 минут", voice=True)
        self.assertNotRegex(loud, r"<t:|⏳")
        self.assertIn("через 40 мин", loud)
        await self.say(HAND, "мы сдали рыбу")  # забытую сдачу записали — откатывать время поздно
        self.assertEqual(self.rows(), [("fish", HAND)])
        await self.say(BOSS, "отмени")
        self.assertIn("уже изменился", self.out[0])
        self.assertGreater(co.ready_at(self.db, GID, "fish"), 0)
        self.asked.assert_not_awaited()

    async def test_rest_from_ai(self):
        self.asked.return_value = {"reply": "Готово!", "actions": [{"type": "company_rest", "contract": "травы", "at": "3 часа 20 минут"}]}
        await self.say(BOSS, "с травами там ещё три двадцать ждать, поправь на панели")
        self.assertIn("через 3 ч 20 мин", self.out[0])
        self.assertNotIn("Готово", self.out[0])
        self.assertIn("company_rest", self.asked.await_args.args[0])
        for a, part in (({"contract": "рыба"}, "Не понял, через сколько"), ({"minutes": 5}, "У какого контракта"), ({"contract": "руда", "minutes": 5}, "не открыт"),
                        ({"contract": "рыба", "minutes": 5000}, "длиннее 8 часов")):
            self.asked.return_value = {"reply": "Готово!", "actions": [{"type": "company_rest", **a}]}
            await self.say(BOSS, "поправь там это самое")
            self.assertIn(part, self.out[0])
            self.assertEqual(self.db.gget(GID, "company:rest:fish"), None)
        self.assertIn("через 40 мин", self.cog.describe(self.s.guild, {"type": "company_rest", "contract": "рыба", "minutes": "40"}))
        await self.say(HAND, "а что там поправить с перерывом")
        self.assertNotIn("company_rest", self.asked.await_args.args[0])

    async def test_friend_off_and_other_family(self):
        await self.say(FRIEND, "сдали рыбу")
        self.assertEqual((self.rows(), self.out), ([], ["болтаю"]))
        self.assertFalse(self.cog.may(self.s.guild.get_member(FRIEND), "contract_done"))
        self.assertNotIn("contract_done", self.asked.await_args.args[0])
        self.db.gset(GID, "mod:company", "0")
        await self.say(HAND, "сдали рыбу")
        self.assertEqual((self.rows(), self.out), ([], ["болтаю"]))
        self.assertNotIn("contract_done", self.asked.await_args.args[0])
        self.asked.return_value = {"reply": "Отметил!", "actions": [{"type": "contract_done", "contract": "рыба"}]}
        await self.say(HAND, "запиши там рыбку нашу")
        self.assertIn("выключен", self.out[0])
        self.assertNotIn("Отметил", self.out[0])
        self.db.gset(GID, "mod:company", "1")
        await self.say(HAND, "запиши там рыбку нашу")  # ИИ понял сам — отвечает всё равно бот, со временем
        self.assertRegex(self.out[0], r"^✅ «Дары реки» сдан.*<t:\d+:t>")
        self.assertIn("contract_done", self.asked.await_args.args[0])
        self.assertNotIn("company_set", self.asked.await_args.args[0])
        self.assertEqual((co.xp(self.db, GID + 1), co.recent(self.db, GID + 1)), (0, []))

    async def test_card_next_to_serious(self):
        """Вместе с серьёзным делом: на карточке видно, что отметим, а закрытый контракт отсекается."""
        plan = [{"type": "contract_done", "contract": "рыбу"}, {"type": "contract_done", "contract": "руду"}, {"type": "alarm", "text": "все сюда"}]
        self.asked.return_value = {"reply": "", "actions": plan}
        cards = []

        async def send(**kw):
            cards.append(kw)
            return MagicMock()
        await self.say(BOSS, "привет")
        await self.cog.proceed(self.ctx, "x", send, A.tidy(plan), "")
        self.assertIn("Дары реки", cards[0]["embed"].description)
        self.assertIn("не открыт", cards[0]["embed"].description)
        self.assertEqual(self.rows(), [])

    async def test_by_steps(self):
        secret.write(self.db, "ai:claude", "sk-ant-test", GID)
        self.db.gset(GID, "ai:primary", "claude")
        steps.init(self.s.bot, self.s.guild)
        api, answers = [], [said(use("company")), said(use("contract_done", {"contract": "ничего такого"}, "a"),
                            use("contract_done", {"contract": "рыбу"}, "b")), said(text("Записал рыбу."))]

        async def post(_self, url, payload, headers, timeout=30):
            api.append(json.loads(json.dumps(payload)))
            return {**answers.pop(0), "usage": {"input_tokens": 1, "output_tokens": 1}}
        with patch.object(ai_mod.AI, "_post", post):
            await self.say(BOSS, "глянь компанию и запиши улов, который мы вчера вечером оформили")
        self.assertEqual(self.rows(), [("fish", BOSS)])
        self.assertLessEqual({"company", "contract_take", "contract_done", "company_set", "company_rest"}, {t["name"] for t in api[0]["tools"]})
        back = [b["content"] for b in api[2]["messages"][-1]["content"] if b["type"] == "tool_result"]
        self.assertIn("Какой именно", back[0])
        self.assertIn("+8 XP", back[1])


class Around(unittest.TestCase):
    def test_everything_is_described(self):
        self.assertNotIn("again", json.dumps(toolbox.schema(["contract_done", "contract_take"])))
        for t in ("company", "contract_take", "contract_done", "company_set", "company_rest"):
            self.assertIn(t, toolbox.TOOLS)
            self.assertEqual(steps.MODULE[t], "company")
            self.assertIn(t, A.LABEL)
        self.assertNotIn("company", A.BY_DATA)  # готовая справка, а не аналитик
        self.assertEqual(A.PERMS["company_set"], config.LEAD)

    def test_analyst(self):
        bot, g, me = test_analyst.family("plain")
        co.ensure(bot.db)
        now = int(time.time())
        a = co.done(bot.db, 5, "fish", 2, now=now)
        co.done(bot.db, 5, "fish", 3, now=now + 1)
        co.done(bot.db, 6, "herbs", 2, now=now)  # чужая семья
        s = analyst.Space(bot, g, me)
        self.addCleanup(s.close)
        self.assertEqual(test_analyst.q(s, "SELECT id, contract, person, by FROM company_contracts ORDER BY person"),
                         [(a["id"], "Дары реки", "Ваня", "Ваня"), (a["id"], "Дары реки", "Петя", "Ваня")])
        bot.feature.side_effect = lambda _g, k: k != "company"
        self.assertNotIn("company_contracts", analyst.Space(bot, g, me).allowed)

    def test_erase(self):
        """Человека стёрли — рейтинг и перерыв семьи на месте, имени нигде нет."""
        db = DB(":memory:")
        self.assertEqual(privacy.erase(db, 7), 0)  # таблиц компании ещё нет
        co.ensure(db)
        co.done(db, 5, "fish", 7)
        co.done(db, 5, "fish", 8)
        co.take(db, 5, "herbs", 7)
        self.assertEqual(privacy.erase(db, 7), 3)
        self.assertIsNone(co.work(db, 5, "herbs")["by_id"])  # контракт семьи остаётся в работе, без имени
        self.assertEqual((co.xp(db, 5), co.top(db, 5, 0)), (8, [(8, 1)]))
        self.assertIsNone(co.last(db, 5, "fish")["by_id"])
        self.assertIn("контракты компании", privacy.PRIVACY)


if __name__ == "__main__":
    unittest.main()
