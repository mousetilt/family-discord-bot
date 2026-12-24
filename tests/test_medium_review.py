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


if __name__ == "__main__":
    unittest.main()
