"""Распределение: варианты, выбор с заменой, таблица «кто куда» + не выбравшие, CSV."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import choices as ch
from cogs import hub
from core import config
from core.db import DB
from core.family import MODULES


def member(uid, name):
    m = MagicMock()
    m.id, m.display_name, m.bot = uid, name, False
    return m


class Parse(unittest.TestCase):
    def test_options(self):
        self.assertEqual(ch.parse_options("📰 Вести, 🪖 Армия"), ["📰 Вести", "🪖 Армия"])
        self.assertEqual(ch.parse_options("Вести / армия ; Вести\nМЧС"), ["Вести", "армия", "МЧС"])
        self.assertEqual(len(ch.parse_options(",".join(str(i) for i in range(9)))), 5)
        self.assertEqual(ch.parse_options(" , "), [])

    def test_wiring(self):
        self.assertIn("cogs.choices", config.EXTENSIONS)
        self.assertIn("choice", MODULES["events"][1])
        self.assertEqual(hub.ACTIONS["choice"][2], "распределение")
        self.assertIn("распределение", hub.HIDDEN_FOR_MEMBERS)


class Flow(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.db.c.executescript(ch.SCHEMA)
        self.bot = MagicMock()
        self.bot.db = self.db
        self.bot.in_family.return_value = True
        self.bot.rank_name.return_value = "👥 Член семьи"
        self.people = {1: member(1, "Петя"), 2: member(2, "Вася"), 3: member(3, "Коля")}
        self.guild = MagicMock()
        self.guild.id = 10
        self.guild.get_member.side_effect = self.people.get
        self.bot.family_members.return_value = list(self.people.values())
        self.db.q("INSERT INTO applications(guild_id, user_id, nick, static_id, status) VALUES(10, 1, 'Petr_Ulyanov', "
                  "'123', 'accepted')")
        self.db.q("INSERT INTO choice_posts(guild_id, channel_id, message_id, author_id, title, options, created_at) "
                  "VALUES(10, 5, 6, 1, 'Куда идём', ?, 0)", json.dumps(["📰 Вести", "🪖 Армия"]))
        self.pid = self.db.one("SELECT MAX(id) m FROM choice_posts")["m"]
        self.cog = ch.Choices.__new__(ch.Choices)
        self.cog.bot, self.cog.locks, self.cog.dirty = self.bot, {}, set()
        self.cog.refresh_dm = AsyncMock()

    def click(self, uid, i):
        inter = MagicMock()
        inter.guild, inter.user = self.guild, self.people[uid]
        inter.response.edit_message = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.followup.send = AsyncMock()
        asyncio.run(self.cog.choose(inter, self.pid, i))
        return inter

    def test_choose_replace_and_table(self):
        self.click(1, 1)
        self.click(2, 0)
        inter = self.click(1, 0)  # передумал
        self.assertIn("было: 🪖 Армия", inter.followup.send.call_args.args[0])
        self.assertEqual(ch.counts(self.db, self.pid, 2), [2, 0])
        post = self.db.one("SELECT * FROM choice_posts WHERE id=?", self.pid)
        opts, by, missing, csv_text = ch.table(self.bot, self.guild, post)
        self.assertEqual(len(by[0]), 2)
        self.assertIn("Petr_Ulyanov [123]", by[0][0])
        self.assertEqual([m.display_name for m in missing], ["Коля"])
        self.assertIn("Коля", csv_text)
        self.assertIn("не выбрал", csv_text)
        self.assertTrue(csv_text.startswith("﻿"))

    def test_outsider_and_closed(self):
        self.bot.in_family.return_value = False
        inter = self.click(2, 0)
        self.assertIn("только семья", inter.response.send_message.call_args.args[0])
        self.bot.in_family.return_value = True
        self.db.q("UPDATE choice_posts SET closed=1 WHERE id=?", self.pid)
        inter = self.click(2, 0)
        self.assertIn("закрыт", inter.response.send_message.call_args.args[0])
        self.assertEqual(ch.counts(self.db, self.pid, 2), [0, 0])


if __name__ == "__main__":
    unittest.main()
