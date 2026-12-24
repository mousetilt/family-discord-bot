# -*- coding: utf-8 -*-
"""Сообщение с сайта (вкладка «Сообщения»): одна отправка для «Сейчас» и «Запланировать» — в назначенный час выходит
ровно то, что показал предпросмотр: тот же канал, цвет, пинг, картинка и весь текст.

Запланированные лежат в общей таблице `scheduled` (модуль автоматизации). Сообщения с сайта узнаём по колонке `ping`:
у объявлений из Discord (/запланировать, черновики, речь) она пустая (NULL) — те выходят по-прежнему, через
`Automation.post_announce`. `ping` = '' — без пинга, никого не зовём; here · everyone · id роли."""
import io
import re
import time

import discord

TITLE_MAX, TEXT_MAX = 250, 4000
COLUMNS = (("image", "TEXT"), ("channel_id", "INTEGER"), ("color", "TEXT"), ("ping", "TEXT"), ("image_url", "TEXT"))


def ensure(db):
    """Новые колонки к таблице прежней версии; старые строки не трогаем."""
    have = db._cols("scheduled")
    for col, kind in COLUMNS:
        if have and col not in have:
            db.q(f"ALTER TABLE scheduled ADD COLUMN {col} {kind}")


def head(r, size=60):
    """Чем назвать запланированное в списке: заголовок, а без него — начало текста."""
    return " ".join(str(r["title"] or r["text"] or "Объявление").split())[:size]


def cannot_write(g, ch, picture=False):
    """Почему бот не сможет написать в канал (или None). picture — с картинкой файлом (по ссылке — не файл)."""
    p = ch.permissions_for(g.me)
    if not p.view_channel or not p.send_messages:
        return f"Бот не может писать в #{ch.name} — дай ему право «Отправлять сообщения»"
    if not p.embed_links:
        return f"Боту в #{ch.name} не хватает права «Встраивать ссылки» — без него карточка не выйдет"
    if picture and not p.attach_files:
        return f"Боту в #{ch.name} не хватает права «Прикреплять файлы» — без него картинка не выйдет"
    return None


async def publish(g, ch, title, text, color, ping, file=None, image_url=None):
    """Отправить в канал. file — (имя, байты) загруженной картинки, она главнее ссылки. Отказ Discord — исключение."""
    color = str(color or "")
    e = discord.Embed(title=title or None, description=text or None,
                      colour=discord.Colour(int(color[1:], 16)) if re.fullmatch(r"#[0-9a-fA-F]{6}", color) else None)
    kw, img = {}, str(image_url or "").strip()
    if file:
        kw["file"] = discord.File(io.BytesIO(file[1]), filename=file[0])
        e.set_image(url=f"attachment://{file[0]}")
    elif img.startswith("https://") and " " not in img:
        e.set_image(url=img[:500])
    content, allowed, ping = None, discord.AllowedMentions.none(), str(ping or "")
    if ping in ("here", "everyone"):
        content, allowed = f"@{ping}", discord.AllowedMentions(everyone=True, roles=False, users=False)
    elif ping.isdigit() and (role := g.get_role(int(ping))):
        content, allowed = f"<@&{ping}>", discord.AllowedMentions(everyone=False, roles=[role], users=False)
    return await ch.send(content=content, embed=e, allowed_mentions=allowed, **kw)


def plan(db, g, author_id, ts, title, text, color, ping, channel_id=None, image=None, image_url=None):
    """Поставить в очередь (channel_id None — канал объявлений на момент выхода). → номер."""
    ensure(db)
    return db.q("INSERT INTO scheduled(guild_id, author_id, title, text, ping_all, voice, run_at, created, image, "
                "channel_id, color, ping, image_url) VALUES(?,?,?,?,?,0,?,?,?,?,?,?,?)", g.id, author_id, title, text,
                int(ping == "everyone"), ts, int(time.time()), image, channel_id, color, str(ping or ""),
                image_url or None).lastrowid


async def fire(bot, g, r, file=None):
    """Настал час сообщения с сайта. → канал или None (канала больше нет)."""
    ch = g.get_channel(r["channel_id"]) if r["channel_id"] else bot.ch(g, "news")
    if ch is None:
        return None
    await publish(g, ch, r["title"], r["text"], r["color"], r["ping"], file, r["image_url"])
    return ch
