"""Вопрос «да/нет» в ЛС: кому (распределение / работа / семья), кнопки, «нет» с причиной, ответы автору, итоги."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import asks as ak
from cogs import choices, jobs
from cogs import assistant as asst
from core import config
from core.db import DB


def member(uid, name):
    m = MagicMock()
    m.id, m.display_name, m.bot, m.mention = uid, name, False, f"<@{uid}>"
    m.send = AsyncMock()
    return m


class Flow(unittest.TestCase):
    def setUp(self):
        db = self.db = DB(":memory:")
        for s in (ak.SCHEMA, choices.SCHEMA, jobs.SCHEMA):
            db.c.executescript(s)
        self.bot = MagicMock()
        self.bot.db = db
        self.people = {1: member(1, "Глава"), 2: member(2, "Дарья"), 3: member(3, "Ваня"), 4: member(4, "Коля")}
        self.guild = MagicMock()
        self.guild.id = 10
        self.guild.get_member.side_effect = self.people.get
        self.bot.get_guild.return_value = self.guild
        self.bot.family_members.return_value = list(self.people.values())
        self.bot.family.return_value = {"name": "Ульяновы"}
        self.bot.has.return_value = False
        db.q("INSERT INTO choice_posts(guild_id, channel_id, message_id, author_id, title, options, created_at) "
             "VALUES(10,5,6,1,'Куда идём',?,0)", json.dumps(["📰 Вести", "🪖 Армия"]))
        db.q("INSERT INTO choice_votes(post_id, guild_id, user_id, option, ts) VALUES(1,10,2,1,0),(1,10,3,1,0),"
             "(1,10,4,0,0)")
        db.q("INSERT INTO member_jobs(guild_id, user_id, job) VALUES(10, 4, '🚓 МВД')")
        self.cog = ak.Asks.__new__(ak.Asks)
        self.cog.bot = self.bot

    def test_groups(self):
        people, label = ak.group_members(self.bot, self.guild, "армия")
        self.assertEqual([m.id for m in people], [2, 3])
        self.assertIn("Армия", label)
        self.assertEqual([m.id for m in ak.group_members(self.bot, self.guild, "мвд")[0]], [4])
        self.assertEqual(len(ak.group_members(self.bot, self.guild, "вся семья")[0]), 4)
        self.assertEqual(ak.group_members(self.bot, self.guild, "пожарные")[0], [])

    def inter(self, uid):
        i = MagicMock()
        i.user = self.people[uid]
        i.response.edit_message = AsyncMock()
        i.response.send_message = AsyncMock()
        i.followup.send = AsyncMock()
        return i

    def test_send_answer_results(self):
        ak.asyncio.sleep, real = AsyncMock(), ak.asyncio.sleep
        try:
            people, label = ak.group_members(self.bot, self.guild, "армия")
            res = asyncio.run(self.cog.send(self.guild, self.people[1], "Готовы 1 декабря в 20:00?", people, label))
        finally:
            ak.asyncio.sleep = real
        self.assertIn("2 из 2", res)
        self.assertTrue(self.people[2].send.called and self.people[3].send.called)
        self.assertFalse(self.people[4].send.called)
        asyncio.run(self.cog.answer(self.inter(2), 1, "yes"))
        self.bot.embed.reset_mock()
        asyncio.run(self.cog.answer(self.inter(3), 1, "no", "работаю в это время"))
        desc = self.bot.embed.call_args.args[1]
        self.assertIn("работаю в это время", desc)
        self.assertIn("Готовы **1** · не могут **1** · ещё молчат **0**", desc)
        stranger = self.inter(4)
        asyncio.run(self.cog.answer(stranger, 1, "yes"))
        self.assertIn("не тебе", stranger.response.send_message.call_args.args[0])
        self.assertEqual(self.cog.summary(1), (1, 1, 0))

    def test_wiring(self):
        self.assertIn("cogs.asks", config.EXTENSIONS)
        self.assertIn("ask_yesno", asst.PERMS)
        self.assertIn("ask_yesno", asst.ACT_MGMT)


if __name__ == "__main__":
    unittest.main()
