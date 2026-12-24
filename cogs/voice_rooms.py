# -*- coding: utf-8 -*-
"""Личные голосовые комнаты: зашёл в «➕ Создать комнату» → своя комната с панелью в её чате; опустела → удалилась.

Панель — картинка и кнопки `vr:<действие>:<id канала>`: закрыть, скрыть, лимит, имя, пустить, выгнать, передать, удалить.
Кнопки, команды /комната и речь меняют комнату ОДНОЙ функцией — `VoiceRooms.act`; права канала считает core/rooms.py.
Закрытый стрим (`temp_voice.private`) — такая же комната, но сами в неё не заходят никогда: «Открыть» у него нет.
Здесь же временный доступ тем, кого перенесли в чужой войс (`voice_grants`), и слово на собрании."""
import asyncio
import logging
import math
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, panelart, rooms
from core.botcore import answer_after, guarded, safe_dm

bot_log = logging.getLogger("bot.voice_rooms")

# Перенесли в войс, куда человеку нельзя (друга семьи — в семейный): даём говорить, пока он там
GUEST_PERMS = dict(view_channel=True, connect=True, speak=True, stream=True, use_voice_activation=True)
GUEST_MIN = dict(view_channel=True, connect=True, speak=True)  # если у бота самого нет права на стрим
FLOOR_PERMS = dict(view_channel=True, connect=True, speak=True, use_voice_activation=True)  # слово на собрании
OURS = [GUEST_PERMS, GUEST_MIN, FLOOR_PERMS]  # личные права, которые ставит бот (их же и снимает)

PANEL_SEC = 4  # панель одной комнаты правим не чаще
NAME_MAX, NAME_SEC, NAME_WAIT = 2, 600, 6  # Discord: имя канала — 2 смены за 10 минут, дальше запрос «висит»
FACES = 8  # столько людей помещается на картинке — остальным аватарки не качаем
INVITES = 10  # сколько человек можно пустить за раз
YOUNG_SEC = 60  # комнату моложе минуты уборка не трогает: хозяина туда ещё переносят
TOLD_SEC = 600  # о том, что комнаты не создаются, руководству — не чаще
CATEGORY_MAX = 50  # больше каналов в одной категории Discord не даёт

SCHEMA = """
CREATE TABLE IF NOT EXISTS voice_grants(
    channel_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY(channel_id, user_id)
);
"""
S = discord.ButtonStyle
BUTTONS = {  # действие → (подпись, значок, цвет). Действие записано в самой кнопке: двойное «Закрыть» комнату не откроет
    "lock": ("Закрыть", "🔒", S.secondary), "unlock": ("Открыть", "🔓", S.success),
    "hide": ("Скрыть", "🙈", S.secondary), "show": ("Показать", "👀", S.success),
    "limit": ("Лимит", "👥", S.secondary), "name": ("Имя", "✏️", S.secondary),
    "allow": ("Пустить", "✅", S.primary), "kick": ("Выгнать", "👢", S.secondary),
    "give": ("Передать", "👑", S.secondary), "delete": ("Удалить", "🗑", S.danger),
    "sure": ("Да, удалить", "🗑", S.danger)}
SPEECH = ("lock", "unlock", "hide", "show", "limit", "name")  # что можно попросить словами
GO_IN = "❌ Зайди в свою личную комнату — тогда сделаю."


def needs_grant(member, channel, afk_id=None):
    """Человека перенесли туда, куда сам он зайти не мог, и говорить он там не может → выдать доступ.
    Сам зашёл (есть право входа), а говорить нельзя — значит, канал так задуман (AFK, «Мероприятие»): не трогаем.
    Тайм-аут (мут) и личный запрет на этот канал — наказание, его не обходим."""
    if member.bot or not isinstance(channel, discord.VoiceChannel):
        return False
    if afk_id and channel.id == afk_id or member.guild.afk_channel and channel.id == member.guild.afk_channel.id:
        return False
    if member.is_timed_out():
        return False
    own = channel.overwrites.get(member)
    if own is not None and (own.speak is False or own.connect is False):
        return False
    p = channel.permissions_for(member)
    return not p.speak and not (p.view_channel and p.connect)


# ---------- кнопки, списки и окно комнаты ----------
def view_of(*items):
    v = discord.ui.View(timeout=None)
    for i in items:
        v.add_item(i)
    return v


def room_view(cid, locked, hidden, private):
    first = ([] if private else ["unlock" if locked else "lock"]) + ["show" if hidden else "hide", "limit", "name"]
    return view_of(*[RoomButton(a, cid, row) for row, acts in enumerate((first, ("allow", "kick", "give", "delete"))) for a in acts])


def places(n):
    return f"{n} {panelart.plural(n, 'место', 'места', 'мест')}" if n else "Без лимита"


class RoomButton(discord.ui.DynamicItem[discord.ui.Button], template=rf"vr:(?P<a>{'|'.join(BUTTONS)}):(?P<id>\d+)"):
    """Кнопка панели комнаты. Живёт и после перезапуска, право проверяется на каждое нажатие."""

    def __init__(self, a, cid, row=None):
        label, emoji, style = BUTTONS[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"vr:{a}:{cid}", row=row))
        self.a, self.cid = a, int(cid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["id"])

    async def callback(self, inter: discord.Interaction):
        bot: Any = inter.client
        await bot.get_cog("VoiceRooms").press(inter, self.a, self.cid)


class RoomPick(discord.ui.DynamicItem[Any], template=r"vr:set_(?P<a>limit|allow|kick|give):(?P<id>\d+)"):
    """Список под кнопкой: сколько мест, кого пустить, кого выгнать, кому передать."""

    def __init__(self, a, cid, item):
        super().__init__(item)
        self.a, self.cid = a, int(cid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["id"], item)

    async def callback(self, inter: discord.Interaction):
        bot: Any = inter.client
        await bot.get_cog("VoiceRooms").pick(inter, self.a, self.cid, self.item.values)


class NameModal(discord.ui.Modal, title="Название комнаты"):
    name: Any = discord.ui.TextInput(label="Как назвать комнату", max_length=90)

    def __init__(self, cog, cid, now):
        super().__init__(timeout=600)
        self.cog, self.cid, self.name.default = cog, cid, now[:90]

    async def on_submit(self, inter: discord.Interaction):
        await answer_after(inter, self.cog.act(inter.guild, self.cid, inter.user, "name", self.name.value))


class Mem:
    """Что помним о комнате, пока она жива: очередь действий, таймер панели и когда меняли имя."""

    def __init__(self):
        self.lock, self.task, self.dirty = asyncio.Lock(), None, False
        self.renames: list[float] = []


class VoiceRooms(commands.Cog):
    room = app_commands.Group(name="комната", description="Управление личной голосовой комнатой",
                              default_permissions=discord.Permissions(manage_messages=True))  # участникам — панель

    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        livepanel.register("rooms", self.refresh_rooms)
        self.tidy.start()

    def cog_unload(self):
        self.tidy.cancel()

    # ---------- временный доступ: перенесли в чужой войс ----------
    async def grant(self, member, channel):
        """Перенесли в «чужой» войс → может говорить. Отметка в базе — чтобы снять доступ на выходе (и после
        перезапуска бота)."""
        bot = self.bot
        if not bot.is_family(member.guild) or not bot.feature(member.guild, "voice:moved"):
            return False
        afk, meet = bot.ch(member.guild, "afk"), bot.ch(member.guild, "meeting")
        if meet and channel.id == meet.id:
            return False  # на собрании слово даёт совет (/собрание слово), а не перенос
        if not needs_grant(member, channel, afk.id if afk else None):
            return False
        why = "Перенесли в войс — может говорить, пока он здесь"
        try:
            try:
                await channel.set_permissions(member, overwrite=discord.PermissionOverwrite(**GUEST_PERMS), reason=why)
            except discord.Forbidden:  # Discord не даёт выдать право, которого нет у самого бота
                await channel.set_permissions(member, overwrite=discord.PermissionOverwrite(**GUEST_MIN), reason=why)
        except discord.HTTPException as e:
            bot_log.warning("Доступ в войс %s для %s: %s", channel.id, member.id, e)
            return False
        bot.db.q("INSERT OR REPLACE INTO voice_grants(channel_id, guild_id, user_id, ts) VALUES(?,?,?,?)",
                 channel.id, member.guild.id, member.id, int(time.time()))
        return True

    async def revoke(self, guild, channel_id, user_id):
        """Снять выданный доступ (вышел из войса). Личные права, которые поставил не бот, не трогаем.
        Запись в базе живёт, пока права не сняты: Discord ответил ошибкой — доснимет tidy."""
        if guild is None:
            return
        ch = guild.get_channel(channel_id)
        who = next((t for t in ch.overwrites if t.id == user_id), None) if ch else None
        # права уже поменяли руками — оставляем как есть
        if who is not None and ch.overwrites[who].pair() in [discord.PermissionOverwrite(**p).pair() for p in OURS]:
            why = "Вышел из войса — временный доступ снят"
            try:
                if isinstance(who, discord.Object):  # ушёл с сервера: set_permissions берёт только участника
                    await ch.edit(overwrites={t: p for t, p in ch.overwrites.items() if t.id != user_id}, reason=why)
                else:
                    await ch.set_permissions(who, overwrite=None, reason=why)
            except discord.NotFound:
                bot_log.info("Доступ в войс %s: канала уже нет", channel_id)
            except discord.HTTPException as e:
                bot_log.warning("Снять доступ в войс %s для %s: %s", channel_id, user_id, e)
                return
        self.drop_grants(channel_id, user_id)

    def drop_grants(self, channel_id, *user_ids):
        for uid in user_ids:
            self.bot.db.q("DELETE FROM voice_grants WHERE channel_id=? AND user_id=?", channel_id, uid)

    # ---------- собрание: говорит совет, остальным — слово ----------
    async def give_floor(self, guild, member, by=None):
        """Дать слово на собрании. Действует, пока человек в войсе: вышел — снова без голоса. → текст ответа."""
        ch = self.bot.ch(guild, "meeting")
        if not ch:
            return "❌ Войса «📋 Собрание» на сервере нет — он появится после перезапуска бота."
        if not member or member.bot:
            return "❌ Кому дать слово?"
        if not (member.voice and member.voice.channel and member.voice.channel.id == ch.id):
            return f"❌ {member.mention} сейчас не на собрании — пусть зайдёт в {ch.mention}."
        if ch.permissions_for(member).speak:
            return f"🎙 {member.mention} и так может говорить."
        try:
            await ch.set_permissions(member, overwrite=discord.PermissionOverwrite(**FLOOR_PERMS),
                                     reason=f"Слово на собрании{f' — дал {by}' if by else ''}")
        except discord.HTTPException:
            return "❌ Не получилось — у бота нет прав на этот войс."
        self.bot.db.q("INSERT OR REPLACE INTO voice_grants(channel_id, guild_id, user_id, ts) VALUES(?,?,?,?)",
                      ch.id, guild.id, member.id, int(time.time()))
        return f"🎙 {member.mention} может говорить. Выйдет из войса — снова без голоса."

    async def take_floor(self, guild, member):
        ch = self.bot.ch(guild, "meeting")
        if not ch or not member:
            return "❌ Войса «📋 Собрание» на сервере нет."
        if not self.bot.db.one("SELECT 1 FROM voice_grants WHERE channel_id=? AND user_id=?", ch.id, member.id):
            return f"🔇 У {member.mention} нет слова от бота (если он из совета — он говорит по должности)."
        await self.revoke(guild, ch.id, member.id)
        return f"🔇 {member.mention} больше не говорит."

    async def quiet(self, guild):
        ch = self.bot.ch(guild, "meeting")
        if not ch:
            return "❌ Войса «📋 Собрание» на сервере нет."
        rows = self.bot.db.all("SELECT user_id FROM voice_grants WHERE channel_id=?", ch.id)
        for r in rows:
            await self.revoke(guild, ch.id, r["user_id"])
        return f"🤫 Тишина: слово забрано у {len(rows)}." if rows else "🤫 Слово и так ни у кого, кроме совета."

    def floor_list(self, guild):
        ch = self.bot.ch(guild, "meeting")
        if not ch:
            return "❌ Войса «📋 Собрание» на сервере нет."
        ids = [r["user_id"] for r in self.bot.db.all("SELECT user_id FROM voice_grants WHERE channel_id=?", ch.id)]
        here = len([m for m in ch.members if not m.bot])
        who = ", ".join(f"<@{u}>" for u in ids) or "ни у кого, кроме совета"
        return f"📋 На собрании: {here} чел. Слово: {who}."

    # ---------- комната: создать, удалить, забыть ----------
    def row(self, cid):
        """Личная комната в базе (хозяин, закрытый ли это стрим, где панель) или None."""
        return self.bot.db.one("SELECT * FROM temp_voice WHERE channel_id=?", cid)

    def mem(self, cid):
        return self.__dict__.setdefault("mems", {}).setdefault(cid, Mem())

    async def create_room(self, member, private=False):
        """private — закрытый стрим: семья видит комнату, но зайти сама не может; хозяин пускает кого хочет
        (кнопка «Пустить»), руководство может перенести — перенесённый говорить сможет."""
        bot, guild = self.bot, member.guild
        category = bot.ch(guild, "temp_cat")
        if not category:
            return await self.no_room(member, "на сервере нет категории личных комнат")
        if len(category.channels) >= CATEGORY_MAX:
            return await self.no_room(member, f"в категории уже {CATEGORY_MAX} каналов, больше Discord не разрешает")
        r = rooms.Rights(guild, category.overwrites, member.id, private)
        r.own(member)
        r.keep_bot()
        if private:
            r.close("connect", [])
        name = rooms.full_name(f"Стрим · {member.display_name}" if private else member.display_name, private)
        try:
            ch = await guild.create_voice_channel(name, category=category, overwrites=r.ow, bitrate=int(guild.bitrate_limit))
        except discord.HTTPException as e:
            why = "боту не хватает прав" if isinstance(e, discord.Forbidden) else f"Discord ответил ошибкой ({str(e)[:120]})"
            return await self.no_room(member, why)
        bot.db.q("INSERT OR REPLACE INTO temp_voice(channel_id, guild_id, owner_id, private) VALUES(?,?,?,?)", ch.id, guild.id,
                 member.id, int(private))
        try:
            await member.move_to(ch)
        except discord.HTTPException:  # вышел, пока комната создавалась
            await self.remove(ch, "Хозяин не дождался комнаты")
            return
        self.poke(ch.id)

    async def no_room(self, member, why):
        """Комната не создалась: сказать человеку, а руководству — в журнал."""
        g, told = member.guild, self.__dict__.setdefault("told", {})
        bot_log.warning("Личная комната на %s не создалась: %s", g.id, why)
        text = f"❌ Не вышло создать тебе комнату: {why}. Руководству я уже написал."
        vc = member.voice.channel if member.voice else None
        if not await safe_dm(member, text) and vc is not None:  # личка закрыта — в чат войса, где он ждёт
            try:
                await vc.send(f"{member.mention}, {text}", delete_after=120)
            except discord.HTTPException as e:
                bot_log.info("Сказать о комнате некуда: %s", e)
        if time.time() - told.get(g.id, 0) > TOLD_SEC:
            told[g.id] = time.time()
            await self.bot.log(g, f"⚠️ Личная комната для {member.mention} не создалась: {why}.")

    def forget(self, guild, cid):
        """Комнаты больше нет — забыть всё, что о ней помнили."""
        self.bot.db.q("DELETE FROM temp_voice WHERE channel_id=?", cid)
        self.bot.db.q("DELETE FROM voice_grants WHERE channel_id=?", cid)
        self.__dict__.setdefault("mems", {}).pop(cid, None)
        livepanel.forget(guild, f"room:{cid}")

    async def remove(self, ch, reason):
        """Удалить комнату. Не вышло — запись остаётся, и tidy попробует ещё раз."""
        try:
            await ch.delete(reason=reason[:500])
        except discord.NotFound:
            bot_log.info("Комнаты %s уже нет", ch.id)
        except discord.HTTPException as e:
            bot_log.warning("Личная комната %s не удалилась: %s", ch.id, e)
            return False
        self.forget(ch.guild, ch.id)
        return True

    async def maybe_delete(self, channel):
        if channel and not channel.members and self.row(channel.id):
            await self.remove(channel, "Личная комната опустела")

    @tasks.loop(minutes=10)
    @guarded
    async def tidy(self):
        """Что не вышло сразу: снять временный доступ тех, кто ушёл, и удалить опустевшие комнаты."""
        await self.sweep()

    @tidy.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(600)  # первый проход делает on_ready

    async def sweep(self):
        for r in self.bot.db.all("SELECT channel_id, guild_id, user_id FROM voice_grants"):
            g = self.bot.get_guild(r["guild_id"])
            if g is None or g.unavailable:
                continue  # сервер временно недоступен: кто где сидит, неизвестно
            m = g.get_member(r["user_id"])
            if not (m and m.voice and m.voice.channel and m.voice.channel.id == r["channel_id"]):
                await self.revoke(g, r["channel_id"], r["user_id"])
        for r in self.bot.db.all("SELECT channel_id, guild_id FROM temp_voice"):
            g = self.bot.get_guild(r["guild_id"])
            if g is None or g.unavailable:
                continue
            ch = g.get_channel(r["channel_id"])
            if ch is None:
                self.forget(g, r["channel_id"])
            elif (discord.utils.utcnow() - ch.created_at).total_seconds() > YOUNG_SEC:
                await self.maybe_delete(ch)

    # ---------- комната: все действия ----------
    def lead(self, guild):
        """Роли руководства: скрытую комнату они видят."""
        return self.bot.role_ids(guild, config.LEAD)

    def shut(self, ch, name):
        return rooms.shut(ch, name, self.lead(ch.guild))

    def may_own(self, member):
        """Может ли человек быть хозяином комнаты: семья, друзья семьи и те, кому открыт канал «Создать комнату»."""
        door = self.bot.ch(member.guild, "creator") if isinstance(member, discord.Member) else None
        return bool(self.bot.has(member, config.FAMILY_PLUS)) or door is not None and door.permissions_for(member).connect

    def settle(self, ch, row):
        """Комната старше колонки private: закрытый стрим узнаём по красному кружку в имени или по личному праву стримить."""
        if row is not None and row["private"] is None and ch is not None:
            private = ch.name.startswith("🔴") or ch.overwrites_for(discord.Object(row["owner_id"])).stream is True
            self.bot.db.q("UPDATE temp_voice SET private=? WHERE channel_id=?", int(private), ch.id)

    def refusal(self, guild, cid, by):
        """Почему этому человеку нельзя (текст) или None. Проверяется на каждое нажатие, окно, команду и просьбу."""
        row = self.row(cid)
        if guild is None or row is None or guild.get_channel(cid) is None:
            return "❌ Этой комнаты уже нет."
        if not self.bot.has(by, config.LEAD) and (row["owner_id"] != by.id or not self.may_own(by)):  # исключили из семьи — уже не хозяин
            return "⛔ Это не твоя комната: ей управляют хозяин и руководство."
        return None

    async def act(self, guild, cid, by, op, value=None):
        """Единственное место, где меняется личная комната: сюда ведут кнопки, команды /комната и речь. → текст ответа.
        op: lock · unlock · hide · show · limit (число) · name (текст) · allow, kick (люди) · give (человек) · delete."""
        no = self.refusal(guild, cid, by)
        if no:
            return no
        async with self.mem(cid).lock:
            no = self.refusal(guild, cid, by)  # пока ждали очереди, комнату могли удалить или передать
            if no:
                return no
            ch = guild.get_channel(cid)
            self.settle(ch, self.row(cid))
            try:
                text = await getattr(self, f"do_{op}")(ch, self.row(cid), by, value)
            except discord.NotFound:
                return "❌ Этой комнаты уже нет."
            except discord.Forbidden:
                return "❌ Discord не дал: боту не хватает прав на эту комнату."
            except discord.HTTPException as e:
                bot_log.warning("Комната %s, %s: %s", cid, op, e)
                return "❌ Discord ответил ошибкой — попробуй ещё раз."
        if self.row(cid):
            self.poke(cid)
        return text

    async def rights(self, ch, row):
        """Права комнаты — свежие, прямо из Discord: память бота отстаёт, и два нажатия подряд затёрли бы друг друга."""
        fresh = await ch.guild.fetch_channel(ch.id)
        return rooms.Rights(ch.guild, fresh.overwrites, row["owner_id"], bool(row["private"]), self.lead(ch.guild))

    @staticmethod
    async def save(ch, r, by, what):
        await ch.edit(overwrites=r.ow, reason=f"Личная комната: {what} ({by})"[:500])

    @staticmethod
    def people(guild, value):
        """Кого выбрали (участники или их номера) → те, кто есть на сервере."""
        ids = [int(getattr(v, "id", v)) for v in (value if isinstance(value, (list, tuple)) else [value]) if v]
        return [m for m in (guild.get_member(i) for i in dict.fromkeys(ids)) if m is not None]

    async def do_lock(self, ch, row, by, _):
        if row["private"]:
            return "🔒 Стрим и так закрыт: сами сюда не заходят."
        r = await self.rights(ch, row)
        r.close("connect", ch.members)
        await self.save(ch, r, by, "закрыть")
        return "🔒 Закрыл: новые не зайдут. Кто сейчас внутри, сможет вернуться."

    async def do_unlock(self, ch, row, by, _):
        if row["private"]:
            return ("🔴 Это закрытый стрим: сюда заходят только те, кого ты пустил. Нужна обычная комната — "
                    "зайди в «➕ Создать комнату».")
        if not await self._reopen(ch, row, by, "connect", "открыть"):
            return "❌ Не нашёл категорию личных комнат — не знаю, кому открывать. Скажи руководству."
        return "🔓 Открыл." + (" Но комнаты не видно в списке: нажми «Показать»." if self.shut(ch, "view_channel") else "")

    async def do_hide(self, ch, row, by, _):
        r = await self.rights(ch, row)
        r.close("view_channel", ch.members)
        await self.save(ch, r, by, "скрыть")
        return "🙈 Спрятал: комнату видят только те, кто внутри, те, кого ты пустил, и руководство."

    async def do_show(self, ch, row, by, _):
        if not await self._reopen(ch, row, by, "view_channel", "показать"):
            return "❌ Не нашёл категорию личных комнат — не знаю, кому показывать. Скажи руководству."
        return "👀 Комнату снова видно в списке." + (" Вход закрыт, как и был." if self.shut(ch, "connect") else "")

    async def _reopen(self, ch, row, by, name, what):
        """Вернуть ролям право, как у категории: кому личные комнаты открыты, решает она."""
        base = ch.category or self.bot.ch(ch.guild, "temp_cat")
        if base is None:
            return False
        r = await self.rights(ch, row)
        granted = [x["user_id"] for x in self.bot.db.all("SELECT user_id FROM voice_grants WHERE channel_id=?", ch.id)]
        r.reopen(name, base.overwrites, granted)
        await self.save(ch, r, by, what)
        return True

    async def do_limit(self, ch, row, by, value):
        try:
            n = max(0, min(99, int(float(str(value or 0).replace(",", ".")))))
        except (ValueError, OverflowError):
            return "❌ Сколько мест? Число от 0 до 99, 0 — без лимита."
        await ch.edit(user_limit=n, reason=f"Личная комната: лимит ({by})"[:500])
        return f"👥 Теперь: {places(n).lower()}."

    async def do_name(self, ch, row, by, value):
        name = rooms.full_name(value, row["private"])
        if not rooms.bare_name(name):
            return "❌ Как назвать комнату?"
        if name == ch.name:
            return "✅ Она уже так называется."
        m, now = self.mem(ch.id), time.time()
        m.renames = [t for t in m.renames if now - t < NAME_SEC]
        if len(m.renames) >= NAME_MAX:
            left = math.ceil((m.renames[0] + NAME_SEC - now) / 60)
            return f"⏳ Discord разрешает менять имя 2 раза за 10 минут. Попробуй через {left} мин."
        try:  # имя могли менять и руками: тогда Discord просит подождать минуты — столько не ждём
            await asyncio.wait_for(ch.edit(name=name, reason=f"Личная комната: имя ({by})"[:500]), NAME_WAIT)
        except asyncio.TimeoutError:
            return "⏳ Discord разрешает менять имя 2 раза за 10 минут — попробуй позже."
        m.renames.append(now)
        return f"✏️ Теперь комната называется «{rooms.bare_name(name)}»."

    async def do_allow(self, ch, row, by, value):
        who = [m for m in self.people(ch.guild, value) if not m.bot and m.id != row["owner_id"]][:INVITES]
        if not who:
            return "❌ Кого пустить? Выбери людей — ботов и хозяина пускать не нужно."
        r = await self.rights(ch, row)
        r.let_in(who)
        await self.save(ch, r, by, "пустить")
        self.drop_grants(ch.id, *[m.id for m in who])  # доступ теперь от хозяина, а не «пока перенесли» — на выходе не снимаем
        return f"✅ Могут зайти в {ch.mention}: {self.names(who)}."

    async def do_kick(self, ch, row, by, value):
        who = self.people(ch.guild, value)
        if any(m.id == row["owner_id"] for m in who):
            return "❌ Это хозяин комнаты. Сначала передай её другому."
        who = [m for m in who if m != ch.guild.me]
        if not who:
            return "❌ Кого выгнать? (Меня — словами: «Швейцар, выйди».)"
        r = await self.rights(ch, row)
        r.ban(who)
        await self.save(ch, r, by, "выгнать")
        self.drop_grants(ch.id, *[m.id for m in who])
        stuck = []
        for m in who:
            if m in ch.members:
                try:
                    await m.move_to(None, reason=f"Выгнал из личной комнаты {by}"[:500])
                except discord.HTTPException as e:
                    bot_log.info("Отключить %s из комнаты %s: %s", m.id, ch.id, e)
                    if m in ch.members:
                        stuck.append(m)
        return f"👢 Сюда больше не зайдут: {self.names(who)}." + (
            f" Отключить не вышло: {self.names(stuck)} — у бота нет права переносить людей." if stuck else "")

    async def do_give(self, ch, row, by, value):
        new = next(iter(self.people(ch.guild, value)), None)
        if new is None or new.bot:
            return "❌ Кому передать? Выбери человека из комнаты."
        if new.id == row["owner_id"]:
            return "👑 Это и так хозяин комнаты."
        if new not in ch.members:
            return "❌ Передать можно тому, кто сейчас в комнате."
        if not self.may_own(new):
            return "❌ Передать можно только тому, кто в семье или друг семьи."
        r = await self.rights(ch, row)
        r.pass_to(new, ch.members)
        await self.save(ch, r, by, "новый хозяин")
        self.bot.db.q("UPDATE temp_voice SET owner_id=? WHERE channel_id=?", new.id, ch.id)
        self.drop_grants(ch.id, new.id)
        try:
            await ch.send(f"👑 {new.mention}, теперь это твоя комната — управляй кнопками на панели.")
        except discord.HTTPException as e:
            bot_log.info("Новому хозяину комнаты %s не написал: %s", ch.id, e)
        return f"👑 Комната теперь у {new.mention}."

    async def do_delete(self, ch, row, by, _):
        return "🗑 Комнаты больше нет." if await self.remove(ch, f"Удалил {by}") else \
            "❌ Не вышло удалить комнату: Discord не дал. Попробуй ещё раз."

    @staticmethod
    def names(people):
        return ", ".join(m.mention for m in people)

    async def room_speech(self, member, op, value=None):
        """Речь: «закрой мою комнату», «лимит 3», «назови комнату Кухня 2». → текст ответа."""
        vc = member.voice.channel if member.voice else None
        if vc is None or not self.row(vc.id):
            return GO_IN
        if op not in SPEECH:
            return "❌ Что сделать с комнатой: закрыть, открыть, скрыть, показать, поменять лимит или имя?"
        return await self.act(member.guild, vc.id, member, op, value)

    # ---------- комната: панель ----------
    def poke(self, cid):
        """Комната изменилась: панель правим сразу, а дальше — не чаще раза в PANEL_SEC (на комнату — одна задача)."""
        m = self.mem(cid)
        m.dirty = True
        if m.task is None or m.task.done():
            m.task = self.bot.spawn(self._draw(cid, m), name="room-panel")

    async def _draw(self, cid, m):
        while m.dirty:
            m.dirty = False
            if await self.show_panel(cid):
                await asyncio.sleep(PANEL_SEC)

    async def refresh_rooms(self, guild):
        """Раз в полчаса (cogs/livepanels.py): вдруг какое-то событие потерялось."""
        for r in self.bot.db.all("SELECT channel_id FROM temp_voice WHERE guild_id=?", guild.id):
            self.poke(r["channel_id"])

    async def show_panel(self, cid):
        """Поставить панель в чат комнаты или поправить её. → True, если что-то отправляли."""
        ch, row = self.bot.get_channel(cid), self.row(cid)
        if ch is None or row is None:
            return False
        inside = sorted(ch.members, key=lambda m: (m.id != row["owner_id"], m.bot))  # хозяин первым, боты в конце
        guild, key = ch.guild, f"room:{cid}"
        pic = livepanel.on(self.bot, guild) and ch.permissions_for(guild.me).attach_files
        faces = await livepanel.avatars(inside[:FACES]) if pic else {}
        row = self.row(cid)  # пока качали аватарки, комнату могли удалить или передать
        if row is None or row["panel_id"] == 0 or (not row["panel_id"] and not inside):
            return False  # панель удалили руками — новая будет после перезапуска; никого нет — поставим, когда зайдут
        owner, private = guild.get_member(row["owner_id"]), bool(row["private"])
        data = {"name": ch.name, "owner": owner.display_name if owner else "ушёл с сервера", "private": private,
                "people": [(m.display_name, faces.get(m.id), "хозяин" if m.id == row["owner_id"] else "бот" if m.bot else None)
                           for m in inside],
                "limit": ch.user_limit, "locked": self.shut(ch, "connect"), "hidden": self.shut(ch, "view_channel"),
                "bitrate": ch.bitrate // 1000}
        if livepanel.same(guild, key, {**data, "id": row["owner_id"], "pic": pic, "style": livepanel.style(self.bot, guild, "room")}) and row["panel_id"]:
            return False
        jpg = await livepanel.picture(self.bot, guild, panelart.room, data, "room") if pic else None
        kw = {"content": f"<@{row['owner_id']}>, это твой закрытый стрим." if private else f"<@{row['owner_id']}>, это твоя комната.",
              "embed": self.room_embed(ch, row, data, inside, bool(jpg)),
              "view": room_view(cid, data["locked"], data["hidden"], private)}
        try:
            if row["panel_id"]:
                await ch.get_partial_message(row["panel_id"]).edit(**livepanel.attach(kw, jpg, edit=True))
            else:
                msg = await ch.send(**livepanel.attach(kw, jpg))
                self.bot.db.q("UPDATE temp_voice SET panel_id=? WHERE channel_id=?", msg.id, cid)
        except discord.NotFound:  # панель удалили руками (или уже нет самой комнаты)
            self.bot.db.q("UPDATE temp_voice SET panel_id=0 WHERE channel_id=?", cid)
            livepanel.forget(guild, key)
        except livepanel.NET as e:  # и обрыв связи: иначе решим, что новое состояние уже на панели
            livepanel.forget(guild, key)
            bot_log.warning("Панель комнаты %s: %s", cid, e)
        return True

    def room_embed(self, ch, row, data, inside, pic):
        """Под картинкой — только что делают кнопки; нет картинки — ещё и состояние комнаты словами."""
        lines, private = [], data["private"]
        if not pic:
            n, limit = len(inside), data["limit"]
            lines += [f"**Хозяин:** <@{row['owner_id']}>",
                      f"**Вход:** {'закрыт' if data['locked'] else 'открыт'} · **Мест:** {f'{n} из {limit}' if limit else 'без лимита'} · "
                      f"**Видят:** {'только свои и руководство' if data['hidden'] else 'все'} · **Звук:** {data['bitrate']} кбит/с",
                      f"**Сейчас в комнате:** {self.names(inside[:30]) or 'пока никого'}" + (f" и ещё {n - 30}" if n > 30 else ""), ""]
        if private:
            lines.append("Сами сюда никто не зайдёт — пусти, кого хочешь. Перенести сюда человека может и руководство.")
        else:
            lines.append("🔓 **Открыть** — снова сможет зайти любой из семьи." if data["locked"] else
                         "🔒 **Закрыть** — новые не зайдут, а кто внутри, сможет вернуться.")
        lines += ["👀 **Показать** — комната вернётся в список каналов." if data["hidden"] else
                  "🙈 **Скрыть** — комнаты не видно в списке каналов.",
                  f"✅ **Пустить** — эти люди зайдут {'в любой момент' if private else 'и в закрытую, и в скрытую'}.",
                  "👢 **Выгнать** — человек выйдет и сам уже не вернётся."]
        if not pic:
            lines.append("Все выйдут — комната удалится сама.")
        title = None if pic else "🔴 Закрытый стрим" if private else "🔊 Личная комната"
        return self.bot.embed(title, "\n".join(lines), config.COLOR, ch.guild)

    async def press(self, inter, a, cid):
        """Нажали кнопку панели: переключатели — сразу, для остального — окно или список, видный только нажавшему."""
        guild, by = inter.guild, inter.user
        no = self.refusal(guild, cid, by)
        if no:
            return await inter.response.send_message(no, ephemeral=True)
        if a in ("lock", "unlock", "hide", "show"):
            return await answer_after(inter, self.act(guild, cid, by, a))
        ch, row = guild.get_channel(cid), self.row(cid)
        if a == "name":
            return await inter.response.send_modal(NameModal(self, cid, rooms.bare_name(ch.name)))
        if a == "sure":  # ответ — до удаления: он сам лежит в чате этой комнаты
            await inter.response.edit_message(content="🗑 Удаляю комнату…", view=None)
            text = await self.act(guild, cid, by, "delete")
            if self.row(cid):
                await inter.followup.send(text, ephemeral=True)
            return
        text, item = self.ask(a, ch, row, by)
        await inter.response.send_message(text, ephemeral=True, view=view_of(item) if item else discord.utils.MISSING)

    @staticmethod
    def ask(a, ch, row, by):
        """Вопрос под кнопкой: (текст, список или кнопка; None — выбирать не из кого)."""
        cid, custom = ch.id, f"vr:set_{a}:{ch.id}"
        if a == "delete":
            return f"🗑 Удалить «{rooms.bare_name(ch.name)}»? Всех, кто внутри, отключит от войса.", RoomButton("sure", cid)
        if a == "limit":
            opts = [discord.SelectOption(label=places(n), value=str(n), default=n == ch.user_limit) for n in rooms.LIMITS]
            return (f"👥 Сколько человек пускать? Сейчас: {places(ch.user_limit).lower()}.",
                    RoomPick(a, cid, discord.ui.Select(placeholder="Выбери лимит", options=opts, custom_id=custom)))
        if a == "allow":
            return (f"✅ Кого пустить? До {INVITES} человек: они увидят комнату и зайдут, даже если она закрыта.",
                    RoomPick(a, cid, discord.ui.UserSelect(placeholder="Выбери людей", max_values=INVITES, custom_id=custom)))
        me = ch.guild.me
        who = [m for m in ch.members if m.id != row["owner_id"] and m != me and not (a == "give" and m.bot)
               and not (a == "kick" and m.id == by.id)][:25]
        if not who:
            return ("👢 Выгонять некого." if a == "kick" else "👑 Передать некому: в комнате больше никого."), None
        opts = [discord.SelectOption(label=m.display_name[:100], value=str(m.id), description="бот" if m.bot else None) for m in who]
        text, top = ("👢 Кого выгнать? Обратно они сами уже не зайдут.", len(who)) if a == "kick" else \
            ("👑 Кому передать комнату? Управлять ей будет он.", 1)
        return text, RoomPick(a, cid, discord.ui.Select(placeholder="Кто сейчас в комнате", options=opts, max_values=top, custom_id=custom))

    async def pick(self, inter, a, cid, values):
        """Выбрали в списке под кнопкой — ответ встаёт на место списка."""
        await inter.response.defer()
        text = await self.act(inter.guild, cid, inter.user, a, values[0] if a == "limit" and values else values)
        try:
            await inter.edit_original_response(content=text[:1900], view=None)
        except discord.HTTPException as e:
            bot_log.info("Ответ в комнате %s не дошёл: %s", cid, e)

    # ---------- события ----------
    @commands.Cog.listener()
    async def on_ready(self):
        await self.sweep()  # кто вышел и какие комнаты опустели, пока бот лежал
        for r in self.bot.db.all("SELECT channel_id FROM temp_voice"):
            ch = self.bot.get_channel(r["channel_id"])
            if ch is not None:
                await self.revive(ch)

    async def revive(self, ch):
        """После перезапуска у живой комнаты должна быть панель — и у той, что появилась до этого обновления."""
        db, row, cid = self.bot.db, self.row(ch.id), ch.id
        if row is None:
            return
        self.settle(ch, row)
        if row["panel_id"]:
            try:
                await ch.fetch_message(row["panel_id"])
            except discord.NotFound:
                db.q("UPDATE temp_voice SET panel_id=NULL WHERE channel_id=?", cid)
            except discord.HTTPException as e:
                bot_log.info("Панель комнаты %s не проверил: %s", cid, e)
        else:
            db.q("UPDATE temp_voice SET panel_id=NULL WHERE channel_id=?", cid)
        self.poke(cid)

    @commands.Cog.listener()
    async def on_family_event(self, guild, kind, data):
        """Хозяина исключили из семьи — комната переходит к тому из своих, кто внутри; некому — удаляем."""
        gone = data.get("member")
        if kind != "expelled" or gone is None:
            return
        for r in self.bot.db.all("SELECT channel_id FROM temp_voice WHERE guild_id=? AND owner_id=?", guild.id, gone.id):
            ch = guild.get_channel(r["channel_id"])
            if ch is None:
                self.forget(guild, r["channel_id"])
                continue
            async with self.mem(ch.id).lock:
                row = self.row(ch.id)
                if row is None or row["owner_id"] != gone.id or self.may_own(gone):
                    continue
                new = next((m for m in ch.members if not m.bot and m.id != gone.id and self.may_own(m)), None)
                try:
                    if new is None:
                        await self.remove(ch, "Хозяина исключили из семьи")
                        continue
                    self.settle(ch, row)
                    p = await self.rights(ch, self.row(ch.id))
                    p.pass_to(new, [m for m in ch.members if m.id != gone.id])
                    await self.save(ch, p, guild.me, "хозяина исключили из семьи")
                except livepanel.NET as e:
                    bot_log.warning("Комната %s исключённого: %s", ch.id, e)
                    continue
                self.bot.db.q("UPDATE temp_voice SET owner_id=? WHERE channel_id=?", new.id, ch.id)
                self.drop_grants(ch.id, new.id)
            self.poke(ch.id)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        if isinstance(after, discord.VoiceChannel) and self.row(after.id):
            self.poke(after.id)  # поменяли и руками — панель не должна врать

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if isinstance(channel, discord.VoiceChannel):
            self.forget(channel.guild, channel.id)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if before.channel == after.channel:
            return
        if before.channel and self.bot.db.one("SELECT 1 FROM voice_grants WHERE channel_id=? AND user_id=?",
                                              before.channel.id, member.id):
            await self.revoke(member.guild, before.channel.id, member.id)
        if after.channel:
            await self.grant(member, after.channel)
        creator = self.bot.ch(member.guild, "creator")
        if not member.bot and after.channel and creator and after.channel.id == creator.id:
            await self.create_room(member)
        stream = self.bot.ch(member.guild, "stream_creator")
        if not member.bot and after.channel and stream and after.channel.id == stream.id:
            await self.create_room(member, private=True)
        if before.channel:
            await self.maybe_delete(before.channel)  # и когда последним вышел бот (музыка) — тоже удаляем
        for ch in (before.channel, after.channel):
            if ch is not None and self.row(ch.id):
                self.poke(ch.id)

    # ---------- команды /комната ----------
    async def cmd(self, inter, op, value=None):
        """Команда делает то же, что кнопка панели, с комнатой, в которой человек сидит."""
        vc = inter.user.voice.channel if inter.user.voice else None
        if vc is None or not self.row(vc.id):
            return await inter.response.send_message(GO_IN, ephemeral=True)
        await answer_after(inter, self.act(inter.guild, vc.id, inter.user, op, value))

    @room.command(name="имя", description="Переименовать комнату")
    @app_commands.rename(name="название")
    async def r_name(self, inter: discord.Interaction, name: app_commands.Range[str, 1, 90]):
        await self.cmd(inter, "name", name)

    @room.command(name="лимит", description="Ограничить число мест (0 — без лимита)")
    @app_commands.rename(limit="мест")
    async def r_limit(self, inter: discord.Interaction, limit: app_commands.Range[int, 0, 99]):
        await self.cmd(inter, "limit", limit)

    @room.command(name="закрыть", description="Закрыть комнату — больше никто не зайдёт")
    async def r_lock(self, inter: discord.Interaction):
        await self.cmd(inter, "lock")

    @room.command(name="открыть", description="Открыть комнату")
    async def r_unlock(self, inter: discord.Interaction):
        await self.cmd(inter, "unlock")

    @room.command(name="выгнать", description="Выгнать и запретить вход")
    @app_commands.rename(member="участник")
    async def r_kick(self, inter: discord.Interaction, member: discord.Member):
        await self.cmd(inter, "kick", member)

    @room.command(name="пустить", description="Пустить человека в закрытую комнату (стрим): зайти и говорить")
    @app_commands.rename(member="участник")
    async def r_allow(self, inter: discord.Interaction, member: discord.Member):
        await self.cmd(inter, "allow", member)

    @room.command(name="передать", description="Передать комнату тому, кто сейчас в ней")
    @app_commands.rename(member="участник")
    async def r_transfer(self, inter: discord.Interaction, member: discord.Member):
        await self.cmd(inter, "give", member)

    # ---------- команды /собрание ----------
    meet = app_commands.Group(name="собрание", description="Войс «Собрание»: говорит совет, остальным — слово",
                              default_permissions=discord.Permissions(manage_messages=True), guild_only=True)

    async def _lead(self, inter):
        if self.bot.has(inter.user, config.LEAD):
            return True
        await inter.response.send_message("⛔ Слово на собрании даёт совет семьи.", ephemeral=True)
        return False

    @meet.command(name="слово", description="Дать человеку слово на собрании (пока он в войсе)")
    @app_commands.rename(member="участник")
    async def m_give(self, inter: discord.Interaction, member: discord.Member):
        if await self._lead(inter):
            await answer_after(inter, self.give_floor(inter.guild, member, inter.user))

    @meet.command(name="забрать", description="Забрать слово у человека на собрании")
    @app_commands.rename(member="участник")
    async def m_take(self, inter: discord.Interaction, member: discord.Member):
        if await self._lead(inter):
            await answer_after(inter, self.take_floor(inter.guild, member))

    @meet.command(name="тишина", description="Забрать слово у всех, кроме совета")
    async def m_quiet(self, inter: discord.Interaction):
        if await self._lead(inter):
            await answer_after(inter, self.quiet(inter.guild))

    @meet.command(name="запись", description="Включить или выключить протокол (запись и расшифровку) в твоём войсе")
    async def m_rec(self, inter: discord.Interaction):
        if not await self._lead(inter):
            return
        jar = self.bot.get_cog("Jarvis")
        if not jar:
            return await inter.response.send_message("❌ Голосовой модуль не загружен.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        li = jar.listeners.get(inter.guild.id)
        if li and li.minutes is not None or jar.resumable(inter.guild):  # прервалась, а вернуться не успел — тоже выключаем
            msg = await jar.minutes_stop(inter.guild, inter.user)
        else:
            meet = self.bot.ch(inter.guild, "meeting")
            here = inter.user.voice.channel if inter.user.voice else None
            msg = await jar.minutes_start(inter.guild, inter.user, auto=bool(meet and here and here.id == meet.id))
        await inter.followup.send(msg[:1900], ephemeral=True)

    @meet.command(name="отчёт", description="Прислать мне отчёт последнего собрания (или закрыть зависшую запись)")
    async def m_report(self, inter: discord.Interaction):
        if not await self._lead(inter):
            return
        jar = self.bot.get_cog("Jarvis")
        if not jar:
            return await inter.response.send_message("❌ Голосовой модуль не загружен.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        await inter.followup.send((await jar.last_report(inter.guild, inter.user))[:1900], ephemeral=True)

    @meet.command(name="кто", description="Кто сейчас на собрании со словом")
    async def m_who(self, inter: discord.Interaction):
        if await self._lead(inter):
            await inter.response.send_message(self.floor_list(inter.guild), ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(RoomButton, RoomPick)
    await bot.add_cog(VoiceRooms(bot))
