import unittest
from unittest.mock import AsyncMock, MagicMock

import discord

from cogs import voice_rooms as vr
from core import config


class StreamRoom(unittest.IsolatedAsyncioTestCase):
    async def test_private_room_locks_roles_but_not_owner(self):
        fam = MagicMock(spec=discord.Role)
        everyone = MagicMock(spec=discord.Role)
        me = MagicMock(spec=discord.Member)
        guild = MagicMock()
        guild.default_role, guild.me, guild.bitrate_limit = everyone, me, 96000
        cat = MagicMock()
        cat.overwrites = {everyone: discord.PermissionOverwrite(view_channel=False),
                          fam: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)}
        ch = MagicMock(id=1)
        ch.send = AsyncMock()
        guild.create_voice_channel = AsyncMock(return_value=ch)
        owner = MagicMock(spec=discord.Member)
        owner.guild, owner.display_name, owner.mention = guild, "Стример", "@s"
        owner.move_to = AsyncMock()
        bot = MagicMock()
        bot.ch.return_value = cat
        cog = object.__new__(vr.VoiceRooms)
        cog.bot = bot
        await cog.create_room(owner, private=True)
        name = guild.create_voice_channel.call_args[0][0]
        ow = guild.create_voice_channel.call_args[1]["overwrites"]
        self.assertTrue(name.startswith("🔴 Стрим"))
        self.assertIs(ow[fam].connect, False)  # семья сама не зайдёт
        self.assertIs(ow[fam].speak, True)     # а перенесённый руководством — говорит
        self.assertIs(ow[everyone].connect, False)
        self.assertIs(ow[owner].connect, True)
        self.assertIs(ow[owner].stream, True)
        self.assertIs(ow[me].connect, True)
        self.assertIs(cat.overwrites[fam].connect, True)  # права категории не испорчены

    def test_channel_configured(self):
        keys = [k for c in config.STRUCTURE for _, k, *_ in c["channels"]]
        self.assertIn("stream_creator", keys)
        from cogs.server_setup import AUTO_CHANNELS
        self.assertIn("stream_creator", AUTO_CHANNELS)
