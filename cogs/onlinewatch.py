# -*- coding: utf-8 -*-
"""Слежка за онлайном выбранных людей — только для владельца бота (владелец главного сервера + dev:user).

`/бот онлайн` → личная панель (видит только он): добавить людей, отчёт по человеку (сколько в сети по дням, когда
обычно заходит, с чего, во что играет, войс и сообщения из статистики), ЛС «зашёл в сеть», убрать. Данные —
core/presence.py; пишется только смена статуса тех, за кем следят. Нужен Presence Intent (как для анонсов стримов)."""
import logging
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import presence as pr, stats
from core.botcore import guarded, safe_dm

log = logging.getLogger("family-bot.onlinewatch")
ALIVE = "presence:alive"     # отметка «бот работает» — чтобы знать, сколько он лежал
DOWN_GAP = 600               # дольше — время простоя пишем как «неизвестно»
PING_GAP = 600               # ЛС «зашёл в сеть» — не чаще раза в 10 мин на человека
MAX_TARGETS = 25
PERIODS = (1, 7, 30)


class OnlineWatch(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        pr.ensure(bot.db)
        self.ids = pr.watched(bot.db)
        self.pinged = {}
        self.ready_once = False
        self.beat.start()

    def cog_unload(self):
        self.beat.cancel()

    # ---------- доступ ----------
    def owner_ids(self):
        home = self.bot.get_guild(self.bot.home_id) if self.bot.home_id else None
        ids = {home.owner_id} if home else set()
        dev = self.bot.db.get("dev:user")
        if dev and str(dev).isdigit():
            ids.add(int(dev))
        return ids

    def allowed(self, user):
        return user.id in self.owner_ids()

    # ---------- кто где ----------
    def member(self, uid):
        """Участник с самым свежим статусом (статус у Discord общий — берём первый найденный)."""
        found = None
        for g in self.bot.guilds:
            m = g.get_member(uid)
            if m:
                if str(m.status) != "offline":
                    return m
                found = found or m
        return found

    def name(self, uid):
        m = self.member(uid)
        return m.display_name if m else f"id {uid}"

    def state(self, uid):
        m = self.member(uid)
        return pr.state_of(m) if m else ("offline", "", "")

    def refresh_ids(self):
        self.ids = pr.watched(self.bot.db)

    def track_now(self, uid):
        m = self.member(uid)
        if m and self.bot.presences_on:
            pr.log(self.bot.db, uid, *pr.state_of(m))

    # ---------- запись ----------
    @tasks.loop(minutes=5)
    @guarded
    async def beat(self):
        now = int(time.time())
        self.bot.db.set(ALIVE, now)
        if now // 300 % 288 == 0:  # раз в сутки
            pr.prune(self.bot.db)

    @beat.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self):
        now = int(time.time())
        try:
            alive = int(self.bot.db.get(ALIVE) or 0)
        except (TypeError, ValueError):
            alive = 0
        self.refresh_ids()
        if not self.ready_once and alive and now - alive > DOWN_GAP:
            pr.mark_down(self.bot.db, alive, self.ids)
        self.ready_once = True
        self.bot.db.set(ALIVE, now)
        for uid in self.ids:
            self.track_now(uid)

    @commands.Cog.listener()
    async def on_presence_update(self, before, after):
        if after.id not in self.ids:
            return
        prev = pr.last(self.bot.db, after.id)
        st = pr.state_of(after)
        if not pr.log(self.bot.db, after.id, *st):
            return
        if prev and pr.came_online(prev["status"], st[0]):
            await self.ping(after, st)

    async def ping(self, member, st):
        now = time.time()
        for wid in pr.notify_whom(self.bot.db, member.id):
            if now - self.pinged.get((wid, member.id), 0) < PING_GAP:
                continue
            self.pinged[(wid, member.id)] = now
            user = self.bot.get_user(wid)
            if not user:
                continue
            extra = [pr.DEVICE.get(st[1], st[1])] if st[1] else []
            if st[2]:
                extra.append(f"🎮 {st[2]}")
            tail = f" ({', '.join(extra)})" if extra else ""
            await safe_dm(user, f"🟢 **{member.display_name}** зашёл в сеть{tail}.\n-# Слежка за онлайном · "
                                f"выключить — `/бот онлайн`")

    # ---------- отчёт ----------
    def activity(self, uid, frm, to):
        """Войс и сообщения по статистике семей, где он есть."""
        voice = msgs = 0
        for g in self.bot.home_guilds:
            if not g.get_member(uid):
                continue
            try:
                t = stats.totals(self.bot.db, g.id, frm, to).get(uid)
            except Exception:  # noqa: BLE001
                log.exception("Статистика для слежки")
                t = None
            if t:
                voice += t["voice"]
                msgs += t["msgs"]
        return voice, msgs

    def report_text(self, uid, days):
        now = int(time.time())
        frm = now - days * 86400
        rep = pr.report(self.bot.db, uid, frm, now)
        text = pr.render(self.name(uid), self.state(uid), rep, days, now)
        voice, msgs = self.activity(uid, frm, now)
        if voice or msgs:
            text = text.replace("\nЧаще всего", f"\nВ войсе семьи: {pr.dur(voice)} · сообщений: {msgs}\nЧаще всего", 1)
        if not self.bot.presences_on:
            text += "\n⚠️ У бота выключен Presence Intent — статусы не видны. Developer Portal → Bot → Presence Intent."
        return text[:1950]

    def panel_text(self, watcher):
        rows = pr.targets(self.bot.db, watcher)
        lines = ["**👁 Слежка за онлайном** — видишь только ты.",
                 "Добавь людей в меню ниже — бот запоминает, когда они в сети. Выбери человека — отчёт."]
        if not self.bot.presences_on:
            lines.append("⚠️ Presence Intent выключен — статусы не видны. Developer Portal → Bot → Presence Intent.")
        if rows:
            lines.append("")
            for r in rows:
                st = self.state(r["user_id"])
                tail = ""
                if st[0] not in pr.ON:
                    seen = pr.report(self.bot.db, r["user_id"], int(time.time()) - 30 * 86400, int(time.time()))
                    tail = f" · был {pr.when(seen['last_on'])}" if seen["last_on"] else ""
                elif st[2]:
                    tail = f" · 🎮 {st[2]}"
                lines.append(f"{'🔔' if r['notify'] else '▫️'} **{self.name(r['user_id'])}** — "
                             f"{pr.STATUS.get(st[0], st[0])}{tail}")
        else:
            lines += ["", "Пока ни за кем не следишь."]
        return "\n".join(lines)[:1950]

    @app_commands.command(name="онлайн", description="Слежка за онлайном выбранных людей (видишь только ты)")
    @app_commands.describe(участник="Сразу отчёт по человеку (и начать следить, если ещё нет)",
                           дней="За сколько дней отчёт (1–90, по умолчанию 7)")
    async def online(self, inter: discord.Interaction, участник: Optional[discord.Member] = None,
                     дней: Optional[app_commands.Range[int, 1, 90]] = None):
        if not self.allowed(inter.user):
            return await inter.response.send_message("Это личный инструмент владельца бота.", ephemeral=True)
        if участник is None:
            return await inter.response.send_message(self.panel_text(inter.user.id), view=Panel(self, inter.user.id),
                                                     ephemeral=True)
        if участник.bot:
            return await inter.response.send_message("За ботами не следим.", ephemeral=True)
        mine = {r["user_id"] for r in pr.targets(self.bot.db, inter.user.id)}
        note = ""
        if участник.id not in mine:
            pr.add(self.bot.db, inter.user.id, участник.id)
            self.refresh_ids()
            self.track_now(участник.id)
            note = "✅ Начал следить. Отчёт наполнится со временем.\n\n"
        await inter.response.send_message(note + self.report_text(участник.id, дней or 7),
                                          view=Person(self, inter.user.id, участник.id, дней or 7), ephemeral=True)


# ---------- окна ----------
class Base(discord.ui.View):
    def __init__(self, cog, watcher):
        super().__init__(timeout=900)
        self.cog, self.watcher = cog, watcher

    async def interaction_check(self, inter):
        return inter.user.id == self.watcher and self.cog.allowed(inter.user)


class Panel(Base):
    def __init__(self, cog, watcher):
        super().__init__(cog, watcher)
        rows = pr.targets(cog.bot.db, watcher)
        if rows:
            sel = discord.ui.Select(placeholder="📊 Отчёт по человеку…", options=[
                discord.SelectOption(label=cog.name(r["user_id"])[:100], value=str(r["user_id"]),
                                     emoji="🔔" if r["notify"] else None) for r in rows[:25]])
            sel.callback = self.pick
            self.pick_sel = sel
            self.add_item(sel)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="➕ Добавить людей…", min_values=1, max_values=10)
    async def add_people(self, inter, select):
        db, have = self.cog.bot.db, {r["user_id"] for r in pr.targets(self.cog.bot.db, self.watcher)}
        added = 0
        for u in select.values:
            if u.bot or u.id in have or len(have) >= MAX_TARGETS:
                continue
            pr.add(db, self.watcher, u.id)
            have.add(u.id)
            added += 1
        self.cog.refresh_ids()
        for uid in have:
            self.cog.track_now(uid)
        text = self.cog.panel_text(self.watcher)
        if len(have) >= MAX_TARGETS:
            text += f"\n-# Не больше {MAX_TARGETS} человек."
        await inter.response.edit_message(content=text, view=Panel(self.cog, self.watcher))

    async def pick(self, inter):
        uid = int(self.pick_sel.values[0])
        await inter.response.edit_message(content=self.cog.report_text(uid, 7),
                                          view=Person(self.cog, self.watcher, uid, 7))


class Person(Base):
    def __init__(self, cog, watcher, uid, days):
        super().__init__(cog, watcher)
        self.uid, self.days = uid, days
        row = next((r for r in pr.targets(cog.bot.db, watcher) if r["user_id"] == uid), None)
        self.notify = bool(row and row["notify"])
        for d in PERIODS:
            b = discord.ui.Button(label=f"{d} дн.", style=discord.ButtonStyle.primary if d == days
                                  else discord.ButtonStyle.secondary, row=0)
            b.callback = self.period(d)
            self.add_item(b)
        bell = discord.ui.Button(label="Не писать, когда заходит" if self.notify else "Писать в ЛС, когда заходит",
                                 emoji="🔕" if self.notify else "🔔", style=discord.ButtonStyle.secondary, row=1)
        bell.callback = self.toggle
        self.add_item(bell)
        drop = discord.ui.Button(label="Перестать следить", emoji="🗑", style=discord.ButtonStyle.danger, row=1)
        drop.callback = self.drop
        self.add_item(drop)
        back = discord.ui.Button(label="Все", emoji="⬅️", style=discord.ButtonStyle.secondary, row=1)
        back.callback = self.back
        self.add_item(back)

    def period(self, d):
        async def cb(inter):
            await inter.response.edit_message(content=self.cog.report_text(self.uid, d),
                                              view=Person(self.cog, self.watcher, self.uid, d))
        return cb

    async def toggle(self, inter):
        pr.set_notify(self.cog.bot.db, self.watcher, self.uid, not self.notify)
        await inter.response.edit_message(content=self.cog.report_text(self.uid, self.days),
                                          view=Person(self.cog, self.watcher, self.uid, self.days))

    async def drop(self, inter):
        pr.remove(self.cog.bot.db, self.watcher, self.uid)
        self.cog.refresh_ids()
        await inter.response.edit_message(content=self.cog.panel_text(self.watcher), view=Panel(self.cog, self.watcher))

    async def back(self, inter):
        await inter.response.edit_message(content=self.cog.panel_text(self.watcher), view=Panel(self.cog, self.watcher))


async def setup(bot):
    await bot.add_cog(OnlineWatch(bot))
