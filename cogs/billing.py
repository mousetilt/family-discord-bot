# -*- coding: utf-8 -*-
"""Подписки семей — фоновая часть: напоминание за 3 дня до конца, откат на бесплатный после конца
(у оплаченных — после льготных дней). Сами тарифы, промокоды и оплаты — core/billing.py, управление — сайт
(/admin/billing у владельца бота, вкладка «💎 Тариф» у семьи)."""
import logging
import time

import discord
from discord.ext import commands, tasks

from core import billing, payments
from core.botcore import guarded, safe_dm

log = logging.getLogger("billing")


class Billing(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.refused = {}  # способ оплаты → сколько раз подряд сервис не принял ключ
        billing.ensure(bot.db)
        payments.ensure(bot.db)
        self.loop.start()
        self.pay_loop.start()

    def cog_unload(self):
        self.loop.cancel()
        self.pay_loop.cancel()

    def is_home(self, g):
        """Главный сервер — всегда «Про», подписка там бывает только от проверки оплаты."""
        return bool(self.bot.home_id) and g.id == self.bot.home_id

    async def tell_owners(self, text):
        web = self.bot.get_cog("Web")
        for uid in (web.owner_ids() if web else ()):
            u = self.bot.get_user(uid)
            if u:
                await safe_dm(u, text[:1900])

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
            if not g or self.is_home(g) or db.gget(g.id, "bill:warned") == str(r["until"]):
                continue
            db.gset(g.id, "bill:warned", r["until"])
            then = f"снова {billing.tier_name(r['base'])} (он у вас навсегда)" if r["base"] else "бесплатный тариф"
            grace = (f" Если не продлить, ещё {billing.GRACE_DAYS} дн. всё будет работать, потом — {then}."
                     if r["source"] == "pay" else f" Потом — {then}." if r["base"] else "")
            await self.tell(g, f"🎩 Тариф {billing.tier_name(r['tier'])} закончится "
                               f"{billing.fmt_until(r['until'])}.{grace}")
        # снимаем все сразу, без ожиданий: пока пишем одной семье, другая может продлить — её подписку не трогаем
        gone = [(r, billing.expire(db, r["guild_id"])) for r in billing.ended(db)]
        for r, _ in gone:
            self.bot._ai_cache.pop(r["guild_id"], None)
            log.info("Подписка %s кончилась: %s", r["guild_id"], r["tier"])
        for r, back in gone:
            g = self.bot.get_guild(r["guild_id"])
            if not g or self.is_home(g):
                continue
            cur = billing.row(db, g.id)
            if (cur["until"] or cur["tier"] != back) if cur else back:
                continue  # пока писали другим, семья оплатила заново — «закончился» уже неправда
            if back:
                await self.tell(g, f"🎩 Тариф {billing.tier_name(r['tier'])} закончился — снова действует ваш "
                                   f"{billing.tier_name(back)}, он навсегда.")
            else:
                await self.tell(g, f"🎩 Тариф {billing.tier_name(r['tier'])} закончился — семья на бесплатном. "
                                   "Все данные и настройки на месте; ИИ работает на ваших ключах (/ии ключ), "
                                   "если они есть.")

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    # ---------- онлайн-оплата: проверяем открытые заказы у сервиса сами ----------
    @tasks.loop(minutes=1)
    @guarded
    async def pay_loop(self):
        db, bad = self.bot.db, {}
        for o, res in await payments.check_all(db, payments.open_orders(db)):
            if isinstance(res, Exception):  # сеть: проверим в следующую минуту
                bad[o["provider"]] = res if isinstance(res, payments.KeyRefused) else bad.get(o["provider"])
                log.info("Проверка заказа %s: %s", o["id"], res)
                continue
            self.refused.pop(o["provider"], None)
            try:
                until = payments.settle(db, o, res, self.bot.home_id)
            except Exception:  # noqa: BLE001 — база: заказ остался открытым, в следующую минуту повторим
                log.exception("Заказ %s оплачен, но не зачислен — повторю", o["id"])
                continue
            if until is not None:
                await self.paid(payments.order(db, o["id"]), until)
        for name, e in bad.items():
            if e is not None:
                await self.key_refused(name, e)
        await self.tell_mismatch()

    async def key_refused(self, name, e):
        """Сервис оплаты не принимает ключ: третий раз подряд — ЛС владельцу бота, дальше не чаще раза в сутки."""
        db = self.bot.db
        self.refused[name] = self.refused.get(name, 0) + 1
        if self.refused[name] < 3 or time.time() - float(db.get(f"bill:{name}:told") or 0) < billing.DAY:
            return
        db.set(f"bill:{name}:told", int(time.time()))
        db.set(f"bill:{name}:err", str(e)[:200])
        log.warning("Оплата %s: ключ не принимают — %s", name, e)
        await self.tell_owners(f"⚠️ Оплата через {payments.PROVIDERS[name].title}: сервис не принимает ключ, оплаты семей "
                               "не проверяются. Введи ключ заново: сайт → «Бот» → «Подписки» → «Способы оплаты».")

    async def tell_mismatch(self):
        """Оплата пришла, а тариф не выдан (не та сумма или уже отмечена вручную): владельцу бота — один раз на заказ."""
        db = self.bot.db
        for o in db.all("SELECT * FROM pay_orders WHERE status IN ('mismatch','byhand') AND told IS NULL"):
            db.q("UPDATE pay_orders SET told=1 WHERE id=?", o["id"])
            g = self.bot.get_guild(o["guild_id"])
            if o["status"] == "byhand":
                log.warning("Заказ %s оплачен, но у семьи уже есть оплата вручную — не зачислил", o["id"])
                await self.tell_owners(
                    f"⚠️ Заказ №{o['id']} («{g.name if g else o['guild_id']}», {billing.tier_name(o['tier'])}, "
                    f"{billing.fmt_money(o['amount'], o['currency'])}) оплачен, но после его выставления ты уже отметил оплату "
                    "этого тарифа вручную. Второй раз НЕ выдал. Если это другие деньги — сайт → «Бот» → «Подписки» → "
                    "«Заказы» → «Зачесть».")
                continue
            got = billing.fmt_money(o["got"], o["got_cur"] or o["currency"]) if o["got"] is not None else "другая сумма"
            log.warning("Заказ %s: не та сумма (%s вместо %s %s)", o["id"], got, o["amount"], o["currency"])
            await self.tell_owners(
                f"⚠️ Заказ №{o['id']} («{g.name if g else o['guild_id']}», {billing.tier_name(o['tier'])}): пришло {got}, а "
                f"нужно {billing.fmt_money(o['amount'], o['currency'])}. Тариф НЕ выдан. Зачесть вручную — сайт → «Бот» → "
                "«Подписки» → «Заказы».")

    @pay_loop.before_loop
    async def _before_pay(self):
        await self.bot.wait_until_ready()

    async def paid(self, o, until):
        """Оплата зачислена: семье — спасибо, владельцу бота — в ЛС."""
        g = self.bot.get_guild(o["guild_id"])
        what = billing.state_text(self.bot.db, o["guild_id"])
        log.info("Оплата заказа %s: %s %s", o["id"], o["guild_id"], what)
        if g:
            ch = self.bot.ch(g, "botcmd")
            if ch:
                try:
                    await ch.send(f"💎 Оплата получена — {what}. Спасибо, что вы с нами! 🎩")
                except discord.HTTPException:
                    pass
        await self.tell_owners(f"💰 {'ТЕСТОВАЯ оплата' if o['test'] else 'Оплата'}: «{g.name if g else o['guild_id']}» — "
                               f"{billing.fmt_money(o['amount'], o['currency'])} через {o['provider']}, {what}")


async def setup(bot):
    await bot.add_cog(Billing(bot))
