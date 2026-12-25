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
        for word in ("в сервис Groq, уходят только фразы, где его позвали", "«Слушаю команды»", "Протокол собрания", "90 дней", "Модерация", "Когда ты в сети", "Как удалить"):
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


def offline():
    """Настоящий бот без сети и файлов."""
    from core.botcore import FamilyBot
    with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", 1):
        return FamilyBot(presences=False)


class Moving(unittest.TestCase):
    """Перенос настроек файлом."""

    def test_everything_moves(self):
        """С-68: все числа, тексты и модули переносятся; порог экзамена не принимаем за секрет."""
        from core import portable
        from core.family import MODULES, NUMBERS, TEXTS
        from cogs.daily import SECRET_GUILD_KEYS
        for k in [f"set:{x}" for x in NUMBERS] + [f"text:{x}" for x in TEXTS] + [f"mod:{m}:{a}" for m, v in MODULES.items() for a in v[1]]:
            self.assertTrue(portable.portable(k), k)
        for k in SECRET_GUILD_KEYS:
            self.assertFalse(portable.portable(k), k)

    def test_import_is_checked(self):
        """С-59: файл проходит те же проверки, что формы; чужая лента новостей сама не включается."""
        from core import portable
        db = mkdb()
        bad = {"relay:rss": "https://x/rss", "set:exam_pass": "мусор", "set:warn_limit": "99999", "salary:king": "5", "dues:amount": "-5",
               "family:color": "red;}", "mod:nope": "1", "mod:hr": "да", "text:situational": "один", "jobs:list": "МВД",
               "apply:form": json.dumps({"nick": ["Пароль от почты", ""]}), "salary:senior": "5000", "ai:primary": "openai"}
        with patch("cogs.applications.FORM_FIELDS", {"nick": ("a", "b", 1)}):
            n = portable.apply(db, 5, bad)
        from core.family import NUMBERS
        self.assertEqual({r["key"]: r["value"] for r in db.all("SELECT key, value FROM guild_settings")},
                         {"set:warn_limit": str(NUMBERS["warn_limit"][3]), "salary:senior": "5000"})
        self.assertEqual((n, len(n.bad)), (2, 11))
        self.assertIn("/ретранслятор rss", " ".join(n.bad))

    def test_no_people_by_default(self):
        """М-8: в файле «чтобы поделиться» нет ID людей и прозвищ."""
        async def fn(c, bot, cog, g, sess):
            bot.db.gset(5, "alias:123456789012345678", "Петя")
            bot.db.gset(5, "set:warn_limit", 4)
            t = await (await c.get("/g/5/export")).text()
            self.assertIn("warn_limit", t)
            self.assertNotIn("123456789012345678", t)
        Site().run_app(fn)

    def test_other_family_name_stays(self):
        """С-69: договор с настоящими «Ульяновы» не превращается в договор с самим собой."""
        from core.family import brand, quote
        db = mkdb()
        for k, v in (("name", "Корлеоне"), ("gen", "Корлеоне")):
            db.gset(5, f"family:{k}", v)
        t = brand(db, 5, f"Стороны: семья {config.FAMILY} и **{quote(config.FAMILY)}** ({quote('сервер ' + config.GAME_SERVER)})")
        self.assertTrue(t.startswith("Стороны: семья Корлеоне и"))
        self.assertIn(config.FAMILY, t.replace("\u2060", ""))
        self.assertIn(config.GAME_SERVER, t.replace("\u2060", ""))


class Rebuild(unittest.TestCase):
    """С-72, С-185: повторная сборка сервера."""

    def test_personal_rights_stay(self):
        from cogs import server_setup as ss

        async def go():
            PO = discord.PermissionOverwrite
            ours, theirs, man, me = (MagicMock(id=i) for i in (1, 2, 3, 4))
            ban, tpl = PO(view_channel=False), {ours: PO(view_channel=True), me: PO(connect=True)}
            ch = MagicMock(overwrites={ours: PO(view_channel=False), theirs: PO(send_messages=True), man: ban})
            ch.name, ch.edit = "общий", AsyncMock()
            fixed = []
            await ss.fix_rights(ch, tpl, {1, 4}, fixed)
            new = ch.edit.await_args.kwargs["overwrites"]
            self.assertEqual((new[man], new[theirs], new[ours], fixed), (ban, PO(send_messages=True), PO(view_channel=True), ["общий"]))
            ch.overwrites = new
            await ss.fix_rights(ch, tpl, {1, 4}, fixed)
            self.assertEqual((ch.edit.await_count, fixed), (1, ["общий"]))  # всё уже так — не трогаем и не пишем
        asyncio.run(go())

    def test_stage_keeps_binding(self):
        from tests import test_layout as tl
        from core.db import DB
        db, stage = DB(":memory:"), MagicMock(spec=discord.StageChannel, id=700)
        db.gset(5, "ch:meeting", 700)
        db.gset(5, "chmap:meeting", 1)
        real = tl.ss.build_server

        async def build(bot, g, progress):
            bot.ch.side_effect = lambda guild, k: stage if k == "meeting" else None
            await real(bot, g, progress)
        with patch.object(tl.ss, "build_server", build):
            _, chans, _ = tl.Build().run_build(db)
        self.assertEqual((db.gget(5, "ch:meeting"), db.gget(5, "chmap:meeting")), ("700", "1"))
        self.assertNotIn("📋 Собрание", [n for n, _ in chans])


class Connecting(unittest.TestCase):
    """Подключение и отключение семей."""

    def make(self):
        from cogs.families import Families
        from core.db import DB
        bot = MagicMock(db=DB(":memory:"), home_id=1, families=set(), voice_sessions={}, _synced_ids=set())
        bot.is_family.side_effect = lambda g: g.id in bot.families
        bot.is_home.side_effect = lambda g: g.id == 1
        bot.set_family.side_effect = lambda g, on: bot.families.add(g.id) if on else bot.families.discard(g.id)
        bot.sync_commands, bot.log = AsyncMock(), AsyncMock()
        self.home, self.g = MagicMock(spec=discord.Guild, id=1), MagicMock(spec=discord.Guild, id=5, owner=MagicMock(send=AsyncMock()))
        self.home.owner.send = AsyncMock(return_value=MagicMock(id=71, channel=MagicMock(id=70)))
        self.botcmd = MagicMock(send=AsyncMock(return_value=MagicMock(id=81, channel=MagicMock(id=80))))
        bot.ch.side_effect = lambda g, k: self.botcmd if g.id == 1 else None
        self.g.name, self.g.icon = "Семья", None
        self.g.system_channel.permissions_for.return_value.send_messages = False
        bot.guilds = [self.home, self.g]
        bot.get_guild.side_effect = lambda i: {1: self.home, 5: self.g}.get(i)
        bot.get_cog.return_value = None
        self.edits = []

        def chan(cid):
            m = MagicMock()
            m.get_partial_message.side_effect = lambda mid: MagicMock(edit=AsyncMock(side_effect=lambda **k: self.edits.append((cid, mid, k))))
            return m
        bot.get_channel.side_effect = chan
        cog = Families(bot)
        cog.sync_foreign = AsyncMock()
        return bot, cog

    def press(self, uid=9):
        return MagicMock(user=MagicMock(id=uid), response=AsyncMock(), followup=AsyncMock())

    def test_request_closed_everywhere(self):
        """С-132, С-133: решение гасит обе копии заявки и саму заявку; «Отказать» по подключённой семье ничего не ломает."""
        async def go():
            bot, cog = self.make()
            bot.db.set("fam:manual", "1")
            self.assertEqual(await cog.site_connect(self.g, MagicMock(id=3)), "sent")
            self.assertEqual(cog.pending(), [self.g])
            await cog.decide(self.press(), True, 5)
            self.assertEqual({(c, m) for c, m, _ in self.edits}, {(70, 71), (80, 81)})
            self.assertTrue(all(k["view"] is None for *_, k in self.edits))
            self.assertIsNone(bot.db.gget(5, "family:requested"))
            late = self.press()
            await cog.decide(late, False, 5)
            self.assertIn("уже подключена", late.response.edit_message.await_args.kwargs["content"])
            self.assertIn(5, bot.families)
            self.assertIsNone(bot.db.gget(5, "family:denied"))
            await cog.shut(self.g)
            self.assertEqual(cog.pending(), [])
            self.assertEqual(await cog.site_connect(self.g, MagicMock(id=3)), "ok")  # одобренная вернулась сама
        asyncio.run(go())

    def test_denied_waits_without_home(self):
        """М-9: бот не видит главный сервер — отключённая семья всё равно сама не подключится."""
        async def go():
            bot, cog = self.make()
            bot.get_guild.side_effect = lambda i: None
            bot.db.gset(5, "family:denied", 1)
            i = self.press(uid=3)
            i.guild, self.g.owner_id = self.g, 3
            await cog.connect(i)
            self.assertEqual(bot.families, set())
            self.assertEqual(cog.pending(), [self.g])
            self.assertIn("ждёт", i.followup.send.await_args.args[0])
        asyncio.run(go())

    def test_shut_stops_everything(self):
        """С-131: отключили семью — войс, запись и музыка остановлены, тесты закрыты."""
        async def go():
            bot, cog = self.make()
            bot.families.add(5)
            jv, music, vc = MagicMock(stop=AsyncMock()), MagicMock(hold={5: 1}), MagicMock(disconnect=AsyncMock())
            music.vc.return_value = vc
            apps, web = MagicMock(sessions={(5, 1): "тест", (6, 1): "чужой"}), MagicMock(ears={5: MagicMock(on=True)})
            bot.get_cog.side_effect = {"Jarvis": jv, "Music": music, "Applications": apps, "Web": web}.get
            await cog.revoke(self.g, "я")
            jv.stop.assert_awaited_once()
            vc.disconnect.assert_awaited_once()
            self.assertEqual((music.hold, set(apps.sessions), web.ears[5].on, bot.families), ({}, {(6, 1)}, False, set()))
        asyncio.run(go())

    def test_old_buttons(self):
        """С-131: старая кнопка на сервере отключённой семьи отвечает «не подключена», а не ведёт в тупик."""
        async def go():
            bot = offline()
            bot.families = {1}
            seen, bot._not_connected = [], AsyncMock()
            parse = seen.append

            def press(gid, cid):
                bot._pressed(parse, {"type": 3, "guild_id": str(gid), "id": "1", "token": "t", "version": 1, "application_id": "1",
                                     "channel_id": "2", "data": {"custom_id": cid, "component_type": 2}})
            with patch("core.botcore.discord.Interaction"):
                press(77, "app:start")
                press(77, "fam:connect")
                press(1, "app:start")
            await asyncio.sleep(0)
            self.assertEqual([d["data"]["custom_id"] for d in seen], ["fam:connect", "app:start"])
            bot._not_connected.assert_awaited_once()
            with patch.object(bot, "_pressed") as gate:  # и настоящий разборщик библиотеки идёт через эту проверку
                bot._connection.parsers["INTERACTION_CREATE"]({"type": 3})
            gate.assert_called_once()
        asyncio.run(go())

    def test_dm_after_invite(self):
        """М-78: в личном сообщении владельцу не обещаем кнопку, которой там нет, а ссылка не протухает."""
        async def go():
            bot, cog = self.make()
            web = MagicMock(started=8080)
            web.base_url.return_value = "https://s.io"
            bot.get_cog.side_effect = {"Web": web}.get
            self.g.system_channel = None
            self.g.text_channels = []
            await cog.on_guild_join(self.g)
            a = self.g.owner.send.await_args
            self.assertNotIn("ниже (или", a.args[0])
            self.assertEqual([b.url for b in a.kwargs["view"].children], ["https://s.io/setup/5"])
        asyncio.run(go())


class GameKey(unittest.TestCase):
    def test_page_does_not_wait_for_queue(self):
        """М-83: идёт загрузка данных — проверка ключа уходит в фон, итог приходит в бот-команды."""
        from core import gameapi as ga, webgame

        async def go():
            bot, g = make_bot()
            ga.ensure(bot.db)
            bot.log, late = AsyncMock(), []
            bot.spawn.side_effect = lambda coro, name=None: late.append(asyncio.ensure_future(coro)) if name == "game-key" else coro.close()
            cog, gate = w.Web(bot), asyncio.Event()
            cog.game_servers = lambda g: [("ro1", "Арбатский")]

            async def probe(key, srv):
                await gate.wait()
                return "RO1"
            with patch.object(webgame, "PROBE_SEC", 0.05), patch.object(ga, "probe", probe), patch.object(ga, "key_of", lambda *_: "k"), \
                    patch.object(ga, "project", lambda *_: ("ro", "x")):
                text, err = await cog.game_key(g, {"server": "ro1"})
                self.assertIn("проверяю", text)
                self.assertIsNone(bot.db.gget(5, "game:sid"))
                gate.set()
                await late[0]
            self.assertEqual(bot.db.gget(5, "game:sid"), "RO1")
            self.assertIn("проверен", bot.log.await_args.args[1])
        asyncio.run(go())


class Upkeep(unittest.TestCase):
    """Память, перезапуск, обновление, ошибки, заказы."""

    def test_memory_without_cache(self):
        """С-201: кэш файлов — не занятая память."""
        from cogs import maintenance as mt
        files = {"/sys/fs/cgroup/memory.current": "1000", "/sys/fs/cgroup/memory.max": "1100",
                 "/sys/fs/cgroup/memory.stat": "anon 300\ninactive_file 600\nactive_file 100"}
        with patch.object(mt, "_read", files.get):
            self.assertEqual(mt.mem_usage(), (400, 1100))
        cog = mt.Maintenance.__new__(mt.Maintenance)
        cog.bot, cog._alerted, cog.alert, cog._probe_ts = MagicMock(home_guilds=[]), set(), AsyncMock(), 0
        cog.host_check, cog.problems = AsyncMock(), lambda: [("mem", "🧠 Память", 1, "занято 90% лимита хостинга")]
        cog.bot.ai_for.return_value.on = cog.bot.ai.on = False
        cog.home = lambda: None
        asyncio.run(mt.Maintenance.watchdog.coro(cog))
        self.assertIn("занято 90%", cog.alert.await_args.args[0])
        self.assertNotIn("не работает", cog.alert.await_args.args[0])

    def test_restart_does_not_hang(self):
        """М-44: зависшее закрытие не держит перезапуск — ни обычный, ни после восстановления базы."""
        from cogs import maintenance as mt

        async def go():
            bot = MagicMock()

            async def close():
                await asyncio.sleep(600)
            bot.close = close
            real = asyncio.wait_for
            with patch.object(mt.asyncio, "sleep", AsyncMock()), patch.object(mt, "_restart_in_place") as again, \
                    patch.object(mt.asyncio, "wait_for", lambda c, timeout: real(c, 0.05)):
                await mt.restart(bot)
            again.assert_called_once_with()
        asyncio.run(go())
        src = open(os.path.join(os.path.dirname(__file__), "..", "cogs", "daily.py"), encoding="utf-8").read()
        self.assertNotIn("self.bot.close()", src)

    def test_start_bat(self):
        """С-164: под start.bat бот не запускает второго себя, а просит перезапустить."""
        from cogs import maintenance as mt
        with patch.dict(os.environ, {"SHVEICAR_BAT": "1"}), patch.object(mt.os, "name", "nt"), patch.object(mt.launcher, "forgive_start"), \
                patch.object(mt.logging, "shutdown"), patch.object(mt.os, "execv") as ex, \
                patch.object(mt.os, "_exit", side_effect=SystemExit) as out, self.assertRaises(SystemExit):
            mt._restart_in_place()
        out.assert_called_once_with(75)
        ex.assert_not_called()
        bat = open(os.path.join(os.path.dirname(__file__), "..", "start.bat"), encoding="utf-8").read()
        self.assertIn('set "SHVEICAR_BAT=1"', bat)
        self.assertLess(bat.index("==75 goto run"), bat.index("if errorlevel 2"))

    def test_forgotten_lock(self):
        """С-200: забытый .git/index.lock не останавливает обновления; не вышло — владелец узнаёт почему."""
        import launcher
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, ".git"))
            lock = os.path.join(d, ".git", "index.lock")
            open(lock, "w").close()
            with patch.object(launcher, "ROOT", d), patch.object(launcher, "git") as git, patch.object(launcher, "log"):
                launcher._git_install("abc")
                self.assertFalse(os.path.exists(lock))
                git.assert_called_once()
                with patch.object(launcher, "current", lambda: "a" * 40), self.assertRaises(OSError):
                    launcher._sync(lambda: "b" * 40, MagicMock(side_effect=OSError("кончилось место")))
                skip = launcher.load_state()["skip"]
                self.assertEqual((skip["sha"], skip["fail"]), ("b" * 40, True))
                from cogs import maintenance as mt
                cog = mt.Maintenance.__new__(mt.Maintenance)
                cog.bot, cog.tell_owner, cog.home = MagicMock(), AsyncMock(return_value=True), lambda: MagicMock()
                cog.bot.is_closed.return_value = False
                with patch.object(mt.asyncio, "sleep", AsyncMock()), patch.object(launcher, "mark_alive"):
                    asyncio.run(cog.still_alive())
                    asyncio.run(cog.still_alive())
                self.assertEqual(cog.tell_owner.await_count, 1)
                self.assertIn("кончилось место", cog.tell_owner.await_args.args[2])

    def test_developer_can_update(self):
        """М-88: разработчик, принявший заказ, может и обновить бота."""
        from cogs import maintenance as mt
        cog = mt.Maintenance.__new__(mt.Maintenance)
        cog.bot = MagicMock(db=mkdb(), home_id=1, guilds=[])
        cog.bot.get_guild.return_value = MagicMock(owner_id=10)
        cog.bot.db.set("dev:user", "77")
        cog.fetch_update = AsyncMock(return_value=(False, "✅ Уже последняя версия."))
        for uid, ok in ((77, True), (10, True), (5, False)):
            i = MagicMock(guild=None, user=MagicMock(id=uid), response=AsyncMock(), followup=AsyncMock())
            with patch.object(mt.launcher, "load_state", lambda: {"bad": ""}):
                asyncio.run(cog.do_update(i))
            self.assertEqual(i.followup.send.await_count == 1, ok, uid)


class Errors(unittest.IsolatedAsyncioTestCase):
    """С-202, С-205: ошибка не теряется и не прячется за «шумом»."""

    async def asyncSetUp(self):
        from cogs import errorwatch as ew
        self.ew, self.db = ew, mkdb()
        bot = MagicMock(db=self.db, error_collector=None)
        bot.wait_until_ready = asyncio.Event().wait
        self.dev = MagicMock(send=AsyncMock())
        bot.get_user.return_value = self.dev
        self.db.set("dev:user", 1)
        self.cog = ew.ErrorWatch(bot)
        self.addCleanup(self.cog.cog_unload)

    def emit(self, exc):
        import logging
        self.cog.collector.emit(logging.LogRecord("family-bot.t", logging.ERROR, __file__, 1, "сбой", (), (type(exc), exc, exc.__traceback__)))

    def boom(self, inner, outer=None, cause=False):
        try:
            try:
                raise inner
            except Exception as e:
                if outer is None:
                    raise
                raise outer from (e if cause else None) if cause else outer
        except Exception as e:  # noqa: BLE001
            return e

    async def test_bug_inside_timeout_is_seen(self):
        self.emit(self.boom(asyncio.TimeoutError(), KeyError("x")))  # опечатка внутри except TimeoutError
        self.emit(self.boom(asyncio.TimeoutError()))  # сам обрыв — шум
        self.emit(self.boom(ConnectionResetError(), RuntimeError("сеть"), cause=True))  # подняли явно из-за обрыва — тоже
        self.cog.flush()
        rows = self.db.all("SELECT title FROM bot_errors")
        self.assertEqual(len(rows), 1)
        self.assertIn("KeyError", rows[0]["title"])

    async def test_closed_dm_is_repeated(self):
        self.dev.send.side_effect = discord.Forbidden(MagicMock(status=403), "закрыто")
        self.emit(self.boom(ValueError("a")))
        await self.cog.report()
        self.dev.send.side_effect = None
        await self.cog.report()
        self.assertIn("ValueError", self.dev.send.await_args.kwargs["embed"].description)
        self.dev.send.reset_mock()
        await self.cog.report()
        self.dev.send.assert_not_awaited()

    async def test_slow_buttons_once_a_day(self):
        late = discord.NotFound(MagicMock(status=404), {"code": 10062, "message": "Unknown interaction"})
        for _ in range(4):
            self.emit(self.boom(late))
        await self.cog.report()
        self.assertEqual(self.db.all("SELECT * FROM bot_errors"), [])
        self.assertIn("4 раз", self.dev.send.await_args.args[0])
        self.emit(self.boom(late))
        self.dev.send.reset_mock()
        await self.cog.report()
        self.dev.send.assert_not_awaited()

    async def test_broken_module_is_named(self):
        from discord.ext import commands
        for name in ("cogs.music", "cogs.hub"):
            self.emit(self.boom(commands.ExtensionFailed(name, self.boom(ImportError("нет")))))
        self.cog.flush()
        titles = {r["title"] for r in self.db.all("SELECT title FROM bot_errors")}
        self.assertEqual(len(titles), 2)
        self.assertTrue(any("cogs.music" in t and "ImportError" in t for t in titles))

    async def test_collector_before_modules(self):
        import importlib
        import logging
        bot = offline()
        ready = []

        async def load(name, **_):  # класс берём из модуля, который сейчас загружен: другие тесты перезагружают модули
            now_ = importlib.import_module("cogs.errorwatch").ErrorCollector
            ready.append(now_ in {type(h) for h in logging.getLogger().handlers} and bot.error_collector is not None)
            raise asyncio.CancelledError
        logging.getLogger().removeHandler(self.cog.collector)
        with patch.object(bot, "load_extension", load), patch("core.appemoji.sync", AsyncMock()), \
                patch("core.keycare.seal_later", AsyncMock()), patch("core.keycare.tell_lost", AsyncMock()), \
                self.assertRaises(asyncio.CancelledError):
            await bot.setup_hook()
        logging.getLogger().removeHandler(bot.error_collector)
        self.assertEqual(ready, [True])


class Orders(unittest.TestCase):
    """С-165, М-43: заказы доработок не застревают, и бот не говорит о том, чего не сделал."""

    def make(self, answers, status="ready"):
        from tests import test_devrequests as td
        cog, gh, home = td.make(answers)
        cog.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, pr, sha, status, created, updated) "
                     "VALUES(1,1,'x',12,30,'abc',?,?,0)", status, int(time.time()))
        return cog, gh

    def row(self, cog):
        return cog.bot.db.one("SELECT * FROM dev_requests")

    def press(self, cog, ok=True):
        i = MagicMock(user=MagicMock(id=1), response=AsyncMock(), followup=AsyncMock(), message=MagicMock(edit=AsyncMock()))
        asyncio.run(cog.decide(i, 1, ok))
        return i.followup.send.await_args.args[0]

    def test_new_commit_after_check(self):
        cog, _ = self.make({("PUT", "/repos/o/r/pulls/30/merge"): (409, {})})
        self.assertIn("пришлю новое", self.press(cog))
        self.assertEqual(self.row(cog)["status"], "coded")

    def test_conflict(self):
        ans = {("PUT", "/repos/o/r/pulls/30/merge"): (405, {}), ("GET", "/repos/o/r/pulls/30"): (200, {"mergeable": True}),
               ("PUT", "/repos/o/r/pulls/30/update-branch"): (202, {})}
        cog, _ = self.make(ans)
        self.assertIn("Подтянул", self.press(cog))
        self.assertEqual(self.row(cog)["status"], "coded")
        cog, _ = self.make({**ans, ("GET", "/repos/o/r/pulls/30"): (200, {"mergeable": False})})
        self.assertIn("пересекается", self.press(cog))
        self.assertEqual(self.row(cog)["status"], "ready")

    def test_closed_dm_retries(self):
        cog, gh = self.make({("GET", "/repos/o/r/pulls/30"): (200, {"head": {"sha": "abc"}, "state": "open"}), (
            "GET", "/repos/o/r/commits/abc/check-runs"): (200, {"check_runs": [{"status": "completed", "conclusion": "success"}]})}, "coded")
        cog.notify = AsyncMock(return_value=False)
        asyncio.run(cog.step_coded(gh, "t", "o/r", self.row(cog)))
        self.assertEqual(self.row(cog)["status"], "coded")
        cog.notify.return_value = True
        with patch.dict(cog.step_coded.__globals__, RETRY_SEC=0):  # повтор — не чаще раза в час: час прошёл
            asyncio.run(cog.step_coded(gh, "t", "o/r", self.row(cog)))
        self.assertEqual((self.row(cog)["status"], self.row(cog)["tests"]), ("ready", 1))
        self.assertIsNotNone(cog.ready_view()[0])

    def test_refused_decline(self):
        cog, _ = self.make({("PATCH", "/repos/o/r/pulls/30"): (403, {})})
        self.assertIn("Не вышло закрыть", self.press(cog, ok=False))
        self.assertEqual(self.row(cog)["status"], "ready")

    def test_label_later(self):
        from tests import test_devrequests as td
        cog, gh, home = td.make({("POST", "/repos/o/r/issues/12/labels"): (502, {}), ("POST", "/repos/o/r/issues"): (201, {"number": 12})})
        cog.can_order = lambda *_: True
        said = asyncio.run(cog.order(home, MagicMock(id=1), "сделай кнопку, вот ключ gsk_abcdefghijklmnop123"))
        self.assertIn("Пробую сам", said)
        self.assertNotIn("gsk_abc", str(gh.calls))
        self.assertEqual(self.row(cog)["labeled"], 0)
        gh.answers = {("POST", "/repos/o/r/issues/12/labels"): (200, {})}
        asyncio.run(cog.step_queued(gh, "t", "o/r", self.row(cog)))
        self.assertEqual(self.row(cog)["labeled"], 1)


class Drafts(unittest.TestCase):
    """С-63, М-74: черновики объявлений."""

    def test_edit_while_drawing(self):
        async def go():
            bot, g = make_bot()
            cog = w.Web(bot)
            cog.api_dm, cog.api_out = AsyncMock(), lambda d: {"id": d["id"]}
            did = bot.db.q("INSERT INTO api_drafts(guild_id, user_id, channel_id, title, text, image_mode, image_file, created) "
                           "VALUES(5,?,1,'т','старый','ai','old.png',0)", LEAD).lastrowid
            gate = asyncio.Event()

            async def draw(*_a, **_k):
                await gate.wait()
                return "new.png"
            cog.api_make_image, cog.api_user = draw, AsyncMock(return_value=LEAD)

            def req(act, body):
                return MagicMock(method="POST", can_read_body=True, json=AsyncMock(return_value=body),
                                 match_info={"what": "drafts", "did": str(did), "act": act})
            with patch("core.webapi.uploads.drop_post") as drop:
                slow = asyncio.create_task(cog.h_api_inner(req("image", {"image": "ai"})))
                await asyncio.sleep(0)
                await cog.h_api_inner(req("edit", {"text": "новый", "redraw": False}))
                drop.assert_not_called()  # пока рисуем, прежняя картинка на месте
                gate.set()
                await slow
                row = bot.db.one("SELECT * FROM api_drafts")
                self.assertEqual((row["text"], row["image_file"]), ("новый", "new.png"))
                drop.assert_called_once_with(5, "old.png")
        asyncio.run(go())

    def test_buttons_stay_after_failure(self):
        async def go():
            bot, g = make_bot()
            cog = w.Web(bot)
            cog.owner_ids = lambda: {LEAD}
            did = bot.db.q("INSERT INTO api_drafts(guild_id, user_id, title, text, created) VALUES(5,?,'т','т',0)", LEAD).lastrowid
            cog.api_publish = AsyncMock(return_value=(None, "нет прав"))
            i = MagicMock(user=MagicMock(id=LEAD), response=AsyncMock(), edit_original_response=AsyncMock())
            await cog.api_button(i, "pub", did)
            self.assertNotIn("view", i.edit_original_response.await_args.kwargs)
            cog.api_publish.return_value = ("https://d", None)
            await cog.api_button(i, "pub", did)
            self.assertIsNone(i.edit_original_response.await_args.kwargs["view"])
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
