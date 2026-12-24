# -*- coding: utf-8 -*-
"""Бусты сервера: мотивация и благодарность.
• Панель в 💎・бусты: картинка (сколько бустов, уровень, цели, Зал почёта) и кнопки «Как забустить», «Личная роль».
• Забустил → благодарность в канале бустов, в чате и в ЛС, запись в летописи. Буст закончился или человек ушёл — благодарности
  удаляются (номера сообщений — таблица `boost_thanks`), личная роль снимается. На старте и раз в 6 часов — сверка: бот мог
  лежать. Закончился ли буст, всегда переспрашиваем у Discord: благодарность действующего бустера трогать нельзя.
• Раз в неделю — одно спокойное напоминание в общий чат, если до цели не хватает бустов. Прошлое при этом удаляется, а когда
  цель взята — убирается и последнее."""
import asyncio
import datetime as dt
import logging
import re
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, panelart
from core.botcore import answer_after, guarded, now

log = logging.getLogger("family-bot.boosts")
BOOST_COLOR = 0xF47FFF
REMIND_DAYS = 7
HISTORY, HISTORY_DAYS = 3000, 60  # как глубоко один раз ищем старые благодарности (у действующих бустеров — ещё и в день буста)
COUNT_WAIT = 4  # сколько ждём после буста: новое число бустов приходит от Discord отдельным событием
FACES = 8  # столько людей помещается на картинке — остальным аватарки не качаем
# по этим заголовкам бот узнаёт свои сообщения в истории — менять нельзя
THANKS, REMINDER = "💎 Спасибо за буст!", "💎 Немного не хватает"
# цели: (бустов, коротко — на картинке, что открываем)
GOALS = [
    (2, "1 уровень", "1 уровень: анимированная иконка, лучше звук в войсах, больше слотов эмодзи"),
    (3, "тег семьи", "тег семьи рядом с ником у всех нас (например ULNV) — видно в любом чате Discord"),
    (7, "2 уровень", "2 уровень: баннер сервера, иконки ролей, стримы в 1080p, ещё лучше звук"),
    (14, "3 уровень", "3 уровень: своя ссылка на сервер и анимированный баннер"),
]
COLORS = {"красный": 0xE53935, "оранжевый": 0xFB8C00, "желтый": 0xFDD835, "зеленый": 0x43A047, "бирюзовый": 0x26A69A,
          "голубой": 0x29B6F6, "синий": 0x1E88E5, "фиолетовый": 0x8E24AA, "розовый": 0xFF66CC, "золотой": 0xD9B25F,
          "белый": 0xFAFAFA, "черный": 0x010101}  # 0 у Discord — «без цвета»
SCHEMA = """
CREATE TABLE IF NOT EXISTS boost_thanks(
    message_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_boost_thanks_g ON boost_thanks(guild_id, user_id);
"""


def bar(cur, goal, width=12):
    filled = min(width, round(width * cur / goal)) if goal else width
    return "▰" * filled + "▱" * (width - filled)


def parse_color(text):
    """«розовый» или «#FF66CC» → число; не поняли — None."""
    t = str(text or "").strip().lower().replace("ё", "е")
    if t in COLORS:
        return COLORS[t]
    m = re.fullmatch(r"#?([0-9a-f]{6})", t)
    return (int(m[1], 16) or COLORS["черный"]) if m else None


class HowToBoost(discord.ui.DynamicItem[discord.ui.Button], template=r"boost:how"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Как забустить", emoji="💎", style=discord.ButtonStyle.primary,
                                           custom_id="boost:how"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter: discord.Interaction):
        await inter.response.send_message(
            "**Как забустить сервер семьи**\n"
            "1. Нажми на название сервера слева сверху → **«Буст сервера»**.\n"
            "2. С подпиской Nitro у тебя уже есть 2 буста — их можно отдать нам бесплатно.\n"
            "3. Без Nitro буст можно купить отдельно там же.\n\n"
            "**Что получишь от семьи:** личную роль со своим цветом и названием (кнопка «Личная роль»), 💎 в профиле, "
            "место в «Зале почёта» и запись в летописи. Спасибо! 🙏", ephemeral=True)


class RoleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"boost:role"):
    """Личная роль бустера — окном: команду /буст рядовым Discord не показывает."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Личная роль", emoji="🎨", style=discord.ButtonStyle.secondary, custom_id="boost:role"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter: discord.Interaction):
        bot: Any = inter.client
        cog = bot.get_cog("Boosts")
        no = cog.no_role(inter.user)
        if no:
            return await inter.response.send_message(no, ephemeral=True)
        await inter.response.send_modal(RoleModal(cog))


class RoleModal(discord.ui.Modal, title="Личная роль бустера"):
    color: Any = discord.ui.TextInput(label="Цвет словом или кодом", placeholder="розовый, голубой, золотой… или #FF66CC", max_length=20)
    name: Any = discord.ui.TextInput(label="Название (пусто — твой ник)", required=False, max_length=30)

    def __init__(self, cog):
        super().__init__(timeout=600)
        self.cog = cog

    async def on_submit(self, inter: discord.Interaction):
        await answer_after(inter, self.cog.make_role(inter.user, self.color.value, self.name.value))


class Boosts(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        livepanel.register("boosts", self.refresh)
        self.remind.start()

    def cog_unload(self):
        self.remind.cancel()

    # ---------- качество звука ----------
    def our_voices(self, guild):
        """Войсы, которые создал сам бот. Каналы, привязанные семьёй (chmap), и чужие — не наше дело."""
        keys = [k for cat in config.STRUCTURE for kind, k, *_ in cat["channels"] if kind == "voice"]
        out = [self.bot.ch(guild, k) for k in keys if not self.bot.db.gget(guild, f"chmap:{k}")]
        out += [guild.get_channel(r["channel_id"]) for r in
                self.bot.db.all("SELECT channel_id FROM temp_voice WHERE guild_id=?", guild.id)]
        return list({c.id: c for c in out if isinstance(c, discord.VoiceChannel)}.values())

    async def upgrade_voice(self, guild, grown=False):
        """Максимум качества звука: новому войсу бота — один раз, всем — когда вырос уровень бустов. Сделали попроще руками
        (у людей слабый интернет) — больше не спорим. → сколько войсов подняли, потолок."""
        top, n, ours = int(guild.bitrate_limit), 0, self.our_voices(guild)
        done = (self.bot.db.gget(guild, "boost:voices") or "").split(",")
        for vc in ours:
            if vc.bitrate < top and (grown or str(vc.id) not in done):
                try:
                    await vc.edit(bitrate=top, reason="Бусты: максимальное качество звука")
                    n += 1
                except discord.HTTPException as e:
                    log.info("Качество звука в %s: %s", vc.id, e)
        self.bot.db.gset(guild, "boost:voices", ",".join(str(vc.id) for vc in ours))
        self.bot.db.gset(guild, "boost:tier", guild.premium_tier)
        return n, top

    @commands.Cog.listener()
    async def on_ready(self):
        for g in self.bot.home_guilds:
            await self.upgrade_voice(g, grown=g.premium_tier > int(self.bot.db.gget(g, "boost:tier") or g.premium_tier))

    @commands.Cog.listener()
    async def on_guild_update(self, before, after):
        if (before.premium_tier, before.premium_subscription_count) == (after.premium_tier, after.premium_subscription_count):
            return
        await self.changed(after)
        await self.drop_reminder(after, after.premium_subscription_count or 0)
        if after.premium_tier > before.premium_tier:
            n, top = await self.upgrade_voice(after, grown=True)
            await self.bot.log(after, f"💎 Сервер получил **{after.premium_tier}-й уровень** бустов. Качество звука в "
                                      f"войсах поднято до {top // 1000} кбит/с ({n} каналов).", color=BOOST_COLOR)

    # ---------- данные ----------
    @staticmethod
    def boosters(guild):
        return sorted([m for m in guild.premium_subscribers if not m.bot],
                      key=lambda m: m.premium_since or now())

    @staticmethod
    def next_goal(count):
        """Ближайшая цель: (бустов, коротко, что откроем) или None."""
        return next((g for g in GOALS if count < g[0]), None)

    # ---------- панель ----------
    def panel_embed(self, guild, pic=False):
        """Под картинкой — только что делать и что даёт следующая цель; без неё — всё словами."""
        count = guild.premium_subscription_count or 0
        goal = self.next_goal(count)
        lines = [] if pic else [f"Бустов: **{count}** · уровень сервера: **{guild.premium_tier}**"]
        if goal:
            n, _, what = goal
            if not pic:
                lines.append(f"`{bar(count, n)}` **{count}/{n}** — осталось **{n - count}**")
            lines.append(f"🎯 **Следующая цель:** {what}")
        else:
            keep = GOALS[-1][0]
            lines.append(("" if pic else "🏆 **Максимальный, 3-й уровень!** Спасибо каждому, кто поддержал семью.\n")
                         + f"Чтобы уровень не слетел, нужно держать не меньше **{keep}** бустов — сейчас запас: **{count - keep}**.")
        if not pic:
            lines += [""] + [f"{'✅' if count >= n else '🔒'} **{n}** — {what}" for n, _, what in GOALS]
        if pic and len(self.boosters(guild)) > FACES:  # на картинку все не поместились
            lines.append("💎 **Ещё в Зале почёта:** " + ", ".join(m.mention for m in self.boosters(guild)[FACES - 1:FACES + 29]))
        lines.append("\n**Бустерам от семьи:**\n"
                     "• личная роль со своим цветом и названием — кнопка «Личная роль»\n"
                     "• 💎 в семейном профиле\n• место в «Зале почёта» и запись в летописи")
        if not pic:
            hall = self.boosters(guild)
            lines.append("\n**💎 Зал почёта:** " + (", ".join(m.mention for m in hall[:30]) or "пока пусто — стань первым!"))
        e = discord.Embed(title=self.bot.brand(guild, f"💎 Поддержи семью {config.FAMILY}"), description="\n".join(lines), color=BOOST_COLOR)
        e.set_footer(text="Бусты делают сервер красивее и удобнее для всей семьи")
        return e

    def view(self):
        v = discord.ui.View(timeout=None)
        v.add_item(HowToBoost())
        v.add_item(RoleButton())
        return v

    async def board(self, guild):
        """Данные для картинки (core/panelart.boosts)."""
        count, hall = guild.premium_subscription_count or 0, self.boosters(guild)
        faces = await livepanel.avatars(hall[:FACES]) if self.pics(guild) else {}
        goal = self.next_goal(count)
        return {"count": count, "level": guild.premium_tier, "goal": goal and goal[:2], "goals": [g[:2] for g in GOALS],
                "people": [(m.display_name, faces.get(m.id)) for m in hall]}

    def pics(self, guild):
        """Рисовать ли: картинки включены и боту можно прикладывать файлы в этом канале (канал мог быть привязан свой)."""
        ch = self.bot.ch(guild, "boosts")
        return livepanel.on(self.bot, guild) and (ch is None or bool(ch.permissions_for(guild.me).attach_files))

    def drawn(self, guild, data):
        """Это уже на панели? (Имена двух бустеров могут совпасть — сверяем и номера; включили картинки — перерисовать.)"""
        return livepanel.same(guild, "boosts", {**data, "ids": [m.id for m in self.boosters(guild)], "pic": self.pics(guild),
                                                   "style": livepanel.style(self.bot, guild, "boosts")})

    async def _kw(self, guild, data=None, edit=False):
        if data is None:
            data = await self.board(guild)
            self.drawn(guild, data)
        jpg = await livepanel.picture(self.bot, guild, panelart.boosts, data, "boosts") if self.pics(guild) else None
        return livepanel.attach({"embed": self.panel_embed(guild, bool(jpg)), "view": self.view()}, jpg, edit=edit)

    async def post_panels(self, guild, repost):
        await self.bot.panel_once(guild, "boosts", "boosts", repost, lambda: self._kw(guild), version=1)
        await self.refresh(guild)

    async def refresh(self, guild):
        """Обновить панель прогресса (без пересоздания)."""
        ch = self.bot.ch(guild, "boosts")
        mid = self.bot.db.gget(guild, "panel:boosts")
        if not ch or not mid:
            return
        data = await self.board(guild)
        if self.drawn(guild, data):
            return
        try:
            await ch.get_partial_message(int(mid)).edit(**await self._kw(guild, data, edit=True))
        except discord.NotFound:
            log.info("Панели бустов на %s нет — вернёт сборка", guild.id)
        except livepanel.NET as e:
            livepanel.forget(guild, "boosts")
            log.warning("Панель бустов на %s: %s", guild.id, e)

    async def changed(self, guild):
        """Бусты изменились. Событий приходит несколько подряд — картинку рисуем один раз, чуть позже; текст правим сразу."""
        if livepanel.on(self.bot, guild):
            livepanel.touch(self.bot, guild, "boosts")
        else:
            await self.refresh(guild)

    # ---------- события ----------
    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if before.premium_since == after.premium_since or after.bot:
            return
        if after.premium_since and not before.premium_since:
            await asyncio.sleep(COUNT_WAIT)
            await self.thank(after)
        elif before.premium_since and not after.premium_since:
            await self.over(after.guild, after.id)
        await self.changed(after.guild)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        g = member.guild
        if member.premium_since or member.id in self.known(g):
            await self.over(g, member.id)
            await self.changed(g)

    # ---------- благодарности ----------
    def places(self, guild):
        """Куда шлём благодарность: канал бустов и общий чат (бывает, что это один канал)."""
        return list({c.id: c for c in (self.bot.ch(guild, k) for k in ("boosts", "chat")) if c}.values())

    async def thank(self, member):
        g = member.guild
        count = g.premium_subscription_count or 0
        goal = self.next_goal(count)
        left = f" До следующей цели осталось **{goal[0] - count}**: {goal[2]}." if goal else ""
        e = discord.Embed(title=THANKS,
                          description=f"{member.mention} поддержал(а) сервер семьи **{self.bot.family(g)['name']}**!\n"
                                      f"Сейчас бустов: **{count}**.{left}", color=BOOST_COLOR)
        e.set_thumbnail(url=member.display_avatar.url)
        for ch in self.places(g):
            try:
                msg = await ch.send(embed=e, view=self.view())
            except discord.HTTPException as err:
                log.warning("Благодарность за буст в %s: %s", ch.id, err)
                continue
            self.remember(g, ch.id, msg.id, member.id)
        try:
            await member.send(f"💎 Спасибо, что забустил(а) сервер семьи {self.bot.family(g)['name']}! Возьми личную роль со своим "
                              "цветом и названием: кнопка «Личная роль» под благодарностью на сервере.")
        except discord.HTTPException as err:
            log.info("Спасибо за буст в личку не дошло: %s", err)
        chron = self.bot.get_cog("Chronicle")
        if chron:
            await chron.record(g, "boost", f"💎 {member.mention} поддержал(а) семью бустом сервера.", member.id)
            for n, _, what in GOALS:
                if count >= n and not self.bot.db.gget(g, f"boostgoal:{n}"):
                    self.bot.db.gset(g, f"boostgoal:{n}", 1)
                    await chron.record(g, "boost_goal", f"🎉 Семья собрала **{n}** бустов — открыто: {what}.")

    def remember(self, guild, cid, mid, uid):
        self.bot.db.q("INSERT OR IGNORE INTO boost_thanks(message_id, guild_id, channel_id, user_id, ts) VALUES(?,?,?,?,?)",
                      mid, guild.id, cid, uid, int(time.time()))

    def known(self, guild):
        """За кем следим: у кого есть благодарность или личная роль бустера."""
        ids = {r["user_id"] for r in self.bot.db.all("SELECT user_id FROM boost_thanks WHERE guild_id=?", guild.id)}
        for r in self.bot.db.all("SELECT key, value FROM guild_settings WHERE guild_id=? AND key LIKE 'boostrole:%'", guild.id):
            if r["value"] and r["key"].split(":")[1].isdigit():
                ids.add(int(r["key"].split(":")[1]))
        return ids

    async def boosting(self, guild, uid):
        """Идёт ли у человека буст: True, False или None — узнать не вышло (тогда ничего не трогаем).
        «Нет» всегда переспрашиваем у Discord: память бота может отставать."""
        m = guild.get_member(uid)
        if m is not None and m.premium_since:
            return True
        try:
            return bool((await guild.fetch_member(uid)).premium_since)
        except discord.NotFound:
            return False  # ушёл с сервера
        except discord.HTTPException as e:
            log.info("Бустер %s: не узнал, идёт ли буст, — %s", uid, e)
            return None

    async def over(self, guild, uid):
        """Буст закончился или человек ушёл: убрать благодарности и личную роль. Что не удалилось — уберёт следующая сверка."""
        if await self.boosting(guild, uid) is not False:
            return
        for r in self.bot.db.all("SELECT channel_id, message_id FROM boost_thanks WHERE guild_id=? AND user_id=?", guild.id, uid):
            if await self.erase(guild, r["channel_id"], r["message_id"]):
                self.bot.db.q("DELETE FROM boost_thanks WHERE message_id=?", r["message_id"])
        m = guild.get_member(uid)
        if m is None or not self.bot.has(m, config.LEAD):  # руководству личная роль положена и без буста
            await self.drop_role(guild, uid)

    @staticmethod
    async def erase(guild, cid, mid):
        """Удалить своё сообщение → True, если его больше нет (хотя бы и удалили до нас)."""
        ch = guild.get_channel(cid)
        if ch is None:
            return True
        try:
            await ch.get_partial_message(mid).delete()
        except discord.NotFound:
            log.info("Сообщения %s уже нет", mid)
        except discord.HTTPException as e:
            log.warning("Не удалил сообщение %s: %s", mid, e)
            return False
        return True

    async def drop_role(self, guild, uid):
        key = f"boostrole:{uid}"
        rid = self.bot.db.gget(guild, key)
        r = guild.get_role(int(rid)) if rid else None
        if r:
            try:
                await r.delete(reason="Буст закончился")
            except discord.NotFound:
                log.info("Роли бустера %s уже нет", rid)
            except discord.HTTPException as e:
                log.warning("Роль бустера %s не удалилась: %s", rid, e)
                return
        self.bot.db.gdel(guild, key)

    async def old_messages(self, guild, ch):
        """История канала от новых к старым, а потом — минуты, когда бустили нынешние бустеры: их благодарность могла утонуть глубже."""
        async for msg in ch.history(limit=HISTORY, after=now() - dt.timedelta(days=HISTORY_DAYS), oldest_first=False):
            yield msg
        for m in self.boosters(guild):
            if m.premium_since and now() - m.premium_since > dt.timedelta(days=HISTORY_DAYS - 1):
                async for msg in ch.history(limit=50, around=m.premium_since):
                    yield msg

    async def adopt(self, guild):
        """Один раз: найти в истории благодарности и напоминания, отправленные до того, как бот стал запоминать их номера.
        Чьи удалить — решит обычная сверка."""
        if self.bot.db.gget(guild, "boost:adopted"):
            return
        me, last = self.bot.user.id, self.bot.db.gget(guild, "boost:remind_msg")
        for ch in self.places(guild):
            try:
                async for msg in self.old_messages(guild, ch):
                    e = msg.embeds[0] if msg.author.id == me and msg.embeds else None
                    if e is None:
                        continue
                    who = re.search(r"<@!?(\d+)>", e.description or "")
                    if e.title == THANKS and who:
                        self.remember(guild, ch.id, msg.id, int(who[1]))
                    elif e.title == REMINDER and not last:  # история — от новых к старым: это последнее напоминание
                        n = re.search(r"из \*\*(\d+)\*\*", e.description or "")
                        last = f"{ch.id}:{msg.id}:{n[1] if n else 0}"
                        self.bot.db.gset(guild, "boost:remind_msg", last)
                    elif e.title == REMINDER and str(msg.id) not in last.split(":"):
                        await self.erase(guild, ch.id, msg.id)
            except livepanel.NET as err:
                log.warning("Старые благодарности в %s: %s", ch.id, err)
                return  # попробуем при следующей сверке
        self.bot.db.gset(guild, "boost:adopted", 1)

    async def check(self, guild):
        """Сверка: буст мог закончиться, а человек уйти, пока бот не работал."""
        await self.adopt(guild)
        for uid in self.known(guild):
            await self.over(guild, uid)

    # ---------- напоминание ----------
    async def drop_reminder(self, guild, count=None):
        """Убрать последнее напоминание. С числом бустов — только если цель из него взята. → False, если не удалилось."""
        raw = self.bot.db.gget(guild, "boost:remind_msg")
        if not raw:
            return True
        cid, mid, n = (int(x) for x in raw.split(":"))
        if count is not None and count < n:
            return True
        if not await self.erase(guild, cid, mid):
            return False
        self.bot.db.gdel(guild, "boost:remind_msg")
        return True

    async def nudge(self, g):
        """Раз в неделю: сколько не хватает до цели. Старое напоминание перед этим убираем."""
        count = g.premium_subscription_count or 0
        await self.drop_reminder(g, count)
        goal, ch = self.next_goal(count), self.bot.ch(g, "chat")
        last = self.bot.db.gget(g, "boost:reminded")
        if not goal or not ch or (last and now().timestamp() - float(last) < REMIND_DAYS * 86400):
            return
        if not await self.drop_reminder(g):
            return
        self.bot.db.gset(g, "boost:reminded", now().timestamp())
        n, _, what = goal
        e = discord.Embed(title=REMINDER,
                          description=f"У семьи **{count}** из **{n}** бустов. Ещё **{n - count}** — и откроем: "
                                      f"{what}.\n\nЕсли у тебя есть Nitro — в нём 2 бесплатных буста. Бустерам — "
                                      "личная роль со своим цветом и место в «Зале почёта».",
                          color=BOOST_COLOR)
        try:
            msg = await ch.send(embed=e, view=self.view())
        except discord.HTTPException as err:
            log.warning("Напоминание о бустах на %s: %s", g.id, err)
            return
        self.bot.db.gset(g, "boost:remind_msg", f"{ch.id}:{msg.id}:{n}")

    @tasks.loop(hours=6)
    @guarded
    async def remind(self):
        for g in list(self.bot.home_guilds):
            if g.unavailable:  # каналов и людей не видно — решать не по чему
                continue
            try:
                await self.check(g)
                await self.nudge(g)
            except Exception:  # noqa: BLE001 — сбой в одной семье не мешает остальным
                log.exception("Бусты: сверка на %s", g.id)

    @remind.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    # ---------- личная роль ----------
    def no_role(self, m):
        """Почему личной роли не положено (текст) или None."""
        if getattr(m, "premium_since", None) or self.bot.has(m, config.LEAD):
            return None
        return "💎 Личная роль — бонус для тех, кто бустит сервер. Как поддержать семью — кнопка «Как забустить» в канале бустов."

    async def make_role(self, m, color, name=None):
        """Создать или поменять личную роль бустера → текст ответа. Общая для кнопки и команды."""
        no = self.no_role(m)
        if no:
            return no
        col = parse_color(color)
        if col is None:
            return "Цвет не понял. Напиши словом — розовый, голубой, золотой — или кодом вида #FF66CC."
        title = f"💎 {(name or m.display_name).strip()[:30]}"
        g = m.guild
        # роль бустера стоит выше рангов (чтобы был виден цвет) — значит, не должна выдавать себя за должность
        low = title.lower().replace("ё", "е")
        taken = [n.split(" ", 1)[-1].lower() for n in config.ROLE_NAMES.values()]
        if any(w in low for w in ("глава", "зам", "совет", "руковод", "админ", "модер", "казнач", "кадр")) or \
                any(t and t in low for t in taken):
            return "🙅 Название похоже на должность семьи — выбери другое."
        rid = self.bot.db.gget(g, f"boostrole:{m.id}")
        r = g.get_role(int(rid)) if rid else None
        try:
            if r:
                await r.edit(name=title, color=col, reason="Бустер обновил роль")
            else:
                r = await g.create_role(name=title, color=col, hoist=False, mentionable=False, reason="Личная роль бустера")
                self.bot.db.gset(g, f"boostrole:{m.id}", r.id)
                pos = max(1, g.me.top_role.position - 1)
                try:
                    await r.edit(position=pos)  # выше рангов — чтобы цвет было видно
                except discord.HTTPException as e:
                    log.info("Роль бустера не поднялась: %s", e)
            if r not in m.roles:
                await m.add_roles(r, reason="Личная роль бустера")
        except discord.HTTPException as e:
            log.warning("Личная роль бустера %s: %s", m.id, e)
            return "Не получилось — проверь, что роль бота выше остальных."
        return f"✅ Готово: {r.mention}. Спасибо за поддержку! 💎"

    # ---------- команды ----------
    group = app_commands.Group(name="буст", description="Бусты сервера семьи",
                               default_permissions=discord.Permissions(manage_messages=True))  # участникам — панель

    @group.command(name="прогресс", description="Сколько бустов и что откроем дальше")
    async def progress(self, inter: discord.Interaction):
        await inter.response.defer(ephemeral=True, thinking=True)
        await inter.followup.send(**await self._kw(inter.guild, await self.board(inter.guild)), ephemeral=True)

    @group.command(name="роль", description="Личная роль бустера: свой цвет и название")
    @app_commands.rename(color="цвет", name="название")
    @app_commands.describe(color="Словом (розовый, голубой…) или кодом вида #FF66CC", name="Название роли (до 30 символов)")
    async def role(self, inter: discord.Interaction, color: str, name: str = None):
        await answer_after(inter, self.make_role(inter.user, color, name))


async def setup(bot):
    bot.add_dynamic_items(HowToBoost, RoleButton)
    await bot.add_cog(Boosts(bot))
