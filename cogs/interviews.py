# -*- coding: utf-8 -*-
"""Собеседования.
• В «Собеседование 1/2» сами заходят только рекрутеры, отдел кадров и руководство — кандидатов переносит бот.
• Кандидат (не семья и не друг семьи) заходит в «⏳ Ожидание собеседования»:
    – его рекрутер (взял заявку или вызвал на собеседование) сидит в комнате собеседования → перенос к нему;
    – заявку ещё никто не взял → перенос к первому свободному рекрутеру, заявка закрепляется за ним;
    – иначе бот здоровается голосом и зовёт рекрутера.
• Рекрутер заходит в комнату собеседования → бот подтягивает к нему его кандидата (или первого свободного) из ожидания.
• Кандидат ушёл из комнаты → через несколько секунд бот приводит следующего. В комнату, где идёт чужое собеседование,
  никого не переносим.
• Своих (семья, друзья семьи) бот в ожидании не трогает. Гостю без заявки подсказывает подать заявку."""
import asyncio
import logging
import time
from collections import defaultdict

import discord
from discord.ext import commands

from core import config, livepanel

log = logging.getLogger("family-bot.interviews")
OPEN = ("new", "taken", "interview")
GREET_COOLDOWN = 600
NEXT_PAUSE = 5  # сек после ухода кандидата: вдруг просто моргнула связь; рекрутёру — выдохнуть
FLY_SEC = 10    # сколько ждём, пока Discord подтвердит перенос


class Interviews(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.greeted = {}
        self.locks = defaultdict(asyncio.Lock)  # guild_id → своя очередь: заминка в одной семье не держит остальные
        self.flying = {}  # (guild_id, user_id) → (комната, когда): перенос отправлен, а Discord его ещё не показал
        self.queued = {}  # (guild_id, user_id) → когда кандидат зашёл в ожидание (для номера в очереди)

    def position(self, member):
        """Сколько кандидатов с заявкой ждут дольше этого человека."""
        waiting = self.bot.ch(member.guild, "waiting")
        if not waiting:
            return 0
        mine = self.queued.get((member.guild.id, member.id), time.monotonic())
        return sum(1 for m in waiting.members if m.id != member.id and self.candidate(m) and self.app(m)
                   and self.queued.get((member.guild.id, m.id), 0) < mine)

    # ---------- помощники ----------
    def rooms(self, guild):
        return [c for c in (self.bot.ch(guild, "interview1"), self.bot.ch(guild, "interview2")) if c]

    def staff(self, m):
        return isinstance(m, discord.Member) and not m.bot and self.bot.has(m, config.HR)

    def candidate(self, m):
        return isinstance(m, discord.Member) and not m.bot and not self.bot.has(m, config.FAMILY_PLUS) \
            and not self.staff(m)

    def app(self, member):
        return self.bot.db.one(f"SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status IN {OPEN} "
                               "ORDER BY id DESC", member.guild.id, member.id)

    @staticmethod
    def has_space(room, extra=1):
        return not room.user_limit or len(room.members) + extra <= room.user_limit

    def on_way(self, guild_id):
        """{id человека: id комнаты} — кого переносим прямо сейчас."""
        t = time.monotonic()
        return {u: room for (g, u), (room, at) in self.flying.items() if g == guild_id and t - at < FLY_SEC}

    def busy(self, room):
        """В комнате уже идёт (или вот-вот начнётся) собеседование, либо нет места."""
        return any(self.candidate(m) for m in room.members) or not self.has_space(room) \
            or room.id in self.on_way(room.guild.id).values()

    def free_room(self, guild):
        """Комната, где сидит рекрутер и нет кандидата."""
        for room in self.rooms(guild):
            people = [m for m in room.members if not m.bot]
            st = [m for m in people if self.staff(m)]
            if st and len(st) == len(people) and not self.busy(room):
                return room, st[0]
        return None, None

    async def move(self, cand, room, recruiter, app):
        try:
            self.flying[(cand.guild.id, cand.id)] = (room.id, time.monotonic())
            await cand.move_to(room, reason=f"Собеседование у {recruiter.display_name}")
        except discord.HTTPException as e:
            self.flying.pop((cand.guild.id, cand.id), None)
            log.warning("Перенос на собеседование: %s", e)
            return False
        db = self.bot.db
        rec = self.bot.get_cog("Recruit")
        gone = app and not db.one("SELECT 1 FROM applications WHERE id=? AND status IN ('new','taken','interview')", app["id"])
        if gone:  # пока переносили, кандидат отозвал заявку или её решили — закрытую не открываем и обзвоном не считаем
            app = None
        if rec and app:  # перенос на собеседование = обзвон в статистику рекрутёра
            rec.record(cand.guild, app["id"], recruiter.id, "interview")
        if app and not app["reviewer_id"]:
            db.q("UPDATE applications SET reviewer_id=?, status='interview' WHERE id=? AND status IN ('new','taken','interview')", recruiter.id, app["id"])
        elif app and app["status"] == "new":
            db.q("UPDATE applications SET status='interview' WHERE id=? AND status IN ('new','taken','interview')", app["id"])
        cards = self.bot.get_cog("Applications")
        if app and cards:  # на карточке в «заявках» — новый статус и рекрутёр, иначе заявку возьмёт кто-то ещё
            self.bot.spawn(cards.redraw(cand.guild, app["id"]))
        hr = self.bot.ch(cand.guild, "hr_chat") or self.bot.ch(cand.guild, "review")
        num = f" · заявка №{app['id']}" if app else " · заявка уже закрыта" if gone else ""
        if hr:  # вдогонку: сообщение кадрам не должно держать очередь
            self.bot.spawn(self.tell(hr, f"🔀 {cand.mention} перенесён на собеседование к {recruiter.mention} в {room.mention}{num}."))
        return True

    @staticmethod
    async def tell(ch, text):
        try:
            await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
        except livepanel.NET as e:
            log.info("Собеседования: кадрам не написал — %s", e)

    async def greet(self, member, app, reviewer):
        key = (member.guild.id, member.id)
        t = time.monotonic()
        if t - self.greeted.get(key, -10 ** 9) < GREET_COOLDOWN:
            return
        self.greeted[key] = t
        g = member.guild
        waiting = self.bot.ch(g, "waiting")
        name = member.display_name.split("[")[0].replace("_", " ").strip()
        if not app:
            text = (f"Здравствуйте, {name}! Чтобы пройти собеседование в семью {config.FAMILY_GEN}, "
                    "сначала подайте заявку в канале «подать заявку». После этого вас позовут.")
        else:
            hr = self.bot.ch(g, "hr_chat") or self.bot.ch(g, "review")
            who = reviewer.mention if reviewer else (self.bot.role(g, "recruiter").mention
                                                     if self.bot.role(g, "recruiter") else "")
            if hr:
                try:
                    await hr.send(f"🎤 {who} {member.mention} ждёт собеседования в {waiting.mention} "
                                  f"(заявка №{app['id']}). Зайди в свободную комнату собеседования — бот перенесёт "
                                  "кандидата сам.", allowed_mentions=discord.AllowedMentions(roles=True, users=True))
                except discord.HTTPException:
                    pass
            ahead = self.position(member)
            text = (f"Здравствуйте, {name}! Добро пожаловать к семье {config.FAMILY_GEN}. "
                    "Рекрутер уже получил уведомление. Как только он освободится, я перенесу вас на собеседование."
                    + (f" Перед вами в очереди: {ahead}." if ahead else " Вы первый в очереди."))
        text = self.bot.brand(g, text)
        music = self.bot.get_cog("Music")
        if music and waiting:
            await asyncio.sleep(1.5)
            if member.voice and member.voice.channel and member.voice.channel.id == waiting.id:
                await music.announce(g, [waiting.id], text=text)

    # ---------- события ----------
    async def on_candidate_waiting(self, member):
        g = member.guild
        app = self.app(member)
        if not app:
            self.bot.spawn(self.greet(member, None, None))  # голос — вне блокировки, чтобы не тормозить переносы
            return
        reviewer = g.get_member(app["reviewer_id"]) if app["reviewer_id"] else None
        rooms = self.rooms(g)
        if reviewer and reviewer.voice and reviewer.voice.channel in rooms and not self.busy(reviewer.voice.channel):
            if await self.move(member, reviewer.voice.channel, reviewer, app):
                return
        if not reviewer:
            room, rec = self.free_room(g)
            if room and await self.move(member, room, rec, app):
                return
        self.bot.spawn(self.greet(member, app, reviewer))

    async def on_staff_room(self, staff, room):
        """Привести к рекрутёру его кандидата (или первого свободного) из ожидания. → True, если перенесли."""
        gid = staff.guild.id
        waiting = self.bot.ch(staff.guild, "waiting")
        if not waiting or self.busy(room):
            return False
        gone = self.on_way(gid)
        queue = sorted((m for m in waiting.members if self.candidate(m) and m.id not in gone),
                       key=lambda m: self.queued.get((gid, m.id), 0))  # кто раньше пришёл
        mine, free = None, None
        for m in queue:
            a = self.app(m)
            if not a:
                continue
            if a["reviewer_id"] == staff.id:
                mine = (m, a)
                break
            if not a["reviewer_id"] and not free:
                free = (m, a)
        pick = mine or free
        return bool(pick) and await self.move(pick[0], room, staff, pick[1])

    async def next_up(self, guild, delay=0):
        """Пересмотреть очередь сервера: к каждому свободному рекрутёру в комнате — следующего из ожидания."""
        if delay:
            await asyncio.sleep(delay)
        async with self.locks[guild.id]:
            for room in self.rooms(guild):
                for s in [m for m in room.members if self.staff(m)]:
                    if await self.on_staff_room(s, room):
                        break

    def next_soon(self, guild, delay=NEXT_PAUSE):
        self.bot.spawn(self.next_up(guild, delay), name="interview-next")

    @commands.Cog.listener()
    async def on_ready(self):
        """После перезапуска: кто ждал — тот и ждёт."""
        for g in list(self.bot.home_guilds):
            waiting = self.bot.ch(g, "waiting")
            for m in waiting.members if waiting else []:
                self.queued.setdefault((g.id, m.id), time.monotonic())
            if waiting and waiting.members:
                self.next_soon(g)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.bot or before.channel == after.channel:
            return
        g = member.guild
        self.flying.pop((g.id, member.id), None)
        waiting = self.bot.ch(g, "waiting")
        if waiting and before.channel and before.channel.id == waiting.id:
            self.queued.pop((g.id, member.id), None)
        if before.channel and before.channel in self.rooms(g):  # кто-то вышел из комнаты — рекрутёр мог освободиться
            self.next_soon(g)
        if not after.channel:
            return
        came = bool(waiting) and after.channel.id == waiting.id and self.candidate(member)
        if came:
            self.queued.setdefault((g.id, member.id), time.monotonic())
        elif after.channel not in self.rooms(g) or not self.staff(member):
            return  # к собеседованиям отношения не имеет — и очереди не ждёт
        async with self.locks[g.id]:
            if came:
                await self.on_candidate_waiting(member)
            else:
                await self.on_staff_room(member, after.channel)


async def setup(bot):
    await bot.add_cog(Interviews(bot))
