# -*- coding: utf-8 -*-
"""ИИ и автоматизация (Фаза 4). Модуль «auto» в /настройки, действия:
• search  — поиск в интернете: Gemini с поиском Google (бесплатно, на ключе Gemini семьи), запасной —
            официальное API DuckDuckGo. Сайты не скрейпим и антибот-защиту не обходим. Речь: web_search {"query"}.
• missed  — «что я пропустил»: ИИ-сводка видимых человеку каналов семьи за N часов. /пропустил, речь missed.
• drafts  — ИИ-черновики: анонс, ивент, пиар-пост, набор, поздравление. /черновик → опубликовать / ещё / запланировать.
• schedule — отложенные объявления (таблица scheduled, время по Москве). /запланировать, /запланированные,
            речь announce {"at": "в 20:00"}.
• relay   — ретранслятор (по умолчанию выкл): канал-источник (куда приходят анонсы через Discord «Подписаться»)
            → ИИ вытаскивает суть → пост в канал новостей сразу или черновиком на подтверждение (relay:*)."""
import asyncio
import datetime as dt
import io
import json
import logging
import time
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.ai import _Paid
from core import anything, character, config, family, livepanel, net, sitepost, uploads, vision
from core.botcore import guarded, safe_dm, staff_only
from core.parse import parse_when as _parse_when

log = logging.getLogger("family-bot.auto")
FAILED_KEEP = 30 * 86400  # столько лежит картинка объявления, которое не вышло
SCHED_LATE = 2 * 3600    # объявление опоздало больше — само не выходит, решает автор
REMIND_LATE, GATHER_LATE = 3 * 3600, 15 * 60  # напоминание человеку · голосовой призыв на сбор
RELAY_AT_ONCE, RELAY_BUDGET = 3, 8 * 60  # ретранслятор: семей разом · после скольких секунд новую новость не начинаем
SCHED_PAGE = 20          # объявлений на странице /запланированные
UA = {"User-Agent": "DiscordFamilyBot/1.0 (self-hosted Discord bot; aiohttp)"}  # честно: мы бот
MSK = dt.timezone(dt.timedelta(hours=config.GATHER_UTC_OFFSET))
POSTERS = config.LEAD + ["events"]  # публикуют объявления и черновики
DRAFT_KINDS = {"announce": "объявление для семьи", "event": "описание ивента/мероприятия",
               "pr": "пиар-пост семьи для других серверов (набор, кто мы такие)",
               "recruit": "объявление о наборе в семью", "congrats": "поздравление"}
MISSED_CHANNELS = ["news", "chat", "gather", "ideas", "achievements", "flood", "treaties", "market", "market_chat",
                   "friends_chat", "guides", "newbie_q"]

MISSED_MUST = ("news", "gather")  # объявления и сборы попадают в сводку всегда, сколько бы ни болтали в остальных каналах
MISSED_CHARS, MUST_CHARS = 9000, 4500  # всего текста для ИИ; из них — не больше на объявления и сборы

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, author_id INTEGER, title TEXT, text TEXT,
    ping_all INTEGER DEFAULT 0, voice INTEGER DEFAULT 0, run_at INTEGER NOT NULL, status TEXT DEFAULT 'wait',
    created INTEGER);
CREATE INDEX IF NOT EXISTS ix_scheduled ON scheduled(status, run_at);
CREATE TABLE IF NOT EXISTS reminders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, kind TEXT NOT NULL, channel_id INTEGER,
    user_id INTEGER, text TEXT, run_at INTEGER NOT NULL, status TEXT DEFAULT 'wait');
CREATE INDEX IF NOT EXISTS ix_reminders ON reminders(status, run_at);
CREATE TABLE IF NOT EXISTS relay_posts(
    guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL, title TEXT, text TEXT, status TEXT, ts INTEGER,
    PRIMARY KEY(guild_id, message_id));
"""


# ─────────────────────────────── время «по-человечески» ───────────────────────────────
def parse_when(text, base=None):
    """«20:00», «завтра 18:30», «через 2 часа», «25.11 19:00», «в 9» (по Москве) → unix-время в будущем или None.
    Общий разборщик (core/parse.py): не дальше 60 дней."""
    t = _parse_when(text, base, max_days=60, grace_min=0)
    return int(t.timestamp()) if t and t.timestamp() > dt.datetime.now(dt.timezone.utc).timestamp() else None


# ─────────────────────────────── поиск ───────────────────────────────
ASK_GAP = 6  # секунд между вопросами одного человека


async def web_search(query, n=5):
    """Запасной поиск без ключей — официальное API мгновенных ответов DuckDuckGo: [{title, url, snippet}].
    Хорошо находит конкретные названия (город, игра, человек), на вопросы целиком отвечает редко."""
    q = str(query or "").strip()[:200]
    if not q:
        return []
    out = []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), headers=UA) as s:
            async with s.get("https://api.duckduckgo.com/", params={"q": q, "format": "json", "no_html": 1,
                                                                     "skip_disambig": 1, "kl": "ru-ru"}) as r:
                d = json.loads(await r.text()) if r.status in (200, 202) else {}
    except Exception as e:
        log.warning("Поиск DuckDuckGo: %s", type(e).__name__)
        return []
    if d.get("AbstractText"):
        out.append({"title": d.get("Heading") or q, "url": d.get("AbstractURL") or "", "snippet": d["AbstractText"][:600]})
    if d.get("Answer"):
        out.append({"title": "Ответ", "url": "", "snippet": str(d["Answer"])[:300]})
    for t in d.get("RelatedTopics") or []:
        if isinstance(t, dict) and t.get("Text"):
            out.append({"title": t["Text"][:80], "url": t.get("FirstURL") or "", "snippet": t["Text"][:300]})
        if len(out) >= n:
            break
    return out


# ─────────────────────────────── UI ───────────────────────────────
class WhenModal(discord.ui.Modal, title="Когда опубликовать?"):
    when = discord.ui.TextInput(label="Когда (по Москве)", placeholder="20:00 · завтра 18:30 · через 2 часа · 25.11 19:00",
                                max_length=40)

    def __init__(self, cog, title_, text, ping_all=False, voice=False, image=None):
        super().__init__()
        self.cog, self.title_, self.text, self.ping_all, self.voice = cog, title_, text, ping_all, voice
        self.image = image

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.send_message(
            self.cog.schedule(inter.guild, inter.user, self.title_, self.text, self.when.value, self.ping_all,
                              self.voice, image=self.image), ephemeral=True)


class AnnounceLaterModal(discord.ui.Modal, title="Отложенное объявление"):
    head = discord.ui.TextInput(label="Заголовок", max_length=200)
    body = discord.ui.TextInput(label="Текст", style=discord.TextStyle.paragraph, max_length=3500)

    def __init__(self, cog, when, ping_all, voice):
        super().__init__()
        self.cog, self.when, self.ping_all, self.voice = cog, when, ping_all, voice

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.send_message(
            self.cog.schedule(inter.guild, inter.user, self.head.value, self.body.value, self.when, self.ping_all,
                              self.voice), ephemeral=True)


COVER_OPTS = [("ai", "🎨", "Обложка от ИИ", "Картинка нейросети + заголовок"),
              ("plain", "🟨", "Обложка без рисунка", "Фон семьи + заголовок, быстро"),
              ("own", "🖼", "Своя картинка", "Та, что приложил к /черновик"),
              ("none", "🚫", "Без картинки", "Только текст")]


class DraftView(discord.ui.View):
    def __init__(self, cog, author_id, kind, topic, title_, text, own=None):
        super().__init__(timeout=840)  # меньше 15 минут: дольше Discord не даёт править ответ на команду
        self.last = None      # последнее нажатие (или сама команда) — через него снимем кнопки
        self.cog, self.author_id, self.kind, self.topic, self.title_, self.text = cog, author_id, kind, topic, title_, text
        self.own = own        # (имя, байты) — картинка, приложенная к команде
        self.image = own      # что уйдёт с объявлением
        self.mode = "own" if own else "none"
        self.busy = False     # уже публикуем: второе нажатие не должно выложить объявление ещё раз
        self.pic = discord.ui.Select(placeholder="🖼 Картинка к объявлению…", row=1, options=[
            discord.SelectOption(label=label, value=k, emoji=em, description=desc, default=k == self.mode)
            for k, em, label, desc in COVER_OPTS if k != "own" or own])
        self.pic.callback = self.pick_image
        self.add_item(self.pic)

    async def show(self, inter):
        e = self.cog.draft_embed(inter.guild, self.title_, self.text)
        files = []
        if self.image:
            files = [discord.File(io.BytesIO(self.image[1]), filename=self.image[0])]
            e.set_image(url=f"attachment://{self.image[0]}")
        for o in self.pic.options:
            o.default = o.value == self.mode
        await inter.edit_original_response(embed=e, attachments=files, view=self)
        self.last = inter

    async def on_timeout(self):
        if self.last is None:
            return
        try:
            await self.last.edit_original_response(content="⌛ Черновик устарел — вызови `/черновик` ещё раз.", view=None)
        except livepanel.NET:
            pass  # человек закрыл сообщение или Discord уже не даёт его править

    async def pick_image(self, inter: discord.Interaction):
        self.mode = self.pic.values[0]
        await inter.response.defer()
        if self.mode == "own":
            self.image = self.own
        elif self.mode == "none":
            self.image = None
        else:
            await inter.followup.send("🎨 Рисую обложку… до минуты." if self.mode == "ai" else "Делаю обложку…",
                                      ephemeral=True)
            png = await self.cog.cover_png(inter.guild, self.title_, self.text, self.mode)
            self.image = ("cover.png", png) if png else None
            if not png:
                self.mode = "none"
        await self.show(inter)

    async def interaction_check(self, inter):
        if inter.user.id != self.author_id:
            await inter.response.send_message("Это не твой черновик.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Опубликовать", emoji="📢", style=discord.ButtonStyle.success)
    async def pub(self, inter: discord.Interaction, _):
        if not inter.client.has(inter.user, POSTERS):
            return await inter.response.send_message("⛔ Публикуют Глава, зам, совет и организаторы.", ephemeral=True)
        if self.busy:
            return await inter.response.send_message("⏳ Уже публикую.", ephemeral=True)
        self.busy = True
        try:
            await inter.response.edit_message(content="⏳ Публикую…", view=None)  # картинка уходит в Discord дольше трёх секунд
            c = await self.cog.post_announce(inter.guild, inter.user, self.title_, self.text, image=self.image)
        except Exception as e:
            self.busy = False
            log.warning("Черновик не опубликован: %s", str(e)[:150])
            if inter.response.is_done():
                await inter.edit_original_response(content=None, view=self)  # кнопки — назад, можно попробовать ещё раз
            if not isinstance(e, livepanel.NET):
                raise
            if inter.response.is_done():
                await inter.followup.send(f"❌ Не вышло: {self.cog.why_not(inter.guild, None, self.image, e)}.", ephemeral=True)
            return
        self.stop()
        await inter.edit_original_response(content=f"📢 Опубликовано в {c.mention}." if c else "❌ Нет канала объявлений.", view=None)

    @discord.ui.button(label="Другой вариант", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def again(self, inter: discord.Interaction, _):
        await inter.response.defer()
        title_, text = await self.cog.draft(inter.guild, self.kind, self.topic)
        if not text:
            return await inter.followup.send(title_ or "ИИ не ответил.", ephemeral=True)
        self.title_, self.text = title_, text
        if self.mode in ("ai", "plain"):  # обложка с заголовком — под новый текст
            png = await self.cog.cover_png(inter.guild, title_, text, self.mode)
            self.image = ("cover.png", png) if png else self.image
        await self.show(inter)

    @discord.ui.button(label="Запланировать", emoji="⏰", style=discord.ButtonStyle.primary)
    async def later(self, inter: discord.Interaction, _):
        if not inter.client.has(inter.user, POSTERS):
            return await inter.response.send_message("⛔ Публикуют Глава, зам, совет и организаторы.", ephemeral=True)
        await inter.response.send_modal(WhenModal(self.cog, self.title_, self.text, image=self.image))


FEED_FIELD, FEED_ITEMS = 20_000, 20  # знаков в одном поле и записей из ленты: чужая лента не должна занимать бота надолго


def parse_feed(xml_text):
    """RSS 2.0 / Atom → [(ссылка, заголовок, текст, картинка)] (стандартная библиотека, без feedparser).
    Регулярки — только линейные (`[^<>]`, а не `[^>]`): разбор идёт в главном цикле, а ленту задаёт чужая семья."""
    import html
    import re as _re
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    strip = lambda t: _re.sub(r"\s+", " ", _re.sub(r"<[^<>]+>", " ", html.unescape((t or "")[:FEED_FIELD]))).strip()  # noqa: E731
    out = []
    for it in root.iter():
        tag = it.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        get = {c.tag.rsplit("}", 1)[-1]: c for c in it}
        link = get.get("link")
        href = (link.get("href") or link.text) if link is not None else None
        title = strip(get["title"].text) if "title" in get else ""
        body = next((strip(get[k].text) for k in ("description", "summary", "content") if k in get and get[k].text), "")
        guid = (get["guid"].text if "guid" in get else None) or (get["id"].text if "id" in get else None) or href or title
        if guid:
            out.append((guid.strip()[:FEED_FIELD], title, body, feed_image(it)))
            if len(out) >= FEED_ITEMS:
                break
    return out


def feed_image(item):
    """Картинка записи RSS: enclosure/media:content/media:thumbnail или первый <img> в тексте → https-ссылка или None."""
    import re as _re
    for c in item.iter():
        tag = c.tag.rsplit("}", 1)[-1]
        url = c.get("url") or ""
        if tag in ("enclosure", "content", "thumbnail") and url.startswith("https://") and (
                tag != "enclosure" or str(c.get("type", "")).startswith("image/")) and (
                tag != "content" or str(c.get("medium", "image")) == "image"):
            return url
        if tag in ("description", "summary", "content", "encoded") and c.text:
            m = _re.search(r"<img[^<>]+src=[\"'](https://[^\"'<>]+)", c.text[:FEED_FIELD])
            if m:
                return m.group(1)
    return None


def message_image(message):
    """Фото из сообщения-источника: вложение-картинка или картинка/превью эмбеда → https-ссылка или None."""
    for a in getattr(message, "attachments", ()) or ():
        if str(getattr(a, "content_type", "") or "").startswith("image/"):
            return a.url
    for e in getattr(message, "embeds", ()) or ():
        for part in (getattr(e, "image", None), getattr(e, "thumbnail", None)):
            url = getattr(part, "url", None) if part else None
            if isinstance(url, str) and url.startswith("https://"):
                return url
    return None


def feed_id(guid):
    """Стабильный отрицательный номер записи RSS (у сообщений Discord номера положительные — не пересекутся)."""
    import hashlib
    return -int(hashlib.md5(guid.encode("utf-8")).hexdigest()[:15], 16)


def share_out(groups, budget):
    """Поделить место между каналами: groups — [[строки от старых к новым], …] → то же, но в сумме не длиннее budget.
    Каналу, где мало пишут, хватает его доли, остаток достаётся шумным; из каждого берём последние строки."""
    out = [[] for _ in groups]
    order = sorted(range(len(groups)), key=lambda i: sum(len(x) + 1 for x in groups[i]))
    for n, i in enumerate(order):
        room = share = budget // (len(order) - n)
        for line in reversed(groups[i]):
            if len(line) + 1 > room:
                break
            out[i].insert(0, line)
            room -= len(line) + 1
        budget -= share - room
    return out


RELAY_LOOK = {"pub": ("Опубликовать", "📰", discord.ButtonStyle.success),
              "skip": ("Пропустить", "✖️", discord.ButtonStyle.secondary),
              "redo": ("Всё равно сделать новость", "📰", discord.ButtonStyle.primary)}
RELAY_BACK = 24 * 3600   # сколько назад догоняем пропущенное в канале-источнике (бот был выключен, ИИ не отвечал)
COVER_SEC = 60           # дольше рисунок к новости не ждём: 3 попытки с повторами могли тянуться десять минут и больше
RELAY_TELL = 3           # столько раз черновик не дошёл до бот-команд — говорим владельцу сервера
RELAY_RESEND = 7 * 86400  # недоставленный готовый черновик досылаем из базы, пока он не старше этого
RELAY_TRIES = 6          # попыток ИИ на одну новость (раз в 20 минут), потом — честно пишем в бот-команды


def message_text(message):
    """Весь текст новости: сообщение, эмбеды (с полями) и пересланное сообщение (у «Переслать» свой content пуст)."""
    out = []
    for m in (message, *(getattr(message, "message_snapshots", None) or ())):
        out.append(getattr(m, "content", "") or "")
        for e in getattr(m, "embeds", None) or ():
            out += [e.title or "", e.description or ""]
            out += [f"{f.name}: {f.value}" for f in getattr(e, "fields", None) or ()]
    return "\n".join(x for x in out if x).strip()


class RelayButton(discord.ui.DynamicItem[discord.ui.Button], template=r"relay:(?P<a>pub|skip|redo):(?P<m>-?\d+)"):
    def __init__(self, a, mid):
        label, emoji, style = RELAY_LOOK[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"relay:{a}:{mid}"))
        self.a, self.mid = a, mid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["m"]))

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Automation").relay_decide(inter, self.a, self.mid)


class LateButton(discord.ui.DynamicItem[discord.ui.Button], template=r"schl:(?P<a>pub|del):(?P<id>\d+)"):
    """Под письмом автору: объявление не вышло само — опубликовать сейчас или не нужно. Работает и в личке."""

    def __init__(self, a, rid):
        label, emoji, style = (("Опубликовать", "📢", discord.ButtonStyle.success) if a == "pub" else
                               ("Не нужно", "🗑", discord.ButtonStyle.secondary))
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"schl:{a}:{rid}"))
        self.a, self.rid = a, rid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Automation").late_decide(inter, self.a, self.rid)


class CancelSelect(discord.ui.Select):
    def __init__(self, cog, rows):
        self.cog = cog
        super().__init__(placeholder="Отменить объявление…", options=[
            discord.SelectOption(label=f"№{r['id']} · {sitepost.head(r, 80)}", value=str(r["id"]),
                                 description=dt.datetime.fromtimestamp(r["run_at"], MSK).strftime("%d.%m %H:%M МСК"))
            for r in rows[:25]])

    async def callback(self, inter: discord.Interaction):
        rid = int(self.values[0])
        r = self.cog.bot.db.one("SELECT * FROM scheduled WHERE id=? AND guild_id=?", rid, inter.guild.id)
        if not r or r["status"] != "wait":
            return await inter.response.send_message("Уже не в очереди.", ephemeral=True)
        if r["author_id"] != inter.user.id and not inter.client.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Отменить может автор или руководство.", ephemeral=True)
        self.cog.bot.db.q("UPDATE scheduled SET status='cancel' WHERE id=?", rid)
        livepanel.touch(self.cog.bot, inter.guild, "hub_lead")
        uploads.drop_post(r["guild_id"], r["image"] if "image" in r.keys() else None)
        await inter.response.edit_message(content=f"🗑 Объявление №{rid} отменено.", view=None)


class SchedView(discord.ui.View):
    """/запланированные: страница очереди, отмена и листание."""

    def __init__(self, cog, guild, rows, page=0):
        super().__init__(timeout=300)
        self.cog, self.guild, self.rows = cog, guild, rows
        self.pages = max(1, (len(rows) + SCHED_PAGE - 1) // SCHED_PAGE)
        self.page = page % self.pages
        self.add_item(CancelSelect(cog, self.shown()))
        if self.pages > 1:
            for emoji, step in (("◀️", -1), ("▶️", 1)):
                b = discord.ui.Button(emoji=emoji, style=discord.ButtonStyle.secondary, row=1)
                b.callback = self.turn(step)
                self.add_item(b)

    def shown(self):
        return self.rows[self.page * SCHED_PAGE:(self.page + 1) * SCHED_PAGE]

    def turn(self, step):
        async def go(inter):
            v = SchedView(self.cog, self.guild, self.cog.queue(self.guild) or self.rows, self.page + step)
            await inter.response.edit_message(embed=v.embed(), view=v)
        return go

    def embed(self):
        lines = [f"№{r['id']} · <t:{r['run_at']}:f> · «{discord.utils.escape_markdown(sitepost.head(r))}» — <@{r['author_id']}>"
                 for r in self.shown()]
        e = self.cog.bot.embed("⏰ В очереди", "\n".join(lines)[:4096], config.COLOR, self.guild)
        e.set_footer(text=f"Всего {len(self.rows)}" + (f" · страница {self.page + 1} из {self.pages}" if self.pages > 1 else ""))
        return e


# ─────────────────────────────── ког ───────────────────────────────
class Automation(commands.Cog):
    relay = app_commands.Group(name="ретранслятор", description="Внешние анонсы → коротко и по делу в новости семьи",
                               default_permissions=discord.Permissions(manage_guild=True), guild_only=True)

    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        sitepost.ensure(bot.db)  # картинка объявления (файл в uploads/), у сообщений с сайта — ещё канал, цвет, пинг
        for col in ("image", "cover"):  # фото исходной новости (ссылка) и готовая обложка (файл в uploads/…/posts)
            if col not in bot.db._cols("relay_posts"):
                bot.db.c.execute(f"ALTER TABLE relay_posts ADD COLUMN {col} TEXT")
        for col, kind in (("raw", "TEXT"), ("source", "TEXT"), ("reason", "TEXT"), ("tries", "INTEGER DEFAULT 0"),
                          ("shown", "INTEGER")):  # черновик: 1 — дошёл до бот-команд, 0 и меньше — нет (сколько раз не вышло)
            if col not in bot.db._cols("relay_posts"):  # исходный текст и почему новость не вышла
                bot.db.c.execute(f"ALTER TABLE relay_posts ADD COLUMN {col} {kind}")
        bot.db.c.commit()
        self._search_last = {}
        self._relay_busy = set()  # (сервер, новость) — сейчас в работе: слушатель и цикл не делают одно и то же дважды
        self.sched_loop.start()
        self.rss_loop.start()

    def cog_unload(self):
        self.sched_loop.cancel()
        self.rss_loop.cancel()

    def on(self, guild, act):
        return self.bot.feature(guild, f"auto:{act}")

    async def gate(self, inter, act):
        if self.on(inter.guild, act):
            return True
        await inter.response.send_message("⚫ Эта функция у семьи выключена — `/настройки` → «Автоматизация».",
                                          ephemeral=True)
        return False

    # ---------- любые вопросы и поиск ----------
    async def ask_claude(self, guild, user_id, query, message, history):
        """Claude отвечает как обычная нейросеть и сам ищет в интернете. Не вышло или человек исчерпал свой лимит — None: ответит бесплатный."""
        ai, db, member = self.bot.ai_for(guild), self.bot.db, guild.get_member(user_id)
        if not ai.is_claude or anything.used(db, guild.id, 0) >= self.bot.num(guild, "ask_daily"):
            return None  # платный поиск — в пределах дневного потолка семьи
        lead = member is not None and self.bot.has(member, config.LEAD)
        if not lead and anything.used(db, guild.id, user_id) >= self.bot.num(guild, "ask_person"):
            return None
        voice, ch = getattr(message, "voice", False) is True, getattr(message, "channel", None)
        nsfw = bool(getattr(ch, "is_nsfw", lambda: False)())
        said = " ".join(str(getattr(message, "content", "") or "").split())[:4000]  # модель могла пересказать вопрос короче, чем он был
        question = query if not said or voice else f"{said}\n(коротко: {query})" if query[:60].lower() not in said.lower() else said
        system = self.bot.brand(guild, character.apply(anything.SYSTEM + (anything.VOICE if voice else ""), db, guild.id, nsfw))
        prompt = anything.USER.format(history=history, name=getattr(member, "display_name", "человек"), where=" голосом" if voice else "", question=question)
        try:
            images = await vision.read_images(message) if message is not None and vision.has_images(message) else None
            text, src = await ai.research(system, prompt, max_tokens=500 if voice else 2500, images=images)
        except Exception as e:  # noqa: BLE001 — лимит, сеть, отказ: дальше ответит бесплатный ИИ
            log.warning("Вопрос обо всём: Claude — %s", str(e)[:200])
            if isinstance(e, _Paid):
                anything.spend(db, guild.id, user_id)
            return None
        anything.spend(db, guild.id, user_id)
        return text if voice else f"{text}\n\n{anything.links(src)}".strip()

    async def search_answer(self, guild, user_id, query, message=None, history=""):
        """Ответ на любой вопрос не о семье (message — само сообщение: полный текст, картинки, голос)."""
        if not self.on(guild, "search"):
            return "🔎 Вопросы обо всём и поиск в интернете у семьи выключены (`/настройки` → «Автоматизация»)."
        query = str(query or "").strip()[:1500]
        if not query:
            return "🔎 А искать-то что?"
        if time.monotonic() - self._search_last.get(user_id, float("-inf")) < ASK_GAP:
            return f"🔎 Не так часто — дай передохнуть, секунд {ASK_GAP}."
        self._search_last[user_id] = time.monotonic()
        own = await self.ask_claude(guild, user_id, query, message, history)
        if own:
            return own
        ai = self.bot.ai_for(guild)
        system = self.bot.brand(guild, f"Ты Швейцар — помощник RP-семьи «{config.FAMILY}». Найди в интернете и ответь "
                                       "коротко (до 5 предложений), по-русски, в своём дерзком стиле, но точно, со "
                                       "свежими фактами. Не нашёл — так и скажи, не выдумывай.")
        # 1) Gemini + поиск Google — бесплатно на ключе Gemini семьи
        if ai.keys.get("gemini"):
            try:
                text, src = await ai.grounded(system, query, max_tokens=450)
                seen, links = set(), []
                for title_, url in src:
                    if url and title_ not in seen:
                        seen.add(title_)
                        links.append(f"[{title_[:40] or 'источник'}](<{url}>)")
                return text[:1600] + (f"\n\n🔎 {' · '.join(links[:3])}" if links else "")
            except Exception as e:
                log.warning("Поиск Gemini: %s", str(e)[:150])
        # 2) запасной — DuckDuckGo (мгновенные ответы)
        results = await web_search(query)
        if results and ai.on:
            try:
                text = await ai.ask(system + " Отвечай только по этим найденным данным.",
                                    json.dumps({"вопрос": query, "найдено": results}, ensure_ascii=False), max_tokens=450)
                url = next((r["url"] for r in results if r["url"]), "")
                return text[:1600] + (f"\n\n🔎 <{url}>" if url else "")
            except Exception:
                pass
        if results:
            return "🔎 Нашёл:\n" + "\n".join(f"• {r['snippet'][:200]}" + (f" <{r['url']}>" if r["url"] else "")
                                             for r in results[:3])
        if not ai.keys.get("gemini"):
            return ("🔎 Ничего не нашёл. Для нормального поиска в интернете нужен бесплатный ключ Gemini — "
                    "руководство вставляет его командой `/ии ключ` (aistudio.google.com).")
        return f"🔎 По «{query[:80]}» ничего толком не нашёл — или поиск сейчас перегружен. Попробуй позже."

    # ---------- что я пропустил ----------
    async def missed(self, member, hours=12, voice=False):
        """voice=True — коротко и без разметки, для озвучки при входе в войс (Persona.catchup)."""
        g = member.guild
        if voice and not (self.on(g, "missed") and self.bot.ai_for(g).on):
            return None  # вслух про выключенную функцию не рассказываем
        if not self.on(g, "missed"):
            return "Сводка «что пропустил» у семьи выключена (`/настройки` → «Автоматизация»)."
        hours = max(1, min(72, int(hours or 12)))
        since = discord.utils.utcnow() - dt.timedelta(hours=hours)
        must, rest = [], []
        for key in MISSED_CHANNELS:
            ch = self.bot.ch(g, key)
            if not isinstance(ch, discord.TextChannel) or not ch.permissions_for(member).read_message_history:
                continue
            lines = []
            try:
                async for m in ch.history(after=since, limit=60, oldest_first=False):  # последние 60, а не первые
                    text = m.content or ""
                    if m.embeds:
                        e = m.embeds[0]
                        text = f"{e.title or ''} {e.description or ''} {text}"
                    text = " ".join(text.split())[:350 if key in MISSED_MUST else 220]
                    if text and m.author.id != member.id:
                        who = "бот" if m.author.bot else m.author.display_name
                        lines.insert(0, f"[#{ch.name}] {who}: {text}")
            except discord.HTTPException:
                pass  # что успели прочитать — в сводку
            if lines:
                (must if key in MISSED_MUST else rest).append(lines)
        rows = self.bot.db.all("SELECT text FROM chronicle WHERE guild_id=? AND created_at>? ORDER BY id DESC LIMIT 10",
                               g.id, since.isoformat())
        if rows:
            rest.append([f"[летопись] {str(r['text'])[:200]}" for r in reversed(rows)])
        lines = [x for part in must + rest for x in part]
        if not lines:
            return None if voice else f"😴 За {hours} ч ничего не было. Тишина, как на кладбище."
        top = "\n".join(x for part in share_out(must, MUST_CHARS) for x in part)
        low = "\n".join(x for part in share_out(rest, MISSED_CHARS - len(top)) for x in part)
        blob = "\n\n".join(x for x in (top and "ОБЪЯВЛЕНИЯ И СБОРЫ:\n" + top, low and "ОСТАЛЬНОЕ:\n" + low) if x)
        ai = self.bot.ai_for(g)
        if not ai.on:
            return f"За {hours} ч: {len(lines)} сообщений. ИИ не подключён — сводку сделать не могу."
        if voice:
            system = self.bot.brand(g, f"Ты Швейцар — помощник RP-семьи «{config.FAMILY}». Человек {hours} ч не "
                                       "заходил и только что вошёл в голосовой канал. Скажи ему ВСЛУХ, что он "
                                       "пропустил: 2–4 коротких предложения, только самое важное (сборы, решения, кого "
                                       "приняли/наказали, объявления). Без списков, эмодзи и разметки, до 400 знаков. "
                                       "Если важного нет — одной фразой, что всё спокойно.")
            try:
                text = await ai.ask(system, blob, max_tokens=220)
            except Exception:  # noqa: BLE001 — голосом просто промолчим
                return None
            return " ".join(str(text or "").replace("*", "").split())[:450] or None
        system = self.bot.brand(g, f"Ты Швейцар — помощник RP-семьи «{config.FAMILY}». Человек отсутствовал {hours} ч. "
                                   "Сделай сводку, что он пропустил: главное по пунктам (до 10), сначала важное — "
                                   "объявления, сборы, решения, кого приняли/наказали, затем движуха в чатах. Имена "
                                   "сохраняй. Коротко, в своём стиле.")
        try:
            text = await ai.ask(system, blob, max_tokens=700, smart=True)
        except Exception as e:
            return f"ИИ сейчас не отвечает ({str(e)[:80]}). Сообщений за {hours} ч: {len(lines)}."
        return f"🕰 **Что ты пропустил за {hours} ч**\n{text[:3500]}"

    # ---------- черновики ----------
    async def draft(self, guild, kind, topic):
        """(заголовок, текст) или (ошибка, None)."""
        if not self.on(guild, "drafts"):
            return "Черновики у семьи выключены (`/настройки` → «Автоматизация»).", None
        ai = self.bot.ai_for(guild)
        if not ai.on:
            return "ИИ не подключён — `/ии ключ`.", None
        fam = self.bot.family(guild)
        system = self.bot.brand(guild, f"Ты пишешь тексты для RP-семьи «{config.FAMILY}» (игра «Россия Онлайн», сервер "
                                       f"{config.GAME_SERVER}). Нужно: {DRAFT_KINDS.get(kind, 'объявление')}. Живо, по "
                                       "делу, с эмодзи в меру, Discord-разметка (**жирный**, списки). Без выдуманных "
                                       "дат и цифр — если их нет в теме, оставь [скобки] для заполнения. "
                                       'Формат: {"title":"заголовок до 80 символов","text":"текст до 1500 символов"}')
        try:
            data = await ai.ask_json(system, f"Тема: {str(topic)[:500]}\nСемья: {fam.get('name')}", max_tokens=900)
        except Exception as e:
            return f"ИИ не ответил ({str(e)[:80]}).", None
        if not isinstance(data, dict) or not data.get("text"):
            return "ИИ выдал что-то не то — попробуй ещё раз.", None
        return str(data.get("title") or "Объявление")[:200], str(data["text"])[:3500]

    def own(self, guild, text):
        """Чужие слова (заголовок, текст) — внутрь сообщения бота как есть, без подстановки имени своей семьи."""
        return family.keep(self.bot.db, guild.id, str(text or ""))

    def draft_embed(self, guild, title_, text):
        e = self.bot.embed(f"📝 Черновик · {self.own(guild, title_)}", self.own(guild, text), config.COLOR, guild)
        e.set_footer(text="Это черновик — его видишь только ты. Опубликовать, переписать или запланировать — кнопками.")
        return e

    async def post_announce(self, guild, author, title_, text, ping_all=False, voice=False, image=None):
        c = self.bot.ch(guild, "news")
        if not c:
            return None
        e = self.bot.embed(f"📢 {self.own(guild, title_)}"[:256], self.own(guild, text[:3900])[:4000], config.GOLD, guild)
        if author:
            e.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        news = self.bot.role(guild, "n_news")
        file = None
        if image:  # (имя файла, байты) — картинка, загруженная на сайте
            file = discord.File(io.BytesIO(image[1]), filename=image[0])
            e.set_image(url=f"attachment://{image[0]}")
        await c.send(content="@everyone" if ping_all else (news.mention if news else None), embed=e,
                     allowed_mentions=discord.AllowedMentions(everyone=True, roles=True),
                     **({"file": file} if file else {}))
        music = self.bot.get_cog("Music")
        if voice and music:  # отдельно: обход войсов идёт минуты, а объявление уже вышло
            self.bot.spawn(music.announce(guild, [x.id for x in music.voice_targets(guild)],
                                          text=f"Объявление семьи. {title_}. {text[:400]}"))
        return c

    def why_not(self, guild, row=None, image=None, error=None):
        """Почему объявление не вышло — словами для человека. row — строка очереди (у сообщений с сайта свой канал)."""
        own = row["channel_id"] if row is not None and row["ping"] is not None else None
        c = guild.get_channel(own) if own else self.bot.ch(guild, "news")
        if c is None:
            return "канала для него больше нет" if own else "канал объявлений не назначен"
        why = sitepost.cannot_write(guild, c, bool(image))
        if why:
            return why[0].lower() + why[1:]
        if isinstance(error, discord.HTTPException):
            return f"Discord отказал — {str(error.text or error)[:150]}"
        return "связь с Discord оборвалась" if isinstance(error, livepanel.NET) else "внутренняя ошибка, она записана"

    async def publish_row(self, g, r):
        """Опубликовать строку очереди. → (вышло, почему нет)."""
        image = uploads.take_post(g.id, r["image"], keep=True)
        try:
            if r["ping"] is not None:  # с сайта — ровно то, что показал предпросмотр
                c = await sitepost.fire(self.bot, g, r, image)
            else:
                c = await self.post_announce(g, g.get_member(r["author_id"] or 0), r["title"], r["text"], bool(r["ping_all"]),
                                             bool(r["voice"]), image=image)
        except Exception as e:  # noqa: BLE001 — одно объявление не мешает остальным
            log.exception("Отложенное объявление №%s", r["id"])
            return False, self.why_not(g, r, image, e)
        if not c:
            return False, self.why_not(g, r, image)
        uploads.drop_post(g.id, r["image"])  # только теперь: не вышло — картинка ещё пригодится
        return True, None

    async def ask_author(self, g, r, why):
        """Объявление само не вышло: автору — письмо с кнопками, до него не дошло — в бот-команды."""
        text = self.bot.brand(g, f"⏰ Объявление №{r['id']} «{discord.utils.escape_markdown(sitepost.head(r))}» (сервер «{g.name}») "
                                 f"должно было выйти <t:{r['run_at']}:f>, но не вышло: {why}. Опубликовать сейчас?")

        def view():
            v = discord.ui.View(timeout=None)
            v.add_item(LateButton("pub", r["id"]))
            v.add_item(LateButton("del", r["id"]))
            return v
        author = g.get_member(r["author_id"] or 0)
        for to in (author, self.bot.ch(g, "botcmd")):
            if to is None:
                continue
            try:
                return await to.send(text, view=view(), allowed_mentions=discord.AllowedMentions.none())
            except livepanel.NET as e:
                log.info("Объявление №%s: автору не сказать — %s", r["id"], str(e)[:120])

    async def late_decide(self, inter, a, rid):
        db = self.bot.db
        r = db.one("SELECT * FROM scheduled WHERE id=?", rid)
        g = self.bot.get_guild(r["guild_id"]) if r else None
        m = g.get_member(inter.user.id) if g else None
        if m is None or not self.bot.has(m, POSTERS) or (m.id != r["author_id"] and not self.bot.has(m, config.LEAD)):
            return await inter.response.send_message("⛔ Решает автор объявления или руководство.", ephemeral=True)
        # занимаем строку одним запросом: два нажатия разом не дадут двух объявлений
        if not db.q("UPDATE scheduled SET status=? WHERE id=? AND status IN ('late', 'fail')",
                    "done" if a == "pub" else "cancel", rid).rowcount:
            return await inter.response.send_message("Уже решено.", ephemeral=True)
        await inter.response.defer()
        if a == "del":
            uploads.drop_post(g.id, r["image"])
            return await inter.edit_original_response(content=f"🗑 Объявление №{rid} не выйдет.", view=None)
        ok, why = await self.publish_row(g, r)
        if ok:
            return await inter.edit_original_response(content=f"📢 Объявление №{rid} опубликовано.", view=None)
        db.q("UPDATE scheduled SET status='fail' WHERE id=?", rid)
        await inter.followup.send(f"❌ Снова не вышло: {why}.", ephemeral=True)

    # ---------- отложенные объявления ----------
    def schedule(self, guild, author, title_, text, when, ping_all=False, voice=False, image=None):
        if not self.on(guild, "schedule"):
            return "Отложенные объявления у семьи выключены (`/настройки` → «Автоматизация»)."
        ts = parse_when(when)
        if not ts:
            return ("❌ Не понял время. Примеры (по Москве): `20:00`, `завтра 18:30`, `через 2 часа`, `25.11 19:00`. "
                    "Не дальше 60 дней.")
        from core import uploads
        pic = uploads.save_post(guild.id, image[1])[0] if image else None
        cur = self.bot.db.q("INSERT INTO scheduled(guild_id, author_id, title, text, ping_all, voice, run_at, created, "
                            "image) VALUES(?,?,?,?,?,?,?,?,?)", guild.id, author.id, str(title_)[:200], str(text)[:4000],
                            int(bool(ping_all)), int(bool(voice)), ts, int(time.time()), pic)
        livepanel.touch(self.bot, guild, "hub_lead")  # «Ближайшее» на панели руководства
        return f"⏰ Объявление №{cur.lastrowid} «{str(title_)[:60]}» выйдет <t:{ts}:f> (<t:{ts}:R>). Список: `/запланированные`."

    # ---------- напоминания и голосовые призывы (переживают перезапуск) ----------
    def remind_later(self, guild, kind, run_at, channel_id=None, user_id=None, text=""):
        """kind: remind — напомнить человеку (канал + голосом, если он в войсе); gather — позвать всех на сбор голосом."""
        self.bot.db.q("INSERT INTO reminders(guild_id, kind, channel_id, user_id, text, run_at) VALUES(?,?,?,?,?,?)",
                      guild.id, kind, channel_id, user_id, str(text)[:400], int(run_at))

    async def fire_reminder(self, r):
        g = self.bot.get_guild(r["guild_id"])
        if not g or not self.bot.is_family(g):
            return
        music = self.bot.get_cog("Music")
        if r["kind"] == "gather":
            gat = self.bot.get_cog("Gatherings")
            if gat and not gat.voice_ok(r):
                return
            if music:
                await music.announce(g, [c.id for c in music.voice_targets(g)], siren=False, text=r["text"])
            return
        who = g.get_member(r["user_id"] or 0)
        ch = self.bot.get_channel(r["channel_id"] or 0)
        if ch is None and r["channel_id"]:
            try:
                ch = await self.bot.fetch_channel(r["channel_id"])
            except discord.HTTPException:
                ch = None
        text = f"⏰ {who.mention if who else ''}, напоминаю: {r['text']}"
        try:
            if ch:
                await ch.send(text, allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=[who] if who else []))
            elif who:
                await who.send(text)
        except discord.HTTPException:
            pass
        if music and who and who.voice and who.voice.channel:
            await music.announce(g, [who.voice.channel.id], f"Напоминаю: {r['text']}")

    @tasks.loop(seconds=30)
    @guarded
    async def sched_loop(self):
        db = self.bot.db
        for r in db.all("SELECT * FROM reminders WHERE status='wait' AND run_at<=?", int(time.time())):
            if not db.q("UPDATE reminders SET status='done' WHERE id=? AND status='wait' AND run_at=?", r["id"], r["run_at"]).rowcount:
                continue  # пока звучало предыдущее, это перенесли или отменили
            if time.time() - r["run_at"] > (GATHER_LATE if r["kind"] == "gather" else REMIND_LATE):
                continue  # бот был выключен дольше — напоминать уже поздно
            try:
                await self.fire_reminder(r)
            except Exception:
                log.exception("Напоминание №%s", r["id"])
        for r in db.all("SELECT * FROM scheduled WHERE status='wait' AND run_at<=?", int(time.time())):
            g = self.bot.get_guild(r["guild_id"])
            if not g or not self.bot.is_family(g):
                if time.time() - r["run_at"] > SCHED_LATE:  # сервер мог быть недоступен минуту — ждём, дольше — уже не выйдет
                    db.q("UPDATE scheduled SET status='done' WHERE id=?", r["id"])
                continue
            livepanel.touch(self.bot, g, "hub_lead")
            late = time.time() - r["run_at"] > SCHED_LATE
            if late or not self.on(g, "schedule"):  # старое «Сбор сегодня в 20:00» с пингом всех само не выходит
                db.q("UPDATE scheduled SET status='late' WHERE id=?", r["id"])
                await self.ask_author(g, r, "бот в это время не работал" if late else "отложенные объявления у семьи выключены")
                continue
            db.q("UPDATE scheduled SET status='done' WHERE id=?", r["id"])  # до отправки: упали на середине — второго не будет
            ok, why = await self.publish_row(g, r)
            if not ok:
                db.q("UPDATE scheduled SET status='fail' WHERE id=?", r["id"])
                await self.bot.log(g, f"❌ Отложенное объявление №{r['id']} не вышло: {why}.")
                await self.ask_author(g, r, why)
        for old in db.all("SELECT * FROM scheduled WHERE status IN ('fail', 'late') AND image IS NOT NULL AND run_at<?",
                          int(time.time()) - FAILED_KEEP):
            uploads.drop_post(old["guild_id"], old["image"])
            db.q("UPDATE scheduled SET image=NULL WHERE id=?", old["id"])

    @sched_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    # ---------- ретранслятор ----------
    @commands.Cog.listener()
    async def on_message(self, message):
        g = message.guild
        if not g or message.author.id == self.bot.user.id or not self.bot.is_family(g):
            return
        src = self.bot.db.gget(g, "relay:src")
        if not src or str(message.channel.id) != str(src) or not self.on(g, "relay"):
            return
        await self.relay_process(g, message.id, message_text(message), f"#{message.channel.name}", message_image(message))

    async def cover_png(self, g, title_, text, mode="ai", kind="ОБЪЯВЛЕНИЕ"):
        """Обложка своего объявления (ai · plain) → PNG или None. Рисунок дольше COVER_SEC не ждём — выйдет без него."""
        from core import newsart
        try:
            try:
                return await asyncio.wait_for(newsart.cover(self.bot, g, title_, text, mode, kind=kind), COVER_SEC)
            except asyncio.TimeoutError:
                return await newsart.cover(self.bot, g, title_, text, "plain", kind=kind)
        except Exception:  # noqa: BLE001
            log.exception("Обложка объявления")
            return None

    async def make_cover(self, g, title_, text, photo_url=None, kind="НОВОСТИ"):
        """Обложка новости → имя файла в uploads/<семья>/posts или None. Фото источника есть — фон из него, нет — ИИ."""
        if not self.on(g, "covers"):
            return None
        from core import newsart, uploads
        photo = await newsart.fetch_image(photo_url) if photo_url else None
        try:
            try:
                png = await asyncio.wait_for(
                    newsart.cover(self.bot, g, title_, text, "photo" if photo else "ai", photo, kind), COVER_SEC)
            except asyncio.TimeoutError:  # сервис картинок тормозит — новость важнее рисунка
                log.info("Обложка новости: дольше %d с — делаю без рисунка", COVER_SEC)
                png = await newsart.cover(self.bot, g, title_, text, "plain", kind=kind)
            return uploads.save_post(g.id, png)[0] if png else None
        except Exception:  # noqa: BLE001 — без обложки (и без места на диске) новость всё равно выйдет
            log.exception("Обложка новости")
            return None

    async def relay_process(self, g, mid, text, source, image_url=None, force=False):
        """Общий путь ретранслятора (канал-источник и RSS): фильтр, дедуп, ИИ-выжимка, черновик или публикация.
        mid — уникальный номер записи (id сообщения; у RSS — отрицательный хэш ссылки). force — просит человек:
        фильтр и прошлый отказ не важны. → что вышло: posted · draft · skip · wait · done (уже обработано раньше)."""
        key = (g.id, mid)
        if key in self._relay_busy:
            return "wait"
        self._relay_busy.add(key)
        try:
            return await self._relay_process(g, mid, text, source, image_url, force)
        finally:
            self._relay_busy.discard(key)

    async def _relay_process(self, g, mid, text, source, image_url, force):
        db = self.bot.db
        old = db.one("SELECT status, text, tries, shown FROM relay_posts WHERE guild_id=? AND message_id=?", g.id, mid)
        if old and old["status"] == "new" and old["text"] and old["shown"] is not None and old["shown"] <= 0:
            return await self.relay_deliver(g, mid)  # новость готова, но черновика никто не видел
        if old and (old["status"] == "posted" or old["text"] or (old["status"] == "skip" and not force)):
            return "done"
        if not old:
            db.q("INSERT INTO relay_posts(guild_id, message_id, status, ts, tries) VALUES(?,?,'new',?,0)", g.id, mid,
                 int(time.time()))
        db.q("UPDATE relay_posts SET status='new', raw=?, source=?, image=?, reason=NULL WHERE guild_id=? AND message_id=?",
             text[:6000], source, image_url, g.id, mid)

        def finish(status, reason):
            db.q("UPDATE relay_posts SET status=?, reason=? WHERE guild_id=? AND message_id=?", status, reason, g.id, mid)

        if not force:
            words = [w.strip().lower() for w in (db.gget(g, "relay:filter") or "").split(",") if w.strip()]
            if len(text) < 40:
                finish("skip", "слишком короткое сообщение")
                return "skip"
            if words and not any(w in text.lower() for w in words):
                finish("skip", "нет слов из фильтра")
                return "skip"
        ai = self.bot.ai_for(g)
        data, err = None, None
        system = self.bot.brand(g, f"Ты редактор новостей RP-семьи «{config.FAMILY}». Тебе дают внешний анонс "
                                   "(обновление игры, чейнджлог, новости проекта). Вытащи только полезное для игроков: "
                                   "что изменилось, важные даты/цифры, что делать. Без воды и рекламы, 3–8 пунктов, "
                                   "Discord-разметка. Список исправлений и мелких правок игры — это ТОЖЕ новость, её не "
                                   "пропускай. skip=true только если про игру в тексте ничего нет: чистая реклама, "
                                   "розыгрыш, стрим, болтовня. "
                                   'Формат: {"skip":false,"title":"до 80 символов","text":"до 1500 символов"}')
        if force:
            system += "\nРуководство уже решило, что новость нужна: skip всегда false."
        if not ai.on:
            err = "ИИ у семьи выключен (нет ключа)"
        else:
            try:
                data = await asyncio.wait_for(ai.ask_json(system, text[:6000], max_tokens=1500), 90)
            except Exception as e:  # noqa: BLE001 — лимит или сбой ИИ: новость не теряем, повторим позже
                log.warning("Ретранслятор: %s", e)
                err = "ИИ не ответил"
            if not err and (not isinstance(data, dict) or not (data.get("text") or data.get("skip"))):
                err = "ИИ ответил непонятно"
        if err:
            tries = ((old["tries"] if old else 0) or 0) + 1
            db.q("UPDATE relay_posts SET tries=? WHERE guild_id=? AND message_id=?", tries, g.id, mid)
            finish("new", err)
            if tries >= RELAY_TRIES:
                finish("skip", err)
                await self.relay_notice(g, mid, text, source, err)
                return "skip"
            return "wait"
        if not data.get("text") or (data.get("skip") and not force):
            finish("skip", "ИИ не нашёл новостей про игру")
            await self.relay_notice(g, mid, text, source, "не нашёл в ней ничего про игру")
            return "skip"
        title_, body = str(data.get("title") or "Новости")[:200], str(data["text"])[:3500]
        cover = await self.make_cover(g, title_, body, image_url)
        db.q("UPDATE relay_posts SET title=?, text=?, image=?, cover=?, shown=0 WHERE guild_id=? AND message_id=?",
             title_, body, image_url, cover, g.id, mid)
        if (db.gget(g, "relay:mode") or "draft") == "auto":
            try:
                if await self.relay_publish(g, mid):
                    return "posted"
            except discord.HTTPException as e:
                log.warning("Ретранслятор, публикация: %s", e)
            finish("new", "не смог написать в канал новостей — проверь его и права бота")
        return await self.relay_deliver(g, mid)

    async def relay_deliver(self, g, mid):
        """Черновик → бот-команды. Не дошёл — повторим через 20 минут, а после RELAY_TELL неудач скажем владельцу сервера."""
        if await self.relay_draft(g, mid):
            return "draft"
        db = self.bot.db
        db.q("UPDATE relay_posts SET shown=COALESCE(shown, 0)-1 WHERE guild_id=? AND message_id=?", g.id, mid)
        r = db.one("SELECT title, shown FROM relay_posts WHERE guild_id=? AND message_id=?", g.id, mid)
        if r["shown"] == -RELAY_TELL:
            await safe_dm(g.owner, f"📰 Сделал черновик новости «{self.own(g, r['title'])}», но показать его негде: канала бот-команд нет "
                                   f"или мне туда нельзя писать (сервер «{g.name}»). Поправь: сайт → «Каналы» или права бота в канале. "
                                   "Черновик пришлю сам, как только смогу.")
        return "lost"

    async def relay_draft(self, g, mid):
        """Черновик новости в бот-команды с кнопками → отправлен ли."""
        r = self.bot.db.one("SELECT * FROM relay_posts WHERE guild_id=? AND message_id=?", g.id, mid)
        c = self.bot.ch(g, "botcmd")
        if not c or not r or not r["text"]:
            return False
        v = discord.ui.View(timeout=None)
        v.add_item(RelayButton("pub", mid))
        v.add_item(RelayButton("skip", mid))
        e = self.bot.embed(f"📰 Черновик новости · {self.own(g, r['title'])}"[:256], self.own(g, r["text"]), config.COLOR, g)
        e.set_footer(text=f"Из {r['source'] or 'источника'} · опубликовать в новости?"
                          + (f" · {r['reason']}" if r["reason"] else ""))
        pic = uploads.take_post(g.id, r["cover"], keep=True) if r["cover"] else None
        extra = {}
        if pic:
            extra["file"] = discord.File(io.BytesIO(pic[1]), filename="cover.png")
            e.set_image(url="attachment://cover.png")
        try:
            await c.send(embed=e, view=v, **extra)
        except discord.HTTPException:
            return False
        self.bot.db.q("UPDATE relay_posts SET shown=1 WHERE guild_id=? AND message_id=?", g.id, mid)
        return True

    async def relay_notice(self, g, mid, text, source, why):
        """Новость не вышла — говорим об этом в бот-командах (раньше бот молчал, и казалось, что он сломан)."""
        c = self.bot.ch(g, "botcmd")
        if not c:
            return
        v = discord.ui.View(timeout=None)
        v.add_item(RelayButton("redo", mid))
        e = self.bot.embed("📰 Новость не опубликована", f"Из {source}: {why}.\n>>> {text[:300]}", config.COLOR, g)
        try:
            await c.send(embed=e, view=v)
        except discord.HTTPException:
            pass

    async def relay_recent(self, g, limit=10):
        """Последние сообщения канала-источника (не старше RELAY_BACK), новые первыми. Нет канала или прав — None."""
        src = self.bot.db.gget(g, "relay:src")
        c = g.get_channel(int(src)) if src and str(src).isdigit() else None
        if not c:
            return None
        after = max(time.time() - RELAY_BACK, int(self.bot.db.gget(g, "relay:since") or 0))
        try:
            return [m async for m in c.history(limit=limit) if m.author.id != self.bot.user.id
                    and m.created_at.timestamp() >= after]
        except discord.HTTPException:
            return None

    async def relay_catchup(self, g, until=float("inf")):
        """Догнать пропущенное: бот перезапускался, когда вышла новость, или ИИ тогда не ответил.
        until (time.monotonic) — после этого новую новость не начинаем: остальное — в следующий раз."""
        for m in reversed(await self.relay_recent(g) or []):
            if time.monotonic() > until:
                return
            await self.relay_process(g, m.id, message_text(m), f"#{m.channel.name}", message_image(m))

    async def relay_publish(self, g, mid):
        r = self.bot.db.one("SELECT * FROM relay_posts WHERE guild_id=? AND message_id=?", g.id, mid)
        dst = self.bot.db.gget(g, "relay:dst")
        c = g.get_channel(int(dst)) if dst else self.bot.ch(g, "news")
        if not r or not r["text"] or not c:
            return None
        from core import uploads
        e = self.bot.embed(f"📰 {self.own(g, r['title'])}"[:256], self.own(g, r["text"]), config.GOLD, g)
        e.set_footer(text="Коротко из официальных анонсов · " + self.bot.brand(g, config.FOOTER))
        pic = uploads.take_post(g.id, r["cover"], keep=True) if r["cover"] else None
        extra = {}
        if pic:
            extra["file"] = discord.File(io.BytesIO(pic[1]), filename="cover.png")
            e.set_image(url="attachment://cover.png")
        await c.send(embed=e, **extra)
        self.bot.db.q("UPDATE relay_posts SET status='posted', cover=NULL WHERE guild_id=? AND message_id=?", g.id, mid)
        uploads.drop_post(g.id, r["cover"])  # только теперь: не ушло бы — обложка нужна для второй попытки
        return c

    async def relay_decide(self, inter, a, mid):
        if not inter.guild or not self.bot.has(inter.user, POSTERS):
            return await inter.response.send_message("⛔ Решает руководство.", ephemeral=True)
        r = self.bot.db.one("SELECT status FROM relay_posts WHERE guild_id=? AND message_id=?", inter.guild.id, mid)
        if a == "redo":
            return await self.relay_redo(inter, mid)
        if not r or r["status"] in ("posted", "skip"):
            return await inter.response.send_message("Уже решено.", ephemeral=True)
        key = (inter.guild.id, mid)
        if key in self._relay_busy:  # двое нажали почти одновременно
            return await inter.response.send_message("⏳ Эту новость уже публикую.", ephemeral=True)
        if a == "skip":
            from core import uploads
            cov = self.bot.db.one("SELECT cover FROM relay_posts WHERE guild_id=? AND message_id=?", inter.guild.id, mid)
            uploads.drop_post(inter.guild.id, cov["cover"] if cov else None)
            self.bot.db.q("UPDATE relay_posts SET status='skip', cover=NULL WHERE guild_id=? AND message_id=?",
                          inter.guild.id, mid)
            return await inter.response.edit_message(content=f"✖️ Пропущено ({inter.user.mention}).", view=None)
        self._relay_busy.add(key)  # до первого await: второе нажатие не должно выложить новость ещё раз
        try:
            await inter.response.defer()  # картинка уходит в Discord дольше трёх секунд
            why = "канала для новостей нет — выбери его: `/ретранслятор настроить`"
            try:
                c = await self.relay_publish(inter.guild, mid)
            except livepanel.NET as e:
                log.warning("Ретранслятор, публикация: %s", str(e)[:150])
                c, why = None, "Discord не принял новость — проверь, есть ли у меня права писать в канал новостей"
        finally:
            self._relay_busy.discard(key)
        if not c:  # кнопки остаются: поправили канал — нажали ещё раз
            return await inter.followup.send(f"❌ Не вышло: {why}.", ephemeral=True)
        await inter.edit_original_response(content=f"📰 Опубликовано в {c.mention} ({inter.user.mention}).", view=None)

    RELAY_SAY = {"posted": "✅ Новость опубликована.", "draft": "📝 Черновик — в бот-командах, там кнопка «Опубликовать».",
                 "lost": "📝 Черновик готов, но показать его негде: канала бот-команд нет или мне туда нельзя писать. Поправишь — пришлю сам.",
                 "wait": "⏳ ИИ сейчас не отвечает или новость уже делается. Повторю сам в течение 20 минут.",
                 "skip": "❌ ИИ так и не ответил — проверь `/ии` и попробуй позже.", "done": "Эта новость уже готова."}

    async def relay_redo(self, inter, mid):
        r = self.bot.db.one("SELECT * FROM relay_posts WHERE guild_id=? AND message_id=?", inter.guild.id, mid)
        if not r or not r["raw"]:
            return await inter.response.send_message("Исходный текст не сохранился — `/ретранслятор проверить`.",
                                                     ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        res = await self.relay_process(inter.guild, mid, r["raw"], r["source"] or "источника", r["image"], force=True)
        await inter.followup.send(self.RELAY_SAY[res], ephemeral=True)
        if res in ("posted", "draft", "done"):
            try:
                await inter.message.edit(view=None)
            except discord.HTTPException:
                pass

    @relay.command(name="проверить", description="Почему новость не вышла: настройки + сделать последнюю новость сейчас")
    @staff_only(config.LEAD)
    async def relay_check(self, inter: discord.Interaction):
        db, g = self.bot.db, inter.guild
        await inter.response.defer(ephemeral=True, thinking=True)
        src, dst = db.gget(g, "relay:src"), db.gget(g, "relay:dst")
        sc = g.get_channel(int(src)) if src else None
        dc = g.get_channel(int(dst)) if dst else self.bot.ch(g, "news")
        auto = (db.gget(g, "relay:mode") or "draft") == "auto"
        words = db.gget(g, "relay:filter")
        out = [f"{'🟢 Включён' if self.on(g, 'relay') else '🔴 Выключен'} · {sc.mention if sc else 'источник не выбран'} → "
               f"{dc.mention if dc else 'канала новостей нет'}",
               "Режим: " + ("публикую сразу" if auto else "сначала черновик в бот-команды")
               + (f" · фильтр: {words}" if words else "")]
        if not sc or not self.on(g, "relay"):
            out.append("Настроить: `/ретранслятор настроить`.")
            return await inter.followup.send("\n".join(out)[:1900], ephemeral=True)
        msgs = await self.relay_recent(g)
        if msgs is None:
            out.append(f"❌ Не могу прочитать {sc.mention} — дай боту «Просмотр канала» и «Читать историю».")
        elif not msgs:
            out.append("За сутки в источнике новостей не было.")
        else:
            m = msgs[0]
            r = db.one("SELECT * FROM relay_posts WHERE guild_id=? AND message_id=?", g.id, m.id)
            link = f"[последняя новость]({m.jump_url})"
            if r and r["status"] == "posted":
                out.append(f"✅ {link} уже опубликована.")
            elif r and r["status"] != "skip" and r["text"]:
                ok = await self.relay_draft(g, m.id)
                out.append(f"📝 {link} ждёт решения" + (", черновик прислал в бот-команды ещё раз." if ok else
                                                        ", но канала бот-команд нет или туда нельзя писать."))
            else:
                was = (r["reason"] or "бот решил, что это мелочь" if r["status"] == "skip" else r["reason"] or
                       "ИИ тогда не ответил") if r else "бот её не видел (был выключен или настроен позже)"
                out.append(f"{link} не вышла: {was}. Делаю сейчас — до пары минут…")
                await inter.edit_original_response(content="\n".join(out)[:1900])  # не держим «думает» молча
                if r:  # отклонённый раньше черновик делаем заново
                    uploads.drop_post(g.id, r["cover"])
                    db.q("UPDATE relay_posts SET text=NULL, cover=NULL, tries=0 WHERE guild_id=? AND message_id=?",
                         g.id, m.id)
                res = await self.relay_process(g, m.id, message_text(m), f"#{sc.name}", message_image(m), force=True)
                out.append(self.RELAY_SAY[res])
        await inter.edit_original_response(content="\n".join(out)[:1900])

    @relay.command(name="настроить", description="Откуда брать анонсы и куда публиковать выжимку")
    @app_commands.rename(src="источник", dst="куда", mode="режим", words="фильтр")
    @app_commands.describe(src="Канал, куда приходят чужие анонсы (подпишитесь на них кнопкой «Подписаться» в Discord)",
                           dst="Куда публиковать (по умолчанию — объявления)",
                           mode="Сразу публиковать или сначала черновик руководству",
                           words="Только анонсы с этими словами, через запятую (необязательно)")
    @app_commands.choices(mode=[app_commands.Choice(name="черновик на подтверждение", value="draft"),
                                app_commands.Choice(name="публиковать сразу", value="auto")])
    @staff_only(config.LEAD)
    async def relay_set(self, inter: discord.Interaction, src: discord.TextChannel, dst: discord.TextChannel = None,
                        mode: app_commands.Choice[str] = None, words: str = None):
        db, g = self.bot.db, inter.guild
        if str(db.gget(g, "relay:src") or "") != str(src.id):  # старое в новом источнике не пересказываем
            db.gset(g, "relay:since", int(time.time()))
        db.gset(g, "relay:src", src.id)
        if dst:
            db.gset(g, "relay:dst", dst.id)
        db.gset(g, "relay:mode", mode.value if mode else "draft")
        if words is not None:
            db.gset(g, "relay:filter", words[:300])
        db.gset(g, "mod:auto", "1")
        db.gset(g, "mod:auto:relay", "1")
        c = dst or self.bot.ch(g, "news")
        await inter.response.send_message(
            f"📰 Ретранслятор включён: {src.mention} → {c.mention if c else '?'}, "
            f"{'сразу в новости' if (mode and mode.value == 'auto') else 'сначала черновик в бот-команды'}.\n"
            "Как подписаться на чужие анонсы: в том сервере открой канал анонсов → «Подписаться» (Follow) → выбери "
            f"этот сервер и канал {src.mention}. Новые анонсы будут приходить туда, а я — пересказывать их коротко.",
            ephemeral=True)

    @relay.command(name="rss", description="Брать анонсы из RSS-ленты (новости сайта или форума игры)")
    @app_commands.rename(url="ссылка")
    @app_commands.describe(url="Адрес RSS/Atom-ленты (https://…). Пусто — отключить RSS")
    @staff_only(config.LEAD)
    async def relay_rss(self, inter: discord.Interaction, url: str = None):
        db, g = self.bot.db, inter.guild
        if not url:
            db.gdel(g, "relay:rss")
            return await inter.response.send_message("📰 RSS-источник отключён.", ephemeral=True)
        url = url.strip()
        if not url.startswith(("https://", "http://")) or len(url) > 300:
            return await inter.response.send_message("❌ Нужна ссылка вида https://…/rss", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        items = await self.fetch_feed(url)
        if items is None:
            return await inter.followup.send("❌ По ссылке нет RSS/Atom-ленты (или сайт не ответил).", ephemeral=True)
        for guid, *_ in items:  # что уже было в ленте — не пересказываем, только новое (отмечаем ДО подключения)
            db.q("INSERT OR IGNORE INTO relay_posts(guild_id, message_id, status, ts) VALUES(?,?,'skip',?)",
                 g.id, feed_id(guid), int(time.time()))
        db.gset(g, "relay:rss", url)
        db.gset(g, "mod:auto", "1")
        db.gset(g, "mod:auto:relay", "1")
        await inter.followup.send(f"📰 RSS подключён ({len(items)} записей в ленте — их пропускаю). Новые буду "
                                  "пересказывать коротко раз в 20 минут.", ephemeral=True)

    async def fetch_feed(self, url):
        """Скачать ленту (до 2 МБ, 20 с). Только адрес, который сам задал руководитель; без обхода защит."""
        try:
            async with net.public_session(timeout=aiohttp.ClientTimeout(total=20),
                                          headers={"User-Agent": "family-bot-relay/1.0"}) as s:
                async with net.open_public(s, url) as r:
                    if r.status != 200:
                        return None
                    raw = await net.read_limited(r, 2 * 1024 * 1024)
            items = await asyncio.to_thread(parse_feed, raw.decode("utf-8", "replace"))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:  # сеть, больше 2 МБ, битые данные
            log.info("Ретранслятор: лента не скачалась — %s", str(e)[:150] or type(e).__name__)
            return None
        return items if items else None

    @tasks.loop(minutes=20)
    @guarded
    async def rss_loop(self):
        room = asyncio.Semaphore(RELAY_AT_ONCE)  # медленный ИИ одной семьи не держит новости остальных

        async def one(g):
            async with room:
                await self.relay_family(g)
        await asyncio.gather(*(one(g) for g in list(self.bot.home_guilds) if self.on(g, "relay")))

    async def relay_family(self, g):
        """Новости одной семьи: канал-источник и RSS — каждый сам по себе, сбой одного не трогает другое и другие семьи."""
        until = time.monotonic() + RELAY_BUDGET
        waiting = self.relay_waiting(g)  # до обхода источника: что он сам пришлёт заново, второй раз не шлём
        for part in (self.relay_catchup, self.relay_feed):
            try:
                await part(g, until)
            except Exception:  # noqa: BLE001
                log.exception("Ретранслятор: %s", part.__name__)
        left = self.relay_waiting(g)
        for mid, r in waiting.items():
            if mid in left and left[mid]["shown"] == r["shown"]:
                try:
                    await self.relay_process(g, mid, r["raw"] or "", r["source"] or "источника", r["image"])
                except Exception:  # noqa: BLE001
                    log.exception("Ретранслятор: досылка черновика")

    def relay_waiting(self, g):
        """Готовые черновики, которых никто не видел (не старше недели), — из базы: в источнике новости уже может не быть.
        shown пустой — черновики прежних версий, их не трогаем."""
        rows = self.bot.db.all("SELECT message_id, raw, source, image, shown FROM relay_posts WHERE guild_id=? AND "
                               "status='new' AND text IS NOT NULL AND shown<=0 AND ts>=? ORDER BY ts", g.id,
                               int(time.time()) - RELAY_RESEND)
        return {r["message_id"]: r for r in rows}

    async def relay_feed(self, g, until=float("inf")):
        url = self.bot.db.gget(g, "relay:rss")
        items = await self.fetch_feed(url) if url else None
        for guid, title, body, img in (items or [])[:10]:
            if time.monotonic() > until:
                return
            await self.relay_process(g, feed_id(guid), f"{title}\n{body}".strip(), "RSS-ленты", img)

    @rss_loop.before_loop
    async def _rss_before(self):
        await self.bot.wait_until_ready()

    @relay.command(name="выключить", description="Выключить ретранслятор")
    @staff_only(config.LEAD)
    async def relay_off(self, inter: discord.Interaction):
        self.bot.db.gset(inter.guild, "mod:auto:relay", "0")
        await inter.response.send_message("📰 Ретранслятор выключен.", ephemeral=True)

    # ---------- команды ----------
    @app_commands.command(name="пропустил", description="Что я пропустил? ИИ-сводка семьи за последние часы")
    @app_commands.rename(hours="часов")
    @app_commands.describe(hours="За сколько часов (1–72, по умолчанию 12)")
    @app_commands.guild_only()
    async def c_missed(self, inter: discord.Interaction, hours: app_commands.Range[int, 1, 72] = 12):
        if not self.bot.in_family(inter.user) and not self.bot.has(inter.user, config.FAMILY_PLUS):
            return await inter.response.send_message("Это для семьи.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        await inter.followup.send((await self.missed(inter.user, hours))[:1990], ephemeral=True)

    @app_commands.command(name="поиск", description="Найти в интернете и коротко ответить")
    @app_commands.rename(query="запрос")
    @app_commands.guild_only()
    async def c_search(self, inter: discord.Interaction, query: str):
        if not self.bot.has(inter.user, config.FAMILY_PLUS):
            return await inter.response.send_message("Это для семьи.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        for part in anything.chunks(await self.search_answer(inter.guild, inter.user.id, query)):
            await inter.followup.send(part, ephemeral=True)

    @app_commands.command(name="черновик", description="ИИ напишет объявление, анонс ивента, пиар-пост или поздравление")
    @app_commands.rename(kind="что", topic="тема", picture="картинка")
    @app_commands.choices(kind=[app_commands.Choice(name=v.split(" (")[0], value=k) for k, v in DRAFT_KINDS.items()])
    @app_commands.default_permissions(manage_messages=True)
    @staff_only(config.LEAD + ["events", "hr_head", "recruiter", "diplomat"])
    @app_commands.describe(picture="Своя картинка к объявлению (или выберешь обложку ИИ в черновике)")
    async def c_draft(self, inter: discord.Interaction, kind: app_commands.Choice[str], topic: str,
                      picture: Optional[discord.Attachment] = None):
        if not await self.gate(inter, "drafts"):
            return
        own = None
        if picture:
            from core import uploads
            raw = await picture.read() if (picture.size or 0) <= uploads.MAX_BYTES else b""
            ext, err = uploads.check(raw) if raw else (None, "файл больше 8 МБ")
            if err:
                return await inter.response.send_message(f"❌ Картинка: {err}", ephemeral=True)
            own = (f"image{ext}", raw)
        await inter.response.defer(ephemeral=True, thinking=True)
        title_, text = await self.draft(inter.guild, kind.value, topic)
        if not text:
            return await inter.followup.send(title_, ephemeral=True)
        e = self.draft_embed(inter.guild, title_, text)
        extra = []
        if own:
            extra.append(discord.File(io.BytesIO(own[1]), filename=own[0]))
            e.set_image(url=f"attachment://{own[0]}")
        v = DraftView(self, inter.user.id, kind.value, topic, title_, text, own)
        await inter.edit_original_response(embed=e, view=v, attachments=extra)
        v.last = inter

    @app_commands.command(name="запланировать", description="Отложенное объявление: бот опубликует сам в нужное время")
    @app_commands.rename(when="когда", ping_all="пинг_всех", voice="зачитать_в_войсах")
    @app_commands.describe(when="По Москве: 20:00 · завтра 18:30 · через 2 часа · 25.11 19:00")
    @app_commands.default_permissions(manage_messages=True)
    @staff_only(POSTERS)
    async def c_schedule(self, inter: discord.Interaction, when: str, ping_all: bool = False, voice: bool = False):
        if not await self.gate(inter, "schedule"):
            return
        if not parse_when(when):
            return await inter.response.send_message(
                "❌ Не понял время. Примеры (по Москве): `20:00`, `завтра 18:30`, `через 2 часа`, `25.11 19:00`.",
                ephemeral=True)
        await inter.response.send_modal(AnnounceLaterModal(self, when, ping_all, voice))

    @app_commands.command(name="запланированные", description="Очередь отложенных объявлений (и отмена)")
    @app_commands.default_permissions(manage_messages=True)
    @staff_only(POSTERS)
    async def c_sched_list(self, inter: discord.Interaction):
        rows = self.queue(inter.guild)
        if not rows:
            return await inter.response.send_message("⏰ Отложенных объявлений нет. Новое: `/запланировать`.",
                                                     ephemeral=True)
        v = SchedView(self, inter.guild, rows)
        await inter.response.send_message(embed=v.embed(), view=v, ephemeral=True)

    def queue(self, guild):
        return self.bot.db.all("SELECT * FROM scheduled WHERE guild_id=? AND status='wait' ORDER BY run_at", guild.id)


async def setup(bot):
    bot.add_dynamic_items(RelayButton, LateButton)
    await bot.add_cog(Automation(bot))
