# -*- coding: utf-8 -*-
"""Окно «Все выговоры»: список всех, у кого они есть → выбрал человека → его выговоры → снял нужные. Без номеров."""
import discord

from core import config, livepanel

VIEW = config.LEAD + ["hr_head"]  # смотрят
REMOVE = config.LEAD              # снимают
PAGE = 25                         # столько пунктов помещается в меню Discord


def holders(db, gid):
    """[(user_id, активных, дата последнего)] — сначала те, у кого больше."""
    return [(r["user_id"], r["n"], (r["last"] or "")[:10]) for r in db.all(
        "SELECT user_id, COUNT(*) n, MAX(created_at) last FROM warns WHERE guild_id=? AND active=1 "
        "GROUP BY user_id ORDER BY n DESC, last DESC", gid)]


def day(s):
    s = str(s or "")[:10]
    return ".".join(reversed(s.split("-"))) if s else "—"


def lift(db, gid, wid):
    """Отметить выговор снятым руководством (сгоревший сам — другое дело: он был за что). → True, если действовал и снят сейчас."""
    return db.q("UPDATE warns SET active=0, closed='removed' WHERE guild_id=? AND id=? AND active=1", gid, int(wid)).rowcount == 1


async def remove(bot, guild, ids, by):
    """Снять выговоры по id (только этой семьи и только активные). → сколько снято."""
    n = 0
    for i in ids:
        r = bot.db.one("SELECT * FROM warns WHERE guild_id=? AND id=? AND active=1", guild.id, int(i))
        if not r or not bot.can_unwarn(by, r["user_id"])[0] or not lift(bot.db, guild.id, r["id"]):
            continue
        n += 1
        await bot.log(guild, f"⚪ Снят выговор №{r['id']} с <@{r['user_id']}> ({by.mention}) · {r['reason']}", "warns")
    if n:
        livepanel.touch(bot, guild, "ch_warns")
    return n


class WarnsView(discord.ui.View):
    def __init__(self, bot, guild, member, uid=None):
        super().__init__(timeout=600)
        self.bot, self.guild, self.member, self.uid, self.page, self.note = bot, guild, member, uid, 0, ""
        self.build()

    def name(self, uid):
        m = self.guild.get_member(uid)
        return m.display_name if m else f"ушёл с сервера ({uid})"

    def build(self):
        self.clear_items()
        self.embed = self.person() if self.uid else self.everyone()

    def add(self, item, fn):
        item.callback = fn
        self.add_item(item)
        return item

    def everyone(self):
        rows = holders(self.bot.db, self.guild.id)
        lim = self.bot.num(self.guild, "warn_limit")
        pages = max(1, -(-len(rows) // PAGE))
        self.page = min(max(self.page, 0), pages - 1)
        part = rows[self.page * PAGE:(self.page + 1) * PAGE]
        lines = [f"{'🔴' if n >= lim else '🟡'} <@{u}> — **{n}** из {lim} · последний {day(d)}" for u, n, d in part]
        if part:
            sel = discord.ui.Select(placeholder="Выбери человека — покажу его выговоры", options=[
                discord.SelectOption(label=self.name(u)[:100], value=str(u), description=f"Активных: {n} из {lim}")
                for u, n, _ in part])

            async def pick(inter):
                self.uid = int(sel.values[0])
                await self.redraw(inter)
            self.add(sel, pick)
        if pages > 1:
            for label, step in (("◀", -1), ("▶", 1)):
                async def turn(inter, step=step):
                    self.page += step
                    await self.redraw(inter)
                b = discord.ui.Button(label=label, disabled=not 0 <= self.page + step < pages)
                self.add(b, turn)
        return self.bot.embed(f"⚖️ Выговоры: {len(rows)} чел." if rows else "⚖️ Выговоры",
                              (self.note + "\n\n" if self.note else "") + ("\n".join(lines) or "Активных нет ни у кого ✨") +
                              (f"\n\nСтраница {self.page + 1} из {pages}" if pages > 1 else ""),
                              config.COLOR, self.guild)

    def person(self):
        rows = self.bot.db.all("SELECT * FROM warns WHERE guild_id=? AND user_id=? ORDER BY active DESC, id DESC LIMIT 15",
                               self.guild.id, self.uid)
        active = self.bot.db.all("SELECT * FROM warns WHERE guild_id=? AND user_id=? AND active=1 ORDER BY id DESC LIMIT 25",
                                 self.guild.id, self.uid)
        lines = [f"{'🔴' if r['active'] else '⚪ снят:'} {day(r['created_at'])} · {str(r['reason'] or '—')[:200]}"
                 f" · выдал <@{r['moderator_id']}>" for r in rows]
        if active and self.bot.has(self.member, REMOVE) and self.bot.can_unwarn(self.member, self.uid)[0]:
            sel = discord.ui.Select(placeholder="Какие снять? Можно несколько", min_values=1, max_values=len(active), options=[
                discord.SelectOption(label=(str(r["reason"] or "без причины"))[:100], value=str(r["id"]), emoji="⚪",
                                     description=f"{day(r['created_at'])} · выдал {self.name(r['moderator_id'])}"[:100])
                for r in active])

            async def pick(inter):
                await self.take_off(inter, sel.values)
            self.add(sel, pick)
            if len(active) > 1:
                async def every(inter):
                    await self.take_off(inter, [r["id"] for r in active])
                self.add(discord.ui.Button(label=f"Снять все ({len(active)})", style=discord.ButtonStyle.danger), every)

        async def back(inter):
            self.uid = None
            await self.redraw(inter)
        self.add(discord.ui.Button(label="К списку", emoji="⬅️"), back)
        return self.bot.embed(f"⚖️ Выговоры — {self.name(self.uid)}"[:250], (self.note + "\n\n" if self.note else "") +
                              ("\n".join(lines)[:3800] or "Чисто ✨"), config.COLOR, self.guild)

    async def take_off(self, inter, ids):
        if not self.bot.has(inter.user, REMOVE):
            return await inter.response.send_message("⛔ Снимает выговоры только руководство.", ephemeral=True)
        ok, why = self.bot.can_unwarn(inter.user, self.uid)
        if not ok:
            return await inter.response.send_message(f"⛔ {why}", ephemeral=True)
        await inter.response.defer()  # журнал в Discord может отвечать дольше 3 секунд
        n = await remove(self.bot, self.guild, ids, inter.user)
        self.note = f"✅ Снято: {n}."
        self.build()
        self.note = ""
        await inter.edit_original_response(embed=self.embed, view=self)

    async def redraw(self, inter):
        self.build()
        await inter.response.edit_message(embed=self.embed, view=self)

    async def interaction_check(self, inter):
        if inter.user.id == self.member.id and self.bot.has(inter.user, VIEW):
            return True
        await inter.response.send_message("⛔ Это окно руководства.", ephemeral=True)
        return False
