# -*- coding: utf-8 -*-
"""«Напиши тем, кто неактивен 3 дня» — ЛС только им, а не всей семье."""
import asyncio
import os
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import datetime as dt  # noqa: E402

from cogs.assistant import Assistant  # noqa: E402
from core.botcore import now  # noqa: E402
from core.db import DB  # noqa: E402

ASK = "Напиши тем кто неактивен более 3 дней, спроси куда пропали"


class DmGroup(unittest.TestCase):
    def setUp(self):
        bot = self.bot = MagicMock(db=DB(":memory:"))
        bot.role.return_value = None
        bot.rank_index.return_value = 5
        bot.has.return_value = True
        bot.family.return_value = {"name": "Ульяновы"}
        self.all = [MagicMock(id=i, display_name=n, bot=False, voice=None, roles=[], send=AsyncMock(
            return_value=MagicMock(id=100 + i))) for i, n in ((1, "Юлиан"), (2, "Петя"), (3, "Ваня"), (4, "Коля"))]
        bot.family_members.side_effect = lambda g: self.all
        for m, days in zip(self.all, (9, 5, 0, 4)):  # автор сам «неактивен» — себе не пишем; Ваня активен
            bot.db.q("INSERT INTO activity(guild_id, user_id, last_seen) VALUES(5,?,?)", m.id,
                     (now() - dt.timedelta(days=days, hours=1)).isoformat())
        g = MagicMock(id=5, members=self.all)
        g.get_member.side_effect = lambda u: next((m for m in self.all if m.id == u), None)
        self.ctx = types.SimpleNamespace(guild=g, author=self.all[0], channel=MagicMock(id=8), voice=False, mentions=[],
                                         content=ASK)
        bot.log = AsyncMock()
        self.cog = Assistant(bot)

    def go(self, *plan, request=ASK):
        send = AsyncMock()
        asyncio.run(self.cog.proceed(self.ctx, request, send, list(plan), ""))
        return send.await_args.kwargs

    def sent(self):
        return [m.display_name for m in self.all if m.send.await_count]

    def confirm(self, kw):
        asyncio.run(self.cog.run(self.ctx, kw["view"].plan))
        return self.sent()

    def test_screenshot_case(self):
        """Ровно то, что вернул ИИ на скрине: список отдельно, ЛС — «вся семья»."""
        kw = self.go({"type": "people", "inactive_days": 3}, {"type": "dm", "source": "family", "text": "Живой?"})
        d = kw["embed"].description
        self.assertIn("2 чел.", d)
        self.assertIn("Петя, Коля" if "Петя, Коля" in d else "Коля, Петя", d)
        self.assertNotIn("ВСЕЙ СЕМЬЕ", d)
        self.assertNotIn("Ваня", d)
        self.assertEqual(self.sent(), [])  # до «Выполнить» никому
        self.assertEqual(self.confirm(kw), ["Петя", "Коля"])

    def test_filter_and_recipients_frozen(self):
        kw = self.go({"type": "dm", "filter": {"inactive_days": 3}, "text": "Живой?", "_ids": [3]})
        self.bot.db.q("UPDATE activity SET last_seen=?", (now() - dt.timedelta(days=30)).isoformat())
        self.assertEqual(self.confirm(kw), ["Петя", "Коля"])  # кого показали — тем и ушло, чужой _ids отброшен

    def test_unclear_group_is_not_everyone(self):
        for a in ({"source": "family"}, {"source": "family", "filter": {"rank": "чепуха"}}, {"filter": {"x": 1}}):
            kw = self.go({"type": "dm", "text": "Живой?", **a})
            self.assertNotIn("view", kw, a)
            self.assertIn("всей семье слать не буду", kw["content"])
        self.assertNotIn("view", self.go({"type": "dm", "source": "family", "text": "x"}, request="напиши неактивным"))

    def test_nobody(self):
        kw = self.go({"type": "dm", "filter": {"inactive_days": 300}, "text": "Живой?"})
        self.assertIn("Писать некому", kw["content"])

    def test_really_everyone_and_person(self):
        kw = self.go({"type": "dm", "source": "family", "text": "Сбор"}, request="напиши всем: сбор для тех, кто хочет")
        self.assertIn("ВСЕЙ СЕМЬЕ", kw["embed"].description)
        kw = self.go({"type": "people", "inactive_days": 3}, {"type": "dm", "users": [3], "text": "Привет"},
                     request="покажи неактивных и напиши Ване")
        self.assertEqual(self.confirm(kw), ["Ваня"])

    def test_yes_no_question(self):
        asks = MagicMock(send=AsyncMock(return_value="ok"))
        self.bot.get_cog.side_effect = lambda n: asks if n == "Asks" else None
        kw = self.go({"type": "ask_yesno", "group": "вся семья", "filter": {"inactive_days": 3}, "text": "Вернёшься?"})
        asyncio.run(self.cog.run(self.ctx, kw["view"].plan))
        self.assertEqual([m.display_name for m in asks.send.await_args.args[3]], ["Коля", "Петя"])


if __name__ == "__main__":
    unittest.main()
