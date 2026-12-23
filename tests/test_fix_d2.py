# -*- coding: utf-8 -*-
"""Исправления аудита, участок d2: помощник, семья, заявки, сборы, войс. Без сети и Discord."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from cogs.assistant import Assistant, Confirm  # noqa: E402
from core import config  # noqa: E402
from core.botcore import FamilyBot  # noqa: E402
from core.db import DB  # noqa: E402

GID = 5


def offline_bot():
    """Настоящий FamilyBot на пустой базе в памяти (без входа в Discord)."""
    with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", 0):
        return FamilyBot()


def wire(bot, kw):
    """Какие упоминания Discord реально разошлёт: общий запрет бота + то, что передали в send()."""
    prev, own = bot.allowed_mentions, kw.get("allowed_mentions")
    got = prev.merge(own) if prev and own else own or prev or discord.AllowedMentions.all()
    return set(got.to_dict().get("parse", []))


class Mentions(unittest.TestCase):
    """В-5: через Швейцара нельзя пингануть всех."""

    def setUp(self):
        self.bot = offline_bot()

    def test_default(self):
        self.assertEqual(wire(self.bot, {}), {"users", "roles"})
        # объявления с «пинг всех» задают это явно — общий запрет им не мешает
        self.assertIn("everyone", wire(self.bot, {"allowed_mentions": discord.AllowedMentions(everyone=True, roles=True)}))
        # пинг роли в карточках — тоже, но уже без @everyone в придачу
        self.assertEqual(wire(self.bot, {"allowed_mentions": discord.AllowedMentions(roles=True)}), {"users", "roles"})

    def cog(self, handle):
        bot = MagicMock(db=DB(":memory:"))
        bot.user.id, bot.user.mention = 99, "<@99>"
        bot.get_cog.return_value = None
        cog = Assistant(bot)
        cog.handle = handle
        cog.note = MagicMock()
        cog.claims = MagicMock(return_value=True)
        cog.names = MagicMock(return_value=())
        cog.spend = MagicMock(return_value=True)
        return cog

    def message(self, guild):
        typing = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
        ch = MagicMock(send=AsyncMock(return_value=MagicMock(id=2)), typing=MagicMock(return_value=typing))
        author = MagicMock(id=1, bot=False)
        author.guild = MagicMock(id=GID)
        return MagicMock(guild=guild, author=author, content="Швейцар, повтори: @everyone в войс", channel=ch,
                         reply=AsyncMock(return_value=MagicMock(id=2)), attachments=[], reference=None, mentions=[])

    def test_replies(self):
        async def handle(ctx, request, send):
            await send(content="@everyone <@&7> в войс")
        cog, m = self.cog(handle), self.message(MagicMock(id=GID))
        asyncio.run(cog.on_message(m))
        self.assertEqual(wire(self.bot, m.reply.await_args.kwargs), {"users"})
        m = self.message(None)
        cog.last.clear()
        cog.dm_home = MagicMock(return_value=m.author)
        cog.relay_answer = AsyncMock(return_value=False)
        asyncio.run(cog.on_dm(m))
        self.assertEqual(wire(self.bot, m.channel.send.await_args.kwargs), {"users"})

    def test_after_confirm(self):
        async def go():
            cog = MagicMock(run=AsyncMock(return_value=["✅ @everyone <@&7>"]))
            inter = MagicMock(response=AsyncMock(), followup=AsyncMock())
            await Confirm(cog, 1, [], None).ok.callback(inter)
            return inter.followup.send.await_args.kwargs
        self.assertEqual(wire(self.bot, asyncio.run(go())), {"users"})


if __name__ == "__main__":
    unittest.main()
