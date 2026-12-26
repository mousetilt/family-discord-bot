# -*- coding: utf-8 -*-
"""Карточка коннектора против того, что вышло на деле: дела одной карточки влияют друг на друга, чужая запись ЧС, придержанный запрос,
слова человека у другой семьи, ник при приёме, суммы и каналы."""
import asyncio
import json
import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, patch

from cogs import web as w
from core import mcpactions as act, webmcp
from core.parse import fmt_amount
from tests import test_mcp_actions as base, test_webmcp
from tests.discord_stand import CHAT, GID, ROLES

V, DM = base.V, base.DM
NEW = "Ульяновы на Арбатский"  # у другой семьи шаблоны бота заменили бы оба слова


class Cards(base.Everything):
    """Оснастка — от Everything: настоящий бот поверх сервера в памяти."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bl, self.me = self.bot.get_cog("Blacklist"), self.g.get_member(1)
        for rid, key in ((511, "vacation"), (512, "recruiter")):
            self.st.roles.append({"id": str(rid), "name": key, "permissions": "0", "position": 0})
            self.st.event("guild_role_create", {"guild_id": str(GID), "role": self.st.roles[-1]})
            self.db.gset(GID, f"role:{key}", rid)
        self.db.gset(GID, "salary:newbie", 10000)
        self.db.gdel(GID, "salary:member")  # иначе в выплату попал бы сам владелец: она ждёт второго подтверждения
        await self.st.settle()

    def paid(self):
        return sorted((r["user_id"], r["amount"]) for r in self.db.all("SELECT * FROM treasury_tx WHERE kind='out' AND user_id IS NOT NULL"))

    def black(self):
        return [tuple(r) for r in self.db.all("SELECT id, discord_id, static_id, reason, until IS NOT NULL FROM blacklist WHERE active=1 ORDER BY id")]

    def said(self):
        """Всё, что бот отправил, кроме самих карточек."""
        return "\n".join(json.dumps(b, ensure_ascii=False) for b, _ in self.st.sent("POST", "/messages") if "mcpj:" not in json.dumps(b))

    # ---------- 1: дела одной карточки ----------
    async def test_payday_after_what_changes_it(self):
        """Ставка, ранг, отпуск перед выплатой меняют, кому и сколько: такую карточку не шлём и говорим, как разделить."""
        for first in ({"type": "salary_rate_set", "role": "newbie", "amount": "400к"}, {"type": "rank", "users": V, "rank": "newbie"},
                      {"type": "vacation", "users": ["6"], "days": 5}, {"type": "expel", "users": ["6"], "reason": "x"}):
            for pay in ({"type": "salary_ranks"}, {"type": "salary_role", "role": "newbie", "amount": "100к"}):
                ok, text = await self.card(first, pay)
                self.assertFalse(ok, (first, pay))
                self.assertIn("раньше", text)
        ok, text = await self.card({"type": "salary_role", "role": "newbie", "amount": "100к"}, {"type": "rank", "users": V, "rank": "newbie"})
        self.assertTrue(ok, text)
        self.assertEqual(await self.go(), "done", self.job()["result"])
        self.assertEqual(self.paid(), [(6, 100_000), (7, 100_000)])

    async def test_stops_when_the_picture_changed_midway(self):
        """Общая защита: посреди карточки картина разошлась — дальше не делаем и говорим, что сделано, что нет и почему."""
        ok, text = await self.card({"type": "treasury_out", "amount": "5к", "reason": "a"}, {"type": "salary_ranks"}, {"type": "chronicle", "text": "x"})
        self.assertTrue(ok, text)
        real = self.tr.spend

        async def spend(*a, **kw):
            self.db.gset(GID, "salary:newbie", 400_000)  # ставку сменили, пока шло первое дело
            return await real(*a, **kw)
        with patch.object(self.tr, "spend", spend):
            self.assertEqual(await self.go(), "part")
        said = self.job()["result"]
        for need in ("Из казны", "изменилось", "Не сделано", "2.", "3."):
            self.assertIn(need, said)
        self.assertIn("Не сделано: пункты 2, 3.", said)  # коротко и сразу: длинный список может не влезть
        self.assertEqual(self.paid(), [])
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM chronicle WHERE kind='manual'")["n"], 0)

    async def test_switched_off_midway(self):
        await self.card({"type": "treasury_out", "amount": "5к", "reason": "a"}, {"type": "warn", "users": ["4"], "reason": "x"})
        real = self.tr.spend

        async def spend(*a, **kw):
            self.db.set(act.ACT, "0")
            return await real(*a, **kw)
        with patch.object(self.tr, "spend", spend):
            self.assertEqual(await self.go(), "part", self.job()["result"])
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM warns WHERE user_id=4")["n"], 0)

    async def test_undo_takes_the_whole_card(self):
        await self.card({"type": "warn", "users": ["3"], "reason": "а"}, {"type": "warn", "users": ["4"], "reason": "б"})
        self.assertEqual(await self.go(), "done", self.job()["result"])
        await self.help.undo_last(self.g, self.me)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM warns WHERE active=1 AND user_id IN (3, 4)")["n"], 0)

    async def test_chat_card_pays_exactly_the_shown(self):
        """Карточка в самом Discord: платим ровно тем и столько, кто и сколько на ней стоит."""
        ctx = act.context(self.g, self.me, self.g.get_channel(CHAT), "")
        for a in ({"type": "salary_ranks"}, {"type": "salary_role", "role": "newbie", "amount": "100к"}):
            plan = self.help.pin(self.g, [dict(a)])
            shown = [(m.id, n) for m, n in self.tr.pay_pairs(self.g, plan[0])]
            text = self.help.describe(self.g, plan[0])
            self.db.gset(GID, "salary:newbie", 900_000)
            await self.g.get_member(2).add_roles(self.g.get_role(ROLES["newbie"]))
            await self.st.settle()
            self.assertEqual(self.help.describe(self.g, plan[0]), text)
            before = len(self.paid())
            await self.help.run(ctx, plan)
            self.assertEqual(len(self.paid()) - before, len(shown))
            self.assertFalse([x for x in self.paid() if x[1] >= 900_000])

    PAIR = (
        {"type": "warn", "users": V, "reason": "мат"}, {"type": "unwarn", "users": V}, {"type": "rank", "users": V, "rank": "newbie"},
        {"type": "rank", "users": ["6"], "rank": "member"}, {"type": "accept", "users": ["5"], "nick": "Semen_Gost", "static": "778"},
        {"type": "promote_newbies", "min_days": 1, "only_active": False}, {"type": "vacation", "users": ["6"], "days": 5}, {"type": "expel", "users": ["6"], "reason": "x"},
        {"type": "kick", "users": ["6"], "reason": "x"}, {"type": "ban", "users": V, "reason": "x"},
        {"type": "bl_add", "users": ["6"], "static": "777", "reason": "обман"}, {"type": "bl_add", "users": ["5"], "static": "777", "reason": "кража", "days": 1},
        {"type": "bl_add", "static": "777", "reason": "по статику"}, {"type": "nick", "users": ["6"], "nick": "Гоша Новый"}, {"type": "nick", "users": V, "nick": "Иван"},
        {"type": "salary_rate_set", "role": "newbie", "amount": "400к"}, {"type": "salary_ranks"}, {"type": "salary_role", "role": "newbie", "amount": "100к"},
        {"type": "salary_pay", "users": ["2", "6"], "amount": "10к"}, {"type": "treasury_out", "amount": "980к", "reason": "x"}, {"type": "treasury_in", "amount": "1кк"},
        {"type": "car_status", "plate": "A111AA", "status": "repair", "cost": "50к"}, {"type": "fine_add", "users": V, "amount": "30к"},
        {"type": "fine_paid", "users": V}, {"type": "treasury_due", "users": V}, {"type": "mentor_assign", "users": ["6"], "mentor": "1"},
        {"type": "post", "users": V, "post": "recruiter", "add": True}, {"type": "dues_set", "amount": "70к", "period": "week"})

    # строка этих дел ни от чего соседнего не зависит: вторыми их не проверяем — только первыми
    STILL = {"treasury_in", "fine_add", "dues_set", "post", "mentor_assign", "salary_rate_set", "kick", "ban", "treasury_due"}

    def money(self, x, a):
        """Сколько денег карточка обещает провести этим пунктом (расход со знаком минус)."""
        t = a["type"]
        if x["sums"]:
            return -sum(x["sums"].values())
        fixed = {"treasury_out": -980_000, "treasury_in": 1_000_000, "car_status": -50_000, "treasury_due": 50_000, "fine_paid": 70_000}
        return fixed.get(t, 0)

    async def test_pairs(self):
        """Любые два дела над теми же людьми: сделанное совпало с показанным — или отказ, и тогда лишнего не сделано."""
        await self.bl.enter(self.g, self.me, "слил семью", self.g.get_member(4), "777", "Petr_Zloy", 0, expel=False)
        await self.st.settle()
        db0, people0 = sqlite3.connect(":memory:"), json.dumps(self.st.people)
        self.addCleanup(db0.close)
        self.db.c.backup(db0)
        old, tried, half, got, run = self.black()[0], 0, set(), [], self.help.run

        can = act.steps.allowed(self.help, act.context(self.g, self.me, None, ""))  # права тут не меняются, а считать их на каждый шаг долго

        async def noted(*x, **kw):
            res = await run(*x, **kw)
            got.extend(res.got)
            return res
        with patch.object(self.bot.get_cog("Applications"), "welcome", AsyncMock()), patch.object(self.tr, "draw", AsyncMock(return_value=None)), \
                patch.object(self.help, "run", noted), patch.object(act.steps, "allowed", lambda *_: can):
            for a in self.PAIR:
                for b in self.PAIR:
                    if a is b or b["type"] in self.STILL:
                        continue
                    pair = (a["type"], *a.get("users", ()), b["type"], *b.get("users", ()))
                    ok, _ = await self.card(a, b)
                    if ok:
                        tried += 1
                        shown, was = json.loads(self.job()["shown"]), self.tr.balance(GID)
                        got.clear()
                        st, said = await self.go(), self.job()["result"]
                        await self.st.settle()
                        if st != "done":
                            half.add(pair)
                            self.assertRegex(said, r"изменилось|(?:^|\n)[❌⛔⚠]", (pair, st))
                        did = [(x, y) for x, y, ok in zip(shown, (a, b), got, strict=False) if ok]
                        self.assertEqual(st == "done", len(did) == 2, (pair, said))
                        self.assertEqual(self.tr.balance(GID) - was, sum(self.money(x, y) for x, y in did), (pair, said))
                        want = sorted((int(i), s) for x, _ in did for i, s in x["sums"].items())
                        self.assertEqual(self.paid(), want, (pair, said))
                        if not any(f"№{old[0]} " in x["head"] for x, _ in did):  # чужую запись не обещали — её и не тронули
                            self.assertIn(old, self.black(), (pair, said))
                        for x, y in did:
                            if y["type"] == "nick":
                                self.assertEqual(self.g.get_member(int(y["users"][0])).display_name, y["nick"], pair)
                            if y["type"] == "accept":
                                self.assertEqual(self.g.get_member(5).display_name, "Semen Gost [778]", pair)
                                self.assertIn("ник станет: Semen Gost \\[778\\]", x["head"])
                            if y["type"] == "bl_add" and y.get("users"):
                                self.assertIn((int(y["users"][0]), y["reason"]), [(r[1], r[3]) for r in self.black()], (pair, said))
                    if ok:
                        db0.backup(self.db.c)
                        self.bot.get_cog("Assistant").undo.clear()
                        for uid, p in json.loads(people0).items():
                            if self.st.people.get(int(uid)) != p:
                                gone = int(uid) not in self.st.people or self.g.get_member(int(uid)) is None
                                self.st.people[int(uid)] = p
                                self.st.event("guild_member_add" if gone else "guild_member_update", {"nick": None, **p, "guild_id": str(GID)})
                        await self.st.settle()
        self.assertGreater(tried, 250)
        self.assertLess(len(half), tried // 6, half)  # чаще всего говорим сразу, а не посреди дела

    # ---------- 2: чёрный список ----------
    async def test_same_static_is_not_the_same_person(self):
        await self.bl.enter(self.g, self.me, "слил семью", self.g.get_member(4), "777", "Petr_Zloy", 0, expel=False)
        ok, text = await self.card({"type": "bl_add", "users": ["5"], "static": "777", "reason": "опечатка", "days": 1})
        self.assertTrue(ok, text)
        for need in ("такой же Static ID уже в списке", "№1", "слил семью", "навсегда", "не трону"):
            self.assertIn(need, text)
        self.assertNotIn("заменю", text)
        self.assertEqual(await self.go(), "done", self.job()["result"])
        self.assertEqual(self.black(), [(1, 4, "777", "слил семью", 0), (2, 5, "777", "опечатка", 1)])
        self.assertIn("Такой же Static ID", self.job()["result"])
        self.assertEqual(self.bl.find(self.g, self.g.get_member(4))["id"], 1)
        self.assertEqual(self.bl.find(self.g, self.g.get_member(5))["id"], 2)
        await self.bl.take_out(self.g, self.me, 2)  # сняли одного — второй остался
        self.assertEqual([r[0] for r in self.black()], [1])

    async def test_own_record_is_named(self):
        await self.bl.enter(self.g, self.me, "слил семью", self.g.get_member(4), "777", "Petr_Zloy", 0, expel=False)
        ok, text = await self.card({"type": "bl_add", "static": "777", "reason": "другое", "days": 3})
        self.assertTrue(ok, text)
        for need in ("уже в списке", "№1", "Коля Снегов", "слил семью", "навсегда", "заменю причину и срок"):
            self.assertIn(need, text)
        self.assertEqual(await self.go(), "done")
        self.assertEqual(self.black(), [(1, 4, "777", "другое", 1)])

    async def test_blacklist_old_twins(self):
        """Записи только по Static ID — этого же человека; две разных с Discord — чужие."""
        await self.bl.enter(self.g, self.me, "а", None, "777")
        await self.bl.enter(self.g, self.me, "б", self.g.get_member(5), "777")
        self.assertEqual([r[:2] for r in self.black()], [(1, 5)])
        await self.bl.enter(self.g, self.me, "в", self.g.get_member(4), "777", expel=False)
        self.db.q("INSERT INTO blacklist(guild_id, static_id, reason, created_at) VALUES(?,'777','старая','2026-01-01')", GID)
        await self.bl.take_out(self.g, self.me, 3)  # чья она — неизвестно: снимаем только её
        self.assertEqual([r[0] for r in self.black()], [1, 2])

    def app(self, uid, nick, static):
        self.db.q("INSERT INTO applications(guild_id, user_id, nick, static_id, status, created_at) VALUES(?,?,?,?,'denied','2026-12-01')", GID, uid, nick, static)

    async def test_application_only_fills_the_gaps(self):
        """Static и ник в заявке человек пишет сам: записанное руководством они не заменяют, а названное заново — видно, что на что."""
        self.app(4, "Fake_Nick", "999")
        await self.bl.enter(self.g, self.me, "слил семью", self.g.get_member(4), "111", "Petr_Zloy", 30, expel=False)

        def row():
            return tuple(self.db.one("SELECT static_id, nick, until IS NULL FROM blacklist WHERE active=1"))
        ok, text = await self.card({"type": "bl_add", "users": ["4"], "reason": "теперь навсегда"})
        self.assertTrue(ok, text)
        self.assertIn("Static ID 111", text)
        for lie in ("999", "Fake", "→"):
            self.assertNotIn(lie, text)
        self.assertEqual(await self.go(), "done", self.job()["result"])
        self.assertEqual(row(), ("111", "Petr_Zloy", 1))
        await self.bl.enter(self.g, self.me, "командой", self.g.get_member(4), expel=False)
        self.assertEqual(row(), ("111", "Petr_Zloy", 1))
        ok, text = await self.card({"type": "bl_add", "users": ["4"], "static": "222", "reason": "x"})
        self.assertIn("Static ID 111 → 222", text)
        self.assertEqual(await self.go(), "done")
        self.assertEqual(row(), ("222", "Petr_Zloy", 1))

    async def test_traits_from_the_application_are_shown(self):
        """Вместе с человеком в список попадут Static и ник из его заявки, а они могут быть чужими: карточка их называет."""
        self.app(5, "Klown_Pozornyy", "222")
        ok, text = await self.card({"type": "bl_add", "users": ["5"], "reason": "спам"})
        self.assertTrue(ok, text)
        self.assertIn("Static ID 222 (из его заявки)", text)
        self.assertIn("ник Klown\\_Pozornyy (из его заявки)", text)
        self.db.q("UPDATE applications SET static_id='333'")
        self.assertEqual(await self.go(), "refused")
        self.assertEqual(self.black(), [])

    async def test_nobodys_record_is_not_taken_out_with_him(self):
        """Запись только по Static, без Discord: под этим Static двое — чья она, неизвестно, её не трогаем. Один — снимаем вместе с ним."""
        await self.bl.enter(self.g, self.me, "а", self.g.get_member(5), "777", expel=False)
        await self.bl.enter(self.g, self.me, "б", self.g.get_member(4), "777", expel=False)
        self.db.q("INSERT INTO blacklist(guild_id, static_id, reason, created_at) VALUES(?,'777','старая','2026-01-01')", GID)
        ok, text = await self.card({"type": "bl_add", "users": ["5"], "reason": "в"})
        self.assertIn("это другой человек", text)
        self.assertIn("чья это запись, неизвестно", text)
        await self.bl.take_out(self.g, self.me, 1)
        self.assertEqual([r[0] for r in self.black()], [2, 3])
        await self.bl.take_out(self.g, self.me, 2)
        self.assertEqual(self.black(), [])

    async def test_two_with_one_static_on_a_card(self):
        for a, b in (({"users": V, "static": "777"}, {"users": ["3"], "static": "777"}), ({"nick": "Vasya_Pupkin"}, {"users": ["3"], "nick": "vasya pupkin"}),
                     ({"static": "777"}, {"static": "777", "nick": "X"})):
            ok, text = await self.card({"type": "bl_add", "reason": "а", **a}, {"type": "bl_add", "reason": "б", "days": 1, **b})
            self.assertFalse(ok, (a, b))
            self.assertIn("одинаков", text)

    # ---------- 3: придержанный запрос ----------
    async def held(self, payload, meanwhile):
        """Открыть запрос старым ключом, придержать конец тела, пока владелец что-то меняет. → (код, тело)."""
        body, gate = json.dumps(payload).encode(), asyncio.Event()

        async def slow():
            yield body[:10]
            await gate.wait()
            yield body[10:]
        t = asyncio.create_task(self.c.post("/mcp", data=slow(), headers={"Authorization": f"Bearer {test_webmcp.KEY}", "Content-Type": "application/json"}))
        await asyncio.sleep(0.2)
        await meanwhile()
        gate.set()
        r = await t
        return r.status, await r.text()

    async def new_key(self):
        sess = {"k": "s", "u": 1, "n": "Глава", "e": int(time.time()) + 600}
        self.c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
        await self.c.post("/admin/mcpkey", data={"csrf": w.csrf_of(sess), "a": "new"}, allow_redirects=False)

    async def test_held_request_dies_with_the_key(self):
        self.db.q("DELETE FROM mcp_jobs")
        code, _ = await self.held(test_webmcp.msg("tools/call", name="prepare", arguments={"actions": [DM]}), self.new_key)
        self.assertEqual(code, 401)
        self.assertFalse(self.cards())

    async def test_key_is_checked_before_every_tool(self):
        """В одном пакете несколько вызовов: ключ сменили после первого — остальные не выполняются."""
        real, seen = self.cog.mcp_overview, []

        async def once(*a, **kw):
            seen.append(1)
            self.db.set(webmcp.HASH, "другой")
            return await real(*a, **kw)
        batch = [{**test_webmcp.msg("tools/call", name="overview", arguments={}), "id": i} for i in (1, 2)]
        with patch.object(self.cog, "mcp_overview", once):
            r = await self.c.post("/mcp", json=batch, headers={"Authorization": f"Bearer {test_webmcp.KEY}", "MCP-Protocol-Version": webmcp.BATCHES[0]})
            self.assertIn("ключ", json.dumps(await r.json(), ensure_ascii=False).lower())
        self.assertEqual(len(seen), 1)

    async def test_body_has_a_time_limit(self):
        async def wait():
            await asyncio.sleep(0.5)
        with patch.object(webmcp, "BODY_SEC", 0.3):
            code, _ = await self.held(test_webmcp.msg("tools/list"), wait)
        self.assertEqual(code, 408)

    # ---------- 4: слова человека у другой семьи ----------
    async def test_words_of_people_stay(self):
        """«Волковы»: что бы человек ни написал про «Ульяновых», до людей доходит слово в слово."""
        for k, v in (("name", "Волковы"), ("gen", "Волковых"), ("title", "Волковы Family"), ("server", "Невский")):
            self.db.gset(GID, f"family:{k}", v)
        for key in ("warns", "hrlog", "chronicle", "blacklist_ch", "treasury_log", "chat", "diplomacy"):
            self.db.gset(GID, f"ch:{key}", CHAT)
        db0 = sqlite3.connect(":memory:")
        self.addCleanup(db0.close)
        self.db.c.backup(db0)
        words = {"text", "reason", "what", "where", "title", "question", "note", "family", "summary", "defendant", "applicant"}
        for t, bases in base.BASES.items():
            if t in ("kick", "ban", "image", "music_play", "paid_claim"):
                continue
            a = {"type": t, **bases[0]}
            mine = {k: f"{k} {NEW}" for k in a if k in words}
            if not mine:
                continue
            if t in ("gather", "announce"):
                a.pop("at", None)
            ok, text = await self.card({**a, **mine})
            self.assertTrue(ok, (t, text))
            self.assertIn("Ульяновы", text.replace("\u2060", ""), t)
            await self.go()
            await self.st.settle()
            for _ in range(20):
                await asyncio.sleep(0)
            for k in mine:
                self.assertNotIn(f"{k} Волковы", self.said(), t)
                self.assertNotRegex(self.said().replace("\u2060", ""), f"{k} Ульяновы на Невский", t)
            db0.backup(self.db.c)
        self.assertIn("Волковы", self.bot.brand(self.g, "семья Ульяновы"))  # сама подмена работает

    # ---------- 5–9 ----------
    async def test_order_is_public(self):
        a = {"type": "bot_request", "text": "научи бота танцевать"}
        self.assertIn("⚠️ текст сразу увидят все: он публикуется на GitHub", (await self.card(a))[1])
        self.assertIn("публикуется на GitHub", self.help.describe(self.g, a))

    async def test_accept_shows_the_nick(self):
        self.db.q("INSERT INTO applications(guild_id, user_id, nick, static_id, status, created_at) VALUES(?,5,'Klown_Pozornyy','777','new','2026-12-26')", GID)
        n = self.db.one("SELECT MAX(id) n FROM applications")["n"]
        ok, text = await self.card({"type": "accept", "users": ["5"]})
        self.assertTrue(ok, text)
        self.assertIn(f"заявка №{n}", text)
        self.assertIn("ник станет: Klown Pozornyy \\[777\\]", text)
        self.db.q("UPDATE applications SET nick='Drugoy_Nick' WHERE id=?", n)
        self.assertEqual(await self.go(), "refused")
        await self.card({"type": "accept", "users": ["5"]})
        with patch.object(self.bot.get_cog("Applications"), "welcome", AsyncMock()):
            self.assertEqual(await self.go(), "done", self.job()["result"])
        await self.st.settle()
        self.assertEqual(self.g.get_member(5).display_name, "Drugoy Nick [777]")

    async def test_accept_without_application(self):
        ok, text = await self.card({"type": "accept", "users": ["5"]})
        self.assertTrue(ok, text)
        self.assertIn("заявки нет", text)
        self.assertIn("ник не меняю", text)

    async def test_repair_counts_in_the_total(self):
        fix = {"type": "car_status", "plate": "A111AA", "status": "repair", "cost": "50к"}
        ok, text = await self.card({"type": "treasury_out", "amount": "980к", "reason": "x"}, fix)
        self.assertFalse(ok, text)
        self.assertIn("не хватит", text)
        ok, text = await self.card(fix, {"type": "treasury_out", "amount": "980к", "reason": "x"})
        self.assertTrue(ok, text)
        self.assertIn("больше баланса", text)
        self.assertTrue((await self.card({"type": "treasury_in", "amount": "1кк"}, {**fix, "cost": "1.5кк"}))[0])
        await self.card(fix)
        garage = self.bot.get_cog("Garage")
        with patch.object(garage, "repair_cost", AsyncMock(return_value=(None, "⚠️ Расход не записал."))):
            self.assertEqual(await self.go(), "part", self.job()["result"])

    async def test_sums_are_understood_numbers(self):
        for raw, n in (("30.000к", 30_000_000), ("30к", 30_000), ("1.5кк", 1_500_000)):
            text = self.help.describe(self.g, {"type": "warn", "users": [2], "user": 2, "reason": "x", "fine": raw})
            want = act.parse_amount(raw)
            self.assertIn(f"штраф {fmt_amount(want)}", text, (raw, n))
            text = self.help.describe(self.g, {"type": "car_status", "plate": "A111AA", "status": "repair", "cost": raw})
            self.assertIn(f"ремонт {fmt_amount(want)}", text)
        ok, text = await self.card({"type": "car_status", "plate": "A111AA", "status": "repair", "cost": "30.000к"})
        if ok:
            self.assertNotIn("30.000к", text)

    async def test_room_values(self):
        for op, bad in (("limit", ("500", "-1", "много", "3.7", "100")), ("name", ("ы" * 150, "ы" * 99))):
            for v in bad:
                self.assertFalse((await self.card({"type": "room", "op": op, "value": v}))[0], (op, v))
        for op, good in (("limit", ("0", "99", "7")), ("name", ("Кухня", "ы" * 98))):
            for v in good:
                ok, text = await self.card({"type": "room", "op": op, "value": v})
                self.assertTrue(ok, (op, v, text))
                self.assertIn(v, text)

    async def test_gather_says_where(self):
        a = {"type": "gather", "what": "капт", "when": "завтра 19:30"}
        ok, text = await self.card(a)
        self.assertIn(f"<#{CHAT}>", text)
        self.assertIn("прочитаю вслух в войсах", text)
        self.db.gset(GID, "ch:gather", 601)
        self.assertEqual(await self.go(), "refused", self.job()["result"])
        with patch.dict(self.bot._BotBase__cogs):
            self.bot._BotBase__cogs.pop("Music")
            self.assertNotIn("вслух", self.help.describe(self.g, a))

    # ---------- 10: карточки в самом Discord ----------
    def test_plain_signs_stay_as_they_are(self):
        """Цветной вид значка — не «невидимый знак»: «ℹ️», «↔️» на карточке целы, а такой же хвост у буквы виден."""
        for x in ("ℹ️ Я и так не в войсе", "↔️ ◽️ 〰️ Ⓜ️ ©️ 1️⃣ ❤️ 👨‍👩‍👧"):
            self.assertEqual(act.visible(x), x)
        self.assertEqual(act.visible("бан\ufe0f"), "бан⟨U+FE0F⟩")

    async def test_chat_cards_hide_nothing(self):
        for t in ("warn", "ban", "nick", "bl_add", "treasury_out", "announce", "dm", "gather", "case_add", "relation_set", "chronicle"):
            a = {"type": t, **base.BASES[t][0]}
            for k in a:
                if k in ("reason", "nick", "text", "title", "what", "family", "defendant", "summary"):
                    self.clean(self.help.describe(self.g, {**a, k: base.EVIL}).replace("<#", "<#"), (t, k))

    async def test_chat_cards_look_the_same(self):
        d = self.help.describe
        self.assertIn("мат, спам и флуд 30 раз!", d(self.g, {"type": "warn", "user": 2, "reason": "мат, спам и флуд 30 раз!"}))
        self.assertIn("оскорбил @Коля Ветров", d(self.g, {"type": "warn", "user": 2, "reason": "оскорбил <@3>"}))  # упоминание — именем
        self.assertIn("«Привет, как дела?»", d(self.g, {"type": "dm", "user": 2, "text": "Привет, как дела?"}))
        many = d(self.g, {"type": "dm", "user": 2, "text": "Первая\nВторая"})  # строки письма не склеились
        self.assertIn("> Первая\n> Вторая", many)

    async def test_chat_card_reply_cannot_open_a_spoiler(self):
        from cogs.assistant import card_text
        self.assertNotRegex(card_text("ок || [тут](https://evil.example)", ["Бан Вани"]), r"(?<!\\)\|\||\]\(")


for name_ in dir(base.Everything):
    if name_.startswith("test_") and name_ not in vars(Cards):
        setattr(Cards, name_, None)


if __name__ == "__main__":
    unittest.main()
