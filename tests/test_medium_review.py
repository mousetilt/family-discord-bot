# -*- coding: utf-8 -*-
"""Враждебная проверка средних исправлений: сроки, зависший ИИ, помощник, казна, копии, защита, наставники, журнал. Без сети."""
import asyncio
import datetime as dt
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

from core import ai as ai_mod
from core.db import DB
from core.parse import MSK, parse_period
from tests import test_medium_e1 as e1
from tests.discord_stand import CHAT, Stand, fail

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
            for v, uid, n in ((who, 10, 0), (RelayAsk(cog, ctx, "т", {"msg_id": 5}, "Глава"), 11, 0), (RelayAsk(cog, ctx, "т", {"msg_id": 5}, "Г"), 11, 1)):
                v.sent = await ch.send("?", view=v)
                shown = dict(s.shown()[0])
                for _ in range(2):
                    await s.click(uid, shown["components"][0]["components"][n]["custom_id"], message=shown)
            self.assertEqual(a["_picked"], [11])
            return [f.await_count for f in (cog.resume, cog.relay_send, cog.dm_talk)]
        self.assertEqual(self.on_stand(work, fail(404, 10062, "Unknown interaction")), [1, 1, 1])


if __name__ == "__main__":
    unittest.main()
