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
            if len(self.mails()) >= 3:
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
        self.db.q("INSERT INTO mcp_jobs(nonce, user_id, guild_id, plan, shown, status, created, until) VALUES('x',1,?,'[]','[]','run',1,1)", GID)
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
