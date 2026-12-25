# -*- coding: utf-8 -*-
"""Музыка: команды на discord.py, а голос — через disnake (его шифрование DAVE на dave-py работает со звуком).

В канал музыки бот пишет одно сообщение — панель с картинкой и кнопками (`refresh`, id — `panel:music`). Остальное видит только тот,
кому это нужно: ответы на команды и кнопки скрытые, редкие сообщения в канал сами удаляются через FADE секунд."""
import asyncio
import contextlib
import functools
import hashlib
import io
import itertools
import logging
import os
import secrets
import random
import re
import shutil
import tempfile
import time
from pathlib import Path
from collections import OrderedDict, deque
from collections.abc import Mapping
from types import MappingProxyType

import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image

from core import addressing, config, livepanel, musicwords, net, panelart, uploads
from core.ytworker import NotFound, Pool, YtError, check_literal

try:
    import disnake
except ImportError:
    disnake = None

log = logging.getLogger("family-bot.music")

FFMPEG = shutil.which("ffmpeg")
if not FFMPEG:
    try:
        import imageio_ffmpeg
        FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        FFMPEG = "ffmpeg"

PERSON_GAP, GUILD_WAIT = 5, 4   # пауза между поисками одного человека, с; сколько поисков ждут очереди на сервере
BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
LOOP_NAMES = {"off": "выкл", "track": "трек", "queue": "очередь"}
DUD_SEC = 3           # поток кончился раньше — это не песня, а сбой: сайт дал ссылку, но не дал звук
DUDS = 3              # столько таких подряд — музыку останавливаем
VOICE_SEC = 5         # столько ждём от нейроголоса первый звук
SAID_SEC = 120  # столько помним, каким запасным голосом сказана фраза
FADE = 15             # сообщение бота о музыке в канале удаляется само через столько секунд
WHISPER_SEC = 14 * 60  # столько Discord даёт отвечать человеку скрытно на его команду
BURIED = 8            # столько сообщений под панелью — со следующей песней ставим её заново внизу
PANEL_SEC, EARS_SEC = 0.7, 5  # панель правим через столько секунд после нажатия и после того, как в войс зашли или вышли
FRAME = 0.02          # один кусок звука, с
SILENT = b"\0" * 3840  # он же — тишиной


# Голоса для озвучки. «Дмитрий» — родной русский, но у Microsoft он часто не отвечает на запросы с хостинга,
# поэтому по умолчанию стоит стабильный мужской голос; сменить — /бот голос.
VOICES = {
    "ru-RU-DmitryNeural": "Дмитрий — родной русский, мужской",
    "ru-RU-SvetlanaNeural": "Светлана — родная русская, женский",
    "en-US-AndrewMultilingualNeural": "Эндрю — тёплый, спокойный (лёгкий акцент)",
    "en-US-BrianMultilingualNeural": "Брайан — живой, разговорный (лёгкий акцент)",
    "de-DE-FlorianMultilingualNeural": "Флориан — низкий, солидный",
    "fr-FR-RemyMultilingualNeural": "Реми — мягкий",
}
DEFAULT_VOICE = "ru-RU-DmitryNeural"
# в запасе — надёжные голоса на случай, если родной русский разок не ответит
BACKUP_VOICES = ["ru-RU-DmitryNeural", "en-US-AndrewMultilingualNeural", "en-US-BrianMultilingualNeural"]

if disnake:
    class Overlay(disnake.AudioSource):
        """Музыка, поверх которой бот может сказать фразу: на время фразы музыка встаёт на паузу и продолжается."""

        def __init__(self, main):
            self.main, self.over, self.done, self.loop = main, None, None, None
            self.frames = 0  # сколько кусков самой музыки прозвучало
            self.ended = False  # поток кончился сам (а не песню переключили)
            self.still = False  # музыка на паузе: фразу говорим, а дальше — тишина, пока не снимут с паузы

        @property
        def volume(self):
            return self.main.volume

        @volume.setter
        def volume(self, v):
            self.main.volume = v

        def say(self, path, loop):
            self._finish()
            self.loop, self.done = loop, asyncio.Event()
            self.over = disnake.PCMVolumeTransformer(disnake.FFmpegPCMAudio(str(path), executable=FFMPEG), volume=1.0)
            return self.done

        def _finish(self):
            o, self.over = self.over, None
            if o is not None:
                try:
                    o.cleanup()
                except Exception:
                    pass
            if self.done is not None and self.loop is not None:
                self.loop.call_soon_threadsafe(self.done.set)
                self.done = None

        def read(self):
            if self.over is not None:
                try:
                    data = self.over.read()
                except Exception:
                    data = b""
                if data:
                    return data
                self._finish()
            if self.still:
                return SILENT
            data = self.main.read()
            self.frames += bool(data)
            self.ended = not data
            return data

        def is_opus(self):
            return False

        def cleanup(self):
            self._finish()
            self.main.cleanup()
else:
    Overlay = None


class Speech:
    """Что бот говорит прямо сейчас: hush() обрывает, hold_on() и carry_on() — пауза и продолжение."""

    def __init__(self, firm=False):
        self.firm = firm  # предупреждение о записи собрания: договариваем в любом случае
        self.off = self.live = self.paused = False  # оборвана · звучит · на паузе
        self.over = None  # фраза идёт поверх музыки — источник, который её смешивает


def speech_parts(text, first=170, rest=240):
    """Длинный текст — по частям: первая короткая, чтобы заговорить сразу, остальное озвучивается, пока она звучит."""
    out = []
    for x in re.split(r"(?<=[.!?…])\s+", " ".join(str(text).split())):
        while len(x) > rest:  # предложение без точек — режем по запятой или пробелу
            cut = max(x.rfind(", ", 60, rest) + 1, 0) or max(x.rfind(" ", 60, rest), 0) or rest
            out.append(x[:cut].strip())
            x = x[cut:].strip()
        if out and (len(out[-1]) < 40 or len(out) > 1) and len(out[-1]) + len(x) < (first if len(out) == 1 else rest):
            out[-1] += " " + x
        elif x:
            out.append(x)
    return out


def fmt_dur(sec):
    if not sec:
        return "∞"
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


async def _related(ask, track, exclude):
    """Похожие треки для автоплея: рекомендации SoundCloud к треку, иначе поиск по исполнителю.
    ask(запрос) — поиск списком. Возвращает список (title, url, duration, thumb, artist) без уже звучавших."""
    queries = []
    if "soundcloud.com/" in (track.url or ""):
        queries.append(track.url.split("?")[0].rstrip("/") + "/recommended")
    artist = (track.artist or "").strip()
    if not artist and " - " in track.title:
        artist = track.title.split(" - ")[0].strip()
    if artist:
        queries.append(f"scsearch15:{artist}")
    queries.append(f"scsearch15:{track.title}")
    found, seen = [], set()
    for q in queries:
        try:
            info = await ask(q)
        except Exception as e:
            log.info("Автоплей: %s — %s", q, str(e)[:120])
            continue
        for en in info.get("entries") or []:
            url = en and (en.get("webpage_url") or en.get("url"))
            if not url or not url.startswith("http") or url.split("?")[0] in exclude:
                continue
            name = norm_title(en.get("title"))
            if name and (name in exclude or name in seen):
                continue  # та же песня у другого загрузчика — не по кругу
            seen.add(name)
            dur = en.get("duration")
            if dur and (dur < 45 or dur > 900):  # без джинглов и часовых миксов
                continue
            found.append((en.get("title") or "Без названия", url, dur, en.get("thumbnail"),
                           en.get("artist") or en.get("uploader")))
        if found:
            break
    return found


_numbers = itertools.count(1)
_covers: "OrderedDict[str, bytes | None]" = OrderedDict()


def _small(raw):
    """Обложка → небольшой JPEG: в памяти держим его, а не оригинал."""
    with Image.open(io.BytesIO(raw)) as im:
        im = uploads.shrink(im, 500).convert("RGB")
        im.thumbnail((500, 500))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=88)
    return out.getvalue()


async def cover_of(url):
    """Обложка трека по ссылке сайта → байты или None (нарисуем пластинку). На диск не пишем, помним последние 30."""
    if not str(url or "").startswith(("http://", "https://")):
        return None
    if url not in _covers:
        data = None
        try:
            async with asyncio.timeout(6), net.public_session() as s, net.open_public(s, url) as resp:
                if resp.status == 200:
                    data = await asyncio.to_thread(_small, await net.read_limited(resp, 5_000_000))
        except Exception as e:  # noqa: BLE001 — чужой сайт и чужая картинка: без обложки панель живёт
            log.info("Обложка не загрузилась: %s", str(e)[:120] or type(e).__name__)
        _covers[url] = data
        while len(_covers) > 30:
            _covers.popitem(last=False)
    return _covers[url]


class Track:
    tell = None    # кому сказать, если не включится: корутина(текст) того, кто просил; None — строкой в канал
    waits = False  # просивший ждёт итога прямо сейчас — скажет сам
    dead = False   # включить не вышло

    def __init__(self, title, url, requester, duration=None, radio=False, thumb=None, artist=None, auto=False):
        self.title, self.url, self.requester = title, url, requester
        self.duration, self.radio, self.thumb = duration, radio, thumb
        self.artist, self.auto = artist, auto  # auto — подобран автоплеем
        self.guessed = False  # название — догадка по ссылке
        self.key = next(_numbers)


def norm_title(title):
    """«Кино - Группа крови (Live)» → «киногруппакрови»: одну песню у разных загрузчиков считаем одной."""
    t = re.sub(r"[\(\[].*?[\)\]]", "", (title or "").lower())
    return re.sub(r"\W+", "", t)


def by_list(query, whole=True):
    """Разбирать запрос списком? Любую ссылку — да: набор это или один трек, видно только по ответу сайта, а полный
    разбор десятков треков не укладывается в срок. whole=False — ролик из плейлиста YouTube включаем один, без плейлиста."""
    return bool(re.match(r"https?://", query)) and (whole or "list=" not in query or "/playlist?" in query)


def tracks_of(info, member):
    """Ответ yt-dlp → [Track]. В списках SoundCloud названий нет: пока берём из ссылки, настоящее придёт перед проигрыванием."""
    entries = info.get("entries") if info.get("entries") is not None else [info]
    out = []
    for i, en in enumerate(entries, 1):
        if not en:
            continue
        url = en.get("webpage_url") or en.get("url")
        if url and not url.startswith("http"):
            url = f"https://www.youtube.com/watch?v={url}"
        t = Track(en.get("title") or "Без названия", url, member, en.get("duration"), thumb=en.get("thumbnail"))
        if not en.get("title"):
            t.guessed = True
            slug = re.match(r"https?://(?:www\.|m\.)?soundcloud\.com/[^/?#]+/([^/?#]+)", url or "")
            if slug:
                t.title = " ".join(re.split(r"[-_]+", slug.group(1))).strip() or t.title
            elif info.get("title") and len(entries) > 1:
                t.title = f"{info['title']} — №{i}"
        out.append(t)
    return out


VOICE_RETRY = (5, 15, 60, 300)  # голосовой модуль упал — паузы перед новыми попытками, секунд
# Бот пропал из войса. Обрыв связи disnake чинит сам: до 5 попыток с паузами 1+3+5+7+9 с, каждая — с выходом и новым входом,
# а голосовой сервер ждёт до 60 с. Пока он пробует, соединение (vc) существует; сдался — его нет. Дольше KICK_WAIT с последнего
# выхода не ждём; смотрим раз в KICK_STEP.
KICK_WAIT, KICK_STEP = 90, 2
GO_SETTLE, GO_WAIT = 0.6, 12   # переход между войсами: пауза до смены сервера и сколько ждём новую связь


class Player:
    def __init__(self):
        self.queue = deque()
        self.history = deque(maxlen=40)  # ссылки и названия сыгранных — автоплей не повторяется
        self.current = None
        self.volume = 0.6
        self.loop = "off"
        self.text = None  # где просили музыку — для редких сообщений
        self.room = None  # канала музыки у семьи нет: панель стоит там, где музыку включили
        self.began = None  # когда по часам начался трек (с учётом пауз) — для полосы и «закончится через…»
        self.fresh = False  # пошла новая песня — проверить, не уехала ли панель вверх
        self.leave_task = None
        self.leave_alone = False
        self.loading = None  # трек, который сейчас загружается
        self.then = None  # нажали, пока он грузился: "pause" или "skip" — сделаем, как только пойдёт
        self.starting = None  # play_next уже подбирает/запускает трек — второй параллельный не нужен
        self.again = False  # пока шёл запуск, play_next звали ещё раз
        self.duds = 0  # сколько треков подряд не дали звука
        self.kept = False  # связь оборвалась на старте трека — обещали оставить его в очереди
        self.gen = 0  # растёт при «стоп»/уходе/тревоге: долгие поиски, начатые до сброса, свой трек не включают

    def reset(self):
        self.queue.clear()
        self.current, self.kept, self.then = None, False, None
        self.gen += 1

    def remember(self, track):
        if track.url and not track.radio:
            self.history.append(track.url.split("?")[0])
            self.history.append(norm_title(track.title))


class MusicControls(discord.ui.View):
    """Кнопки панели. Нажали и вышло — молча меняется сама панель, отказ видит только нажавший."""

    def __init__(self, loop="off", auto=False, mic=False, paused=False):
        super().__init__(timeout=None)
        on = discord.ButtonStyle.success
        for button, lit in ((self.b_loop, loop != "off"), (self.b_auto, auto), (self.b_mic, mic), (self.b_toggle, paused)):
            if lit:
                button.style = on

    async def _go(self, inter, action, **kw):
        await inter.client.get_cog("Music").press(inter, action, **kw)

    @discord.ui.button(emoji="⏯", style=discord.ButtonStyle.secondary, custom_id="music:toggle", row=0)
    async def b_toggle(self, inter, _):
        await self._go(inter, "toggle")

    @discord.ui.button(emoji="⏭", style=discord.ButtonStyle.secondary, custom_id="music:skip", row=0)
    async def b_skip(self, inter, _):
        await self._go(inter, "skip")

    @discord.ui.button(emoji="⏹", style=discord.ButtonStyle.danger, custom_id="music:stop", row=0)
    async def b_stop(self, inter, _):
        await self._go(inter, "stop")

    @discord.ui.button(emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="music:loop", row=0)
    async def b_loop(self, inter, _):
        await self._go(inter, "loop")

    @discord.ui.button(emoji="🔀", style=discord.ButtonStyle.secondary, custom_id="music:shuffle", row=0)
    async def b_shuffle(self, inter, _):
        await self._go(inter, "shuffle")

    @discord.ui.button(emoji="➕", label="Включить песню", style=discord.ButtonStyle.primary, custom_id="music:add", row=1)
    async def b_add(self, inter, _):
        await inter.response.send_modal(SongModal())

    @discord.ui.button(emoji="📻", label="Радио", style=discord.ButtonStyle.secondary, custom_id="music:radio", row=1)
    async def b_radio(self, inter, _):
        await inter.response.send_message("Какую станцию включить?", view=RadioView(), ephemeral=True)

    @discord.ui.button(emoji="🔉", style=discord.ButtonStyle.secondary, custom_id="music:quieter", row=1)
    async def b_quieter(self, inter, _):
        await self._go(inter, "quieter", percent=10)

    @discord.ui.button(emoji="🔊", style=discord.ButtonStyle.secondary, custom_id="music:louder", row=1)
    async def b_louder(self, inter, _):
        await self._go(inter, "louder", percent=10)

    @discord.ui.button(emoji="📜", label="Очередь", style=discord.ButtonStyle.secondary, custom_id="music:queue", row=1)
    async def b_queue(self, inter, _):
        await inter.client.get_cog("Music").show_queue(inter)

    @discord.ui.button(emoji="🎲", label="Автоплей", style=discord.ButtonStyle.secondary, custom_id="music:auto", row=2)
    async def b_auto(self, inter, _):
        await self._go(inter, "auto")

    @discord.ui.button(emoji="🎙", label="Голосовые команды", style=discord.ButtonStyle.secondary, custom_id="music:mic", row=2)
    async def b_mic(self, inter, _):
        jv = inter.client.get_cog("Jarvis")
        if jv is None:
            return await inter.response.send_message("❌ Голосовые команды сейчас не загружены.", ephemeral=True)
        await jv.switch(inter, button=True)


class SongModal(discord.ui.Modal, title="Включить песню"):
    query: discord.ui.TextInput = discord.ui.TextInput(label="Название или ссылка", placeholder="Кино Группа крови", max_length=300)

    async def on_submit(self, inter):
        await inter.response.defer(ephemeral=True, thinking=True)
        if await inter.client.get_cog("Music").add(inter, self.query.value.strip()):
            with contextlib.suppress(discord.HTTPException):
                await inter.delete_original_response()  # вышло — всё видно на панели


class RadioView(discord.ui.View):
    """Выбор станции — видит только нажавший."""

    def __init__(self):
        super().__init__(timeout=300)
        pick: discord.ui.Select = discord.ui.Select(placeholder="Радиостанция", options=[discord.SelectOption(label=n, emoji="📻") for n in list(config.RADIO)[:25]])
        pick.callback = functools.partial(self.chosen, pick)
        self.add_item(pick)

    async def chosen(self, pick, inter):
        await inter.response.defer()
        cog, name = inter.client.get_cog("Music"), pick.values[0]
        vc = await cog.join(inter)
        if not vc:
            return
        await cog.tune(inter.guild, inter.user, vc, name, config.RADIO[name], inter)
        with contextlib.suppress(discord.HTTPException):
            await inter.delete_original_response()


class QueueView(discord.ui.View):
    """Очередь — видит только нажавший: убрать трек или поставить следующим."""

    def __init__(self, queue):
        super().__init__(timeout=300)
        rows = list(queue)[:25]
        for action, title in (("remove", "Убрать трек…"), ("next", "Поставить следующим…")):
            if len(rows) > (action == "next"):
                pick: discord.ui.Select = discord.ui.Select(placeholder=title, options=[
                    discord.SelectOption(label=f"{i}. {t.title}"[:100], value=str(t.key)) for i, t in enumerate(rows, 1)])
                pick.callback = functools.partial(self.chosen, action, pick)
                self.add_item(pick)

    async def chosen(self, action, pick, inter):
        cog = inter.client.get_cog("Music")
        ok, said = await cog.steer(inter.guild, inter.user, action, mode=pick.values[0])
        p = cog.player(inter.guild)
        await inter.response.edit_message(content=None if ok else f"❌ {said}", embed=cog.queue_embed(inter.guild), view=QueueView(p.queue))
        await cog.update_panel(inter.guild)


class Music(commands.Cog):
    mus = app_commands.Group(name="музыка", description="Управление музыкой")

    def __init__(self, bot):
        self.bot = bot
        self.players = {}
        self.locks = {}
        self.hold = {}  # guild_id -> channel_id: голосовой Швейцар слушает — из войса не выходим
        self.voice_fails, self.voice_down = {}, {}
        self.said = {}  # имя файла выбранного голоса → чем фраза сказана вместо него и до какого момента это помним
        self.greeted = {}
        self.thrown = {}  # (guild_id, Player.gen) -> когда бот последний раз пропал из войса: ждём, не вернётся ли связь
        self.yt = Pool()  # поиск — в отдельных процессах, см. core/ytworker.py
        self.turns, self.searches, self.waiting = {}, {}, {}
        self.panel_locks = {}  # guild_id → замок: панель правим и ставим по одной
        livepanel.register("music", self.refresh)
        self.dn = None
        if disnake:
            self.dn = disnake.Client(intents=disnake.Intents(guilds=True, voice_states=True))
            self._dn_task = asyncio.create_task(self._run_voice())

    async def _run_voice(self):
        """Голосовое подключение живёт всё время: упало (Discord не ответил, закрыл связь) — новый клиент после паузы.
        Не повторяем, только если не подошёл сам токен."""
        await self.bot.wait_until_ready()
        n = 0
        while True:
            t0 = time.monotonic()
            try:
                await self.dn.start(config.TOKEN)
                why = "закрылся"
            except disnake.LoginFailure:
                return log.exception("Голосовой модуль disnake: токен не подошёл")
            except Exception as e:  # noqa: BLE001
                why = f"{type(e).__name__}: {str(e)[:150]}"
                if not n:
                    log.exception("Голосовой модуль disnake упал — подключусь заново")
            n = 0 if time.monotonic() - t0 > 600 else n + 1  # долго работал — счёт пауз с начала
            pause = VOICE_RETRY[min(n, len(VOICE_RETRY)) - 1]
            log.warning("Голосовой модуль: %s. Подключаюсь заново через %d с", why, pause)
            with contextlib.suppress(Exception):  # закрывать может быть уже нечего
                await self.dn.close()
            await asyncio.sleep(pause)
            self.dn = disnake.Client(intents=disnake.Intents(guilds=True, voice_states=True))

    async def cog_unload(self):
        if self.dn:
            self._dn_task.cancel()  # сначала цикл: иначе он поднял бы клиента заново
        await self.yt.close()
        if self.dn:
            await self.dn.close()

    def vc(self, guild):
        g = self.dn.get_guild(guild.id) if self.dn and self.dn.is_ready() else None
        return g.voice_client if g else None

    async def go(self, guild, ch):
        """Оказаться в войсе ch (канал disnake) с живой связью → голосовое соединение.
        При переходе Discord меняет голосовой сервер: disnake рвёт соединение и поднимает новое, иногда с 2–3 попытки
        (4006/4003). Говорить или переходить дальше до этого нельзя — сбивали переподключение. Не поднялось — заходим
        заново."""
        vc = self.vc(guild)
        if vc:
            if not vc.channel or vc.channel.id != ch.id:
                await vc.move_to(ch)
                await asyncio.sleep(GO_SETTLE)  # смена сервера приходит не сразу: до неё связь выглядит живой
            end = time.monotonic() + GO_WAIT
            while True:
                vc = self.vc(guild)
                if vc and vc.channel and vc.channel.id == ch.id and vc.is_connected():
                    return vc
                if vc is None or time.monotonic() >= end:
                    break
                await asyncio.sleep(0.2)
            if vc:
                log.warning("Голосовая связь не поднялась — захожу в войс заново")
                try:
                    await vc.disconnect(force=True)
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.5)
        return await asyncio.wait_for(ch.connect(), timeout=30)

    def lookup(self, guild):
        """Замок поиска сервера: yt-dlp для одной семьи работает по одному запросу за раз."""
        return self.searches.setdefault(guild.id, asyncio.Lock())

    async def search(self, guild, uid, query, playlist=False):
        """Поиск по просьбе человека: пауза между его просьбами и очередь сервера. Отказ — YtError с причиной."""
        if re.match(r"https?://", query):
            check_literal(query)
        else:
            query = f"scsearch1:{query}"
        moment = time.monotonic()
        start = max(moment, self.turns.get(uid, 0))
        if start - moment > PERSON_GAP * 2:
            raise YtError("не так быстро — прошлые просьбы ещё не разобраны, подожди несколько секунд")
        if self.waiting.get(guild.id, 0) >= GUILD_WAIT:
            raise YtError("на этом сервере уже ищу несколько треков — повтори через полминуты")
        if len(self.turns) > 500:
            self.turns = {k: v for k, v in self.turns.items() if v > moment}
        self.turns[uid] = start + PERSON_GAP
        self.waiting[guild.id] = self.waiting.get(guild.id, 0) + 1
        try:
            if start > moment:
                await asyncio.sleep(start - moment)
            async with self.lookup(guild):
                return await self.yt.extract(query, playlist)
        finally:
            self.waiting[guild.id] -= 1

    def humans(self, guild, channel_id):
        ch = guild.get_channel(channel_id)
        return [m for m in ch.members if not m.bot] if ch else []

    async def back(self, guild, ch):
        """Вернуться туда, где бот сидел до объявления; не вышло — объявление всё равно уже прозвучало."""
        try:
            await self.go(guild, ch)
        except Exception as e:  # noqa: BLE001
            log.warning("Не вернулся в войс: %s", str(e)[:150] or type(e).__name__)

    def player(self, guild):
        return self.players.setdefault(guild.id, Player())

    # ---------- воспроизведение ----------
    def recording(self, guild, channel_id=None):
        """Голосовой Швейцар ведёт протокол собрания в ДРУГОМ войсе → id того войса (уводить бота нельзя)."""
        jv = self.bot.get_cog("Jarvis")
        li = jv.listeners.get(guild.id) if jv else None
        if li and li.minutes is not None and li.channel_id != channel_id:
            return li.channel_id
        return None

    async def enter(self, guild, member):
        """Зайти в войс этого человека → (голосовое соединение, None) или (None, почему нет)."""
        if not member.voice or not member.voice.channel:
            return None, "Сначала зайди в голосовой канал."
        rec = self.recording(guild, member.voice.channel.id)
        if rec:
            return None, f"🔴 Я сейчас записываю собрание в <#{rec}> — музыку включу, когда оно закончится."
        if not self.dn or not self.dn.is_ready():
            return None, "⏳ Голосовой модуль ещё запускается — попробуй через 10 секунд."
        ch, vc = self.dn.get_channel(member.voice.channel.id), self.vc(guild)
        try:
            if vc and vc.channel.id != ch.id:
                if (vc.is_playing() or self.sounding(guild) or self.player(guild).starting) and self.humans(guild, vc.channel.id):
                    return None, f"Я уже играю в <#{vc.channel.id}>."
                await vc.move_to(ch)
            elif not vc:
                vc = await ch.connect()
        except Exception as e:  # noqa: BLE001 — голосовой сервер Discord
            log.warning("Музыка: не зашёл в войс — %r", e)
            return None, f"Не могу подключиться к голосовому каналу: {str(e)[:100] or type(e).__name__}. Попробуй ещё раз через несколько секунд."
        return vc, None

    async def join(self, inter):
        vc, why = await self.enter(inter.guild, inter.user)
        if why:
            await inter.followup.send(why, ephemeral=True)
        return vc

    def on_pause(self, guild):
        """Музыка стоит на паузе (в том числе пока поверх неё бот что-то говорит)?"""
        vc = self.vc(guild)
        return bool(vc and ((hasattr(vc, "is_paused") and vc.is_paused()) or getattr(vc.source, "still", False) is True))

    def sounding(self, guild):
        """Музыка сейчас играет или стоит на паузе?"""
        vc, p = self.vc(guild), self.player(guild)
        return bool(vc and p.current and not p.starting and (vc.is_playing() or self.on_pause(guild)))

    def busy(self, guild):
        """Музыка играет, стоит на паузе или вот-вот заиграет: в это время бот не болтает, а молча выполняет."""
        p = self.player(guild)
        return bool(p.current or p.starting)

    async def tell(self, guild, text, track=None):
        """Сказать о музыке тому, кому это нужно: просившему — скрытно или голосом, иначе — строкой в канале, которая сама исчезнет."""
        say = getattr(track, "tell", None)
        if say:
            try:
                if await say(text) is not False:
                    return
            except Exception as e:  # noqa: BLE001 — скрытый ответ устарел, голос занят: остаётся канал
                log.info("Музыка: не сказал просившему — %s", str(e)[:120])
        where = self.player(guild).text
        if where:
            try:
                await where.send(text, delete_after=FADE)
            except discord.HTTPException:
                pass

    @staticmethod
    def whisper(inter):
        """Скрытый ответ на команду, пока Discord это позволяет; дольше — False."""
        t0 = time.monotonic()

        async def say(text):
            if time.monotonic() - t0 > WHISPER_SEC:
                return False
            await inter.followup.send(text, ephemeral=True)
            return True
        return say

    def ears_on(self, guild, member=None):
        """Музыка заиграла: слушать голосовые команды, если распознаём их сами (core/localears)."""
        jv = self.bot.get_cog("Jarvis")
        if jv:
            jv.with_music(guild, member)

    def ears_off(self, guild):
        """Музыка кончилась — слушатель, который включился вместе с ней, тоже."""
        jv = self.bot.get_cog("Jarvis")
        if jv:
            jv.without_music(guild)

    async def source(self, guild, track, volume):
        url, headers = track.url, None
        if not track.radio:
            async with self.lookup(guild):
                info = await self.yt.extract(track.url)
            if "entries" in info:
                info = info["entries"][0]
            url = info["url"]
            headers = info.get("http_headers")
            if track.guessed and info.get("title"):
                track.title, track.guessed = info["title"], False
                self.player(guild).remember(track)  # автоплей узнаёт песню по настоящему названию
            track.duration = track.duration or info.get("duration")
            track.thumb = track.thumb or info.get("thumbnail")
            track.artist = track.artist or info.get("artist") or info.get("uploader")
        before = BEFORE
        if headers and headers.get("User-Agent"):
            before += f' -user_agent "{headers["User-Agent"]}"'
        src = disnake.FFmpegPCMAudio(url, executable=FFMPEG, before_options=before, options="-vn")
        return Overlay(disnake.PCMVolumeTransformer(src, volume=volume))

    async def play_next(self, guild, failed=0):
        """Следующий трек. Подбор/загрузка идут секундами (автоплей, yt-dlp), поэтому вызов, пришедший в это
        время (/играть, after, ИИ), ничего не делает — идущий сам возьмёт свежую очередь. Иначе два вызова
        дерутся за плеер: второй затирает p.current играющего трека."""
        p = self.player(guild)
        if p.starting:
            p.again = True  # если идущий запуск прервут сбросом (стоп/радио) — он повторит с новой очередью
            return
        token = p.starting = object()
        try:
            while True:
                p.again = False
                await self._play_next(guild, p, failed)
                failed, p.loading = 0, None
                vc = self.vc(guild)
                # трек пошёл (starting сброшен) — дальше очередь двигает after; иначе подхватываем отложенный вызов
                # (если бот как раз что-то говорит, _play_next сам дождётся конца фразы)
                if not (p.again and p.starting is token and p.queue and vc):
                    break
        finally:
            if p.starting is token:
                p.starting = None

    async def _play_next(self, guild, p, failed):
        gen = p.gen
        dud = p.current if failed else None
        if dud:  # прошлый трек включился, но звука не дал: ни повторять его, ни возвращать в очередь
            p.current, dud.dead = None, True
            if failed >= DUDS:
                left, p.duds = len(p.queue), 0
                p.queue.clear()
                await self.update_panel(guild)
                self.schedule_leave(guild, 300)
                return await self.tell(guild, f"⚠️ {DUDS} трека подряд не дали звука — похоже, сайт меня не пускает. Музыку остановил"
                                              + (f", остальные ({left}) из очереди убрал." if left else "."), dud)
            if not dud.auto:
                await self.tell(guild, f"⚠️ **{dud.title}** — сайт не отдал звук, пропускаю.", dud)
            elif not p.queue:
                await self.add_related(guild, dud)
        while True:
            vc = self.vc(guild)
            if not vc or p.gen != gen:
                return
            if p.loop == "track" and p.current and not failed:
                track = p.current
            else:
                if p.loop == "queue" and p.current and not p.current.radio and not failed:
                    p.queue.append(p.current)
                # автоплей — только если в войсе есть люди: пустой комнате музыка не нужна
                if not p.queue and not failed and p.current and not p.current.radio and self.autoplay_on(guild) \
                        and vc.channel and self.humans(guild, vc.channel.id):
                    await self.add_related(guild, p.current)
                    if p.gen != gen:
                        return
                if not p.queue:  # команды слушаем и дальше, пока не вышли из войса: «Швейцар, включи …»
                    p.current = None
                    await self.update_panel(guild)
                    self.schedule_leave(guild, 300)
                    return
                track = p.queue.popleft()
            p.current = p.loading = track
            p.remember(track)
            try:
                src = await self.source(guild, track, p.volume)
                break
            except Exception as e:
                log.warning("Не удалось воспроизвести %s: %s", track.title, e)
                p.current, p.loading, p.then, track.dead = None, None, None, True
                if p.gen != gen:
                    return
                if not track.auto and not track.waits:  # автоплей никто не просил — просто берём другой трек
                    await self.tell(guild, f"⚠️ Не получилось включить **{track.title}** — пропускаю.", track)
                    if p.gen != gen:
                        return
                if track.auto and not p.queue and failed < 2:
                    await self.add_related(guild, track)  # автоплей не сдаётся с первой осечки
                if failed >= 3:  # дело не в одном треке: остальные только мешали бы следующей просьбе
                    left = len(p.queue)
                    p.queue.clear()
                    await self.update_panel(guild)
                    self.schedule_leave(guild, 300)
                    if left:
                        await self.tell(guild, f"⚠️ Четыре трека подряд не включились — остальные ({left}) из очереди убрал.", track)
                    return
                failed += 1

        def after(err):
            if err:
                log.warning("Ошибка плеера: %s", err)
            dud = p.gen == gen and getattr(src, "ended", False) and src.frames < DUD_SEC * 50 and (track.duration or 60) > 10
            p.duds = p.duds + 1 if dud else 0
            asyncio.run_coroutine_threadsafe(self.play_next(guild, p.duds), self.bot.loop)

        # Пока грузили трек, могло случиться: «стоп» (gen), обрыв связи (ждём переподключения до 5 с),
        # чужой звук — объявление/фраза (ждём, пока договорит, до 2 мин).
        waited = 0.0
        while True:
            if p.gen != gen:
                src.cleanup()
                return
            vc = self.vc(guild)
            ok = bool(vc and vc.is_connected())
            lock = self.locks.get(guild.id)  # объявление ходит по войсам — между фразами тишина, но не наша
            if ok and not vc.is_playing() and not vc.is_paused() and not (lock and lock.locked()):
                break
            if waited >= (120 if ok else 5):
                break
            await asyncio.sleep(0.5)
            waited += 0.5
        if p.leave_task and not p.leave_alone:
            p.leave_task.cancel()  # таймер «остался один» не трогаем — пустой комнате музыка не нужна
            p.leave_task = None
        try:
            if not vc or not vc.is_connected():
                raise disnake.ClientException("Not connected to voice.")
            if vc.is_playing() or vc.is_paused():
                src.cleanup()  # чужой звук так и не закончился — трек остаётся первым в очереди
                p.queue.appendleft(track)
                p.current = None
                await self.update_panel(guild)
                return
            vc.play(src, after=after)
            p.kept, p.began, p.fresh, p.loading = False, None, True, None
            p.starting = None  # трек пошёл: если он сразу оборвётся, его after должен пройти
            then, p.then = p.then, None
            if then == "pause":
                vc.pause()
            elif then == "skip":
                vc.stop()
        except disnake.ClientException as e:
            log.warning("Плеер: голос недоступен (%s) — трек %s вернул в очередь", e, track.title)
            try:
                src.cleanup()  # гасим уже запущенный ffmpeg
            except Exception:
                pass
            p.queue.appendleft(track)
            p.current, p.kept = None, True
            if not track.waits:
                await self.tell(guild, "⚠️ Связь с голосовым каналом оборвалась — трек оставил в очереди. "
                                       "Зайди в войс и нажми «Включить песню» ещё раз.", track)
            await self.update_panel(guild)
            return
        self.ears_on(guild, track.requester)
        await self.update_panel(guild)

    def autoplay_on(self, guild):
        return self.bot.db.gget(guild.id, "music:autoplay") != "0"  # по умолчанию включён

    async def add_related(self, guild, track):
        """Автоплей: кладёт в очередь один похожий трек. False — ничего не нашлось."""
        p = self.player(guild)
        gen = p.gen

        async def ask(q):
            async with self.lookup(guild):
                return await self.yt.request("flat", q, 15)
        try:
            found = await asyncio.wait_for(_related(ask, track, set(p.history)), timeout=40)
        except Exception as e:
            log.info("Автоплей не нашёл похожего: %s", e)
            return False
        if not found or p.gen != gen:  # пока искали, нажали «стоп» — в очередь ничего не кладём
            return False
        title, url, dur, thumb, artist = random.choice(found[:5])  # не всегда первый — меньше зацикливания
        p.queue.append(Track(title, url, None, dur, thumb=thumb, artist=artist, auto=True))
        return True

    def schedule_leave(self, guild, delay, alone=False):
        p = self.player(guild)
        if p.leave_task:
            p.leave_task.cancel()
        p.leave_alone = alone

        async def leave():
            await asyncio.sleep(delay)
            vc = self.vc(guild)
            nobody = vc and vc.channel and not self.humans(guild, vc.channel.id)
            jv = self.bot.get_cog("Jarvis")
            li = jv.listeners.get(guild.id) if jv else None
            # позвали слушать — остаёмся; а слушатель, включённый музыкой, без неё в войсе не держит
            if guild.id in self.hold and not (li is not None and li.auto is True and li.minutes is None) and not (alone and nobody):
                return
            if vc and (nobody if alone else not (vc.is_playing() or self.on_pause(guild) or p.starting)):
                p.reset()  # до disconnect: его after и идущий подбор трека не должны ничего включать
                self.ears_off(guild)
                await vc.disconnect()
                if not jv or guild.id not in jv.listeners:
                    self.hold.pop(guild.id, None)  # «сидеть в войсе» с пульта сайта кончилось: все вышли
                await self.update_panel(guild)
        p.leave_task = asyncio.create_task(leave())

    # ---------- панель: одно сообщение на сервер ----------
    def panel_room(self, guild):
        """Где стоит панель: канал музыки семьи, а нет его — там, где музыку включили."""
        ch = self.bot.ch(guild, "music_text")
        if ch:
            return ch
        room = self.player(guild).room
        if room is not None:
            return room
        find, saved = getattr(guild, "get_channel_or_thread", guild.get_channel), self.bot.db.gget(guild.id, "panel:music:at")
        return find(int(saved)) if str(saved or "").isdecimal() else None

    def asked_in(self, guild, channel):
        """Музыку попросили в этом канале (личка не считается)."""
        if channel is None or getattr(getattr(channel, "guild", None), "id", None) != guild.id:
            return
        p = self.player(guild)
        p.text = p.room = channel

    def position(self, guild):
        """Сколько секунд трека прозвучало."""
        n = getattr(getattr(self.vc(guild), "source", None), "frames", 0)
        return n * FRAME if isinstance(n, int) else 0

    async def panel_data(self, guild):
        p, vc, jv = self.player(guild), self.vc(guild), self.bot.get_cog("Jarvis")
        li = jv.listeners.get(guild.id) if jv else None
        base = {"state": "idle", "volume": round(p.volume * 100), "auto": self.autoplay_on(guild), "mic": li is not None,
                "call": addressing.call_name(self.bot, guild)}
        t = p.current
        if t is None:
            return base
        cover = await cover_of(t.thumb)  # пока качали, песня могла смениться — время и состояние считаем после
        paused, pos, here = self.on_pause(guild) or p.then == "pause", self.position(guild), guild.get_channel(vc.channel.id) if vc and vc.channel else None
        began = time.time() - pos
        if p.began is None or abs(p.began - began) > 3:  # мелкие расхождения — не повод перерисовывать
            p.began = began
        return {**base, "state": "pause" if paused else "play", "title": t.title, "artist": t.artist, "cover": cover,
                "who": t.requester.display_name if t.requester else None, "where": here.name if here else None,
                "ears": len(self.humans(guild, here.id)) if here else 0, "radio": t.radio, "duration": t.duration,
                "started": None if paused else int(p.began), "pos": int(pos) if paused else None, "loop": LOOP_NAMES[p.loop],
                "next": [(x.title, x.duration) for x in list(p.queue)[:4]], "total": len(p.queue)}

    def panel_embed(self, guild, data, pic=False):
        """pic — над текстом картинка: пишем только то, чего на ней нет (ссылка и живой отсчёт)."""
        t, name = self.player(guild).current, addressing.call_name(self.bot, guild)
        if t is None or data["state"] == "idle":
            lines = ["Тишина. Нажми «Включить песню» — хватит названия или ссылки."]
        else:
            title = discord.utils.escape_markdown(t.title[:200]).replace("[", "(").replace("]", ")")
            lines = [f"**[{title}]({t.url})**" if str(t.url).startswith("http") and not t.radio else f"**{title}**"]
            if data["state"] == "pause":
                lines.append("⏸ На паузе")
            elif t.radio:
                lines.append("📻 Прямой эфир")
            elif t.duration:
                lines.append(f"⏳ Закончится <t:{data['started'] + int(t.duration)}:R>")
        lines.append(f"🎙 Слушаю команды в войсе: «{name}, пауза», «{name}, другую песню», «{name}, включи …»" if data["mic"] else
                     f"-# Нажми 🎙 — и командуй голосом: «{name}, пауза», «{name}, включи …»")
        e = self.bot.embed("🎶 Музыка", "\n".join(lines), config.COLOR, guild)
        if t is None or data["state"] == "idle" or pic:
            return e
        e.add_field(name="Длительность", value=fmt_dur(t.duration), inline=True)
        e.add_field(name="Включил", value="🎲 автоплей" if t.auto else (t.requester.mention if t.requester else "—"), inline=True)
        e.add_field(name="Повтор · громкость", value=f"{data['loop']} · {data['volume']}%", inline=True)
        if data["next"]:
            e.add_field(name=f"Дальше ({data['total']})", value="\n".join(f"`{i}.` {x[:60]}" for i, (x, _) in enumerate(data["next"], 1)), inline=False)
        if t.thumb:
            e.set_thumbnail(url=t.thumb)
        return e

    async def panel(self, guild, room, edit=False):
        data = await self.panel_data(guild)
        view = MusicControls(self.player(guild).loop, data["auto"], data["mic"], data["state"] == "pause")
        return await livepanel.build(self.bot, guild, "music", room, panelart.music, data, lambda pic: self.panel_embed(guild, data, pic), view, edit)

    async def refresh(self, guild, repost=False):
        """Поправить панель на месте; нет её (или канал музыки сменился) — поставить одну и убрать прежние."""
        async with self.panel_locks.setdefault(guild.id, asyncio.Lock()):
            room, db = self.panel_room(guild), self.bot.db
            if room is None:
                return
            old, at = str(db.gget(guild.id, "panel:music") or ""), str(db.gget(guild.id, "panel:music:at") or "")
            p = self.player(guild)
            fresh, p.fresh = p.fresh, False
            if fresh and old and at == str(room.id) and not repost:
                repost = await self.buried(room, int(old))
            if old and at == str(room.id) and not repost and \
                    await livepanel.update(self.bot, guild, "music", room, functools.partial(self.panel, guild, room)):
                return
            livepanel.forget(guild, "music")
            try:
                msg = await room.send(**await self.panel(guild, room), silent=True)
            except livepanel.NET as e:
                livepanel.forget(guild, "music")
                return log.warning("Панель музыки на «%s» не поставлена: %s", guild.name, str(e)[:150])
            db.gset(guild.id, "panel:music", msg.id)
            db.gset(guild.id, "panel:music:at", room.id)
            if at and old:  # переехала или осталась далеко вверху — на прежнем месте не оставляем
                before = room if at == str(room.id) else getattr(guild, "get_channel_or_thread", guild.get_channel)(int(at))
                if before is not None:
                    with contextlib.suppress(*livepanel.NET):
                        await before.get_partial_message(int(old)).delete()
            await self.sweep(room, msg.id)

    async def buried(self, room, mid):
        """Под панелью накопилась переписка — до кнопок уже не дотянуться."""
        if getattr(room, "last_message_id", None) in (None, mid):
            return False
        try:
            return len([m async for m in room.history(limit=BURIED, after=discord.Object(mid))]) >= BURIED
        except livepanel.NET:
            return False

    async def sweep(self, room, keep):
        """Убрать свои прежние панели музыки в этом канале. Чужие и прочие сообщения не трогаем."""
        try:
            async for m in room.history(limit=100):
                ids = [str(getattr(x, "custom_id", "") or "") for row in m.components for x in getattr(row, "children", ())]
                if m.id != keep and m.author.id == self.bot.user.id and any(i.startswith("music:") for i in ids):
                    await m.delete()
        except livepanel.NET as e:
            log.info("Старые панели музыки не убраны: %s", str(e)[:120])

    async def post_panels(self, guild, repost):
        """При сборке сервера: в канале музыки панель стоит всегда."""
        if self.bot.is_family(guild) and self.bot.ch(guild, "music_text"):
            await self.refresh(guild, repost)

    @commands.Cog.listener()
    async def on_ready(self):
        """Перезапустились: панель показывает то, что есть, а не вчерашнюю песню."""
        await asyncio.sleep(20)  # сборка могла только что создать канал
        for g in list(self.bot.home_guilds):
            try:
                await self.refresh(g)
            except Exception:  # noqa: BLE001 — панель одной семьи не мешает остальным
                log.exception("Панель музыки на «%s»", g.name)

    async def update_panel(self, guild):
        """Что-то изменилось — панель поправится сама; несколько изменений подряд склеиваются."""
        livepanel.touch(self.bot, guild, "music", delay=PANEL_SEC)

    async def show_panel(self, inter):
        """Музыку включили командой или кнопкой: запомнить где и обновить панель."""
        self.asked_in(inter.guild, inter.channel)
        await self.update_panel(inter.guild)

    def queue_embed(self, guild):
        p = self.player(guild)
        rows = [f"`{i}.` {discord.utils.escape_markdown(t.title[:70])} · {fmt_dur(t.duration)}" for i, t in enumerate(p.queue, 1)]
        now = f"Сейчас: **{discord.utils.escape_markdown(p.current.title[:150])}**\n\n" if p.current else ""
        return self.bot.embed("📜 Очередь", now + (livepanel.clip(rows, 3500) or "Очередь пуста."), config.COLOR, guild)

    async def show_queue(self, inter):
        await inter.response.send_message(embed=self.queue_embed(inter.guild), view=QueueView(self.player(inter.guild).queue), ephemeral=True)

    def now_text(self, guild):
        p = self.player(guild)
        if not p.current:
            return "Сейчас ничего не играет."
        t = p.current
        by = f" — {t.artist}" if t.artist and t.artist.lower() not in t.title.lower() else ""
        return f"{'Радио' if t.radio else 'Играет'}: **{t.title[:120]}**{by[:60]}" + (f". Дальше: {p.queue[0].title[:80]}" if p.queue else "")

    def may_steer(self, guild, member):
        """Музыкой управляют те, кто сидит с ботом в одном войсе, и руководство."""
        vc = self.vc(guild)
        here = member.voice.channel if member.voice else None
        return bool(vc and here and here.id == vc.channel.id) or self.bot.has(member, config.LEAD)

    # ---------- команды ----------
    @app_commands.command(name="играть", description="Включить музыку по названию или ссылке")
    @app_commands.rename(query="что")
    @app_commands.describe(query="Название песни или ссылка (YouTube, SoundCloud, плейлист…)")
    async def play(self, inter: discord.Interaction, query: str):
        await inter.response.defer(ephemeral=True)
        await self.add(inter, query, loud=True)

    async def add(self, inter, query, loud=False):
        """/играть и «Включить песню»: в очередь, а в тишине — сразу. Удачу видно на панели, словами — только на команду (loud).
        → вышло ли."""
        vc = await self.join(inter)
        if not vc:
            return False
        ok, said = await self.request(inter.guild, inter.user, query, whole=True, vc=vc, tell=self.whisper(inter))
        await self.show_panel(inter)
        if loud or not ok:
            await inter.followup.send(said if ok else f"❌ {said}", ephemeral=True)
        return ok

    async def request(self, guild, member, query, now=False, whole=False, vc=None, tell=None, cancelled=None):
        """Найти и включить → (вышло ли, что ответить). now — «включи X»: не в конец очереди, а сразу (кто управлять не вправе —
        следующим). whole — ролик из плейлиста YouTube включать со всем плейлистом. cancelled() — просьбу отменили, пока искали."""
        if vc is None:
            vc, why = await self.enter(guild, member)
            if why:
                return False, why
        p = self.player(guild)
        try:
            info = await self.search(guild, member.id, query, by_list(query, whole=whole))
        except Exception as e:  # noqa: BLE001 — причина уходит человеку
            if "Sign in" in str(e):
                return False, ("Не получилось: YouTube блокирует хостинги. Напиши название песни (ищу на SoundCloud), дай ссылку SoundCloud "
                               "или включи радио.")
            return False, f"{'Не нашёл' if isinstance(e, NotFound) else 'Не получилось'}: {str(e)[:200]}"
        if cancelled and cancelled():
            return False, ""
        added = tracks_of(info, member)
        if not added:
            return False, "Ничего не нашлось."
        for t in added:
            t.tell = tell
        first, vc = added[0], self.vc(guild) or vc
        what = f"**{first.title}**" if len(added) == 1 else f"треков: {len(added)}"
        busy = bool(self.sounding(guild) or p.starting)
        if now and busy:
            p.queue.extendleft(reversed(added))
            if not self.may_steer(guild, member):
                return True, f"➕ Следующим поставил {what}"
            self.switch(guild, vc)
            return True, f"🎵 Включаю {what}"
        if busy:
            p.queue.extend(added)
        else:  # тишина: осталось что-то с прошлого раза — новая песня всё равно первая, а не после него
            urls = {t.url for t in added}
            p.queue = deque([*added, *(t for t in p.queue if t.url not in urls)])
        if busy and p.current and p.current.radio:
            self.switch(guild, vc)
        elif not busy:
            first.waits = True
            try:
                await self.advance(guild)
            finally:
                first.waits = False
            if first.dead:
                return False, f"Не получилось включить {what} — попробуй другую песню или ссылку."
            if p.current is None and first in p.queue:
                if p.kept or not self.vc(guild):
                    return False, "Связь с голосовым каналом оборвалась — трек оставил в очереди. Зайди в войс и включи ещё раз."
                return False, "Сейчас в войсе звучит другое — трек оставил в очереди. Попробуй ещё раз чуть позже."
        else:
            return True, f"➕ В очередь: {what}"
        return True, f"🎵 Включаю {what}"

    def switch(self, guild, vc):
        """Перейти к первому треку очереди прямо сейчас, даже если текущий ещё загружается."""
        p = self.player(guild)
        p.loop = "off" if p.loop == "track" else p.loop
        if p.starting and p.queue:
            p.gen, p.again, p.then = p.gen + 1, True, None  # загрузку бросаем — play_next сам возьмёт очередь заново
        else:
            self.cut(guild, vc)

    def cut(self, guild, vc):
        """Оборвать то, что играет. Звучит предупреждение, которое перебивать нельзя (запись, «слушаю команды»), — сразу после него."""
        s, src = self.speech.get(guild.id), vc.source
        if s is None or not s.firm or s.off:
            return vc.stop()

        async def later():
            for _ in range(600):
                if self.speech.get(guild.id) is not s:
                    break
                await asyncio.sleep(0.1)
            now = self.vc(guild)
            if now is not None and now.source is src:
                now.stop()
        self.bot.spawn(later(), name="music-cut")

    async def advance(self, guild):
        """play_next отдельной задачей: просьбу могут отменить на полпути (выключили слушателя), а плеер из-за этого рваться не должен."""
        await asyncio.shield(self.bot.spawn(self.play_next(guild), name="music-next"))

    async def enqueue(self, guild, member, query, text_channel=None, now=False):
        """Для помощника: включить музыку в войсе, где сидит member → (вышло ли, что ответить)."""
        self.asked_in(guild, text_channel)
        res = await self.request(guild, member, query, now=now)
        await self.update_panel(guild)
        return res

    async def perform(self, guild, member, action, arg="", channel=None, tell=None, cancelled=None):
        """Просьба о музыке словами (core/musicwords) — голосом или в чате → (вышло ли, что ответить)."""
        if action == "now":
            return True, self.now_text(guild)
        if tell is None or self.panel_room(guild) is None:  # голосом просят из войса — из-за этого панель не переезжает
            self.asked_in(guild, channel)
        if action == "radio":
            name = musicwords.station(arg, config.RADIO)
            if name:
                vc, why = await self.enter(guild, member)
                if why:
                    return False, why
                await self.tune(guild, member, vc, name, config.RADIO[name])
                return True, f"📻 Включаю **{name}**"
            action, arg = "play", f"радио {arg}"
        if action in ("play", "queue"):
            res = await self.request(guild, member, arg, now=action == "play", tell=tell, cancelled=cancelled)
        else:
            mode = "stay" if action == "stop" and tell is not None else arg or None
            res = await self.steer(guild, member, "other" if action == "skip" else action, percent=int(arg) if arg.isdecimal() else 20, mode=mode)
        await self.update_panel(guild)
        return res

    @app_commands.command(name="радио", description="Включить радиостанцию")
    @app_commands.rename(station="станция", url="своя_ссылка")
    @app_commands.choices(station=[app_commands.Choice(name=n, value=n) for n in list(config.RADIO)[:25]])
    async def radio(self, inter: discord.Interaction, station: app_commands.Choice[str] = None, url: str = None):
        if not station and not url:
            return await inter.response.send_message("Выбери станцию или вставь ссылку на поток.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        if url:  # свою ссылку откроет ffmpeg — внутренние адреса хостинга ему не показываем
            try:
                check_literal(url)
                async with self.lookup(inter.guild):
                    await self.yt.request("host", url)
            except YtError as e:
                return await inter.followup.send(f"❌ Не включу: {str(e)[:200]}", ephemeral=True)
        vc = await self.join(inter)
        if not vc:
            return
        name = station.value if station else "Своё радио"
        await self.tune(inter.guild, inter.user, vc, name, url or config.RADIO[name], inter)
        await inter.followup.send(f"📻 Включаю **{name}**", ephemeral=True)

    async def tune(self, guild, member, vc, name, url, inter=None):
        """Включить станцию вместо того, что играет."""
        p, music = self.player(guild), self.sounding(guild)
        p.reset()  # и прерывает подбор трека, если он шёл — иначе тот включился бы вместо радио
        p.loop = "off"
        t = Track(name, url, member, radio=True)
        t.tell = self.whisper(inter) if inter else None
        p.queue.append(t)
        if music:
            self.cut(guild, vc)
        else:  # тишина или бот что-то говорит: play_next сам дождётся конца фразы
            self.bot.spawn(self.play_next(guild), name="music-next")
        if inter:
            await self.show_panel(inter)
        else:
            await self.update_panel(guild)

    async def press(self, inter, action, **kw):
        """Кнопка панели: вышло — молча меняется панель, нет — причина нажавшему."""
        await inter.response.defer()
        ok, said = await self.steer(inter.guild, inter.user, action, **kw)
        if not ok:
            return await inter.followup.send(said, ephemeral=True)
        await self.update_panel(inter.guild)

    async def control(self, inter, action, **kw):
        _, msg = await self.steer(inter.guild, inter.user, action, **kw)
        await inter.response.send_message(msg, ephemeral=True)
        await self.update_panel(inter.guild)

    async def steer(self, guild, member, action, percent=60, mode=None):
        """Управление музыкой — одно и то же для кнопок, команд и просьб Швейцару. mode — какой именно повтор (иначе — следующий
        по кругу), включить или выключить автоплей, номер трека для remove и next. percent — громкость, а для louder и quieter — шаг.
        → (вышло ли, что ответить)."""
        vc = self.vc(guild)
        p = self.player(guild)
        if not vc:
            return False, "Я сейчас не в голосовом канале."
        if not self.may_steer(guild, member):
            return False, "Зайди в мой голосовой канал, чтобы управлять музыкой."
        msg = None
        if action in ("pause", "resume"):
            if not p.current:
                return False, "Сейчас ничего не играет."
            self.hold_music(guild, action == "pause")
            msg = "⏸ Пауза" if action == "pause" else "▶️ Продолжаю"
        elif action in ("volume", "louder", "quieter"):
            if action != "volume":
                percent = max(5, min(150, round(p.volume * 100) + (percent if action == "louder" else -percent)))
            p.volume = percent / 100
            if vc.source is not None and hasattr(vc.source, "volume"):
                vc.source.volume = percent / 100
            msg = f"🔊 Громкость {percent}%"
        elif action == "toggle":
            if not p.current:
                return False, "Сейчас ничего не играет."
            paused = self.on_pause(guild) or p.then == "pause"
            self.hold_music(guild, not paused)
            msg = "▶️ Продолжаю" if paused else "⏸ Пауза"
        elif action == "skip":
            msg = "⏭ Пропущено"
            if p.starting and not p.queue:  # грузится последняя — пропустим, как только пойдёт; подбирается следующая — она и так идёт
                p.then = "skip" if p.loading else p.then
                p.loop = "off" if p.loop == "track" else p.loop
            elif p.starting or p.current:
                self.switch(guild, vc)
            elif p.queue:
                self.bot.spawn(self.play_next(guild), name="music-next")
            else:
                return False, "Сейчас ничего не играет."
        elif action == "other":  # «другую песню»: очередь пуста — сначала подбираем похожую, прежняя пока играет
            was = p.current
            if was is None:
                return False, "Сейчас ничего не играет."
            if not p.queue:
                if was.radio:
                    return False, "Это радио — песни там выбирает станция. Скажи, что включить."
                if not await self.add_related(guild, was):
                    return False, "Похожей песни не нашёл — скажи, что включить."
            if p.current is was and p.queue:  # пока искали, могла кончиться сама
                self.switch(guild, self.vc(guild) or vc)
            msg = "⏭ Включаю другую"
        elif action in ("remove", "next"):
            pick = next((t for t in p.queue if str(t.key) == str(mode)), None)
            if pick is None:
                return False, "Этого трека в очереди уже нет."
            p.queue.remove(pick)
            if action == "next":
                p.queue.appendleft(pick)
            msg = f"{'⏫ Следующим' if action == 'next' else '🗑 Убрал'}: {pick.title[:100]}"
        elif action == "stop":
            music = self.sounding(guild)
            p.reset()
            p.loop = "off"
            if mode == "stay":  # попросили голосом: замолкаем, но слушаем дальше — вдруг включат другое
                self.schedule_leave(guild, 300)
            else:
                self.ears_off(guild)
            if music or not self.speaking(guild):
                self.cut(guild, vc)
            if guild.id not in self.hold:  # голосовой Швейцар слушает — музыку выключаем, но из войса не выходим
                await vc.disconnect()
            msg = "⏹ Остановлено"
        elif action == "loop":
            p.loop = mode if mode in LOOP_NAMES else {"off": "track", "track": "queue", "queue": "off"}[p.loop]
            msg = f"🔁 Повтор: {LOOP_NAMES[p.loop]}"
        elif action == "shuffle":
            q = list(p.queue)
            random.shuffle(q)
            p.queue = deque(q)
            msg = "🔀 Очередь перемешана"
        elif action == "auto":
            on = mode == "on" if mode in ("on", "off") else not self.autoplay_on(guild)
            self.bot.db.gset(guild.id, "music:autoplay", "1" if on else "0")
            msg = "🎲 Автоплей включён — когда очередь кончится, поставлю похожее." if on else "🎲 Автоплей выключен."
        return True, msg or "Ок"

    def hold_music(self, guild, stop):
        """Музыку — на паузу или дальше. Поверх паузы бот может говорить: тогда голос звучит, а музыка молчит (Overlay.still)."""
        vc = self.vc(guild)
        if vc is None:
            return
        p = self.player(guild)
        if p.starting:  # песня ещё грузится
            p.then = "pause" if stop else None
        elif getattr(vc.source, "still", None) is True:
            vc.source.still = stop
        elif self.speaking(guild) and getattr(self.speech[guild.id], "over", None) is not None:
            vc.source.still = stop
        else:
            (vc.pause if stop else vc.resume)()

    @mus.command(name="пауза", description="Пауза / продолжить")
    async def m_pause(self, inter: discord.Interaction):
        await self.control(inter, "toggle")

    @mus.command(name="скип", description="Следующий трек")
    async def m_skip(self, inter: discord.Interaction):
        await self.control(inter, "skip")

    @mus.command(name="стоп", description="Остановить и выйти из канала")
    async def m_stop(self, inter: discord.Interaction):
        await self.control(inter, "stop")

    @mus.command(name="перемешать", description="Перемешать очередь")
    async def m_shuffle(self, inter: discord.Interaction):
        await self.control(inter, "shuffle")

    @mus.command(name="повтор", description="Режим повтора")
    @app_commands.rename(mode="режим")
    @app_commands.choices(mode=[app_commands.Choice(name=v, value=k) for k, v in LOOP_NAMES.items()])
    async def m_loop(self, inter: discord.Interaction, mode: app_commands.Choice[str]):
        await self.control(inter, "loop", mode=mode.value)

    @mus.command(name="громкость", description="Громкость 5–150%")
    @app_commands.rename(volume="процент")
    async def m_volume(self, inter: discord.Interaction, volume: app_commands.Range[int, 5, 150]):
        await self.control(inter, "volume", percent=volume)

    @mus.command(name="очередь", description="Показать очередь")
    async def m_queue(self, inter: discord.Interaction):
        await self.show_queue(inter)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.id == self.bot.user.id and before.channel and not after.channel:
            self.bot.spawn(self.thrown_out(member.guild))
        vc = self.vc(member.guild)
        if not vc or not vc.channel:
            return
        if member.id == self.bot.user.id and after.channel and before.channel and before.channel != after.channel:
            await self.update_panel(member.guild)  # бота перенесли — на панели другой войс
        elif not member.bot and before.channel != after.channel and vc.channel.id in (getattr(before.channel, "id", 0), getattr(after.channel, "id", 0)):
            livepanel.touch(self.bot, member.guild, "music", delay=EARS_SEC)  # сколько слушают
        if not self.humans(member.guild, vc.channel.id):
            p = self.player(member.guild)
            # таймер уже идёт — не сбрасываем его каждым событием в войсах, иначе бот не выйдет никогда
            if not (p.leave_task and not p.leave_task.done() and p.leave_alone):
                self.schedule_leave(member.guild, 60, alone=True)

    async def thrown_out(self, guild):
        """Бота отключили от войса или канал удалили. Связь сама не вернулась — забываем трек, очередь и повтор: иначе
        следующий /играть включил бы старое."""
        p = self.player(guild)
        key = (guild.id, p.gen)
        waiting, self.thrown[key] = key in self.thrown, time.monotonic()
        if waiting:
            return  # ещё одна попытка переподключиться — та же проверка подождёт дольше
        try:
            gone = await self.link_gone(guild, p, key)
        finally:
            self.thrown.pop(key, None)
        if not gone or p.kept and p.current is None or not (p.current or p.queue or p.loop != "off"):
            return
        had, last = p.current or p.queue, p.current
        p.reset()
        p.loop = "off"
        self.ears_off(guild)
        await self.update_panel(guild)
        if had:
            await self.tell(guild, "🔇 Меня отключили от войса — музыку и очередь убрал.", last)

    async def link_gone(self, guild, p, key):
        """Дождаться, чем кончился обрыв: True — связи больше нет, False — вернулась (или музыку уже сбросили)."""
        last = None
        while p.gen == key[1]:
            await asyncio.sleep(min(KICK_STEP, KICK_WAIT))
            vc = self.vc(guild)
            if vc and vc.is_connected():
                state = "есть"
            elif vc or not (self.dn and self.dn.is_ready()):  # библиотека ещё пробует (или сама переподключается к Discord)
                state = "ждём"
                if time.monotonic() - self.thrown[key] >= KICK_WAIT:
                    return True
            else:
                state = "нет"
            if state != "ждём" and state == last:  # дважды подряд: при смене соединения одно мгновение бывает по-всякому
                return state == "нет"
            last = state
        return False

    # ═════════════ ГОЛОСОВЫЕ ОБЪЯВЛЕНИЯ, ТРЕВОГА, СОБЕСЕДОВАНИЕ ═════════════
    def voice_chain(self, guild=None):
        """Голос семьи (/бот голос — у каждой свой), за ним — запасные мужские (чтобы голос не «прыгал» на женский или
        на робота). У семьи свой не выбран — голос, выбранный раньше для всех (tts:voice), иначе стандартный."""
        first = (self.bot.db.gget(guild, "tts:voice") if guild is not None else None) \
            or self.bot.db.get("tts:voice") or DEFAULT_VOICE
        if first not in VOICES:
            first = DEFAULT_VOICE
        return [first] + [v for v in BACKUP_VOICES if v != first]

    async def tts(self, text, guild=None):
        """Озвучка текста бесплатно: нейроголоса Microsoft Edge; Google — только если не ответил ни один."""
        tmp = Path(tempfile.gettempdir())
        chain = self.voice_chain(guild)

        def place(voice):  # каждому голосу — своё имя: сказанное запасным не выдаём потом за выбранный
            return tmp / f"tts_{hashlib.md5(f'{voice}|{text}'.encode()).hexdigest()[:16]}.mp3"  # md5 — одинаков после рестарта

        def ready(p):
            return p.exists() and p.stat().st_size > 0
        path = wanted = place(chain[0])
        if ready(path):
            return path
        other, until = self.said.get(wanted, (None, 0))
        if time.monotonic() < until and ready(other):
            return other  # выбранный голос только что не смог эту фразу — второй раз его не ждём

        def spare(p):
            if p != wanted:
                now_ = time.monotonic()
                self.said = {k: v for k, v in self.said.items() if now_ < v[1]}
                self.said[wanted] = (p, now_ + SAID_SEC)
            return p
        raw = tmp / f"{path.stem}_{secrets.token_hex(4)}.mp3"  # готовое переименуем: оборвали на середине — в кэше обрывка не останется
        self.tts_made = getattr(self, "tts_made", 0) + 1
        if self.tts_made % 20 == 1:  # чистим старую озвучку, чтобы не забить диск хостинга
            border = time.time() - 6 * 3600
            for old in tmp.glob("tts_*.mp3"):
                try:
                    if old.stat().st_mtime < border:
                        old.unlink()
                except OSError:
                    pass
        try:
            try:
                import edge_tts
            except ImportError:
                edge_tts = None
            # Один сбой не выключает хороший голос навсегда (раньше после первой ошибки бот до перезапуска
            # говорил «роботом» Google). Пробуем выбранный голос, потом запасные.
            # Таймаут = лежит весь сервис нейроголосов: запасные тоже не ответят, поэтому не ждём каждого по
            # очереди (раньше выходило до 21 с тишины), а сразу говорим через Google и 3 минуты туда не ходим.
            edge_ok = edge_tts and time.monotonic() >= self.voice_down.get("*", 0)
            for voice in (chain if edge_ok else []):
                if time.monotonic() < self.voice_down.get(voice, 0):
                    continue
                path, sound = place(voice), bytearray()
                if ready(path):
                    return spare(path)
                try:
                    # пять секунд — на первый звук; пошёл — даём времени по длине текста
                    async with asyncio.timeout(VOICE_SEC) as limit, \
                            contextlib.aclosing(edge_tts.Communicate(text, voice, rate="+4%").stream()) as stream:
                        async for x in stream:
                            if x["type"] == "audio":
                                if not sound:
                                    limit.reschedule(asyncio.get_running_loop().time() + VOICE_SEC + len(text) / 20)
                                sound += x["data"]
                    if sound:
                        self.voice_fails[voice] = 0
                        await asyncio.to_thread(raw.write_bytes, sound)
                        os.replace(raw, path)
                        return spare(path)
                except asyncio.TimeoutError:
                    if sound:  # сервис жив, застряла одна фраза: её скажет Google, остальные семьи ни при чём
                        log.info("Нейроголос не договорил фразу — скажу её через Google")
                        break
                    self.voice_down["*"] = time.monotonic() + 180
                    log.info("Нейроголоса не отвечают — 3 минуты говорю через Google")
                    break
                except Exception as e:
                    fails = self.voice_fails[voice] = self.voice_fails.get(voice, 0) + 1
                    if fails >= 3:  # голос лежит — минуту не тратим на него время
                        self.voice_down[voice], self.voice_fails[voice] = time.monotonic() + 60, 0
                    log.info("Голос %s не ответил (%s) — пробую следующий", voice, type(e).__name__)
            path = place("google")
            if ready(path):
                return spare(path)
            from gtts import gTTS
            # без таймаута зависший запрос к Google держал замок объявлений — замолкал весь голос бота
            await asyncio.wait_for(asyncio.to_thread(lambda: gTTS(text, lang="ru", timeout=10).save(str(raw))),
                                   timeout=15)
            os.replace(raw, path)
            return spare(path)
        finally:
            try:
                raw.unlink(missing_ok=True)
            except OSError:  # Windows: файл ещё пишет поток Google — уберёт чистка старой озвучки
                pass

    @app_commands.default_permissions(manage_guild=True)  # служебное: видно только админам
    @app_commands.command(name="голос", description="Выбрать голос, которым говорит бот, и послушать его")
    @app_commands.rename(voice="голос")
    @app_commands.choices(voice=[app_commands.Choice(name=v, value=k) for k, v in VOICES.items()])
    async def voice_cmd(self, inter: discord.Interaction, voice: app_commands.Choice[str]):
        if not self.bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Голос бота выбирает руководство.", ephemeral=True)
        self.bot.db.gset(inter.guild, "tts:voice", voice.value)  # голос — у каждой семьи свой
        self.voice_fails.clear()
        self.voice_down.clear()
        self.said.clear()
        here = inter.user.voice.channel if inter.user.voice else None
        await inter.response.send_message(f"🗣 Голос бота: **{voice.name}**." + (" Сейчас скажу пару слов." if here else
                                          " Зайди в войс и повтори команду, чтобы послушать."), ephemeral=True)
        if here:
            rec = self.recording(inter.guild, here.id)
            if rec:
                return await inter.followup.send(f"🔴 Послушать пока нельзя: идёт запись собрания в <#{rec}>.",
                                                 ephemeral=True)
            await self.announce(inter.guild, [here.id], "Ну как вам мой голос? Швейцар на связи, не благодарите.")

    def voice_targets(self, guild, limit=3):
        """Голосовые каналы, где сейчас сидят люди (самые людные — первыми)."""
        afk = self.bot.ch(guild, "afk")
        chans = [c for c in guild.voice_channels if (not afk or c.id != afk.id) and
                 [m for m in c.members if not m.bot]]
        chans.sort(key=lambda c: len([m for m in c.members if not m.bot]), reverse=True)
        return chans[:limit]

    async def _play_file(self, vc, path):
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        src = disnake.PCMVolumeTransformer(disnake.FFmpegPCMAudio(str(path), executable=FFMPEG), volume=1.0)
        vc.play(src, after=lambda e: loop.call_soon_threadsafe(done.set))
        try:
            await asyncio.wait_for(done.wait(), timeout=90)
        except asyncio.TimeoutError:
            vc.stop()

    # ---------- речь: её можно перебить ----------
    speech: Mapping[int, Speech] = MappingProxyType({})  # guild_id -> Speech: то, что бот говорит сейчас

    def speaking(self, guild):
        """Бот сейчас что-то говорит (или озвучивает первую фразу)?"""
        s = self.speech.get(guild.id)
        return s is not None and not s.off

    def hush(self, guild):
        """Замолчать: оборвать то, что бот говорит; музыку не трогаем. → было ли что обрывать."""
        s, vc = self.speech.get(guild.id), self.vc(guild)
        if s is None or s.off or s.firm:
            return False
        s.off = True
        if s.over is not None:
            s.over._finish()
            if s.paused and vc:
                vc.resume()
        elif s.live and vc:
            vc.stop()
        s.paused = False
        return True

    def hold_on(self, guild):
        """Перебили — замолкаем на полуслове; дальше carry_on() или hush(). → встали ли на паузу."""
        s, vc = self.speech.get(guild.id), self.vc(guild)
        if s is None or s.off or s.firm or s.paused or not (s.live or s.over) or not vc or not vc.is_playing():
            return False
        vc.pause()
        s.paused = True
        return True

    def carry_on(self, guild):
        """Перебивали не нас — договариваем с того же места."""
        s, vc = self.speech.get(guild.id), self.vc(guild)
        if s is not None and s.paused and vc:
            s.paused = False
            vc.resume()

    async def _speak(self, guild, parts, play, talk, first=None):
        """Части речи по очереди: пока звучит одна, готовится следующая. → прозвучала ли хоть одна."""
        path, following, said = first or await self.tts(parts[0], guild), None, False
        try:
            for n in range(len(parts)):
                if talk.off:
                    break
                if n + 1 < len(parts):
                    following = asyncio.create_task(self.tts(parts[n + 1], guild))
                await play(path)
                said = True
                if following and not talk.off:
                    try:
                        path, following = await following, None
                    except Exception as e:  # noqa: BLE001 — начало уже прозвучало: молча обрываемся
                        log.warning("Озвучка оборвалась: %s", e)
                        break
        finally:
            if following:
                following.cancel()
        return said

    async def announce(self, guild, channel_ids, text=None, siren=False, priority=False, firm=False, report=None):
        """Заходит в каналы по очереди и проигрывает сирену и/или озвученный текст. Музыку не ломает:
        если играет музыка — объявление пропускается (кроме тревоги, она важнее). firm — перебить нельзя.
        report — словарь, куда записать подробности: missed — войсы, где не вышло, text — прозвучал ли сам текст."""
        if not self.dn or not self.dn.is_ready() or not channel_ids:
            return False
        lock = self.locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            talk = Speech(firm)
            if not siren and not priority:  # тревогу перебить нельзя
                self.speech = {**self.speech, guild.id: talk}
            try:
                return await self._announce(guild, channel_ids, text, siren, priority, talk, report)
            finally:
                vc = self.vc(guild)
                if talk.over is not None:  # отменили посреди фразы поверх музыки
                    talk.over._finish()
                if talk.paused and vc:  # перебили, и тут же слушателя выключили — музыка не должна остаться на паузе
                    vc.resume()
                if self.speech.get(guild.id) is talk:
                    self.speech = {k: v for k, v in self.speech.items() if k != guild.id}

    async def _over_music(self, guild, vc, text, talk):
        """Фраза поверх музыки: музыка на паузу → фраза → музыка дальше."""
        async def play(path):
            src = vc.source
            if not isinstance(src, Overlay):  # трек как раз сменился или музыку выключили
                talk.off = True
                return
            talk.over = src
            if vc.is_paused() and not talk.paused:  # музыка на паузе: говорим, а она пусть молчит дальше
                src.still = True
            done = src.say(path, asyncio.get_running_loop())
            if src.still:
                vc.resume()
            try:
                await asyncio.wait_for(done.wait(), timeout=60)
            except asyncio.CancelledError:
                raise  # фразу снимет announce
            except BaseException:
                src._finish()
                raise
            talk.over = None
        try:
            return await self._speak(guild, speech_parts(text), play, talk)
        except Exception as e:  # noqa: BLE001
            log.warning("Фраза поверх музыки: %s", e)
            return False
        finally:
            src = vc.source
            if getattr(src, "still", False) is True:  # договорили — музыка по-прежнему на паузе
                vc.pause()
                src.still = talk.paused = False

    async def _announce(self, guild, channel_ids, text, siren, priority, talk, report=None):
        report = {} if report is None else report
        report.update(missed=[], text=False)
        if True:
            rec = self.recording(guild)
            if rec:  # идёт запись собрания: с неё не уходим — говорим только там (тревогу — в любом случае)
                channel_ids = [rec] if priority or rec in channel_ids else []
                if not channel_ids:
                    log.info("Объявление пропустил: идёт запись собрания")
                    return False
            p = self.player(guild)
            vc = self.vc(guild)
            if p.current and self.sounding(guild):
                if not priority:
                    # в канале с музыкой говорим поверх
                    if text and not siren and vc.channel.id in channel_ids and Overlay and isinstance(vc.source, Overlay):
                        return await self._over_music(guild, vc, text, talk)
                    return False
                p.reset()
                vc.stop()
            elif p.starting and not priority and not (vc and vc.channel and vc.channel.id in channel_ids):
                return False  # идёт подбор трека (пауза между песнями) — в чужой войс не уводим
            music_ch = vc.channel.id if vc and vc.channel and (p.current or p.queue or p.starting) else None
            parts, first = speech_parts(text) if text else [], None
            if parts:
                try:
                    first = await self.tts(parts[0], guild)  # голос молчит — в войс не заходим вовсе
                except Exception as e:
                    log.warning("Озвучка не удалась: %s", e)
                    parts = []
            if not siren and not parts:
                return False
            spoke = False

            async def play(path):
                talk.live = True
                try:
                    await self._play_file(self.vc(guild), path)
                except asyncio.CancelledError:  # слушателя выключили — не договариваем в пустоту
                    if vc := self.vc(guild):
                        vc.stop()
                    raise
                finally:
                    talk.live = False
            for cid in channel_ids:
                ch = self.dn.get_channel(cid)
                if talk.off:
                    break
                if not ch or self.recording(guild, cid):  # запись могла начаться, пока говорили в прошлом войсе
                    report["missed"].append(cid)
                    continue
                try:
                    was = self.vc(guild)
                    here = bool(was and getattr(was, "channel", None) and was.channel.id == ch.id)
                    await self.go(guild, ch)
                    if not here:
                        await asyncio.sleep(0.8)  # только зашли: люди ещё не слышат. Уже сидим здесь — говорим сразу
                    if siren:
                        await self._play_file(self.vc(guild), config.ASSETS / "siren.wav")
                        spoke = True
                    if parts and await self._speak(guild, parts, play, talk, first):
                        spoke = report["text"] = True
                except Exception as e:
                    report["missed"].append(cid)
                    log.warning("Объявление в %s: %s", cid, e)
            vc = self.vc(guild)
            hold = self.hold.get(guild.id)
            if hold and vc:
                if vc.channel.id != hold and self.dn.get_channel(hold):
                    await self.back(guild, self.dn.get_channel(hold))  # вернуться туда, где слушаем
            elif vc and music_ch and (p.current or p.queue or p.starting):
                if vc.channel.id != music_ch and self.dn.get_channel(music_ch):
                    await self.back(guild, self.dn.get_channel(music_ch))  # музыка ждёт — назад к слушателям
            elif vc and not p.current and not p.queue and not p.starting:
                await vc.disconnect()
            return spoke

    @staticmethod
    def alarm_gaps(report):
        """Чего тревоге не хватило: войсы, где не прозвучала, и сам текст → строка или пусто."""
        out = []
        if report.get("missed"):
            out.append("⚠️ Не прозвучала в: " + ", ".join(f"<#{c}>" for c in report["missed"]) + ".")
        if report.get("text") is False:
            out.append("⚠️ Озвучка не ответила — была только сирена, без слов. Напиши текст в чат.")
        return "\n".join(out)

    async def alarm(self, guild, text, report=None):
        targets = [c.id for c in self.voice_targets(guild, limit=6)]
        main = self.bot.ch(guild, "main_voice")
        if not targets and main:
            targets = [main.id]
        return await self.announce(guild, targets, text=text, siren=True, priority=True, report=report)

    @app_commands.command(name="тревога", description="Сирена и голосовое сообщение во всех войсах, где есть люди")
    @app_commands.rename(text="сообщение")
    @app_commands.default_permissions(manage_messages=True)
    async def alarm_cmd(self, inter: discord.Interaction, text: str):
        if not self.bot.has(inter.user, config.LEAD):
            return await inter.response.send_message("⛔ Только руководство.", ephemeral=True)
        await inter.response.send_message("🚨 Поднимаю тревогу в голосовых каналах…", ephemeral=True)
        report: dict = {}
        ok = await self.alarm(inter.guild, f"Внимание! Тревога! {text}", report)
        await self.bot.log(inter.guild, f"🚨 Тревога от {inter.user.mention}: {text}", color=0xE53935)
        rec = self.recording(inter.guild)
        if rec:
            await inter.followup.send(f"🔴 Идёт запись собрания, уйти оттуда не могу — тревогу поднял только в <#{rec}>."
                                      if ok else f"🔴 Идёт запись собрания в <#{rec}> — тревогу голосом поднять не вышло.",
                                      ephemeral=True)
        elif not ok:
            await inter.followup.send("❌ Тревога голосом не прозвучала — попробуй через пару секунд.", ephemeral=True)
        if ok and (gaps := self.alarm_gaps(report)):
            await inter.followup.send(gaps, ephemeral=True)


async def setup(bot):
    bot.add_view(MusicControls())
    await bot.add_cog(Music(bot))
