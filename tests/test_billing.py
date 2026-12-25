"""Подписки: выдача/продление/пересчёт, льготные дни, промокоды всех видов и ограничений, оплаты без повторов,
подарочные коды; сайт — вкладка «Тариф» и /admin/billing."""
import asyncio
import os
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import web as w  # noqa: E402
from core import billing as B  # noqa: E402
from core.db import DB  # noqa: E402
from tests.test_web import LEAD, make_bot  # noqa: E402

T0 = 1_800_000_000
D = B.DAY


def mkdb():
    db = DB(":memory:")
    B.ensure(db)
    return db


class Subs(unittest.TestCase):
    def test_grant_extend_and_expire(self):
        db = mkdb()
        self.assertEqual(B.tier_of(db, 1, at=T0), "free")
        self.assertEqual(B.tier_of(db, 1, home=True), "pro")
        u = B.grant(db, 1, "plus", 30, at=T0)
        self.assertEqual(u, T0 + 30 * D)
        u = B.grant(db, 1, "plus", 10, at=T0 + 5 * D)  # продление — с конца срока
        self.assertEqual(u, T0 + 40 * D)
        self.assertEqual(B.tier_of(db, 1, at=T0 + 39 * D), "plus")
        self.assertEqual(B.tier_of(db, 1, at=T0 + 41 * D), "free")  # подарок — без льготы
        self.assertEqual([r["guild_id"] for r in B.ended(db, T0 + 41 * D)], [1])

    def test_grace_for_paid(self):
        db = mkdb()
        B.apply_payment(db, "x", "p1", 2, "pro", 1, 549, "RUB", at=T0)
        end = T0 + 30 * D
        self.assertEqual(B.tier_of(db, 2, at=end + D), "pro")  # льготные дни
        self.assertEqual(B.ended(db, end + D), [])
        self.assertEqual(B.tier_of(db, 2, at=end + (B.GRACE_DAYS + 1) * D), "free")
        self.assertEqual(len(B.expiring(db, end - D)), 1)

    def test_upgrade_converts_days(self):
        db = mkdb()
        B.grant(db, 1, "plus", 30, at=T0)
        u = B.grant(db, 1, "pro", 0 + 10, at=T0)
        left = int(30 * D * B.base_price(db, "plus", "RUB") / B.base_price(db, "pro", "RUB"))
        self.assertEqual(u, T0 + left + 10 * D)
        self.assertEqual(B.row(db, 1)["tier"], "pro")

    def test_forever(self):
        db = mkdb()
        self.assertEqual(B.grant(db, 1, "pro", 0, at=T0), 0)
        self.assertEqual(B.tier_of(db, 1, at=T0 + 9999 * D), "pro")
        self.assertEqual(B.grant(db, 1, "plus", 30, at=T0), 0)  # навсегда «Про» не портим
        self.assertEqual(B.row(db, 1)["tier"], "pro")
        self.assertTrue(B.revoke(db, 1))
        self.assertEqual(B.tier_of(db, 1), "free")

    def test_prices(self):
        db = mkdb()
        self.assertEqual(B.price(db, "plus", 1, "RUB"), 249)
        self.assertEqual(B.price(db, "plus", 12, "RUB"), int(249 * 12 * 0.75 + 0.5))
        db.set("bill:price:pro:EUR", "4.5")
        self.assertEqual(B.price(db, "pro", 1, "EUR"), 4.5)
        self.assertEqual(B.price(db, "free", 1, "RUB"), 0)


class Promos(unittest.TestCase):
    def test_kinds(self):
        db = mkdb()
        B.create_promo(db, "half", "percent", 50)
        B.create_promo(db, "minus", "fixed", 100, currency="RUB")
        B.create_promo(db, "more", "bonus", 7)
        q = B.quote(db, 1, "pro", 1, "RUB", "HALF")
        self.assertEqual((q["total"], q["promo"]), (275, "HALF"))
        self.assertEqual(B.quote(db, 1, "pro", 1, "RUB", "minus")["total"], 449)
        self.assertIsNotNone(B.quote(db, 1, "pro", 1, "EUR", "minus")["error"])  # скидка в рублях
        q = B.quote(db, 1, "plus", 3, "RUB", "more")
        self.assertEqual(q["days"], 97)
        self.assertIsNotNone(B.quote(db, 1, "pro", 1, "RUB", "nope")["error"])

    def test_limits(self):
        db = mkdb()
        B.create_promo(db, "TWO", "percent", 10, max_uses=2, per_guild=True)
        B.create_promo(db, "OLD", "percent", 10, expires=T0 - 1)
        B.create_promo(db, "LATER", "percent", 10, starts=T0 + D)
        B.create_promo(db, "PRO3", "percent", 10, tier="pro", min_months=3)
        B.create_promo(db, "MINE", "percent", 10, only_guild=7)
        B.create_promo(db, "NEW", "percent", 10, first_only=True)
        self.assertIsNone(B.check_promo(db, "TWO", 1, "pro", 1, at=T0)[1])
        B.use_promo(db, "TWO", 1)
        self.assertIn("уже использовала", B.check_promo(db, "TWO", 1, "pro", 1, at=T0)[1])
        B.use_promo(db, "TWO", 2)
        self.assertIn("максимальное", B.check_promo(db, "TWO", 3, "pro", 1, at=T0)[1])
        self.assertIn("кончился", B.check_promo(db, "OLD", 1, "pro", 1, at=T0)[1])
        self.assertIn("ещё не", B.check_promo(db, "LATER", 1, "pro", 1, at=T0)[1])
        self.assertIn("тарифа", B.check_promo(db, "PRO3", 1, "plus", 3, at=T0)[1])
        self.assertIn("от 3", B.check_promo(db, "PRO3", 1, "pro", 1, at=T0)[1])
        self.assertIsNone(B.check_promo(db, "PRO3", 1, "pro", 6, at=T0)[1])
        self.assertIn("другой семье", B.check_promo(db, "MINE", 1, "pro", 1, at=T0)[1])
        self.assertIsNone(B.check_promo(db, "MINE", 7, "pro", 1, at=T0)[1])
        self.assertIsNone(B.check_promo(db, "NEW", 1, "pro", 1, at=T0)[1])
        B.apply_payment(db, "x", "e1", 1, "pro", 1, 549, "RUB", at=T0)
        self.assertIn("первой", B.check_promo(db, "NEW", 1, "pro", 1, at=T0)[1])
        B.set_active(db, "PRO3", False)
        self.assertIn("выключен", B.check_promo(db, "PRO3", 1, "pro", 6, at=T0)[1])
        with self.assertRaises(ValueError):
            B.create_promo(db, "TWO", "percent", 5)  # дубль
        with self.assertRaises(ValueError):
            B.create_promo(db, "", "percent", 150)
        with self.assertRaises(ValueError):
            B.create_promo(db, "", "days", 30)  # подарок без тарифа

    def test_gift_code(self):
        db = mkdb()
        B.create_promo(db, "GIFT", "days", 14, tier="plus", max_uses=1)
        self.assertIn("подарочный", B.quote(db, 1, "plus", 1, "RUB", "GIFT")["error"])
        until, err = B.redeem_gift(db, "gift", 1, 5, at=T0)
        self.assertIsNone(err)
        self.assertEqual(until, T0 + 14 * D)
        self.assertEqual(B.tier_of(db, 1, at=T0 + D), "plus")
        self.assertIsNotNone(B.redeem_gift(db, "GIFT", 2, at=T0)[1])  # лимит 1
        B.create_promo(db, "SALE", "percent", 10)
        self.assertIn("скидку", B.redeem_gift(db, "SALE", 1, at=T0)[1])
        self.assertFalse(B.delete_promo(db, "GIFT"))  # использованный — только выключается
        self.assertTrue(B.delete_promo(db, "SALE"))

    def test_gen_code(self):
        c = B.gen_code("sum")
        self.assertRegex(c, r"^SUM-[A-Z2-9]{4}-[A-Z2-9]{4}$")


class Payments(unittest.TestCase):
    def test_idempotent(self):
        db = mkdb()
        B.create_promo(db, "P", "bonus", 5)
        u = B.apply_payment(db, "lava", "abc", 1, "plus", 1, 249, "RUB", promo_code="p", days=35, at=T0)
        self.assertEqual(u, T0 + 35 * D)
        self.assertIsNone(B.apply_payment(db, "lava", "abc", 1, "plus", 1, 249, "RUB", at=T0))  # повтор вебхука
        self.assertEqual(B.uses(db, "P"), 1)
        self.assertEqual(B.revenue(db), {"RUB": (249, 1)})


class Site(unittest.TestCase):
    def run_app(self, fn):
        async def go():
            bot, g = make_bot()
            B.ensure(bot.db)
            bot.home_id = 99  # тестовая семья — НЕ главный сервер
            bot.is_home.return_value = False
            bot.is_family.return_value = True
            bot.plan.side_effect = lambda guild: B.tier_of(bot.db, guild.id)
            bot.ch.return_value = None
            cog = w.Web(bot)
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            async with TestClient(TestServer(cog.make_app())) as c:
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                await fn(c, bot, cog, g, sess)
        asyncio.run(go())

    def test_plan_tab_and_redeem(self):
        async def fn(c, bot, cog, g, sess):
            B.create_promo(bot.db, "GIFT", "days", 30, tier="pro")
            B.create_promo(bot.db, "HALF", "percent", 50)
            t = await (await c.get("/g/5?tab=plan&cur=EUR")).text()
            self.assertIn("Бесплатный", t)
            self.assertIn("€", t)
            t = await (await c.get("/g/5?tab=plan&calc=1&tier=pro&months=1&promo=half")).text()
            self.assertIn("275 ₽", t)
            r = await c.post("/g/5/redeem", data={"csrf": w.csrf_of(sess), "code": "gift"}, allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(B.tier_of(bot.db, 5), "pro")
            r = await c.post("/g/5/redeem", data={"csrf": "x", "code": "gift"}, allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
        self.run_app(fn)

    def test_admin_billing(self):
        async def fn(c, bot, cog, g, sess):
            r = await c.get("/admin/billing", allow_redirects=False)
            self.assertEqual(r.status, 302)  # не владелец бота
            cog.owner_ids = lambda: {LEAD}
            csrf = w.csrf_of(sess)
            r = await c.post("/admin/billing/grant", data={"csrf": csrf, "gid": "5", "tier": "plus", "days": "0"},
                             allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(B.row(bot.db, 5)["until"], 0)
            await c.post("/admin/billing/promo", data={"csrf": csrf, "count": "5", "prefix": "vip", "kind": "days",
                                                       "value": "7", "tier": "pro", "per_guild": "1"})
            self.assertEqual(bot.db.one("SELECT COUNT(*) n FROM promos WHERE code LIKE 'VIP-%' AND max_uses=1")["n"], 5)
            r = await c.post("/admin/billing/promo", data={"csrf": csrf, "kind": "percent", "value": "500"},
                             allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            await c.post("/admin/billing/payment", data={"csrf": csrf, "gid": "5", "tier": "pro", "months": "3",
                                                         "amount": "1400", "currency": "RUB"})
            self.assertEqual(B.revenue(bot.db)["RUB"][1], 1)
            await c.post("/admin/billing/prices", data={"csrf": csrf, "p:plus:RUB": "299", "d:12": "30", "cap": "90", "steps_cap": "40"})
            self.assertEqual(B.price(bot.db, "plus", 1, "RUB"), 299)
            self.assertEqual((B.claude_cap(bot.db), B.steps_cap(bot.db)), (90, 40))
            t = await (await c.get("/admin/billing")).text()
            self.assertIn("Промокоды", t)
            self.assertIn("VIP-", t)
        self.run_app(fn)


class FakePay:
    """Провайдер-заглушка: счёт «оплачивается» флагом, без сети."""
    name, title, icon = "fake", "Тест", "🧪"
    currencies = ("RUB", "EUR")
    fields = (("token", "токен"),)
    state = {"status": "open", "amount": None, "currency": None}
    created = []

    def __init__(self, c):
        self.c = c

    async def probe(self):
        return None if self.c.get("token") == "good" else "плохой токен"

    async def create(self, o, ctx):
        FakePay.created.append((o["amount"], ctx["return_url"]))
        return f"inv{o['id']}", "https://pay.example/inv"

    async def check(self, ext_id):
        return dict(FakePay.state)


class Pay(unittest.TestCase):
    def setUp(self):
        from core import payments as P
        self.P = P
        P.PROVIDERS["fake"] = FakePay
        FakePay.state = {"status": "open", "amount": None, "currency": None}
        FakePay.created = []

    def tearDown(self):
        self.P.PROVIDERS.pop("fake", None)

    def test_settle(self):
        P = self.P
        db = mkdb()
        P.ensure(db)
        q = B.quote(db, 1, "plus", 1, "RUB")
        o = P.create_order(db, 1, 5, q, "fake")
        db.q("UPDATE pay_orders SET ext_id='x', status='open' WHERE id=?", o["id"])
        o = P.order(db, o["id"])
        self.assertIsNone(P.settle(db, o, {"status": "open"}))
        self.assertIsNone(P.settle(db, o, {"status": "paid", "amount": 100, "currency": "RUB"}))  # мало
        self.assertEqual(P.order(db, o["id"])["status"], "mismatch")
        self.assertEqual(B.tier_of(db, 1), "free")
        db.q("UPDATE pay_orders SET status='open' WHERE id=?", o["id"])
        self.assertIsNone(P.settle(db, P.order(db, o["id"]), {"status": "paid", "amount": 249, "currency": "EUR"}))
        db.q("UPDATE pay_orders SET status='open' WHERE id=?", o["id"])
        self.assertIsNotNone(P.settle(db, P.order(db, o["id"]), {"status": "paid", "amount": 249, "currency": "rub"}))
        self.assertEqual(B.tier_of(db, 1), "plus")
        self.assertEqual(B.revenue(db), {"RUB": (249, 1)})

    def test_site_flow(self):
        P = self.P

        async def fn(c, bot, cog, g, sess):
            P.ensure(bot.db)
            csrf = w.csrf_of(sess)
            cog.owner_ids = lambda: {LEAD}
            r = await c.post("/admin/billing/provider", data={"csrf": csrf, "name": "fake", "f:token": "bad", "a": "on"},
                             allow_redirects=False)
            self.assertIn("err=", r.headers["Location"])
            self.assertFalse(P.enabled(bot.db, "fake"))
            await c.post("/admin/billing/provider", data={"csrf": csrf, "name": "fake", "f:token": "good", "a": "on"})
            self.assertTrue(P.enabled(bot.db, "fake"))
            self.assertIn("good", str(P.conf(bot.db, "fake")))
            self.assertNotIn("good", bot.db.get("bill:fake"))  # хранится зашифрованным
            t = await (await c.get("/g/5?tab=plan&calc=1&tier=pro&months=1")).text()
            self.assertIn("Оплатить 549 ₽", t)
            B.create_promo(bot.db, "HALF", "percent", 50)
            r = await c.post("/g/5/pay", data={"csrf": csrf, "tier": "pro", "months": "1", "cur": "RUB",
                                               "promo": "half", "provider": "fake"}, allow_redirects=False)
            self.assertEqual(r.headers["Location"], "https://pay.example/inv")
            self.assertEqual(FakePay.created[0][0], 275)  # счёт — на сумму со скидкой
            o = bot.db.one("SELECT * FROM pay_orders")
            self.assertEqual((o["status"], o["ext_id"]), ("open", f"inv{o['id']}"))
            r = await c.get(f"/g/5/paid?o={o['id']}", allow_redirects=False)
            self.assertIn("saved=", r.headers["Location"])
            self.assertEqual(B.tier_of(bot.db, 5), "free")  # ещё не оплачено
            FakePay.state = {"status": "paid", "amount": 275, "currency": "RUB"}
            r = await c.get(f"/g/5/paid?o={o['id']}", allow_redirects=False)
            self.assertIn("%D0%9E%D0%BF%D0%BB%D0%B0%D1%82%D0%B0", r.headers["Location"])  # «Оплата прошла»
            self.assertEqual(B.tier_of(bot.db, 5), "pro")
            self.assertEqual(B.uses(bot.db, "HALF"), 1)
            # промокод на 100 % — без оплаты
            B.create_promo(bot.db, "FREE", "percent", 100)
            await c.post("/g/5/pay", data={"csrf": csrf, "tier": "pro", "months": "1", "cur": "RUB", "promo": "free",
                                           "provider": "fake"})
            self.assertEqual(len(FakePay.created), 1)
            self.assertEqual(B.uses(bot.db, "FREE"), 1)
        Site().run_app(fn)


if __name__ == "__main__":
    unittest.main()
