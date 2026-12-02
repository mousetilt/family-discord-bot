# -*- coding: utf-8 -*-
"""Подписки семей — фоновая часть: напоминание за 3 дня до конца, откат на бесплатный после конца
(у оплаченных — после льготных дней). Сами тарифы, промокоды и оплаты — core/billing.py, управление — сайт
(/admin/billing у владельца бота, вкладка «💎 Тариф» у семьи)."""
import logging

import discord
from discord.ext import commands, tasks

from core import billing
from core.botcore import guarded, safe_dm

log = logging.getLogger("billing")


class Billing(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        billing.ensure(bot.db)
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    def site(self, gid):
        web = self.bot.get_cog("Web")
        return f"{web.base_url()}/g/{gid}?tab=plan" if web else None

    async def tell(self, g, text):
        """Владельцу сервера в ЛС + в бот-команды семьи."""
        url = self.site(g.id)
        if url:
            text += f"\n💎 Тариф и продление: {url}"
        owner = g.owner
        if owner is None:
            try:
                owner = await g.fetch_member(g.owner_id)
            except discord.HTTPException:
                owner = None
        if owner:
            await safe_dm(owner, text)
        ch = self.bot.ch(g, "botcmd")
        if ch:
            try:
                await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    @tasks.loop(hours=1)
    @guarded
    async def loop(self):
        db = self.bot.db
        for r in billing.expiring(db):
            g = self.bot.get_guild(r["guild_id"])
            if not g or db.gget(g.id, "bill:warned") == str(r["until"]):
                continue
            db.gset(g.id, "bill:warned", r["until"])
            grace = (f" Если не продлить, ещё {billing.GRACE_DAYS} дн. всё будет работать, потом — бесплатный тариф."
                     if r["source"] == "pay" else "")
            await self.tell(g, f"🎩 Тариф {billing.tier_name(r['tier'])} закончится "
                               f"{billing.fmt_until(r['until'])}.{grace}")
        for r in billing.ended(db):
            billing.revoke(db, r["guild_id"], note="срок кончился")
            self.bot._ai_cache.pop(r["guild_id"], None)
            g = self.bot.get_guild(r["guild_id"])
            log.info("Подписка %s кончилась: %s", r["guild_id"], r["tier"])
            if g:
                await self.tell(g, f"🎩 Тариф {billing.tier_name(r['tier'])} закончился — семья на бесплатном. "
                                   "Все данные и настройки на месте; ИИ работает на ваших ключах (/ии ключ), "
                                   "если они есть.")

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Billing(bot))
