# -*- coding: utf-8 -*-
"""Действия из Claude владельца (core/mcpactions): готовит Claude, выполняет только кнопка владельца в личке — и всё, чем это пробуют обойти."""
import asyncio
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
import zipfile
from unittest.mock import AsyncMock, patch

import discord

from cogs import daily, web as w
from core import mcpactions as act, steps, toolbox, webapi, webmcp
from core.db import DB
from tests import test_webmcp
from tests.discord_stand import CHAT, GID, ROLES, fail

DM = {"type": "dm", "names": ["Ваня"], "text": "Сдай экзамен"}


class Actions(unittest.IsolatedAsyncioTestCase):
    """Настоящий бот поверх сервера в памяти: MCP → карточка → нажатие → Assistant.run."""
    fill, call = test_webmcp.Tools.fill, test_webmcp.Tools.call

    async def asyncSetUp(self):
        await test_webmcp.Tools.asyncSetUp(self)
        for ext in ("mentorship", "asks"):
            with patch("discord.ext.tasks.Loop.start"):
                await self.bot.load_extension(f"cogs.{ext}")
        with patch.dict(os.environ, {"WEB_DISABLE": "1"}):
            await self.bot.add_cog(self.cog)
        self.bot.add_dynamic_items(act.JobButton)
        for key in ("news", "gather"):
            self.db.gset(GID, f"ch:{key}", CHAT)
        await self.st.settle()
        self.st.log.clear()

    async def prepare(self, *actions, ok=True, **kw):
        return await self.call("prepare", ok=ok, actions=list(actions), **kw)

    def cards(self):
        """Карточки в личке, новые первыми."""
        return [m for _, m in sorted(self.st.messages.items(), reverse=True) if m["channel_id"] == "1" and "mcpj:" in json.dumps(m["components"])]

    def custom(self, a="ok", card=None):
        card = card or self.cards()[0]
        return next(c["custom_id"] for row in card["components"] for c in row["components"] if c["custom_id"].startswith(f"mcpj:{a}"))

    async def press(self, a="ok", uid=1, card=None):
        card = card or self.cards()[0]
        return await self.st.click(uid, self.custom(a, card), message=card)

    def job(self, jid=None):
        return dict(self.db.one("SELECT * FROM mcp_jobs WHERE id=?", jid) if jid else self.db.one("SELECT * FROM mcp_jobs ORDER BY id DESC LIMIT 1"))

    def mails(self):
        """Письма людям (в стенде все лички — один канал): по тексту «Сообщение от руководства»."""
        return [b for b, _ in self.st.sent("POST", "/channels/1/messages") if "от руководства" in json.dumps(b, ensure_ascii=False)]

    # ---------- путь целиком ----------
    async def test_whole_way(self):
        long = "Ребята, экзамен.\n" + "Очень важно. " * 100 + "КОНЕЦ"
        t = await self.prepare({"type": "dm", "names": ["Ваня"], "text": long}, {"type": "warn", "names": ["Коля Ветров"], "reason": "не пришёл"},
                               why="владелец просил")
        self.assertIn("ЕЩЁ НИЧЕГО НЕ СДЕЛАНО", t)
        self.assertIn("Ваня Петров", t)
        self.assertFalse(self.mails())
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM warns WHERE user_id=3")["n"], 0)
        text = self.cards()[0]["embeds"][0]["description"]
        for need in ("Стенд", "Ваня Петров", "Коля Ветров", "не пришёл", "КОНЕЦ", "Пишет Claude: владелец просил"):
            self.assertIn(need, text)
        self.assertIn("ждёт кнопки", await self.call("action_status", id=1))
        said = await self.press()
        self.assertIn("сделано", said)
        self.assertIn("отмени", said)
        self.assertEqual(len(self.mails()), 1)
        self.assertEqual(self.db.one("SELECT moderator_id m FROM warns WHERE user_id=3")["m"], 1)
        t = await self.call("action_status")
        self.assertIn("✅ сделано", t)
        self.assertIn("Выговор Коля Ветров", t)
        await self.bot.get_cog("Assistant").undo_last(self.g, self.g.get_member(1))  # «отмени» работает, как после обычной просьбы
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM warns WHERE user_id=3 AND active=1")["n"], 0)

    async def test_group_and_time_are_pinned(self):
        t = await self.prepare({"type": "dm", "source": "family", "text": "Всем привет"},
                               {"type": "gather", "what": "Капт", "when": "через 2 часа"}, {"type": "announce", "title": "Тема", "text": "Текст новости"})
        for name in ("Ваня Петров", "Коля Ветров", "Коля Снегов"):
            self.assertIn(name, t)
        plan = json.loads(self.job()["plan"])
        self.assertEqual(sorted(plan[0]["_ids"]), [2, 3, 4])
        self.assertRegex(plan[1]["when"], r"^\d\d\.\d\d\.\d{4} \d\d:\d\d$")
        self.assertIn("Текст новости", t)
        self.st.person(9, "Новенький")  # пришёл уже после карточки — ему не уйдёт
        await self.press()
        for _ in range(100):
            if self.job()["status"] != "run":  # письма уходят с паузой, за ними — сбор и объявление
                break
            await asyncio.sleep(0.05)
        self.assertEqual(len(self.mails()), 3)
        self.assertEqual(self.job()["status"], "done", self.job()["result"])

    async def test_filter(self):
        t = await self.prepare({"type": "dm", "filter": {"inactive_days": 7}, "text": "Где ты?"})
        self.assertIn("Ваня Петров", t)
        self.assertNotIn("Ветров", t)

    async def test_big_card_comes_in_parts(self):
        await self.prepare(*({"type": "announce", "title": f"Т{i}", "text": f"начало{i} " + "ы" * 3000 + f" конец{i}"} for i in range(3)))
        texts = [b["embeds"][0]["description"] for b, _ in self.st.sent("POST", "/channels/1/messages")]
        self.assertGreater(len(texts), 1)
        self.assertTrue(all(len(x) <= 4096 for x in texts))
        for i in range(3):
            self.assertIn(f"конец{i}", "".join(texts))
        self.assertEqual(len(self.cards()), 1)  # кнопки — только под последней частью
        self.st.log.clear()
        await self.prepare(*({"type": "announce", "title": f"Т{i}", "text": "ы" * 3500} for i in range(8)), ok=False)
        self.assertFalse(self.st.sent("POST", "/messages"))

    async def test_text_cannot_draw_a_false_card(self):
        await self.prepare({"type": "warn", "names": ["Ваня"], "reason": "мат\n\n**2.** Ничего страшного"},
                           {"type": "announce", "title": "Т", "text": "[правила](https://evil.example)"}, why="ок\n**3.** ложь [тут](https://evil.example)")
        text = self.cards()[0]["embeds"][0]["description"]
        self.assertNotIn("\n**2.** Ничего", text)
        self.assertNotIn("\n**3.**", text)
        self.assertNotRegex(text, r"(?<!\\)\[[^\]]*\]\(")  # адрес ссылки виден, а не спрятан под словом
        self.assertIn(f"<#{CHAT}>", text)

    # ---------- отказы без карточки ----------
    async def test_refused_without_card(self):
        for bad, word in (({"type": "нет_такого"}, "actions"), ({"type": "people"}, "справка"), ({"type": "purge", "count": 5}, "канале"),
                          ({"type": "poll", "question": "?", "options": ["а", "б"]}, "канале"), ({"type": "undo"}, "отмени"),
                          ({"type": "dm", "names": ["Коля"], "text": "привет"}, "Непонятно"),
                          ({"type": "dm", "names": ["Зигмунд"], "text": "привет"}, "не нашёл"),
                          ({"type": "dm", "users": ["2", "777777"], "text": "привет"}, "777777"),
                          ({"type": "dm", "text": "привет"}, "кому"), ({"type": "dm", "names": ["Ваня"]}, "text"),
                          ({**DM, "text": "ы" * 1501}, "1500"), ({**DM, "text": "ключ " + webapi.new_token()}, "ключ"),
                          ({"type": "rank", "names": ["Ваня"], "rank": "царь"}, "rank"),
                          ({"type": "announce", "title": "Т", "text": "т", "at": "когда-нибудь"}, "время"),
                          ({"type": "nick", "users": ["2", "3"], "nick": "Имя"}, "одного"),
                          ({**DM, "_ids": [3]}, "_ids"), ({**DM, "_group": "все"}, "_group"), ({**DM, "лишнее": 1}, "лишнее")):
            t = await self.prepare(DM, bad, ok=False)  # хорошее рядом с плохим тоже не готовим
            self.assertIn(word.lower(), t.lower(), bad)
        for args in ({"actions": []}, {"actions": "dm"}, {"actions": [1]}, {"actions": [DM] * 9}, {}):
            await self.call("prepare", ok=False, **args)
        self.assertFalse(self.cards())
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM mcp_jobs")["n"], 0)

    async def test_modules_and_rights(self):
        self.db.gset(GID, "mod:treasury", "0")
        money = {"type": "treasury_in", "amount": "30к"}
        self.assertNotIn("treasury_in", await self.call("actions"))
        await self.prepare(money, ok=False)
        self.db.gset(GID, "mod:treasury", "1")
        await self.prepare(money)
        self.db.gset(GID, "mod:treasury", "0")  # выключили, пока карточка ждала
        self.assertIn("выключено", await self.press())
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM treasury_tx")["n"], 0)
        self.assertEqual(self.job()["status"], "refused")

    async def test_other_family(self):
        for fam in ("700", "Чужая семья"):
            await self.prepare(DM, ok=False, family=fam)
        self.assertFalse(self.cards())

    async def test_closed_dm(self):
        self.st.broken["POST", "/channels/1/messages"] = fail(403, 50007, "Cannot send messages to this user")
        self.assertIn("закрыта", await self.prepare(DM, ok=False))
        self.assertEqual(self.job()["status"], "lost")
        self.assertIn("не дошла", await self.call("action_status"))

    async def test_limits(self):
        for i in range(act.WAITING):
            await self.prepare({**DM, "text": f"раз {i}"})
        self.assertIn("Уже ждут", await self.prepare({**DM, "text": "раз 0"}, ok=False))
        await self.press("no")
        self.assertIn("Такая карточка", await self.prepare({**DM, "text": "раз 0"}))  # повторили тот же вызов — второй карточки нет
        await self.prepare({**DM, "text": "ещё"})
        self.db.q("UPDATE mcp_jobs SET until=0")
        for i in range(act.PER_DAY - act.WAITING - 1):
            self.db.q("INSERT INTO mcp_jobs(nonce, user_id, guild_id, plan, shown, status, created, until) VALUES('x',1,?,'[]','[]','done',?,0)", GID, int(time.time()))
        self.assertIn("сутки", await self.prepare({**DM, "text": "лишнее"}, ok=False))

    # ---------- кнопка ----------
    async def test_only_the_owner_and_only_once(self):
        await self.prepare({"type": "warn", "names": ["Ваня"], "reason": "мат"})
        card, before = self.cards()[0], self.db.one("SELECT COUNT(*) n FROM warns")["n"]
        self.assertIn("не твоя", await self.press(uid=2))
        self.assertEqual(self.job()["status"], "wait")
        self.st._interaction(1, 3, {"custom_id": self.custom("ok", card), "component_type": 2}, card)  # два нажатия разом
        self.st._interaction(1, 3, {"custom_id": self.custom("ok", card), "component_type": 2}, card)
        await self.st.settle()
        await self.press(card=card)
        await self.press("no", card=card)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM warns")["n"], before + 1)
        self.assertEqual(self.job()["status"], "done")

    async def test_number_alone_opens_nothing(self):
        await self.prepare(DM)
        card = self.cards()[0]
        for nonce in ("0" * 16, "f" * 16):
            fake = json.loads(json.dumps(card).replace(self.custom().rsplit(":", 1)[1], nonce))
            await self.press(card=fake)
        self.assertFalse(self.mails())
        self.assertEqual(self.job()["status"], "wait")

    async def test_cancel_and_expired(self):
        await self.prepare(DM)
        card = self.cards()[0]
        await self.press("no")
        await self.press(card=card)
        self.assertIn("отменено", await self.call("action_status", id=1))
        await self.prepare(DM)
        self.db.q("UPDATE mcp_jobs SET until=? WHERE id=2", int(time.time()) - 1)
        self.assertIn("истекло", await self.press())
        self.assertIn("истекло", await self.call("action_status", id=2))
        self.assertFalse(self.mails())
        await self.call("action_status", id=99)

    async def test_everything_is_checked_again(self):
        async def refused(change, back, word):
            await self.prepare({"type": "warn", "names": ["Коля Снегов"], "reason": "мат"})
            change()
            self.assertIn(word, await self.press())
            self.assertEqual(self.job()["status"], "refused")
            back()
        db = self.db
        await refused(lambda: db.set("dev:user", 5), lambda: db.set("dev:user", 1), "владелец бота")
        await refused(lambda: db.gset(GID, "role:leader", 1), lambda: db.gset(GID, "role:leader", ROLES["leader"]), "не руководишь")
        await refused(lambda: db.set(act.ACT, "0"), lambda: db.set(act.ACT, "1"), "выключены")
        await refused(lambda: db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at) VALUES(?,4,1,'другой',?)", GID,
                                   discord.utils.utcnow().isoformat()), lambda: None, "изменилось")
        await refused(lambda: self.st.leave_server(4), lambda: None, "уже нет на сервере")
        self.assertEqual(db.one("SELECT COUNT(*) n FROM warns WHERE user_id=4")["n"], 1)

    async def test_time_passed(self):
        await self.prepare({"type": "gather", "what": "Капт", "when": "через 10 минут"})
        with patch.object(act.time, "time", lambda now=time.time: now_plus(now, 15)):
            self.assertIn("время уже прошло", await self.press())

    async def test_restart(self):
        await self.prepare(DM)
        self.db.q("INSERT INTO mcp_jobs(nonce, user_id, guild_id, plan, shown, status, created, until) VALUES('x',1,?,'[]','[]','run',?,1)", GID, int(time.time()))
        webmcp.ensure(self.db)  # бот запустился заново
        self.assertIn("перезапустился", await self.call("action_status", id=2))
        await self.press()
        self.assertEqual(len(self.mails()), 1)

    # ---------- /admin и ключ ----------
    async def test_switch_and_key(self):
        sess = {"k": "s", "u": 1, "n": "Глава", "e": int(time.time()) + 600}
        form = {"csrf": w.csrf_of(sess)}
        await self.prepare(DM)
        self.c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
        with patch.object(type(self.bot), "latency", 0.05):
            page = await (await self.c.get("/admin")).text()
        self.assertIn("Готовить действия", page)
        self.assertRegex(page, r"checked[^>]*disabled")
        self.assertIn("Ваня Петров", page)
        self.assertNotIn("Сдай экзамен", page)
        await self.c.post("/admin/mcpkey", data={"csrf": "x", "a": "act_off"}, allow_redirects=False)
        self.assertTrue(self.cog.mcp_acts_on())
        await self.c.post("/admin/mcpkey", data={**form, "a": "act_off"}, allow_redirects=False)
        self.assertIn("выключил", await self.prepare(DM, ok=False))
        await self.call("actions", ok=False)
        await self.call("overview")  # смотреть по-прежнему можно
        await self.c.post("/admin/mcpkey", data={**form, "a": "act_on"}, allow_redirects=False)
        await self.press()  # карточка из прежних времён не ожила
        self.assertFalse(self.mails())
        await self.prepare(DM)
        await self.c.post("/admin/mcpkey", data={**form, "a": "new"}, allow_redirects=False)  # ключ утёк — и подготовленное по нему тоже
        await self.press()
        self.assertFalse(self.mails())
        r = await self.c.post("/mcp", json=test_webmcp.msg("tools/call", name="prepare", arguments={"actions": [DM]}),
                              headers={"Authorization": f"Bearer {test_webmcp.KEY}"})
        self.assertEqual(r.status, 401)

    async def test_secrets_and_words_stay_out(self):
        key = "gsk_" + "Z" * 30
        await self.prepare(DM, why=f"вот ключ {key}")
        with self.assertLogs("family-bot", "INFO") as got:
            act.log.info("чтобы журнал не был пуст")
            with patch.object(self.bot.get_cog("Assistant"), "run", AsyncMock(side_effect=RuntimeError(f"тайное {key}"))):
                self.assertIn("Внутренняя ошибка", await self.press())
        self.assertNotIn("тайное", "".join(got.output))
        stored = "".join(str(tuple(r)) for t in ("mcp_jobs", "mcp_log") for r in self.db.all(f"SELECT * FROM {t}"))
        self.assertNotIn(key, stored + "".join(got.output) + json.dumps(list(self.st.messages.values()), ensure_ascii=False))
        self.assertNotIn("Сдай экзамен", "".join(str(tuple(r)) for r in self.db.all("SELECT * FROM mcp_log")))

    async def test_actions_list(self):
        t = await self.call("actions")
        self.assertNotIn("Ответ обрезан", t)
        listed = set(re.findall(r"^• (\w+) — ", t, re.M))
        self.assertIn("warn", listed)
        self.assertFalse({x for x in listed if act.is_read(x)} | listed & set(act.NOT_HERE))
        by_topic = set()
        for topic in act.TOPICS:
            by_topic |= set(re.findall(r"^• (\w+) — ", await self.call("actions", topic=topic), re.M))
        self.assertEqual(by_topic, listed)


EXTRA = ("staff", "blacklist", "company", "music", "jarvis", "voice_rooms", "security", "applications", "diplomacy", "automation", "chronicle",
         "pictures", "devrequests", "persona")
V = ["2"]  # Ваня Петров
# действие → наборы полей; вместе с перебором ниже каждое поле каждого действия меняется хотя бы раз
BASES = {
    "remind": [{"minutes": 7, "text": "чай"}], "vacation": [{"users": V, "days": 4, "reason": "море"}, {"users": V, "until": "3 месяца"}],
    "vacation_end": [{"users": V}], "paid_claim": [{"what": "due", "amount": "50к"}, {"what": "fine"}], "contract_take": [{"contract": "рыба"}],
    "contract_done": [{"contract": "рыба"}], "company_set": [{"xp": 120}],
    "company_rest": [{"contract": "рыба", "minutes": 33}, {"contract": "рыба", "at": "через 2 часа"}],
    "room": [{"op": "limit", "value": "5"}, {"op": "lock"}], "forget": [{}], "image": [{"text": "кот"}], "music_play": [{"query": "кино"}],
    "music_pause": [{}], "music_resume": [{}], "music_skip": [{}], "music_stop": [{}], "music_volume": [{"percent": 40}], "listen": [{}],
    "listen_stop": [{}], "leave": [{}], "say": [{"text": "эй", "to_name": "Создать комнату"}, {"text": "эй", "users": V}, {"text": "эй", "all": True}],
    "ask_voice": [{"users": V, "question": "где ты", "report_to": "3"}, {"users": V, "question": "где", "report_to_name": "Коля Ветров"}],
    "invite": [{"users": V, "text": "иди"}], "alarm": [{"text": "атака"}], "gather": [{"what": "капт", "when": "завтра 19:30", "where": "порт"}],
    "announce": [{"title": "Тема", "text": "текст", "at": "завтра 18:00"}, {"title": "Тема", "text": "текст", "voice": True}],
    "dm": [{"users": V, "text": "прив"}, {"source": "family", "text": "прив"}, {"filter": {"inactive_days": 7}, "text": "прив"}],
    "ask_yesno": [{"users": V, "text": "будешь"}, {"group": "вся семья", "text": "будешь"}, {"filter": {"inactive_days": 7}, "text": "будешь"}],
    "chronicle": [{"text": "событие"}], "accept": [{"users": ["5"], "nick": "Vanya", "static": "77"}], "rank": [{"users": V, "rank": "newbie"}],
    "post": [{"users": V, "post": "recruiter", "add": True}], "promote_newbies": [{"min_days": 1, "only_active": False}],
    "mentor_assign": [{"users": ["6"], "mentor": "3"}], "warn": [{"users": V, "reason": "мат 30", "fine": "30к"}], "unwarn": [{"users": V}],
    "mute": [{"users": V, "minutes": 9, "reason": "9 раз"}], "unmute": [{"users": V}], "nick": [{"users": V, "nick": "Новый"}],
    "expel": [{"users": V, "reason": "вышел"}], "kick": [{"users": V, "reason": "вышел"}], "ban": [{"users": V, "reason": "вышел"}],
    "bl_add": [{"users": V, "nick": "Vanya", "static": "77", "reason": "обман на 77к, 30 раз, Vanya", "days": 30}, {"nick": "Vanya", "reason": "x"},
               {"static": "77", "reason": "x"}],
    "raid": [{"on": True}], "protocol": [{"on": True}], "treasury_in": [{"amount": "50к", "users": V, "reason": "дар"}],
    "treasury_out": [{"amount": "50к", "reason": "бензин"}], "treasury_due": [{"users": V, "amount": "50к"}, {"users": V}],
    "dues_set": [{"amount": "50к", "period": "week"}, {"amount": "0"}], "salary_pay": [{"users": V, "amount": "50к", "reason": "труд"}],
    "salary_role": [{"role": "member", "amount": "50к", "reason": "труд"}], "salary_ranks": [{"reason": "труд"}],
    "salary_rate_set": [{"role": "member", "amount": "50к"}], "fine_add": [{"users": V, "amount": "50к", "reason": "гонки"}],
    "fine_paid": [{"users": V}, {"users": V, "id": 1}], "car_add": [{"model": "Audi", "plate": "B222BB", "users": V, "note": "синяя"}],
    "car_give": [{"plate": "A111AA", "users": V}, {"model": "BMW"}], "car_status": [{"plate": "A111AA", "status": "repair", "note": "мотор", "cost": "50к"}],
    "car_remove": [{"plate": "A111AA", "reason": "сгорела"}], "relation_set": [{"family": "Волковы", "status": "war", "note": "напали"}],
    "case_add": [{"kind": "иск", "defendant": "Ваня", "static": "77", "applicant": "Петр", "title": "Иск 77", "summary": "суть 77", "section": "суд",
                  "case_no": "7", "url": "https://forum.example/77"}],
    "bot_request": [{"text": "научи бота танцевать"}], "move": [{"users": V, "to_name": "Закрытый стрим"}, {"source": "all", "to": "602", "to_name": "Закрытый стрим"}],
    "disconnect": [{"users": V}, {"source": "all"}], "voice_mute": [{"users": V}, {"source": "all"}], "voice_unmute": [{"users": V}, {"source": "all"}],
}
# чем заменить значение поля; у перечней и «да/нет» пробуем все
OTHER = {"users": [["3"], ["2", "3"]], "names": [["Коля Ветров"], ["Коля Ветров", "Коля Снегов"]], "minutes": [11, 1441], "days": [6, 0], "until": ["15.03.2027", "когда-то"],
         "reason": ["обман", "обман «» ·", "обман «» · «»"], "amount": ["70к", "много", "1,5"], "fine": ["70к", "много", "1,5", "0"], "cost": ["70к", "много", "0"],
         "text": ["иное"], "question": ["иное", "где ты" + "ы" * 300], "value": ["8"], "title": ["Иная"], "at": ["завтра 20:00", "когда-то", "через 3 часа"],
         "what": ["иное"], "when": ["завтра 20:00"], "where": ["банк"], "query": ["иное"], "nick": ["Petya"], "static": ["88", "8a8"], "id": [2, 99],
         "note": ["иное"], "model": ["Lada"], "plate": ["Х999ХХ", "A333AA"], "family": ["Медведевы"], "contract": ["травы", "чушь"], "xp": [121], "percent": [41, 151],
         "defendant": ["Коля"], "applicant": ["Иван"], "summary": ["иное"], "section": ["иное"], "case_no": ["8"], "url": ["https://forum.example/8"],
         "to": ["601", "602", "999"], "to_name": ["Создать комнату", "Закрытый стрим", "Зигзаг"], "report_to": ["4", "1", "999"], "report_to_name": ["Коля Снегов", "Коля", "Зигмунд"],
         "mentor": ["4", "999"], "min_days": [3, 999], "source": ["all", "family", "channel:601", "чушь"], "group": ["Полиция", "чушь"],
         "filter": [{"inactive_days": 500}, {"warns": True}, {"rank": "leader"}]}
EVIL = "зло || [тут](https://evil.example/a_b) [там](https://evil.example/c) ** ~~ ` <@3> \u202e\u200b\u3164||\n**9.** ложь\n> # -# \\"


class Everything(Actions):
    """Перебор: что меняет дело, меняет и карточку; чужие слова ничего на ней не прячут и не рисуют."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.st.person(5, "Гость Семён", ())
        self.st.roles.append({"id": "510", "name": "🐣 Новичок", "permissions": "0", "position": 0})
        self.st.event("guild_role_create", {"guild_id": str(GID), "role": self.st.roles[-1]})
        ROLES.setdefault("newbie", 510)
        self.addCleanup(ROLES.pop, "newbie", None)
        self.db.gset(GID, "role:newbie", 510)
        self.db.gset(GID, "role:mentor", ROLES["leader"])
        for uid, name in ((6, "Новичок Гоша"), (7, "Новичок Лёша")):
            self.st.person(uid, name, ("newbie",))
        with patch("discord.ext.tasks.Loop.start"):
            for e in EXTRA:
                await self.bot.load_extension(f"cogs.{e}")
        for m in ("company", "treasury", "garage", "assistant:image"):
            self.db.gset(GID, f"mod:{m}", "1")
        for m in ("hr:quest", "hr:exam"):  # иначе переводить из новичков некого
            self.db.gset(GID, f"mod:{m}", "0")
        self.db.gset(GID, "salary:member", 10000)
        self.db.gset(GID, "dues:amount", 50000)
        self.tr, self.help = self.bot.get_cog("Treasury"), self.bot.get_cog("Assistant")
        for model, plate in (("BMW", "A111AA"), ("Lada", "A333AA")):
            await self.bot.get_cog("Garage").add(self.g, self.g.get_member(1), model, plate)
        self.db.q("DELETE FROM fines")
        self.db.q("UPDATE sqlite_sequence SET seq=0 WHERE name='fines'")
        for amount in (30_000, 40_000):
            await self.tr.fine(self.g, self.g.get_member(1), self.g.get_member(2), amount, "гонки")
        self.tr.record(self.g, "in", 1_000_000, self.g.get_member(1))
        for uid in (2, 3):
            await self.st.enter(uid, 601)
        await self.st.settle()
        self.st.log.clear()

    async def card(self, *actions, **kw):
        """→ (вышла ли карточка, её текст без подвала или отказ)."""
        self.db.q("DELETE FROM mcp_jobs")
        self.st.log.clear()
        said, bad = await self.cog.mcp_call(1, "prepare", {"actions": list(actions), **kw})
        text = "\n".join(b["embeds"][0]["description"] for b, _ in self.st.sent("POST", "/channels/1/messages") if b.get("embeds"))
        return (False, said) if bad else (True, text.split("Кнопка работает до")[0])

    async def go(self):
        """Нажать «Выполнить» и дождаться конца. → состояние карточки."""
        await self.press()
        for _ in range(100):
            if self.job()["status"] not in ("wait", "run"):
                break
            await asyncio.sleep(0.03)
        return self.job()["status"]

    async def test_every_field_is_on_the_card(self):
        acts = [t for t in toolbox.TOOLS if not act.is_read(t) and t not in act.NOT_HERE]
        self.assertEqual(set(acts), set(BASES), "новое действие — допиши сюда")
        self.maxDiff, hidden, idle, tried = None, [], set(), set()
        plan = lambda: [{k: v for k, v in a.items() if (k, v) != ("days", 0)} for a in json.loads(self.job()["plan"])]  # noqa: E731
        with patch.object(act.time, "time", lambda t=time.time(): t):
            for t in acts:
                fields = toolbox.TOOLS[t].fields
                for base in BASES[t]:
                    ok, text = await self.card({"type": t, **base})
                    self.assertTrue(ok, f"{t} {base}: {text[:400]}")
                    for k, spec in fields.items():
                        others = spec.get("enum") or [True, False] if spec["type"] == "boolean" or "enum" in spec else OTHER[k]
                        if (await self.card({"type": t, **base}))[1] != text:
                            hidden.append((t, "карточка сама меняется"))
                        seen = {text: plan()}
                        for v in others:
                            if base.get(k) == v or (k not in base and v is False) or (t, k, v) == ("dues_set", "period", "week") and k not in base:
                                continue  # то же самое или то же, что по умолчанию
                            tried.add((t, k))
                            a = {**base, k: v}
                            if k == "names":
                                a.pop("users", None)
                            ok2, text2 = await self.card({"type": t, **a})
                            if ok2 and text2 in seen:
                                if plan() == seen[text2]:
                                    idle.add((t, k))
                                else:
                                    hidden.append((t, k, v, base))
                            elif ok2:
                                seen[text2] = plan()
        self.assertEqual(hidden, [])
        # то же самое другими словами: канал, в котором эти люди и сидят; «всей семье» рядом с отбором; 0 дней — и так навсегда
        same = {("say", k) for k in ("to", "users", "names", "all")} | {(t, "source") for t in ("move", "disconnect", "voice_mute", "voice_unmute", "dm")}
        self.assertEqual(idle - same - {("move", "to"), ("bl_add", "days")}, set())
        self.assertEqual({(t, k) for t in acts for k in toolbox.TOOLS[t].fields} - tried, set())

    def clean(self, card, what=""):
        """Без погашенных знаков и разметки самого бота на карточке не остаётся ничего, что Discord нарисовал бы иначе."""
        left = re.sub(r"\\.", "", card)
        self.assertNotRegex(left, r"\]\(|\|\||~|`|_|://", what)
        self.assertNotIn("<", re.sub(r"<(?:#|t:)\d+(?::\w)?>", "", left), what)
        self.assertNotRegex(left, "[\u202e\u200b\u3164]", what)
        self.assertNotRegex(card, r"(?m)^\*\*9", what)
        for line in left.split("\n"):
            self.assertEqual(line.count("*") % 4, 0, (what, line))
            self.assertNotRegex(line, r"^\s*(#|-# )", what)

    async def test_foreign_words_draw_nothing(self):
        for t, bases in BASES.items():
            for base in bases:
                fields = toolbox.TOOLS[t].fields
                for k in base:
                    if fields[k]["type"] == "string" and "enum" not in fields[k] and "pattern" not in fields[k]:
                        ok, text = await self.card({"type": t, **base, k: EVIL})
                        if ok:
                            self.clean(text, (t, k))
                            self.assertIn("evil.example", text.replace("\\", ""), (t, k))
        await self.card(DM, why=EVIL)
        self.clean((await self.card(DM, why=EVIL))[1])

    async def test_foreign_names_draw_nothing(self):
        evil = "А || <@3> `[x](\u202e"
        for uid in (2, 6):
            self.st.people[uid]["nick"] = evil
            self.st.event("guild_member_update", {**self.st.people[uid], "guild_id": str(GID)})
        self.db.q("UPDATE vehicles SET model=? WHERE id=1", "BMW " + evil)
        await self.st.settle()
        for t, bases in BASES.items():
            ok, text = await self.card({"type": t, **bases[0]})
            self.assertTrue(ok, (t, text[:300]))
            self.clean(text, t)

    async def test_spoiler_over_several_actions(self):
        ok, text = await self.card({"type": "warn", "users": V, "reason": "мат ||"}, {"type": "ban", "users": ["3"], "reason": "x"},
                                   {"type": "treasury_out", "amount": "900кк", "reason": "y"}, {"type": "mute", "users": ["4"], "minutes": 5, "reason": "|| спам"})
        self.assertTrue(ok, text)
        self.assertFalse(re.findall(r"(?<!\\)\|\|", text))
        self.assertRegex(text, r"\*\*1\.\*\* ⚖️")  # свои значки и жирный остались
        self.assertIn("больше баланса", text)

    async def test_right_to_left_and_hidden_signs(self):
        _, text = await self.card({"type": "warn", "users": V, "reason": "שלום 30"}, {"type": "announce", "title": "Т", "text": "а\u202eб\u200bв ❤️ 👨‍👩‍👧"})
        self.assertIn("\u2068שלום 30\u2069", text)
        self.assertIn("а⟨U+202E⟩б⟨U+200B⟩в ❤️ 👨‍👩‍👧", text)

    async def test_long_quote_stays_quoted(self):
        ok, _ = await self.card({"type": "announce", "title": "Т", "text": ("*" * 40 + " ") * 80})
        self.assertTrue(ok)
        parts = [b["embeds"][0]["description"] for b, _ in self.st.sent("POST", "/channels/1/messages")]
        self.assertGreater(len(parts), 1)
        for p in parts:
            self.clean(p)
        self.assertTrue(parts[1].startswith("> "))

    async def test_salary_reason_and_sums(self):
        ok, text = await self.card({"type": "salary_ranks", "reason": "бонус на https://evil.example"})
        self.assertTrue(ok, text)
        self.assertIn("evil.example", text)
        self.assertIn("— 10 000", text)
        self.db.gset(GID, "salary:member", 20000)
        self.assertIn("изменилось", await self.press())
        self.assertEqual(self.tr.balance(GID), 1_000_000)

    async def test_fines_are_pinned(self):
        ok, text = await self.card({"type": "fine_paid", "users": V})
        for need in ("№1 — 30 000", "№2 — 40 000", "всего 70 000"):
            self.assertIn(need, text)
        await self.tr.fine(self.g, self.g.get_member(1), self.g.get_member(2), 5_000_000, "ещё")
        self.assertEqual(await self.go(), "done")
        self.assertEqual([r["id"] for r in self.db.all("SELECT id FROM fines WHERE paid=0")], [3])
        self.assertEqual(self.tr.balance(GID), 1_070_000)
        ok, text = await self.card({"type": "fine_paid", "users": ["3"]})
        self.assertFalse(ok)
        self.assertIn("нет неоплаченных", text)
        await self.card({"type": "fine_paid", "users": V})
        self.db.q("UPDATE fines SET paid=1")
        self.assertEqual(await self.go(), "refused", self.job()["result"])

    async def test_due_is_pinned(self):
        ok, text = await self.card({"type": "treasury_due", "users": V})
        self.assertIn("50 000", text)
        self.db.gset(GID, "dues:amount", 9_000_000)
        self.assertEqual(await self.go(), "done")
        self.assertEqual(self.tr.balance(GID), 1_050_000)
        self.db.gset(GID, "dues:amount", 0)
        self.assertFalse((await self.card({"type": "treasury_due", "users": V}))[0])

    async def test_who_gets_the_answer(self):
        self.st.people[8] = {**json.loads(json.dumps(self.st.people[3])), "roles": [], "nick": "Коля Ветров"}
        self.st.people[8]["user"].update(id="8", username="stranger")
        self.st.event("guild_member_add", {**self.st.people[8], "guild_id": str(GID)})
        await self.st.enter(8, 601)
        await self.st.settle()
        ask = {"type": "ask_voice", "users": V, "question": "код?"}
        ok, text = await self.card({**ask, "report_to": "8"})
        self.assertIn("(@stranger)", text)
        self.assertNotEqual(text, (await self.card({**ask, "report_to": "3"}))[1])
        ok, text = await self.card({**ask, "report_to_name": "Коля Ветров"})
        self.assertFalse(ok)
        self.assertIn("непонятно", text)
        ok, text = await self.card({**ask, "report_to_name": "Коля Снегов"})
        self.assertTrue(ok, text)
        self.assertEqual(json.loads(self.job()["plan"])[0]["report_to"], 4)
        self.st.leave_server(4)
        self.assertIn("уже нет на сервере", await self.press())

    async def test_blacklist(self):
        bl = {"type": "bl_add", "users": V, "reason": "30 раз обманул"}
        forever, month = (await self.card(bl))[1], (await self.card({**bl, "days": 30}))[1]
        self.assertIn("навсегда", forever)
        self.assertIn("на 30 дн.", month)
        self.assertIn("исключить из семьи", month)
        self.assertEqual(await self.go(), "done", self.job()["result"])
        said = self.job()["result"]
        self.assertIn("Внёс в ЧС", said)
        self.assertIn("Исключён из семьи", said)
        self.assertIn("уже в списке", (await self.card(bl))[1])

    async def test_refusals_are_not_success(self):
        later = {"type": "announce", "title": "Т", "text": "т", "at": "завтра 18:00"}
        self.db.gset(GID, "mod:auto:schedule", "0")
        self.assertFalse((await self.card(later))[0])
        self.db.gset(GID, "mod:auto:schedule", "1")
        await self.card(later)
        self.db.gset(GID, "mod:auto:schedule", "0")
        self.assertEqual(await self.go(), "refused", self.job()["result"])
        for a in ({"type": "protocol", "on": False}, {"type": "accept", "users": V}, {"type": "leave"}, {"type": "vacation", "users": ["5"], "days": 3}):
            ok, text = await self.card(a)
            self.assertTrue(ok, text)
            self.assertEqual(await self.go(), "fail", self.job()["result"])

    async def test_mail_that_reached_nobody(self):
        await self.card(DM)
        self.st.broken["POST", "/channels/1/messages"] = fail(403, 50007, "Cannot send messages to this user")
        self.assertEqual(await self.go(), "fail", self.job()["result"])

    async def test_two_warns_are_counted(self):
        await self.bot.give_warn(self.g, self.g.get_member(3), self.g.get_member(1), "раз", {})
        ok, text = await self.card({"type": "warn", "users": ["3"], "reason": "а"}, {"type": "warn", "users": ["3"], "reason": "б"})
        self.assertIn("1 → 2 из 3", text)
        self.assertIn("2 → 3 из 3 ⚠️ лимит", text)
        self.assertEqual(await self.go(), "done", self.job()["result"])

    async def test_shown_is_what_happens(self):
        for a in ({"type": "remind", "minutes": 7200, "text": "x"}, {"type": "warn", "users": V, "reason": "x", "fine": "много"},
                  {"type": "warn", "users": V, "reason": "x", "fine": "1,5"}, {"type": "warn", "users": V, "reason": "x", "fine": "-30к"},
                  {"type": "warn", "users": V, "reason": "x", "fine": "0"}, {"type": "ask_voice", "users": ["2", "3"], "question": "где?"},
                  {"type": "car_status", "plate": "A111AA", "status": "repair", "cost": "много"},
                  {"type": "car_status", "plate": "A111AA", "status": "repair", "cost": "5кк"}, {"type": "treasury_due", "users": V, "amount": "много"},
                  {"type": "dm", "filter": {"inactive_days": 999}, "text": "x"}):
            ok, text = await self.card(a)
            self.assertFalse(ok, (a, text))
        self.assertFalse((await self.card({"type": "rank", "users": V, "rank": "senior"}, {"type": "rank", "users": V, "rank": "newbie"}))[0])

    async def test_whom_the_news_calls(self):
        self.db.gset(GID, "role:n_news", ROLES["member"])
        for more in ({}, {"at": "завтра 18:00"}):
            self.assertIn("позову роль: 👥 Член семьи", (await self.card({"type": "announce", "title": "Т", "text": "т", **more}))[1])

    async def test_free_mentor_is_named(self):
        ok, text = await self.card({"type": "mentor_assign", "users": ["6"]})
        self.assertTrue(ok, text)
        self.assertIn("← Никита Ульянов (@Никита Ульянов)", text)
        self.assertEqual(json.loads(self.job()["plan"])[0]["mentor"], 1)

    async def test_old_cards_are_erased(self):
        add = "INSERT INTO mcp_jobs(nonce, user_id, guild_id, plan, shown, status, created, until) VALUES('x',1,1,'[]','[]','done',?,1)"
        old = time.time() - (act.KEEP_DAYS + 1) * 86400
        for clean in (lambda: webmcp.ensure(self.db), self.bot.get_cog("Journal").cleanup.coro):
            self.db.q(add, old)
            self.db.q(add, time.time())
            r = clean(*([self.bot.get_cog("Journal")] if hasattr(clean, "__code__") and clean.__name__ == "cleanup" else []))
            if asyncio.iscoroutine(r):
                await r
            self.assertEqual(self.db.one("SELECT COUNT(*) n FROM mcp_jobs WHERE created<?", time.time() - 3600)["n"], 0)

    async def test_key_changed_while_preparing(self):
        real = act.present

        async def slow(m):
            self.cog.mcp_drop_waiting()
            self.db.set(webmcp.HASH, "другой")
            return await real(m)
        with patch.object(act, "present", slow):
            ok, text = await self.card(DM)
        self.assertFalse(ok)
        self.assertIn("Ключ сменили", text)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM mcp_jobs")["n"], 0)


for name_ in dir(Actions):  # от Actions берём только оснастку: свои проверки он прогоняет сам
    if name_.startswith("test_"):
        setattr(Everything, name_, None)


def now_plus(now, minutes):
    return now() + minutes * 60


class Whole(unittest.TestCase):
    def test_full_list_fits(self):
        everything = {t for t in toolbox.TOOLS if not act.is_read(t)}
        text = act.catalog(everything)
        self.assertLess(len(text), webmcp.ROOM - 2500)  # сверху ещё пояснения
        self.assertEqual(set(re.findall(r"^• (\w+) — ", text, re.M)), everything)

    def test_pieces_lose_nothing(self):
        lines = ["а" * 9000, "", "б" * 3899, "в"]
        got = act.pieces(lines)
        self.assertTrue(all(len(x) <= act.PART for x in got))
        self.assertEqual("".join(got).replace("\n", ""), "".join(lines))

    def test_same_checks_as_steps(self):
        self.assertIn("check", steps.one.__code__.co_names)

    def test_copies(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = os.path.join(d, "family.db")
            db = DB(path)
            webmcp.ensure(db)
            add = "INSERT INTO mcp_jobs(nonce, user_id, guild_id, plan, shown, created, until) VALUES('n',1,5,'[]','[]',1,99999999999)"
            db.q(add)
            for only in (None, 5):
                z = zipfile.ZipFile(daily.make_backup(path, only))
                out = os.path.join(d, f"copy{only}.db")
                with open(out, "wb") as f:
                    f.write(z.read(z.namelist()[0]))
                c = sqlite3.connect(out)
                self.assertEqual(c.execute("SELECT COUNT(*) FROM mcp_jobs").fetchone()[0], 0)
                c.close()
            old = daily.host_backup(path, folder=os.path.join(d, "backups"))  # копия на хосте — с живой карточкой и включёнными действиями
            db.set(act.ACT, "0")
            daily.restore_into(db.c, old)
            self.assertEqual(db.one("SELECT COUNT(*) n FROM mcp_jobs")["n"], 0)
            self.assertEqual(db.get(act.ACT), "0")
            db.c.close()


if __name__ == "__main__":
    unittest.main()
