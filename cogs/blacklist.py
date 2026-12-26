# -*- coding: utf-8 -*-
"""Чёрный список семьи: по Discord, Static ID или нику. Проверяется при заявке и при входе на сервер.
• Закреплённая панель в канале «⛔・чёрный-список» (cogs/hub.CHANNEL_PANELS): Добавить · Убрать · Проверить · Список.
• Внести и убрать — только `enter` и `take_out`: ими пользуются команда, кнопки, речь и карточка человека. Запись на одного
  человека одна: внесли ещё раз — обновляются причина и срок. Discord у двух записей разный — это разные люди, даже если Static ID
  один: чужую запись не переписываем (same_person), а о такой же говорим (twins)."""
import datetime as dt
import logging
import re

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import boards, config
from core.botcore import RoleError, guarded, norm_nick, now, now_iso, parse_dt, role_why, staff_only
from core.family import keep
from core.parse import MSK

log = logging.getLogger("family-bot.blacklist")
BL_STAFF = config.LEAD + ["hr_head"]
REASON_MAX = 400
PAGE, PAGE_CHARS = 15, 3500  # записей и знаков на странице списка
NET = (discord.DiscordException, aiohttp.ClientError, OSError)


def bl_text(r, size=REASON_MAX):
    who = []
    if r["discord_id"]:
        who.append(f"<@{r['discord_id']}>")
    if r["nick"]:
        who.append(f"**{r['nick']}**")
    if r["static_id"]:
        who.append(f"ID `{r['static_id']}`")
    until = f"до {discord.utils.format_dt(parse_dt(r['until']), 'D')}" if r["until"] else "навсегда"
    why = str(r["reason"] or "без причины")
    return f"`№{r['id']}` {' · '.join(who) or '—'} — {why if len(why) <= size else why[:size - 1] + '…'} ({until})"


def pages(rows):
    """Записи по страницам: не больше PAGE строк и PAGE_CHARS знаков (предел эмбеда — 4096)."""
    out, size = [[]], 0
    for r in rows:
        n = len(bl_text(r)) + 1
        if out[-1] and (len(out[-1]) >= PAGE or size + n > PAGE_CHARS):
            out.append([])
            size = 0
        out[-1].append(r)
        size += n
    return out


class BookView(discord.ui.View):
    """Окно со списком (видит только нажавший). remove=True — под списком меню «кого убрать»: номер помнить не нужно."""

    def __init__(self, cog, guild, member, remove=False):
        super().__init__(timeout=600)
        self.cog, self.guild, self.member, self.remove, self.page = cog, guild, member, remove, 0
        self.build()

    def build(self, note=""):
        self.clear_items()
        rows = boards.listed(self.cog.bot.db, self.guild.id)
        book = pages(rows)
        self.page = min(max(self.page, 0), len(book) - 1)
        part = book[self.page]
        if self.remove and part:
            sel = discord.ui.Select(placeholder="Кого убрать из списка?", options=[
                discord.SelectOption(label=boards.black_who(self.guild, r)[:100], value=str(r["id"]),
                                     description=str(r["reason"] or "без причины")[:100]) for r in part])

            async def pick(inter):
                await self.take(inter, int(sel.values[0]))
            sel.callback = pick
            self.add_item(sel)
        if len(book) > 1:
            for label, step in (("◀", -1), ("▶", 1)):
                self.add_item(self.arrow(label, step, not 0 <= self.page + step < len(book)))
        text = "\n".join(bl_text(r) for r in part) or "Пусто. Пусть так и останется."
        tail = f"\n\nСтраница {self.page + 1} из {len(book)}" if len(book) > 1 else ""
        self.embed = self.cog.bot.embed(f"⛔ Чёрный список: {len(rows)}", (f"{note}\n\n" if note else "") + text + tail, 0x212121, self.guild)

    def arrow(self, label, step, off):
        async def turn(inter):
            self.page += step
            self.build()
            await inter.response.edit_message(embed=self.embed, view=self)
        b = discord.ui.Button(label=label, disabled=off)
        b.callback = turn
        return b

    async def take(self, inter, bl_id):
        await inter.response.defer()
        r = await self.cog.take_out(self.guild, inter.user, bl_id)
        self.build(f"✅ Убран: {boards.black_who(self.guild, r)}." if r else "Этой записи уже нет.")
        await inter.edit_original_response(embed=self.embed, view=self)

    async def interaction_check(self, inter):
        if inter.user.id == self.member.id and self.cog.bot.has(inter.user, BL_STAFF if self.remove else config.FAMILY_RANKS):
            return True
        await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        return False


class Blacklist(commands.Cog):
    group = app_commands.Group(name="чс", description="Чёрный список семьи", default_permissions=discord.Permissions(manage_nicknames=True))

    def __init__(self, bot):
        self.bot = bot
        self.expire_loop.start()

    def cog_unload(self):
        self.expire_loop.cancel()

    # ---------- данные ----------
    def summary(self, guild, limit=10):
        """Сводка для панели без картинки."""
        rows = boards.listed(self.bot.db, guild.id)
        if not rows:
            return "Список пуст. Пусть так и останется."
        temp = sum(bool(r["until"]) for r in rows)
        out = [f"В списке: **{len(rows)}** · навсегда **{len(rows) - temp}** · на срок **{temp}**"] + [bl_text(r, 120) for r in rows[:limit]]
        return "\n".join(out + ([f"…и ещё {len(rows) - limit}: кнопка «Список»"] if len(rows) > limit else []))

    def known(self, guild, member):
        """(Static ID, ник) человека из его последней заявки: в списке он может стоять только по ним."""
        a = self.bot.db.one("SELECT static_id, nick FROM applications WHERE guild_id=? AND user_id=? ORDER BY static_id IS NULL, id DESC "
                            "LIMIT 1", guild.id, member.id)
        return (a["static_id"], a["nick"]) if a else (None, None)

    def find(self, guild, member=None, query=None):
        """Запись о человеке или None. Участника сверяем по Discord, а ещё по Static ID и нику из его заявки; в запросе может быть
        Static ID, ID Discord, упоминание, ник или его часть."""
        bot, q = self.bot, str(query or "").strip()
        if member is not None:
            static, nick = self.known(guild, member)
            hit = bot.blacklist_find(guild, discord_id=member.id, static=static, nick=nick)
            if hit or not q:
                return hit
        num = re.fullmatch(r"<@!?(\d+)>|(\d+)", q)
        if num:
            n = num[1] or num[2]
            m = guild.get_member(int(n)) if len(n) >= 15 else None
            return bot.blacklist_find(guild, discord_id=n if len(n) >= 15 else None, static=num[2]) or (self.find(guild, m) if m else None)
        part = norm_nick(q)
        return (bot.blacklist_find(guild, nick=q) or next((r for r in boards.listed(bot.db, guild.id) if part and r["nick"]
                                                           and part in norm_nick(r["nick"])), None)) if q else None

    def same_person(self, guild, member, static, nick):
        """Действующая запись на этого же человека: по Discord, иначе по Static ID, иначе по нику (если Static не спорят).
        Discord есть у обоих и разный — это другой человек, что бы ни совпало: его запись не переписываем."""
        rows, uid = boards.listed(self.bot.db, guild.id), member.id if member is not None else None
        if uid and (own := next((r for r in rows if r["discord_id"] == uid), None)):
            return own
        free = [r for r in rows if not (uid and r["discord_id"])]
        return next((r for r in free if static and str(r["static_id"] or "").strip() == static), None) or \
            next((r for r in free if nick and r["nick"] and norm_nick(r["nick"]) == norm_nick(nick) and not (static and r["static_id"])), None)

    def traits(self, guild, member, static, nick):
        """(Static ID, ник), с которыми человек попадёт в список: названные, а чего нет — из его заявки."""
        was = self.known(guild, member) if member is not None else (None, None)
        return str(static or was[0] or "").strip() or None, " ".join(str(nick or was[1] or "").split())[:40] or None

    def entry(self, guild, member, static, nick):
        """Что окажется в списке после enter(): (запись, которую он обновит, или None — будет новая; Static ID; ник; что из них взято
        из заявки человека). Заявку он пишет сам, поэтому она только заполняет пустое: названное и уже записанное главнее."""
        told = str(static or "").strip() or None, " ".join(str(nick or "").split())[:40] or None
        app = self.traits(guild, member, static, nick)
        old = self.same_person(guild, member, *app)
        have = (str(old["static_id"] or "").strip() or None, old["nick"] or None) if old else (None, None)
        static, nick = (t or h or a for t, h, a in zip(told, have, app, strict=True))
        return old, static, nick, {k for k, t, h, v in zip(("static", "nick"), told, have, (static, nick), strict=True) if v and not t and not h}

    def twins(self, guild, member, static, nick):
        """Записи с таким же Static ID, но о другом человеке: enter() их не тронет, а руководству о них стоит знать."""
        own, static, *_ = self.entry(guild, member, static, nick)
        return [r for r in boards.listed(self.bot.db, guild.id)
                if static and str(r["static_id"] or "").strip() == static and not (own and own["id"] == r["id"])]

    def about(self, guild, r, safe=str):
        """Запись одной строкой для окна «Подтверди»: чья она, прежние причина и срок. safe — см. Assistant.describe."""
        m = guild.get_member(r["discord_id"]) if r["discord_id"] else None
        who = [f"{safe(m.display_name)} (@{safe(m.name)})" if m else f"Discord {r['discord_id']}"] if r["discord_id"] else []
        who += [safe(r["nick"])] if r["nick"] else []
        who += [f"Static ID {safe(r['static_id'])}"] if r["static_id"] else []
        until = f"до {parse_dt(r['until']).astimezone(MSK):%d.%m.%Y}" if r["until"] else "навсегда"
        return f"№{r['id']} {' · '.join(who) or '—'}, причина: {safe(r['reason'] or 'не указана')}, {until}"

    def changed(self, guild):
        """Список изменился — обновить панель канала."""
        hub = self.bot.get_cog("Hub")
        if hub:
            self.bot.spawn(hub.refresh_channel(guild, "blacklist_ch"), name="blacklist-panel")

    async def publish(self, guild, title, r, by, color):
        """Карточка в канал чёрного списка. → False, если Discord её не принял (нет канала — нечего и отправлять)."""
        c = self.bot.ch(guild, "blacklist_ch")
        if not c:
            return True
        try:
            await c.send(embed=self.bot.embed(title, f"{keep(self.bot.db, guild.id, bl_text(r))}\n\n{by}", color, guild))
            return True
        except NET as e:
            log.warning("ЧС на «%s»: карточка не ушла — %s", guild.name, str(e)[:150])
            return False

    async def enter(self, guild, by, reason, member=None, static=None, nick=None, days=0, expel=True):
        """Внести в ЧС (команда, кнопка, речь, карточка человека). Запись делаем первой: что бы ни случилось с Discord дальше,
        человек уже в списке. → (запись, [приписки к ответу])."""
        db, reason = self.bot.db, " ".join(str(reason or "").split())[:REASON_MAX] or "без причины"
        twins = self.twins(guild, member, static, nick)
        old, static, nick, _ = self.entry(guild, member, static, nick)
        until = (now() + dt.timedelta(days=int(days))).isoformat() if days else None
        uid, notes = member.id if member is not None else None, []
        if old:
            db.q("UPDATE blacklist SET discord_id=COALESCE(?, discord_id), static_id=?, nick=?, reason=?, until=?, added_by=? WHERE id=?",
                 uid, static, nick, reason, until, by.id, old["id"])
            notes.append("Человек уже был в списке, обновил причину и срок.")
        notes += [f"Такой же Static ID уже в списке: {bl_text(x, 120)}. " + (
            "Это запись другого человека, её не трогал." if x["discord_id"] else "Чья это запись, неизвестно, её не трогал.") for x in twins[:3]]
        bid = old["id"] if old else db.q("INSERT INTO blacklist(guild_id, discord_id, static_id, nick, reason, added_by, created_at, until) "
                                         "VALUES(?,?,?,?,?,?,?,?)", guild.id, uid, static, nick, reason, by.id, now_iso(), until).lastrowid
        r = db.one("SELECT * FROM blacklist WHERE id=?", bid)
        if member is not None and expel and self.bot.in_family(member):
            try:
                await self.bot.expel(member, by, f"Чёрный список: {reason}")
                notes.append("Исключён из семьи.")
            except (RoleError, *NET) as e:  # запись уже есть — карточка и журнал всё равно нужны
                notes.append(f"⚠️ Но из семьи не исключён: {role_why(e)}")
        title = "⛔ Обновлена запись чёрного списка" if old else "⛔ Внесён в чёрный список"
        if not await self.publish(guild, title, r, f"Внёс: {by.mention}", 0x212121):
            notes.append("⚠️ Карточка в канал чёрного списка не ушла: проверь там права бота.")
        await self.bot.log(guild, f"⛔ ЧС №{bid}: {bl_text(r)} — {by.mention}", "hrlog", 0x212121)
        self.changed(guild)
        return r, notes

    async def take_out(self, guild, by, bl_id):
        """Убрать из ЧС. → запись или None, если такой действующей нет."""
        r = self.bot.db.one("SELECT * FROM blacklist WHERE guild_id=? AND id=? AND active=1", guild.id, int(bl_id))
        if not r:
            return None
        # до 2026.12.24.2 повторное внесение делало вторую запись — снимаем все записи этого человека, иначе «убранный» останется в списке.
        # Static тот же, а Discord другой — это другой человек; записей по одному Static без Discord, под которым разные люди, — только её саму
        rows, who = self.bot.db.all("SELECT * FROM blacklist WHERE guild_id=? AND active=1 AND (id=? OR discord_id=? OR static_id=?)",
                                    guild.id, r["id"], r["discord_id"], r["static_id"] or None), r["discord_id"]
        alone, gone = len({x["discord_id"] for x in rows} - {None}) < 2, []
        for x in rows:
            if x["id"] == r["id"] or who and x["discord_id"] == who or alone and (not who or x["discord_id"] is None):
                self.bot.db.q("UPDATE blacklist SET active=0 WHERE id=?", x["id"])
                gone.append(x["id"])
        self.changed(guild)
        await self.publish(guild, "✅ Убран из чёрного списка", r, f"Убрал: {by.mention}", config.GREEN)
        await self.bot.log(guild, f"✅ Убран из ЧС №{', №'.join(map(str, sorted(gone)))}: {bl_text(r)} — {by.mention}", "hrlog", config.GREEN)
        return r

    # ---------- команды ----------
    @group.command(name="добавить", description="Внести в чёрный список (нужен хотя бы один признак: участник, ID или ник)")
    @app_commands.rename(reason="причина", member="участник", static="static_id", nick="ник", days="дней",
                         expel="исключить_из_семьи")
    @app_commands.describe(days="0 — навсегда", expel="Если человек в семье — снять все семейные роли")
    @staff_only(BL_STAFF)
    async def add(self, inter: discord.Interaction, reason: app_commands.Range[str, 1, REASON_MAX], member: discord.Member | None = None,
                  static: str | None = None, nick: str | None = None, days: app_commands.Range[int, 0, 3650] = 0, expel: bool = True):
        if not (member or static or nick):
            return await inter.response.send_message("Укажи участника, Static ID или ник.", ephemeral=True)
        if static and not static.strip().isdigit():
            return await inter.response.send_message("Static ID — только цифры.", ephemeral=True)
        if member and self.bot.in_family(member) and not self.bot.outranks(inter.user, member):
            return await inter.response.send_message("⛔ Нельзя внести в ЧС того, кто не ниже тебя по иерархии.",
                                                     ephemeral=True)
        await inter.response.defer(ephemeral=True)
        r, notes = await self.enter(inter.guild, inter.user, reason, member, static, nick, days, expel)
        await inter.followup.send("\n".join([f"✅ В чёрном списке, запись №{r['id']}.", *notes]), ephemeral=True)

    @group.command(name="убрать", description="Убрать из чёрного списка: выбери человека, номер помнить не нужно")
    @app_commands.rename(bl_id="номер")
    @app_commands.describe(bl_id="Номер записи. Пусто — покажу список, выберешь сам")
    @staff_only(BL_STAFF)
    async def remove(self, inter: discord.Interaction, bl_id: int | None = None):
        if bl_id is None:
            return await self.window(inter, True)
        await inter.response.defer(ephemeral=True)
        r = await self.take_out(inter.guild, inter.user, bl_id)
        await inter.followup.send(f"✅ Убран: {boards.black_who(inter.guild, r)}." if r else "Нет такой действующей записи.", ephemeral=True)

    @group.command(name="проверить", description="Проверить человека по нику, Static ID или Discord")
    @app_commands.rename(query="ник_или_id", member="участник")
    @staff_only(config.FAMILY_RANKS)
    async def check(self, inter: discord.Interaction, query: str | None = None, member: discord.Member | None = None):
        if not (query or member):
            return await inter.response.send_message("Укажи ник/Static ID или участника.", ephemeral=True)
        hit = self.find(inter.guild, member, query)
        if hit:
            await inter.response.send_message(embed=self.bot.embed("⛔ Найден в чёрном списке", keep(self.bot.db, inter.guild.id, bl_text(hit)), 0x212121,
                                                                    inter.guild),
                                              ephemeral=True)
        else:
            await inter.response.send_message("✅ В чёрном списке не найден.", ephemeral=True)

    @group.command(name="список", description="Весь чёрный список")
    @staff_only(config.FAMILY_RANKS)
    async def list_cmd(self, inter: discord.Interaction):
        await self.window(inter)

    async def window(self, inter, remove=False):
        v = BookView(self, inter.guild, inter.user, remove)
        await inter.response.send_message(embed=v.embed, view=v if v.children else discord.utils.MISSING, ephemeral=True)

    # ---------- события ----------
    @commands.Cog.listener()
    async def on_member_join(self, member):
        r = self.find(member.guild, member)
        if r:
            hr = self.bot.role(member.guild, "hr_head")
            c = self.bot.ch(member.guild, "hrlog")
            if c:
                await c.send(content=hr.mention if hr else None,
                             embed=self.bot.embed("⛔ На сервер зашёл человек из ЧС", keep(self.bot.db, member.guild.id, bl_text(r)), 0x212121, member.guild),
                             allowed_mentions=discord.AllowedMentions(roles=True))

    @tasks.loop(hours=6)
    @guarded
    async def expire_loop(self):
        """Срок записи вышел — она больше не действует, панель обновляем."""
        t = now_iso()
        gone = self.bot.db.all("SELECT DISTINCT guild_id FROM blacklist WHERE active=1 AND until IS NOT NULL AND until<?", t)
        self.bot.db.q("UPDATE blacklist SET active=0 WHERE active=1 AND until IS NOT NULL AND until<?", t)
        for g in filter(None, (self.bot.get_guild(r["guild_id"]) for r in gone)):
            self.changed(g)

    @expire_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Blacklist(bot))
