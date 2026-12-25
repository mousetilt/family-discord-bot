# -*- coding: utf-8 -*-
"""Анкета новичка (core/quest, cogs/quests) и вкладка «Набор» (core/webrecruit)."""
import asyncio
import json
import os
import re
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from PIL import ImageDraw  # noqa: E402

from cogs import quests as Q, web as w  # noqa: E402
from core import family as fam, livepanel, panelart, quest  # noqa: E402
from core.db import DB  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402

NEW = types.SimpleNamespace(id=1, name="Новичок", members=[], mention="@new")
REST = types.SimpleNamespace(id=2, name="В отпуске", members=[], mention="@rest")
NO = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")


class Rules(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        quest.ensure(self.db)

    def test_only_game_data(self):
        num, txt = quest.DEFAULT[0], quest.DEFAULT[3]
        self.assertEqual(quest.check(num, " 12 34-56 "), ("123456", None))
        self.assertEqual(quest.check(quest.DEFAULT[2], "137700, 104589")[0], "137700, 104589")
        for v, want in (("89161234567", "89161234567"), ("8 916 123-45-67", "89161234567"), ("+7 (916) 123-45-67",) * 2,
                        ("4111 1111 1111 1111", "4111111111111111")):  # номера в игре как реальные — принимаем любые
            self.assertEqual(quest.check(num, v), (want, None))
            self.assertEqual(quest.check(txt, v), (v, None))
        self.assertIn("обязательное", quest.check(num, " ")[1])
        self.assertEqual(quest.check(txt, ""), (None, None))

    def test_missing_task_and_waive(self):
        items = [{"kind": "number", "q": "Счёт", "need": True, "id": "bank"}, {"kind": "task", "q": "Два сбора", "need": True, "id": "two"},
                 {"kind": "text", "q": "Хобби", "id": "x"}]
        quest.save_tasks(self.db, 5, items)
        self.assertEqual(len(quest.missing(self.db, 5, 7)), 2)
        quest.put(self.db, 5, 7, "bank", "1")
        quest.put(self.db, 5, 7, "two", "выполнил", ok=0)
        self.assertEqual([t["id"] for t in quest.missing(self.db, 5, 7)], ["two"])  # дело без зачёта не считается
        quest.put(self.db, 5, 7, "two", "выполнил", ok=1)
        self.assertEqual(quest.missing(self.db, 5, 7), [])
        self.assertTrue(quest.missing(self.db, 6, 7))  # у другой семьи — своя анкета
        quest.state(self.db, 6, 7)
        self.db.q("UPDATE quest_state SET waived_by=1 WHERE guild_id=6")
        self.assertEqual(quest.missing(self.db, 6, 7), [])
        quest.forget(self.db, 5, 7)
        self.assertFalse(quest.answers(self.db, 5, 7))

    def test_kind_changed(self):
        """С-78: вопрос превратили в дело или наоборот — старый ответ не в счёт, в том числе из базы без колонки kind."""
        def form(kind):
            quest.save_tasks(self.db, 5, [{"id": "a", "q": "Вопрос", "kind": kind, "need": True}])
        form("long")
        quest.put(self.db, 5, 7, "a", "Б" * 900, kind="long")
        form("text")
        self.assertFalse(quest.missing(self.db, 5, 7))  # тот же род — ответ остаётся
        form("task")
        self.assertTrue(quest.missing(self.db, 5, 7))   # дело само собой не засчиталось
        self.db.q("UPDATE quest_answers SET kind=NULL, value=?", quest.DONE)  # старая запись о деле
        self.assertFalse(quest.missing(self.db, 5, 7))
        form("text")
        self.assertTrue(quest.missing(self.db, 5, 7))

    def test_old_base_gets_columns(self):
        db = DB(":memory:")
        db.q("CREATE TABLE quest_answers(guild_id INTEGER, user_id INTEGER, task TEXT, value TEXT, ok INTEGER, by_id INTEGER, ts INTEGER, "
             "PRIMARY KEY(guild_id, user_id, task))")
        db.q("INSERT INTO quest_answers VALUES(5,7,'bank','777',1,NULL,1)")
        for _ in range(2):
            quest.ensure(db)
        self.assertEqual([t["id"] for t in quest.missing(db, 5, 7)], ["phone"])
        quest.put(db, 5, 7, "phone", "1", kind="number")
        self.assertFalse(quest.missing(db, 5, 7))

    def test_strangers(self):
        """С-80: кого в семье нет дольше трёх дней — тех данные пора стереть; вернулся — срок сначала."""
        for uid in (7, 8):
            quest.put(self.db, 5, uid, "bank", "1")
        quest.put(self.db, 6, 9, "bank", "1")  # чужая семья
        self.assertEqual(quest.strangers(self.db, 5, {7}), [])
        days = lambda n: self.db.q("UPDATE quest_state SET gone=gone-? WHERE gone>0", n * 86400)  # noqa: E731
        days(2)
        self.assertEqual(quest.strangers(self.db, 5, {7}), [])
        days(2)
        self.assertEqual(quest.strangers(self.db, 5, {7}), [8])
        self.assertEqual(quest.strangers(self.db, 5, {7, 8}), [])
        self.assertEqual(quest.strangers(self.db, 5, {7}), [])

    def test_clean_tasks(self):
        out = quest.clean_tasks([{"q": "А", "id": "x"}, {"q": "Б", "id": "x"}, {"q": "  "}, "мусор", {"q": "В", "kind": "взлом"}] * 9)
        self.assertEqual(len(out), quest.MAX_TASKS)
        self.assertEqual(len({t["id"] for t in out}), len(out))
        self.assertTrue(all(t["kind"] in quest.KINDS for t in out))

    def test_rank_block(self):
        bot = MagicMock(db=self.db)
        bot.feature.side_effect = lambda g, k: self.on
        bot.role.side_effect = lambda g, k: NEW if k == "newbie" else None
        m = types.SimpleNamespace(id=7, display_name="Петя", roles=[NEW], guild=types.SimpleNamespace(id=5))
        self.on = True
        self.assertIn("Игровой банковский счёт", quest.rank_block(bot, m, "member"))
        self.assertIsNotNone(quest.rank_block(bot, m, "senior"))  # в обход через старший состав — тоже нельзя
        self.assertIsNone(quest.rank_block(bot, m, "newbie"))
        self.assertIsNone(quest.rank_block(bot, types.SimpleNamespace(**{**vars(m), "roles": []}), "member"))
        self.on = False
        self.assertIsNone(quest.rank_block(bot, m, "member"))

    def test_ai_tasks_are_filtered(self):
        ai = MagicMock(ask_json=AsyncMock(return_value={"tasks": [
            {"kind": "task", "q": "Побывать на 2 сборах", "need": True}, {"kind": "text", "q": "Твой домашний адрес"},
            {"kind": "text", "q": "Пароль от аккаунта"}]}))
        self.assertEqual([t["q"] for t in asyncio.run(quest.generate(ai, "x"))], ["Побывать на 2 сборах"])


def person(uid, name, g, *roles, in_family=True):
    m = MagicMock(id=uid, bot=False, mention=f"<@{uid}>", display_name=name, guild=g, roles=list(roles), send=AsyncMock(), fam=in_family)
    m.display_avatar.url = "https://cdn.discordapp.com/a.png"
    m.display_avatar.replace.return_value.read = AsyncMock(return_value=None)
    return m


class RealData(unittest.TestCase):
    """С-33: настоящие личные данные не спрашиваем — ни с сайта, ни через перенос настроек."""
    BAD = ("ФИО полностью", "СНИЛС", "ИНН", "Номер банковской карты", "Логин и код от аккаунта", "Пароль от аккаунта", "Код из СМС", "Дата рождения",
           "Адрес проживания", "Твой настоящий номер телефона", "Реальная фамилия", "Почта", "e-mail", "CVC", "Доступ к твоему аккаунту", "Код подтверждения")
    GOOD = ("Игровой банковский счёт", "Игровой номер телефона", "Номер телефона персонажа", "Статики других персонажей", "Доп. информация", "ФИО персонажа",
            "Дата рождения персонажа", "Номер банковской карты в игре", "Логин Discord", "Возраст (реальный) и сколько играешь", "Код региона в игре",
            "Почему именно мы? Где состоял раньше?", "Чем ты будешь полезен семье?", "Любимая карта на сборах")

    def test_words(self):
        for q in self.BAD:
            self.assertTrue(quest.asks_real(q), q)
        for q in self.GOOD:
            self.assertFalse(quest.asks_real(q), q)
        for t in quest.DEFAULT:
            self.assertFalse(quest.asks_real(t["q"] + " " + t["hint"]))

    def test_import(self):
        from core import portable
        db = DB(":memory:")
        quest.ensure(db)
        form = [{"id": "a", "q": "Пароль от аккаунта", "need": True}, {"id": "b", "q": "Счёт в игре"}, {"id": "c", "q": "ФИО"}]
        portable.apply(db, 5, {"quest:form": json.dumps(form, ensure_ascii=False)})
        self.assertEqual([t["id"] for t in quest.tasks(db, 5)], ["b", "c"])  # пароль не спросим; «ФИО» уже спрашивали — не прячем


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        bot = self.bot = MagicMock(db=DB(":memory:"))
        quest.ensure(bot.db)
        self.boards, self.staff = False, {50}
        bot.feature.side_effect = lambda g, k: k != livepanel.FEATURE or self.boards
        bot.is_family.return_value = True
        bot.in_family.side_effect = lambda m: bool(m.fam)
        bot.has.side_effect = lambda m, keys: m.id in self.staff
        bot.role.side_effect = lambda g, k: {"newbie": NEW, "vacation": REST}.get(k)
        bot.role_ids.side_effect = lambda g, keys: {2} if "vacation" in keys else set()
        bot.embed.side_effect = lambda t=None, d=None, c=None, g=None: discord.Embed(title=t, description=d)
        bot.rank_name.return_value = "🆕 Новичок"
        bot.is_home.return_value = True
        bot.family.return_value = {"name": "Ульяновы"}
        bot.log, bot.panel_once = AsyncMock(), AsyncMock()
        self.jobs = []
        bot.spawn.side_effect = lambda c, name=None: self.jobs.append(c)
        self.ch, self.hr = MagicMock(mention="#анкета"), MagicMock()
        for c in (self.ch, self.hr):
            c.send = AsyncMock(return_value=MagicMock(id=500))
            c.get_partial_message.return_value = MagicMock(edit=AsyncMock(), delete=AsyncMock())
        self.edit = self.ch.get_partial_message.return_value.edit
        bot.ch.side_effect = lambda g, k: {"quest": self.ch, "hrlog": self.hr}.get(k)
        self.g = MagicMock(spec=discord.Guild, id=5, icon=None, roles=[NEW, REST])
        self.g.name = "Семья"
        self.m, self.boss = person(7, "Петя", self.g, NEW), person(50, "Начальник", self.g)
        self.all = [self.m]
        self.g.get_member.side_effect = lambda u: next((x for x in [*self.all, self.boss] if x.id == u), None)
        bot.get_guild.return_value = self.g
        NEW.members, REST.members = [self.m], []
        bot.family_members.side_effect = lambda g: self.all
        self.cog = Q.Quests.__new__(Q.Quests)
        self.cog.bot, self.cog.locks, self.cog.notes = bot, {}, {}
        livepanel._seen.clear()

    def inter(self, uid=7):
        i = MagicMock(guild=self.g, edit_original_response=AsyncMock())
        i.user.id = uid
        i.response = MagicMock(**{k: AsyncMock() for k in ("send_message", "send_modal", "edit_message", "defer")})
        i.response.is_done.return_value = False
        i.followup.send = AsyncMock()
        return i

    @staticmethod
    def ids(kw):
        """custom_id кнопок и списков ответа."""
        return [c.custom_id for c in kw["view"].children]

    def by(self, uid=7):
        return {k: r["by_id"] for k, r in quest.answers(self.bot.db, 5, uid).items()}

    async def drain(self):
        while self.jobs:
            await self.jobs.pop(0)



class Flow(Base):
    async def test_fill_by_steps(self):
        i = self.inter()
        await self.cog.press(i, "fill", 5, "0")
        modal = i.response.send_modal.await_args.args[0]
        self.assertEqual([c.custom_id for c in modal.children], ["t:bank", "t:phone", "t:alts", "t:extra"])
        self.assertEqual([c.required for c in modal.children], [True, True, False, False])
        i = self.inter()
        await self.cog.save(i, 5, 0, {"t:bank": " ", "t:phone": "555111", "t:alts": "", "t:extra": "Люблю гонки"})
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertIn("обязательное", i.followup.send.await_args.kwargs["embed"].description)
        self.assertEqual([t["id"] for t in quest.missing(self.bot.db, 5, 7)], ["bank"])  # остальное сохранилось
        await self.drain()
        self.bot.log.assert_not_awaited()
        self.ch.send.assert_not_awaited()  # данные в канал не выкладываем
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.bot.db.q("INSERT INTO mentorships(guild_id, newbie_id, status, asked) VALUES(5,7,'active',1)")
        await self.cog.save(self.inter(), 5, 0, {"t:bank": "777", "t:phone": "555111"})
        await self.drain()
        self.bot.log.assert_awaited_once()  # кадры узнали один раз
        self.assertEqual(self.bot.db.one("SELECT asked FROM mentorships")["asked"], 0)  # решение о повышении вернулось
        self.ch.send.assert_not_awaited()
        await self.cog.save(self.inter(), 5, 0, {"t:bank": "778"})
        await self.drain()
        self.assertEqual(self.bot.log.await_count, 1)

    async def test_old_cards_removed(self):
        quest.state(self.bot.db, 5, 7)
        self.bot.db.q("UPDATE quest_state SET message_id=500")
        await self.cog.clear_cards(self.g)
        await self.cog.clear_cards(self.g)
        self.ch.get_partial_message.assert_called_once_with(500)
        quest.put(self.bot.db, 5, 7, "bank", "777")
        self.assertNotIn("777", str(self.cog.panel(self.g).to_dict()))  # на панели — только счётчики

    async def test_task_needs_judge(self):
        quest.save_tasks(self.bot.db, 5, [{"id": "two", "q": "Два сбора", "kind": "task", "need": True}])
        await self.cog.press(self.inter(), "do", 5, "two")
        self.assertEqual(len(self.hr.send.await_args.kwargs["view"].children), 2)
        self.assertTrue(quest.missing(self.bot.db, 5, 7))
        me = self.inter(7)
        await self.cog.judge(me, True, 7, "two")  # себе — нельзя
        self.assertTrue(quest.missing(self.bot.db, 5, 7))
        boss = self.inter(50)
        boss.message.embeds = []
        await self.cog.judge(boss, False, 7, "two")
        self.assertFalse(quest.answers(self.bot.db, 5, 7))  # не засчитали — можно отметить снова
        await self.cog.press(self.inter(), "do", 5, "two")
        await self.cog.judge(boss, True, 7, "two")
        self.assertFalse(quest.missing(self.bot.db, 5, 7))
        await self.drain()

    async def test_launch_tells_once(self):
        with patch("cogs.quests.asyncio.sleep", AsyncMock()):
            await self.cog.launch(self.g)
            await self.cog.launch(self.g)
        self.hr.send.assert_awaited_once()
        self.m.send.assert_awaited_once()
        self.assertIn("quest:fill:5", str([c.item.custom_id for c in self.m.send.await_args.kwargs["view"].children]))

    async def test_whole_family_fills(self):
        self.all = [self.m, person(8, "Старый", self.g), person(9, "Готов", self.g)]
        for t in ("bank", "phone"):
            quest.put(self.bot.db, 5, 9, t, "1")
        self.bot.db.gset(5, "quest:told", 1)  # новичкам уже писали в прошлой версии
        quest.state(self.bot.db, 5, 7)
        self.bot.db.q("UPDATE quest_state SET told=1, told_ts=? WHERE user_id=7", int(time.time()))
        with patch("cogs.quests.asyncio.sleep", AsyncMock()):
            await self.cog.launch(self.g)
        self.assertEqual([m.send.await_count for m in self.all], [0, 1, 0])
        text = str(self.cog.panel(self.g).to_dict())
        self.assertIn("Заполнили: 1 из 3", text)
        self.assertIn("<@8>", text)
        self.assertNotIn("<@9>", text)
        self.bot.db.gset(5, "quest:who", "newbie")
        self.assertEqual(self.cog.people(self.g), [self.m])

    async def test_find_person(self):
        quest.save_tasks(self.bot.db, 5, [{"id": "a", "q": "Счёт", "kind": "number", "need": True, "open": True},
                                          {"id": "b", "q": "Тайное", "kind": "text", "open": False}])
        quest.put(self.bot.db, 5, 7, "a", "777")
        quest.put(self.bot.db, 5, 7, "b", "СЕКРЕТ")
        see = lambda uid: str(self.cog.person(self.g, self.m, person(uid, "Кто-то", self.g)).to_dict())  # noqa: E731
        self.assertIn("777", see(51))
        self.assertNotIn("СЕКРЕТ", see(51))
        self.assertIn("видит только руководство: 1", see(51))
        self.assertIn("СЕКРЕТ", see(50))
        self.assertIn("СЕКРЕТ", see(7))  # свои данные человек видит целиком

    async def test_rename_only_our_old_name(self):
        self.ch.edit = AsyncMock()
        for name, n in (("наша-база", 0), (Q.NAME, 0), (Q.OLD_NAME, 1)):
            self.ch.name = name
            await self.cog.rename(self.g)
            self.assertEqual(self.ch.edit.await_count, n)

    async def test_left_family_data_erased(self):
        await self.cog.save(self.inter(), 5, 0, {"t:bank": "777", "t:phone": "555111"})
        await self.drain()
        self.bot.db.q("UPDATE quest_state SET message_id=500")  # карточка старой версии
        await self.cog.on_family_event(self.g, "expelled", {"member": self.m})
        self.assertFalse(quest.answers(self.bot.db, 5, 7))
        self.ch.get_partial_message.return_value.delete.assert_awaited_once()

    async def test_sweep(self):
        """С-80: ушёл, пока бот не работал, — данные всё равно стираются; по неполному списку людей никого не трогаем."""
        for uid in (7, 8):
            quest.put(self.bot.db, 5, uid, "bank", "777")
            quest.state(self.bot.db, 5, uid)
        self.bot.db.q("UPDATE quest_state SET gone=1 WHERE user_id=8")
        for chunked, people in ((False, self.all), (True, [])):
            self.g.chunked, self.all = chunked, people
            await self.cog.sweep(self.g)
            self.assertTrue(quest.answers(self.bot.db, 5, 8), (chunked, len(people)))
        self.g.chunked, self.all = True, [self.m]
        await self.cog.sweep(self.g)
        self.assertFalse(quest.answers(self.bot.db, 5, 8))
        self.assertTrue(quest.answers(self.bot.db, 5, 7))

    async def test_window_after_kind_change(self):
        """С-78: «развёрнутый» стал «коротким» — окно открывается (Discord не берёт заготовку длиннее поля), нетронутый ответ не портится."""
        quest.save_tasks(self.bot.db, 5, [{"id": "a", "q": "О себе", "kind": "text", "need": True}])
        quest.put(self.bot.db, 5, 7, "a", "Б" * 900, kind="long")
        i = self.inter()
        await self.cog.press(i, "fill", 5, "")
        field = i.response.send_modal.await_args.args[0].children[0]
        self.assertEqual((len(field.default), field.max_length), (300, 300))
        await self.cog.save(self.inter(), 5, 0, {"t:a": field.default})
        self.assertEqual(len(quest.answers(self.bot.db, 5, 7)["a"]["value"]), 900)

    async def test_claim_lost_card(self):
        """С-156: кадрам не ушло — отметки нет, и нажать можно снова; карточка потерялась — напомнить можно через сутки."""
        quest.save_tasks(self.bot.db, 5, [{"id": "two", "q": "Два сбора", "kind": "task", "need": True}])
        self.hr.send.side_effect = NO
        i = self.inter()
        await self.cog.press(i, "do", 5, "two")
        self.assertIn("Не получилось", i.followup.send.await_args.args[0])
        self.assertFalse(quest.answers(self.bot.db, 5, 7))
        self.hr.send.side_effect = None
        await self.cog.press(self.inter(), "do", 5, "two")
        await self.cog.press(i := self.inter(), "do", 5, "two")
        self.assertIn("ждём зачёта", i.response.send_message.await_args.args[0])
        self.assertNotIn("quest:do:5:two", self.ids({"view": self.cog.next_view(self.g, self.m, 0)}))
        self.bot.db.q("UPDATE quest_answers SET ts=ts-90000")
        self.assertIn("quest:do:5:two", self.ids({"view": self.cog.next_view(self.g, self.m, 0)}))
        n = self.hr.send.await_count
        await self.cog.press(self.inter(), "do", 5, "two")
        self.assertEqual(self.hr.send.await_count, n + 1)
        await self.drain()

    async def test_many_long_answers_fit(self):
        """М-55: двадцать развёрнутых ответов — карточка не больше 6000 знаков, иначе Discord её не примет."""
        quest.save_tasks(self.bot.db, 5, [{"id": f"q{n}", "q": f"{n} вопрос " * 30, "kind": "long", "open": True} for n in range(20)])
        for n in range(20):
            quest.put(self.bot.db, 5, 7, f"q{n}", "Длинный ответ " * 60, kind="long")
        for viewer in (self.m, self.boss):
            for drawn in (False, True):
                e = self.cog.person(self.g, self.m, viewer, "⚠️ ошибка " * 200, drawn)
                self.assertLessEqual(len(e), 6000)
                self.assertLessEqual(len(e.fields), 25)


class FillForOther(Base):
    """Заполнить за другого: кому можно, что записывается и кому об этом говорим."""

    async def test_button(self):
        await self.cog.press(i := self.inter(7), "other", 5, "")
        self.assertIn("⛔", i.response.send_message.await_args.args[0])
        self.assertNotIn("view", i.response.send_message.await_args.kwargs)
        await self.cog.press(i := self.inter(50), "other", 5, "")
        kw = i.response.send_message.await_args.kwargs
        self.assertEqual((self.ids(kw), kw["ephemeral"]), (["questp:other:5"], True))

    async def test_pick_opens_window(self):
        self.all += [person(8, "Гость", self.g, in_family=False), MagicMock(id=9, bot=True, fam=True)]
        for uid in (8, 9, 404):  # не из семьи · бот · уже ушёл
            await self.cog.picked(i := self.inter(50), "other", 5, uid)
            self.assertIn("нет в семье", i.response.send_message.await_args.args[0])
            i.response.send_modal.assert_not_awaited()
        await self.cog.picked(i := self.inter(7), "other", 5, 50)
        self.assertIn("⛔", i.response.send_message.await_args.args[0])
        await self.cog.picked(i := self.inter(50), "other", 5, 7)
        modal = i.response.send_modal.await_args.args[0]
        self.assertEqual(modal.custom_id, "questf:5:0:7")
        self.assertIn("Петя", modal.title)
        self.assertFalse(any(c.required for c in modal.children))  # пишет, что знает
        await self.cog.picked(i := self.inter(50), "other", 5, 50)  # выбрал себя — обычное окно
        self.assertEqual(i.response.send_modal.await_args.args[0].custom_id, "questf:5:0")

    async def test_save(self):
        quest.put(self.bot.db, 5, 7, "alts", "111", kind="text")
        i = self.inter(50)
        await self.cog.save(i, 5, 0, {"t:bank": "777", "t:phone": "", "t:alts": "111", "t:extra": ""}, 7)
        await self.drain()
        self.assertEqual(self.by(), {"bank": 50, "alts": None})  # нетронутый ответ остался за самим человеком
        self.assertNotIn("обязательное поле", i.followup.send.await_args.kwargs["embed"].description)
        self.assertIn("quest:fill:5:0:7", self.ids(i.followup.send.await_args.kwargs))
        said = self.bot.log.await_args_list
        self.assertEqual(len(said), 1)  # кадрам — кто за кого, без самих данных
        self.assertIn("<@50> заполнил данные за <@7>", said[0].args[1])
        self.assertEqual(said[0].args[2], "hrlog")
        self.assertNotIn("777", str([c.args[1:] for c in said]))  # без самого сервера: в номере заглушки бывает любое число
        dm = self.m.send.await_args.kwargs
        self.assertIn("<@50>", dm["embed"].description)
        self.assertNotIn("777", str(dm["embed"].to_dict()))
        self.assertEqual(self.ids(dm), ["quest:mine:5"])
        await self.cog.save(self.inter(50), 5, 0, {"t:phone": "555"}, 7)
        await self.drain()
        self.m.send.assert_awaited_once()  # второй шаг — без второго письма
        self.assertFalse(quest.missing(self.bot.db, 5, 7))
        await self.cog.save(self.inter(7), 5, 0, {"t:bank": "778", "t:phone": "555"})  # поправил сам
        self.assertEqual(self.by(), {"bank": None, "phone": 50, "alts": None})
        await self.drain()

    async def test_nothing_changed(self):
        for t in ("bank", "phone"):
            quest.put(self.bot.db, 5, 7, t, "1", kind="number")
        await self.cog.save(i := self.inter(50), 5, 0, {"t:bank": "1", "t:phone": "1", "t:alts": "", "t:extra": ""}, 7)
        await self.drain()
        self.assertIn("Ничего не изменилось", i.followup.send.await_args.kwargs["embed"].description)
        self.m.send.assert_not_awaited()
        self.assertEqual(self.by(), {"bank": None, "phone": None})

    async def test_checked_on_submit(self):
        """Права сняли или человек ушёл, пока окно было открыто, — ничего не пишем."""
        self.staff = set()
        await self.cog.save(i := self.inter(50), 5, 0, {"t:bank": "777"}, 7)
        self.assertIn("⛔", i.response.send_message.await_args.args[0])
        self.staff = {50}
        self.m.fam = False
        await self.cog.save(i := self.inter(50), 5, 0, {"t:bank": "777"}, 7)
        self.assertIn("нет в семье", i.response.send_message.await_args.args[0])
        self.assertFalse(self.bot.db.all("SELECT * FROM quest_answers"))
        self.assertFalse(self.jobs)

    async def test_warns_when_filled(self):
        for own, by in (("сам", None), ("за него", 50)):
            for t in ("bank", "phone"):
                quest.put(self.bot.db, 5, 7, t, "1", by=by, kind="number")
            await self.cog.picked(i := self.inter(50), "other", 5, 7)
            i.response.send_modal.assert_not_awaited()
            self.assertIn(own, i.response.send_message.await_args.args[0])
            self.assertEqual(self.ids(i.response.send_message.await_args.kwargs), ["quest:fill:5:0:7"])
        self.bot.db.q("DELETE FROM quest_answers")
        quest.state(self.bot.db, 5, 7)
        self.bot.db.q("UPDATE quest_state SET waived_by=50")  # зачли без заполнения — менять ещё нечего
        await self.cog.picked(i := self.inter(50), "other", 5, 7)
        i.response.send_modal.assert_awaited_once()

    async def test_command(self):
        await Q.Quests.fill_cmd.callback(self.cog, i := MagicMock(guild=self.g, user=self.boss, response=self.inter().response), self.m)
        self.assertEqual(i.response.send_modal.await_args.args[0].custom_id, "questf:5:0:7")
        await Q.Quests.fill_cmd.callback(self.cog, i := MagicMock(guild=self.g, user=self.m, response=self.inter().response), self.boss)
        self.assertIn("⛔", i.response.send_message.await_args.args[0])

    async def test_custom_ids(self):
        """Кнопки и окна старых сообщений работают, новые переживают перезапуск."""
        self.cog.press, self.cog.save, self.cog.picked = AsyncMock(), AsyncMock(), AsyncMock()
        client = MagicMock()
        client.get_cog.return_value = self.cog
        for cid, want in (("quest:fill:5", ("fill", 5, "", None)), ("quest:fill:5:1", ("fill", 5, "1", None)), ("quest:do:5:two", ("do", 5, "two", None)),
                          ("quest:fill:5:1:77", ("fill", 5, "1", 77)), ("quest:other:5", ("other", 5, "", None))):
            match = Q.QuestButton.__discord_ui_compiled_template__.fullmatch(cid)
            b = await Q.QuestButton.from_custom_id(None, None, match)
            self.assertEqual(b.custom_id, cid)
            await b.callback(i := MagicMock(client=client))
            self.cog.press.assert_awaited_with(i, *want)
        p = await Q.QuestPick.from_custom_id(None, None, Q.QuestPick.__discord_ui_compiled_template__.fullmatch("questp:find:5"))
        p.item._values = [MagicMock(id=77)]
        await p.callback(i := MagicMock(client=client))
        self.cog.picked.assert_awaited_with(i, "find", 5, 77)
        for cid, want in (("questf:5:0", (5, 0, {"t:a": "1"}, None)), ("questf:5:2:77", (5, 2, {"t:a": "1"}, 77)), ("questf:5", None), ("questf:5:0:x", None)):
            self.cog.save.reset_mock()
            i = MagicMock(type=discord.InteractionType.modal_submit, data={"custom_id": cid, "components": [{"custom_id": "t:a", "value": "1"}]})
            await self.cog.on_interaction(i)
            self.cog.save.assert_awaited_once_with(i, *want) if want else self.cog.save.assert_not_awaited()


class Vacation(Base):
    """Кто в отпуске, того не ждём и не зовём; вернулся — снова в общем списке."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.role, self.row, self.old, self.ready = (person(u, n, self.g) for u, n in ((8, "По роли"), (9, "По сроку"), (10, "Срок вышел"), (11, "Готов")))
        self.all = [self.m, self.role, self.row, self.old, self.ready]
        REST.members = [self.role, self.ready]
        for uid, until in ((9, "2999-01-01T00:00:00+00:00"), (10, "2020-01-01T00:00:00+00:00")):
            self.bot.db.q("INSERT INTO vacations(guild_id, user_id, until) VALUES(5,?,?)", uid, until)
        self.bot.db.q("INSERT INTO vacations(guild_id, user_id, until) VALUES(6,7,'2999-01-01T00:00:00+00:00')")  # отпуск в другой семье
        for t in ("bank", "phone"):
            quest.put(self.bot.db, 5, 11, t, "1")

    async def test_lists(self):
        yes, no, vac = self.cog.split(self.g)
        self.assertEqual(([m.id for m in yes], [(m.id, n) for m, n in no], [m.id for m in vac]), ([11], [(7, 2), (10, 2)], [8, 9]))
        d = self.cog.board(self.g, (yes, no, vac))
        self.assertEqual((d["done"], d["total"], d["vacation"], d["left"]), (1, 3, 2, ["Петя", "Срок вышел"]))
        text = str(self.cog.panel(self.g).to_dict())
        self.assertIn("в отпуске: 2", text)
        self.assertNotIn("<@8>", text)
        await self.cog.press(i := self.inter(), "who", 5, "")
        fields = {f.name: f.value for f in i.followup.send.await_args.kwargs["embed"].fields}
        self.assertEqual(fields["🌙 В отпуске (2)"], "<@8>, <@9>")
        self.assertNotIn("<@8>", fields["⏳ Ещё не закончили (2)"])
        REST.members = []  # вернулся
        self.assertIn(8, [m.id for m, _ in self.cog.split(self.g)[1]])

    async def test_not_bothered(self):
        with patch("cogs.quests.asyncio.sleep", AsyncMock()):
            await self.cog.launch(self.g)
            for m in self.all:
                await self.cog.invite(self.g, m)
        self.assertEqual([bool(m.send.await_count) for m in self.all], [True, False, False, True, False])
        self.assertIn("В отпуске: 2", self.hr.send.await_args.kwargs["embed"].description)
        self.assertFalse(quest.state(self.bot.db, 5, 8)["told"])  # вернётся — приглашение ещё впереди

    async def test_loop_reminders(self):
        self.bot.db.gset(5, "quest:init", 1)
        self.bot.db.gset(5, "quest:told_all", 1)
        self.bot.db.gset(5, "role:leader", 1)
        self.bot.home_guilds, self.ch.name = [self.g], Q.NAME
        with patch("cogs.quests.asyncio.sleep", AsyncMock()):
            await Q.Quests.loop.coro(self.cog)
        self.assertEqual([m.send.await_count for m in self.all], [1, 0, 0, 1, 0])

    async def test_role_change_touches_panel(self):
        self.boards = True
        with patch.object(livepanel, "touch") as touch:
            for before, after, want in (([], [REST], 1), ([REST], [], 1), ([], [types.SimpleNamespace(id=99)], 0), ([REST], [REST], 0)):
                touch.reset_mock()
                await self.cog.on_member_update(MagicMock(roles=before), MagicMock(guild=self.g, roles=after))
                self.assertEqual(touch.call_count, want)


class Pictures(Base):
    """Картинки: на панели — без данных людей, скрытые пункты не доходят до того, кому их видеть нельзя."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.boards = True
        self.bot.db.gset(5, "panel:quest", 500)
        quest.save_tasks(self.bot.db, 5, [{"id": "bank", "q": "Счёт", "kind": "number", "need": True, "open": True},
                                          {"id": "home", "q": "Тайный адрес", "kind": "text", "open": False},
                                          {"id": "extra", "q": "О себе", "kind": "long", "open": True}])
        for t, v, k in (("bank", "4081777", "number"), ("home", "СЕКРЕТ", "text"), ("extra", "Очень длинно. " * 40, "long")):
            quest.put(self.bot.db, 5, 7, t, v, kind=k)

    def spy(self, name):
        """Подменить функцию рисования: запоминает, что ей дали."""
        got, real = [], getattr(panelart, name)

        def draw(look, d):
            got.append(d)
            return real(look, d)
        self.enterContext(patch.object(panelart, name, draw))
        return got

    async def test_hidden_never_drawn(self):
        """🔒 «видит руководство»: ни вопрос, ни ответ не попадают ни на картинку, ни в текст под ней — при всех трёх входах."""
        self.all.append(other := person(8, "Чужой", self.g))
        drawn = self.spy("person")

        async def button(who):
            await self.cog.picked(i := self.inter(who.id), "find", 5, 7)
            i.response.defer.assert_awaited_once()
            return i.edit_original_response.await_args.kwargs

        async def command(who):
            i = self.inter(who.id)
            i.user = who
            await Q.Quests.look.callback(self.cog, i, self.m)
            i.response.defer.assert_awaited_once_with(ephemeral=True)
            self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
            return i.followup.send.await_args.kwargs
        for way in (button, command):
            drawn.clear()
            kw = await way(other)
            seen = str(drawn) + str(kw["embed"].to_dict())
            self.assertEqual(len(drawn), 1)
            self.assertIn("4081777", seen)
            for secret in ("СЕКРЕТ", "Тайный адрес"):
                self.assertNotIn(secret, seen, way.__name__)
            self.assertIn("только руководство: 1", seen)
            drawn.clear()
            self.assertIn("СЕКРЕТ", str((await way(self.boss), drawn)[1]))  # кадрам — видно
        drawn.clear()
        await self.cog.press(i := self.inter(7), "mine", 5, "")
        self.assertIn("СЕКРЕТ", str(drawn))  # свои — целиком
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])

    async def test_numbers_under_picture(self):
        """Счёт с картинки не скопировать — под ней он текстом; что на картинке и так целиком, не повторяем."""
        await self.cog.press(i := self.inter(7), "mine", 5, "")
        kw = i.followup.send.await_args.kwargs
        self.assertEqual(kw["file"].filename, "person.jpg")
        fields = {f.name: f.value for f in kw["embed"].fields}
        self.assertEqual(fields["Счёт"], "`4081777`")
        self.assertEqual(set(fields), {"Счёт", "О себе"})  # короткий адрес виден на картинке, длинный рассказ на неё не влез
        self.boards = False
        await self.cog.press(i := self.inter(7), "mine", 5, "")
        self.assertNotIn("file", i.followup.send.await_args.kwargs)
        self.assertIn("СЕКРЕТ", str(i.followup.send.await_args.kwargs["embed"].to_dict()))

    async def test_panel(self):
        drawn = self.spy("quest")
        await self.cog.refresh(self.g)
        await self.cog.refresh(self.g)
        self.edit.assert_awaited_once()  # те же данные второй раз не рисуем и не шлём
        kw = self.edit.await_args.kwargs
        self.assertEqual(kw["attachments"][0].filename, "database.jpg")
        self.assertEqual((drawn[0]["done"], drawn[0]["total"]), (1, 1))
        self.assertEqual([n for n, _ in drawn[0]["fresh"]], ["Петя"])
        both = str(drawn) + str(kw["embed"].to_dict())
        for secret in ("4081777", "СЕКРЕТ", "Очень длинно"):
            self.assertNotIn(secret, both)  # канал видит вся семья — данных на панели нет
        self.all.append(person(8, "Новенький [555]", self.g))
        await self.cog.refresh(self.g)
        self.assertEqual(drawn[-1]["left"], ["Новенький"])
        self.assertNotIn("<@8>", str(self.edit.await_args.kwargs["embed"].to_dict()))  # список уже на картинке
        self.boards = False  # картинки выключили — старую убрать, текст полный
        await self.cog.refresh(self.g)
        kw = self.edit.await_args.kwargs
        self.assertEqual(kw["attachments"], [])
        self.assertIn("<@8>", str(kw["embed"].to_dict()))

    async def test_failed_edit_is_repeated(self):
        self.edit.side_effect = discord.HTTPException(MagicMock(status=500, reason="x"), "сбой")
        await self.cog.refresh(self.g)
        self.edit.side_effect = None
        await self.cog.refresh(self.g)
        self.assertEqual(self.edit.await_count, 2)

    async def test_deleted_panel_comes_back(self):
        self.edit.side_effect = discord.NotFound(MagicMock(status=404, reason="x"), "нет")
        await self.cog.refresh(self.g)
        self.bot.panel_once.assert_awaited_once()
        kw = await self.bot.panel_once.await_args.args[4]()
        self.assertEqual(self.ids(kw), [f"quest:{a}:5" for a in ("fill", "other", "find", "mine", "who")])
        self.assertEqual(kw["file"].filename, "database.jpg")
        self.assertEqual(self.bot.panel_once.await_args.kwargs["version"], Q.VERSION)

    async def test_who(self):
        drawn = self.spy("who")
        await self.cog.press(i := self.inter(7), "who", 5, "")
        kw = i.followup.send.await_args.kwargs
        self.assertEqual((drawn[0]["yes"], drawn[0]["no"], kw["embed"].fields), (["Петя"], [], []))
        self.assertNotIn("view", kw)
        self.all += [person(100 + n, f"Человек {n}", self.g) for n in range(20)]
        await self.cog.press(i := self.inter(50), "who", 5, "")
        self.assertIn("<@119>", str(i.followup.send.await_args.kwargs["embed"].to_dict()))  # на картинку все не влезли
        self.assertEqual(self.ids(i.followup.send.await_args.kwargs), ["quest:other:5"])

    async def test_changes_are_glued(self):
        with patch.object(livepanel, "touch") as touch:
            await self.cog.save(self.inter(), 5, 0, {"t:bank": "1", "t:home": "x", "t:extra": "y"})
            await self.drain()
        touch.assert_called_once_with(self.bot, self.g, "quest")
        self.edit.assert_not_awaited()


class Drawing(unittest.TestCase):
    """Картинки базы данных на неудобных данных (общая проверка на «плохих» данных — tests/test_livepanel)."""

    def texts(self, draw, data):
        """Всё, что функция написала на картинке."""
        out, real = [], ImageDraw.ImageDraw.text

        def text(d, xy, s, *a, **k):
            out.append(str(s))
            return real(d, xy, s, *a, **k)
        with patch.object(ImageDraw.ImageDraw, "text", text):
            self.assertEqual(draw({"home": True}, data)[:2], b"\xff\xd8")
        return out

    def test_no_boxes_instead_of_emoji(self):
        fire = "Артём 🔥 Ульянов"
        for draw, d in ((panelart.quest, {"done": 1, "total": 3, "left": [fire], "fresh": [(fire, "24.12 07:02")]}),
                        (panelart.who, {"yes": [fire], "no": [(fire, 1)], "vacation": [fire]}),
                        (panelart.person, {"name": fire, "rank": "🛡 Старший состав", "fields": [("Счёт 🏦", "1 🔥", "number")]})):
            said = "".join(self.texts(draw, d))
            self.assertIn("Артём Ульянов", said, draw.__name__)
            self.assertFalse([ch for ch in said if ord(ch) > 0x2190 and ch != "№"], draw.__name__)

    def test_names_are_whole(self):
        """Имя либо целиком, либо в «и ещё N»: обрубков нет, и людей ровно столько, сколько было."""
        names = [f"Анна-Мария Рождественская{chr(1072 + n % 32)}{chr(1072 + n // 32)}" for n in range(120)]
        for n in (1, 2, 5, 6, 7, 40, 120):
            lines = self.texts(panelart.quest, {"done": 0, "total": n, "left": names[:n]})
            shown = " ".join(s for s in lines if "Анна-Мария" in s)
            self.assertNotIn("…", shown)
            more = re.search(r"и ещё (\d+)", shown)
            self.assertEqual(shown.count("Анна-Мария") + (int(more[1]) if more else 0), n)

    def test_everybody_done_and_nobody(self):
        self.assertIn("Заполнили все до одного!", self.texts(panelart.quest, {"done": 4, "total": 4, "left": [], "vacation": 1}))
        self.assertIn("Пока некому заполнять", self.texts(panelart.quest, {"done": 0, "total": 0, "left": []}))

    def test_long_answer(self):
        """Длинный ответ — в две строки; whole() знает, что на картинке он не целиком."""
        long = "Работаю в МВД старшим лейтенантом и по вечерам на фарме. " * 5
        said = self.texts(panelart.person, {"name": "Лев", "fields": [("О себе", long, "long"), ("Счёт", "77", "number")]})
        self.assertEqual(sum("лейтенантом" in s or "фарме" in s for s in said), 2)
        for text, want in ((long, False), ("Работаю в МВД, по вечерам на фарме, в выходные катаю сборы, машину дам", True), ("137700, 104589", True),
                           ("Привет 🙂", False), ("Ы" * 150, False), ("", True)):
            self.assertIs(panelart.whole(text), want, text[:30])


class Site(unittest.TestCase):
    def run_as(self, uid, fn):
        async def go():
            bot, g = make_bot()
            quest.ensure(bot.db)
            bot.feature.side_effect = lambda gg, k: fam.feature(bot.db, 5, k)
            bot.situational.side_effect = lambda gg: fam.situational(bot.db, 5) or [("Вопрос 1", "п"), ("Вопрос 2", "п")]
            bot.ch.return_value = None
            bot.brand.side_effect = lambda gg, t: t
            bot.get_cog.side_effect = lambda n: None
            cog = w.Web(bot)
            async with TestClient(TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": uid, "n": "Я", "a": None, "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})

                async def post(what, csrf=w.csrf_of(sess), **data):
                    r = await c.post(f"/g/5/recruit/{what}", data={"csrf": csrf, **data}, allow_redirects=False)
                    return r.headers.get("Location", str(r.status))
                await fn(types.SimpleNamespace(c=c, post=post, bot=bot, db=bot.db, cog=cog))
        asyncio.run(go())

    def test_page_and_stages(self):
        async def fn(x):
            t = await (await x.c.get("/g/5?tab=recruit")).text()
            for part in ("Как человек попадает в семью", "Игровой банковский счёт", "Придумать вопросы с ИИ", "Что говорит бот"):
                self.assertIn(part, t)
            self.assertIn("saved", await x.post("stages", **{"s:quest": "1", "n:about_questions": "0", "n:exam_questions": "5",
                                                     "was:s:quest": "0", "was:s:exam": "1"}))  # какими были при открытии
            self.assertTrue(fam.feature(x.db, 5, "hr:quest"))
            self.assertFalse(fam.feature(x.db, 5, "hr:exam"))  # галочку сняли — этап выключен
            self.assertEqual(fam.number(x.db, 5, "about_questions"), 0)
            t = await (await x.c.get("/g/5?tab=recruit")).text()
            self.assertNotIn("<b>Экзамен</b>", t)
            self.assertIn("<b>Данные члена семьи</b>", t)
        self.run_as(LEAD, fn)

    def test_exam_questions(self):
        async def fn(x):
            n = lambda: x.db.one("SELECT COUNT(*) n FROM exam_questions WHERE guild_id=5")["n"]  # noqa: E731
            await x.c.get("/g/5?tab=recruit")
            was = n()
            self.assertIn("err", await x.post("q_save", q="Кто?", o0="а", o1="а", right="0"))
            self.assertIn("saved", await x.post("q_save", q="Кто <b>главный</b>?", o0="Вася", o1="", o2="Петя", right="2", topic="семья"))
            r = x.db.one("SELECT * FROM exam_questions ORDER BY id DESC LIMIT 1")
            self.assertEqual((json.loads(r["options"]), r["answer"], n()), (["Вася", "Петя"], 1, was + 1))
            self.assertIn("Кто &lt;b&gt;", await (await x.c.get("/g/5?tab=recruit")).text())
            await x.post(f"q_save?id={r['id']}", do="toggle")
            self.assertEqual(x.db.one("SELECT enabled FROM exam_questions WHERE id=?", r["id"])["enabled"], 0)
            x.db.q("INSERT INTO exam_questions(id, guild_id, question, options, answer) VALUES(9999, 6, 'чужой', '[]', 0)")
            self.assertIn("err", await x.post("q_save?id=9999", do="del"))  # чужая семья
            self.assertTrue(x.db.one("SELECT 1 FROM exam_questions WHERE id=9999"))
            for row in x.db.all("SELECT id FROM exam_questions WHERE guild_id=5"):
                await x.post(f"q_save?id={row['id']}", do="del")
            await x.c.get("/g/5?tab=recruit")
            self.assertEqual(n(), 0)  # удалили все — стандартные сами не возвращаются
        self.run_as(LEAD, fn)

    def test_quest_editor(self):
        async def fn(x):
            self.assertIn("err", await x.post("quest", q0="Настоящий номер карты", k0="number"))
            self.assertIn("saved", await x.post("quest", id0="bank", q0="Счёт", k0="number", n0="1", o0="1", q1="", q2="Побывать на сборе",
                                                k2="task", n2="1"))
            t = quest.tasks(x.db, 5)
            self.assertEqual([(a["q"], a["kind"], a["need"], a["open"]) for a in t],
                             [("Счёт", "number", True, True), ("Побывать на сборе", "task", True, False)])
            self.assertEqual(t[0]["id"], "bank")  # id сохраняется — ответы людей не теряются
        self.run_as(LEAD, fn)

    def test_application_form(self):
        from cogs.applications import ApplicationModal, form_fields

        async def fn(x):
            await x.post("form", **{"q:age_exp": "Сколько тебе лет?", "h:age_exp": "19", "q:reason": "", "q:online": "Онлайн",
                                    "about": "Кто ты | расскажи\nЗачем | честно"})
            self.assertEqual([f[1] for f in form_fields(x.db, 5)], ["Сколько тебе лет?", "Онлайн"])
            m = ApplicationModal(form_fields(x.db, 5))
            self.assertEqual([c.custom_id for c in m.children], ["nick", "static", "age_exp", "online"])
            self.assertEqual(fam.situational(x.db, 5)[0][0], "Кто ты")
        self.run_as(LEAD, fn)

    def test_ai_draft_needs_approval(self):
        async def fn(x):
            self.assertIn("err", await x.post("gen_exam", wish="x"))  # ИИ выключен
            ai = x.bot.ai_for.return_value
            ai.on = True
            ai.ask_json = AsyncMock(return_value={"questions": [
                {"q": "Что можно?", "options": ["Верно", "Нет", "Не", "Ни"]}, {"q": "Брак", "options": ["а", "а"]},
                {"q": "Что нельзя?", "options": ["Да", "Нет", "Не", "Ни"]}]})
            await x.c.get("/g/5?tab=recruit")
            was = x.db.one("SELECT COUNT(*) n FROM exam_questions")["n"]
            x.cog.rec_ts.clear()
            self.assertIn("saved", await x.post("gen_exam", wish="правила", count="2"))
            self.assertEqual(x.db.one("SELECT COUNT(*) n FROM exam_questions")["n"], was)  # пока только черновик
            t = await (await x.c.get("/g/5?tab=recruit")).text()
            self.assertIn("ИИ придумал", t)
            await x.post("draft", do="add", i="1")
            rows = x.db.all("SELECT question FROM exam_questions WHERE source='ai'")
            self.assertEqual([r["question"] for r in rows], ["Что нельзя?"])
            self.assertNotIn("ИИ придумал", await (await x.c.get("/g/5?tab=recruit")).text())
        self.run_as(LEAD, fn)

    def test_access(self):
        async def fn(x):
            self.assertIn("err", await x.post("quest", csrf="нет", q0="x"))
            self.assertIsNone(x.db.gget(5, quest.KEY))
        self.run_as(OWNER, fn)

        async def stranger(x):
            self.assertEqual(await x.post("quest", q0="x"), "/?no=family")
            self.assertIsNone(x.db.gget(5, quest.KEY))
        self.run_as(99, stranger)


if __name__ == "__main__":
    unittest.main()
