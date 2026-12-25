# -*- coding: utf-8 -*-
"""Остаток большого аудита: сайт, испытательный срок, подписки, «Проверка», перечни. Номер находки — в тесте."""
import asyncio
import time
import types
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import families
from cogs import server_setup as ss
from core import billing as B
from core import health, layout, listed
from core import family as fam
from core import payments as P
from core.db import DB
from core.plots import to_csv
from tests import test_medium_e2 as e2
from tests import test_medium_e3 as e3
from tests.test_fix_d1 import SiteCase
from tests.test_web import LEAD, form_state


class Site(SiteCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.csrf = self.login(LEAD)
        self.cog.announce = AsyncMock()

    async def post(self, path, **data):
        r = await self.c.post(path, data={"csrf": self.csrf, **data}, allow_redirects=False)
        return urllib.parse.unquote(r.headers.get("Location", ""))

    def test_csv_formula(self):
        """М-16: ник «=HYPERLINK(…)» в таблице для Excel — текст, а не формула."""
        self.assertIn("'=HYPERLINK", to_csv(["Ник"], [["=HYPERLINK(1)"]]).decode("utf-8"))

    async def test_waking(self):
        """М-51: бот ещё подключается — «запускается» и 503, а не «у тебя нет семей»."""
        self.bot.is_ready.return_value = False
        for path in ("/", "/g/5", "/me/5", "/admin"):
            r = await self.c.get(path, allow_redirects=False)
            self.assertEqual((r.status, r.headers.get("Refresh")), (503, "10"), path)
            self.assertIn("Бот запускается", await r.text())
        r = await self.c.post("/g/5/more", data={"csrf": self.csrf, "dues": "5к"}, allow_redirects=False)
        self.assertEqual((r.status, "Refresh" in r.headers), (503, False))
        self.assertIsNone(self.db.gget(5, "dues:amount"))
        self.assertEqual((await self.c.get("/health")).status, 200)
        self.bot.is_ready.return_value = True
        self.assertEqual((await self.c.get("/g/5")).status, 200)

    async def test_no_family_reason(self):
        """М-51: чужой или несуществующий сервер — с объяснением."""
        r = await self.c.get("/g/77")
        self.assertIn("такой семьи у бота нет", await r.text())

    async def test_bad_numbers(self):
        """М-52: испорченные номера в адресе — не 500."""
        for path in ("/g/5?tab=stats&u=" + "9" * 40, "/g/5?tab=journal&who=%C2%B2", "/g/5?tab=stats&u=%C2%B2"):
            self.assertEqual((await self.c.get(path)).status, 200, path)

    async def test_unschedule_honest(self):
        """М-52: «Отменено» — только если отменили."""
        self.db.q("CREATE TABLE IF NOT EXISTS scheduled(id INTEGER PRIMARY KEY, guild_id INTEGER, status TEXT, image TEXT)")
        for status in ("wait", "sent"):
            self.db.q("INSERT INTO scheduled(guild_id, status) VALUES(5, ?)", status)
        a, b = [r["id"] for r in self.db.all("SELECT id FROM scheduled ORDER BY id")]
        self.assertIn("err=Форма устарела", await self.post(f"/g/5/unschedule/{a}", csrf="нет"))
        self.assertIn("err=Отменять нечего", await self.post(f"/g/5/unschedule/{b}"))
        self.assertIn("saved=Отменено", await self.post(f"/g/5/unschedule/{a}"))
        self.assertEqual([r["status"] for r in self.db.all("SELECT status FROM scheduled ORDER BY id")], ["cancel", "sent"])

    async def test_image_mode_after_check(self):
        """М-52: картинка не подошла — и вид не поменялся."""
        import aiohttp
        fd = aiohttp.FormData()
        for k, v in (("csrf", self.csrf), ("mode", "thumb")):
            fd.add_field(k, v)
        fd.add_field("file", b"not a picture", filename="a.png", content_type="image/png")
        self.db.gset(5, "img:rules:mode", "image")
        r = await self.c.post("/g/5/img/rules", data=fd, allow_redirects=False)
        self.assertIn("err=", r.headers["Location"])
        self.assertEqual(self.db.gget(5, "img:rules:mode"), "image")

    def test_log_time(self):
        """С-51: метка времени из чата с невозможным числом не роняет журнал."""
        bad = "правка <t:999999999999999999:R> конец"
        self.assertIn("999999999999999999", self.cog.log_text(self.g, bad))
        self.assertIn("03:00", self.cog.log_text(self.g, "<t:0:R>"))

    async def test_form_whole_or_nothing(self):
        """С-96: ошибка в одном поле — остальные не записаны, и так и сказано."""
        loc = await self.post("/g/5/more", **{"dues": "5к", "sal:leader": "5кк", "rec:interview": "мусор"})
        self.assertIn("Ничего не сохранено", loc)
        self.assertEqual((self.db.gget(5, "dues:amount"), self.db.gget(5, "salary:leader")), (None, None))
        self.assertIn("saved=", await self.post("/g/5/more", **{"dues": "5к"}))
        self.assertEqual(self.db.gget(5, "dues:amount"), "5000")

    async def test_partial_is_told(self):
        """С-96: где откатить нельзя, сделанное видно и человеку, и в журнале."""
        with patch("core.ai.AI.probe", AsyncMock(return_value="ключ неверный")):
            loc = await self.post("/g/5/ai", **{"primary": "gemini", "k:groq": "gsk_x"})
        self.assertIn("saved=Сохранено: Основной ИИ", loc)
        self.assertIn("err=Остальное не сохранено", loc)
        self.cog.announce.assert_called_once()

    def test_modules_stale_form(self):
        """С-97: форма, открытая раньше, не возвращает чужие изменения и не выключает того, чего в ней не было."""
        page = self.cog.t_modules(self.g, {"k": "s", "u": LEAD, "e": 9e9})
        self.assertIn('name="was:m:garage"', page)
        data = form_state(self.db)
        data.update({k[4:]: "1" for k, v in data.items() if v == "1"})
        data["was:n:alone_min"] = data["n:alone_min"] = str(self.bot.num(self.g, "alone_min"))
        del data["was:m:garage"], data["m:garage"]          # модуля в той форме не было
        fam.set_module(self.db, 5, "forum", True)         # зам включил, пока форма открыта
        self.db.gset(5, "set:alone_min", 45)
        data.pop("m:jobs")                                # а это человек выключил сам
        out, err = self.cog.save_modules(self.g, data)
        self.assertEqual((len(out), err), (1, None), out)
        self.assertEqual([fam.module_on(self.db, 5, m) for m in ("forum", "garage", "jobs")], [True, True, False])
        self.assertEqual(fam.number(self.db, 5, "alone_min"), 45)


def srole(rid, name, pos):
    r = MagicMock(id=rid, position=pos, managed=False)
    r.name = name
    r.is_default.return_value = False
    return r


class Hints(unittest.TestCase):
    def setUp(self):
        self.bot = MagicMock(db=DB(":memory:"))
        self.g = MagicMock(id=5)
        self.g.guild.id = 5

    def sug(self, *names):
        self.g.roles = [srole(100 + i, n, 50 - i) for i, n in enumerate(names)]
        self.g.get_role.side_effect = {r.id: r for r in self.g.roles}.get
        return {k: r.name for k, r in families.suggestions(self.bot, self.g).items()}

    def test_whole_words(self):
        """С-48: «Замужем», «Главарь квеста», «Советник» — не руководство."""
        self.assertEqual(self.sug("Замужем 💍", "Главарь квеста", "Советник по моде"), {})
        self.assertEqual(self.sug("👑 Глава семьи", "Зам. главы", "★Совет семьи★", "〔Рекрутёр〕", "Член семьи"),
                         {"leader": "👑 Глава семьи", "deputy": "Зам. главы", "council": "★Совет семьи★",
                          "recruiter": "〔Рекрутёр〕", "member": "Член семьи"})
        self.assertEqual(self.sug("Заместитель"), {"deputy": "Заместитель"})

    def test_live_role_kept(self):
        """С-48: рабочую роль, созданную ботом, на похожую не меняем."""
        self.bot.db.gset(5, "role:deputy", 101)
        self.assertNotIn("deputy", self.sug("Зам по вайбу", "🎖 Заместитель"))
        self.bot.db.gset(5, "role:deputy", 999)  # роли больше нет — подсказать можно
        self.assertEqual(self.sug("Зам по вайбу")["deputy"], "Зам по вайбу")


class Term(e2.Mentors):
    """Испытательный срок и роли, которые сменили мимо бота."""

    def close(self, rid, *keys):
        self.nb.roles = [self.p.roles[k] for k in keys]
        self.bot.db.q("UPDATE mentorships SET thread_id=60 WHERE id=?", rid)

    def test_role_refused(self):
        """С-155: Discord не дал роль — срок остаётся открытым, человеку сказано почему."""
        rid = self.term(asked=1)
        self.bot.set_rank = AsyncMock(side_effect=e2.fail(403))
        i = e2.press(self.boss, self.g)
        asyncio.run(self.cog.decide(i, rid, "promote"))
        self.assertEqual(self.row(rid)["status"], "active")
        self.assertIn("не вышло", i.said[-1])
        self.cog.ask = AsyncMock()
        asyncio.run(self.cog.term_over(self.g, self.row(rid)))
        self.assertEqual(self.row(rid)["status"], "active")
        self.assertIn("Автоперевод не сработал", " ".join(self.cog.ask.await_args.args[3]))

    def test_only_newbies(self):
        """С-34: срок и наставник — только новичку; гостя и Главу так в семью не принять и не исключить."""
        guest = self.p.add(20)
        for who in (guest, self.boss, self.tutor):
            said = asyncio.run(self.cog.set_mentor(self.g, who, self.rec, self.rec, anyone=True))
            self.assertIn("не новичок", said)
        self.assertEqual(self.bot.db.all("SELECT * FROM mentorships"), [])

    def test_not_own_term(self):
        """С-34: свой срок сам себе не закрывают, даже если дали должность наставника."""
        self.p.roles["mentor"].members.append(self.nb)
        self.nb.roles = [self.p.roles["newbie"], self.p.roles["mentor"]]
        rid = self.term(asked=1, mentor_id=7)
        self.bot.set_rank = AsyncMock()
        asyncio.run(self.cog.decide(e2.press(self.nb, self.g), rid, "promote"))
        self.bot.set_rank.assert_not_awaited()

    def test_changed_by_hand(self):
        """С-79: роль сменили руками — срок закрывается, ранг не понижаем и не возвращаем."""
        self.bot.set_rank, self.bot.expel = AsyncMock(), AsyncMock()
        for keys, status in ((["senior"], "done"), (["newbie", "senior"], "done"), (["member"], "done"), ([], "left")):
            for how in ("loop", "promote", "fail"):
                rid = self.term(asked=1)
                self.close(rid, *keys)
                if how == "loop":
                    asyncio.run(self.cog.term_over(self.g, self.row(rid)))
                else:
                    i = e2.press(self.boss, self.g)
                    asyncio.run(self.cog.decide(i, rid, how))
                    self.assertIn("срок закрыт", i.said[-1])
                self.assertEqual(self.row(rid)["status"], status, (keys, how))
        self.bot.set_rank.assert_not_awaited()
        self.bot.expel.assert_not_awaited()

    def test_event(self):
        """С-79: роль сняли — ждём, не выдадут ли следом другую; вернули — срок идёт дальше."""
        rid, jobs = self.term(), []
        self.bot.is_family = MagicMock(return_value=True)
        self.bot.spawn = MagicMock(side_effect=lambda coro, name=None: jobs.append(coro))
        before = MagicMock(spec=discord.Member, id=7, roles=[self.p.roles["newbie"]])
        self.nb.roles = []
        with patch("cogs.mentorship.SETTLE_SEC", 0):
            asyncio.run(self.cog.on_member_update(before, self.nb))
            self.nb.roles = [self.p.roles["newbie"]]
            asyncio.run(jobs.pop())
            self.assertEqual(self.row(rid)["status"], "active")
            self.nb.roles = []
            asyncio.run(self.cog.on_member_update(before, self.nb))
            self.nb.roles = [self.p.roles["senior"]]
            asyncio.run(jobs.pop())
        self.assertEqual(self.row(rid)["status"], "done")
        asyncio.run(self.cog.on_member_update(before, self.nb))
        self.assertEqual(jobs, [])  # срока уже нет


for _n in [n for n in dir(e2.Mentors) if n.startswith("test_")]:  # чужие тесты второй раз не гоняем
    setattr(Term, _n, None)


class Money(e3.Billing):
    def test_paid_while_telling(self):
        """М-36: пока пишем первой семье, вторая оплатила — её подписку не снимаем и «закончился» не пишем."""
        from cogs.billing import Billing as Cog
        db = e3.mkdb()
        old = int(time.time()) - 90 * B.DAY
        for g in (1, 2):
            B.grant(db, g, "plus", 30, at=old)
        c = Cog.__new__(Cog)
        c.bot = MagicMock(db=db, home_id=99, _ai_cache={})
        c.bot.get_guild.side_effect = lambda i: types.SimpleNamespace(id=i)
        told = []

        async def tell(g, text):
            told.append(g.id)
            B.grant(db, 3 - g.id, "pro", 30)
        c.tell = tell
        asyncio.run(c.loop.coro(c))
        self.assertEqual(len(told), 1)
        self.assertEqual(B.tier_of(db, 3 - told[0]), "pro")

    def test_end_returns_forever_plan(self):
        """М-36 и С-62 вместе: под «Про» был «Плюс навсегда» — семье говорим о нём; оплатила заново — молчим."""
        from cogs.billing import Billing as Cog
        db = e3.mkdb()
        old = int(time.time()) - 90 * B.DAY
        for g in (1, 2):
            B.grant(db, g, "plus", 0, at=old)
            B.grant(db, g, "pro", 30, at=old)
        B.grant(db, 3, "plus", 30, at=old)
        c = Cog.__new__(Cog)
        c.bot = MagicMock(db=db, home_id=99, _ai_cache={})
        c.bot.get_guild.side_effect = lambda i: types.SimpleNamespace(id=i)
        told = {}

        async def tell(g, text):
            told[g.id] = text
            if len(told) == 1:
                B.grant(db, 3 - g.id, "pro", 30)  # пока пишем первой, вторая продлила
        c.tell = tell
        asyncio.run(c.loop.coro(c))
        self.assertEqual(len(told), 2)
        self.assertIn("навсегда", next(iter(told.values())))
        self.assertIn("на бесплатном", told[3])
        self.assertEqual(sorted(B.tier_of(db, i) for i in (1, 2, 3)), ["free", "plus", "pro"])

    def test_late_payment(self):
        """С-122: бот лежал больше суток или способ выключили — оплаченное всё равно зачисляется."""
        db = e3.mkdb()
        o = self.order(db)
        db.q("UPDATE pay_orders SET created=created-90000 WHERE id=?", o["id"])
        db.set("bill:fake:on", "0")
        self.assertIsNone(P.provider(db, "fake"))  # новых заказов нет
        e3.FakePay.state = {"status": "open"}
        for o, res in asyncio.run(P.check_all(db, P.open_orders(db))):
            P.settle(db, o, res)
        self.assertEqual(P.open_orders(db), [])  # старый — не каждую минуту
        self.assertEqual(len(P.open_orders(db, waiting=True)), 1)
        db.q("UPDATE pay_orders SET checked=checked-3601")
        e3.FakePay.state = {"status": "paid", "amount": o["amount"], "currency": "RUB"}
        for o, res in asyncio.run(P.check_all(db, P.open_orders(db))):
            self.assertIsNotNone(P.settle(db, o, res))
        self.assertEqual(B.tier_of(db, 1), "plus")


for _n in [n for n in dir(e3.Billing) if n.startswith("test_")]:
    setattr(Money, _n, None)


class NotNeeded(unittest.TestCase):
    """С-234: «не нужно» — не пропажа."""

    def setUp(self):
        self.bot = MagicMock(db=DB(":memory:"))
        self.bot.is_home.return_value = True
        self.bot.kb.gids.return_value = (0, 5)
        self.bot.role.side_effect = lambda g, k: None if layout.role_off(self.bot.db, g, k) else MagicMock()
        self.bot.ch.side_effect = lambda g, k: None if k == "chronicle" else MagicMock(mention="#к")
        self.bot.feature.return_value = True
        self.g = MagicMock(id=5)
        self.g.guild.id = 5
        self.bot.db.gset(5, "role:leader", 1)
        self.ci = next(i for i, c in enumerate(ss.CH_CATS) if any(k == "chronicle" for _, k, *_ in c["channels"]))

    def test_health(self):
        with patch.object(ss, "audit", return_value=([], False)), patch.object(layout, "gives_power", return_value=False):
            text = lambda: " ".join(i.text for i in health.check(self.bot, self.g))  # noqa: E731
            self.assertIn("Нет каналов (1)", text())
            self.bot.db.gset(5, "choff:chronicle", 1)
            self.bot.db.gset(5, "roleoff:diplomat", 1)
            self.assertIn("Все каналы на месте", text())
            self.assertIn("Все роли семьи на месте", text())

    def test_wizard_channels(self):
        self.assertIn("бот создаст", ss.render_chmap(self.bot, self.g, self.ci))
        self.bot.db.gset(5, "choff:chronicle", 1)
        self.assertNotIn("бот создаст", ss.render_chmap(self.bot, self.g, self.ci))
        self.assertIn("не нужен", ss.render_chmap(self.bot, self.g, self.ci))

        async def go():
            v = ss.ChanMapView(self.bot, self.g, self.ci)
            b = next(x for x in v.children if "Вернуть" in str(getattr(x, "label", "")))
            with patch.object(ss, "can_manage", return_value=True):
                await b.callback(MagicMock(client=self.bot, guild=self.g, response=AsyncMock()))
        asyncio.run(go())
        self.assertFalse(layout.chan_off(self.bot.db, 5, "chronicle"))


class Twice(unittest.TestCase):
    def test_two_fines(self):
        """С-67: два разных штрафа одному — оба; точный повтор — один."""
        find = lambda a: [types.SimpleNamespace(id=2)]  # noqa: E731
        a, b = ({"type": "fine_add", "user": 2, "amount": n, "reason": r} for n, r in (("10к", "мат"), ("20к", "прогул")))
        plan = listed.expand([a, b, dict(a)], "", MagicMock(), [], find)
        self.assertEqual([x["amount"] for x in plan], ["10к", "20к"])
        rank = {"type": "rank", "user": 2, "rank": "member"}
        self.assertEqual(len(listed.expand([rank, {**rank, "reason": "x"}], "", MagicMock(), [], find)), 1)


if __name__ == "__main__":
    unittest.main()
