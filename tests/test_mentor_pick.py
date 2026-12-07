import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs.mentorship import Mentorship
from core.db import DB


def role(rid, name):
    r = MagicMock()
    r.id, r.name = rid, name
    return r


class Pick(unittest.TestCase):
    def setUp(self):
        self.m = Mentorship.__new__(Mentorship)
        self.m.bot = MagicMock()
        self.m.bot.db = DB(":memory:")
        self.m.bot.role.return_value = None
        self.mentor_role = role(77, "🎓 Наставники семьи")
        self.g = MagicMock(id=5)
        self.g.roles = [self.mentor_role, role(78, "Член семьи")]
        self.tutor = MagicMock(id=2, bot=False, roles=[self.mentor_role], display_name="Даша")
        self.newbie = MagicMock(id=3, bot=False, roles=[], display_name="Петя", mention="<@3>")
        self.g.members = [self.tutor, self.newbie]

    def test_role_by_name_when_not_bound(self):
        self.m.bot.role_ids.return_value = set()  # роль не привязана к боту — берём по названию
        self.assertIs(self.m.pick_mentor(self.g, self.newbie.id), self.tutor)
        self.m.bot.role_ids.return_value = {99}  # привязана другая роль — по названию не ищем
        self.assertIsNone(self.m.pick_mentor(self.g, self.newbie.id))

    def test_reason_no_channel(self):
        self.m.bot.role_ids.return_value = {77}
        self.m.bot.ch.return_value = None
        self.m.bot.log = AsyncMock()
        self.m.bot.checklist.return_value = ["a"]
        self.m.days = MagicMock(return_value=7)
        row = asyncio.run(self.m._assign(self.g, self.newbie, None, None, None))
        self.assertIsNone(row["thread_id"])
        self.assertIn("нет канала наставничества", self.m.why_not(self.g, self.newbie))

    def test_reason_no_permission(self):
        self.m.bot.role_ids.return_value = {77}
        ch = MagicMock(spec=discord.TextChannel)
        ch.name = "наставничество"
        ch.permissions_for.return_value.create_private_threads = False
        self.m.bot.ch.side_effect = lambda g, k: ch if k == "mentoring" else None
        self.m.bot.log = AsyncMock()
        self.m.bot.checklist.return_value = ["a"]
        self.m.days = MagicMock(return_value=7)
        asyncio.run(self.m._assign(self.g, self.newbie, None, None, None))
        self.assertIn("приватные ветки", self.m.why_not(self.g, self.newbie))


if __name__ == "__main__":
    unittest.main()
