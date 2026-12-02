# -*- coding: utf-8 -*-
"""Распределение: объявление с кнопками выбора («Вести» / «Армия» / …).

Каждый из семьи жмёт кнопку (передумал — жмёт другую). Под объявлением — счётчики, имена не светятся.
Автору в ЛС — одна живая таблица (правится при каждом выборе): кто куда, с игровым ником и статиком из анкеты,
и кто ещё не выбрал; к ней файл «распределение.csv». «📊 Итоги» под объявлением — таблица руководству в любой момент.
Кнопки постоянные (переживают перезапуск), всё — по guild_id."""
import asyncio
import csv
import io
import json
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from core import config
from core.botcore import attach_image, image_error, staff_only

log = logging.getLogger("family-bot.choices")

SCHEMA = """
CREATE TABLE IF NOT EXISTS choice_posts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER, message_id INTEGER,
    author_id INTEGER, title TEXT, options TEXT, created_at INTEGER, closed INTEGER DEFAULT 0,
    dm_channel_id INTEGER, dm_message_id INTEGER);
CREATE TABLE IF NOT EXISTS choice_votes(
    post_id INTEGER NOT NULL, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, option INTEGER, ts INTEGER,
    PRIMARY KEY(post_id, user_id));
"""
REMIND_GAP = 3 * 3600  # напоминание не выбравшим — не чаще
STYLES = [discord.ButtonStyle.primary, discord.ButtonStyle.success, discord.ButtonStyle.danger,
          discord.ButtonStyle.secondary, discord.ButtonStyle.secondary]


def parse_options(text):
    """«📰 Вести, 🪖 Армия» → ['📰 Вести', '🪖 Армия'] (запятая, точка с запятой, «/» или новая строка; 2–5 штук)."""
    parts = [" ".join(p.split())[:40] for p in re.split(r"[,;/\n]+", text or "")]
    out = []
    for p in parts:
        if p and p.lower() not in [o.lower() for o in out]:
            out.append(p)
    return out[:5]


def counts(db, pid, n):
    c = [0] * n
    for r in db.all("SELECT option, COUNT(*) k FROM choice_votes WHERE post_id=? GROUP BY option", pid):
        if r["option"] is not None and 0 <= r["option"] < n:
            c[r["option"]] = r["k"]
    return c


def game_ids(db, gid):
    """user_id → (игровой ник, статик) из последней принятой анкеты."""
    out = {}
    for r in db.all("SELECT user_id, nick, static_id FROM applications WHERE guild_id=? AND status='accepted' "
                    "ORDER BY id", gid):
        out[r["user_id"]] = (r["nick"] or "", r["static_id"] or "")
    return out


def table(bot, guild, post):
    """Собрать таблицу: ({вариант: [строки]}, [не выбрали], csv-текст)."""
    opts = json.loads(post["options"])
    ids = game_ids(bot.db, guild.id)
    votes = bot.db.all("SELECT user_id, option, ts FROM choice_votes WHERE post_id=? ORDER BY ts", post["id"])
    by = {i: [] for i in range(len(opts))}
    rows = []
    voted = set()

    def who(uid):
        m = guild.get_member(uid)
        nick, static = ids.get(uid, ("", ""))
        game = f"{nick} [{static}]" if nick and static else (nick or "")
        return m, (m.display_name if m else f"id{uid}"), game

    for v in votes:
        if v["option"] is None or not 0 <= v["option"] < len(opts):
            continue
        voted.add(v["user_id"])
        m, name, game = who(v["user_id"])
        shown = m.mention if m else name  # нажал — открылся профиль
        by[v["option"]].append(shown + (f" — {game}" if game and game.lower() not in name.lower() else ""))
        rows.append([name, game, bot.rank_name(m) if m else "—", opts[v["option"]],
                     time.strftime("%d.%m %H:%M", time.gmtime(v["ts"] + 3 * 3600))])
    missing = [m for m in bot.family_members(guild) if m.id not in voted]
    for m in missing:
        rows.append([m.display_name, " ".join(x for x in ids.get(m.id, ("", "")) if x), bot.rank_name(m),
                     "не выбрал", ""])
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Ник в Discord", "Игровой ник и статик", "Ранг", "Выбор", "Когда (МСК)"])
    w.writerows(rows)
    return opts, by, missing, "﻿" + buf.getvalue()  # BOM — чтобы Excel открыл кириллицу


def table_embed(bot, guild, post):
    opts, by, missing, csv_text = table(bot, guild, post)
    total = sum(len(v) for v in by.values())
    e = bot.embed(f"📋 Распределение: {post['title']}"[:256],
                  f"Выбрали: **{total}** · ещё не выбрали: **{len(missing)}**\n"
                  f"[К объявлению](https://discord.com/channels/{guild.id}/{post['channel_id']}/{post['message_id']})",
                  config.GOLD, guild)
    for i, o in enumerate(opts):
        names = by[i]
        val = "\n".join(f"• {n}" for n in names) or "—"
        if len(val) > 1024:
            val = val[:1000].rsplit("\n", 1)[0] + "\n… полный список — в файле"
        e.add_field(name=f"{o} ({len(names)})", value=val, inline=False)
    if missing:
        val = ", ".join(m.mention for m in missing)
        if len(val) > 1024:
            val = val[:1000].rsplit(",", 1)[0] + "… остальные — в файле"
        e.add_field(name=f"❔ Ещё не выбрали ({len(missing)})", value=val, inline=False)
    e.set_footer(text="Нажми на имя — откроется профиль · «🔔 Напомнить» — бот напишет не выбравшим в ЛС · "
                      "обновляется само · таблица для Excel — в файле")
    return e, discord.File(io.BytesIO(csv_text.encode("utf-8")), filename="распределение.csv")


def table_view(post):
    v = discord.ui.View(timeout=None)
    if not post["closed"]:
        v.add_item(RemindButton(post["id"]))
    return v


def remind_embed(bot, guild, post):
    link = f"https://discord.com/channels/{guild.id}/{post['channel_id']}/{post['message_id']}"
    return bot.embed(f"🔔 Ты ещё не выбрал: {post['title']}"[:256],
                     "Руководство ждёт твой выбор. Нажми кнопку ниже — прямо здесь (передумаешь — нажми другую).\n"
                     f"[Объявление целиком]({link})", config.GOLD, guild)


def post_view(post, n_counts=None):
    opts = json.loads(post["options"])
    c = n_counts or [0] * len(opts)
    v = discord.ui.View(timeout=None)
    for i, o in enumerate(opts):
        v.add_item(ChoiceButton(post["id"], i, f"{o} · {c[i]}", closed=bool(post["closed"])))
    v.add_item(ResultsButton(post["id"]))
    return v


class ChoiceButton(discord.ui.DynamicItem[discord.ui.Button], template=r"chs:(?P<p>\d+):(?P<i>\d)"):
    def __init__(self, pid, i, label="…", closed=False):
        super().__init__(discord.ui.Button(label=label[:80], style=STYLES[int(i) % len(STYLES)],
                                           custom_id=f"chs:{pid}:{i}", disabled=closed))
        self.pid, self.i = int(pid), int(i)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["p"], match["i"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Choices")
        if cog:
            await cog.choose(inter, self.pid, self.i)


class ResultsButton(discord.ui.DynamicItem[discord.ui.Button], template=r"chr:(?P<p>\d+)"):
    def __init__(self, pid):
        super().__init__(discord.ui.Button(label="Итоги", emoji="📊", style=discord.ButtonStyle.secondary,
                                           custom_id=f"chr:{pid}"))
        self.pid = int(pid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["p"])

    async def callback(self, inter: discord.Interaction):
        bot = inter.client
        post = bot.db.one("SELECT * FROM choice_posts WHERE id=?", self.pid)
        if not post or not inter.guild or post["guild_id"] != inter.guild.id:
            return await inter.response.send_message("Распределение не найдено.", ephemeral=True)
        if inter.user.id != post["author_id"] and not bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("📊 Итоги видит руководство. Твой выбор записан — "
                                                     "можешь поменять, нажав другую кнопку.", ephemeral=True)
        e, f = table_embed(bot, inter.guild, post)
        await inter.response.send_message(embed=e, file=f, view=table_view(post), ephemeral=True)


class RemindButton(discord.ui.DynamicItem[discord.ui.Button], template=r"chn:(?P<p>\d+)"):
    def __init__(self, pid):
        super().__init__(discord.ui.Button(label="Напомнить не выбравшим", emoji="🔔",
                                           style=discord.ButtonStyle.primary, custom_id=f"chn:{pid}"))
        self.pid = int(pid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["p"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Choices")
        if cog:
            await cog.remind(inter, self.pid)


class ChoiceModal(discord.ui.Modal, title="Распределение"):
    head = discord.ui.TextInput(label="Заголовок", max_length=200)
    body = discord.ui.TextInput(label="Текст объявления", style=discord.TextStyle.paragraph, max_length=3800)
    opts = discord.ui.TextInput(label="Варианты через запятую (2–5)", max_length=200,
                                placeholder="📰 Вести, 🪖 Армия")

    def __init__(self, cog, everyone, image=None):
        super().__init__(timeout=1800)
        self.cog, self.everyone, self.image = cog, everyone, image

    async def on_submit(self, inter: discord.Interaction):
        opts = parse_options(self.opts.value)
        if len(opts) < 2:
            return await inter.response.send_message("❌ Нужно минимум 2 варианта через запятую, например: "
                                                     "«📰 Вести, 🪖 Армия».", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        msg = await self.cog.publish(inter.guild, inter.user, self.head.value, self.body.value, opts, self.everyone,
                                     self.image)
        await inter.followup.send(msg, ephemeral=True)


class Choices(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        self.locks = {}
        self.dirty = set()  # id распределений, где таблицу в ЛС пора поправить

    async def publish(self, guild, author, title, text, opts, everyone=False, image=None):
        bot = self.bot
        c = bot.ch(guild, "news")
        if not c:
            return "❌ Нет канала объявлений — собери сервер (`/настройка`)."
        bot.db.q("INSERT INTO choice_posts(guild_id, channel_id, author_id, title, options, created_at) "
                 "VALUES(?,?,?,?,?,?)", guild.id, c.id, author.id, title[:200], json.dumps(opts, ensure_ascii=False),
                 int(time.time()))
        pid = bot.db.one("SELECT MAX(id) m FROM choice_posts WHERE guild_id=?", guild.id)["m"]
        post = bot.db.one("SELECT * FROM choice_posts WHERE id=?", pid)
        e = bot.embed(f"📢 {title}"[:256], text[:4000], config.GOLD, guild)
        e.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        e.add_field(name="👇 Выбери, куда идёшь", value="Нажми кнопку ниже. Передумал — нажми другую, выбор заменится.",
                    inline=False)
        news = bot.role(guild, "n_news")
        content = "@everyone" if everyone else (news.mention if news else None)
        kw = {}
        f = await attach_image(e, image)
        if f:
            kw["file"] = f
        try:
            m = await c.send(content=content, embed=e, view=post_view(post),
                             allowed_mentions=discord.AllowedMentions(everyone=True, roles=True), **kw)
        except discord.HTTPException as ex:
            bot.db.q("DELETE FROM choice_posts WHERE id=?", pid)
            return f"❌ Не смог опубликовать: {ex}"
        bot.db.q("UPDATE choice_posts SET message_id=? WHERE id=?", m.id, pid)
        await self.refresh_dm(guild, pid)
        return (f"✅ Опубликовано в {c.mention}. Таблица «кто куда» — у тебя в ЛС, обновляется сама при каждом "
                "выборе. Ещё — кнопка «📊 Итоги» под объявлением.")

    async def choose(self, inter, pid, i):
        bot = self.bot
        post = bot.db.one("SELECT * FROM choice_posts WHERE id=?", pid)
        guild = inter.guild or (bot.get_guild(post["guild_id"]) if post else None)  # в ЛС — кнопка из напоминания
        if not post or not guild or post["guild_id"] != guild.id:
            return await inter.response.send_message("Распределение не найдено.", ephemeral=True)
        member = guild.get_member(inter.user.id)
        opts = json.loads(post["options"])
        if post["closed"]:
            return await inter.response.send_message("🔒 Выбор уже закрыт.", ephemeral=True)
        if not 0 <= i < len(opts):
            return await inter.response.send_message("Такого варианта нет.", ephemeral=True)
        if not member or not bot.in_family(member):
            return await inter.response.send_message("Выбирает только семья.", ephemeral=True)
        old = bot.db.one("SELECT option FROM choice_votes WHERE post_id=? AND user_id=?", pid, inter.user.id)
        bot.db.q("INSERT OR REPLACE INTO choice_votes(post_id, guild_id, user_id, option, ts) VALUES(?,?,?,?,?)",
                 pid, guild.id, inter.user.id, i, int(time.time()))
        was = f" (было: {opts[old['option']]})" if old and old["option"] != i and old["option"] < len(opts) else ""
        try:
            await inter.response.edit_message(view=post_view(post, counts(bot.db, pid, len(opts))))
            await inter.followup.send(f"✅ Записал: **{opts[i]}**{was}. Передумаешь — нажми другую кнопку.",
                                      ephemeral=True)
        except discord.HTTPException:
            pass
        if inter.guild is None:  # выбрал из напоминания в ЛС — счётчики под объявлением тоже обновим
            bot.spawn(self.refresh_post(guild, post))
        bot.spawn(self.refresh_dm(guild, pid))

    async def refresh_post(self, guild, post):
        ch = guild.get_channel(post["channel_id"])
        if not ch or not post["message_id"]:
            return
        try:
            n = len(json.loads(post["options"]))
            await ch.get_partial_message(post["message_id"]).edit(
                view=post_view(post, counts(self.bot.db, post["id"], n)))
        except discord.HTTPException:
            pass

    async def remind(self, inter, pid):
        """🔔 — каждому, кто ещё не выбрал, ЛС с кнопками выбора. Автор или руководство; не чаще REMIND_GAP."""
        bot = self.bot
        post = bot.db.one("SELECT * FROM choice_posts WHERE id=?", pid)
        guild = bot.get_guild(post["guild_id"]) if post else None
        if not guild:
            return await inter.response.send_message("Распределение не найдено.", ephemeral=True)
        me = guild.get_member(inter.user.id)
        if inter.user.id != post["author_id"] and not (me and bot.has(me, config.LEAD)):
            return await inter.response.send_message("⛔ Напоминать может автор или руководство.", ephemeral=True)
        if post["closed"]:
            return await inter.response.send_message("🔒 Выбор уже закрыт.", ephemeral=True)
        key = f"choice:remind:{pid}"
        last = int(bot.db.gget(guild.id, key) or 0)
        from core.family import safe_num
        gap = safe_num(bot, guild, "choice_remind_hours") * 3600 if guild else REMIND_GAP
        if time.time() - last < gap:
            left = int((gap - (time.time() - last)) // 60) + 1
            return await inter.response.send_message(f"⏳ Уже напоминал недавно — следующее можно через {left} мин.",
                                                     ephemeral=True)
        _, _, missing, _ = table(bot, guild, post)
        if not missing:
            return await inter.response.send_message("✅ Все уже выбрали.", ephemeral=True)
        bot.db.gset(guild.id, key, int(time.time()))
        await inter.response.send_message(f"🔔 Пишу {len(missing)} людям в ЛС — займёт около {len(missing)} с. "
                                          "Итог пришлю сюда же.", ephemeral=True)
        sent, closed = 0, []
        e = remind_embed(bot, guild, post)
        n = len(json.loads(post["options"]))
        for m in missing:
            try:
                await m.send(embed=e, view=post_view(post, counts(bot.db, pid, n)))
                sent += 1
            except discord.HTTPException:
                closed.append(m)
            await asyncio.sleep(1)  # не шлём пачкой — Discord не любит
        txt = f"🔔 Напомнил: **{sent}** из {len(missing)}."
        if closed:
            txt += ("\nУ этих закрыта личка — позови их сам: " + ", ".join(m.mention for m in closed))[:1800]
        try:
            await inter.followup.send(txt, ephemeral=True)
        except discord.HTTPException:
            pass

    async def refresh_dm(self, guild, pid):
        """Живая таблица автору в ЛС: одно сообщение, правится (новые выборы подряд — одна правка)."""
        self.dirty.add(pid)
        lock = self.locks.setdefault(pid, asyncio.Lock())
        if lock.locked():
            return  # правка уже идёт — после неё пройдёт ещё одна, со свежими данными
        async with lock:
            while pid in self.dirty:
                self.dirty.discard(pid)
                await asyncio.sleep(2)
                await self._refresh_dm(guild, pid)

    async def _refresh_dm(self, guild, pid):
        if True:
            post = self.bot.db.one("SELECT * FROM choice_posts WHERE id=?", pid)
            author = guild.get_member(post["author_id"]) if post else None
            if not author:
                return
            e, f = table_embed(self.bot, guild, post)
            try:
                if post["dm_message_id"]:
                    ch = self.bot.get_channel(post["dm_channel_id"]) or await author.create_dm()
                    m = ch.get_partial_message(post["dm_message_id"])
                    await m.edit(embed=e, attachments=[f], view=table_view(post))
                    return
            except discord.HTTPException:
                pass  # старое сообщение удалили — пришлём новое
            try:
                m = await author.send(embed=e, file=f, view=table_view(post))
                self.bot.db.q("UPDATE choice_posts SET dm_channel_id=?, dm_message_id=? WHERE id=?",
                              m.channel.id, m.id, pid)
            except discord.HTTPException as ex:
                log.warning("Распределение %s: ЛС автору не ушло — %s", pid, ex)

    @app_commands.default_permissions(manage_messages=True)
    @app_commands.command(name="распределение",
                          description="Объявление с кнопками выбора (кто куда идёт) — таблица придёт тебе в ЛС")
    @app_commands.rename(everyone="пинг_всех", image="картинка")
    @app_commands.describe(image="Фото к объявлению (необязательно)")
    @staff_only(config.LEAD)
    async def choice_cmd(self, inter: discord.Interaction, everyone: bool = False,
                         image: discord.Attachment | None = None):
        err = image_error(image)
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        if not self.bot.feature(inter.guild, "events:choice"):
            return await inter.response.send_message("Распределение выключено в `/настройки` → «Сборы».",
                                                     ephemeral=True)
        await inter.response.send_modal(ChoiceModal(self, everyone, image))


async def setup(bot):
    bot.add_dynamic_items(ChoiceButton, ResultsButton, RemindButton)
    await bot.add_cog(Choices(bot))
