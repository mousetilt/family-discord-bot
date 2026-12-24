# -*- coding: utf-8 -*-
"""Аватар бота на сервере семьи: в стиле её панелей (фон темы с узором, кольцо, цилиндр Швейцара или герб) или своя картинка.
Меняем только аватар на этом сервере (`guild.me.edit`), общий аватар бота не трогаем: на других серверах он прежний.
draw — только рисование, без Discord и сети (звать в потоке); apply — поставить, не чаще раза в GAP на сервер."""
import asyncio
import io
import logging
import time

import discord
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from . import iconart, panelart, uploads

log = logging.getLogger("botface")
BIG = 1024         # рисуем крупно и уменьшаем: края ровные
GAP = 600          # Discord не любит частую смену аватара
WAIT = 30          # столько ждём ответа Discord: страница сайта не должна висеть
AT = "face:at"     # guild_settings: когда меняли
_now: set[int] = set()  # серверы, на которых аватар меняется прямо сейчас


def _disc(r):
    m = Image.new("L", (BIG, BIG), 0)
    c = BIG // 2
    ImageDraw.Draw(m).ellipse((c - r, c - r, c + r, c + r), fill=255)
    return m


def draw(theme, emblem=None, size=512):
    """theme — полная тема (design.full), emblem — байты герба семьи; нет его или он битый — цилиндр в стиле темы. → PNG."""
    t = panelart.Theme({"design": theme, "home": theme.get("ornament") == "flora"})
    ground = panelart._ground(t, BIG, "face")
    x = (ground.width - BIG) // 2
    im = ground.crop((x, 0, x + BIG, BIG))
    rim, inner = _disc(436), _disc(408)  # Discord обрежет аватар кругом — всё важное держим внутри него
    shade = Image.new("RGB", (BIG, BIG), panelart.mix(t.deep, (0, 0, 0), 0.5))
    im = Image.composite(shade, im, _disc(448).filter(ImageFilter.GaussianBlur(16)).point(lambda v: v * 3 // 5))
    light, low = panelart.mix(t.gold, (255, 255, 255), 0.75), panelart.mix(t.accent, t.gold, 0.45)
    grad = Image.linear_gradient("L").resize((BIG, BIG))
    im = Image.composite(Image.composite(Image.new("RGB", (BIG, BIG), low), Image.new("RGB", (BIG, BIG), light), grad), im, rim)
    face = Image.composite(Image.new("RGB", (BIG, BIG), t.box), Image.new("RGB", (BIG, BIG), panelart.mix(t.line, t.box, 0.75)), grad)
    pic = None
    if emblem:
        try:
            with Image.open(io.BytesIO(emblem)) as e:
                pic = ImageOps.fit(uploads.shrink(e, 816).convert("RGBA"), (816, 816), Image.LANCZOS)
        except Exception as ex:  # noqa: BLE001 — битая картинка: остаётся цилиндр
            log.info("Герб для аватара не открылся: %s", type(ex).__name__)
    own = pic is not None
    if not own:
        pic = iconart.tile("shveicar", {**theme, "tile": "none", "fill": "box"}, 620)
    if pic is not None:
        face = face.convert("RGBA")
        if not own:  # тёмный цилиндр на тёмном фоне терялся: обводим тонким светлым краем
            glow = Image.new("L", (BIG, BIG), 0)
            glow.paste(pic.getchannel("A"), ((BIG - pic.width) // 2, (BIG - pic.height) // 2))
            face.paste(light, (0, 0), glow.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(1.5)))
        face.alpha_composite(pic, ((BIG - pic.width) // 2, (BIG - pic.height) // 2))
        face = face.convert("RGB")
    im.paste(face, (0, 0), inner)
    edge = ImageChops.subtract(_disc(398), _disc(394))  # тонкая линия внутри кольца
    im.paste(Image.new("RGB", (BIG, BIG), panelart.mix(t.gold, t.box, 0.6)), (0, 0), edge)
    b = io.BytesIO()
    im.resize((size, size), Image.LANCZOS).save(b, "PNG", optimize=True)
    return b.getvalue()


def from_upload(data, size=512):
    """Своя картинка с сайта → (квадратный PNG, None) или (None, что не так)."""
    err = uploads.check(data)[1] or uploads.size_error(data, "thumb")
    if err:
        return None, err
    try:
        with Image.open(io.BytesIO(data)) as im:
            out = ImageOps.fit(ImageOps.exif_transpose(uploads.shrink(im, size)).convert("RGBA"), (size, size), Image.LANCZOS)
    except Exception:  # noqa: BLE001 — Pillow на битых файлах бросает что угодно
        return None, "не получилось открыть картинку — файл повреждён?"
    b = io.BytesIO()
    out.save(b, "PNG", optimize=True)
    return b.getvalue(), None


def wait_text(db, gid):
    """Меняли только что → «подожди ещё N мин», иначе None."""
    try:
        left = float(db.gget(gid, AT) or 0) + GAP - time.time()
    except ValueError:
        return None
    return f"аватар меняли только что — подожди ещё {max(1, round(left / 60))} мин: Discord не даёт менять его часто" if 0 < left <= GAP else None


async def apply(bot, guild, png):
    """Поставить боту аватар на этом сервере; png=None — вернуть обычный. → None или понятный текст ошибки."""
    why = wait_text(bot.db, guild.id)
    if why:
        return why
    if guild.id in _now:
        return "аватар уже меняется — подожди немного"
    if guild.me is None:
        return "Discord ещё не прислал данные сервера — попробуй через минуту"
    _now.add(guild.id)
    try:
        await asyncio.wait_for(guild.me.edit(avatar=png, reason="Аватар бота в стиле семьи — с сайта"), WAIT)
    except asyncio.TimeoutError:
        return "Discord долго не отвечает — попробуй через 10 минут"
    except discord.Forbidden:
        return "Discord не разрешил сменить аватар: проверь, что у бота есть право «Изменить никнейм»"
    except (discord.HTTPException, ValueError) as e:
        text = str(e)
        log.warning("Аватар бота на «%s»: %s", guild.name, text[:200])
        if getattr(e, "status", 0) == 429 or "RATE_LIMIT" in text or "too fast" in text.lower():
            return "Discord просит подождать: аватар меняли слишком часто. Попробуй через 10 минут"
        if getattr(e, "status", 0) >= 500:
            return "у Discord сбой — попробуй позже"
        return "Discord не принял картинку — попробуй другую"
    except (discord.DiscordException, OSError) as e:
        log.warning("Аватар бота на «%s»: %s", guild.name, str(e)[:200])
        return "нет связи с Discord — попробуй ещё раз"
    finally:
        _now.discard(guild.id)
    bot.db.gset(guild.id, AT, int(time.time()))
    return None
