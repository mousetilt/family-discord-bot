# -*- coding: utf-8 -*-
"""Где Швейцар говорит о ценах: везде или только в каналах рынка («Объявления» и «Торг и вопросы» и их ветки).
Решает владелец сервера (сайт → «Игра»), по умолчанию — везде. Личка и ответы «видно только тебе» не ограничиваются."""
import re

KEY = "price:where"
CHANNELS = ("market", "market_chat")  # назначения каналов, меняются на сайте во вкладке «Каналы»
ACTS = {"game_price", "game_market", "market"}
ABOUT = re.compile(r"маркетплейс|\bмаркет[аеуо]?\b|\bпоч[её]м\b|сколько сто[ия]т|\bцен(?:а|ы|у|е|ой|ам|ах|ник\w*)?\b|"
                   r"подорожа|подешеве|стоимост", re.I)


def on(db, gid):
    return db.gget(gid, KEY) == "trade"


def channels(bot, guild):
    return [c for c in (bot.ch(guild, k) for k in CHANNELS) if c]


def redirect(bot, guild, channel):
    """None — здесь о ценах можно; иначе короткая фраза, куда идти."""
    if channel is None or getattr(channel, "guild", None) is None or not on(bot.db, guild.id):
        return None
    ok = channels(bot, guild)
    if not ok:  # каналов рынка нет — ограничивать нечем, иначе о ценах не спросить нигде
        return None
    if {channel.id, getattr(channel, "parent_id", None)} & {c.id for c in ok}:
        return None
    return "🛒 Про цены — в " + " или ".join(c.mention for c in reversed(ok)) + ", там и отвечу."


def is_price(a, request=""):
    """Действие Швейцара — о ценах? Вопрос аналитику («data») — по словам."""
    t = a.get("type")
    return t in ACTS or (t == "data" and bool(ABOUT.search(f"{a.get('question') or ''} {request or ''}")))
