# -*- coding: utf-8 -*-
"""Остаток большого аудита, участок r4: поддержка, сборы, собеседования, база юриста, помощник сайта, казна. Без сети."""
import asyncio
import json
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import helpdesk, kb as kb_mod, legal
from core.db import DB
from tests.discord_stand import GID, fail
from tests.test_fix_d2 import InterviewQueue
from tests.test_medium_e2 import Money, People


def press(user, g, **kw):
    return MagicMock(user=user, guild=g, response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(), **kw)


class Support(unittest.TestCase):
    def site(self, fn, uid=None):
        from cogs import web as w
        from tests.test_web import LEAD, Pages

        async def run(c, bot, cog):
            sess = {"k": "s", "u": uid or LEAD, "n": "Человек", "e": int(time.time()) + 600}
            c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            self.user = MagicMock(send=AsyncMock())
            bot.get_user = MagicMock(return_value=self.user)
            await fn(c, bot, cog, w.csrf_of(sess))
        Pages().run_app(run)

    def ask(self, uid, manage=True):
        """Обращение с номером сервера 5 → (что ушло ИИ, строка в базе)."""
        got = {}

        async def fn(c, bot, cog, csrf):
            ai = MagicMock(on=True)
            ai.ask_json = AsyncMock(return_value={"answer": "ответ", "human": False})
            bot.ai_for = MagicMock(return_value=ai)
            cog.can_manage = MagicMock(return_value=manage)
            await c.post("/support", data={"csrf": csrf, "topic": "setup", "text": "какой у нас тариф?", "guild": "5"}, allow_redirects=False)
            got["ai"], got["row"] = ai.ask_json.await_args.args[1], bot.db.one("SELECT * FROM web_tickets")
        self.site(fn, uid)
        return got["ai"], got["row"]

    def test_stranger(self):
        """С-14: чужой семьи не видно; рядовому её тариф и проблемы не рассказываем."""
        from tests.test_web import LEAD, STRANGER
        text, row = self.ask(STRANGER)
        self.assertNotIn("СОСТОЯНИЕ СЕМЬИ", text)
        self.assertIsNone(row["guild_id"])
        text, row = self.ask(LEAD, manage=False)
        self.assertNotIn("СОСТОЯНИЕ СЕМЬИ", text)
        self.assertEqual(row["guild_id"], 5)
        self.assertIn("СОСТОЯНИЕ СЕМЬИ", self.ask(LEAD)[0])

    def test_answer(self):
        """С-124: длинный ответ влезает; не дошёл — это видно, и можно отправить ещё раз; второй раз не отвечаем."""
        from tests.test_web import LEAD

        async def fn(c, bot, cog, csrf):
            cog.owner_ids = MagicMock(return_value=[LEAD])
            jobs = []
            bot.spawn.side_effect = lambda coro, name=None: jobs.append(coro)
            cog.ensure_tickets()
            bot.db.q("INSERT INTO web_tickets(user_id, topic, text, ts, status) VALUES(77,'bug',?,1,'human')", "вопрос " * 400)

            async def post(**data):
                await c.post("/admin/ticket/1", data={"csrf": csrf, **data}, allow_redirects=False)
                while jobs:
                    await jobs.pop()
            self.user.send.side_effect = fail(403, 50007)
            await post(answer="о" * 1800)
            text = self.user.send.await_args.args[0]
            self.assertLessEqual(len(text), 2000)
            self.assertIn("о" * 1800, text)
            page = cog.tickets_block({"u": LEAD, "e": 1})
            self.assertIn("не дошло", page)
            self.assertIn("ещё раз", page)
            self.user.send.side_effect = None
            await post(do="resend")
            self.assertEqual(self.user.send.await_count, 2)
            self.assertNotIn("не дошло", cog.tickets_block({"u": LEAD, "e": 1}))
            await post(do="resend")
            await post(answer="другой")
            self.assertEqual(self.user.send.await_count, 2)
            self.assertEqual(bot.db.one("SELECT answer FROM web_tickets")["answer"], "о" * 1800)
        self.site(fn)

    def test_notify(self):
        """С-126: длинное обращение доходит до разработчика; сбой — пробуем ещё."""
        async def fn(c, bot, cog, csrf):
            cog.owner_ids = MagicMock(return_value=[1])
            cog.ensure_tickets()
            bot.db.q("INSERT INTO web_tickets(user_id, user_name, topic, text, ts, status, ai_answer) VALUES(77,'Имя','bug',?,1,'human',?)",
                     "т" * 3000, "и" * 1500)
            self.user.send.side_effect = [fail(500), None]
            with patch("core.webpub.NOTIFY_PAUSES", (0, 0, 0)):
                await cog.notify_ticket(1)
            self.assertEqual(self.user.send.await_count, 2)
            text = self.user.send.await_args.args[0]
            self.assertLessEqual(len(text), 2000)
            self.assertIn("/admin#t1", text)
            self.assertIn("целиком", text)
        self.site(fn)


class Gathers(unittest.TestCase):
    def setUp(self):
        from cogs import gatherings
        self.G, self.p = gatherings, People()
        self.bot, self.db = self.p.bot, self.p.bot.db
        self.bot.feature = MagicMock(return_value=True)
        self.cog = gatherings.Gatherings.__new__(gatherings.Gatherings)
        self.cog.bot = self.bot
        self.cog.gone = AsyncMock(return_value=False)
        self.msg = MagicMock(edit=AsyncMock(), reply=AsyncMock())
        self.ch = MagicMock(id=30)
        self.ch.get_partial_message.return_value = self.msg
        self.p.g.get_channel_or_thread.side_effect = {30: self.ch}.get
        self.bot.ch = MagicMock(return_value=None)  # канала сборов у семьи нет
        self.bot.get_guild = MagicMock(return_value=self.p.g)

    def event(self, shift, **kw):
        d = {"what": "@everyone капт", "when": "сейчас", "author": 1, "yes": [7], "maybe": [], "no": [], "ch": 30,
             "ts": int(time.time()) + shift, **kw}
        self.db.q("INSERT OR REPLACE INTO events(message_id, guild_id, data, created_at) VALUES(50,?,?,'x')", GID, json.dumps(d))

    def click(self, k):
        i = press(MagicMock(id=7), self.p.g, client=self.bot, message=MagicMock(id=50))
        asyncio.run(self.G.RsvpButton(k).callback(i))
        return i

    def test_late_click(self):
        """М-27: после отметки явки прогул не стереть, а кнопок на карточке больше нет."""
        for shift, kw in ((-60, {"checked": True}), (-3600, {})):
            self.event(shift, **kw)
            self.assertIn("уже прошёл", self.click("no").response.send_message.await_args.args[0])
            self.assertEqual(self.cog.data(50)["yes"], [7])
        self.event(600)
        self.click("no")
        self.assertEqual(self.cog.data(50)["no"], [7])
        self.event(-700, dm_reminded=True, reminded=True)
        asyncio.run(self.cog.tick.coro(self.cog))
        self.assertIsNone(self.msg.edit.await_args.kwargs["view"])

    def test_remind(self):
        """С-167, М-11: карточка в обычном чате — напоминание приходит туда же, и @everyone из текста никого не зовёт."""
        self.event(600, dm_reminded=True)
        asyncio.run(self.cog.tick.coro(self.cog))
        self.assertIn("начнётся", self.msg.reply.await_args.args[0])
        self.assertEqual(self.msg.reply.await_args.kwargs["allowed_mentions"].to_dict()["parse"], ["users"])


class Queue(InterviewQueue):
    def test_card_after_move(self):
        """М-69: перенёс бот — карточка в «заявках» перерисована."""
        cards = MagicMock(redraw=AsyncMock())
        self.f.bot.get_cog = MagicMock(side_effect=lambda n: cards if n == "Applications" else None)
        self.go((self.rec, self.r1), (self.a, self.wait))
        cards.redraw.assert_awaited_once_with(self.f.g, 1)

    def test_own_recruiter_busy(self):
        """С-101: рекрутёр взял двоих — второй ждёт, пока идёт разговор с первым."""
        self.f.bot.db.q("UPDATE applications SET status='taken', reviewer_id=1 WHERE user_id IN (2,3)")
        self.f.g.get_member.side_effect = {1: self.rec}.get
        self.r1.user_limit = 3
        self.go((self.rec, self.r1), (self.a, self.wait), (self.b, self.wait))
        self.assertIs(self.a.at, self.r1)
        self.assertIs(self.b.at, self.wait)


class Take(unittest.TestCase):
    def test_take(self):
        """М-69: чужую заявку берут только вторым нажатием, а собеседование не откатывается в «на рассмотрении»."""
        from cogs.applications import Applications
        p = People()
        r1, r2 = p.add(1, "recruiter"), p.add(2, "recruiter")
        cog = Applications.__new__(Applications)
        cog.bot, cog.redraw = p.bot, AsyncMock()
        cog.refresh_panel = cog.next_interview = MagicMock()
        p.bot.feature = MagicMock(return_value=False)
        p.bot.db.q("INSERT INTO applications(guild_id,user_id,status,reviewer_id,created_at) VALUES(?,9,'interview',1,'x')", GID)

        def row():
            return tuple(p.bot.db.one("SELECT status, reviewer_id FROM applications"))
        i = press(r2, p.g)
        asyncio.run(cog.act(i, "take", 1))
        self.assertEqual(row(), ("interview", 1))
        view = i.response.send_message.await_args.kwargs["view"]
        asyncio.run(view.children[0].callback(press(r2, p.g)))
        self.assertEqual(row(), ("interview", 2))
        cog.redraw.assert_awaited_once()
        late = press(r1, p.g)
        asyncio.run(cog.take_over(late, 1, 1))  # пока думал, заявку забрал другой
        self.assertEqual(row(), ("interview", 2))
        p.bot.db.q("UPDATE applications SET status='new', reviewer_id=NULL")
        with patch("cogs.applications.app_embed"), patch("cogs.applications.app_view"):
            asyncio.run(cog.act(press(r1, p.g), "take", 1))
        self.assertEqual(row(), ("taken", 1))


class Base(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.kb = kb_mod.KnowledgeBase(self.db)

    def test_long_paragraph(self):
        """С-150: документ одним абзацем делится на куски и не прячет остальные."""
        chunks = kb_mod.chunk_text("Кража карается штрафом. " * 1500)
        self.assertLessEqual(max(map(len, chunks)), 1400)
        self.assertTrue(all(c.endswith(".") for c in chunks))
        self.assertEqual("".join(kb_mod.chunk_text("а" * 5000)), "а" * 5000)
        self.kb.add(7, "Устав", None, "laws", "Кража карается штрафом. " * 1500, 1)
        text, sources, full = self.kb.context(7, "кража", max_chars=1000)
        self.assertFalse(full)
        self.assertIn("Кража", text)
        self.assertLessEqual(len(text), 1000)

    def test_index(self):
        """С-211: куски собираются в потоке; поменялся один закон — разбираем только его."""
        for n in range(3):
            self.kb.add(7, f"Закон {n}", None, "laws", f"Статья {n}. Кража. " * 50, 1)
        main, seen, real = threading.get_ident(), [], kb_mod.chunk_text

        def spy(text, *a):
            seen.append(threading.get_ident())
            return real(text, *a)
        with patch.object(kb_mod, "chunk_text", spy):
            asyncio.run(self.kb.prepare(7))
            self.assertEqual(len(seen), 4)  # три закона и правила семьи
            self.assertNotIn(main, seen)
            seen.clear()
            self.kb.replace(7, 2, "Статья 9. Поджог.", 1)
            asyncio.run(self.kb.prepare(7))
            self.assertEqual(len(seen), 1)
            self.assertIn("Поджог", self.kb.search(7, "поджог")[0]["text"])
            self.kb.delete(7, 2)
            self.assertFalse(self.kb.search(7, "поджог"))
            self.assertNotIn((7, 2), self.kb._parsed)

    def test_changed_while_building(self):
        """С-211: базу поправили, пока куски собирались, — старое не остаётся."""
        self.kb.add(7, "Закон", None, "laws", "Статья 1. Кража.", 1)
        real, once = self.kb._collect, []

        def collect(docs):
            out = real(docs)
            if not once:
                once.append(1)
                self.loop.call_soon_threadsafe(self.kb.replace, 7, 1, "Статья 1. Поджог.", 1)
                time.sleep(0.05)
            return out

        async def run():
            self.loop = asyncio.get_running_loop()
            await self.kb.prepare(7)
        with patch.object(self.kb, "_collect", collect):
            asyncio.run(run())
        self.assertIn("Поджог", self.kb.search(7, "поджог")[0]["text"])

    def test_template(self):
        """С-152: «скрины», «скажи», «все», «поиск» — не суд и не Следственный комитет."""
        for text, key in (("Составь исковое в Верховный суд, скрины приложу", "supreme"), ("скажи, как составить иск", "district"),
                          ("заявление в СК на сотрудника", "sk"), ("иск в ВС", "supreme"), ("все скрины есть, поиск идёт", None),
                          ("иски в районный суд", "district"), ("обращение в генпрокуратуру", "prosecutor")):
            self.assertEqual(legal.pick_template(text), key, text)


class Helper(unittest.TestCase):
    def test_all_names(self):
        """С-227: в базе помощника — все команды и модули, подробно — то, о чём спросили; тарифы тоже."""
        from core import family
        cmds = [(f"а{i:03}", "Описание команды, которое занимает место " * 2, False) for i in range(100)]
        cmds += [("форум вход", "Подключить форум", True), ("форум дело", "Дело форума", True), ("ранг", "Выдать ранг", True)]
        text = helpdesk.knowledge(None, cmds, "как подключить форум?")
        self.assertIn("/форум вход — Подключить форум", text)
        self.assertIn("ранг", text)
        for i in range(100):
            self.assertIn(f"/а{i:03}", text)
        for title, _acts in family.MODULES.values():
            self.assertIn(title, text)
        self.assertIn("Claude — самый умный", text)
        self.assertEqual(helpdesk.names_line(["бот статус", "бот копия", "ранг"]), "/бот: статус, копия; /ранг")


class Pay(Money):
    def test_second_salary(self):
        """С-89: пока зарплата ждёт второго человека, вторую не создать; уже заплатили — ждавшая не проводится."""
        both, one = [(self.cash, 500), (self.worker, 300)], [(self.worker, 300)]
        self.assertTrue(self.go(self.tr.payout(self.g, self.cash, both, "по ставкам", True)).startswith("🔐"))
        for who, pairs in ((self.cash, both), (self.boss, one)):
            self.assertIn("уже ждёт", self.go(self.tr.payout(self.g, who, pairs, "по ставкам", True)))
        self.assertIn("Выплачено", self.go(self.tr.payout(self.g, self.boss, one, "за ивент")))  # разовые — как раньше
        self.db.gset(GID, "salary:last", 12345)
        self.assertIn("уже провели", self.decide(self.boss))
        self.assertEqual(self.rows("out"), [300])

    def test_two_open_windows(self):
        """С-89: два окна «Выплатить рекрутёрам» за один период — деньги уходят один раз."""
        from cogs.recruit import RecruitPayView
        views = [RecruitPayView(None, 1, [(self.worker, 50)], 0, 1000 + n) for n in (1, 2)]
        for v in views:
            i = press(self.boss, self.g, client=self.bot)
            asyncio.run(v.children[0].callback(i))
        self.assertIn("уже провели", i.edit_original_response.await_args.kwargs["content"])
        self.assertEqual((self.rows("out"), self.db.gget(GID, "recruit:paid_ts")), ([50], "1001"))

    def test_car_history(self):
        """М-56: у машины 20 длинных записей — ответ влезает в сообщение."""
        self.db.q("INSERT INTO vehicles(guild_id, model, status) VALUES(?, 'BMW', 'ok')", GID)
        for _ in range(25):
            self.db.q("INSERT INTO vehicle_log(guild_id, vehicle_id, actor_id, action, details, ts) VALUES(?,1,1,'give',?,1)", GID, "передана " * 20)
        self.gar.gate = AsyncMock(return_value=True)
        i = press(self.boss, self.g)
        self.go(self.gar.c_hist.callback(self.gar, i, "1"))
        text = i.response.send_message.await_args.args[0]
        self.assertTrue(1000 < len(text) <= 2000, len(text))


class RoleMap(unittest.TestCase):
    def test_deputy(self):
        """С-42: заместитель через «Роли» не становится Главой и не снимает его."""
        from multidict import MultiDict

        from core.weblayout import LayoutPages
        p = People()
        dep = p.add(2, "deputy")
        roles = [p.roles["leader"], p.roles["deputy"]]
        for r in p.g.roles:
            r.permissions, r.position = discord.Permissions.none(), 1
        web = NS(bot=p.bot, server_roles=lambda g: roles)
        web.guard_map = lambda *a: LayoutPages.guard_map(web, *a)
        lead, own = (r.id for r in roles)
        form = MultiDict({"rids": f"{lead},{own}", f"lv:{lead}": "", f"lv:{own}": "leader"})
        out, no = LayoutPages.role_guard(web, p.g, dep.id, "rolemap", form)
        self.assertEqual((out[f"lv:{lead}"], out[f"lv:{own}"]), ("leader", "deputy"))
        self.assertTrue(no)


def load_tests(_loader, _tests, _pattern):
    """Только свои проверки: у InterviewQueue и Money, от которых берём подготовку, они уже идут в своих файлах."""
    suite = unittest.TestSuite()
    for cls in (Support, Gathers, Queue, Take, Base, Helper, Pay, RoleMap):
        suite.addTests(cls(n) for n in vars(cls) if n.startswith("test_"))
    return suite


if __name__ == "__main__":
    unittest.main()
