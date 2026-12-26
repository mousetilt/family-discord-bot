"""ЛС «от руководства» через Швейцара: ответ получателя пересылается отправителю, а не идёт боту как команда."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import assistant as asst
from core.db import DB


class Relay(unittest.TestCase):
    def setUp(self):
        self.bot = MagicMock()
        self.bot.db = DB(":memory:")
        self.bot.db.c.executescript(asst.RELAY_SCHEMA)
        self.sender = MagicMock()
        self.sender.display_name = "Юлиан"
        self.sender.send = AsyncMock()
        g = MagicMock(id=1)
        g.get_member.side_effect = lambda uid: self.sender if uid == 1 else None
        self.bot.get_guild.return_value = g
        self.cog = asst.Assistant.__new__(asst.Assistant)
        self.cog.bot = self.bot
        self.cog.relay_add(500, 10, 2, 1, "Куда пойдёшь работать? Вести, армия?")

    def dm(self, text, ref=None):
        m = MagicMock()
        m.author.id, m.author.display_name, m.content = 2, "Дарья", text
        m.reference = MagicMock(message_id=ref) if ref else None
        m.channel.send = AsyncMock()
        return m

    def test_answer_forwarded_once(self):
        m = self.dm("армия")
        self.assertTrue(asyncio.run(self.cog.relay_answer(m, "армия")))
        desc = self.bot.embed.call_args.args[1]
        self.assertIn("армия", desc)
        self.assertIn("Куда пойдёшь", desc)
        self.assertTrue(self.sender.send.called)
        self.assertIn("Передал", m.channel.send.call_args.args[0])
        m2 = self.dm("а ещё вопрос")
        self.assertFalse(asyncio.run(self.cog.relay_answer(m2, "а ещё вопрос")))  # дальше — разговор с ботом

    def test_call_to_bot_not_forwarded(self):
        m = self.dm("Швейцар, какая погода")
        self.assertFalse(asyncio.run(self.cog.relay_answer(m, "Швейцар, какая погода")))
        self.assertTrue(asyncio.run(self.cog.relay_answer(self.dm("армия"), "армия")))  # ответ всё ещё ждём

    def test_reply_to_old_message_and_expiry(self):
        self.bot.db.q("UPDATE dm_relay SET ts=?", int(time.time()) - asst.RELAY_SEC - 10)
        self.assertFalse(asyncio.run(self.cog.relay_answer(self.dm("армия"), "армия")))  # сутки прошли
        self.assertTrue(asyncio.run(self.cog.relay_answer(self.dm("армия", ref=500), "армия")))  # но reply — да


if __name__ == "__main__":
    unittest.main()
