# -*- coding: utf-8 -*-
"""Защита сервера: анти-спам, анти-рейд, анти-нюк (массовое удаление/баны), чужие боты."""
import asyncio
import datetime as dt
import logging
import time
from collections import defaultdict, deque

import discord
from discord import app_commands
from discord.ext import commands

from core import config, livepanel
from core.botcore import now, role_why, safe_dm, staff_only
from core.layout import gives_power, may_give

log = logging.getLogger("family-bot.security")

SPAM_MSGS, SPAM_WINDOW = 6, 5          # 6 сообщений за 5 секунд
DUP_COUNT, DUP_WINDOW = 4, 60          # 4 одинаковых сообщения подряд, между соседними — не больше минуты
MASS_MENTIONS = 6                      # упоминаний в одном сообщении
RAID_JOINS, RAID_WINDOW = 8, 30        # 8 входов за 30 секунд → режим рейда
RAID_MIN_AGE_DAYS = 7                  # в рейд выкидываем аккаунты младше 7 дней
NUKE_LIMIT, NUKE_WINDOW = 4, 60        # 4 удаления каналов/ролей или бана за минуту
NAMELESS_SEC = 600  # виновника не видно — об одном и том же тревожим не чаще
KICK_LIMIT = 8                         # киков за минуту: чистку неактивных руками за снос сервера не принимаем
BOSSES = ["leader", "deputy"]


class KickBot(discord.ui.DynamicItem[discord.ui.Button], template=r"sec:kickbot:(?P<uid>\d+)"):
    """Под тревогой «на сервере новый бот, а кто добавил — не знаю»: решает человек."""

    def __init__(self, uid):
        super().__init__(discord.ui.Button(label="Выгнать бота", emoji="🚪", style=discord.ButtonStyle.danger,
                                           custom_id=f"sec:kickbot:{uid}"))
        self.uid = int(uid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["uid"])

    async def callback(self, inter):
        await inter.client.get_cog("Security").kick_bot(inter, self.uid)


class GiveBack(discord.ui.DynamicItem[discord.ui.Button], template=r"sec:roles:(?P<uid>\d+)"):
    """Под тревогой анти-нюка: вернуть снятые роли, если это была ошибка."""

    def __init__(self, uid):
        super().__init__(discord.ui.Button(label="Это ошибка — вернуть роли", emoji="↩️", custom_id=f"sec:roles:{uid}"))
        self.uid = int(uid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["uid"])

    async def callback(self, inter):
        await inter.client.get_cog("Security").give_back(inter, self.uid)


def one_button(item):
    v = discord.ui.View(timeout=None)
    v.add_item(item)
    return v


class Security(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # всё — по серверу: бот обслуживает несколько семей, рейд/флуд на одном сервере не касается других
        self.msgs = defaultdict(deque)       # (guild_id, user_id) -> времена сообщений
        self.last_text = {}                  # (guild_id, user_id) -> (текст, сколько подряд, когда последнее)
        self.counted = deque(maxlen=1000)    # id записей аудита, которые уже засчитаны: правка вебхука — не новый вебхук
        self.joins = defaultdict(deque)      # guild_id -> (время входа, участник)
        self.raid_until = {}                 # guild_id -> monotonic, до какого момента режим рейда
        self.actions = defaultdict(deque)    # (guild_id, user_id) -> времена «разрушительных» действий
        self.nameless = {}                   # (guild_id, что делали) -> когда предупредили, не зная виновника
        self._raid_tasks = {}                # guild_id -> задача «выключить рейд по таймеру»

    # ---------- режим рейда ----------
    def raid_active(self, guild):
        return time.monotonic() < self.raid_until.get(guild.id, 0)

    async def set_raid(self, guild, on, seconds=3600, reason="Режим рейда"):
        """Включить (на seconds) или выключить режим рейда на ЭТОМ сервере. Проверка входа поднимается до высокой,
        а по окончании сама возвращается к прежней (раньше оставалась высокой навсегда)."""
        old = self._raid_tasks.pop(guild.id, None)
        if old and old is not asyncio.current_task():
            old.cancel()
        if on:
            self.raid_until[guild.id] = time.monotonic() + seconds
            if not self.bot.db.gget(guild, "raid:until"):  # первое включение, а не продление: запоминаем, как было
                self.bot.db.gset(guild, "raid:prev_level", guild.verification_level.value)
            level = max(guild.verification_level, discord.VerificationLevel.high)  # «самую высокую» не понижаем
            self.bot.db.gset(guild, "raid:until", int(time.time() + seconds))  # переживёт перезапуск бота
            self._raid_tasks[guild.id] = asyncio.create_task(self._raid_timer(guild, seconds))
        else:
            self.raid_until.pop(guild.id, None)
            level = guild.verification_level
            if self.bot.db.gget(guild, "raid:until"):  # рейда не было — проверку входа не трогаем
                try:
                    level = discord.VerificationLevel(int(self.bot.db.gget(guild, "raid:prev_level") or level.value))
                except ValueError:
                    pass
            self.bot.db.gdel(guild, "raid:until")
            self.bot.db.gdel(guild, "raid:prev_level")
        try:
            if guild.verification_level != level:
                await guild.edit(verification_level=level, reason=reason)
        except discord.HTTPException:
            pass
        livepanel.touch(self.bot, guild, "ch_modqueue", delay=3)  # режим рейда виден на панели модерации

    async def _raid_timer(self, guild, seconds):
        await asyncio.sleep(seconds)
        while (left := self.raid_until.get(guild.id, 0) - time.monotonic()) > 0:
            await asyncio.sleep(left + 0.05)  # таймер может проснуться чуть раньше срока — доспим остаток
        if not self.raid_active(guild):
            await self.set_raid(guild, False, reason="Режим рейда закончился")
            await self.bot.log(guild, "🟢 Режим рейда закончился — проверка входа возвращена к прежней.",
                               color=config.GREEN)

    @commands.Cog.listener()
    async def on_ready(self):
        """Бот перезапустился посреди рейда — довести таймер до конца (или сразу вернуть проверку входа)."""
        for g in self.bot.home_guilds:
            try:
                until = int(self.bot.db.gget(g, "raid:until") or 0)
            except ValueError:
                until = 0
            if not until or g.id in self._raid_tasks:
                continue
            left = until - time.time()
            if left > 0:
                await self.set_raid(g, True, left, reason="Режим рейда (после перезапуска)")
            else:
                await self.set_raid(g, False, reason="Режим рейда закончился")

    # ---------- общее ----------
    def trusted(self, member):
        if not isinstance(member, discord.Member):
            return False
        return member.id == member.guild.owner_id or member.bot and member.id == self.bot.user.id or \
            self.bot.has(member, config.MOD_EXEMPT)

    async def alarm(self, guild, title, text, view=None):
        council = self.bot.ch(guild, "council_chat") or self.bot.ch(guild, "logs")
        lead = self.bot.role(guild, "leader")
        dep = self.bot.role(guild, "deputy")
        e = self.bot.embed(f"🚨 {title}", text, 0xE53935, guild)
        e.timestamp = now()
        if council:
            try:
                await council.send(content=" ".join(r.mention for r in (lead, dep) if r), embed=e,
                                   allowed_mentions=discord.AllowedMentions(roles=True), **({"view": view} if view else {}))
            except livepanel.NET as ex:
                log.warning("Тревога «%s» до совета не дошла: %s", title, ex)
        await self.bot.log(guild, f"🚨 **{title}** — {text}", color=0xE53935)

    async def punish(self, member, minutes, reason):
        """Мут. → вышло ли."""
        try:
            await member.timeout(dt.timedelta(minutes=minutes), reason=reason)
            return True
        except livepanel.NET as e:
            log.info("Мут %s не выдан: %s", member.id, str(e)[:150])
            return False

    # ---------- анти-спам ----------
    @commands.Cog.listener()
    async def on_message(self, message):
        m = message.author
        if message.guild is None or m.bot or not isinstance(m, discord.Member) or self.trusted(m) \
                or not self.bot.feature(message.guild, "moderation:antispam"):
            return
        t = time.monotonic()
        key = (message.guild.id, m.id)
        q = self.msgs[key]
        q.append(t)
        while q and t - q[0] > SPAM_WINDOW:
            q.popleft()
        text = (message.content or "").strip().lower()
        prev, count, last = self.last_text.get(key, ("", 0, t))
        count = count + 1 if text and text == prev and t - last <= DUP_WINDOW else 1  # «+» раз в день под сборами — не спам
        self.last_text[key] = (text, count, t)
        mentions = len(message.mentions) + len(message.role_mentions)
        reason = None
        if mentions >= MASS_MENTIONS:
            reason = f"массовые упоминания ({mentions})"
        elif len(q) >= SPAM_MSGS:
            reason = f"флуд ({len(q)} сообщений за {SPAM_WINDOW} сек)"
        elif count >= DUP_COUNT:
            reason = "одинаковые сообщения подряд"
        if not reason:
            return
        q.clear()
        self.last_text[key] = ("", 0, t)
        try:
            await message.channel.purge(limit=15, check=lambda x: x.author.id == m.id,
                                        after=discord.utils.utcnow() - dt.timedelta(seconds=30))
        except discord.HTTPException:
            pass
        await self.punish(m, 10, f"Анти-спам: {reason}")
        await self.bot.log(m.guild, f"🛡 {m.mention} — мут 10 мин: {reason}", color=0xFB8C00)
        await safe_dm(m, f"🔇 Ты получил мут на 10 минут на сервере семьи {config.FAMILY}: {reason}.")

    # ---------- анти-рейд и чужие боты ----------
    @commands.Cog.listener()
    async def on_member_join(self, member):
        g = member.guild
        if member.bot:
            return await self.new_bot(g, member)
        if not self.bot.feature(g, "moderation:raid"):
            return  # анти-рейд выключен в /настройки (проверка ботов выше — работает всегда)
        t = time.monotonic()
        joins = self.joins[g.id]
        joins.append((t, member))
        while joins and t - joins[0][0] > RAID_WINDOW:
            joins.popleft()
        if self.raid_active(g):
            await self.meet_raider(member)
        elif len(joins) >= RAID_JOINS:
            wave = [m for _, m in joins]  # рейд начался с первого из них, а не с того, на ком мы его заметили
            await self.set_raid(g, True, 600, reason="Анти-рейд")
            await self.alarm(g, "РЕЙД!", f"За {RAID_WINDOW} сек зашло {len(joins)} человек. Режим рейда на 10 минут: "
                                         f"новичков мутим, аккаунты младше {RAID_MIN_AGE_DAYS} дн. выкидываем, проверка "
                                         "входа — высокая. Выключить: `/защита рейд выключить`.")
            music = self.bot.get_cog("Music")
            if music:
                self.bot.spawn(music.alarm(g, "Внимание! Тревога! На сервер семьи идёт рейд. "
                                                   "Руководству срочно проверить Discord."))
            res = [await self.meet_raider(m) for m in wave]
            left = [m.mention for m, r in zip(wave, res, strict=True) if r == "не вышло"]
            await self.bot.log(g, f"🛡 Зашедшие с начала рейда: выгнано {res.count('кик')}, мут {res.count('мут')}"
                                  + (f". Не смог остановить: {', '.join(left)}" if left else "."), color=0xFB8C00)

    async def meet_raider(self, member):
        """Правила рейда для зашедшего: свежий аккаунт — вон, остальным мут. Своих (роль семьи уже есть) не трогаем."""
        if self.trusted(member) or self.bot.in_family(member):
            return "свой"
        if (now() - member.created_at).days >= RAID_MIN_AGE_DAYS:
            return "мут" if await self.punish(member, 30, "Анти-рейд: режим рейда") else "не вышло"
        try:
            await member.kick(reason="Анти-рейд: свежий аккаунт")
            return "кик"
        except livepanel.NET as e:
            log.info("Анти-рейд: %s не выгнан — %s", member.id, str(e)[:150])
            return "не вышло"

    async def who_added(self, g, member):
        """Кто добавил бота: запись в журнале аудита появляется не сразу. → человек или None (не узнали)."""
        for wait in (0, 3):
            await asyncio.sleep(wait)
            try:
                async for entry in g.audit_logs(limit=5, action=discord.AuditLogAction.bot_add):
                    if entry.target and entry.target.id == member.id:
                        return entry.user
            except livepanel.NET as e:
                log.info("Кто добавил бота %s: журнал аудита не прочитан — %s", member.id, str(e)[:150])
        return None

    async def new_bot(self, g, member):
        """Ботов добавляет только владелец сервера. Кто добавил — неизвестно: не выгоняем, решает руководство."""
        adder = await self.who_added(g, member)
        if adder is None:
            return await self.alarm(g, "На сервере новый бот",
                                    f"{member.mention} — кто его добавил, я не узнал (дай мне право «Просмотр журнала аудита»). "
                                    "Не трогаю: если это не ваш бот — выгоните его.", one_button(KickBot(member.id)))
        if adder.id == g.owner_id:
            return
        try:
            await member.kick(reason="Ботов может добавлять только владелец сервера")
            out = "бот выгнан"
        except livepanel.NET as e:
            out = f"**выгнать не смог** ({role_why(e)}) — уберите его вручную"
        await self.alarm(g, "Попытка добавить бота", f"{adder.mention} добавил {member.mention} — {out}. "
                                                     "Ботов может добавлять только владелец сервера.")

    async def kick_bot(self, inter, uid):
        g = inter.guild
        if inter.user.id != g.owner_id and not self.bot.has(inter.user, BOSSES):
            return await inter.response.send_message("⛔ Решают владелец сервера, Глава и заместитель.", ephemeral=True)
        m = g.get_member(uid)
        await inter.response.defer()
        try:
            if m is not None and m.bot:
                await m.kick(reason=f"Чужой бот — решил {inter.user}")
        except livepanel.NET as e:
            return await inter.followup.send(f"❌ Не выгнал: {role_why(e)}", ephemeral=True)
        await inter.edit_original_response(view=None)
        await inter.followup.send(f"🚪 Бот выгнан ({inter.user.mention})." if m else "Этого бота уже нет на сервере.")

    # ---------- анти-нюк ----------
    async def track(self, guild, action, kind):
        """kind — что сделали (для сообщения). Находим виновника через журнал аудита."""
        if not self.bot.feature(guild, "moderation:nuke"):
            return
        fresh = []
        try:
            for wait in (0, 2):  # запись в журнале появляется чуть позже самого события
                await asyncio.sleep(wait)
                async for e in guild.audit_logs(limit=10, action=action):
                    if e.id not in self.counted and (now() - e.created_at).total_seconds() <= 15:
                        self.counted.append(e.id)
                        fresh.append(e)
                if fresh:
                    break
        except livepanel.NET:
            t = time.monotonic()
            if self.count((guild.id, 0), NUKE_LIMIT) and t - self.nameless.get((guild.id, kind), float("-inf")) > NAMELESS_SEC:
                self.nameless[guild.id, kind] = t  # кто — не знаем: никого не наказываем, но молчать нельзя
                await self.alarm(guild, "Похоже, сервер сносят", f"За минуту: {kind} ×{NUKE_LIMIT}. Кто это делает — не вижу: "
                                 "журнал аудита мне закрыт. **Остановить не могу** — проверьте его сами и дайте мне право "
                                 "«Просмотр журнала аудита».")
            return
        for e in fresh:
            await self.strike(guild, e.user, kind, NUKE_LIMIT)

    def count(self, key, limit):
        """Ещё одно действие за последнюю минуту. → True, если набрался предел (счёт начинается заново)."""
        t, q = time.monotonic(), self.actions[key]
        q.append(t)
        while q and t - q[0] > NUKE_WINDOW:
            q.popleft()
        if len(q) < limit:
            return False
        q.clear()
        return True

    async def strike(self, guild, user, kind, limit):
        member = guild.get_member(user.id) if user else None
        if not member or member.id in (guild.owner_id, self.bot.user.id) or \
                not self.count((guild.id, member.id) if limit == NUKE_LIMIT else (guild.id, member.id, kind), limit):
            return
        mine = [r for r in member.roles if not r.is_default()]
        gone = [r for r in mine if r < guild.me.top_role and not r.managed]
        facts, bad = [], []
        if gone:
            try:  # одним запросом: либо сняты все, либо ни одной
                await member.edit(roles=[r for r in mine if r not in gone], reason="Анти-нюк")
                facts.append("сняты роли: " + ", ".join(r.mention for r in gone))
                self.bot.db.gset(guild, f"nuke:{member.id}", ",".join(str(r.id) for r in gone))
            except livepanel.NET as e:
                bad.append(f"роли не сняты ({role_why(e)})")
                gone = []
        if left := [r for r in mine if r not in gone and gives_power(self.bot.db, guild, r)]:
            bad.append("остались роли с властью: " + ", ".join(r.mention for r in left))
        if await self.punish(member, 60 * 24, "Анти-нюк"):
            facts.append("мут на сутки")
        else:
            bad.append("мут не выдан")
        text = f"{member.mention} за минуту: {kind} ×{limit}."
        if facts:
            text += " Сделано: " + "; ".join(facts) + "."
        if bad:
            text += "\n**НЕ СМОГ остановить полностью** — уберите ему права вручную: " + "; ".join(bad) + "."
        await self.alarm(guild, "Попытка снести сервер", (text + "\nПодробности — в журнале аудита Discord.")[:4000],
                         one_button(GiveBack(member.id)) if gone else None)

    async def give_back(self, inter, uid):
        """Вернуть снятое анти-нюком: владелец — всё, Глава и заместитель — роли не сильнее собственных."""
        g, db = inter.guild, self.bot.db
        if inter.user.id != g.owner_id and (inter.user.id == uid or not self.bot.has(inter.user, BOSSES)):
            return await inter.response.send_message("⛔ Решают владелец сервера, Глава и заместитель.", ephemeral=True)
        roles = [r for x in str(db.gget(g, f"nuke:{uid}") or "").split(",") if x and (r := g.get_role(int(x)))]
        m = g.get_member(uid)
        if not roles or m is None:
            return await inter.response.send_message("Возвращать нечего: роли уже вернули или человека нет на сервере.", ephemeral=True)
        if any(not may_give(self.bot.db, g, inter.user, r) for r in roles):
            return await inter.response.send_message("⛔ Среди них есть роль сильнее твоих — вернуть может владелец сервера.",
                                                     ephemeral=True)
        await inter.response.defer()
        try:
            await m.add_roles(*roles, reason=f"Анти-нюк: ошибка — {inter.user}")
            await m.timeout(None, reason="Анти-нюк: ошибка")
        except livepanel.NET as e:
            return await inter.followup.send(f"❌ Не вернул: {role_why(e)}", ephemeral=True)
        db.gdel(g, f"nuke:{uid}")
        await inter.edit_original_response(view=None)
        await inter.followup.send(f"↩️ {m.mention}: роли возвращены, мут снят ({inter.user.mention}).")

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry):
        """Кики: отдельного события у Discord нет — только запись в журнале аудита."""
        if entry.action == discord.AuditLogAction.kick and self.bot.feature(entry.guild, "moderation:nuke"):
            await self.strike(entry.guild, entry.user, "кики", KICK_LIMIT)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if self.bot.did_it(channel.id):  # опустевшая комната, пересборка
            return
        await self.track(channel.guild, discord.AuditLogAction.channel_delete, "удаление каналов")

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        if self.bot.did_it(role.id):
            return
        await self.track(role.guild, discord.AuditLogAction.role_delete, "удаление ролей")

    @commands.Cog.listener()
    async def on_member_ban(self, guild, user):
        if self.bot.did_it(user.id):
            return
        await self.track(guild, discord.AuditLogAction.ban, "баны")

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel):
        await self.track(channel.guild, discord.AuditLogAction.webhook_create, "создание вебхуков")

    # ---------- команды ----------
    group = app_commands.Group(name="защита", description="Защита сервера от рейдов и спама",
                               default_permissions=discord.Permissions(administrator=True))

    @group.command(name="статус", description="Состояние защиты")
    @staff_only(config.MOD_EXEMPT)
    async def status(self, inter: discord.Interaction):
        raid = self.raid_active(inter.guild)
        e = self.bot.embed("🛡 Защита сервера",
                           f"**Режим рейда:** {'🔴 ВКЛЮЧЁН' if raid else '🟢 выключен'}\n"
                           f"**Проверка входа:** {inter.guild.verification_level.name}\n\n"
                           f"• Анти-спам: {SPAM_MSGS} сообщений за {SPAM_WINDOW} сек, {DUP_COUNT} одинаковых подряд за минуту, "
                           f"{MASS_MENTIONS}+ упоминаний → мут 10 мин\n"
                           f"• Анти-рейд: {RAID_JOINS} входов за {RAID_WINDOW} сек → режим рейда\n"
                           f"• Анти-нюк: {NUKE_LIMIT} удаления каналов/ролей или бана (или {KICK_LIMIT} киков) за минуту → снятие ролей\n"
                           "• Ботов добавляет только владелец сервера; кто добавил, не видно — тревога с кнопкой\n"
                           "• Руководство, Нач. отдела кадров и Старший состав под анти-спам не попадают",
                           config.COLOR, inter.guild)
        await inter.response.send_message(embed=e, ephemeral=True)

    @group.command(name="рейд", description="Вручную включить или выключить режим рейда")
    @app_commands.rename(on="включить")
    @staff_only(config.LEAD)
    async def raid(self, inter: discord.Interaction, on: bool):
        await inter.response.defer(ephemeral=True)
        await self.set_raid(inter.guild, on, 3600, reason=f"Режим рейда: {inter.user}")
        await inter.followup.send("🔴 Режим рейда включён на час." if on else "🟢 Режим рейда выключен.",
                                          ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(KickBot, GiveBack)
    await bot.add_cog(Security(bot))
