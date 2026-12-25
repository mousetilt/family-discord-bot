# -*- coding: utf-8 -*-
"""Разбор исправлений «сайт, деньги, кадры»: двойные выплаты и оплаты, письма разработчику, сроки новичков, «Набор»."""
import asyncio
import datetime as dt
import re
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import billing as B
from core import payments as P
from core.botcore import now
from core.family import action_on, set_action
from tests import test_audit_r4 as r4
from tests import test_medium_e2 as e2
from tests import test_medium_e3 as e3
from tests import test_rest1 as rest1


class Salary(unittest.TestCase):
    setUp, go, rows = r4.Pay.setUp, r4.Pay.go, r4.Pay.rows

    def test_two_cards(self):
        """С-89: две карточки «Выполнить» построены до выплаты — деньги уходят один раз."""
        from cogs.assistant import Assistant
        ai = Assistant.__new__(Assistant)
        ai.bot = self.bot
        get = self.bot.get_cog
        with patch.object(self.bot, "get_cog", lambda n: self.tr if n == "Treasury" else get(n)), \
                patch.object(self.tr, "payroll", return_value=[(self.worker, 300)]), \
                patch.object(self.tr, "why_not", return_value=None):
            one, two = (ai.pin(self.g, [{"type": "salary_ranks"}])[0] for _ in range(2))
            self.assertIn("Выплачено", self.go(self.tr.speech(self.g, self.boss, one)))
            self.assertIn("уже провели", self.go(self.tr.speech(self.g, self.boss, two)))
        self.assertEqual(self.rows("out"), [300])


class Payments(unittest.TestCase):
    setUp, order = e3.Billing.setUp, e3.Billing.order

    def paid(self, db, o):
        e3.FakePay.state = {"status": "paid", "amount": o["amount"], "currency": "RUB"}
        return [P.settle(db, q, res) for q, res in asyncio.run(P.check_all(db, P.open_orders(db)))]

    def manual(self, db, o, months=1):
        return B.apply_payment(db, "manual", f"once{months}", 1, "plus", months, o["amount"], "RUB")

    def test_manual_then_checked(self):
        """С-122: оплатили счёт, ключи удалили, владелец зачислил вручную — после возврата ключей второго срока нет."""
        db = e3.mkdb()
        o = self.order(db)
        P.set_conf(db, "fake", None)
        self.manual(db, o)
        until = B.row(db, 1)["until"]
        P.set_conf(db, "fake", {"token": "good", "test": False})
        self.assertEqual(self.paid(db, o), [None])
        self.assertEqual((B.row(db, 1)["until"], P.order(db, o["id"])["status"]), (until, "byhand"))
        self.assertTrue(P.by_owner(P.order(db, o["id"])))  # другие деньги — владелец зачтёт кнопкой

    def test_manual_form_closes(self):
        """Ручная оплата закрывает открытые счета на тот же тариф и срок; чужой срок не трогает."""
        from core.webbilling import BillingPages
        db = e3.mkdb()
        o, other = self.order(db), self.order(db, tier="pro")
        P.set_conf(db, "fake", None)  # ключ убрали: спросить сервис об этих счетах уже нельзя
        web = MagicMock(bot=MagicMock(db=db))
        web.pick_gid.return_value = 1
        web.guild_label.return_value = "Семья"
        data = {"tier": "plus", "currency": "RUB", "months": "1", "amount": "249", "once": "1"}
        said = asyncio.run(BillingPages.bill_payment(web, data, {"u": 5}))
        self.assertIn("Закрыл неоплаченных счетов: 1", said)
        self.assertEqual([P.order(db, x["id"])["status"] for x in (o, other)], ["byhand", "open"])

    def test_live_order_after_manual(self):
        """Живой счёт ручная оплата не закрывает: оплатили и его — второй раз не зачислено, владельцу одно письмо."""
        from cogs.billing import Billing
        from core.webbilling import BillingPages
        for months in ("1", "3"):
            db = e3.mkdb()
            o = self.order(db)
            web = MagicMock(bot=MagicMock(db=db))
            web.pick_gid.return_value, web.guild_label.return_value = 1, "Семья"
            data = {"tier": "plus", "currency": "RUB", "months": months, "amount": "249", "once": "1"}
            said = asyncio.run(BillingPages.bill_payment(web, data, {"u": 5}))
            self.assertNotIn("Закрыл", said)
            self.assertEqual("напишу тебе" in said, months == "1")
            self.assertEqual(P.order(db, o["id"])["status"], "open")
            until = B.row(db, 1)["until"]
            e3.FakePay.state = {"status": "paid", "amount": o["amount"], "currency": "RUB"}
            c = Billing.__new__(Billing)
            c.bot, c.refused, c.tell_owners, c.paid = MagicMock(db=db, home_id=99), {}, AsyncMock(), AsyncMock()
            for _ in range(2):
                asyncio.run(Billing.pay_loop.coro(c))
            self.assertEqual((P.order(db, o["id"])["status"], B.row(db, 1)["until"]), ("byhand", until))
            c.tell_owners.assert_awaited_once()
            self.assertIn("Второй раз НЕ выдал", c.tell_owners.await_args.args[0])
            c.paid.assert_not_awaited()

    def test_button_for_old_open(self):
        """«Зачесть» есть и у открытого счёта старше суток, свежий ждёт сервис."""
        from core.webbilling import BillingPages
        db = e3.mkdb()
        o = self.order(db)
        web = MagicMock(bot=MagicMock(db=db))
        web.guild_label.return_value = "Семья"
        with self.assertRaises(ValueError):
            asyncio.run(BillingPages.bill_order(web, {"oid": str(o["id"])}, {}))
        self.assertNotIn("Зачесть", BillingPages.orders_block(web))
        db.q("UPDATE pay_orders SET created=created-90000 WHERE id=?", o["id"])
        for _ in range(21):  # новые заказы не выталкивают незакрытый старый из списка
            P.create_order(db, 2, 5, B.quote(db, 2, "plus", 1, "RUB"), "fake")
        self.assertIn(f'value="{o["id"]}"', BillingPages.orders_block(web))
        self.assertIn("зачтён", asyncio.run(BillingPages.bill_order(web, {"oid": str(o["id"])}, {})))
        self.assertEqual(B.tier_of(db, 1), "plus")

    def test_promo_not_held_by_dead_invoice(self):
        """Ключи удалены — счёт не проверить: код занят не дольше жизни счёта."""
        db = e3.mkdb()
        B.create_promo(db, "SALE", "percent", 20, max_uses=1)
        o = self.order(db)
        db.q("UPDATE pay_orders SET promo='SALE' WHERE id=?", o["id"])
        P.set_conf(db, "fake", None)
        self.assertIsNotNone(P.promo_busy(db, 2, "SALE"))  # счёт ещё может быть жив
        db.q("UPDATE pay_orders SET created=created-4000 WHERE id=?", o["id"])
        self.assertIsNone(P.promo_busy(db, 2, "SALE"))
        P.set_conf(db, "fake", {"token": "good", "test": False})
        self.assertIsNotNone(P.promo_busy(db, 2, "SALE"))  # проверить есть чем — ждём ответа сервиса


class Tickets(unittest.TestCase):
    def send(self, fail):
        """Двум владельцам; fail(uid, попытка) — что ответить. → кто когда получал: [(uid, секунда)]."""
        from core.webpub import DM_CLOSED, PublicPages
        clock, calls = [0], []

        async def sleep(sec):
            clock[0] += sec

        async def dm(uid, text):
            calls.append((uid, clock[0]))
            why = fail(uid, sum(u == uid for u, _ in calls))
            return DM_CLOSED if why == "closed" else why
        web = MagicMock(dm=dm)
        web.owner_ids.return_value = [1, 2]
        web.base_url.return_value = "https://x"
        web.bot.db.one.return_value = {"guild_id": 0, "topic": "bug", "user_id": 5, "user_name": "a", "ai_answer": None, "text": "t"}
        with patch("core.webpub.asyncio.sleep", sleep):
            asyncio.run(PublicPages.notify_ticket(web, 1))
        return calls

    def test_second_owner_at_once(self):
        self.assertEqual(self.send(lambda u, n: "closed" if u == 1 else None), [(1, 0), (2, 0)])
        self.assertEqual(self.send(lambda u, n: "сбой" if u == 1 and n < 3 else None), [(1, 0), (2, 0), (1, 60), (1, 660)])


class Terms(unittest.TestCase):
    setUp, term, row = e2.Mentors.setUp, e2.Mentors.term, e2.Mentors.row

    def update(self, before, after):
        """Смена ролей → задачи, которые она запустила, выполнены."""
        jobs = []
        self.bot.is_family = MagicMock(return_value=True)
        self.bot.spawn = MagicMock(side_effect=lambda c, name=None: jobs.append(c))
        b = MagicMock(spec=discord.Member, id=7, roles=before)
        self.nb.roles = after
        with patch("cogs.mentorship.SETTLE_SEC", 0):
            asyncio.run(self.cog.on_member_update(b, self.nb))
            for job in jobs:
                asyncio.run(job)

    def test_role_taken_and_returned(self):
        """Срок без ветки закрылся — кадры об этом узнают; вернули роль — идёт дальше с прежними датами."""
        rid, newbie = self.term(due=5), self.p.roles["newbie"]
        due = self.row(rid)["due_at"]
        self.update([newbie], [])
        self.assertEqual(self.row(rid)["status"], "left")
        self.assertIn("сняли вручную", self.bot.log.await_args.args[1])
        self.assertEqual(self.bot.log.await_args.args[2], "hrlog")
        self.update([], [newbie])
        self.assertEqual((self.row(rid)["status"], self.row(rid)["due_at"], self.row(rid)["closed_at"]), ("active", due, None))

    def test_no_reopen(self):
        """Старый закрытый и уже начатый ботом срок не трогаем."""
        newbie = self.p.roles["newbie"]
        old = self.term(status="left", closed_at=(now() - dt.timedelta(days=31)).isoformat())
        self.update([], [newbie])
        self.assertEqual(self.row(old)["status"], "left")
        fresh = self.term(status="left", closed_at=now().isoformat())
        mine = self.term(due=5)
        self.update([], [newbie])
        self.assertEqual([self.row(i)["status"] for i in (fresh, mine)], ["left", "active"])

    def test_left_server_and_returned(self):
        """Ушёл с сервера и вернулся: роль выдали руками — срок новый, с сегодняшнего дня; прежний не оживает."""
        newbie = self.p.roles["newbie"]
        for before in ("ушёл новичком", "сначала сняли роль"):
            self.bot.db.q("DELETE FROM mentorships")
            self.nb.roles = [newbie]
            rid = self.term(days=10, due=-3)
            if before != "ушёл новичком":
                self.update([newbie], [])
                self.assertEqual(self.row(rid)["role_off"], 1)
            asyncio.run(self.cog.on_member_remove(self.nb))
            self.assertEqual((self.row(rid)["status"], self.row(rid)["role_off"]), ("left", 0))
            self.bot.db.q("UPDATE mentorships SET closed_at=? WHERE id=?", (now() - dt.timedelta(days=9)).isoformat(), rid)
            self.update([], [newbie])
            self.assertEqual(self.row(rid)["status"], "left", before)
            fresh = self.bot.db.one("SELECT * FROM mentorships WHERE status='active'")
            self.assertGreater(fresh["id"], rid)
            self.assertLess(abs((now() - dt.datetime.fromisoformat(fresh["started_at"])).total_seconds()), 60)
            self.assertGreater(dt.datetime.fromisoformat(fresh["due_at"]), now() + dt.timedelta(days=1))
            self.assertIn("новый испытательный срок", self.bot.log.await_args.args[1])

    def test_asked_twice_and_promoted(self):
        """Спросили уже дважды, а роль сменили без бота — срок закрывается, а не висит вечно."""
        rid = self.term(asked=1, asks=2, asked_ts=1)
        self.bot.feature = MagicMock(return_value=False)  # автоперевод выключен
        self.nb.roles = [self.p.roles["senior"]]
        asyncio.run(self.cog.still_waiting(self.g, self.row(rid)))
        self.assertEqual(self.row(rid)["status"], "done")


class Recruit(rest1.Site):
    async def test_stale_stages(self):
        """С-97: вкладка «Набор» открыта давно — сохранение без правок не откатывает чужие этапы и числа."""
        self.bot.feature = lambda g, k: action_on(self.db, 5, *k.split(":"))
        page = await (await self.c.get("/g/5?tab=recruit")).text()
        form = page.split('action="/g/5/recruit/stages">')[1].split("</form>")[0]
        data = {}
        for tag in re.findall(r"<input[^>]*>", form):
            at = dict(re.findall(r'(\w+)="([^"]*)"', tag))
            if 'type="checkbox"' not in tag or " checked" in tag:
                data[at["name"]] = at.get("value", "")
        set_action(self.db, 5, "hr", "exam", False)
        self.db.gset(5, "set:probation_days", 21)
        del data["csrf"]
        self.assertIn("Изменений нет", await self.post("/g/5/recruit/stages", **data))
        self.assertFalse(action_on(self.db, 5, "hr", "exam"))
        self.assertEqual(self.db.gget(5, "set:probation_days"), "21")
        data.pop("s:remind")  # а повёрнутое здесь — сохраняется
        self.assertIn("выключен", await self.post("/g/5/recruit/stages", **data))
        self.assertFalse(action_on(self.db, 5, "hr", "remind"))


for _n in [n for n in dir(rest1.Site) if n.startswith("test_")]:
    setattr(Recruit, _n, None)


if __name__ == "__main__":
    unittest.main()
