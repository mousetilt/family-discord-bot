# -*- coding: utf-8 -*-
"""Сайт, оплата, пульт, перезапуск и ошибки: средние и мелкие находки аудита (часть e3)."""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
import types
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import aiohttp  # noqa: E402
import aiohttp.test_utils  # noqa: E402
import discord  # noqa: E402

from cogs import web as w  # noqa: E402
from core import billing as B, config, payments as P, portrait, privacy, sensor, stats, voicelog, webform, webfun  # noqa: E402
from core import webconsole, webstyle  # noqa: E402
from tests.test_billing import FakePay, Site, mkdb, D, T0  # noqa: E402
from tests import test_webdm  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402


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


class Login(unittest.TestCase):
    """Входы: гасятся на сервере, продлеваются, ведут обратно на форму; отказы — по-русски и без ложных отчётов."""

    def test_safe_path(self):
        """С-49: таб и перевод строки в адресе — это чужой сайт, а не свой путь."""
        for bad in ("/\t/evil.example/x", "/\n/evil", "/\r/evil", "//evil", "/\\evil", "https://evil", "/a b", "/" + "x" * 300):
            self.assertEqual(w.safe_path(bad), "/", bad)
        for ok in ("/", "/g/5?tab=texts&p=%D0%B0", "/me/5"):
            self.assertEqual(w.safe_path(ok), ok)

    def cookie(self, sess):
        return {"Cookie": f"{w.COOKIE}={w.sign(sess)}"}

    def test_logout_is_final(self):
        """С-50: «Выйти» гасит вход на сервере; «на всех устройствах» — все прежние; старые входы обновление не сбрасывает."""
        async def fn(c, bot, cog, g, old):
            c.session.cookie_jar.clear()
            phone, pc = w.new_session(LEAD, "Глава"), w.new_session(LEAD, "Глава")

            async def alive(s):
                return (await c.get("/g/5", headers=self.cookie(s), allow_redirects=False)).status == 200
            self.assertTrue(await alive(old) and await alive(phone) and await alive(pc))
            await c.get("/logout", headers=self.cookie(phone), allow_redirects=False)
            self.assertFalse(await alive(phone))
            self.assertTrue(await alive(pc))
            await c.post("/logout", data={"csrf": "x", "all": "1"}, headers=self.cookie(pc), allow_redirects=False)
            self.assertTrue(await alive(pc))  # чужая форма без подписи не выгонит
            await c.post("/logout", data={"csrf": w.csrf_of(pc), "all": "1"}, headers=self.cookie(pc), allow_redirects=False)
            self.assertFalse(await alive(pc) or await alive(old))
            await asyncio.sleep(0.02)
            self.assertTrue(await alive(w.new_session(LEAD, "Глава")))
        Site().run_app(fn)

    def test_session_renews(self):
        """С-250: пользуешься сайтом — вход продлевается, а открытая раньше форма остаётся годной."""
        async def fn(c, bot, cog, g, sess):
            r = await c.get("/g/5?tab=texts")
            new = w.unsign(r.cookies[w.COOKIE].value)
            self.assertGreater(new["e"] - time.time(), 6 * 86400)
            self.assertEqual(w.csrf_of(new), w.csrf_of(sess))
            c.session.cookie_jar.clear()
            r = await c.get("/g/5", headers=self.cookie({**new, "e": int(time.time()) + 60, "t": time.time() - 40 * 86400}))
            self.assertNotIn(w.COOKIE, r.cookies)  # и не вечно
        Site().run_app(fn)

    def test_back_to_form(self):
        """С-250, С-252: вход кончился на «Сохранить» — после него открывается страница с формой, а не «405»."""
        async def fn(c, bot, cog, g, sess):
            c.session.cookie_jar.clear()
            r = await c.post("/g/5/texts", data={"t:rules": "x"}, allow_redirects=False,
                             headers={"Referer": "https://site/g/5?tab=texts&saved=1"})
            self.assertEqual(where(r), "/?next=/g/5?tab=texts")
            self.assertEqual(where(await c.post("/g/5/chanmap", data={}, allow_redirects=False)), "/?next=/g/5?tab=channels")
            self.assertEqual(where(await c.get("/g/5/texts", allow_redirects=False)), "/g/5?tab=texts")
            r = await c.get("/admin/famauto")
            self.assertEqual(r.status, 405)
            self.assertIn("так не открыть", await r.text())
        Site().run_app(fn)

    def test_plain_refusals(self):
        """М-50, М-95, М-37: битый запрос, огромный номер и большой файл — понятный отказ, а не 500 с отчётом разработчику."""
        async def fn(c, bot, cog, g, sess):
            with patch.object(w.log, "exception") as err:
                for path in ("/g/5?tab=stats&u=²", "/g/5?tab=stats&u=" + "9" * 30, "/support/t/" + "9" * 30, "/g/5?tab=voice&at=" + "9" * 40,
                             "/g/5?tab=journal&who=" + "9" * 25, "/callback?code=1&state=%FF%FE"):
                    self.assertLess((await c.get(path)).status, 500, path)
                r = await c.post("/support", data=b"--x\r\nbroken", headers={"Content-Type": "multipart/form-data; boundary=y"})
                self.assertEqual(r.status, 400)
                r = await c.post("/support", data={"text": "a" * (webform.BODY_MAX + 10)})
                self.assertEqual(r.status, 413)
                self.assertIn("до 8 МБ", await r.text())
                err.assert_not_called()
            c.session.cookie_jar.update_cookies({w.STATE_COOKIE: "s1"})
            self.assertIn("отменил вход", await (await c.get("/callback?state=s1&error=access_denied")).text())
        Site().run_app(fn)

    def test_magic_link(self):
        """М-15, С-251: ссылка входа — один раз и после перезапуска; просроченная зовёт войти туда же и говорит верную команду."""
        async def fn(c, bot, cog, g, sess):
            c.session.cookie_jar.clear()
            cog.client_secret = lambda: "s"
            url = w.magic_link(cog.base_url(), types.SimpleNamespace(id=LEAD, display_name="Я"), "/me/5").split(".cloud", 1)[1]
            self.assertEqual((await c.get(url, allow_redirects=False)).status, 302)
            c.session.cookie_jar.clear()
            cog2 = w.Web(bot)  # бот перезапустился
            cog2.client_secret = lambda: "s"
            async with aiohttp.test_utils.TestClient(aiohttp.test_utils.TestServer(cog2.make_app())) as c2:
                r = await c2.get(url, allow_redirects=False)
                t = await r.text()
            self.assertEqual(r.status, 400)
            self.assertIn("/login?next=/me/5", t)
            self.assertIn("/помощник кабинет", t)
            self.assertNotIn("/семья сайт", t)
            self.assertIn("/семья сайт", cog.stale_link("/g/5"))
            r = await c.get(url, headers=self.cookie(sess), allow_redirects=False)
            self.assertEqual(where(r), "/me/5")  # уже вошёл — просто пускаем
        Site().run_app(fn)

    def test_server_list_is_fresh(self):
        """М-96: список серверов стареет за сутки, и его можно обновить."""
        async def fn(c, bot, cog, g, sess):
            cog.client_secret = lambda: "s"
            cog.uguilds[LEAD] = {"t": time.time(), "list": []}
            self.assertIn("Обновить список", await (await c.get("/")).text())
            cog.uguilds[LEAD]["t"] -= 90000
            self.assertIn("войди через Discord ещё раз", await (await c.get("/")).text())
        Site().run_app(fn)


class Forms(unittest.TestCase):
    def test_zero_amount(self):
        """С-253: «0 — нет взноса», как и подсказано у поля."""
        bot, g = make_bot()
        cog = w.Web(bot)
        for zero in ("0", "0 вирт", "нет", "-", "0,00"):
            bot.db.gset(5, "dues:amount", 100)
            out, err = cog.save_more(g, {"dues": zero, "sal:newbie": zero})
            self.assertIsNone(err, zero)
            self.assertEqual(bot.db.gget(5, "dues:amount"), "0")
        self.assertIn("Не понял", cog.save_more(g, {"dues": "ноль целых"})[1])

    def test_rename_does_not_hang(self):
        """С-171, С-191: третий раз за 10 минут Discord молча ждёт — страница отвечает сразу и говорит почему."""
        async def go():
            bot, g = make_bot()
            cog, ch = w.Web(bot), MagicMock(id=900)
            ch.edit = AsyncMock()
            till = time.monotonic() + 20
            self.assertIsNone(await cog.rename_channel(ch, "а", till))
            self.assertIsNone(await cog.rename_channel(ch, "б", till))
            self.assertIn("2 переименования", await cog.rename_channel(ch, "в", till))
            self.assertEqual(ch.edit.await_count, 2)
            slow = MagicMock(id=901)

            async def sleep(**_):
                await asyncio.sleep(600)
            slow.edit = sleep
            t0 = time.monotonic()
            self.assertIn("2 переименования", await cog.rename_channel(slow, "а", time.monotonic() + 1.1))
            self.assertLess(time.monotonic() - t0, 5)
        asyncio.run(go())

    def test_persona_draft(self):
        """М-68: неудачное сохранение не съедает черновик; черновик можно отбросить и видно, что сохранено сейчас."""
        async def fn(c, bot, cog, g, sess):
            bot.db.gset(5, "persona:draft", json.dumps({"text": "ты пират и говоришь про море"}))
            bot.db.gset(5, "persona:character", "ты суровый дворецкий старой школы")
            t = await (await c.get("/g/5?tab=persona")).text()
            self.assertIn("пират", t)
            self.assertIn("суровый дворецкий", t)
            csrf = w.csrf_of(sess)
            await c.post("/g/5/persona", data={"csrf": csrf, "character": "коротко"})
            self.assertIsNotNone(bot.db.gget(5, "persona:draft"))
            await c.post("/g/5/persona_ai", data={"csrf": csrf, "do": "drop"})
            self.assertIsNone(bot.db.gget(5, "persona:draft"))
        Site().run_app(fn)

    @unittest.skipUnless(shutil.which("node"), "нет node")
    def test_typed_text_survives(self):
        """С-252: набранное возвращается в поля после ошибки и входа, а после сохранения забывается."""
        js = webstyle.JS[webstyle.JS.index("// картинка больше предела"):webstyle.JS.index("window.addEventListener('pageshow'")]
        code = r"""
const A=require("assert"),store={};
function page(url,ref,value,type){const on=[],kids=[];const el={name:"t:rules",tagName:"TEXTAREA",type:"textarea",value:value,defaultValue:value,dispatchEvent(){}},
 key={name:"k:gemini",tagName:"INPUT",type:"password",value:"СЕКРЕТ",defaultValue:"",dispatchEvent(){}},
 f={elements:[el,key],method:"post",getAttribute:()=>"/g/5/texts",querySelectorAll:()=>[],parentNode:{insertBefore(b){kids.push(b)}}};
 const u=new URL("https://s.io"+url);
 const env={location:{pathname:u.pathname,search:u.search,origin:u.origin,reload(){}},sessionStorage:{getItem:k=>store[k]||null,setItem(k,v){store[k]=v},removeItem(k){delete store[k]}},
 performance:{getEntriesByType:()=>[{type:type||"navigate"}]},Event:class{},alert(){},go(){},setTimeout(){},
 document:{referrer:ref,forms:u.pathname==="/g/5"?[f]:[],addEventListener(n,h){on.push(h)},createElement:()=>({appendChild(){}}),querySelector:()=>null}};
 new Function(...Object.keys(env),SRC)(...Object.values(env));
 return{el,kids,send(v){el.value=v;on.forEach(h=>h({target:f,defaultPrevented:false,preventDefault(){}}))}}}
let p=page("/g/5?tab=texts","","старое");p.send("новые правила");
A(!JSON.stringify(store).includes("СЕКРЕТ"));
A.equal(page("/g/5?tab=texts&err=x","https://s.io/g/5?tab=texts","старое").el.value,"новые правила");
page("/?next=/g/5","","");
p=page("/g/5?tab=texts","https://discord.com/","старое");A.equal(p.el.value,"новые правила");A.equal(p.kids.length,1);
p.send("новые правила");
A.equal(page("/g/5?tab=texts&saved=ok","https://s.io/g/5?tab=texts","старое").el.value,"старое");A.equal(Object.keys(store).length,0);
p.send("вопрос");A.equal(page("/g/5?tab=texts","https://s.io/g/5?tab=texts","старое").el.value,"старое");
"""
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "t.js")
            with open(f, "w", encoding="utf-8") as h:
                h.write("const SRC=" + json.dumps("function go(){}\n" + js) + ";\n" + code)
            r = subprocess.run(["node", f], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-900:])


class Numbers(unittest.TestCase):
    NOW = 1_797_404_400  # 2026-12-16 10:00 МСК

    def setUp(self):
        self.db = mkdb()
        stats.ensure(self.db)

    def test_today_vs_yesterday_morning(self):
        """С-95: «Сегодня» к 10 утра — со вчерашним утром, а не со всем вчера; сообщения за неполный день не сравниваем."""
        midnight = self.NOW - 10 * 3600
        stats.add_voice(self.db, 5, 1, 9, midnight + 3600, midnight + 7200)
        stats.add_voice(self.db, 5, 1, 9, midnight - 86400 + 3600, midnight - 86400 + 3600 + 1800)
        stats.add_voice(self.db, 5, 1, 9, midnight - 5 * 3600, midnight - 3600)  # вчера вечером — в сравнение не идёт
        stats.add_msg(self.db, 5, 1, 9, midnight - 3600)
        frm, to, _ = stats.period("day", now=self.NOW)
        got = stats.before(self.db, 5, frm, to, {1})
        self.assertEqual(got["voice"], (3600, 1800))
        self.assertIsNone(got["msgs"][1])

    def test_week_days_do_not_overlap(self):
        """С-95: пограничный день не попадает сразу в оба отрезка."""
        frm, to, _ = stats.period("week", now=self.NOW)
        stats.add_msg(self.db, 5, 1, 9, frm + 10)
        self.assertEqual(stats.before(self.db, 5, frm, to, {1})["msgs"], (1, 0))

    def test_owl(self):
        """М-82: «Сова» — часы с полуночи до шести, а не вход до шести утра."""
        midnight = self.NOW - 10 * 3600
        self.assertEqual(webfun.night_part(midnight - 2 * 3600, midnight + 6 * 3600), 6 * 3600)
        self.assertEqual(webfun.night_part(midnight + 5.5 * 3600, midnight + 14.5 * 3600), 1800)

    def test_overview_counts_once(self):
        """С-214: приветствие, значки и вторая вкладка — один подсчёт на всех."""
        async def fn(c, bot, cog, g, sess):
            with patch.object(webfun, "facts", side_effect=webfun.facts) as f, \
                    patch.object(stats, "family_daily", side_effect=stats.family_daily) as d:
                for _ in range(3):
                    await c.get("/g/5")
                self.assertEqual((f.call_count, d.call_count), (1, 1))
        Site().run_app(fn)

    def test_writer_is_not_gone(self):
        """С-246: пишет в чат каждый день — не «пропал», хотя в войсе давно не был."""
        bot, g = make_bot()
        m = g.get_member(LEAD)
        m.roles = []
        now = time.time()
        stats.ensure(bot.db)
        stats.add_voice(bot.db, 5, LEAD, 9, now - 10 * 86400, now - 10 * 86400 + 3600)
        bot.db.q("INSERT INTO activity(guild_id, user_id, last_seen) VALUES(5,?,?)", LEAD,
                 discord.utils.utcnow().isoformat())
        bot.role.return_value = None
        ctx = portrait.context(bot, g)
        self.assertNotIn("gone", portrait.tags_of(portrait.facts(bot, g, m, ctx["now"], ctx), ctx))


class Voice(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        voicelog.ensure(self.bot.db)

    def seat(self, *uids):
        st = types.SimpleNamespace(self_mute=False, self_deaf=False, mute=False, deaf=False, self_stream=False, self_video=False)
        ch = types.SimpleNamespace(id=100, members=[types.SimpleNamespace(id=u, voice=st) for u in uids])
        return types.SimpleNamespace(id=5, voice_channels=[], stage_channels=[ch])

    def test_no_ghosts(self):
        """С-73: вышел, пока бот был выключен, — снимок после старта его «высаживает»; трибуны в снимке тоже есть."""
        db = self.bot.db
        voicelog.snapshot(db, self.seat(1, 2), ts=1000)
        voicelog.snapshot(db, self.seat(2, 3), ts=2000)
        rp = voicelog.replay(db, 5, 1100, 3000)
        self.assertEqual(set(rp["init"]), {"1", "2"})
        self.assertEqual([(e[0], e[1], e[3]) for e in rp["events"]], [(2000, 1, "leave"), (2000, 3, "join")])

    def test_live_does_not_repeat(self):
        """С-247: последнее событие не приходит снова из-за округления времени."""
        async def fn(c, bot, cog, g, sess):
            voicelog.ensure(bot.db)
            ts = time.time() - 5.0437
            bot.db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, ts) VALUES(5,1,100,'join',?)", ts)
            ev = (await (await c.get("/g/5/voice.json")).json())["events"]
            self.assertEqual(len(ev), 1)
            last = json.dumps(ev[-1][0])
            self.assertEqual((await (await c.get(f"/g/5/voice.json?since={last}")).json())["events"], [])
        Site().run_app(fn)

    def test_nick_does_not_break_page(self):
        """М-12: ник «<!--<script>» не ломает страницу записи войса."""
        async def fn(c, bot, cog, g, sess):
            voicelog.ensure(bot.db)
            bot.db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, ts) VALUES(5,?,100,'join',?)", LEAD, time.time() - 5)
            cog.voice_users = lambda g, u: {str(LEAD): {"n": "<!--<script>", "a": None}}
            t = await (await c.get("/g/5?tab=voice")).text()
            self.assertNotIn("<!--<script>", t)
            self.assertEqual(json.loads(t.split('id="vdata">')[1].split("</script>")[0])["users"][str(LEAD)]["n"], "<!--<script>")
        Site().run_app(fn)


class Public(unittest.TestCase):
    """Страница семьи: аноним не заставляет бота ходить в Discord, мёртвых приглашений нет."""

    def make(self, may=True):
        bot, g = make_bot()
        bot.db.gset(5, "site:public", "1")
        ch = MagicMock()
        ch.permissions_for.return_value.create_instant_invite = may
        ch.create_invite = AsyncMock(return_value=types.SimpleNamespace(code="new", url="https://discord.gg/new"))
        bot.ch.return_value = ch
        bot.fetch_invite = AsyncMock()
        return bot, g, ch, w.Web(bot)

    def test_no_flood(self):
        """С-178."""
        async def go():
            bot, g, ch, cog = self.make(may=False)
            for _ in range(5):
                self.assertIsNone(await cog.invite_for(g))
            ch.create_invite.assert_not_awaited()
            bot, g, ch, cog = self.make()
            ch.create_invite.side_effect = discord.Forbidden(MagicMock(status=403), "нет")
            for _ in range(5):
                await cog.invite_for(g)
            self.assertEqual(ch.create_invite.await_count, 1)
        asyncio.run(go())

    def test_dead_invite(self):
        """С-66: приглашение отозвали — кнопка ведёт на новое."""
        async def go():
            bot, g, ch, cog = self.make()
            for _ in range(3):
                self.assertEqual(await cog.invite_for(g), "https://discord.gg/new")
            self.assertEqual((ch.create_invite.await_count, bot.fetch_invite.await_count), (1, 0))
            await cog.family_invite_gone(types.SimpleNamespace(guild=g, code="new"))
            self.assertIsNone(bot.db.gget(5, "site:invite"))
            bot.db.gset(5, "site:invite", "old")  # отозвали, пока бот был выключен
            bot.fetch_invite.side_effect = discord.NotFound(MagicMock(status=404), "нет")
            self.assertEqual(await cog.invite_for(g), "https://discord.gg/new")
        asyncio.run(go())

    def test_picture_of_disconnected(self):
        """М-6: семью отключили — и картинка её страницы больше не отдаётся."""
        async def fn(c, bot, cog, g, sess):
            bot.db.gset(5, "site:public", "1")
            bot.home_guilds = []
            with patch("core.uploads.resolve", return_value=(__file__, "x")):
                self.assertEqual((await c.get("/f/5/img")).status, 404)
        Site().run_app(fn)


class Support(unittest.TestCase):
    def test_tickets(self):
        """С-195: видны самые старые, есть счёт и страницы, спам закрывается без ответа."""
        async def fn(c, bot, cog, g, sess):
            cog.owner_ids = lambda: {LEAD}
            cog.ensure_tickets()
            for i in range(45):
                bot.db.q("INSERT INTO web_tickets(user_id, topic, text, ts, status) VALUES(1,'bug',?,1,'human')", f"обращение-{i}-")
            page = cog.tickets_block(sess)
            self.assertIn("ждут ответа 45", page)
            self.assertIn("обращение-0-", page)
            self.assertIn("обращение-44-", cog.tickets_block(sess, 3))
            r = await c.post("/admin/ticket/1", data={"csrf": w.csrf_of(sess), "do": "close"}, allow_redirects=False)
            self.assertEqual(r.status, 302)
            self.assertNotIn("обращение-0-", cog.tickets_block(sess))
            self.assertFalse(any(k.kwargs.get("name") == "web-ticket-answer" for k in bot.spawn.call_args_list))
        Site().run_app(fn)

    def test_privacy_is_honest(self):
        """С-30, С-196: страница говорит про голос, протоколы, модерацию и сеть; стирание по просьбе работает."""
        text = " ".join(privacy.PRIVACY.split())
        for word in ("распознавание в сервис Groq", "Протокол собрания", "90 дней", "Модерация", "Когда ты в сети", "Как удалить"):
            self.assertIn(word, text)
        from core import minutes
        self.assertEqual((minutes.KEEP_DAYS, voicelog.KEEP_DAYS, stats.STATS_DAYS, privacy.FLAG_DAYS), (90, 30, 400, 90))
        db = mkdb()
        db.c.executescript(minutes.SCHEMA)
        minutes.add_line(db, 1, 5, 7, "секрет")
        minutes.add_line(db, 1, 5, 8, "другой")
        db.gset(5, "alias:7", "Петя")
        self.assertEqual(privacy.erase(db, 7), 2)
        self.assertEqual([r["user_id"] for r in db.all("SELECT user_id FROM meeting_lines")], [8])

    def test_flags_expire(self):
        """С-196: текст нарушения не лежит в базе вечно."""
        from cogs.journal import Journal
        db = mkdb()
        for d in ("2020-01-01T00:00:00+00:00", discord.utils.utcnow().isoformat()):
            db.q("INSERT INTO flags(guild_id, user_id, content, created_at) VALUES(5,1,'т',?)", d)
        c = Journal.__new__(Journal)
        c.bot = MagicMock(db=db)
        c.bot.get_cog.return_value = None
        db.c.executescript("CREATE TABLE IF NOT EXISTS msg_cache(ts INTEGER);CREATE TABLE IF NOT EXISTS member_log(guild_id INTEGER, ts INTEGER)")
        asyncio.run(Journal.cleanup.coro(c))
        self.assertEqual(db.one("SELECT COUNT(*) n FROM flags")["n"], 1)


class Verify(unittest.TestCase):
    def test_hits_are_kept(self):
        """С-28: вышел с сервера и подтвердил ещё раз — прошлое совпадение видно."""
        one = sensor.with_past(None, {"t": 100, "n": 9, "hits": [["Чит Хаб", "читы"]], "bad": 1})
        two = sensor.with_past(json.dumps(one), {"t": 200, "n": 8, "hits": [], "bad": 1})
        for d in (two, sensor.with_past(json.dumps(two), {"t": 300, "n": 8, "hits": [], "bad": 1})):
            v = sensor.verdict(json.dumps(d))
            self.assertIn("Чит Хаб", v)
            self.assertNotIn("✅", v)

    def test_page_tells_the_truth(self):
        """М-40: карточка не ушла в канал заявок — страница не говорит «заявка у рекрутёров»."""
        from tests import test_sensor

        async def fn(x):
            x.db.q("UPDATE applications SET status='verify'")
            apps = MagicMock(deliver=AsyncMock(return_value=False))
            x.bot.get_cog.side_effect = lambda n: apps if n == "Applications" else None
            _, t = await x.back({"id": "77"}, [])
            self.assertIn("чуть позже", t)
            apps.deliver.return_value = True
            _, t = await x.back({"id": "77"}, [])
            self.assertIn("у рекрутёров", t)
        test_sensor.Verify().run_site(fn)


class Manage(unittest.TestCase):
    def test_roles_only_what_changed(self):
        """М-28: сохранили старую карточку — роль, которую за это время дал другой, остаётся."""
        from tests import test_webmanage as tw

        async def go():
            bot, g, people, roles, staff, jobs = tw.setup_bot()
            cog, m = w.Web(bot), people[tw.TGT]
            a, b, c3 = (MagicMock(id=i, name=str(i)) for i in (901, 902, 903))
            cog.editable_roles = lambda *_: [a, b, c3]
            m.roles, m.add_roles, m.remove_roles = [a, b], AsyncMock(), AsyncMock()
            async with aiohttp.test_utils.TestClient(aiohttp.test_utils.TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                with patch("core.webmanage.role_fits", return_value=True):
                    # открыли, когда была только роль 901; роль 902 дали позже; отмечаем 903 и снимаем 901
                    await c.post(f"/g/5/manage/{tw.TGT}", data={"csrf": w.csrf_of(sess), "do": "roles", "shown": "901,902,903",
                                                               "had": "0,901", "role": "903"}, allow_redirects=False)
            self.assertEqual([x.id for x in m.add_roles.await_args.args], [903])
            self.assertEqual([x.id for x in m.remove_roles.await_args.args], [901])
        asyncio.run(go())

    def test_refused_skip_is_not_logged(self):
        """М-59: рекрутёру отказали — в журнале нет «тест пропущен»."""
        from tests import test_webmanage as tw

        async def go():
            bot, g, people, roles, staff, jobs = tw.setup_bot()
            bot.get_cog("Applications").skip_exam = AsyncMock(return_value="⛔ Пропустить тест могут только совет")
            cog = w.Web(bot)
            cog.announce = AsyncMock()
            async with aiohttp.test_utils.TestClient(aiohttp.test_utils.TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": LEAD, "n": "Рекрутёр", "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                r = await c.post("/exam/5/skip", data={"csrf": w.csrf_of(sess), "uid": str(tw.TGT)}, allow_redirects=False)
                self.assertIn("err=Пропустить", where(r))
                self.assertIn("flash err", await (await c.get(r.headers["Location"])).text())
            cog.announce.assert_not_awaited()
        asyncio.run(go())


class Console(test_webdm.Base):
    def test_edit_needs_right_to_write(self):
        """С-15: где владельцу нельзя писать — нельзя и править, удалять, ставить реакции от лица бота."""
        self.see[OWNER] = test_webdm.perms(view_channel=True, read_message_history=True)

        async def fn(x):
            for what, data in (("edit", {"text": "взлом"}), ("delete", {}), ("react", {"e": "👍"})):
                st, j = await x.post(what, c="10", id="1", **data)
                self.assertEqual((st, "не можешь писать" in j["err"]), (400, True), what)
        self.run_as(OWNER, fn)
        self.history[0].delete.assert_not_awaited()

    def test_say_only_if_heard(self):
        """С-127, С-31: «сказал» — только если прозвучало."""
        self.music.announce.return_value = False

        async def fn(x):
            st, j = await x.post("voice", g="5", c="20", do="say", text="привет")
            self.assertEqual(st, 400)
            self.assertIn("Не прозвучало", j["err"])
        self.run_as(OWNER, fn)

    def test_big_files(self):
        """С-228: три картинки по 4 МБ уходят; файл больше предела Discord — понятный отказ."""
        self.assertEqual(webconsole.file_max(), 10 * 2 ** 20)

        async def fn(x):
            async def send(*sizes):
                f = aiohttp.FormData()
                f.add_field("c", "10")
                for n in sizes:
                    f.add_field("file", b"x" * n, filename="a.png")
                sess = {"k": "s", "u": OWNER, "n": "Я", "a": None, "e": 0}
                jar = {k.key: k.value for k in x.c.session.cookie_jar}
                sess = w.unsign(jar[w.COOKIE]) or sess
                r = await x.c.post("/admin/console/send", data=f, headers={"X-CSRF": w.csrf_of(sess)})
                return r.status, await r.json()
            self.assertEqual((await send(*[4 * 2 ** 20] * 3))[0], 200)
            st, j = await send(11 * 2 ** 20)
            self.assertEqual((st, "до 10 МБ" in j["err"]), (400, True))
        self.run_as(OWNER, fn)

    def test_announce_tells_if_spoke(self):
        """С-31: ни в одном войсе не прозвучало — announce не говорит «сказал»."""
        from cogs.music import Music

        async def go(fail):
            m = Music.__new__(Music)
            m.dn, m.locks, m.hold, m.bot = MagicMock(), {}, {}, MagicMock()
            m.recording = lambda *_: None
            m.player = lambda g: MagicMock(current=None, queue=[], starting=None)
            vc = MagicMock(is_playing=lambda: False, disconnect=AsyncMock())
            m.vc, m.go, m.tts = lambda g: vc, AsyncMock(), AsyncMock(return_value="f")
            m._play_file = AsyncMock(side_effect=RuntimeError("ffmpeg") if fail else None)
            with patch("cogs.music.asyncio.sleep", AsyncMock()):
                return await m.announce(MagicMock(id=5), [1], text="а")
        self.assertFalse(asyncio.run(go(True)))
        self.assertTrue(asyncio.run(go(False)))

    @unittest.skipUnless(shutil.which("node"), "нет node")
    def test_screen(self):
        """М-7, М-76: упоминание внутри ссылки её не ломает; брошенная правка не становится черновиком."""
        html = (config.ASSETS / "console.html").read_text("utf-8")
        js = html[html.index("function esc("):html.index("function toast(")]
        check = js + r"""
const A=require("assert"),N={u:{},r:{},c:{"123456789012345678":"чат"}},h=md("[текст](https://a.ru/<#123456789012345678>)",N);
A(!/href="[^"]*<span/.test(h),h);
"""
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "t.js")
            with open(f, "w", encoding="utf-8") as fh:
                fh.write(check)
            r = subprocess.run(["node", f], capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-900:])
        self.assertIn('S.drafts[S.cur.id]=S.edit?S.keep||"":$("txt").value', html)


if __name__ == "__main__":
    unittest.main()
