# -*- coding: utf-8 -*-
"""Анкета новичка (core/quest, cogs/quests) и вкладка «Набор» (core/webrecruit)."""
import asyncio
import json
import os
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from core import family as fam, quest  # noqa: E402
from core.db import DB  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402

NEW = types.SimpleNamespace(id=1, name="Новичок", members=[], mention="@new")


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


class Flow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from cogs.quests import Quests
        bot = self.bot = MagicMock(db=DB(":memory:"))
        quest.ensure(bot.db)
        bot.feature.return_value = bot.is_family.return_value = bot.in_family.return_value = bot.has.return_value = True
        bot.role.side_effect = lambda g, k: NEW if k == "newbie" else None
        bot.embed.side_effect = lambda t=None, d=None, c=None, g=None: discord.Embed(title=t, description=d)
        bot.rank_name.return_value = "Новичок"
        bot.log, bot.panel_once = AsyncMock(), AsyncMock()
        self.jobs = []
        bot.spawn.side_effect = lambda c, name=None: self.jobs.append(c)
        self.ch, self.hr = MagicMock(mention="#анкета"), MagicMock()
        for c in (self.ch, self.hr):
            c.send = AsyncMock(return_value=MagicMock(id=500))
            c.get_partial_message.return_value = MagicMock(edit=AsyncMock(), delete=AsyncMock())
        bot.ch.side_effect = lambda g, k: {"quest": self.ch, "hrlog": self.hr}.get(k)
        self.g = MagicMock(spec=discord.Guild, id=5)
        self.m = MagicMock(id=7, bot=False, mention="<@7>", display_name="Петя", guild=self.g, roles=[NEW], send=AsyncMock())
        self.m.display_avatar.url = "https://cdn.discordapp.com/a.png"
        self.g.get_member.side_effect = lambda u: self.m if u == 7 else MagicMock(id=u, mention=f"<@{u}>")
        bot.get_guild.return_value = self.g
        NEW.members = [self.m]
        bot.family_members.side_effect = lambda g: self.all
        self.all = [self.m]
        self.cog = Quests.__new__(Quests)
        self.cog.bot, self.cog.locks = bot, {}

    def inter(self, uid=7):
        i = MagicMock(guild=self.g)
        i.user.id = uid
        for k in ("send_message", "send_modal", "edit_message"):
            setattr(i.response, k, AsyncMock())
        return i

    async def drain(self):
        while self.jobs:
            await self.jobs.pop(0)

    async def test_fill_by_steps(self):
        i = self.inter()
        await self.cog.press(i, "fill", 5, "0")
        modal = i.response.send_modal.await_args.args[0]
        self.assertEqual([c.custom_id for c in modal.children], ["t:bank", "t:phone", "t:alts", "t:extra"])
        self.assertEqual([c.required for c in modal.children], [True, True, False, False])
        i = self.inter()
        await self.cog.save(i, 5, 0, {"t:bank": " ", "t:phone": "555111", "t:alts": "", "t:extra": "Люблю гонки"})
        self.assertIn("обязательное", i.response.send_message.await_args.kwargs["embed"].description)
        self.assertEqual([t["id"] for t in quest.missing(self.bot.db, 5, 7)], ["bank"])  # остальное сохранилось
        await self.drain()
        self.bot.log.assert_not_awaited()
        self.ch.send.assert_not_awaited()  # данные в канал не выкладываем
        self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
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
        boss = self.inter(1)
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
        old = MagicMock(id=8, bot=False, mention="<@8>", display_name="Старый", guild=self.g, roles=[], send=AsyncMock())
        ready = MagicMock(id=9, bot=False, mention="<@9>", display_name="Готов", guild=self.g, roles=[], send=AsyncMock())
        self.all = [self.m, old, ready]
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
        see = lambda uid, staff: (self.bot.has.configure_mock(return_value=staff),  # noqa: E731
                                  str(self.cog.person(self.g, self.m, MagicMock(id=uid)).to_dict()))[1]
        self.assertIn("777", see(50, False))
        self.assertNotIn("СЕКРЕТ", see(50, False))
        self.assertIn("видит только руководство: 1", see(50, False))
        self.assertIn("СЕКРЕТ", see(50, True))
        self.assertIn("СЕКРЕТ", see(7, False))  # свои данные человек видит целиком

    async def test_rename_only_our_old_name(self):
        from cogs import quests
        self.ch.edit = AsyncMock()
        for name, n in (("наша-база", 0), (quests.NAME, 0), (quests.OLD_NAME, 1)):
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
            self.assertIn("saved", await x.post("stages", **{"s:quest": "1", "n:about_questions": "0", "n:exam_questions": "5"}))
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
            self.assertEqual(await x.post("quest", q0="x"), "/")
            self.assertIsNone(x.db.gget(5, quest.KEY))
        self.run_as(99, stranger)


if __name__ == "__main__":
    unittest.main()
