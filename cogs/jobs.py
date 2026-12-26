# -*- coding: utf-8 -*-
"""Кто где работает: канал «💼・кто-где-работает» с живой таблицей семьи по местам работы.

Каждый из семьи сам жмёт кнопку своего места (МВД, Больница, Вести…) — таблица правится сразу. «📝 Должность» —
звание/должность (по желанию), «🚫 Убрать» — снять отметку. Список мест — свой у каждой семьи (`/работа места`,
руководство), по умолчанию — государственные структуры. Руководство может отметить человека само
(`/работа отметить`). Отметиться может любой на сервере; показывать ли в таблице людей не из семьи — `jobs:guests`
(`/работа показывать`, `/настройки`, сайт → «Модули»): скрытые отметки не удаляются.
Вид — `jobs:board`: картинка (core/panelart.jobs), под ней только имена, на которые можно нажать, или простой список текстом (он же —
когда картинки выключены совсем). У главного сервера список включился сам один раз (`jobs:text_init`) — так попросил владелец.
Речью: «Швейцар, кто у нас в МВД?» — справка `jobs`. Всё по guild_id."""
import asyncio
import functools
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, panelart
from core.anything import chunks
from core.botcore import staff_only
from core.family import set_action
from core.names import short_names

log = logging.getLogger("family-bot.jobs")

SCHEMA = """
CREATE TABLE IF NOT EXISTS member_jobs(
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, job TEXT NOT NULL, post TEXT, updated INTEGER,
    PRIMARY KEY(guild_id, user_id));
"""
DEFAULT_JOBS = ["🌾 Фарм", "🏥 Больница", "🚓 МВД", "🚔 ГИБДД", "🕵️ ФСБ", "🏛 Правительство",
                "⚖️ Следственный комитет", "📰 Вести", "🪖 Армия"]
MAX_JOBS = 20  # кнопок на сообщение — 25, оставляем место под служебные
PANEL_VERSION = 1
ROOM, FIELD = 5900, 1024  # пределы Discord: 6000 знаков на сообщение (с запасом) и 1024 на одно поле


def parse_jobs(text):
    """«🚓 МВД, Больница; ФСБ» → список без дублей (запятая, точка с запятой, новая строка), до MAX_JOBS."""
    out = []
    for p in re.split(r"[,;\n]+", text or ""):
        p = " ".join(p.split())[:40]
        if p and bare(p) and bare(p) not in [bare(o) for o in out]:
            out.append(p)
    return out[:MAX_JOBS]


def bare(name):
    """Название места без эмодзи и регистра — для сравнения («мвд» == «🚓 МВД»)."""
    return re.sub(r"[^\w\s]", "", name or "").strip().lower().replace("ё", "е")


def find_job(jobs, text):
    """Место по словам человека: точное совпадение, потом вхождение («следственный» → «⚖️ Следственный комитет»)."""
    t = bare(text)
    if not t:
        return None
    for j in jobs:
        if bare(j) == t:
            return j
    for j in jobs:
        if t in bare(j) or (bare(j) and bare(j) in t):
            return j
    return None


def jobs_of(bot, guild):
    saved = bot.db.gget(guild.id, "jobs:list")
    return parse_jobs(saved) if saved else list(DEFAULT_JOBS)


def game_ids(db, gid):
    out = {}
    for r in db.all("SELECT user_id, nick, static_id FROM applications WHERE guild_id=? AND status='accepted' "
                    "ORDER BY id", gid):
        out[r["user_id"]] = (r["nick"] or "", r["static_id"] or "")
    return out


def guests_on(bot, guild):
    """Показывать ли в таблице людей не из семьи (по желанию руководства)."""
    return bot.feature(guild, "jobs:guests")


def hidden(bot, guild):
    """Чьи отметки сейчас не видны в таблице: человек на сервере есть, но он не из семьи, а показ таких выключен."""
    if guests_on(bot, guild):
        return []
    family = {m.id for m in bot.family_members(guild)}
    people = [guild.get_member(r["user_id"]) for r in
              bot.db.all("SELECT user_id FROM member_jobs WHERE guild_id=?", guild.id) if r["user_id"] not in family]
    return [m for m in people if m and not getattr(m, "bot", False)]


def roster(bot, guild):
    """→ (места, {место: [(member, строка)]}, [не отметились], [отметки на места, которых больше нет])."""
    jobs = jobs_of(bot, guild)
    guests = guests_on(bot, guild)
    ids = game_ids(bot.db, guild.id)
    members = {m.id: m for m in bot.family_members(guild)}
    by = {j: [] for j in jobs}
    other = []
    marked = set()
    for r in bot.db.all("SELECT * FROM member_jobs WHERE guild_id=?", guild.id):
        m = members.get(r["user_id"]) or guild.get_member(r["user_id"])  # отмечаться может любой на сервере
        if not m or getattr(m, "bot", False):
            continue  # ушёл с сервера — в таблице не показываем (запись остаётся, вернётся — место на месте)
        if m.id not in members and not guests:
            continue  # не из семьи, а руководство показывает только семью — отметка тоже остаётся
        marked.add(m.id)
        _nick, static = ids.get(m.id, ("", ""))
        # игровое имя из анкеты — старое (до вступления в семью фамилия другая), показываем только Static,
        # если его нет в нике на сервере
        game = f"ID {static}" if static and static not in m.display_name else ""
        line = m.mention + (f" — {game}" if game else "") + \
            (f" · {r['post']}" if r["post"] else "") + ("" if m.id in members else " · 🤝 не из семьи")
        (by[r["job"]] if r["job"] in by else other).append((m, line if r["job"] in by else f"{line} ({r['job']})"))
    for j in by:
        by[j].sort(key=lambda x: (x[0].id not in members, bot.rank_index(x[0]), x[0].display_name.lower()))
    missing = sorted([m for m in members.values() if m.id not in marked],
                     key=lambda m: (bot.rank_index(m), m.display_name.lower()))
    return jobs, by, missing, other


def contacts(jobs, by, other, room=3700):
    """По строке на место, где кто-то есть: только упоминания с пометками — на картинке на имя не нажмёшь."""
    rows = [(j, [line for _, line in by[j]]) for j in jobs if by[j]] + ([("📌 Другие места", [line for _, line in other])] if other else [])
    n = max((len(people) for _, people in rows), default=0)
    while True:
        text = "\n".join(f"**{j}:** {', '.join(people[:n])}" + (f" и ещё {len(people) - n} (`/работа кто`)" if len(people) > n else "")
                         for j, people in rows)
        if len(text) <= room or n < 2:
            return text
        n -= 1


def place_fields(name, lines, n):
    """Место работы — поля эмбеда: первые n человек, строки целиком. Не влезли в одно поле — продолжение в следующем, без заголовка."""
    rows = [line[:FIELD] for line in lines[:n]] + ([f"… и ещё {len(lines) - n} — `/работа кто`"] if len(lines) > n else [])
    parts = [rows[0]]
    for r in rows[1:]:
        if len(parts[-1]) + 1 + len(r) <= FIELD:
            parts[-1] += "\n" + r
        else:
            parts.append(r)
    return [(name if i == 0 else "\u200b", p) for i, p in enumerate(parts)]


def board_embed(bot, guild, pic=False, table=None):
    """pic — над текстом стоит картинка: цифр, пустых мест и «не отметились» в тексте уже не надо."""
    jobs, by, missing, other = table or roster(bot, guild)
    if pic:
        who = "Отметиться может любой на сервере." if guests_on(bot, guild) else "В таблице — только семья."
        people = contacts(jobs, by, other)
        return bot.embed(None, f"**Нажми кнопку со своим местом.** Сменил работу — нажми другую. {who}"
                         + (f"\nНужна помощь? Нажми на имя: откроется профиль, и можно сразу написать.\n\n{people}" if people else ""),
                         config.GOLD, guild)
    total = sum(len(v) for v in by.values()) + len(other)
    how = "**Отметь себя кнопкой ниже** — может любой на сервере." if guests_on(bot, guild) else \
        "**Отметь себя кнопкой ниже.** В таблице — только семья."
    e = bot.embed("💼 Кто где работает",
                  f"Отметились: **{total}** · ещё нет: **{len(missing)}**\n"
                  "Нужна помощь от МВД, больницы, правительства? Смотри, кто там работает, и пиши ему — нажми на имя.\n"
                  f"{how} Сменил работу — нажми другую.", config.GOLD, guild)
    e.set_footer(text="Обновляется сразу · нажми на имя — откроется профиль")
    if missing:
        left = livepanel.clip([m.mention for m in missing], FIELD, ", ")
    groups = [(f"{j} ({len(by[j])})", [f"• {line}" for _, line in by[j]]) for j in jobs if by[j]]
    if other:
        groups.append((f"📌 Другие места ({len(other)})", [f"• {line}" for _, line in other]))
    n = max((len(lines) for _, lines in groups), default=0)
    while True:  # не помещаемся в сообщение — укорачиваем самые длинные места, маленькие остаются целиком
        fields = [f for name, lines in groups for f in place_fields(name, lines, n)]
        if missing:
            fields.append((f"❔ Ещё не отметились ({len(missing)})", left))
        if n < 2 or (len(fields) <= 25 and len(e) + sum(len(a) + len(b) for a, b in fields) <= ROOM):
            break
        n -= 1
    for name, value in fields:
        e.add_field(name=name, value=value, inline=False)
    return e


def board_view(jobs):
    v = discord.ui.View(timeout=None)
    for i, j in enumerate(jobs[:MAX_JOBS]):
        v.add_item(JobButton(i, j))
    v.add_item(JobMisc("post"))
    v.add_item(JobMisc("clear"))
    return v


class JobButton(discord.ui.DynamicItem[discord.ui.Button], template=r"job:(?P<i>\d+)"):
    def __init__(self, i, name="…"):
        # эмодзи — прямо в тексте: в поле emoji Discord проверяет строго, кривой символ (★, ⏻) роняет всю панель
        super().__init__(discord.ui.Button(label=name[:80], style=discord.ButtonStyle.secondary, custom_id=f"job:{i}"))
        self.i = int(i)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["i"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Jobs")
        if cog:
            await cog.pick(inter, self.i)


class JobMisc(discord.ui.DynamicItem[discord.ui.Button], template=r"jobx:(?P<a>post|clear)"):
    def __init__(self, a):
        label, emoji, style = (("Должность", "📝", discord.ButtonStyle.primary) if a == "post"
                               else ("Убрать отметку", "🚫", discord.ButtonStyle.danger))
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"jobx:{a}"))
        self.a = a

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Jobs")
        if not cog:
            return
        if self.a == "clear":
            await cog.clear(inter)
        else:
            await cog.ask_post(inter)


class PostModal(discord.ui.Modal, title="Должность или звание"):
    post = discord.ui.TextInput(label="Кем работаешь (пусто — убрать)", required=False, max_length=40,
                                placeholder="лейтенант, врач-хирург, ведущий эфира…")

    def __init__(self, cog):
        super().__init__(timeout=600)
        self.cog = cog

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.set_post(inter, self.post.value)


class PlacesModal(discord.ui.Modal, title="Места работы"):
    places = discord.ui.TextInput(label="Через запятую (до 20)", style=discord.TextStyle.paragraph, max_length=1000)

    def __init__(self, cog, current):
        super().__init__(timeout=1200)
        self.cog = cog
        self.places.default = ", ".join(current)

    async def on_submit(self, inter: discord.Interaction):
        if not self.cog.bot.has(inter.user, config.LEAD):  # окно могло провисеть, пока человека сняли с должности
            return await inter.response.send_message("⛔ Список мест меняет руководство.", ephemeral=True)
        jobs = parse_jobs(self.places.value)
        if len(jobs) < 2:
            return await inter.response.send_message("❌ Нужно хотя бы 2 места через запятую.", ephemeral=True)
        self.cog.bot.db.gset(inter.guild.id, "jobs:list", ", ".join(jobs))
        await inter.response.send_message(f"✅ Места работы ({len(jobs)}): {', '.join(jobs)}.\nОтметки на места, "
                                          "которых больше нет, видны в «📌 Другие места» — человек перевыберет сам.",
                                          ephemeral=True)
        await self.cog.post_panels(inter.guild, True)  # кнопки поменялись — панель заново


class Jobs(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        self.locks = {}
        self.dirty = set()
        self.first_run()
        livepanel.register("jobs", self.refresh)
        self.loop.start()

    def cog_unload(self):
        self.loop.cancel()

    def first_run(self):
        """Просьба владельца: у главного сервера — списком, как раньше. Один раз: включат картинку сами — не спорим."""
        gid, db = self.bot.home_id, self.bot.db
        if gid and not db.gget(gid, "jobs:text_init"):
            db.gset(gid, "jobs:text_init", 1)
            set_action(db, gid, "jobs", "board", False)

    def on(self, guild):
        return guild is not None and self.bot.is_family(guild) and self.bot.feature(guild, "jobs")

    # ---------- панель ----------
    async def post_panels(self, guild, repost):
        if not self.on(guild) or not self.bot.ch(guild, "jobs"):
            return

        await self.bot.panel_once(guild, "jobs", "jobs", repost, functools.partial(self.panel, guild), version=PANEL_VERSION)
        await self.refresh(guild)

    async def panel(self, guild, edit=False):
        table = jobs, by, missing, other = roster(self.bot, guild)  # чужих, если их решили не показывать, здесь уже нет
        names = short_names([m for rows in (*by.values(), other) for m, _ in rows] + missing, self.bot.family(guild)["name"])
        places = [(j, [names[m.id] for m, _ in by[j]]) for j in jobs]
        if other:
            places.append(("Другие места", [names[m.id] for m, _ in other]))
        data = {"places": places, "left": [names[m.id] for m in missing], "total": sum(len(p) for _, p in places)}
        draw = panelart.jobs if self.bot.feature(guild, "jobs:board") else None  # выбрали список — картинки нет, старая с сообщения уйдёт
        return await livepanel.build(self.bot, guild, "jobs", "jobs", draw, data,
                                     lambda pic: board_embed(self.bot, guild, pic, table), board_view(jobs), edit)

    async def refresh(self, guild):
        """Правим таблицу; несколько нажатий подряд — одна правка."""
        if not self.on(guild):
            return
        self.dirty.add(guild.id)
        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            while guild.id in self.dirty:
                self.dirty.discard(guild.id)
                await asyncio.sleep(1.5)
                await self._refresh(guild)

    async def _refresh(self, guild):
        if not await livepanel.update(self.bot, guild, "jobs", "jobs", functools.partial(self.panel, guild)):
            self.bot.db.gdel(guild, "panel:jobs")  # панель удалили руками — поставим заново
            await self.post_panels(guild, False)

    @tasks.loop(hours=1)
    async def loop(self):
        """Состав меняется (приняли, уволили) — раз в час таблица догоняет; первая итерация ставит панель."""
        self.first_run()  # главный сервер мог стать известен уже после запуска
        for g in list(self.bot.home_guilds):
            try:
                if self.on(g) and self.bot.ch(g, "jobs"):
                    await self.open_channel(g)
                    if self.bot.db.gget(g, "panel:jobs"):
                        await self.refresh(g)
                    else:
                        await self.post_panels(g, False)
            except Exception:  # noqa: BLE001
                log.exception("Кто где работает: сбой обновления")

    async def open_channel(self, guild):
        """Канал видят все на сервере (отмечаться может любой), писать — нет. Один раз: если руками закроют —
        не трогаем."""
        if self.bot.db.gget(guild, "jobs:public"):
            return
        c = self.bot.ch(guild, "jobs")
        if not c:
            return
        try:
            ow = c.overwrites_for(guild.default_role)
            ow.update(view_channel=True, read_message_history=True, send_messages=False, add_reactions=False,
                      create_public_threads=False, create_private_threads=False)
            await c.set_permissions(guild.default_role, overwrite=ow, reason="Кто где работает: видят все")
            self.bot.db.gset(guild, "jobs:public", 1)
        except discord.HTTPException as e:
            log.warning("Кто где работает: не открыл канал всем — %s", e)

    @loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(90)  # пусть сборка сервера досоздаст канал

    # ---------- кнопки ----------
    def member_of(self, inter):
        g = inter.guild
        m = g.get_member(inter.user.id) if g else None
        return m if m and not m.bot else None  # отмечаться может любой человек на сервере

    def refuse(self, inter):
        """Почему кнопка или окно сейчас не сработает — проверяем на каждое нажатие. Всё в порядке — None."""
        if not self.on(inter.guild):
            return "Таблица сейчас выключена."
        return None if self.member_of(inter) else "Отмечаться может только тот, кто есть на сервере."

    async def pick(self, inter, i):
        g, m = inter.guild, self.member_of(inter)
        if why := self.refuse(inter):
            return await inter.response.send_message(why, ephemeral=True)
        jobs = jobs_of(self.bot, g)
        if not 0 <= i < len(jobs):
            return await inter.response.send_message("Такого места уже нет — таблица сейчас обновится.",
                                                     ephemeral=True)
        old = self.set_job(g, m.id, jobs[i])
        was = f" (было: {old})" if old and old != jobs[i] else ""
        note = "\nℹ️ В таблице сейчас показывают только семью, поэтому тебя там не видно. Отметка сохранена." \
            if m in hidden(self.bot, g) else ""
        await inter.response.send_message(f"✅ Записал: ты работаешь — **{jobs[i]}**{was}.\nХочешь указать звание "
                                          f"или должность — кнопка «📝 Должность».{note}", ephemeral=True)
        self.bot.spawn(self.refresh(g))

    def set_job(self, guild, uid, job, post=None):
        """→ прежнее место (или None). Новое место — должность сбрасывается (если не передана)."""
        row = self.bot.db.one("SELECT job, post FROM member_jobs WHERE guild_id=? AND user_id=?", guild.id, uid)
        keep = row["post"] if row and row["job"] == job else None
        self.bot.db.q("INSERT OR REPLACE INTO member_jobs(guild_id, user_id, job, post, updated) VALUES(?,?,?,?,?)",
                      guild.id, uid, job, post if post is not None else keep, int(time.time()))
        return row["job"] if row else None

    async def clear(self, inter):
        if why := self.refuse(inter):
            return await inter.response.send_message(why, ephemeral=True)
        self.bot.db.q("DELETE FROM member_jobs WHERE guild_id=? AND user_id=?", inter.guild.id, inter.user.id)
        await inter.response.send_message("🚫 Отметку убрал.", ephemeral=True)
        self.bot.spawn(self.refresh(inter.guild))

    async def ask_post(self, inter):
        if why := self.refuse(inter):
            return await inter.response.send_message(why, ephemeral=True)
        if not self.bot.db.one("SELECT 1 FROM member_jobs WHERE guild_id=? AND user_id=?", inter.guild.id, inter.user.id):
            return await inter.response.send_message("Сначала нажми кнопку места, где работаешь.", ephemeral=True)
        await inter.response.send_modal(PostModal(self))

    async def set_post(self, inter, text):
        if why := self.refuse(inter):
            return await inter.response.send_message(why, ephemeral=True)
        post = " ".join((text or "").split())[:40] or None
        self.bot.db.q("UPDATE member_jobs SET post=?, updated=? WHERE guild_id=? AND user_id=?",
                      post, int(time.time()), inter.guild.id, inter.user.id)
        await inter.response.send_message(f"✅ Должность: **{post}**." if post else "✅ Должность убрал.",
                                          ephemeral=True)
        self.bot.spawn(self.refresh(inter.guild))

    # ---------- речь ----------
    def speech(self, guild, place=None, user=None):
        """Справка «кто в МВД» / «где работает Петя» / «кто где работает»."""
        if not self.on(guild):
            return "💼 «Кто где работает» выключено в `/настройки`."
        jobs, by, missing, other = roster(self.bot, guild)
        if user is not None:
            r = self.bot.db.one("SELECT job, post FROM member_jobs WHERE guild_id=? AND user_id=?", guild.id, user.id)
            if not r:
                return f"💼 {user.mention} ещё не отметил, где работает."
            return f"💼 {user.mention} — **{r['job']}**" + (f", {r['post']}" if r["post"] else "") + "."
        if place:
            j = find_job(jobs, place)
            if not j:
                return f"💼 Такого места в списке нет. Есть: {', '.join(jobs)}."
            rows = by[j]
            return (f"💼 **{j}** ({len(rows)}):\n" + "\n".join(f"• {line}" for _, line in rows)) if rows else \
                f"💼 В «{j}» из наших пока никто не отметился."
        parts = [f"**{j}**: " + ", ".join(m.mention for m, _ in by[j]) for j in jobs if by[j]]
        ch = self.bot.ch(guild, "jobs")
        tail = f"\nТаблица — {ch.mention}." if ch else ""
        return ("💼 Кто где работает:\n" + "\n".join(parts) + f"\nЕщё не отметились: {len(missing)}." + tail) \
            if parts else "💼 Пока никто не отметился." + tail

    # ---------- команды ----------
    group = app_commands.Group(name="работа", description="Кто где работает в игре")

    async def job_auto(self, inter: discord.Interaction, current: str):
        cur = bare(current)
        return [app_commands.Choice(name=j[:100], value=j[:100]) for j in jobs_of(self.bot, inter.guild)
                if cur in bare(j)][:25]

    @group.command(name="кто", description="Кто где работает (или кто в конкретном месте)")
    @app_commands.rename(place="место")
    @app_commands.autocomplete(place=job_auto)
    async def who_cmd(self, inter: discord.Interaction, place: str | None = None):
        first, *rest = chunks(self.speech(inter.guild, place), most=10)  # сюда ведёт «и ещё N» из таблицы — отвечаем целиком
        await inter.response.send_message(first, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        for part in rest:
            await inter.followup.send(part, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="места", description="Список мест работы (кнопки в таблице) — руководство")
    @staff_only(config.LEAD)
    async def places_cmd(self, inter: discord.Interaction):
        if not self.on(inter.guild):
            return await inter.response.send_message("Включи «💼 Кто где работает» в `/настройки`.", ephemeral=True)
        await inter.response.send_modal(PlacesModal(self, jobs_of(self.bot, inter.guild)))

    @group.command(name="отметить", description="Отметить, где работает человек — руководство")
    @app_commands.rename(member="участник", place="место", post="должность")
    @app_commands.autocomplete(place=job_auto)
    @staff_only(config.LEAD)
    async def mark_cmd(self, inter: discord.Interaction, member: discord.Member, place: str, post: str | None = None):
        if not self.on(inter.guild):
            return await inter.response.send_message("Включи «💼 Кто где работает» в `/настройки`.", ephemeral=True)
        if member.bot:
            return await inter.response.send_message("Это бот.", ephemeral=True)
        j = find_job(jobs_of(self.bot, inter.guild), place)
        if not j:
            return await inter.response.send_message("Такого места нет в списке — `/работа места`.", ephemeral=True)
        self.set_job(inter.guild, member.id, j, " ".join((post or "").split())[:40] or None)
        note = "\nℹ️ Этот человек не из семьи, а в таблице сейчас только семья — его там не видно (`/работа показывать`)." \
            if member in hidden(self.bot, inter.guild) else ""
        await inter.response.send_message(f"✅ {member.mention} — **{j}**.{note}", ephemeral=True)
        self.bot.spawn(self.refresh(inter.guild))

    @group.command(name="показывать", description="Кого показывать в таблице: всех или только семью — руководство")
    @app_commands.rename(who="кого")
    @app_commands.describe(who="«Только семью» — люди не из семьи пропадут из таблицы, их отметки сохранятся")
    @app_commands.choices(who=[app_commands.Choice(name="Всех, кто отметился", value="all"),
                               app_commands.Choice(name="Только семью", value="family")])
    @staff_only(config.LEAD)
    async def show_cmd(self, inter: discord.Interaction, who: str):
        g = inter.guild
        if not self.on(g):
            return await inter.response.send_message("Включи «💼 Кто где работает» в `/настройки`.", ephemeral=True)
        set_action(self.bot.db, g.id, "jobs", "guests", who == "all")
        log.warning("Кто где работает «%s»: показывать %s (%s)", g.name, who, inter.user)
        if who == "all":
            text = "✅ В таблице — все, кто отметился. Люди не из семьи — с пометкой «🤝 не из семьи»."
        else:
            n = len(hidden(self.bot, g))
            text = "✅ В таблице — только семья. " + (
                f"Скрыл отметок: **{n}**. Они не удалены: вернёшь показ или примешь человека — появятся снова."
                if n else "Скрывать пока некого: люди не из семьи не отмечались.")
        await inter.response.send_message(text + "\nТо же самое — на сайте: «Модули» → «Кто где работает».", ephemeral=True)
        self.bot.spawn(self.refresh(g))


async def setup(bot):
    bot.add_dynamic_items(JobButton, JobMisc)
    await bot.add_cog(Jobs(bot))
