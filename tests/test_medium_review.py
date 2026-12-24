# -*- coding: utf-8 -*-
"""Враждебная проверка средних исправлений: сроки, зависший ИИ, помощник, казна, копии, защита, наставники, журнал. Без сети."""
import asyncio
import datetime as dt
import json
import os
import sqlite3
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from core import ai as ai_mod
from core.db import DB
from core.parse import MSK, parse_period
from tests import test_medium_e1 as e1, test_medium_e2 as e2
from tests.discord_stand import CATEGORY, CHAT, GID, LOGS, ROLES, Stand, fail

BASE = dt.datetime(2026, 12, 24, 12, tzinfo=dt.timezone.utc)


class Period(unittest.TestCase):
    def day(self, text, base=BASE):
        end = parse_period(text, base)
        return end and end.astimezone(MSK).strftime("%Y-%m-%d")

    def test_start_and_length(self):
        """«С <дата> на N дней», «с <дата> по <дата>», ISO: конец — не дата начала."""
        for text, day in (("отпуск с 28 декабря на 10 дней", "2027-01-07"), ("уехал на 10 дней с 28 декабря", "2027-01-07"),
                          ("на 14 дней с 1 января", "2027-01-15"), ("два месяца с 1 января", "2027-03-02"),
                          ("с 25 декабря по 8 января", "2027-01-08"), ("до 8 января с 25 декабря", "2027-01-08"),
                          ("с 28.12 на 10 дней", "2027-01-07"), ("с 28.12.2026 по 08.01.2027", "2027-01-08"), ("25.12-08.01", "2027-01-08"),
                          ("с 25 по 28 декабря", "2026-12-28"), ("25-28 декабря", "2026-12-28"), ("28 декабря на неделю", "2027-01-04"),
                          ("с завтра на неделю", "2027-01-01"), ("на неделю с завтрашнего дня", "2027-01-01"),
                          ("с понедельника на 2 недели", "2027-01-11"), ("с понедельника по пятницу", "2027-01-01"),
                          ("с 20 декабря на 14 дней", "2027-01-03"), ("с 2026-12-28 по 2027-01-08", "2027-01-08"),
                          ("2027-01-03", "2027-01-03"), ("2027-01-03T10:00:00", "2027-01-03"), ("с 1 марта до конца марта", "2027-03-31"),
                          ("с 5 числа на 10 дней", "2027-01-15"), ("с двумя детьми на неделю", "2026-12-31"),
                          ("c 28 декабря на 10 дней", "2027-01-07"), ("с 25 декабря до послезавтра", "2026-12-26"),
                          ("с 5 января, вернусь 20 января", "2027-01-20"), ("отпуск 15.03 на даче", "2027-03-15"),
                          ("до 15 января на море", "2027-01-15")):
            self.assertEqual(self.day(text), day, text)
        for text in ("с 28 декабря", "2027-13-40", "с 31 февраля", "2020-01-01"):  # начало без конца — не срок
            self.assertIsNone(self.day(text), text)
        self.assertEqual(self.day("с 25 декабря по 8 января", BASE + dt.timedelta(days=10)), "2027-01-08")  # уже начался

    def test_days_and_until(self):
        """Пришли и days, и until — берём то, что понято; отказ — только если не понято ничего."""
        from cogs.staff import Staff
        cog = Staff.__new__(Staff)
        cog.bot = MagicMock(db=DB(":memory:"), log=AsyncMock())
        cog.bot.role.return_value = None
        g, m = types.SimpleNamespace(id=5), MagicMock(id=2)

        def left(days, until):
            cog.bot.db.q("DELETE FROM vacations")
            said = asyncio.run(cog.start_vacation(g, m, days, "учёба", until))
            row = cog.bot.db.one("SELECT until FROM vacations")
            return row and (dt.datetime.fromisoformat(row["until"]) - dt.datetime.now(dt.timezone.utc)).total_seconds() / 86400, said
        self.assertAlmostEqual(left(10, "после экзаменов")[0], 10, 1)
        self.assertAlmostEqual(left("10", None)[0], 10, 1)
        self.assertAlmostEqual(left(None, None)[0], 7, 1)
        got, _ = left(10, "с завтрашнего дня")
        self.assertTrue(10.9 < got < 12, got)
        self.assertIn("Не понял срок", left(None, "до весны")[1])


class Hung(e1.AI):
    """Зависла одна модель: без ответа не остаёмся, но и не ждём каждую по очереди."""

    def run_all(self, ai, behave):
        async def call(prov, model):
            self.calls.append(model)
            what = behave(prov, model)
            if isinstance(what, Exception):
                raise what
            return what
        for prov in ("gemini", "groq"):
            setattr(ai, f"_{prov}", lambda model, *a, prov=prov, **k: call(prov, model))
        return asyncio.run(ai.ask("s", "p"))

    def test_spare_is_limited(self):
        """Gemini-1 завис, Groq в лимите → отвечает Gemini-2, и отдыхает только зависшая модель."""
        ai = self.make(gemini="g", groq="q")
        first = ai.chain()[0]

        def behave(prov, model):
            return asyncio.TimeoutError() if model == first[1] else ai_mod._RateLimited("лимит") if prov == "groq" else "ок"
        for _ in range(3):
            self.assertEqual(self.run_all(ai, behave), "ок")
        self.assertEqual(self.calls.count(first[1]), 1)
        self.assertNotIn("gemini", ai.rest)

    def test_spare_fails_later(self):
        """Весь Gemini отдыхает (Groq ответил), а потом Groq упёрся в лимит — пробуем нетронутые модели Gemini."""
        ai = self.make(gemini="g", groq="q")
        first = ai.chain()[0]
        self.assertEqual(self.run_all(ai, lambda p, m: asyncio.TimeoutError() if p == "gemini" else "ок"), "ок")
        self.assertIn("gemini", ai.rest)
        self.assertEqual(self.run_all(ai, lambda p, m: ai_mod._RateLimited("лимит") if p == "groq" else "ок"), "ок")
        self.assertEqual(self.calls.count(first[1]), 1)

    def test_dead_spare(self):
        """У запасного все модели сняты — он не запасной."""
        ai = self.make(gemini="g", groq="q")
        first = ai.chain()[0]
        ai.dead |= {pm for pm in ai.chain() if pm[0] == "groq"}
        self.assertEqual(self.run_all(ai, lambda p, m: asyncio.TimeoutError() if m == first[1] else "ок"), "ок")
        self.assertEqual(len(self.calls), 2)


for _name in [n for n in dir(e1.AI) if n.startswith("test")]:
    setattr(Hung, _name, None)  # помощники — те же, тесты — только свои


class Helper(unittest.TestCase):
    """Помощник с настоящей базой и подставными людьми (подготовка — из test_medium_e1)."""
    setUp, go, do, undo, room = (getattr(e1.Helper, n) for n in ("setUp", "go", "do", "undo", "room"))

    def test_site_tail(self):
        """Просьба о ссылке на сайт ловится с любым хвостом; чужие сайты и «где … сайт, на котором» — нет."""
        for t in ("скинь ссылку на сайт в лс", "кинь ссылку на сайт в личку", "дай ссылку на сайт ещё раз", "дай ссылку на сайт, плиз",
                  "скинь ссылку на сайт сюда", "скинь сайт бро", "пришли ссылку на сайт для входа", "кинь сайт мне в лс пожалуйста",
                  "дай ссылку на сайт", "где наш сайт?", "где сайт", "дай ссылку на сайт семьи", "можешь дать ссылку на сайт в лс",
                  "дай пожалуйста ссылку на наш сайт, не могу найти", "нужна ссылка на сайт"):
            self.assertTrue(self.a.site_intent(t), t)
        for t in ("где сайт, на котором продают шины", "найди сайт с шинами", "дай ссылку на сайт магазина", "скинь сайт с читами",
                  "дай сайт про машины", "покажи сайт администрации города", "дай ссылку на сайт мажестика", "скинь сайт, где есть карта",
                  "дай ссылку на сайт игры", "где на сайте менять роли", "дай сайт который ты нашёл", "скинь сайт discord",
                  "дай денег, я видел на сайте цену"):
            self.assertFalse(self.a.site_intent(t), t)

    # ---------- ответы на письма ----------
    def test_relay_is_answer(self):
        """Рассказ о сделанном — ответ, а не просьба: пересылаем сразу. Повелительное и вопрос с «?» — спрашиваем."""
        for t in ("поставил уже", "проверил, всё ок", "скинул деньги", "включил", "оформил отпуск", "узнаю и напишу", "позову Васю",
                  "найду вечером", "покажу завтра", "как раз в игре", "как скажете", "когда смогу — в 8", "кто-то забрал", "что-то около 5",
                  "пойду"):
            self.assertFalse(self.a.REQUEST_RX.search(t), t)
        for t in ("напомни мне завтра про сбор", "Включите музыку", "а сколько надо?", "проверь меня по форуму", "дай ссылку", "пойду, а куда? ",
                  "пожалуйста, найди Васю", "скинь правила"):
            self.assertTrue(self.a.REQUEST_RX.search(t), t)

    def test_relay_timeout(self):
        """Кнопку не нажали — говорим, как всё-таки ответить."""
        async def go():
            v = self.a.RelayAsk(self.cog, MagicMock(), "т", {"msg_id": 1}, "Юлиан")
            v.sent = AsyncMock()
            await v.on_timeout()
            return v.sent.edit.await_args.kwargs["content"]
        text = asyncio.run(go())
        self.assertIn("Юлиан", text)
        self.assertIn("ответ", text.lower())
        self.assertIn("на то самое", text)

    # ---------- кого имели в виду ----------
    def test_ids_with_names(self):
        """users:[6, "Вася"] — имя вперемешку с id не теряется; не нашли — сказано."""
        self.assertEqual([a["user"] for a in self.go({"type": "warn", "users": ["6", "Вася"]})["view"].plan], [6, 7])
        kw = self.go({"type": "warn", "users": ["6", "Аристарх"]})
        self.assertIn("Не нашёл: Аристарх", kw["embed"].description)
        again = self.a.tidy(self.a.tidy([{"type": "warn", "users": [6, "Вася"]}]))  # цепочка Claude прибирает план дважды
        self.assertEqual([m.id for m in self.cog.find_members(self.g, again[0])], [6, 7])

        async def ask():
            sent = AsyncMock()
            self.cog.proceed = AsyncMock()
            await self.cog.resume(self.ctx, "x", sent, self.a.tidy([{"type": "warn", "users": [6, "Дима"]}]), "")
            await sent.await_args.kwargs["view"].children[0].callback(MagicMock(user=self.ctx.author, response=AsyncMock()))
            return self.cog.proceed.await_args.args[3][0]["users"]
        self.assertEqual(asyncio.run(ask()), [6, 2])

    def test_vacation_for_unknown(self):
        """Кадры: названного нет — в отпуск не уходит тот, кто просил."""
        from cogs.staff import Staff
        st = self.cogs["Staff"] = Staff.__new__(Staff)
        st.bot = self.bot
        for a in ({"type": "vacation", "names": ["Аристарх"], "days": 7}, {"type": "vacation_end", "names": ["Аристарх"]},
                  {"type": "vacation", "user": 404, "days": 7}):
            out = self.do(a)
            self.assertTrue(out[0].startswith("❌"), out)
            self.assertIsNone(self.bot.db.one("SELECT * FROM vacations"))
        self.assertIn("Отпуск", self.do({"type": "vacation", "names": ["мне"], "days": 7})[0])
        self.assertEqual(self.bot.db.one("SELECT user_id FROM vacations")["user_id"], 1)

    def test_undo_after_own_business(self):
        """Напоминание, комната, своя заявка и свой отпуск не мешают отменить выговор; чужой отпуск — мешает."""
        from cogs.staff import Staff
        st = self.cogs["Staff"] = Staff.__new__(Staff)
        st.bot = self.bot
        self.cogs["Automation"] = MagicMock()
        self.cogs["VoiceRooms"] = MagicMock(room_speech=AsyncMock(return_value="🔒 Закрыл комнату."))
        self.do({"type": "warn", "user": 6})
        self.do({"type": "remind", "minutes": 5, "text": "сбор"})
        self.do({"type": "room", "op": "lock"})
        self.do({"type": "vacation", "days": 7})
        self.undo()
        self.assertEqual(self.cog.active_warns(self.g, self.all[5]), 0)
        self.do({"type": "warn", "user": 6})
        self.do({"type": "vacation", "user": 7, "days": 7})
        self.assertIn("Такое я отменить не могу", self.undo())

    def test_one_question_per_person(self):
        """Один Дима — один вопрос, сколько бы раз и в каких падежах его ни назвали."""
        def ask(*plan):
            async def go():
                sent = AsyncMock()
                self.cog.proceed = AsyncMock()
                await self.cog.resume(self.ctx, "x", sent, self.a.tidy(list(plan), 1), "")
                self.assertEqual(sent.await_count, 1)
                await sent.await_args.kwargs["view"].children[1].callback(MagicMock(user=self.ctx.author, response=AsyncMock()))
                self.assertEqual(sent.await_count, 1)
                return [a["users"] for a in self.cog.proceed.await_args.args[3]]
            return asyncio.run(go())
        self.assertEqual(ask({"type": "warn", "user": "Дима", "names": ["Диме"]}), [[3]])
        self.assertEqual(ask({"type": "warn", "names": ["Диме"]}, {"type": "mute", "names": ["Диму"]}), [[3], [3]])
        two = self.a.tidy([{"type": "warn", "users": ["Дима Первый", "Дима Второй"], "names": ["Дима Первый"]}])[0]
        self.assertEqual(sorted(two["names"]), ["Дима Второй", "Дима Первый"])


class Late(unittest.TestCase):
    """Нажатие дошло, а ответ на кнопку Discord не принял: дело всё равно делаем, один раз, и об итоге говорим."""

    def on_stand(self, work, late):
        async def go():
            from cogs.assistant import Assistant
            s = Stand()
            s.person(10, "Глава", ["leader"])
            s.person(11, "Дима", ["member"])
            await s.start()
            try:
                cog = Assistant(s.bot)
                s.late = late
                return await work(s, cog, s.guild.get_channel(CHAT))
            finally:
                s.late = None
                await s.stop()
        return asyncio.run(go())

    def test_confirm(self):
        async def work(s, cog, ch):
            from cogs.assistant import Confirm
            cog.run = AsyncMock(return_value=["⚖️ Выговор Диме (1/3)."])
            v = Confirm(cog, 10, [{"type": "warn", "user": 11}], MagicMock(channel=ch))
            v.sent = await ch.send("Подтверди", view=v)
            shown = dict(s.shown()[0])
            key = shown["components"][0]["components"][0]["custom_id"]
            for _ in range(2):
                await s.click(10, key, message=shown)
            self.assertEqual(cog.run.await_count, 1)
            self.assertFalse(s.messages[int(shown["id"])]["components"])  # мёртвых кнопок не осталось
            return " ".join(b["content"] for b, _ in s.sent("POST", f"/channels/{CHAT}/messages"))
        for error in (fail(404, 10062, "Unknown interaction"), fail(500)):
            with self.subTest(error=error.status):
                self.assertIn("✅ ⚖️ Выговор Диме", self.on_stand(work, error))

    def test_pick_and_relay(self):
        async def work(s, cog, ch):
            from cogs.assistant import RelayAsk, WhoView
            cog.resume, cog.relay_send, cog.dm_talk = AsyncMock(), AsyncMock(), AsyncMock()
            a = {"type": "warn", "names": ["Дима"]}
            ctx = MagicMock(author=s.guild.get_member(10), channel=ch)
            who = WhoView(cog, ctx, "x", AsyncMock(), [a], "", a, [s.guild.get_member(11)], "Дима")
            give, mine = (RelayAsk(cog, ctx, "т", {"msg_id": 5}, "Глава") for _ in range(2))
            for v, uid, n in ((who, 10, 0), (give, 11, 0), (mine, 11, 1)):
                v.sent = await ch.send("?", view=v)
                shown = dict(s.shown()[0])
                for _ in range(2):
                    await s.click(uid, shown["components"][0]["components"][n]["custom_id"], message=shown)
            self.assertEqual(a["_picked"], [11])
            return [f.await_count for f in (cog.resume, cog.relay_send, cog.dm_talk)]
        self.assertEqual(self.on_stand(work, fail(404, 10062, "Unknown interaction")), [1, 1, 1])


class Money(unittest.TestCase):
    """Казна (подготовка — из test_medium_e2): подтвердить некому; деньги записаны, а сообщение упало."""
    setUp, go, rows, decide = (getattr(e2.Money, n) for n in ("setUp", "go", "rows", "decide"))

    def alone(self):
        for m in (self.cash, self.worker):
            m.roles = [r for r in m.roles if r is not self.p.roles["treasurer"]]
        self.g.owner_id = self.boss.id

    def test_nobody_to_confirm(self):
        """Доступ к казне у одного: свой взнос записан сразу, с пометкой; висящая заявка не запирается."""
        self.db.gset(GID, "dues:amount", 100)
        self.assertTrue(self.go(self.tr.take_due(self.g, self.boss, self.boss)).startswith("🔐"))  # пока есть казначей
        self.alone()
        self.assertIn("закрыт ✅", self.decide(self.boss))
        self.db.q("DELETE FROM treasury_tx")
        self.assertIn("закрыт ✅", self.go(self.tr.take_due(self.g, self.boss, self.boss)))
        self.assertEqual(self.rows("due"), [100])
        self.assertIn("подтвердить некому", self.db.one("SELECT reason FROM treasury_tx")["reason"])
        self.assertIn("подтвердить некому", str(self.bot.log.await_args))
        self.go(self.tr.payout(self.g, self.boss, [(self.boss, 5)], "себе"))
        self.assertIn("Себе подтвердить нельзя", self.decide(self.boss))  # на выплаты себе послабления нет

    def test_written_but_message_failed(self):
        """Премия записана, а дальше — непредвиденная ошибка: повтор не предлагаем, отметка «выдана» остаётся."""
        self.db.q("INSERT INTO events(message_id, guild_id, data) VALUES(70, ?, ?)", GID, json.dumps({"bonus_paid": 2}))

        def ask(**kw):
            self.go(self.tr.payout(self.g, self.cash, [(self.cash, 500)], "премия", event=70, **kw))
            return self.db.one("SELECT MAX(id) m FROM treasury_pending")["m"]

        def state(pid):
            return (self.db.one("SELECT status FROM treasury_pending WHERE id=?", pid)["status"],
                    json.loads(self.db.one("SELECT data FROM events")["data"])["bonus_paid"], len(self.rows("out")))
        pid = ask()
        with patch.object(type(self.tr), "tell", AsyncMock(side_effect=RuntimeError("чек"))), self.assertLogs("family-bot.treasury", "ERROR"):
            said = self.decide(self.boss)
        self.assertIn("записана", said)
        self.assertIn("Повторять не нужно", said)
        self.assertEqual(state(pid), ("ok", 2, 1))
        with patch.object(self.tr, "draw", AsyncMock(side_effect=RuntimeError("чек"))), self.assertLogs("family-bot.treasury", "ERROR"):
            self.assertIn("Выплачено", self.go(self.tr.payout(self.g, self.boss, [(self.worker, 5)], "роли")))  # и прямая команда — не «ошибка»
        pid = ask()
        with patch.object(self.tr, "record", side_effect=sqlite3.OperationalError("диск")), self.assertLogs("family-bot.treasury", "ERROR"):
            self.assertIn("казна не тронута", self.decide(self.boss))
        self.assertEqual(state(pid), ("fail", None, 2))


class Copies(unittest.TestCase):
    def test_source_snapshot_stays(self):
        """Два снимка «до восстановления», восстанавливаем из старшего — он не удаляется раньше времени."""
        from cogs import daily
        with tempfile.TemporaryDirectory() as folder:
            live = os.path.join(folder, "live.db")
            c = sqlite3.connect(live)
            c.execute("CREATE TABLE t(x)")
            c.commit()
            for n in ("100000", "110000"):
                daily.host_backup(live, folder, f"prerestore-20261224-{n}.db")
            old = os.path.join(folder, "prerestore-20261224-100000.db")
            cog, seen = daily.Daily.__new__(daily.Daily), []
            cog.bot = MagicMock(close=AsyncMock())
            with patch.object(daily, "restore_into", lambda _, path: seen.append(os.path.exists(path))), patch.object(daily, "BACKUP_DIR", folder), \
                    patch.object(daily.config, "DB_PATH", live), patch.object(daily.asyncio, "sleep", AsyncMock()), \
                    patch("cogs.maintenance._restart_in_place"), self.assertLogs("family-bot.daily", "WARNING"):
                asyncio.run(cog.do_restore(MagicMock(followup=AsyncMock()), old, "снимок"))
            c.close()
            self.assertEqual((seen, os.path.exists(old)), ([True], True))
            self.assertEqual(len(daily.undo_points(folder)), 3)
            daily.host_backup(live, folder, "prerestore-20991224-100000.db")  # в следующий раз лишние уйдут
            self.assertEqual(len(daily.undo_points(folder)), 2)


class OldJournal(unittest.TestCase):
    def test_channel_from_text(self):
        """База прежней версии: канал старых записей о сообщениях берём из текста — один раз, при добавлении колонки."""
        from cogs import journal
        db = DB(":memory:")
        db.c.executescript(journal.SCHEMA.replace(", channel_id INTEGER);\n", ");\n", 1))
        for kind, text in (("messages", "🗑 удалено сообщение <@5> в <#30> (сам):\n> см. <#77>"), ("messages", "📝 <@5> изменил сообщение в <#31> ([к"),
                           ("messages", "🧹 массово удалено сообщений: 3 в 123456789012345678"), ("messages", "что-то"), ("voice", "зашёл в <#9>")):
            db.q("INSERT INTO member_log(guild_id,user_id,kind,text,ts) VALUES(5,5,?,?,1)", kind, text)
        with patch.object(journal.Journal, "flush", MagicMock()), patch.object(journal.Journal, "cleanup", MagicMock()):
            journal.Journal(MagicMock(db=db))
        self.assertEqual([r["channel_id"] for r in db.all("SELECT channel_id FROM member_log ORDER BY id")], [30, 31, 123456789012345678, None, None])


class Guard(unittest.TestCase):
    def test_own_deletes(self):
        """Журнал аудита закрыт: свои удаления — не тревога; чужие — одна тревога в 10 минут, а не каждые 4 удаления."""
        async def go():
            s = await Stand().start()
            try:
                await s.bot.load_extension("cogs.security")
                sec = s.bot.get_cog("Security")
                sec.alarm = AsyncMock()
                s.broken[("GET", "audit-logs")] = fail(403, 50013)

                async def rooms(n, own):
                    chans = [await s.guild.create_voice_channel(f"К{i}", category=s.guild.get_channel(CATEGORY)) for i in range(n)]
                    await s.settle()
                    for c in chans:
                        if own:
                            await c.delete()
                        else:
                            s.event("channel_delete", s.channels.pop(c.id))
                    await s.settle()
                    return sec.alarm.await_count
                out = [await rooms(5, True), await rooms(4, False), await rooms(8, False)]
                sec.nameless = {k: t - 601 for k, t in sec.nameless.items()}
                return [*out, await rooms(4, False)]
            finally:
                await s.stop()
        self.assertEqual(asyncio.run(go()), [0, 1, 1, 2])


class Terms(unittest.TestCase):
    """Испытательные сроки, по которым решение уже спрашивали."""

    def on_stand(self, work, n=5):
        async def go():
            s = Stand()
            s.person(10, "Кадры", ["leader"])
            for i in range(20, 20 + n):
                s.person(i, f"Новик{i}", ["member"])
            await s.start()
            try:
                db = s.bot.db
                db.gset(GID, "ch:hrlog", LOGS)
                db.gset(GID, "role:hr_head", ROLES["leader"])
                await s.bot.load_extension("cogs.mentorship")
                cog = s.bot.get_cog("Mentorship")
                cog.due_loop.cancel()
                s.bot.feature = lambda g, k: k in ("hr", "hr:auto", "hr:exam")
                cog.exam_ok = lambda *a: False
                ago = lambda d: (e2.now() - dt.timedelta(days=d)).isoformat()  # noqa: E731
                for i in range(20, 20 + n):
                    db.q("INSERT INTO mentorships(guild_id,mentor_id,newbie_id,started_at,due_at,checklist,status,asked,reminded,thread_id) "
                         "VALUES(?,0,?,?,?,'[]','active',1,2,0)", GID, i, ago(12), ago(5))
                real = time.time

                async def tick(days):
                    k = len(s.sent("POST", f"/channels/{LOGS}/messages"))
                    with patch("cogs.mentorship.time.time", lambda: real() + days * 86400):
                        await cog.due_loop.coro(cog)
                    await s.settle()
                    return [b for b, _ in s.sent("POST", f"/channels/{LOGS}/messages")[k:]]
                return await work(s, cog, tick)
            finally:
                await s.stop()
        return asyncio.run(go())

    def test_one_message_two_repeats(self):
        async def work(s, cog, tick):
            s.message(LOGS, {"components": [{"type": 1, "components": [{"type": 2, "style": 1, "label": "x", "custom_id": "mdec:1:promote"}]}]}, 3)
            self.assertEqual(await tick(0), [])
            self.assertGreater(len({r["asked_ts"] for r in s.bot.db.all("SELECT asked_ts FROM mentorships")}), 1)  # отсчёт разнесён
            got = [await tick(d / 2) for d in range(1, 60)]
            self.assertLessEqual(max(map(len, got)), 1)  # за раз — одно сообщение на сервер
            posts = [b for x in got for b in x]
            for uid in range(20, 25):
                self.assertEqual(sum(f"<@{uid}>" in json.dumps(b["embeds"]) for b in posts), 2, uid)  # не больше двух повторов
            self.assertTrue(all(b["content"].count("<@&") == 1 for b in posts))
            self.assertEqual(s.messages[3]["components"], [])  # карточка прежней версии
            left = [m for m in s.messages.values() if m["components"]]
            ids = [c["custom_id"].split(":")[1] for m in left for r in m["components"] for c in r["components"]]
            self.assertEqual(sorted(set(ids)), ["1", "2", "3", "4", "5"])
            for i in set(ids):  # у каждого кнопки остались только на одной карточке
                self.assertEqual(sum(f":{i}\"" in json.dumps(m["components"]) or f":{i}:" in json.dumps(m["components"]) for m in left), 1)
        self.on_stand(work)

    def test_decide_from_list(self):
        """Кнопка из общего списка → личное окно с решением; решили — кнопка из списка уходит."""
        async def work(s, cog, tick):
            s.bot.db.q("UPDATE mentorships SET asked_ts=1")
            posts = await tick(0)
            self.assertEqual(len(posts), 1)
            s.bot.set_rank = AsyncMock()
            cog.exam_ok = lambda *a: True
            await s.click(10, "mask:2")
            said = await s.click(10, "mdec:2:promote")
            self.assertIn("прошёл испытательный срок", said)
            shown = json.dumps([m["components"] for m in s.messages.values()])
            self.assertNotIn("mask:2\"", shown)
            self.assertIn("mask:1\"", shown)
        self.on_stand(work, 3)


if __name__ == "__main__":
    unittest.main()
