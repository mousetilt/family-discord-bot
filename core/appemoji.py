# -*- coding: utf-8 -*-
"""Свои эмодзи Швейцара (эмодзи ПРИЛОЖЕНИЯ Discord): золотые плитки в стиле логотипа сайта, файлы —
assets/emoji/<имя>.png. Бот сам загружает недостающие в приложение при старте (`sync`), Nitro и место на сервере
семьи не нужны. Пока не загрузились (или Discord не дал) — везде обычный эмодзи.

Использование: `appemoji.get("📋", guild)` → эмодзи (для кнопок/меню) или сам символ; `appemoji.text("📋", guild)` → строка
для текста сообщения/эмбеда.

Наборы в стиле семьи: сохранила семья своё оформление (`design:base`) — бот в фоне рисует и загружает те же значки в её стиле, имена
`t<хэш стиля>_<имя>`. Набор общий для семей с одинаковым стилем; пока его нет целиком — золотые. `want_set(bot, guild)` — после сохранения
темы и на старте (раз в полчаса сверяет cogs/livepanels). Никому не нужный набор удаляем через сутки: у приложения не больше 2000 эмодзи. Новый значок — строчка в LIST + картинка: `python tools/brand_emoji.py` (на Windows — шрифт Segoe UI Emoji).
"""
import asyncio
import hashlib
import json
import logging
import re
import time

import discord

from . import config, design, iconart, newsart

log = logging.getLogger("appemoji")

DIR = config.ASSETS / "emoji"
# (имя в Discord, обычный эмодзи, фон плитки). Имя — латиница/цифры/_, 2–32 знака, уникально в приложении.
LIST = [
    ("shveicar", "🎩", "gold"), ("home", "🏠", "gold"), ("help", "❓", "gold"),
    ("apps", "📋", "gold"), ("staff", "🎖", "gold"), ("stats", "📊", "gold"), ("shield", "🛡", "gold"),
    ("diplo", "🤝", "dark"), ("treasury", "💰", "dark"), ("salary", "💸", "gold"), ("fine", "🧾", "gold"),
    ("books", "📚", "gold"), ("car", "🚗", "gold"), ("settings", "⚙️", "gold"), ("me", "👤", "gold"),
    ("vacation", "🌴", "gold"), ("room", "🔊", "gold"), ("market", "🛒", "gold"), ("learn", "🎓", "gold"),
    ("lawyer", "⚖️", "gold"), ("voice", "🎙", "gold"), ("news", "📢", "gold"), ("events", "📅", "gold"),
    ("jobs", "💼", "gold"), ("ai", "🤖", "gold"), ("search", "🔍", "gold"), ("site", "🌐", "gold"),
    ("crown", "👑", "dark"), ("star", "⭐", "dark"), ("newbie", "🌱", "gold"), ("music", "🎵", "gold"),
    ("gift", "🎁", "gold"), ("premium", "💎", "gold"), ("bell", "🔔", "dark"), ("scroll", "📜", "dark"),
    ("ok", "✅", "green"), ("good", "🟢", "dark"), ("no", "❌", "red"), ("bad", "🔴", "dark"),
    ("live", "🔴", "dark"), ("warn", "⚠️", "amber"), ("neutral", "🟡", "dark"), ("wait", "⏳", "dark"),
    ("lock", "🔒", "dark"),
]
BY_GLYPH = {}
for _n, _g, _b in LIST:
    BY_GLYPH.setdefault(_g, _n)
    BY_GLYPH.setdefault(_g.replace("️", ""), _n)

_loaded: dict[str, discord.Emoji] = {}  # имя → эмодзи приложения (заполняет sync)


# ---------- наборы в стиле семей ----------
SET_NAME = re.compile(r"t([0-9a-f]{8})_(\w+)")
DRAW_V = 1            # нарисовали значки по-другому (assets/glyphs, iconart) — поднять: наборы загрузятся заново
LIMIT, SPARE = 2000, 60  # предел Discord на приложение; столько мест оставляем под свои новые значки и герб
PAUSE = 2.0           # между загрузками: у Discord общий лимит на эмодзи приложения
KEEP_IDLE = 86400     # набором никто не пользуется — удаляем через сутки: вернут прежний стиль — он на месте
IDLE = "emoji:idle"   # settings: {хэш: с какого времени набор никому не нужен}
_sets: dict[str, dict[str, discord.Emoji]] = {}  # хэш стиля → имя → эмодзи
_guild: dict[int, str | None] = {}  # сервер → хэш его стиля (None — золотые)
_queue: dict[str, tuple] = {}       # чего не хватает: хэш → стиль (iconart.look)
_state = {"known": False, "syncing": False, "busy": False, "total": 0}  # знаем ли, что уже загружено; идёт ли работа; сколько эмодзи всего


def _names():
    """Значки, из которых состоит полный набор."""
    return [n for n, _g, _b in LIST if iconart.glyph(n) is not None]


def _full(h):
    return h in _sets and len(_sets[h]) >= len(_names())


def style(bot, guild):
    """(хэш, стиль) набора семьи или (None, None): своё оформление не сохраняли или оно и так золотое."""
    home = bool(bot.is_home(guild))
    if not design.saved(bot.db, guild.id, home=home):
        return None, None
    look = iconart.look(design.load(bot.db, guild.id, None, home, design.hexed(newsart.family_look(bot, guild)[1])))
    if look[:3] == ("rounded", "gold", "color"):
        return None, None
    return hashlib.md5(json.dumps([DRAW_V, look]).encode()).hexdigest()[:8], look


def want_set(bot, guild):
    """Оформление семьи сменилось (или бот запустился): запомнить её стиль, недостающий набор загрузить в фоне. → хэш или None."""
    h, look = style(bot, guild)
    changed = guild.id in _guild and _guild[guild.id] != h
    _guild[guild.id] = h
    if h and not _full(h):
        _queue[h] = look
        if not _state["busy"]:
            bot.spawn(_work(bot), name="emoji-sets")
    if changed:
        bot.spawn(_repaint(bot, guild), name="emoji-repaint")
    return h


def want_all(bot):
    """Все семьи сразу и уборка: на старте и раз в полчаса."""
    for g in list(bot.home_guilds):
        try:
            want_set(bot, g)
        except Exception:  # noqa: BLE001 — одна семья не мешает остальным
            log.exception("Эмодзи в стиле семьи %s", g.id)
    if _sets and not _queue and not _state["busy"]:
        bot.spawn(_work(bot), name="emoji-sets")


async def _repaint(bot, guild):
    hub = bot.get_cog("Hub")
    if hub:
        await hub.restyle(guild)


def _used(bot):
    """Хэши, которыми семьи пользуются; None — сервер сейчас недоступен (сбой у Discord), судить рано."""
    out = set()
    for r in bot.db.all("SELECT guild_id FROM guild_settings WHERE key=?", design.BASE):
        g = bot.get_guild(r["guild_id"])
        if g is None or not bot.is_family(g):
            continue
        if g.unavailable:
            return None
        out.add(style(bot, g)[0])
    return out


async def _work(bot):
    """Загрузить недостающие наборы по одному значку и убрать лишние. Работает один."""
    if _state["busy"]:
        return
    _state["busy"] = True
    try:
        await bot.wait_until_ready()
        for _ in range(600):  # значки ещё загружаются при старте
            if not _state["syncing"]:
                break
            await asyncio.sleep(1)
        if not _state["known"]:
            await sync(bot)
        if not _state["known"]:
            return _queue.clear()  # Discord не ответил: попросят снова через полчаса
        while True:
            while _queue:
                h = next(iter(_queue))
                look = _queue.pop(h)
                if h in _guild.values() and await _build(bot, h, look):
                    for g in [g for g in bot.home_guilds if _guild.get(g.id) == h]:
                        await _repaint(bot, g)
            await _tidy(bot)
            if not _queue:  # пока убирались, могли попросить ещё
                break
    finally:
        _state["busy"] = False


async def _build(bot, h, look):
    """→ True, если набор стал полным."""
    mine = _sets.setdefault(h, {})
    need = [n for n in _names() if n not in mine]
    if _state["total"] + len(need) > LIMIT - SPARE:
        await _tidy(bot, room=True)
    if _state["total"] + len(need) > LIMIT - SPARE:
        log.warning("Эмодзи в стиле семьи: у приложения не осталось места (%s из %s), остаются золотые", _state["total"], LIMIT)
        return False
    fails = 0
    for n in need:
        if h not in _guild.values():
            return False  # оформление уже сменили
        try:
            mine[n] = await bot.create_application_emoji(name=f"t{h}_{n}", image=await asyncio.to_thread(iconart.png, n, look, 128))
            _state["total"] += 1
        except (discord.HTTPException, OSError, asyncio.TimeoutError) as e:
            fails += 1
            log.info("Эмодзи t%s_%s не загрузился: %s", h, n, str(e)[:150])
            if fails >= 3:
                return False  # Discord против: попробуем через полчаса, загруженное не пропадёт
        await asyncio.sleep(PAUSE)
    return _full(h)


async def _tidy(bot, room=False):
    """Удалить наборы, которыми никто не пользуется больше суток (room — место нужно сейчас: сразу)."""
    used = _used(bot)
    if used is None:
        return
    try:
        old = json.loads(bot.db.get(IDLE) or "{}")
    except ValueError:
        old = {}
    now = int(time.time())
    idle = {h: int(old.get(h) or now) for h in _sets if h not in used and h not in _guild.values()}
    for h, since in list(idle.items()):
        if not room and now - since < KEEP_IDLE:
            continue
        for n, emoji in list(_sets[h].items()):
            try:
                await emoji.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as ex:
                log.info("Эмодзи %s не удалился: %s", n, str(ex)[:150])
                break
            _sets[h].pop(n, None)
            _state["total"] -= 1
            await asyncio.sleep(PAUSE / 4)
        else:
            _sets.pop(h, None)
            idle.pop(h)
    if idle != old:
        bot.db.set(IDLE, json.dumps(idle))


def get(glyph, guild=None):
    """Для кнопок и меню: эмодзи приложения, если есть, иначе обычный символ. guild (сервер или его id) — в стиле этой семьи."""
    n = BY_GLYPH.get(glyph) or BY_GLYPH.get(str(glyph).replace("️", ""))
    h = _guild.get(getattr(guild, "id", guild)) if guild is not None else None
    found = (_sets[h].get(n) if h and _full(h) else None) or _loaded.get(n) if n else None
    return found if found is not None else glyph


def text(glyph, guild=None):
    return str(get(glyph, guild))


def by_name(name, fallback=""):
    e = _loaded.get(name)
    return str(e) if e is not None else fallback


async def sync(bot):
    """Загрузить недостающие плитки в приложение и запомнить все. Ошибки — молча (останутся обычные эмодзи)."""
    _state["syncing"] = True
    try:
        return await _sync(bot)
    finally:
        _state["syncing"] = False


async def _sync(bot):
    try:
        have = {e.name: e for e in await bot.fetch_application_emojis()}
    except Exception as e:  # noqa: BLE001 — нет сети/приложения (офлайн-тесты): останутся обычные
        log.info("Эмодзи приложения недоступны: %s", e)
        return 0
    _sets.clear()
    for name, emoji in have.items():
        if m := SET_NAME.fullmatch(name):
            _sets.setdefault(m[1], {})[m[2]] = emoji
    _state.update(known=True, total=len(have))
    added = 0
    for name, _glyph, _bg in LIST:
        if name in have:
            continue
        path = DIR / f"{name}.png"
        if not path.exists():
            continue
        try:
            have[name] = await bot.create_application_emoji(name=name, image=path.read_bytes())
            added += 1
        except discord.HTTPException as e:
            log.info("Эмодзи %s не загрузился: %s", name, e)
    _state["total"] += added
    _loaded.clear()
    _loaded.update({n: have[n] for n, _g, _b in LIST if n in have})
    if added:
        log.info("Загружено эмодзи приложения: %s", added)
    return added
