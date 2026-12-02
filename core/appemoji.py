# -*- coding: utf-8 -*-
"""Свои эмодзи Швейцара (эмодзи ПРИЛОЖЕНИЯ Discord): золотые плитки в стиле логотипа сайта, файлы —
assets/emoji/<имя>.png. Бот сам загружает недостающие в приложение при старте (`sync`), Nitro и место на сервере
семьи не нужны. Пока не загрузились (или Discord не дал) — везде обычный эмодзи.

Использование: `appemoji.get("📋")` → PartialEmoji (для кнопок/меню) или сам символ; `appemoji.text("📋")` → строка
для текста сообщения/эмбеда. Новый значок — строчка в LIST + картинка: `python tools/brand_emoji.py` (на Windows — шрифт Segoe UI Emoji).
"""
import logging

import discord

from . import config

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


def get(glyph):
    """Для кнопок и меню: эмодзи приложения, если есть, иначе обычный символ."""
    n = BY_GLYPH.get(glyph) or BY_GLYPH.get(str(glyph).replace("️", ""))
    e = _loaded.get(n) if n else None
    return e if e is not None else glyph


def text(glyph):
    e = get(glyph)
    return str(e)


def by_name(name, fallback=""):
    e = _loaded.get(name)
    return str(e) if e is not None else fallback


async def sync(bot):
    """Загрузить недостающие плитки в приложение и запомнить все. Ошибки — молча (останутся обычные эмодзи)."""
    try:
        have = {e.name: e for e in await bot.fetch_application_emojis()}
    except Exception as e:  # noqa: BLE001 — нет сети/приложения (офлайн-тесты): останутся обычные
        log.info("Эмодзи приложения недоступны: %s", e)
        return 0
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
    _loaded.clear()
    _loaded.update({n: have[n] for n, _g, _b in LIST if n in have})
    if added:
        log.info("Загружено эмодзи приложения: %s", added)
    return added
