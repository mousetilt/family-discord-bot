# -*- coding: utf-8 -*-
"""Враждебная проверка части e3: бывшие замы в закрытых каналах, вход в общем кэше, письма заказчику по кругу, «вышел с сервера», чужой текст
в форме, обновление через start.bat, цвет семьи, чужие слова в объявлениях."""
import asyncio
import importlib
import io
import json
import os
import shutil
import subprocess
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import family, portable, sensor, uploads, webstyle
from core.db import DB
from tests.test_layout import role

PO = discord.PermissionOverwrite


class OldRoles(unittest.TestCase):
    """Сменили на сайте роль зама с А на Б и собрали сервер: доступ А в закрытых каналах снимается, о чужих ролях с доступом говорим."""

    def setUp(self):
        self.ss = importlib.import_module("cogs.server_setup")
        self.db, self.said, self.last = DB(":memory:"), [], {}
        bot = self.bot = MagicMock(db=self.db)
        g = self.g = MagicMock(spec=discord.Guild)
        g.id, g.roles, g.categories, g.channels = 5, [], [], []
        self.own, self.n = {i: role(i, name, 20) for i, name in ((900, "Бывшие замы"), (901, "Замы"), (950, "Гости проекта"))}, 0
        for r in self.own.values():
            r.__lt__.return_value, r.is_bot_managed.return_value = False, False
        g.get_role.side_effect, g.get_channel.return_value = self.own.get, None
        self.db.gset(5, "role:deputy", 901)
        self.db.gset(5, "rolemap:deputy", 1)

        async def new_role(name, **k):
            self.n += 1
            r = self.own[1000 + self.n] = role(1000 + self.n, name, 1)
            r.__lt__.return_value, r.is_bot_managed.return_value = False, False
            return r

        async def new_channel(name, **k):
            self.n += 1
            c = MagicMock(spec=discord.TextChannel, id=3000 + self.n, channels=[])
            c.name = name
            return c
        g.create_role, g.create_category, g.create_text_channel, g.create_voice_channel = new_role, new_channel, new_channel, new_channel
        g.me.id, g.default_role.id = 4, 5
        g.me.top_role.__le__ = lambda s, o: False
        bot.is_home.return_value, bot.feature.return_value = False, True
        bot.role.side_effect = lambda gg, k: self.own.get(int(self.db.gget(5, f"role:{k}") or 0))
        bc = self.bc = MagicMock(spec=discord.TextChannel, id=777, topic="x")
        bc.name = "бот-команды"
        bc.overwrites = {self.own[i]: PO(view_channel=True, send_messages=True) for i in (900, 950)}

        async def edit(**k):
            bc.overwrites = k.get("overwrites", bc.overwrites)
        bc.edit = edit
        bot.ch.side_effect = lambda gg, k: bc if k == "botcmd" else None

    def build(self):
        self.said.clear()

        async def progress(t):
            self.said.append(t)
        with patch.object(self.ss, "hide_voices_from_friends", AsyncMock(return_value=0)):
            asyncio.run(self.ss.build_server(self.bot, self.g, progress))
        return "\n".join(self.said)

    def sees(self, i):
        p = self.bc.overwrites.get(self.own[i])
        return bool(p and p.view_channel)

    def test_told_then_removed(self):
        text = self.build()  # первая сборка после обновления: кому права давал бот, ещё не записано — говорим о чужих ролях
        self.assertTrue(self.sees(901))
        self.assertIn("«Бывшие замы» — бот-команды", text)
        self.db.gset(5, "role:deputy", 900)  # зама снова сменили: 901 → 900
        text = self.build()
        self.assertEqual((self.sees(900), self.sees(901)), (True, False))  # прошлой должности доступ закрыт
        self.assertTrue(self.sees(950))  # роль семьи не трогаем, но говорим
        self.assertIn("«Гости проекта»", text)
        self.assertNotIn("Замы»", text)


class Site(unittest.TestCase):
    def test_public_picture_has_no_login(self):
        """Картинку публичной страницы может запомнить любой прокси: входа в ответе быть не должно."""
        from cogs import web as w
        from tests.test_billing import Site as Stand
        from tests.test_web import LEAD

        async def fn(c, bot, cog, g, sess):
            bot.db.gset(5, "site:public", "1")
            bot.home_guilds = [g]
            old = w.sign({"k": "s", "u": LEAD, "n": "x", "e": int(time.time()) + 4 * 86400})
            c.session.cookie_jar.clear()
            with patch.object(uploads, "resolve", lambda *a: (os.path.abspath("bot.py"), "image")):
                r = await c.get("/f/5/img", headers={"Cookie": f"{w.COOKIE}={old}"})
            self.assertEqual((r.status, r.headers.get("Set-Cookie")), (200, None))
            r = await c.get("/", headers={"Cookie": f"{w.COOKIE}={old}"})  # на странице вход продлевается, и её никто не запоминает
            self.assertIn(w.COOKIE, r.headers.get("Set-Cookie", ""))
            self.assertIn("no-store", r.headers["Cache-Control"])
        Stand().run_app(fn)

    @unittest.skipUnless(shutil.which("node"), "нет node")
    def test_text_belongs_to_person(self):
        """Общий компьютер: набранное одним человеком не появляется у другого."""
        js = webstyle.JS[webstyle.JS.index("// картинка больше предела"):webstyle.JS.index("window.addEventListener('pageshow'")]
        code = "const SRC=" + json.dumps("function go(){}\n" + js) + r""";
const store={};
function page(url,ref,action,who){const on={},el={name:"text",tagName:"TEXTAREA",type:"textarea",value:"",defaultValue:"",dispatchEvent(){}};
 const f={elements:[el],method:"post",getAttribute:()=>action,querySelectorAll:()=>[],parentNode:{insertBefore(){}}},u=new URL("https://s.io"+url);
 const env={location:{pathname:u.pathname,search:u.search,origin:u.origin,reload(){}},sessionStorage:{getItem:k=>store[k]||null,setItem(k,v){store[k]=v},removeItem(k){delete store[k]}},
 performance:{getEntriesByType:()=>[{type:"navigate"}]},Event:class{},alert(){},setTimeout(){},
 document:{body:{getAttribute:()=>who},referrer:ref,forms:action?[f]:[],addEventListener(n,h){(on[n]=on[n]||[]).push(h)},createElement:()=>({appendChild(){}}),querySelector:()=>null}};
 new Function(...Object.keys(env),SRC)(...Object.values(env));
 return{el,send(v){el.value=v;on.submit.forEach(h=>h({target:f,defaultPrevented:false,preventDefault(){}}))},
  click(href){on.click.forEach(h=>h({target:{closest:s=>s.includes(href)?{}:null}}))}}}
const out=[],err="/support?err=x",back="https://s.io/support";
page("/support","https://s.io/","/support","a1").send("ЛИЧНОЕ А");
out.push(page(err,back,"/support","a1").el.value);
page("/","https://discord.com/",null,"b2");
out.push(page("/support","https://s.io/","/support","b2").el.value);
page("/support","https://s.io/","/support","a1").send("ЛИЧНОЕ А");
page(err,back,"/support","a1").click("/logout");
out.push(page(err,"https://s.io/","/support","").el.value);
page("/support","https://s.io/","/support","").send("без входа");
out.push(page(err,back,"/support","a1").el.value);
console.log(JSON.stringify(out));"""
        r = subprocess.run(["node", "-e", code], capture_output=True, timeout=30)
        self.assertEqual(json.loads(r.stdout.decode("utf8") or r.stderr.decode("utf8")[-400:]), ["ЛИЧНОЕ А", "", "", "без входа"])


class Orders(unittest.TestCase):
    def test_customer_gets_one_letter(self):
        """У владельца бота закрыта личка: заказчик не получает «готов» каждые три минуты."""
        from tests import test_devrequests as td
        pull = {("GET", "/repos/o/r/pulls/30"): (200, {"head": {"sha": "abc"}, "state": "open"}),
                ("GET", "/repos/o/r/commits/abc/check-runs"): (200, {"check_runs": [{"status": "completed", "conclusion": "success", "name": "check"}]})}
        cog, gh, home = td.make(pull)
        db = cog.bot.db
        db.q("INSERT INTO dev_requests(guild_id,user_id,text,issue,pr,sha,status,created,updated) VALUES(1,2,'x',12,30,'abc','coded',?,0)", int(time.time()))
        shut = discord.Forbidden(MagicMock(status=403, reason="x"), {"code": 50007, "message": "Cannot send"})
        owner, customer = MagicMock(send=AsyncMock(side_effect=shut)), MagicMock(send=AsyncMock())
        cog.bot.get_user.side_effect = lambda i: {1: owner, 2: customer}[i]
        cog.bot.home_id, cog.bot.get_guild.return_value = 100, home

        def step():
            asyncio.run(cog.step_coded(gh, "t", "o/r", db.one("SELECT * FROM dev_requests")))
        with patch.dict(cog.step_coded.__globals__, log=MagicMock()):
            for _ in range(4):
                step()
            self.assertEqual((customer.send.await_count, owner.send.await_count), (1, 1))
            db.gset(1, "devreq:told:1", f"abc:{int(time.time()) - 4000}")  # прошёл час, личку открыли
            owner.send.side_effect = None
            step()
        self.assertEqual((customer.send.await_count, owner.send.await_count), (1, 2))
        self.assertEqual(db.one("SELECT status FROM dev_requests")["status"], "ready")


class Sensor(unittest.TestCase):
    def check(self, hits, here, old=None):
        return sensor.with_past(old and json.dumps(old), {"t": 100, "n": 9, "hits": hits, "bad": 1}, here)

    def test_past_by_server(self):
        one = self.check([["Cheat Shop", "читы", "7"]], {"7": "Cheat Shop"})
        same = self.check([["Cheat Shop", "продажа читов", "7"]], {"7": "Cheat Shop"}, one)  # семья сменила пометку
        off = self.check([], {"7": "Cheat Shop"}, one)  # сервер убрали из списка — человек на нём остался
        gone = self.check([], {"8": "Другой"}, one)
        for d in (same, off):
            self.assertEqual(d["past"], [])
            self.assertNotIn("вышел", sensor.verdict(json.dumps(d)))
        self.assertIn("потом вышел с сервера", sensor.verdict(json.dumps(gone)))

    def test_old_record_without_id(self):
        d = self.check([], {"8": "Другой"}, {"t": 5, "n": 3, "hits": [["Чит Хаб", "читы"]], "bad": 1})
        text = sensor.verdict(json.dumps(d))
        self.assertIn("раньше было совпадений: 1", text)
        self.assertNotIn("вышел", text)  # сервер мог просто сменить название


class Restart(unittest.TestCase):
    def test_update_from_bat_installs_code(self):
        from cogs import maintenance as mt

        class Out(Exception):
            pass

        def leave(code):
            raise Out(code)
        for via, code in ((True, 76), (False, 75)):
            with patch.dict(os.environ, {"SHVEICAR_BAT": "1"}), patch.object(mt.os, "name", "nt"), patch.object(mt.os, "_exit", leave), \
                    patch.object(mt.launcher, "forgive_start"), patch.object(mt.logging, "shutdown"), self.assertRaises(Out) as e:
                os.environ.pop("SHVEICAR_PC", None)
                mt._restart_in_place(via_launcher=via)
            self.assertEqual(e.exception.args[0], code)
        bat = io.open("start.bat", encoding="utf-8").read()
        update = bat[bat.index(":update"):]
        self.assertIn("if %errorlevel%==76 goto update", bat)
        self.assertIn("launcher.sync_git", update)
        self.assertIn("goto deps", update)
        self.assertLess(bat.index(":deps"), bat.index("fc /b requirements.txt"))


class Words(unittest.TestCase):
    def test_color(self):
        self.assertEqual([portable.check("family:color", v) for v in ("D01418", "#d01418")], ["d01418"] * 2)
        with self.assertRaises(ValueError):
            portable.check("family:color", "красный")

    def test_other_family_words_stay(self):
        db = DB(":memory:")
        db.gset(5, "family:name", "Легасовы")
        db.gset(5, "family:gen", "Легасовых")
        text = "Объявляем войну: Ульяновы нас обидели"
        self.assertIn("Легасовы", family.brand(db, 5, text))  # так и подменялось
        kept = family.brand(db, 5, family.keep(db, 5, text))
        self.assertEqual(kept.replace("\u2060", ""), text)
        self.assertEqual(family.keep(db, 5, "Сбор в восемь"), "Сбор в восемь")  # подменять нечего — текст без невидимых знаков
        self.assertEqual(family.keep(db, 1, text), text)  # у самих Ульяновых — тоже


if __name__ == "__main__":
    unittest.main()
