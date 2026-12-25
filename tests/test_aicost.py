# -*- coding: utf-8 -*-
"""Деньги Claude: цена ответа, учёт по семьям и ключам, остаток «шагам», показ, переход со Sonnet 5.6 на следующую модель."""
import asyncio
import types
import unittest
from unittest import mock

from core import ai as A, aicost as C, config, family
from core.db import DB

M = 1_000_000
FAST, SMART = config.CLAUDE_MODEL_FAST, config.CLAUDE_MODEL_SMART


def run(coro):
    return asyncio.run(coro)


def reply(text="ок", stop="end_turn", **usage):
    return {"content": [{"type": "text", "text": text}] if text else [], "stop_reason": stop, "usage": usage}


class Price(unittest.TestCase):
    def eq(self, model, usd, searches=0, **usage):
        self.assertAlmostEqual(C.cost(model, usage, searches), usd, places=9)

    def test_prices(self):
        self.eq("claude-sonnet-5-6", 12.1, input_tokens=M, output_tokens=M, cache_read_input_tokens=M)
        self.eq("claude-sonnet-5-5", 12.1, input_tokens=M, output_tokens=M, cache_read_input_tokens=M)
        self.eq("claude-opus-5-6", 24.2, input_tokens=M, output_tokens=M, cache_read_input_tokens=M)
        self.eq("claude-haiku-5-5", 0.01 + 0.5, input_tokens=100_000, output_tokens=M)
        self.eq("claude-haiku-5-5-20260901", 0.01, input_tokens=100_000)
        self.eq("claude-new-9", 24, input_tokens=M, output_tokens=M)  # незнакомая — по самой дорогой

    def test_long_haiku(self):
        self.eq("claude-haiku-5-5", 0.2 * 0.5 + 2.5, input_tokens=200_000, output_tokens=M)
        # длина запроса — вместе с кэшем
        self.eq("claude-haiku-5-5", (1000 * 0.5 + 100_000 * 0.05) / M, input_tokens=1000, cache_read_input_tokens=100_000)

    def test_cache_write(self):
        self.eq("claude-sonnet-5-6", 2.5, cache_creation_input_tokens=M)
        self.eq("claude-sonnet-5-6", 4.0 + 2.5, cache_creation_input_tokens=2 * M,
                cache_creation={"ephemeral_5m_input_tokens": M, "ephemeral_1h_input_tokens": M})

    def test_searches(self):
        self.eq("claude-sonnet-5-6", 0.03, searches=3)
        self.eq("claude-sonnet-5-6", 0.03, searches=3, server_tool_use={"web_search_requests": 3})  # не дважды
        self.eq("claude-sonnet-5-6", 0.02, server_tool_use={"web_search_requests": 2})

    def test_two_models_in_one_answer(self):
        self.eq("claude-opus-5-6", 4 + 2, input_tokens=M, iterations=[
            {"type": "message", "model": "claude-opus-5-6", "input_tokens": M},
            {"type": "fallback_message", "model": "claude-sonnet-5-5", "input_tokens": M}])

    def test_garbage(self):
        for u in (None, {}, [], {"input_tokens": None, "cache_creation": 5, "iterations": 1}):
            self.assertEqual(C.cost("x", u), 0)


class Ledger(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")

    def test_days_kinds_families(self):
        noon = 1_798_189_200 + 0  # любой момент; важны только сутки
        with mock.patch.object(C.time, "time", return_value=noon):
            self.assertAlmostEqual(C.record(self.db, 5, SMART, {"input_tokens": M}), 2)
            C.record(self.db, 5, SMART, {"input_tokens": M}, "steps")
            C.record(self.db, 6, SMART, {"input_tokens": M})
            self.assertAlmostEqual(C.spent(self.db, 5), 4)
            self.assertAlmostEqual(C.spent(self.db, 5, kind="steps"), 2)
            self.assertAlmostEqual(C.spent(self.db, None), 6)
        with mock.patch.object(C.time, "time", return_value=noon + 86400):
            self.assertEqual(C.spent(self.db, 5), 0)
            self.assertAlmostEqual(C.spent(self.db, 5, days=2), 4)
        with mock.patch.object(C.time, "time", return_value=noon + 400 * 86400):
            C.prune(self.db)
            self.assertAlmostEqual(C.spent(self.db, None, 500), 6)
        with mock.patch.object(C.time, "time", return_value=noon + 401 * 86400):
            C.prune(self.db)
            self.assertEqual(self.db.all("SELECT * FROM ai_cost"), [])

    def test_day_is_moscow(self):
        with mock.patch.object(C.time, "time", return_value=1_798_146_000):  # 24.12.2026 21:00 UTC — уже 25-е по Москве
            C.record(self.db, 5, SMART, {"input_tokens": 1})
        self.assertEqual(self.db.one("SELECT day FROM ai_cost")["day"], "2026-12-25")

    def test_own_key_guessed(self):
        C.record(self.db, 5, SMART, {"input_tokens": M})
        C.secret.write(self.db, "ai:claude", "sk", 5)
        C.record(self.db, 5, SMART, {"input_tokens": M})
        self.assertAlmostEqual(C.spent(self.db, 5, own=True), 2)
        self.assertAlmostEqual(C.spent(self.db, 5, own=False), 2)

    def test_broken_db_does_not_break_answer(self):
        with self.assertLogs("family-bot.aicost", "ERROR"):
            self.assertEqual(C.record(None, 5, SMART, {"input_tokens": 1}), 0.0)

    def test_steps_left(self):
        g = types.SimpleNamespace(id=5)
        bot = types.SimpleNamespace(db=self.db, num=lambda guild, k: family.number(self.db, guild.id, k))
        self.assertEqual(C.steps_left(bot, g), 100)
        C.record(self.db, 5, SMART, {"input_tokens": 100_000}, "steps")
        C.record(self.db, 5, SMART, {"input_tokens": M})  # обычные вопросы и чужие семьи шагам не мешают
        C.record(self.db, 6, SMART, {"input_tokens": M}, "steps")
        self.assertEqual(C.steps_left(bot, g), 80)
        C.record(self.db, 5, SMART, {"input_tokens": M}, "steps")
        self.assertEqual(C.steps_left(bot, g), 0)
        self.db.gset(5, "set:steps_cents", 0)
        self.assertEqual(C.steps_left(bot, g), 0)

    def test_host_key_has_a_ceiling(self):
        """Платит ключ хоста — «шагам» не больше, чем разрешил владелец бота; свой ключ и главный сервер — сколько сказала семья."""
        bot = types.SimpleNamespace(db=self.db, home_id=1, num=lambda guild, k: family.number(self.db, guild.id, k))
        g, home = types.SimpleNamespace(id=5), types.SimpleNamespace(id=1)
        for x in (5, 1):
            self.db.gset(x, "set:steps_cents", 100000)
        self.assertEqual((C.steps_left(bot, g), C.steps_left(bot, home)), (100, 100000))
        self.db.set("bill:steps_cap", "40")
        self.assertEqual(C.steps_left(bot, g), 40)
        C.secret.write(self.db, "ai:claude", "sk", 5)
        self.assertEqual(C.steps_left(bot, g), 100000)

    def test_lines(self):
        self.assertIn("сегодня 0.00 $, за месяц 0.00 $ (примерно, по ценам на 25.12.2026)", C.line(self.db, 5))
        C.record(self.db, 5, SMART, {"input_tokens": M}, own=True)
        C.record(self.db, 6, SMART, {"input_tokens": 100}, own=False)
        self.assertTrue(C.line(self.db, 5).endswith("— на ключе семьи"))
        self.assertIn("меньше 0.01 $", C.line(self.db, 6))
        self.assertTrue(C.line(self.db, 6).endswith("— на ключе бота"))
        C.record(self.db, 5, SMART, {"input_tokens": M}, own=False)
        self.assertIn("за месяц 4.00 $", C.line(self.db, 5))
        self.assertTrue(C.line(self.db, 5).endswith("из них на ключе семьи за месяц 2.00 $"))
        bot = types.SimpleNamespace(db=self.db, is_home=lambda g: g.id == 5)
        home, other = (C.status(bot, types.SimpleNamespace(id=i))[0] for i in (5, 6))
        self.assertIn("всего по боту", home)
        self.assertNotIn("4.00", other)  # чужой расход семье не виден


class Answers(unittest.TestCase):
    """Точки записи в core/ai.py: обычный ответ, отказ, пустой ответ, вопрос с поиском."""

    def setUp(self):
        self.ai = A.AI(DB(":memory:"), keys={"claude": "sk"}, scope=5, primary="claude")

    def rows(self):
        return [(r["guild_id"], r["model"], r["kind"], r["own"], r["calls"], r["searches"])
                for r in self.ai.db.all("SELECT * FROM ai_cost ORDER BY rowid")]

    def test_ask_refusal_and_cut(self):
        for data in (reply(input_tokens=M), reply("", "refusal", input_tokens=M), reply("", "max_tokens", input_tokens=M)):
            self.ai._post = mock.AsyncMock(return_value=data)
            try:
                run(self.ai._claude(SMART, "s", "p", 50))
            except A.AIUnavailable:
                pass
        self.assertEqual(self.rows(), [(5, SMART, "ask", 1, 3, 0)])
        self.assertAlmostEqual(C.spent(self.ai.db, 5), 6)

    def test_served_model(self):
        self.ai._post = mock.AsyncMock(return_value={**reply(input_tokens=M), "model": "claude-opus-5-6"})
        run(self.ai._claude(SMART, "s", "p", 50))
        self.assertAlmostEqual(C.spent(self.ai.db, 5), 4)

    def test_host_key(self):
        self.ai._post = mock.AsyncMock(return_value=reply(input_tokens=M))
        with mock.patch.object(config, "ANTHROPIC_KEY", "sk"):
            run(self.ai.ask("s", "p"))
        self.assertEqual(self.rows(), [(5, FAST, "ask", 0, 1, 0)])

    def test_web(self):
        self.ai._post = mock.AsyncMock(side_effect=[
            {**reply("Ищу", "pause_turn", server_tool_use={"web_search_requests": 2})}, reply("Ответ", input_tokens=M)])
        run(self.ai.research("s", "p"))
        self.assertEqual(self.rows(), [(5, SMART, "web", 1, 2, 2)])
        self.assertAlmostEqual(C.spent(self.ai.db, 5, kind="web"), 2.02)


class NextModel(unittest.TestCase):
    """Ключ не знает новую модель — отвечает следующая."""

    def setUp(self):
        self.ai = A.AI(DB(":memory:"), keys={"claude": "sk"}, scope=5, primary="claude")
        self.asked = []

        async def post(url, payload, headers, timeout=30):
            self.asked.append(payload["model"])
            if payload["model"] == SMART:
                raise A._ModelMissing("model: not found")
            return reply("да")
        self.ai._post = post

    def test_default(self):
        self.assertEqual(SMART, "claude-sonnet-5-6")
        self.assertIn(SMART, A.CLAUDE_FALLBACK_MODELS)
        self.assertEqual(self.ai.chain(smart=True), [("claude", SMART), ("claude", FAST)])

    def test_ask(self):
        self.assertEqual([run(self.ai.ask("s", "p", smart=True)) for _ in range(2)], ["да", "да"])
        self.assertEqual(self.asked, [SMART, FAST, FAST])

    def test_research(self):
        self.assertEqual([run(self.ai.research("s", "p"))[0] for _ in range(2)], ["да", "да"])
        self.assertEqual(self.asked, [SMART, FAST, FAST])

    def test_research_no_models(self):
        self.ai._post = mock.AsyncMock(side_effect=A._ModelMissing("нет"))
        with self.assertRaises(A.AIUnavailable):
            run(self.ai.research("s", "p"))


class Shown(unittest.IsolatedAsyncioTestCase):
    async def test_site_tab(self):
        from cogs import web
        from tests import test_web
        bot, g = test_web.make_bot()
        C.record(bot.db, 5, SMART, {"input_tokens": M})
        C.record(bot.db, 6, SMART, {"input_tokens": 3 * M})
        w = web.Web.__new__(web.Web)
        w.bot = bot
        with mock.patch.object(web.Web, "form", lambda self, g, s, what, inner, *a: inner), \
                mock.patch.object(web.Web, "cf_block", lambda self, g: ""):
            page = w.t_ai(g, {})
        self.assertIn("Claude: сегодня 2.00 $, за месяц 2.00 $", page)

    async def test_old_rows_cleaned_by_journal(self):
        from cogs.journal import Journal
        db = DB(":memory:")
        db.q("INSERT INTO ai_cost(day, guild_id, model, kind, usd) VALUES('2020-01-01', 5, 'm', 'ask', 1)")
        db.c.execute("CREATE TABLE IF NOT EXISTS msg_cache(ts INTEGER)")
        db.c.execute("CREATE TABLE IF NOT EXISTS member_log(guild_id INTEGER, ts INTEGER)")
        bot = types.SimpleNamespace(db=db, get_cog=lambda n: None, num=lambda g, k: 30)
        await Journal.cleanup.coro(types.SimpleNamespace(bot=bot))
        self.assertEqual(db.all("SELECT * FROM ai_cost"), [])


if __name__ == "__main__":
    unittest.main()
