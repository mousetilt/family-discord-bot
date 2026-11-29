"""Войс «Собрание»: заходит вся семья, говорит только совет; слово — /собрание слово, снимается на выходе."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import hub, server_setup
from cogs import voice_rooms as vr
from core import config
from core.db import DB


def spec():
    for cat in config.STRUCTURE:
        for t, k, name, extra in cat["channels"]:
            if k == "meeting":
                return cat, t, extra
    return None


class Setup(unittest.TestCase):
    def test_channel_rules(self):
        cat, t, extra = spec()
        self.assertEqual(t, "voice")
        self.assertEqual(extra["speak"], config.LEAD)
        self.assertEqual(extra["connect"], config.FAMILY_RANKS)
        self.assertIn("meeting", server_setup.AUTO_CHANNELS)
        self.assertIn("meeting", config.FRIEND_HIDDEN_VOICES)

    def test_overwrites_member_listens_council_speaks(self):
        cat, t, extra = spec()
        guild = MagicMock()
        R = {k: MagicMock(name=k) for k in config.ROLE_NAMES}
        ow = server_setup.build_overwrites(guild, R, cat["view"], cat["send"], kind="voice",
                                           connect=extra["connect"], speak=extra["speak"])
        self.assertTrue(ow[R["member"]].connect)
        self.assertFalse(ow[R["member"]].speak)
        self.assertFalse(ow[R["newbie"]].speak)
        for k in config.LEAD:
            self.assertTrue(ow[R[k]].speak)
        self.assertFalse(ow[guild.default_role].speak)

    def test_panel(self):
        self.assertIn("meeting", hub.LEAD_SECTIONS)
        for a in hub.LEAD_SECTIONS["meeting"][3]:
            self.assertTrue(hub.ACTIONS[a][2].startswith("собрание "))
        self.assertIn("собрание", hub.HIDDEN_FOR_MEMBERS)


class Floor(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.bot = MagicMock()
        self.bot.db = self.db
        self.ch = MagicMock(spec=discord.VoiceChannel)
        self.ch.id = 50
        self.ch.overwrites = {}
        self.ch.set_permissions = AsyncMock()
        self.bot.ch.side_effect = lambda g, k: self.ch if k == "meeting" else None
        self.guild = MagicMock()
        self.guild.id = 1
        self.guild.get_channel.return_value = self.ch
        self.cog = vr.VoiceRooms.__new__(vr.VoiceRooms)
        self.cog.bot = self.bot
        self.db.c.executescript(vr.SCHEMA)
        self.m = MagicMock()
        self.m.id, self.m.bot = 7, False
        self.m.voice.channel = self.ch
        self.guild.get_member.return_value = self.m
        self.ch.permissions_for.return_value = MagicMock(speak=False)

    def run_(self, coro):
        return asyncio.run(coro)

    def test_give_and_take(self):
        txt = self.run_(self.cog.give_floor(self.guild, self.m))
        self.assertIn("может говорить", txt)
        ow = self.ch.set_permissions.call_args.kwargs["overwrite"]
        self.assertTrue(ow.speak)
        self.assertTrue(self.db.one("SELECT 1 FROM voice_grants WHERE channel_id=50 AND user_id=7"))
        self.ch.overwrites = {self.m: ow}
        self.run_(self.cog.take_floor(self.guild, self.m))
        self.assertIsNone(self.ch.set_permissions.call_args.kwargs["overwrite"])
        self.assertFalse(self.db.one("SELECT 1 FROM voice_grants WHERE channel_id=50"))

    def test_not_in_meeting(self):
        self.m.voice.channel = MagicMock(id=99)
        self.assertIn("не на собрании", self.run_(self.cog.give_floor(self.guild, self.m)))
        self.ch.set_permissions.assert_not_called()

    def test_moved_into_meeting_gets_no_auto_voice(self):
        self.bot.is_family.return_value = True
        self.bot.feature.return_value = True
        self.assertFalse(self.run_(self.cog.grant(self.m, self.ch)))
        self.ch.set_permissions.assert_not_called()


if __name__ == "__main__":
    unittest.main()
