# -*- coding: utf-8 -*-
"""Слежка за онлайном выбранных людей — только для владельца бота (владелец главного сервера + dev:user).

`/бот онлайн` → личная панель (видит только он): добавить людей, отчёт по человеку (сколько в сети по дням, когда
обычно заходит, с чего, во что играет, войс и сообщения из статистики), что присылать в ЛС (presence.KINDS: зашёл в
сеть, войс, сообщения, правки, удаления, ник/выход), убрать. О событиях на сервере пишем, только если следящий САМ
есть на этом сервере и видит этот канал (как пульт: чужие семьи и скрытые каналы не открываем). ЛС — пачкой раз в
FLUSH_SEC, чтобы не спамить. Данные —
core/presence.py; пишется только смена статуса тех, за кем следят. Нужен Presence Intent (как для анонсов стримов)."""
import asyncio
import io
import logging
import os
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import presence as pr, stats, tgonline, watchdm
from core.botcore import guarded, safe_dm

log = logging.getLogger("family-bot.onlinewatch")
ALIVE = "presence:alive"     # отметка «бот работает» — чтобы знать, сколько он лежал
DOWN_GAP = 600               # дольше — время простоя пишем как «неизвестно»
MAX_TARGETS = 25
PERIODS = (1, 7, 30)
FLUSH_SEC = 20
SNIP = 300               # столько знаков сообщения в ЛС


def snip(text):
    text = " ".join(str(text or "").split())
    return (text[:SNIP] + "…") if len(text) > SNIP else text


class OnlineWatch(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        pr.ensure(bot.db)
        tgonline.ensure(bot.db)
        self.ids = pr.watched(bot.db)
        self.queue = {}          # watcher_id → [строки]
        self.ready_once = False
        self.lost = None         # с какого времени нет связи с Discord (unix)
        bot.add_dynamic_items(DailyButton)
        self.beat.start()
        self.daily.start()
        self.flush.start()

    def cog_unload(self):
        self.beat.cancel()
        self.daily.cancel()
        self.flush.cancel()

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
        """Кого отслеживаем. Список бывшего разработчика (или владельца, передавшего сервер) удаляется тут же."""
        home = self.bot.get_guild(self.bot.home_id) if self.bot.home_id else None
        if home and home.owner_id and not getattr(home, "unavailable", False):  # сервер не виден — не знаем, кто владелец
            owners = self.owner_ids()
            if pr.keep_only(self.bot.db, owners):
                log.info("Слежка: список того, кто больше не владелец бота, удалён")
            self.queue = {w: q for w, q in self.queue.items() if w in owners}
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
        self.refresh_ids()
        if self.lost is None:  # без связи статусов не видим: это время — тоже «неизвестно»
            self.bot.db.set(ALIVE, now)
        if self.bot.db.get("presence:pruned") != str(now // 86400):  # раз в сутки — и если в полночь бот был выключен
            pr.prune(self.bot.db)
            self.bot.db.set("presence:pruned", now // 86400)

    @beat.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_disconnect(self):
        self.lost = self.lost or int(time.time())

    @commands.Cog.listener()
    async def on_resumed(self):
        self.lost = None  # связь продолжилась с того же места: пропущенное Discord досылает

    @commands.Cog.listener()
    async def on_guild_update(self, before, after):
        if after.id == self.bot.home_id and before.owner_id != after.owner_id:
            self.refresh_ids()

    @commands.Cog.listener()
    async def on_ready(self):
        now = int(time.time())
        try:
            alive = int(self.bot.db.get(ALIVE) or 0)
        except (TypeError, ValueError):
            alive = 0
        self.refresh_ids()
        since = self.lost if self.ready_once else alive  # новая сессия после обрыва: что было в это время, не знаем
        if since and now - since > DOWN_GAP:
            pr.mark_down(self.bot.db, since, self.ids)
        self.ready_once, self.lost = True, None
        self.bot.db.set(ALIVE, now)
        for uid in self.ids:
            self.track_now(uid)
            self.lose(uid)

    def lose(self, uid):
        """Общих с ботом серверов не осталось — статуса больше не видим, «в сети» до бесконечности не тянем."""
        prev = pr.last(self.bot.db, uid)
        if prev and prev["status"] in pr.ON and self.member(uid) is None:
            pr.log(self.bot.db, uid, pr.UNKNOWN)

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
        elif prev and prev["status"] in pr.ON and st[0] not in pr.ON:
            now = int(time.time())
            start = pr.run_start(self.bot.db, after.id, now)
            for wid in pr.notify_whom(self.bot.db, after.id, "offline"):
                z = tgonline.zone(self.bot.db, wid)
                self.push(wid, f"⚫ **{after.display_name}** вышел из сети: зашёл "
                               f"{tgonline.hm(start, z, True)}, вышел {tgonline.hm(now, z, True)}, был "
                               f"**{tgonline.hms(now - start)}**", now)

    async def ping(self, member, st):
        for wid in pr.notify_whom(self.bot.db, member.id, "online"):
            extra = [pr.DEVICE.get(st[1], st[1])] if st[1] else []
            if st[2]:
                extra.append(f"🎮 {st[2]}")
            tail = f" ({', '.join(extra)})" if extra else ""
            self.push(wid, f"🟢 **{member.display_name}** зашёл в сеть{tail}")

    # ---------- события на сервере ----------
    def push(self, wid, line, ts=None):
        if wid not in self.owner_ids():
            return  # уже не владелец бота: ни строчки
        q = self.queue.setdefault(wid, [])
        if len(q) < 60:
            q.append(f"`{tgonline.hm(ts or time.time(), tgonline.zone(self.bot.db, wid), True)}` {line}")

    def sees(self, wid, guild, channel=None, text=False):
        """Следящий сам на этом сервере и видит канал (text — и может читать в нём). Приватные ветки — никогда: права у них от
        канала, а участников там зовут по одному."""
        me = guild.get_member(wid) if guild else None
        if not me:
            return False
        if channel is None:
            return True
        if isinstance(channel, discord.Thread) and channel.is_private():
            return False
        try:
            p = channel.permissions_for(me)
            return bool(p.view_channel and (p.read_message_history or not text))
        except Exception:  # noqa: BLE001
            return False

    def event(self, uid, kind, guild, channel, line):
        if uid not in self.ids or guild is None:
            return
        for wid in pr.notify_whom(self.bot.db, uid, kind):
            if wid != uid and self.sees(wid, guild, channel, text=kind in ("message", "edit", "delete")):
                self.push(wid, line)

    @staticmethod
    def where(guild, channel):
        return f"{channel.mention if channel else '—'} · {guild.name}"

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.id not in self.ids:
            return
        g, b, a = member.guild, before.channel, after.channel
        name = f"**{member.display_name}**"
        if b != a:
            if b and a:
                self.event(member.id, "voice", g, a, f"🎙 {name} перешёл {b.mention} → {a.mention} · {g.name}")
            elif a:
                self.event(member.id, "voice", g, a, f"🎙 {name} зашёл в войс {self.where(g, a)}")
            elif b:
                self.event(member.id, "voice", g, b, f"🎙 {name} вышел из войса {self.where(g, b)}")
        elif a and not before.self_stream and after.self_stream:
            self.event(member.id, "voice", g, a, f"🔴 {name} включил стрим в {self.where(g, a)}")

    @commands.Cog.listener()
    async def on_message(self, msg):
        if msg.author.bot or not msg.guild or msg.author.id not in self.ids:
            return
        body = snip(msg.content) or ("📎 вложение" if msg.attachments else "(без текста)")
        self.event(msg.author.id, "message", msg.guild, msg.channel,
                   f"💬 **{msg.author.display_name}** в {self.where(msg.guild, msg.channel)}: {body} [→]({msg.jump_url})")

    @commands.Cog.listener()
    async def on_message_edit(self, before, after):
        if after.author.bot or not after.guild or after.author.id not in self.ids or before.content == after.content:
            return
        self.event(after.author.id, "edit", after.guild, after.channel,
                   f"✏️ **{after.author.display_name}** изменил в {self.where(after.guild, after.channel)}: "
                   f"~~{snip(before.content) or '—'}~~ → {snip(after.content) or '—'} [→]({after.jump_url})")

    @commands.Cog.listener()
    async def on_message_delete(self, msg):
        if msg.author.bot or not msg.guild or msg.author.id not in self.ids:
            return
        body = snip(msg.content) or ("📎 вложение" if msg.attachments else "(без текста)")
        self.event(msg.author.id, "delete", msg.guild, msg.channel,
                   f"🗑 **{msg.author.display_name}** удалил в {self.where(msg.guild, msg.channel)}: {body}")

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if after.id in self.ids and before.nick != after.nick:
            self.event(after.id, "member", after.guild, None,
                       f"🏷 **{before.display_name}** сменил ник → **{after.display_name}** · {after.guild.name}")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if member.id in self.ids:
            self.event(member.id, "member", member.guild, None,
                       f"🚪 **{member.display_name}** вышел с сервера {member.guild.name}")
            self.lose(member.id)

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if member.id in self.ids:
            self.event(member.id, "member", member.guild, None,
                       f"🚪 **{member.display_name}** зашёл на сервер {member.guild.name}")

    @tasks.loop(seconds=FLUSH_SEC)
    @guarded
    async def flush(self):
        queue, self.queue = self.queue, {}
        owners = self.owner_ids()
        for wid, lines in queue.items():
            user = self.bot.get_user(wid) if wid in owners else None
            if not user or not lines:
                continue
            chunk = ""
            for line in lines + ["-# Слежка · что присылать — `/бот онлайн`"]:
                if len(chunk) + len(line) + 1 > 1900:
                    await safe_dm(user, chunk, suppress_embeds=True)
                    chunk = ""
                chunk += line + "\n"
            if chunk.strip():
                await safe_dm(user, chunk, suppress_embeds=True)

    @flush.before_loop
    async def _before_flush(self):
        await self.bot.wait_until_ready()

    # ---------- вся статистика в ЛС (пока сайта нет — сама, раз в день) ----------
    def daily_on(self, wid):
        v = self.bot.db.get(f"watch:daily:{wid}")
        return bool(os.getenv("SHVEICAR_PC")) if v is None else str(v) == "1"

    async def full_texts(self, wid):
        """→ (сообщения, файл со всеми заходами). Считаем в потоке: история за 90 дней по каждому — это секунды."""
        people = [(self.name(u), u, self.state(u), self.common(u, wid)) for u in (r["user_id"] for r in pr.targets(self.bot.db, wid))]
        tgonline.discord_ids(self.bot.db, wid)  # при первом вызове запоминает свой аккаунт, а в потоке база — только для чтения

        def build():
            with self.bot.db.reader() as db:
                return (watchdm.texts(db, wid, [(name, u, st, lambda a, b, u=u, gids=gids: self.count(db, gids, u, a, b))
                                                for name, u, st, gids in people]),
                        watchdm.full_log(db, wid, [(name, u) for name, u, *_ in people]))
        return build() if self.bot.db.path == ":memory:" else await asyncio.to_thread(build)

    async def send_full(self, wid):
        """Всё, что было на страницах слежки и журнала Telegram, — в ЛС владельцу. → дошло ли."""
        if wid not in self.owner_ids():
            return False
        texts, data = await self.full_texts(wid)
        try:
            user = self.bot.get_user(wid) or await self.bot.fetch_user(wid)
        except discord.HTTPException:
            return False
        for i, t in enumerate(texts):
            kw = {}
            if i == len(texts) - 1:
                kw["view"] = daily_view(self.daily_on(wid))
                kw["file"] = discord.File(io.BytesIO(data.encode("utf-8-sig")), "все_заходы.txt")
            if not await safe_dm(user, t, suppress_embeds=True, **kw):
                return False
        return True

    @tasks.loop(minutes=5)
    @guarded
    async def daily(self):
        db = self.bot.db
        for wid in self.owner_ids():
            if not self.daily_on(wid) or not watchdm.has_data(db, wid):
                continue
            mark = watchdm.due(db.get(f"watch:sent:{wid}"), tgonline.zone(db, wid))
            if mark and await self.send_full(wid):
                db.set(f"watch:sent:{wid}", mark)

    @daily.before_loop
    async def _before_daily(self):
        await self.bot.wait_until_ready()

    # ---------- отчёт ----------
    def common(self, uid, watcher=None):
        """Серверы семей, где есть и человек, и следящий (не назван — все владельцы бота: чужого никому не покажем)."""
        who = [watcher] if watcher else list(self.owner_ids())
        return [g.id for g in self.bot.home_guilds if g.get_member(uid) and who and all(g.get_member(w) for w in who)]

    def activity(self, uid, frm, to, watcher=None):
        """Войс и сообщения по статистике семей, где он есть, — только тех, где состоит и следящий."""
        return self.count(self.bot.db, self.common(uid, watcher), uid, frm, to)

    @staticmethod
    def count(db, gids, uid, frm, to):
        voice = msgs = 0
        for gid in gids:
            try:
                t = stats.totals(db, gid, frm, to, uid=uid).get(uid)
            except Exception:  # noqa: BLE001
                log.exception("Статистика для слежки")
                t = None
            if t:
                voice += t["voice"]
                msgs += t["msgs"]
        return voice, msgs

    def report_text(self, uid, days, watcher=None):
        now = int(time.time())
        frm = now - days * 86400
        rep = pr.report(self.bot.db, uid, frm, now)
        text = pr.render(self.name(uid), self.state(uid), rep, days, now)
        voice, msgs = self.activity(uid, frm, now, watcher)
        if voice or msgs:
            text = text.replace("\nЧаще всего", f"\nВ войсе семьи: {pr.dur(voice)} · сообщений: {msgs}\nЧаще всего", 1)
        if watcher:
            row = next((r for r in pr.targets(self.bot.db, watcher) if r["user_id"] == uid), None)
            kinds = pr.events_of(row)
            text += "\n🔔 В ЛС: " + (", ".join(pr.KINDS[k][1].lower() for k in kinds) if kinds else "ничего")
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
                marks = "".join(pr.KINDS[k][0] for k in pr.events_of(r)) or "▫️"
                lines.append(f"{marks} **{self.name(r['user_id'])}** — "
                             f"{pr.STATUS.get(st[0], st[0])}{tail}")
        else:
            lines += ["", "Пока ни за кем не следишь."]
        if tgonline.discord_ids(self.bot.db, watcher):
            lines.append("\n🕒 Вместе с Telegram — `/бот телеграм`.")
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
        await inter.response.send_message(note + self.report_text(участник.id, дней or 7, inter.user.id),
                                          view=Person(self, inter.user.id, участник.id, дней or 7), ephemeral=True)

    @app_commands.command(name="телеграм", description="Мой онлайн: Telegram и Discord вместе (видишь только ты)")
    @app_commands.describe(дней="За сколько дней (1–90, по умолчанию — сегодня)")
    async def telegram(self, inter: discord.Interaction, дней: Optional[app_commands.Range[int, 1, 90]] = None):
        if not self.allowed(inter.user):
            return await inter.response.send_message("Это личный инструмент владельца бота.", ephemeral=True)
        site = self.bot.get_cog("Web")
        await inter.response.send_message(tgonline.render(self.bot.db, inter.user.id, дней or 1,
                                                          site.base_url() if site else ""), ephemeral=True)


# ---------- окна ----------
class DailyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"watchdm:(?P<a>now|on|off)"):
    """Кнопки под статистикой в ЛС: свежая сейчас · присылать каждый день или нет."""
    LOOK = {"now": ("Свежая статистика", "🔄"), "on": ("Присылать каждый день", "🔔"),
            "off": ("Не присылать каждый день", "🔕")}

    def __init__(self, a):
        label, emoji = self.LOOK[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, custom_id=f"watchdm:{a}",
                                           style=discord.ButtonStyle.primary if a == "now"
                                           else discord.ButtonStyle.secondary))
        self.a = a

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("OnlineWatch")
        if not cog or not cog.allowed(inter.user):
            return await inter.response.send_message("Это личный инструмент владельца бота.", ephemeral=True)
        if self.a == "now":
            await inter.response.defer(ephemeral=True, thinking=True)
            ok = await cog.send_full(inter.user.id)
            return await inter.followup.send("📬 Отправил в личку." if ok else
                                             "❌ Не смог написать в личку — открой ЛС от участников сервера.", ephemeral=True)
        cog.bot.db.set(f"watch:daily:{inter.user.id}", "1" if self.a == "on" else "0")
        if inter.guild:
            return await inter.response.send_message("✅ Буду присылать каждое утро." if self.a == "on" else
                                                     "✅ Больше не присылаю.", ephemeral=True)
        await inter.response.edit_message(view=daily_view(self.a == "on"))


def daily_view(on):
    v = discord.ui.View(timeout=None)
    v.add_item(DailyButton("now"))
    v.add_item(DailyButton("off" if on else "on"))
    return v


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
                                     emoji="🔔" if pr.events_of(r) else None) for r in rows[:25]])
            sel.callback = self.pick
            self.pick_sel = sel
            self.add_item(sel)
        full = discord.ui.Button(label="Вся статистика в ЛС", emoji="📬", style=discord.ButtonStyle.primary, row=3)
        full.callback = self.full
        self.add_item(full)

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

    async def full(self, inter):
        await inter.response.defer(ephemeral=True, thinking=True)
        ok = await self.cog.send_full(self.watcher)
        await inter.followup.send("📬 Отправил в личку." if ok else
                                  "❌ Не смог написать в личку — открой ЛС от участников сервера.", ephemeral=True)

    async def pick(self, inter):
        uid = int(self.pick_sel.values[0])
        await inter.response.edit_message(content=self.cog.report_text(uid, 7, self.watcher),
                                          view=Person(self.cog, self.watcher, uid, 7))


class Person(Base):
    def __init__(self, cog, watcher, uid, days):
        super().__init__(cog, watcher)
        self.uid, self.days = uid, days
        row = next((r for r in pr.targets(cog.bot.db, watcher) if r["user_id"] == uid), None)
        self.kinds = pr.events_of(row)
        for d in PERIODS:
            b = discord.ui.Button(label=f"{d} дн.", style=discord.ButtonStyle.primary if d == days
                                  else discord.ButtonStyle.secondary, row=0)
            b.callback = self.period(d)
            self.add_item(b)
        self.pick = discord.ui.Select(placeholder="🔔 Что присылать в ЛС (ничего не выбрано — молчу)", min_values=0,
                                      max_values=len(pr.KINDS), row=1, options=[
            discord.SelectOption(label=label, value=k, emoji=em, default=k in self.kinds)
            for k, (em, label) in pr.KINDS.items()])
        self.pick.callback = self.toggle
        self.add_item(self.pick)
        drop = discord.ui.Button(label="Перестать следить", emoji="🗑", style=discord.ButtonStyle.danger, row=2)
        drop.callback = self.drop
        self.add_item(drop)
        back = discord.ui.Button(label="Все", emoji="⬅️", style=discord.ButtonStyle.secondary, row=2)
        back.callback = self.back
        self.add_item(back)

    def period(self, d):
        async def cb(inter):
            await inter.response.edit_message(content=self.cog.report_text(self.uid, d, self.watcher),
                                              view=Person(self.cog, self.watcher, self.uid, d))
        return cb

    async def toggle(self, inter):
        pr.set_events(self.cog.bot.db, self.watcher, self.uid, self.pick.values)
        await inter.response.edit_message(content=self.cog.report_text(self.uid, self.days, self.watcher),
                                          view=Person(self.cog, self.watcher, self.uid, self.days))

    async def drop(self, inter):
        pr.remove(self.cog.bot.db, self.watcher, self.uid)
        self.cog.refresh_ids()
        await inter.response.edit_message(content=self.cog.panel_text(self.watcher), view=Panel(self.cog, self.watcher))

    async def back(self, inter):
        await inter.response.edit_message(content=self.cog.panel_text(self.watcher), view=Panel(self.cog, self.watcher))


async def setup(bot):
    await bot.add_cog(OnlineWatch(bot))
