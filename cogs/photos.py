# -*- coding: utf-8 -*-
"""Общее фото семьи: каждый кидает в канал скриншот своего персонажа, а бот не отстаёт от тех, кто ещё не скинул.

В канале «📸・общее-фото» один список: кто скинул, пропадает из него сам (правка никого не зовёт). Раз в `photo_hours` часов список встаёт
вниз заново и отмечает каждого, кто в нём остался; ночью (QUIET) — нет. Кто в отпуске, того нет ни в списке, ни в напоминаниях. Скинули
все или руководство закончило сбор (`photo:done`: all · stop) — больше никого не зовём. Сами фото не храним, только номер сообщения.
Действие `events:photo`, по умолчанию ВЫКЛ; у главного сервера включается само один раз (`photo:init`)."""
import asyncio
import contextlib
import datetime as dt
import logging
import time

import discord
from discord.ext import commands, tasks

from core import config, family, layout, livepanel, quest
from core.botcore import guarded
from core.parse import MSK

log = logging.getLogger("family-bot.photos")

KEY, FEATURE = "photo", "events:photo"
FIXERS = [*config.LEAD, "senior"]  # кому работают кнопки под списком
QUIET = (2, 9)     # с двух ночи до девяти утра (МСК) никого не отмечаем
AGAIN = 600        # «Напомнить сейчас» — не чаще раза в 10 минут
BURIED = 12        # столько сообщений под списком — ставим его вниз заново, никого не отмечая
SCAN = 1000        # сколько сообщений канала перечитываем в поисках пропущенных фото
RETRY = 600        # Discord отказал — пробуем снова через 10 минут
LIMIT = 1950       # длиннее сообщение Discord не примет
IMAGES = (".png", ".jpg", ".jpeg", ".jfif", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif")
NOBODY = discord.AllowedMentions.none()
TITLE = "# 📸 Общее фото семьи\n"

SCHEMA = """
CREATE TABLE IF NOT EXISTS family_photos(guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
    by_id INTEGER, ts INTEGER NOT NULL, PRIMARY KEY(guild_id, user_id));
"""  # message_id 0 — фото нет, засчитало руководство (by_id — кто)


def now():
    return int(time.time())


def has_photo(message):
    """Есть ли в сообщении картинка: приложена, переслана или дана ссылкой."""
    files = [*message.attachments, *(a for s in message.message_snapshots for a in s.attachments)]
    return any((a.content_type or "").startswith("image/") or a.filename.lower().endswith(IMAGES) for a in files) \
        or any(e.type == "image" for e in message.embeds)


def pages(head, names):
    """Заголовок и упоминания — по сообщениям: длинный список в одно не влезет."""
    out = [head]
    for n in names:
        if len(out[-1]) + len(n) + 1 > LIMIT:
            out.append("")
        out[-1] += n if not out[-1] or out[-1].endswith("\n") else " " + n
    return out


def texts(got, wait, rest, state, hours):
    """Что написано в канале. got · wait · rest — скинули, ждём, в отпуске; state: "" — собираем, all — скинули все, stop — закончили."""
    if state == "all":
        return [f"{TITLE}🎉 **Скинули все!** Фото собрано: **{len(got)}**. Спасибо, дальше дело за фотографом."]
    if state:
        return [f"{TITLE}🏁 **Сбор закончен.** Фото собрано: **{len(got)}**. Спасибо всем, кто скинул."]
    vac = f" · 🌴 в отпуске {len(rest)}, их не ждём" if rest else ""
    return pages(f"{TITLE}Делаем одну большую фотографию, на ней должен быть **каждый из нас**. Скинь сюда скриншот своего персонажа: лучше "
                 f"в полный рост, лицом к камере и без интерфейса.\n\n✅ Скинули: **{len(got)} из {len(got) + len(wait)}**{vac}\n"
                 f"⏳ **Ещё ждём: {len(wait)}.** Скинул — пропал из списка, а остальных буду звать раз в {hours} ч:\n", [m.mention for m in wait])


class PhotoView(discord.ui.View):
    """Кнопки руководства под списком. state=None — все сразу: так бот узнаёт их после перезапуска."""

    def __init__(self, state=None):
        super().__init__(timeout=None)
        if state is not None:
            for b in (self.call, self.mark, self.stop_it) if state else (self.go,):
                self.remove_item(b)

    async def interaction_check(self, inter):
        cog = inter.client.get_cog("Photos")
        if cog is None or not cog.on(inter.guild):
            why = "Сбор фото сейчас выключен: `/настройки` → «Сборы»."
        elif inter.client.has(inter.user, FIXERS):
            return True
        else:
            why = "Эти кнопки — для руководства. От тебя нужно только фото: скинь сюда скриншот своего персонажа."
        await inter.response.send_message(why, ephemeral=True)
        return False

    @discord.ui.button(label="Напомнить сейчас", emoji="🔔", style=discord.ButtonStyle.primary, custom_id="photo:call")
    async def call(self, inter, _):
        await inter.client.get_cog("Photos").press_call(inter)

    @discord.ui.button(label="Засчитать без фото", emoji="✋", style=discord.ButtonStyle.secondary, custom_id="photo:mark")
    async def mark(self, inter, _):
        await inter.response.send_message("Кого засчитать без фото? Ошибёшься — выбери человека ещё раз, и он вернётся в список.",
                                          view=MarkView(), ephemeral=True)

    @discord.ui.button(label="Закончить сбор", emoji="🏁", style=discord.ButtonStyle.secondary, custom_id="photo:stop")
    async def stop_it(self, inter, _):
        await inter.client.get_cog("Photos").press_state(inter, "stop")

    @discord.ui.button(label="Продолжить сбор", emoji="▶️", style=discord.ButtonStyle.secondary, custom_id="photo:go")
    async def go(self, inter, _):
        await inter.client.get_cog("Photos").press_state(inter, "")


class MarkView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Кого засчитать…", min_values=1, max_values=25)
    async def pick(self, inter, select):
        await inter.client.get_cog("Photos").press_mark(inter, select.values)


class Photos(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        self.locks = {}       # сервер → замок: список ставим и правим по одному
        self.shown = {}       # сервер → что сейчас написано в списке
        self.below = {}       # сервер → сколько сообщений пришло под списком
        self.later = {}       # сервер → когда снова пробовать (time.monotonic)
        self.scanned = set()  # где уже искали фото, скинутые, пока бот лежал
        self.told = set()     # кому сказали, что канал создать не вышло
        gid = bot.home_id
        if gid and not bot.db.gget(gid, "photo:init"):  # заказ владельца: у главного сервера сбор начинается сам, один раз
            bot.db.gset(gid, "photo:init", 1)
            if bot.db.gget(gid, f"mod:{FEATURE}") is None:
                family.set_module(bot.db, gid, FEATURE, True)
        bot.add_view(PhotoView())
        livepanel.register(KEY, self.refresh)
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    def on(self, guild):
        return guild is not None and self.bot.is_family(guild) and self.bot.feature(guild, FEATURE)

    def lock(self, guild):
        return self.locks.setdefault(guild.id, asyncio.Lock())

    # ---------- кто скинул ----------
    def people(self, guild):
        """Люди семьи: (скинули, ждём, в отпуске и не скинули)."""
        have = {r["user_id"] for r in self.bot.db.all("SELECT user_id FROM family_photos WHERE guild_id=?", guild.id)}
        away, got, wait, rest = quest.away(self.bot, guild), [], [], []
        for m in sorted(self.bot.family_members(guild), key=lambda m: m.display_name.casefold()):
            (got if m.id in have else rest if m.id in away else wait).append(m)
        return got, wait, rest

    async def accept(self, message):
        """Фото от человека из семьи → отметить его. False — это не фото или не наш человек."""
        g = message.guild
        me = g.get_member(message.author.id)
        if me is None or me.bot or not self.bot.in_family(me) or not has_photo(message):
            return False
        self.bot.db.q("INSERT OR REPLACE INTO family_photos(guild_id, user_id, message_id, ts) VALUES(?,?,?,?)", g.id, me.id, message.id, now())
        livepanel.touch(self.bot, g, KEY, delay=2)
        with contextlib.suppress(*livepanel.NET):  # нельзя ставить реакции — фото всё равно засчитано
            await message.add_reaction("✅")
        return True

    async def scan(self, guild, ch):
        """Найти в канале фото тех, кого в списке ещё ждём: скинули, пока бот лежал, или удалили одно из двух."""
        have = {r["user_id"] for r in self.bot.db.all("SELECT user_id FROM family_photos WHERE guild_id=?", guild.id)}
        async for m in ch.history(limit=SCAN):
            if m.author.id not in have and await self.accept(m):
                have.add(m.author.id)
        self.scanned.add(guild.id)

    # ---------- список ----------
    async def place(self, guild):
        """Канала нет — создать обычным путём. Удалили руками — не навязываем."""
        from cogs.server_setup import ensure_new_channels
        db, setup = self.bot.db, self.bot.get_cog("ServerSetup")
        async with self.lock(guild):
            if not (self.bot.ch(guild, KEY) or db.gget(guild, f"auto:{KEY}") or layout.chan_off(db, guild, KEY)
                    or setup and guild.id in setup.building):
                await ensure_new_channels(self.bot, guild)
                if not self.bot.ch(guild, KEY) and db.gget(guild, "role:leader") and guild.id not in self.told:
                    self.told.add(guild.id)
                    await self.bot.log(guild, "📸 Канал «📸・общее-фото» создать не вышло: у меня нет нужных прав или раздела «СЕМЬЯ». Создайте его "
                                              "сами и выберите на сайте, во вкладке «Каналы», — список я поставлю.")

    def ids(self, guild):
        return [int(x) for x in str(self.bot.db.gget(guild, "photo:msg") or "").split(",") if x]

    async def post(self, guild, ch, lines, state, ping):
        """Список вниз канала: сначала новый, потом убрать прежний. Номера пишем сразу — оборвётся, лишнее уберём в следующий раз."""
        old, new = self.ids(guild), []
        for i, line in enumerate(lines):
            m = await ch.send(line, view=PhotoView(state) if i == 0 else None,
                              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False) if ping else NOBODY)
            new.append(m.id)
            self.bot.db.gset(guild, "photo:msg", ",".join(map(str, new + old)))
            if ping:  # до уборки прежнего списка: сорвётся она — людей второй раз не дёргаем
                self.bot.db.gset(guild, "photo:last", now())
        self.below[guild.id], self.shown[guild.id] = 0, (lines, state)
        await self.drop(guild, ch, new, old)

    async def drop(self, guild, ch, keep, extra):
        for mid in extra:
            with contextlib.suppress(discord.NotFound):  # уже удалили руками
                await ch.get_partial_message(mid).delete()
        self.bot.db.gset(guild, "photo:msg", ",".join(map(str, keep)))

    async def refresh(self, guild, ping=False):
        """Привести список к нынешнему. ping — поставить вниз и отметить каждого, кто не скинул. → скольких позвали; None — недавно звали."""
        ch = self.on(guild) and self.bot.ch(guild, KEY)
        if not ch or not self.bot.family_members(guild):  # людей сервера ещё не загрузили — не решаем, что скинули все
            return 0
        async with self.lock(guild):
            db = self.bot.db
            got, wait, rest = self.people(guild)
            state = db.gget(guild, "photo:done") or ""
            if got and not wait and not state:
                state = "all"
                db.gset(guild, "photo:done", state)
            lines = texts(got, wait, rest, state, self.bot.num(guild, "photo_hours"))
            if ping and wait and not state:
                if now() - int(db.gget(guild, "photo:last") or 0) < AGAIN:
                    return None
                await self.post(guild, ch, lines, state, True)
                return len(wait)
            old = self.ids(guild)
            if not old or len(lines) > len(old) or self.below.get(guild.id, 0) >= BURIED:
                await self.post(guild, ch, lines, state, False)
            elif self.shown.get(guild.id) != (lines, state) or len(old) > len(lines):  # или прежний список не дали убрать
                try:
                    for i, line in enumerate(lines):
                        await ch.get_partial_message(old[i]).edit(content=line, view=PhotoView(state) if i == 0 else None, allowed_mentions=NOBODY)
                except discord.NotFound:  # список удалили руками
                    await self.post(guild, ch, lines, state, False)
                else:
                    self.shown[guild.id] = (lines, state)
                    if len(old) > len(lines):
                        await self.drop(guild, ch, old[:len(lines)], old[len(lines):])
        return 0

    async def call(self, guild):
        """Отметить всех, кто не скинул; перед этим перечитать канал — вдруг фото уже есть."""
        ch = self.bot.ch(guild, KEY)
        if ch:
            await self.scan(guild, ch)
        return await self.refresh(guild, ping=True)

    def due(self, guild):
        last = int(self.bot.db.gget(guild, "photo:last") or 0)
        if self.bot.db.gget(guild, "photo:done"):
            return False
        night = QUIET[0] <= dt.datetime.fromtimestamp(now(), MSK).hour < QUIET[1]
        return not last or not night and now() - last >= self.bot.num(guild, "photo_hours") * 3600

    async def tick(self, guild):
        if not self.on(guild) or time.monotonic() < self.later.get(guild.id, float("-inf")):
            return
        try:
            if not self.bot.ch(guild, KEY):
                await self.place(guild)
            ch = self.bot.ch(guild, KEY)
            if ch and self.due(guild):
                await self.call(guild)
            elif ch:
                if guild.id not in self.scanned:
                    await self.scan(guild, ch)
                await self.refresh(guild)
        except livepanel.NET as e:
            self.later[guild.id] = time.monotonic() + RETRY
            log.warning("Общее фото, «%s»: %s", guild.name, str(e)[:150])

    async def appear(self, guild):
        """Сбор включили — канал и список появляются сразу."""
        self.later.pop(guild.id, None)
        await self.tick(guild)

    @tasks.loop(minutes=1)
    @guarded
    async def loop(self):
        for g in list(self.bot.home_guilds):
            try:
                await self.tick(g)
            except Exception:  # noqa: BLE001 — одна семья не должна мешать остальным
                log.exception("Общее фото на %s", g.name)

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(45)  # новые каналы на старте создаёт ServerSetup — не мешаем ему

    # ---------- события канала ----------
    def ours(self, guild, channel_id):
        ch = guild and self.on(guild) and self.bot.ch(guild, KEY)
        return bool(ch) and ch.id == channel_id

    @commands.Cog.listener()
    async def on_message(self, message):
        if self.ours(message.guild, message.channel.id) and message.author.id != self.bot.user.id:
            self.below[message.guild.id] = self.below.get(message.guild.id, 0) + 1
            await self.accept(message)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload):
        """Картинку по ссылке Discord дорисовывает правкой, уже после самого сообщения."""
        m = payload.message
        if self.ours(self.bot.get_guild(payload.guild_id or 0), payload.channel_id) and not self.bot.db.one(
                "SELECT 1 FROM family_photos WHERE guild_id=? AND user_id=?", payload.guild_id, m.author.id):
            await self.accept(m)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        await self.lost(payload, [payload.message_id])

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        await self.lost(payload, payload.message_ids)

    async def lost(self, payload, ids):
        """Фото удалили — человек снова в списке, если другого его фото в канале нет. Сбор уже закончен — канал могут чистить."""
        g, db = self.bot.get_guild(payload.guild_id or 0), self.bot.db
        if not self.ours(g, payload.channel_id) or db.gget(g, "photo:done"):
            return
        if sum(db.q("DELETE FROM family_photos WHERE guild_id=? AND message_id=?", g.id, i).rowcount for i in ids):
            livepanel.touch(self.bot, g, KEY, delay=2)
            await self.scan(g, self.bot.ch(g, KEY))

    # ---------- кнопки руководства ----------
    async def press_call(self, inter):
        await inter.response.defer(ephemeral=True, thinking=True)
        g, state = inter.guild, self.bot.db.gget(inter.guild, "photo:done")
        n = 0 if state else await self.call(g)
        if n is None:
            left = AGAIN - now() + int(self.bot.db.gget(g, "photo:last") or 0)
            text = f"Только что звал — дай людям пару минут. Снова можно через {max(1, left // 60)} мин."
        else:
            text = f"🔔 Отметил всех, кто ещё не скинул: **{n}**." if n else "Звать некого: скинули все."
        await inter.followup.send(text, ephemeral=True)

    async def press_state(self, inter, state):
        await inter.response.defer(ephemeral=True, thinking=True)
        g = inter.guild
        self.bot.db.gset(g, "photo:done", state)
        await self.refresh(g)
        if state:
            text = "🏁 Сбор закончен, больше никого не зову. Передумаешь — «Продолжить сбор»."
        elif self.bot.db.gget(g, "photo:done"):
            text = "Скинули все — ждать больше некого."
        else:
            text = f"▶️ Продолжаем, ещё ждём: **{len(self.people(g)[1])}**."
        await inter.followup.send(text, ephemeral=True)

    async def press_mark(self, inter, people):
        g, db = inter.guild, self.bot.db
        if not self.on(g) or not self.bot.has(inter.user, FIXERS):  # окно было открыто, а должность сняли
            return await inter.response.edit_message(content="⛔ Это кнопка руководства.", view=None)
        out = {"✋ Засчитал без фото": [], "↩️ Вернул в список": [], "Фото уже есть": [], "Не в семье": []}
        done, back, have, alien = out.values()
        with db.tx():
            for m in people:
                row = db.one("SELECT message_id FROM family_photos WHERE guild_id=? AND user_id=?", g.id, m.id)
                if row and row["message_id"]:
                    have.append(m)
                elif row:
                    db.q("DELETE FROM family_photos WHERE guild_id=? AND user_id=?", g.id, m.id)
                    back.append(m)
                elif self.bot.in_family(m):
                    db.q("INSERT INTO family_photos(guild_id, user_id, message_id, by_id, ts) VALUES(?,?,0,?,?)", g.id, m.id, inter.user.id, now())
                    done.append(m)
                else:
                    alien.append(m)
        livepanel.touch(self.bot, g, KEY, delay=1)
        await inter.response.edit_message(content="\n".join(f"{k}: {', '.join(m.mention for m in v)}" for k, v in out.items() if v),
                                          allowed_mentions=NOBODY)


async def setup(bot):
    await bot.add_cog(Photos(bot))
