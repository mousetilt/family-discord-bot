# -*- coding: utf-8 -*-
"""Живые панели: раз в полчаса обновляет картинки всех панелей, а после событий семьи — сразу нужные (core/livepanel)."""
import asyncio

from discord.ext import commands, tasks

from core import appemoji, livepanel
from core.botcore import guarded

STAFF_PANELS = ("ch_review", "ch_warns", "hub_lead", "hub_member", "apply")  # что меняют приёмы, ранги и выговоры


class LivePanels(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    @tasks.loop(minutes=30)
    @guarded
    async def loop(self):
        appemoji.want_all(self.bot)  # сменили оформление или цвет семьи — значки на кнопках тоже; заодно уборка ненужных
        for g in list(self.bot.home_guilds):
            if livepanel.on(self.bot, g):
                await livepanel.refresh_all(self.bot, g)

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(150)  # сначала сборка перевыложит панели новых версий

    @commands.Cog.listener()
    async def on_family_event(self, guild, kind, data):
        livepanel.touch(self.bot, guild, *STAFF_PANELS, delay=20)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if before.channel != after.channel and not member.bot and self.bot.is_family(member.guild):
            livepanel.touch(self.bot, member.guild, "hub_member", "hub_lead", delay=90)


async def setup(bot):
    await bot.add_cog(LivePanels(bot))
