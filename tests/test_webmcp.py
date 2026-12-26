# -*- coding: utf-8 -*-
"""Бот в Claude владельца (core/webmcp): протокол обоих поколений, вход по ключу, инструменты — только просмотр и без секретов."""
import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
import zipfile
from unittest.mock import patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from discord.ext import tasks  # noqa: E402

from cogs import daily, web as w  # noqa: E402
from core import analyst, mcpactions, webapi, webmcp  # noqa: E402
from core.db import DB  # noqa: E402
from tests.discord_stand import CHAT, GID, LOGS, ROLES, Stand, ow  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402
from tests.test_web_js import NODE, check  # noqa: E402

KEY = "shvc_" + "k" * 43
M = webmcp.META
CAPS = {M + "protocolVersion": webmcp.MODERN, M + "clientCapabilities": {}, M + "clientInfo": {"name": "Новый клиент"}}


def msg(method, mid=1, **params):
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}


def modern(method, name=None, **params):
    """→ (тело, заголовки) по правилам 2026-07-28."""
    head = {"MCP-Protocol-Version": webmcp.MODERN, "Mcp-Method": method, **({"Mcp-Name": name} if name else {})}
    return msg(method, **({"name": name} if name else {}), _meta=CAPS, **params), head


class Site(unittest.TestCase):
    """Сайт с выдуманной семьёй: протокол и вход."""

    def go(self, fn, key=True):
        async def run():
            bot, g = make_bot()
            self.bot, self.cog = bot, w.Web(bot)
            self.owners = {LEAD}
            self.cog.owner_ids = lambda: self.owners
            if key:
                bot.db.set(webmcp.HASH, webapi.token_hash(KEY))
                bot.db.set(webmcp.USER, LEAD)
            async with TestClient(TestServer(self.cog.make_app())) as c:
                self.c = c
                await fn()
        with patch.object(webapi, "FAIL_PAUSE", 0):
            asyncio.run(run())

    async def ask(self, body, headers=None, status=200, key=KEY):
        r = await self.c.post("/mcp", data=body if isinstance(body, (bytes, str)) else json.dumps(body),
                              headers={**({"Authorization": f"Bearer {key}"} if key else {}), "Content-Type": "application/json", **(headers or {})})
        text = await r.text()
        self.assertEqual(r.status, status, text[:300])
        self.answer = r
        return json.loads(text) if text else None

    async def fails(self, code, body, headers=None, status=400):
        d = await self.ask(body, headers, status)
        self.assertEqual(d["error"]["code"], code, d)
        return d

    def test_actions_are_locked(self):
        """Замок mcpactions.READY=False: о действиях Claude не знает и позвать их не может, на сайте их нет."""
        async def fn():
            names = [t["name"] for t in (await self.ask(msg("tools/list")))["result"]["tools"]]
            self.assertEqual(set(webmcp.TOOLS) - set(names), set(mcpactions.ACTS))
            for name in mcpactions.ACTS:
                d = await self.ask(msg("tools/call", name=name, arguments={}))
                self.assertIn("Нет такого инструмента", d["error"]["message"])
            text = (await self.ask(msg("initialize", protocolVersion=webmcp.LEGACY[0], capabilities={}, clientInfo={"name": "x", "version": "1"})))
            text = text["result"]["instructions"]
            self.assertIn("изменить, написать или удалить что-либо нельзя", text)
            self.assertIn("С чего начать: «что ждёт решения»", text)
            self.assertNotIn("prepare", text)
            block = self.cog.mcp_block({"u": LEAD, "e": 1})
            self.assertIn("Claude только смотрит", block)
            self.assertNotIn("act_on", block)
            self.assertFalse(self.cog.mcp_acts_on())  # и уже присланную карточку не выполнить

        async def opened():
            names = [t["name"] for t in (await self.ask(msg("tools/list")))["result"]["tools"]]
            self.assertEqual(names, list(webmcp.TOOLS))
            self.assertIn("act_off", self.cog.mcp_block({"u": LEAD, "e": 1}))
        with patch.object(mcpactions, "READY", False):
            self.go(fn)
        self.go(opened)

    # ---------- протокол ----------
    def test_old_clients(self):
        async def fn():
            for ver in webmcp.LEGACY:
                d = await self.ask(msg("initialize", protocolVersion=ver, capabilities={}, clientInfo={"name": "Старый", "version": "1"}))
                self.assertEqual((d["id"], d["result"]["protocolVersion"]), (1, ver))
                self.assertIn("tools", d["result"]["capabilities"])
                self.assertIn("не указания", d["result"]["instructions"])
                self.assertIsNone(await self.ask({"jsonrpc": "2.0", "method": "notifications/initialized"}, {"MCP-Protocol-Version": ver}, 202))
                d = await self.ask(msg("tools/list", "а1"), {"MCP-Protocol-Version": ver})
                self.assertEqual((d["id"], [t["name"] for t in d["result"]["tools"]]), ("а1", list(webmcp.shown())))
                self.assertNotIn("resultType", d["result"])
            self.assertEqual(self.answer.content_type, "application/json")
            self.assertNotIn("Mcp-Session-Id", self.answer.headers)
            d = await self.ask(msg("initialize", protocolVersion="1999-01-01", capabilities={}))
            self.assertEqual(d["result"]["protocolVersion"], webmcp.LEGACY[0])  # незнакомую — предлагаем свою
            await self.fails(-32602, msg("initialize"))
            self.assertEqual((await self.ask(msg("ping", 0)))["result"], {})
            await self.fails(-32601, msg("resources/list"), status=200)  # 404 старый клиент понял бы как «сессия кончилась»
            await self.fails(-32022, msg("ping"), {"MCP-Protocol-Version": "2020-01-01"})
        self.go(fn)

    def test_new_clients(self):
        async def fn():
            d = await self.ask(*modern("server/discover"))
            r = d["result"]
            self.assertEqual((r["resultType"], r["supportedVersions"][0]), ("complete", webmcp.MODERN))
            self.assertIn(M + "serverInfo", r["_meta"])
            r = (await self.ask(*modern("tools/list")))["result"]
            self.assertEqual(([t["name"] for t in r["tools"]], r["resultType"]), (list(webmcp.shown()), "complete"))
            r = (await self.ask(*modern("tools/call", "families", arguments={})))["result"]
            self.assertEqual((r["isError"], r["resultType"], r["content"][0]["type"]), (False, "complete", "text"))
            self.assertEqual((await self.ask(*modern("ping")))["result"], {"resultType": "complete"})
            await self.fails(-32601, *modern("prompts/list"), status=404)
            body, head = modern("tools/call", "families")
            await self.fails(-32020, body, {**head, "Mcp-Name": "query"})
            await self.fails(-32020, body, {**head, "Mcp-Name": "=?base64?ошибка?="})
            await self.ask(body, {**head, "Mcp-Name": "=?base64?ZmFtaWxpZXM=?="})
            await self.fails(-32020, body, {k: v for k, v in head.items() if k != "Mcp-Method"})
            await self.fails(-32020, body, {**head, "MCP-Protocol-Version": "2025-11-25"})
            await self.fails(-32602, msg("tools/list"), {k: v for k, v in head.items() if k != "Mcp-Name"})  # нет _meta
            body, head = modern("tools/list")
            body["params"]["_meta"] = {**CAPS, M + "protocolVersion": "2030-01-01"}
            d = await self.fails(-32022, body, {**head, "MCP-Protocol-Version": "2030-01-01"})
            self.assertEqual((d["error"]["data"]["requested"], d["id"]), ("2030-01-01", 1))
            self.assertIn(webmcp.MODERN, d["error"]["data"]["supported"])
        self.go(fn)

    def test_bad_requests(self):
        async def fn():
            for method in ("get", "delete", "put"):
                r = await getattr(self.c, method)("/mcp", headers={"Authorization": f"Bearer {KEY}"})
                self.assertEqual((r.status, r.headers["Allow"], r.content_type), (405, "POST", "application/json"))
            for raw in ("{", b"\xff\xfe", "[" * 200_000, ""):
                await self.fails(-32700, raw)
            for bad in (5, "\"x\"", {"id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 1}, {"jsonrpc": "2.0", "id": None, "method": "ping"},
                        {"jsonrpc": "2.0", "id": True, "method": "ping"}, {"jsonrpc": "2.0", "id": {}, "method": "ping"}):
                await self.fails(-32600, bad)
            await self.fails(-32602, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": [1]})
            await self.fails(-32602, msg("tools/call", name="rm"), status=200)
            await self.fails(-32602, msg("tools/call", name=["x"]), status=200)
            await self.fails(-32602, msg("tools/call", name="families", arguments="x"), status=200)
            for args in ({"sql": 5.5}, {}, {"sql": "SELECT 1", "лишнее": 1}, {"sql": "DELETE FROM people"}, {"sql": "SELECT 1", "family": "нет такой"}):
                r = (await self.ask(msg("tools/call", name="query", arguments=args)))["result"]
                self.assertTrue(r["isError"] and r["content"][0]["text"], args)
            d = await self.ask(json.dumps(msg("ping", "\ud83d")))  # половинка эмодзи не роняет ответ
            self.assertEqual(d["result"], {})
        self.go(fn)

    def test_big_body(self):
        async def fn():
            await self.fails(-32600, msg("ping", pad="я" * 600_000), status=413)
            await self.ask(msg("ping", pad="x" * 900_000))
        self.go(fn)

    def test_batch(self):
        async def fn():
            note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            d = await self.ask([msg("ping", 1), note, msg("tools/list", 2), msg("нет", 3), 7, msg("initialize", 4, protocolVersion="2025-03-26")])
            self.assertEqual([x.get("id") for x in d], [1, 2, 3, None, 4])
            self.assertEqual([x["error"]["code"] for x in d if "error" in x], [-32601, -32600, -32600])
            self.assertIsNone(await self.ask([note], status=202))
            await self.fails(-32600, [])
            await self.fails(-32600, [msg("ping")] * 11)
            await self.fails(-32600, [msg("ping")], {"MCP-Protocol-Version": "2025-06-18"})  # пакеты отменили
        self.go(fn)

    # ---------- вход ----------
    def test_key(self):
        async def fn():
            ping = msg("ping")
            await self.ask(ping)
            await self.ask(ping, {"X-Api-Key": KEY}, key=None)
            self.bot.db.set(webapi.HASH, webapi.token_hash("shv_другой"))
            self.bot.db.set(webapi.USER, LEAD)
            for bad in (None, "x", KEY[:-1], "shv_другой".encode().decode("latin-1"), self.bot.db.get(webmcp.HASH)):  # и ключ объявлений не подходит
                d = await self.ask(ping, status=401, key=bad)
                self.assertTrue(self.answer.headers["WWW-Authenticate"].startswith("Bearer"))
                self.assertNotIn("result", d)
            self.assertIsNone(await self.cog.key_owner(KEY, webapi.HASH, webapi.USER))  # и наоборот
            self.owners = {OWNER}
            await self.ask(ping, status=401)  # больше не владелец бота
            self.owners = {LEAD}
            self.bot.db.q("DELETE FROM settings WHERE key=?", webmcp.HASH)
            await self.ask(ping, status=401)  # отозван
        self.go(fn)

    def test_wrong_key_waits(self):
        async def fn():
            slept = []

            async def sleep(sec):
                slept.append(sec)
            with patch.object(webapi.asyncio, "sleep", sleep), patch.object(webapi, "FAIL_PAUSE", 1.5):
                await self.cog.key_owner("чужой", webmcp.HASH, webmcp.USER)
            self.assertEqual(slept, [1.5])
        self.go(fn)

    def test_origin(self):
        async def fn():
            for ok in ("https://claude.ai", "https://claude.com", w.DEFAULT_URL):
                await self.ask(msg("ping"), {"Origin": ok})
            for bad in ("https://evil.example", "https://claude.ai.evil.example", "null", "http://claude.ai", ""):
                await self.ask(msg("ping"), {"Origin": bad}, 403)
        self.go(fn)

    def test_rate(self):
        async def fn():
            for _ in range(webmcp.PER_MIN - 3):
                self.cog.mcp_rate()
            d = await self.ask([msg("ping", i) for i in range(5)])
            self.assertEqual(["error" in x for x in d], [False] * 3 + [True] * 2)  # пакетом предел не обойти
            await self.ask(msg("ping"), status=429)
            self.assertGreater(int(self.answer.headers["Retry-After"]), 0)
            self.cog.mcp_calls = type(self.cog.mcp_calls)(t - 61 for t in self.cog.mcp_calls)
            await self.ask(msg("ping"))
        self.go(fn)

    def test_admin_card(self):
        async def fn():
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            self.c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            db, form = self.bot.db, {"csrf": w.csrf_of(sess), "a": "new"}
            await self.c.post("/admin/mcpkey", data={**form, "csrf": "x"}, allow_redirects=False)
            self.assertIsNone(db.get(webmcp.HASH))
            self.owners = {OWNER}
            await self.c.post("/admin/mcpkey", data=form, allow_redirects=False)
            self.assertIsNone(db.get(webmcp.HASH))
            self.owners = {LEAD}
            r = await self.c.post("/admin/mcpkey", data=form)
            html = await r.text()
            token = re.search(r'value="(shvc_[\w-]{40,})"', html)[1]
            self.assertIn("no-store", r.headers["Cache-Control"])
            self.assertIn("Скопировать", html)
            self.assertEqual((db.get(webmcp.HASH), db.get(webmcp.USER)), (hashlib.sha256(token.encode()).hexdigest(), str(LEAD)))
            self.assertFalse([r for r in db.all("SELECT value FROM settings") if token in str(r["value"])])  # сам ключ не хранится
            for i in range(25):
                await self.ask(msg("initialize", protocolVersion="2025-11-25", clientInfo={"name": f"<b>клиент{i}"}), key=token)
            await self.ask(msg("tools/call", name="query", arguments={"sql": "SELECT 'тайный вопрос'"}), key=token)
            page = await (await self.c.get("/admin")).text()
            self.assertIn("Бот в твоём Claude", page)
            self.assertIn("/mcp</code>", page)
            self.assertNotIn(token, page)
            self.assertNotIn("тайный вопрос", page)
            self.assertNotIn("<b>клиент", page)
            self.assertIn("Запрос к данным", page)
            self.assertEqual(db.one("SELECT COUNT(*) n FROM mcp_log")["n"], webmcp.LOG_KEEP)
            if NODE:
                for js in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S):
                    self.assertEqual(check(js)[0], 0, js[:200])
            await self.c.post("/admin/mcpkey", data={**form, "a": "off"}, allow_redirects=False)
            self.assertIsNone(db.get(webmcp.HASH))
            await self.ask(msg("ping"), status=401, key=token)
        self.go(fn, key=False)

    def test_words_of_requests_stay_out_of_log(self):
        async def fn():
            async def boom(*_, **__):
                raise RuntimeError("тайный вопрос")
            with patch.object(self.cog, "mcp_query", boom), self.assertLogs("family-bot", "INFO") as got:
                r = (await self.ask(msg("tools/call", name="query", arguments={"sql": "SELECT 1"})))["result"]
            self.assertTrue(r["isError"])
            self.assertNotIn("тайный", "".join(got.output) + r["content"][0]["text"])
        self.go(fn)


class Copies(unittest.TestCase):
    def test_key_leaves_no_copy_and_does_not_revive(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "family.db")
            db = DB(path)
            db.set(webmcp.HASH, "отпечаток-ключа")
            db.set(webapi.HASH, "старый-отпечаток-объявлений")  # у ключа объявлений была та же слабость
            db.set(webmcp.USER, 98)
            z = zipfile.ZipFile(daily.make_backup(path))
            out = os.path.join(d, "copy.db")
            with open(out, "wb") as f:
                f.write(z.read(z.namelist()[0]))
            c = sqlite3.connect(out)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'web:mcp%' OR key LIKE 'web:api%'").fetchone()[0], 0)
            c.close()
            old = daily.host_backup(path, folder=os.path.join(d, "backups"))  # копия на хосте — с ключом
            db.q("DELETE FROM settings WHERE key IN (?,?,?)", webmcp.HASH, webmcp.USER, webapi.HASH)
            daily.restore_into(db.c, old)
            self.assertIsNone(db.get(webmcp.HASH))  # отозванный ключ из старой копии не вернулся
            self.assertIsNone(db.get(webapi.HASH))
            db.c.close()


SECRETS = {"ai:gemini": "AIzaСЕКРЕТ-gemini-0000000000", "ai:groq": "gsk_SECRETgroq000000", "forum:pass": "ПарольФорума-777", "forum:login": "ЛогинФорума-777",
           "forum:cookies": "КукиФорума-777", "game:key": "КлючИгры-777", "dev:gh_token": "ТокенГит-777", "ai:cloudflare": "КлючОблака-777"}
LEAKED = "gsk_" + "Q" * 30  # человек сам прислал ключ в чат


class Tools(unittest.IsolatedAsyncioTestCase):
    """Настоящий бот со своими модулями поверх сервера в памяти."""

    async def asyncSetUp(self):
        st = self.st = Stand()
        st.roles[0]["permissions"] = str(discord.Permissions(view_channel=True, read_message_history=True).value)
        st.channels[LOGS]["permission_overwrites"] = [ow(GID, deny=("view_channel",))]
        for uid, name, roles in ((1, "Никита Ульянов", ("member", "leader")), (2, "Ваня Петров", ("member",)), (3, "Коля Ветров", ("member",)),
                                 (4, "Коля Снегов", ("member",))):
            st.person(uid, name, roles)
        ready = patch.object(mcpactions, "READY", True)
        ready.start()
        self.addCleanup(ready.stop)
        with patch.object(tasks.Loop, "start"):  # фоновые проверки тут ни к чему: им нужна сеть
            await st.start()
            for ext in ("activity", "gatherings", "daily", "treasury", "forumwatch", "context_menus", "assistant", "maintenance", "recruit", "jobs",
                        "journal", "errorwatch", "choices", "garage", "quests"):
                await st.bot.load_extension(f"cogs.{ext}")
        self.addAsyncCleanup(st.stop)
        bot = self.bot = st.bot
        self.db = bot.db
        self.db.set("home_guild", GID)
        st.event("guild_create", {"id": "700", "name": "Чужая семья", "owner_id": "97", "roles": [{"id": "700", "name": "@everyone", "permissions": "0", "position": 0}],
                                  "emojis": [], "features": [], "channels": [], "members": [st.people[1]], "voice_states": [], "member_count": 1,
                                  "premium_tier": 0, "premium_subscription_count": 0})
        await st.settle()
        bot.families.add(700)
        self.g = st.guild
        self.cog = w.Web(bot)
        self.addAsyncCleanup(self.cog.mcp.clear)
        self.db.set("dev:user", 1)
        self.fill()
        self.server = TestServer(self.cog.make_app())
        self.c = TestClient(self.server)
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)
        await st.settle()
        st.log.clear()

    def fill(self):
        from core import quest
        db, now = self.db, int(time.time())
        iso = lambda days: (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()  # noqa: E731
        db.set(webmcp.HASH, webapi.token_hash(KEY))
        db.set(webmcp.USER, 1)
        db.set("web:secret", "СекретСайта-777")
        for k, v in SECRETS.items():
            db.gset(GID, k, v)
        db.gset(GID, "forum:last_ok", now)
        db.gset(GID, "mod:forum", "1")
        db.gset(GID, "mod:hr:quest", "1")
        db.gset(GID, "alias:2", "Вано")
        for uid, days in ((1, 0), (2, 9), (3, 1), (4, 1)):
            db.q("INSERT OR REPLACE INTO activity(guild_id, user_id, voice_seconds, messages, last_seen) VALUES(?,?,7200,40,?)", GID, uid, iso(days))
        db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at) VALUES(?,2,1,'опоздал на сбор',?)", GID, iso(3))
        db.q("INSERT INTO fines(guild_id, user_id, actor_id, amount, reason, ts) VALUES(?,2,1,30000,'за гонки',?)", GID, now)
        db.q("INSERT INTO applications(guild_id, user_id, nick, static_id, status, created_at) VALUES(?,55,'Пётр Новый','104777','new',?)", GID, iso(1))
        db.q("INSERT INTO applications(guild_id, user_id, nick, static_id, status, created_at, decided_at) VALUES(?,2,'Ваня Петров','104589','accepted',?,?)",
             GID, iso(60), iso(59))
        db.q("INSERT INTO appeals(guild_id, user_id, kind, anon, topic, text, created_at, message_id) VALUES(?,3,'жалоба',1,'Тема обращения',"
             "'ТекстАнонима-777',?,1)", GID, iso(1))
        db.q("INSERT INTO treasury_pending(guild_id, actor_id, kind, summary, ts) VALUES(?,1,'tx','Выплата <@2> 50 000',?)", GID, now)
        db.q("INSERT INTO events(message_id, guild_id, data, created_at) VALUES(5,?,?,?)", GID,
             json.dumps({"what": "Капт", "ts": now + 7200, "yes": [2], "author": 1}), iso(0))
        for tid, who, member, status in ((11, "Ваня Петров", 2, "pending"), (12, "Коля Ветров", 3, "reviewed")):
            db.q("INSERT INTO forum_cases(guild_id, thread_id, title, url, kind, role, defendant, member_id, applicant, status, body, created_ts) VALUES"
                 "(?,?,?,?,'жалоба','defendant',?,?,'Истец Иванов',?,'ТелоЖалобы-777',?)", GID, tid, f"Жалоба на {who}", f"https://forum/{tid}", who,
                 member, status, now - 86400)
        db.q("INSERT INTO kb_docs(guild_id, title, category, content) VALUES(?,'Уголовный кодекс','laws',?)", GID,
             "Статья 12.3. Кража автомобиля. Наказание — лишение свободы до 4 лет.\n" * 3)
        self.bot.kb.invalidate()
        quest.save_tasks(db, GID, [{"id": "acc", "kind": "number", "q": "Счёт", "open": True}, {"id": "hid", "kind": "text", "q": "Скрытое", "open": False}])
        for uid in (1, 2):
            for task, value in (("acc", "555"), ("hid", "СкрытыйОтвет-777")):
                db.q("INSERT INTO quest_answers(guild_id, user_id, task, value, ts) VALUES(?,?,?,?,?)", GID, uid, task, value, now)
        db.q("INSERT INTO bot_errors(sig, title, sample, count, last_ts) VALUES('a','KeyError в cogs/music.py','след ошибки',3,?)", now)
        fresh = dt.datetime.now(dt.timezone.utc).isoformat()
        for cid, uid, text in ((CHAT, 2, f"Я улетел в отпуск, вот ключ {LEAKED}"), (CHAT, 3, "привет всем"), (LOGS, 3, "улетел тайно")):
            self.st.last = max(self.st.last, discord.utils.time_snowflake(discord.utils.utcnow()))
            m = self.st.message(cid, {"content": text}, author=uid)
            self.st.messages[int(m["id"])]["timestamp"] = fresh

    async def call(self, tool, ok=True, **args):
        r = await self.c.post("/mcp", json=msg("tools/call", name=tool, arguments=args), headers={"Authorization": f"Bearer {KEY}"})
        d = await r.json()
        out = d["result"]
        text = out["content"][0]["text"]
        self.assertEqual(out["isError"], not ok, text[:500])
        self.assertLessEqual(len(text), webmcp.ROOM)
        return text

    ALL = (("families", {}), ("overview", {}), ("person", {"name": "Ваня"}), ("tables", {}), ("query", {"sql": "SELECT * FROM people"}),
           ("query", {"sql": "SELECT * FROM voice"}), ("query", {"sql": "SELECT * FROM newbie_form"}), ("query", {"sql": "SELECT * FROM journal"}),
           ("chat_search", {"words": "улетел"}), ("forum_cases", {}), ("law_search", {"question": "кража автомобиля"}), ("bot_health", {}), ("actions", {}), ("action_status", {}))

    async def test_families_and_choice(self):
        t = await self.call("families")
        self.assertIn(str(GID), t)
        self.assertIn("ГЛАВНАЯ", t)
        self.assertNotIn("Чужая", t)
        for other in ("700", "Чужая семья"):  # там он просто участник
            self.assertNotIn("id 700", await self.call("tables", ok=False, family=other))
        await self.call("tables", family="стенд")
        await self.call("tables", family=str(GID))
        self.db.gset(GID, "role:leader", 1)  # перестал руководить — семья закрылась сразу
        await self.call("overview", ok=False)

    async def test_overview(self):
        t = await self.call("overview")
        for need in ("Заявки в семью: 1", "Пётр Новый: новая", "Обращения к руководству: 1", "Подтвердить в казне: 1", "Выплата @Ваня Петров 50 000", "Капт", "Тема обращения",
                     "KeyError в cogs/music.py", "Суды и жалобы"):
            self.assertIn(need, t)
        self.assertNotRegex(t, r"<@|<t:")

    async def test_person(self):
        t = await self.call("person", name="Ваня")
        for need in ("Ваня Петров", "опоздал на сбор", "30000", "за 7 дней", "104589", "Дней без активности: 9"):
            self.assertIn(need, t)
        for same in ("104589", "Вано", "ваня петров"):
            self.assertIn("опоздал на сбор", await self.call("person", name=same))
        t = await self.call("person", ok=False, name="Коля")
        self.assertIn("Ветров", t)
        self.assertIn("Снегов", t)
        self.assertIn("ждёт решения", await self.call("person", name="Пётр Новый"))  # на сервере нет — но заявка есть
        await self.call("person", ok=False, name="Зигмунд' OR 1=1 --")

    async def test_query(self):
        t = await self.call("query", sql="SELECT person, days_silent FROM people WHERE in_family=1 AND on_vacation=0 AND days_silent>=7")
        self.assertIn("Ваня Петров | 9", t)
        self.assertNotIn("Коля", t)
        self.assertIn("people — ", await self.call("tables"))
        for bad in ("DELETE FROM people", "SELECT value FROM guild_settings", "SELECT * FROM sqlite_master", "SELECT 1; SELECT 2", "SELECT нет FROM people"):
            await self.call("query", ok=False, sql=bad)
        big = await self.call("query", sql="WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<290) SELECT x, "
                                           "printf('%200d', x) || 'я' AS y, printf('%0200d', x) z FROM c")
        self.assertIn("Ответ обрезан", big)

    async def test_space_is_kept_between_calls(self):
        made, real = [], analyst.Space.__init__

        def init(sp, *a, **kw):
            made.append(sp)
            real(sp, *a, **kw)
        with patch.object(analyst.Space, "__init__", init):
            for _ in range(3):
                await self.call("query", sql="SELECT COUNT(*) FROM people")
            await self.call("query", ok=False, sql="SELECT плохо")
            await self.call("person", name="Ваня")
            self.assertEqual(len(made), 1)
            self.cog.mcp.have[1, GID][2] -= webmcp.KEEP + 1  # постояла — собираем свежую, старую закрываем
            await self.call("query", sql="SELECT COUNT(*) FROM people")
            self.assertEqual(len(made), 2)
            with self.assertRaises(sqlite3.ProgrammingError):
                made[0].c.execute("SELECT 1")
            with patch.object(analyst.Space, "l_warns", side_effect=RuntimeError("сбой")):
                await self.call("query", ok=False, sql="SELECT * FROM warns")
            self.assertIn("опоздал", await self.call("query", sql="SELECT * FROM warns"))  # недогруженную базу выбросили
        await asyncio.gather(*(self.call("query", sql=f"SELECT {i} FROM people") for i in range(5)))

    async def test_chat_search(self):
        t = await self.call("chat_search", words="улетел отпуск")
        self.assertIn("Ваня Петров: Я улетел", t)
        self.assertIn("https://discord.com/channels/", t)
        self.assertNotIn("тайно", t)  # канал, которого владелец не видит
        self.assertIn("привет всем", await self.call("chat_search", person="Коля Ветров", channel="общий"))
        self.assertNotIn("логи", await self.call("chat_search", ok=False, words="улетел", channel="нет-такого"))
        await self.call("chat_search", ok=False)
        async with self.cog.mcp_chat:
            await self.call("chat_search", ok=False, words="улетел")
        self.db.gset(GID, "mod:assistant:history", "0")
        await self.call("chat_search", ok=False, words="улетел")

    async def test_forum_cases(self):
        t = await self.call("forum_cases", status="open")
        self.assertIn("Жалоба на Ваня Петров", t)
        self.assertNotIn("Коля", t)
        t = await self.call("forum_cases", person="Коля Ветров")
        self.assertIn("Дел: 1", t)
        self.assertNotIn("Ваня", t)
        await self.call("forum_cases", ok=False, status="любые")

    async def test_law_search(self):
        t = await self.call("law_search", question="кража автомобиля", part="laws")
        self.assertIn("лишение свободы до 4 лет", t)
        self.assertIn("Уголовный кодекс", await self.call("law_search", question="ыъыъ", part="laws"))  # не нашлось — какие есть документы

    async def test_health(self):
        t = await self.call("bot_health")
        for need in ("Версия", "Сторож", "ИИ семьи", "KeyError"):
            self.assertIn(need, t)

    async def test_nothing_changes(self):
        self.st.sit(2, 602)  # сидит в войсе: обычный аналитик дописал бы его сессию в базу
        await self.st.settle()
        self.bot.voice_sessions[GID, 2] = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
        self.st.log.clear()

        def look():
            tables = [r[0] for r in self.db.all("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name") if r[0] != "mcp_log"]
            return {t: hashlib.sha256(repr([tuple(r) for r in self.db.all(f'SELECT * FROM "{t}"') if r[0] != "mcp_log"]).encode()).hexdigest()
                    for t in tables}
        was = look()
        for tool, args in self.ALL:
            await self.call(tool, **args)
        await self.st.settle()
        now = look()
        self.assertEqual([t for t in now if now[t] != was[t]], [])
        self.assertEqual({m for m, *_ in self.st.log} - {"GET"}, set())
        t = await self.call("query", sql="SELECT person, minutes FROM voice")
        self.assertRegex(t, r"Ваня Петров \| 1(19|20)")  # но сидящих сейчас видно

    async def test_no_secrets(self):
        text = ""
        for tool, args in self.ALL:
            text += await self.call(tool, **args)
        for word in (*SECRETS.values(), "СекретСайта", "ТекстАнонима", "СкрытыйОтвет", "ТелоЖалобы", LEAKED, KEY, self.db.get(webmcp.HASH)):
            self.assertNotIn(word, text)
        self.assertIn("555", text)  # открытые ответы — на месте

    async def test_every_tool_is_checked(self):
        self.assertEqual({t for t, _ in self.ALL}, set(webmcp.TOOLS) - {"prepare"})  # он один что-то пишет: tests/test_mcp_actions
        for name, spec in webmcp.TOOLS.items():
            self.assertEqual(spec["annotations"]["readOnlyHint"], name != "prepare", name)
            self.assertTrue(name in ("families", "action_status") or "family" in spec["inputSchema"]["properties"], name)
        self.assertIn(ROLES["leader"], [r.id for r in self.g.get_member(1).roles])


if __name__ == "__main__":
    unittest.main()
