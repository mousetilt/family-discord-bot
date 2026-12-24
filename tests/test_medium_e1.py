# -*- coding: utf-8 -*-
"""Помощник и всё вокруг: план действий, отмена, пересылка ответов, сроки, аналитик, поиск по чату, сбои ИИ (аудит, часть e1)."""
import asyncio
import copy
import datetime as dt
import os
import sqlite3
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from core import addressing, ai as ai_mod, analyst, character, chatsearch, people, plots, quest  # noqa: E402
from core.db import DB  # noqa: E402
from core.parse import MSK, find_amount, parse_period  # noqa: E402
from tests.test_analyst import DAY, NOW, family, person, q  # noqa: E402


class AI(unittest.TestCase):
    def make(self, primary=None, **keys):
        ai = ai_mod.AI(DB(":memory:"), keys=keys, scope=5, primary=primary)
        self.calls = []
        return ai

    def answer(self, ai, prov, what):
        async def fn(model, *a, **k):
            self.calls.append(model)
            if isinstance(what, Exception):
                raise what
            return what
        setattr(ai, f"_{prov}", fn)

    def test_hung_provider_rests(self):
        """С-99: Gemini завис — ждём его один раз, а не по 30 секунд на каждую модель и каждый запрос."""
        ai = self.make(gemini="g", groq="q")
        self.answer(ai, "gemini", asyncio.TimeoutError())
        self.answer(ai, "groq", "ок")
        for _ in range(3):
            self.assertEqual(asyncio.run(ai.ask("s", "p")), "ок")
        self.assertEqual(sum("gemini" in m for m in self.calls), 1)

    def test_bad_key(self):
        """С-99: отозванный ключ — час не ходим; руководству говорим один раз, хотя запасной отвечает."""
        from cogs.maintenance import Maintenance
        ai = self.make(gemini="g", groq="q")
        self.answer(ai, "gemini", ai_mod._Refused("Ключ ИИ не подходит"))
        self.answer(ai, "groq", "ок")
        asyncio.run(ai.ask("s", "p"))
        asyncio.run(ai.ask("s", "p"))
        self.assertEqual(sum("gemini" in m for m in self.calls), 1)
        cog = Maintenance.__new__(Maintenance)
        cog.bot = MagicMock(db=ai.db, log=AsyncMock())
        for _ in range(3):
            asyncio.run(cog.key_refused(types.SimpleNamespace(id=5, guild_id=5), ai))
        self.assertEqual(cog.bot.log.await_count, 1)
        self.assertIn("Gemini", cog.bot.log.await_args.args[1])

    def post(self, ai, *answers):
        """Ответы провайдера по очереди (код, текст) — через настоящий _post."""
        left, self.sent = list(answers), []

        class Resp:
            def __init__(self, status, text):
                self.status, self.body = status, text

            async def text(self):
                return self.body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        class Session(Resp):
            def __init__(self, **_):
                pass

            def post(_, url, json=None, headers=None):  # noqa: N805
                self.sent.append(copy.deepcopy(json))
                return Resp(*left.pop(0))
        return patch.object(ai_mod.aiohttp, "ClientSession", Session)

    def test_empty_balance(self):
        """С-192: ключ Claude без денег — не «рабочий», и в чате не «лимит бесплатного ИИ»."""
        ai, broke = self.make(claude="c"), (400, '{"error": "Your credit balance is too low"}')
        with self.post(ai, broke):
            self.assertIn("на счёте нет средств", asyncio.run(ai.probe("claude")))
        with self.post(ai, broke), self.assertRaises(ai_mod.AIUnavailable) as e:
            asyncio.run(ai.ask("s", "p"))
        self.assertIn("Claude: на счёте нет средств", str(e.exception))

    def test_groq_too_large(self):
        """С-111: 413 — один повтор с урезанной серединой, просьба в конце цела; запас на мысли меньше."""
        ai = self.make(groq="q")
        self.assertTrue(ai.tight)
        with self.post(ai, (413, "Request too large: Limit 8000, Requested 9500"), (200, '{"choices": [{"message": {"content": "ок"}}]}')):
            self.assertEqual(asyncio.run(ai.ask("s" * 9000, "данные " * 1500 + "ПРОСЬБА", 600)), "ок")
        first, again = self.sent
        self.assertLessEqual(first["max_completion_tokens"], 1400)
        self.assertLess(len(again["messages"][1]["content"]), len(first["messages"][1]["content"]))
        self.assertTrue(again["messages"][1]["content"].endswith("ПРОСЬБА"))


class Parse(unittest.TestCase):
    def test_period_words(self):
        """С-249: числительные, дробные сроки и месяцы словами."""
        b = dt.datetime(2026, 12, 24, 12, tzinfo=dt.timezone.utc)
        for text, days in (("две недели", 14), ("три месяца", 90), ("1.5 месяца", 45), ("полтора месяца", 45), ("на неделю", 7),
                           ("двадцать пять дней", 25), ("год и 2 месяца", 425), ("один день", 1), ("7 рабочих дней", 7)):
            self.assertEqual((parse_period(text, b) - b).days, days, text)
        for text, day in (("до 15 марта", "2027-03-15"), ("до 15 марта 2027 года", "2027-03-15"), ("до конца месяца", "2026-12-31"),
                          ("до марта", "2027-03-01"), ("до нового года", "2027-01-01"), ("до понедельника", "2026-12-28")):
            self.assertEqual(parse_period(text, b).astimezone(MSK).strftime("%Y-%m-%d"), day, text)
        for text in ("несколько дней", "до весны", "до 31 февраля"):
            self.assertIsNone(parse_period(text, b), text)

    def test_vacation_asks_again(self):
        """С-249: «до» заполнено, но не понято — переспрашиваем, а не ставим неделю."""
        from cogs.staff import Staff
        cog = Staff.__new__(Staff)
        cog.bot = MagicMock(db=DB(":memory:"), log=AsyncMock())
        g, m = types.SimpleNamespace(id=5), MagicMock(id=2)
        self.assertIn("Не понял срок", asyncio.run(cog.start_vacation(g, m, None, "учёба", "до весны")))
        self.assertIsNone(cog.bot.db.one("SELECT * FROM vacations"))

    def test_amount(self):
        """М-30: цена — число с «к/кк», а не первое попавшееся."""
        for text, n in (("2 машины по 50к", 50_000), ("от 2 до 3кк", 2_000_000), ("Elegy 2023 года за 50к", 50_000),
                        ("2 штуки, 120 000", 120_000), ("500", 500), ("100к-150к", 100_000)):
            self.assertEqual(find_amount(text), n, text)


class Names(unittest.TestCase):
    def test_not_a_call(self):
        """М-66: жители Швейцарии и слова, начинающиеся как своё имя."""
        for t in ("швейцарцы молодцы", "швейцарец приехал", "видел швейцарку"):
            self.assertFalse(addressing.called(t), t)
        self.assertFalse(addressing.called("поставил на максимум", ["макс"]))
        for t in ("Макс, привет", "скажи Максу", "Максик, ты тут?", "Максом зовут"):
            self.assertTrue(addressing.called(t, ["макс"]), t)


class Calm(unittest.TestCase):
    def test_tease_off(self):
        """С-219: подколы выключены — во всех промптах спокойный характер, даже в жёстком режиме."""
        db = DB(":memory:")
        db.gset(5, character.HARD_KEY, "1")
        self.assertIn("Мат к месту", character.apply(character.MARK, db, 5))
        self.assertIsNone(character.voice(db, 5))
        db.gset(5, "mod:persona:tease", "0")
        for text in (character.apply(character.MARK, db, 5), character.voice(db, 5)):
            self.assertIn("подколы выключены", text)
            self.assertNotIn("Мат к месту", text)
            self.assertNotIn("ЖЁСТКИЙ РЕЖИМ", text)


class People(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.g = types.SimpleNamespace(id=5, members=[])
        self.bot = MagicMock(db=self.db)
        self.bot.role.side_effect = lambda g, k: {"deputy": types.SimpleNamespace(id=10)}.get(k)
        self.bot.role_ids.side_effect = lambda g, keys: {"deputy": {10, 11}, "vacation": {21}}.get(keys[0], set())
        self.bot.rank_index.return_value = 1
        self.bot.family_members.side_effect = lambda g: self.all

    def man(self, uid, *roles, joined=None):
        return types.SimpleNamespace(id=uid, display_name=f"Ч{uid}", voice=None, joined_at=joined,
                                     roles=[types.SimpleNamespace(id=r) for r in roles])

    def test_extra_roles(self):
        """С-53: дополнительная роль ранга и отпуска — такая же, как основная."""
        self.all = [self.man(1, 10), self.man(2, 11), self.man(3, 12)]
        self.assertEqual([m.id for m, _ in people.query(self.bot, self.g, {"rank": "deputy"})["rows"]], [1, 2])
        self.assertFalse(people.is_inactive(self.bot, self.g, self.man(4, 21)))
        self.assertIn("на сервере нет", people.query(self.bot, self.g, {"rank": "senior"})["notes"][0])

    def test_newcomer(self):
        """М-17: вступил сегодня и ещё ничего не писал — не «неактивен 5+ дней»."""
        now = dt.datetime.now(dt.timezone.utc)
        self.assertFalse(people.is_inactive(self.bot, self.g, self.man(1, joined=now)))
        self.assertTrue(people.is_inactive(self.bot, self.g, self.man(1, joined=now - dt.timedelta(days=9))))


class Insights(unittest.TestCase):
    def test_monday(self):
        """М-81: счётчик недели обнулён, но за 7 дней человек сидел в войсе; статусы — по-русски."""
        from core import insights, stats
        db = DB(":memory:")
        stats.ensure(db)
        stats.add_voice(db, 5, 1, 7, NOW - 2 * DAY, NOW - 2 * DAY + 7200)
        db.q("INSERT INTO activity(guild_id, user_id, week_voice, week_messages) VALUES(5,1,0,0)")
        for st in ("new", "exam_failed", "abandoned"):
            db.q("INSERT INTO applications(guild_id, user_id, status, created_at) VALUES(5,9,?,?)", st,
                 dt.datetime.now(dt.timezone.utc).isoformat())
        bot = MagicMock(db=db, voice_sessions={})
        bot.family_members.return_value = [person(1, "Ваня"), person(2, "Петя")]
        bot.get_cog.return_value = None
        text = insights.render(insights.collect(bot, MagicMock(id=5), 7))
        self.assertIn("Войс за неделю: 2.0 ч", text)
        self.assertIn("молчали всю неделю: 1", text)
        self.assertIn("ждёт решения — 1", text)
        self.assertNotIn("abandoned", text)


class Analyst(unittest.TestCase):
    def test_namesakes(self):
        """С-71: тёзки — разные люди, часы не складываются."""
        bot, g, me = family()
        g.members[3].display_name = "Ваня"
        s = analyst.Space(bot, g, me)
        rows = dict(q(s, "SELECT p.person, SUM(v.minutes) FROM people p JOIN voice v ON v.person=p.person GROUP BY p.person"))
        self.assertEqual(sorted(rows.values()), [60, 120, 540])
        self.assertIn("ID …4", s.roster())

    def test_hidden_answers(self):
        """С-27: «🔒 видит руководство» — только тем, кто видит это и в базе данных семьи; модуль выключен — таблицы нет."""
        bot, g, me = family("rec")
        bot.db.c.executescript(quest.SCHEMA)
        bot.db.gset(5, quest.KEY, '[{"id": "x", "kind": "text", "q": "Тайна", "need": true, "open": false}]')
        bot.db.q("INSERT INTO quest_answers(guild_id, user_id, task, value, ts) VALUES(5,4,'x','секрет',?)", NOW)
        sql = "SELECT answer FROM newbie_form"
        bot.has.side_effect = lambda m, keys: "recruiter" in keys
        self.assertEqual(q(analyst.Space(bot, g, me), sql), [("секрет",)])
        bot.has.side_effect = lambda m, keys: "treasurer" in keys  # казначей: «штаб» помощника, но не кадры
        s = analyst.Space(bot, g, me)
        self.assertTrue(s.boss)
        self.assertEqual(q(s, sql), [])
        bot.feature.side_effect = lambda _g, k: k != "hr:quest"
        self.assertNotIn("newbie_form", analyst.Space(bot, g, me).allowed)

    def test_heavy_sql(self):
        """С-26: гигантские строки, лишние функции и слишком большой ответ — отказ, а не зависший бот."""
        s = analyst.Space(*family())
        for sql in ("SELECT replace(printf('%.*c', 20000, 'a'), 'a', 'bbb') FROM people", "SELECT hex(person) FROM people",
                    "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<300) "
                    "SELECT printf('%.*c', 900, 'a'), printf('%.*c', 900, 'b') FROM n"):
            with self.assertRaises((sqlite3.Error, ValueError), msg=sql):
                q(s, sql)
        self.assertEqual(q(s, "SELECT COUNT(*), ROUND(AVG(minutes),1), upper('я') FROM voice"), [(3, 240.0, "Я")])

    def test_loading_gives_way(self):
        """С-209: год войса грузится порциями — между ними бот успевает отвечать другим."""
        from core import stats
        bot, g, me = family()
        bot.db.c.executemany("INSERT INTO voice_sess(guild_id, user_id, channel_id, start, end) VALUES(5,2,10,?,?)",
                             [(NOW - i * 60, NOW - i * 60 + 30) for i in range(20_000)])
        stats.ensure(bot.db)
        s, ticks = analyst.Space(bot, g, me), []

        async def go():
            async def others():
                while True:
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0)
            t = asyncio.create_task(others())
            sql = await s.ready("SELECT COUNT(*) FROM voice")
            t.cancel()
            return s.run(sql)[1]
        self.assertEqual(asyncio.run(go()), [(20_003,)])
        self.assertGreater(len(ticks), 8)

    def test_file_is_cut(self):
        """М-22: строк больше, чем влезло в файл, — так и пишем."""
        s = analyst.Space(*family())
        big = (["Имя", "N"], [(f"ч{i}", i) for i in range(301)])
        res = analyst._final(s, {"table": 1}, "x", [big], set(), False)
        self.assertTrue(res["more"])
        with patch.object(plots, "table", return_value=b"") as t:
            plots.files(res)
        self.assertIs(t.call_args.args[2], True)


class ChatSearch(unittest.TestCase):
    def test_match_is_shown(self):
        """С-60: давнее совпадение не вытесняют длинные свежие сообщения без нужных слов."""
        msgs = [{"ts": i, "channel": "чат", "author": "Вова", "text": "я улетел" if i == 1 else "болтовня " * 33, "url": f"u{i}"}
                for i in range(1, 160)]
        got = chatsearch.pick(msgs, ["улете"])
        self.assertIn(msgs[0], got)
        self.assertLess(sum(len(chatsearch.fmt_line(1, m)) for m in got), chatsearch.BLOB)
        ai = MagicMock(ask=AsyncMock(return_value='{"answer": "тогда", "refs": [1]}'))
        text = asyncio.run(chatsearch.answer(ai, "когда улетел?", got, {"scanned": 9}))
        self.assertIn("я улетел", ai.ask.await_args.args[1])
        self.assertIn("u1", text)

    def test_reads_evening(self):
        """С-61: в канале больше 500 сообщений за день — вечер тоже читаем; всё нашли — дальше не идём."""
        from core import stats
        day = dt.datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0) - dt.timedelta(days=1)
        who, read = MagicMock(id=2, display_name="Вова"), []

        async def history(after=None, before=None, limit=None, **_):
            for i in range(900):
                if limit is not None and i >= limit:
                    return
                read.append(i)
                m = MagicMock(id=i, content="вечер" if i == 800 else "x", embeds=[], attachments=[], jump_url="u",
                              created_at=day + dt.timedelta(minutes=i))
                m.author = who if i == 800 else MagicMock(id=3, bot=False, display_name="Петя")
                yield m
        ch = MagicMock(id=7, history=history)
        ch.name = "чат"
        db = DB(":memory:")
        stats.ensure(db)
        db.q("INSERT INTO msg_day(guild_id, user_id, day, channel_id, n) VALUES(5,2,?,7,1)", day.strftime("%Y-%m-%d"))
        found, info = asyncio.run(chatsearch.collect(MagicMock(id=5, text_channels=[ch]), who, who, [], 5, None, db))
        self.assertEqual([m["text"] for m in found], ["вечер"])
        self.assertEqual((len(read), info["cut"]), (801, False))


class Voice(unittest.TestCase):
    def test_retell_is_silent(self):
        """М-67: функция выключена, ИИ нет или новостей нет — в войс об этом не рассказываем."""
        from cogs.automation import Automation
        cog = Automation.__new__(Automation)
        cog.bot = MagicMock(db=DB(":memory:"))
        cog.bot.ch.return_value = None
        m = MagicMock()
        m.guild.id = 5
        for on, ai_on in ((False, True), (True, False), (True, True)):
            cog.on = lambda g, k, on=on: on
            cog.bot.ai_for.return_value.on = ai_on
            self.assertIsNone(asyncio.run(cog.missed(m, 12, voice=True)))
            self.assertTrue(asyncio.run(cog.missed(m, 12)))


class Card(unittest.TestCase):
    def test_guest(self):
        """С-17: гостю чужую карточку не показываем, себя — можно."""
        from cogs.context_menus import ContextMenus
        bot = MagicMock()
        bot.in_family.return_value = bot.has.return_value = False
        cog, me = ContextMenus(bot), MagicMock(id=1)

        def press(target):
            inter = MagicMock(user=me, response=AsyncMock())
            asyncio.run(cog.m_card(inter, target))
            return inter.response.send_message.await_args
        self.assertIn("только семья", press(MagicMock(id=2)).args[0])
        self.assertIn("embed", press(me).kwargs)

    def test_fresh_roles(self):
        """С-179: меню помнит человека старым — берём нынешнего."""
        from core.botcore import fresh
        guild = MagicMock()
        old, new = MagicMock(spec=discord.Member, id=2, guild=guild), MagicMock(spec=discord.Member, id=2)
        guild.get_member.return_value = new
        self.assertIs(fresh(old), new)
        guild.get_member.return_value = None  # ушёл с сервера
        self.assertIs(fresh(old), old)


if __name__ == "__main__":
    unittest.main()
