# -*- coding: utf-8 -*-
"""Исправления аудита, участок d2: помощник, семья, заявки, сборы, войс. Без сети и Discord."""
import asyncio
import os
import types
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


class ClosedVoice(unittest.TestCase):
    """В-6: перенести и сказать — только туда, куда просящий мог бы войти сам."""

    def setUp(self):
        self.lead = False
        bot = self.bot = MagicMock(db=DB(":memory:"))
        bot.has.side_effect = lambda m, roles: self.lead or "recruiter" in roles
        bot.ch.return_value, bot.log = None, AsyncMock()
        self.music = MagicMock(dn=None, announce=AsyncMock(return_value=True))
        bot.get_cog.side_effect = lambda n: self.music if n == "Music" else None
        self.council, self.hall = self.room(10, "Совет семьи", False), self.room(11, "Балкон", True)
        self.me = self.person(1, "Рекрутёр", self.hall)
        self.boss = self.person(2, "Начальник", self.council)
        people = {m.id: m for m in (self.me, self.boss)}
        self.g = types.SimpleNamespace(id=GID, guild_id=GID, voice_channels=[self.council, self.hall],
                                       get_member=people.get, get_channel={10: self.council, 11: self.hall}.get)
        self.music.voice_targets.side_effect = lambda g, limit=5: [self.council, self.hall][:limit]
        bot.family_members.return_value = list(people.values())
        self.ctx = MagicMock(guild=self.g, author=self.me, mentions=[], voice=False)
        self.cog = Assistant(bot)

    @staticmethod
    def room(cid, name, opened):
        c = MagicMock(spec=discord.VoiceChannel, id=cid, members=[], mention=f"<#{cid}>")
        c.name = name
        c.permissions_for.side_effect = lambda m: discord.Permissions(view_channel=opened, connect=opened)
        return c

    @staticmethod
    def person(uid, name, ch):
        m = MagicMock(id=uid, display_name=name, bot=False, move_to=AsyncMock())
        m.name = name
        m.voice.channel = ch
        ch.members.append(m)
        return m

    def run_one(self, **a):
        return "\n".join(asyncio.run(self.cog.run(self.ctx, [a])))

    def test_move(self):
        self.assertTrue(self.run_one(type="move", users=[1], to=10).startswith("⛔"))
        self.me.move_to.assert_not_awaited()
        self.lead = True
        self.assertIn("Перенёс 1", self.run_one(type="move", users=[1], to=10))

    def test_say(self):
        for a in ({"user": 2}, {"to": 10}):
            self.assertTrue(self.run_one(type="say", text="привет", **a).startswith("❌"), a)
        self.music.announce.assert_not_awaited()
        self.run_one(type="say", text="привет", all=True)
        self.assertEqual(self.music.announce.await_args.args[1], [11])

    def test_context(self):
        text = self.cog.context(self.ctx)
        self.assertIn("Балкон", text)
        self.assertNotIn("Совет семьи", text)
        self.lead = True
        self.assertIn("Совет семьи", self.cog.context(self.ctx))


if __name__ == "__main__":
    unittest.main()
