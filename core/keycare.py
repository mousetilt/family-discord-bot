# -*- coding: utf-8 -*-
"""Присмотр за секретами в базе после старта бота: когда шифровать ключи прежних версий и кому сказать, что секреты
больше не читаются (сменился токен бота или FORUM_SECRET). Сам шифр — core/secret.py."""
import asyncio
import logging
import os

import discord

import launcher

from . import secret

log = logging.getLogger("family-bot.secret")
SEAL_AFTER = 31 * 60  # от готовности: минута до отметки «жив» (maintenance.ALIVE_SEC) и ещё полчаса


def alive():
    """Этот код отмечен живым: launcher прежний уже не вернёт. Коммит неизвестен (нет git) — возвращать некуда."""
    cur = launcher.current()
    return not cur or launcher.load_state()["good"] == cur


async def seal_later(bot):
    """Зашифровать ключи, записанные прежней версией открыто. Не раньше: не поднимется новая версия — launcher вернёт
    прежнюю, а она шифр этих ключей не понимает, и ИИ замолчал бы у всех семей."""
    await bot.wait_until_ready()
    await asyncio.sleep(SEAL_AFTER)
    if bot.is_closed():
        return
    if not await asyncio.to_thread(alive):
        log.warning("Ключи в базе пока не шифрую: эта версия ещё не отмечена живой")
        return
    secret.seal_all(bot.db)


# ---------- секреты больше не читаются ----------
TOLD = "secret:told"  # настройка: о каких нечитаемых секретах уже сказали (через запятую)
FAMILY = {  # что перестало читаться у семьи → где ввести заново
    "ai:groq": "ключ ИИ Groq — `/ии ключ`", "ai:gemini": "ключ ИИ Gemini — `/ии ключ`",
    "ai:claude": "ключ ИИ Claude — `/ии ключ`", "ai:cloudflare": "ключ картинок Cloudflare — сайт, вкладка «ИИ»",
    "forum:pass": "вход на форум — `/форум вход`", "game:key": "ключ данных из игры — сайт, вкладка «Игра»"}
COMMON = {
    "dev:gh_token": "токен GitHub — `/разработчик github`", "web:secret": "вход на сайт через Discord — `/бот сайт`",
    "bill:cryptopay": "ключ оплаты Crypto Pay — сайт, «Подписки»", "bill:polar": "ключ оплаты Polar — сайт, «Подписки»"}


def lost_now(db):
    """Нечитаемые секреты, которые должен ввести человек: {guild_id или None — общие: {ключи}}."""
    out = {}
    for gid, key in secret.unreadable(db):
        if key == "web:secret" and (os.getenv("DISCORD_CLIENT_SECRET") or "").strip():
            continue  # сайт берёт его из окружения
        if key in (COMMON if gid is None else FAMILY):
            out.setdefault(gid, set()).add(key)
    return out


async def _say(target, embed):
    if target is None:
        return False
    try:
        await target.send(embed=embed)
    except discord.HTTPException as e:
        log.warning("Не сказал о нечитаемых секретах: %s", type(e).__name__)
        return False
    return True


async def tell_lost(bot):
    """После старта: секреты есть, а прочесть их нечем — журнал, одно ЛС владельцу бота и по одному сообщению семьям в
    бот-команды. О том же второй раз не пишем; не дошло — повторим при следующем старте."""
    await bot.wait_until_ready()
    db, lost = bot.db, lost_now(bot.db)
    if lost:
        log.warning("Секреты в базе не читаются (сменился ключ шифрования): %s", "; ".join(
            f"{'общие' if gid is None else 'семья'}: {', '.join(sorted(keys))}" for gid, keys in lost.items()))
    about = "У бота сменился ключ шифрования (токен Discord или FORUM_SECRET), поэтому сохранённое больше не читается."
    families = list(bot.home_guilds)
    for g in families:
        now = lost.get(g.id, set())
        if now - _told(db.gget(g.id, TOLD)):
            text = f"{about} Введите заново:\n" + "\n".join(f"• {FAMILY[k]}" for k in FAMILY if k in now)
            if not await _say(bot.ch(g, "botcmd"), bot.embed("🔑 Ключи нужно ввести заново", text, guild=g)):
                continue
        if now or db.gget(g.id, TOLD):
            db.gset(g.id, TOLD, ",".join(sorted(now)))
    names = {g.id for g in families}
    now = {f"{gid or 0}:{k}" for gid, keys in lost.items() if gid is None or gid in names for k in keys}
    if now - _told(db.get(TOLD)):
        text = about + "".join(f"\n• {COMMON[k]}" for k in COMMON if k in lost.get(None, set()))
        if n := len(names & set(lost)):
            text += f"\nСемей, у которых пропали свои ключи: {n}. Каждой я пишу в бот-команды, что ввести заново."
        home = next((g for g in bot.guilds if bot.is_home(g)), None)
        if not await _say(home.owner if home else None, bot.embed("🔑 Секреты в базе не читаются", text, guild=home)):
            return
    if now or db.get(TOLD):
        db.set(TOLD, ",".join(sorted(now)))


def _told(raw):
    return set(str(raw or "").split(",")) - {""}
