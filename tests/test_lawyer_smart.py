# -*- coding: utf-8 -*-
"""Юрист не отмахивается «у нас этого нет»: Миранда, поиск по смыслу, инструкция семьи."""
import asyncio
import os
import unittest

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from core.db import DB  # noqa: E402
from core.kb import KnowledgeBase  # noqa: E402
from core.legal import expand_query, topic_hints  # noqa: E402
from tests.test_lawdocs import make  # noqa: E402

NORM = "Статья 31. При задержании сотрудник обязан разъяснить задержанному право хранить молчание и право на защитника."


class Smart(unittest.TestCase):
    def base(self):
        db = DB(":memory:")
        kb = KnowledgeBase(db)
        filler = "\n".join(f"Статья {i}. Парковка транспорта у здания номер {i} запрещена вечером и ночью." for i in range(40, 700))
        kb.add(7, "Процессуальный кодекс", None, "laws", filler + "\n" + NORM, 1)
        return kb

    def test_miranda_finds_rights_of_detained(self):
        kb = self.base()
        self.assertTrue(kb.big(7))
        self.assertNotIn("хранить", "какую Миранду зачитывать?")
        self.assertIn("хранить молчание", expand_query("какую Миранду зачитывать?"))
        self.assertIn("Статья 31", kb.search(7, "какую Миранду зачитывать?", k=3)[0]["text"])
        for q in ("какую миранду читать", "что зачитать из прав при задержании", "права при задержании"):
            self.assertTrue(topic_hints(q), q)
        for q in ("какой штраф за парковку", "имею ли я право на отпуск"):
            self.assertFalse(topic_hints(q), q)

    def test_extra_queries_widen_search(self):
        kb = self.base()

        async def none(*a, **k):
            return None
        kb.semantic = none
        text, _, _ = asyncio.run(kb.context_smart(7, "он молчал, что делать", None, extra=["право хранить молчание защитник"]))
        self.assertIn("Статья 31", text)

    def ask(self, question, big=True, own=None, plan=None):
        law, ai, db = make(claude=False)
        got = {}

        async def ctx(gid, q, a, extra=()):
            got["extra"] = list(extra)
            return "=== УПК ===\n" + NORM, [("УПК", "")], False

        async def js(system, prompt, **kw):
            if isinstance(plan, Exception):
                raise plan
            return plan
        law.bot.kb.context_smart, law.bot.kb.big, ai.ask_json = ctx, (lambda gid: big), js
        if own:
            db.gset(7, "text:lawyer", own)
        asyncio.run(law.answer_full(7, question, "q"))
        return ai.calls[-1][0], got["extra"]

    def test_prompt(self):
        system, extra = self.ask("какую Миранду нужно зачитывать?", own="Отвечай как старый адвокат.",
                                 plan={"queries": ["права задержанного", "обязанности при задержании"]})
        self.assertEqual(extra, ["права задержанного", "обязанности при задержании"])
        self.assertIn("правило Миранды", system)
        self.assertIn("ЗАПРЕЩЁН", system)
        self.assertIn("старый адвокат", system)
        self.assertNotIn("так и скажи: «в базе сервера этого нет»", system)

    def test_plan_is_optional(self):
        for plan in (RuntimeError("лимит"), None, {"queries": "x"}, {}):
            self.assertEqual(self.ask("штраф за таран?", plan=plan)[1], [])
        self.assertEqual(self.ask("штраф?", big=False, plan={"queries": ["a"]})[1], [])

    def test_settings_field_is_empty_by_default(self):
        from unittest.mock import MagicMock
        from cogs.control import text_default
        bot = MagicMock(db=DB(":memory:"))
        bot.situational.return_value = [("в", "п")]
        g = MagicMock(id=7)
        self.assertEqual(text_default(bot, g, "lawyer"), "")
        bot.db.gset(7, "text:lawyer", "моё")
        self.assertEqual(text_default(bot, g, "lawyer"), "моё")


if __name__ == "__main__":
    unittest.main()
