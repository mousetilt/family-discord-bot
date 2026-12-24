# -*- coding: utf-8 -*-
"""Сайт, оплата, пульт, перезапуск и ошибки: средние и мелкие находки аудита (часть e3)."""
import asyncio
import os
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from cogs import web as w  # noqa: E402
from core import billing as B, payments as P  # noqa: E402
from tests.test_billing import FakePay, Site, mkdb, D, T0  # noqa: E402
from tests.test_web import LEAD  # noqa: E402


def where(resp):
    return urllib.parse.unquote(resp.headers["Location"])


class Billing(unittest.TestCase):
    def setUp(self):
        P.PROVIDERS["fake"] = FakePay
        FakePay.state, FakePay.created = {"status": "open", "amount": None, "currency": None}, []
        self.addCleanup(P.PROVIDERS.pop, "fake", None)

    def order(self, db, gid=1, test=0, tier="plus"):
        P.ensure(db)
        P.set_conf(db, "fake", {"token": "good", "test": bool(test)})
        db.set("bill:fake:on", "1")
        o = P.create_order(db, gid, 5, B.quote(db, gid, tier, 1, "RUB"), "fake")
        db.q("UPDATE pay_orders SET ext_id='x', url='https://pay', status='open' WHERE id=?", o["id"])
        return P.order(db, o["id"])

    def test_zero_price_is_not_for_sale(self):
        """С-12: цена 0 — тариф не продаётся, а не раздаётся; промокод на 100 % работает как раньше."""
        db = mkdb()
        db.set("bill:price:pro:EUR", "0")
        B.create_promo(db, "ALL", "percent", 100)
        self.assertIn("не продаётся", B.quote(db, 1, "pro", 1, "EUR", "ALL")["error"])
        self.assertEqual(B.quote(db, 1, "pro", 1, "RUB", "ALL")["total"], 0)

        async def fn(c, bot, cog, g, sess):
            bot.db.set("bill:price:pro:EUR", "0")
            r = await c.post("/g/5/pay", data={"csrf": w.csrf_of(sess), "tier": "pro", "months": "1", "cur": "EUR"},
                             allow_redirects=False)
            self.assertIn("не продаётся", where(r))
            self.assertEqual(B.tier_of(bot.db, 5), "free")
            t = await (await c.get("/g/5?tab=plan&cur=EUR")).text()
            self.assertIn("в EUR не продаётся", t)
        Site().run_app(fn)

    def test_zero_price_keeps_days(self):
        """С-12: тариф больше не продаётся в рублях — уже купленные дни при переходе не сгорают."""
        db = mkdb()
        db.set("bill:price:plus:RUB", "0")
        B.grant(db, 1, "plus", 30, at=T0)
        self.assertGreater(B.grant(db, 1, "pro", 10, at=T0), T0 + 20 * D)

    def test_plus_over_pro(self):
        """С-226: «Плюс» поверх действующего «Про» не понижает: код цел, оплата — днями «Про»."""
        db = mkdb()
        until = B.grant(db, 1, "pro", 300, at=T0)
        B.create_promo(db, "GIFT", "days", 7, tier="plus")
        got, err = B.redeem_gift(db, "GIFT", 1, at=T0 + D)
        self.assertIsNone(got)
        self.assertIn("не потрачен", err)
        self.assertEqual((B.uses(db, "GIFT"), B.row(db, 1)["tier"]), (0, "pro"))
        self.assertIn("понизил", B.quote(db, 1, "plus", 1, "RUB", at=T0 + D)["error"])
        new = B.apply_payment(db, "x", "1", 1, "plus", 1, 249, "RUB", at=T0 + D)  # счёт выставили раньше, чем появился «Про»
        self.assertEqual(B.row(db, 1)["tier"], "pro")
        self.assertGreater(new, until)
        self.assertIsNone(B.redeem_gift(db, "GIFT", 1, at=new + D)[1])  # «Про» кончился — код подошёл

    def test_payment_is_atomic(self):
        """С-65: сбой посередине зачисления — заказ открыт, и следующая проверка выдаёт тариф ровно один раз."""
        db = mkdb()
        o, paid = self.order(db), {"status": "paid", "amount": 249, "currency": "RUB"}
        with patch.object(B, "log", side_effect=RuntimeError("место кончилось")), self.assertRaises(RuntimeError):
            P.settle(db, o, paid)
        self.assertEqual((P.order(db, o["id"])["status"], B.revenue(db), B.tier_of(db, 1)), ("open", {}, "free"))
        until = P.settle(db, P.order(db, o["id"]), paid)
        self.assertIsNotNone(until)
        self.assertIsNone(P.settle(db, o, paid))
        self.assertEqual(B.row(db, 1)["until"], until)

    def test_test_mode(self):
        """С-13: тестовые деньги не дают тариф чужой семье, не видны ей и не идут в выручку; главному серверу — дают."""
        db, paid = mkdb(), {"status": "paid", "amount": 249, "currency": "RUB"}
        o = self.order(db, test=1)
        self.assertEqual((P.available(db), len(P.available(db, test=True))), ([], 1))
        self.assertIsNone(P.settle(db, o, paid, home=99))
        self.assertEqual((B.tier_of(db, 1), P.order(db, o["id"])["status"]), ("free", "test"))
        self.assertIsNotNone(P.settle(db, self.order(db, gid=99, test=1), paid, home=99))
        self.assertEqual(B.revenue(db), {})

        async def fn(c, bot, cog, g, sess):
            self.order(bot.db, gid=77, test=1)
            self.assertNotIn("Оплатить", await (await c.get("/g/5?tab=plan&calc=1")).text())
            r = await c.post("/g/5/pay", data={"csrf": w.csrf_of(sess), "tier": "pro", "months": "1", "cur": "RUB",
                                               "provider": "fake"}, allow_redirects=False)
            self.assertIn("выключен", where(r))
        Site().run_app(fn)

    def test_double_click(self):
        """С-121: одна форма — одно начисление, сколько раз её ни отправь."""
        async def fn(c, bot, cog, g, sess):
            cog.owner_ids = lambda: {LEAD}
            page = await (await c.get("/admin/billing")).text()
            self.assertGreaterEqual(page.count('name="once"'), 2)
            base = {"csrf": w.csrf_of(sess), "gid": "5", "tier": "pro", "once": "abc"}
            await c.post("/admin/billing/grant", data={**base, "days": "30"})
            first = B.row(bot.db, 5)["until"]
            r = await c.post("/admin/billing/grant", data={**base, "days": "30"}, allow_redirects=False)
            self.assertIn("Уже сделано", where(r))
            self.assertEqual(B.row(bot.db, 5)["until"], first)
            pay = {**base, "months": "1", "amount": "549", "currency": "RUB"}
            await c.post("/admin/billing/payment", data=pay)
            await c.post("/admin/billing/payment", data=pay)
            self.assertEqual(B.revenue(bot.db)["RUB"], (549, 1))
            self.assertEqual(B.row(bot.db, 5)["until"], first + 30 * D)
        Site().run_app(fn)

    def cog(self, db):
        from cogs.billing import Billing as Cog
        c = Cog.__new__(Cog)
        c.bot, c.refused, c.tell_owners = MagicMock(db=db, home_id=99), {}, AsyncMock()
        c.bot.get_guild.return_value = None
        return c

    def test_owner_hears_about_trouble(self):
        """С-194: не та сумма и отозванный ключ — владельцу в ЛС, один раз; заказ можно зачесть кнопкой."""
        db = mkdb()
        o, c = self.order(db), self.cog(db)
        FakePay.state = {"status": "paid", "amount": 1, "currency": "RUB"}
        for _ in range(2):
            asyncio.run(c.pay_loop.coro(c))
        self.assertEqual(c.tell_owners.await_count, 1)
        self.assertIn("1 ₽", c.tell_owners.await_args.args[0])
        self.assertIsNotNone(P.credit(db, P.order(db, o["id"]), 1, "RUB"))
        c = self.cog(db)
        self.order(db)
        with patch.object(FakePay, "check", AsyncMock(side_effect=P.KeyRefused("401"))):
            for _ in range(5):
                asyncio.run(c.pay_loop.coro(c))
        self.assertEqual(c.tell_owners.await_count, 1)
        self.assertIn("ключ", c.tell_owners.await_args.args[0])

    def test_polar_fixed_price(self):
        """С-194: сумму на странице Polar поменять нельзя — цена твёрдая."""
        with patch.object(P, "_req", AsyncMock(return_value=(201, {"id": "a", "url": "u"}))) as req:
            asyncio.run(P.Polar({"token": "t", "product": "p"}).create(
                {"id": 1, "guild_id": 2, "amount": 5.99, "currency": "EUR"}, {"return_url": "r"}))
        body = req.await_args.kwargs["json"]
        self.assertEqual(body["prices"]["p"][0], {"amount_type": "fixed", "price_amount": 599, "price_currency": "eur"})
        self.assertNotIn("amount", body)

    def test_orders_do_not_pile_up(self):
        """М-63, М-73, М-35: тот же счёт — та же ссылка, лишние не плодим; истёкший — не «ждём»; кривой номер — не 500."""
        async def fn(c, bot, cog, g, sess):
            self.order(bot.db, gid=77)
            data = {"csrf": w.csrf_of(sess), "tier": "pro", "months": "1", "cur": "RUB", "provider": "fake"}
            for _ in range(4):
                await c.post("/g/5/pay", data=data, allow_redirects=False)
            self.assertEqual(len(FakePay.created), 1)
            for m in ("3", "6"):
                await c.post("/g/5/pay", data={**data, "months": m}, allow_redirects=False)
            r = await c.post("/g/5/pay", data={**data, "months": "12"}, allow_redirects=False)
            self.assertIn("несколько счетов", where(r))
            FakePay.state = {"status": "expired"}
            oid = bot.db.one("SELECT MAX(id) i FROM pay_orders")["i"]
            self.assertIn("истёк", where(await c.get(f"/g/5/paid?o={oid}", allow_redirects=False)))
            self.assertEqual((await c.get("/g/5/paid?o=" + "9" * 30, allow_redirects=False)).status, 302)
            self.assertEqual((await c.post("/g/5/pay", data={**data, "months": "inf"}, allow_redirects=False)).status, 302)
        Site().run_app(fn)

    def test_private_note(self):
        """М-75: заметка владельца бота к подарку — не для глаз семьи."""
        async def fn(c, bot, cog, g, sess):
            B.grant(bot.db, 5, "pro", 30, "gift", 1, "жалко их, пусть пользуются")
            t = await (await c.get("/g/5?tab=plan")).text()
            self.assertNotIn("жалко", t)
            self.assertIn("подарок", t)
        Site().run_app(fn)


if __name__ == "__main__":
    unittest.main()
