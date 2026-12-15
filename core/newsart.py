# -*- coding: utf-8 -*-
"""Обложки новостей и объявлений: фон (фото источника, картинка ИИ или градиент) + заголовок, семья, дата — Pillow.

`poster(title, ...)` → PNG 1280×720 (без сети). `cover(bot, guild, title, text, mode, photo)` — полный путь:
  mode "ai"    — ИИ пишет описание (core.imagine.compose), рисует Cloudflare/Pollinations → обложка с заголовком;
  mode "photo" — фон из photo (байты: фото новости из ретрансляции), нет фото — как "ai";
  mode "plain" — только градиент с заголовком (быстро, без ИИ);
  что-то не вышло (нет ИИ, сервис занят, отказ) — откат на градиент: объявление без обложки не остаётся.
Своя картинка семьи («own») сюда не ходит — она публикуется как есть. `fetch_image` — скачать фото новости (только
https, ≤8 МБ, только картинки)."""
import asyncio
import datetime as dt
import io
import logging
import re
import textwrap

from core import config

log = logging.getLogger("family-bot.newsart")
W, H = 1280, 720
FONTS = config.BASE_DIR / "assets" / "fonts"
GOLD = (217, 178, 95)
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
MODES = {"ai": "🎨 Обложка от ИИ", "plain": "🟨 Обложка без рисунка", "own": "🖼 Своя картинка", "none": "🚫 Без картинки"}
MAX_BYTES = 8 * 1024 * 1024
AI_ASK = ("Иллюстрация-обложка к новости RP-семьи в игре про современную Россию: {title}. {text}. "
          "Кинематографичный кадр, атмосферно, без текста, без надписей, без логотипов, без букв.")
AI_FUN = ("Весёлая креативная иллюстрация-обложка к объявлению RP-семьи (игра про современную Россию): {title}. {text}. "
          "Придумай смешную визуальную метафору или забавную сценку с гиперболой, сочные яркие цвета, стиль "
          "мультяшного комикса или 3D-мультфильма, выразительные эмоции персонажей. Без текста, без надписей, "
          "без букв, без логотипов.")
STYLES = ("fun", "serious")


def _font(name, size):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(str(FONTS / name), size)
    except OSError:
        return ImageFont.load_default()


def _rgb(color):
    """'#d9b25f' / int / (r,g,b) → (r,g,b); мусор — золото."""
    try:
        if isinstance(color, (tuple, list)) and len(color) == 3:
            return tuple(max(0, min(255, int(x))) for x in color)
        if isinstance(color, int):
            return (color >> 16 & 255, color >> 8 & 255, color & 255)
        s = str(color or "").strip().lstrip("#")
        if re.fullmatch(r"[0-9a-fA-F]{6}", s):
            return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except (TypeError, ValueError):
        pass
    return GOLD


def date_ru(d=None):
    d = d or (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)).date()
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def _cover_crop(img):
    from PIL import Image
    img = img.convert("RGB")
    k = max(W / img.width, H / img.height)
    img = img.resize((max(W, round(img.width * k)), max(H, round(img.height * k))), Image.LANCZOS)
    x, y = (img.width - W) // 2, (img.height - H) // 3  # чуть выше центра — лица/главное чаще сверху
    return img.crop((x, y, x + W, y + H))


def _gradient(accent):
    from PIL import Image, ImageDraw, ImageFilter
    top, bot = (14, 16, 24), tuple(int(c * 0.35) for c in accent)
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
    glow = Image.new("L", (W, H), 0)
    gd = ImageDraw.Draw(glow)
    gd.ellipse((W * 0.55, -H * 0.4, W * 1.35, H * 0.7), fill=110)
    gd.ellipse((-W * 0.3, H * 0.55, W * 0.35, H * 1.4), fill=60)
    glow = glow.filter(ImageFilter.GaussianBlur(120))
    img.paste(Image.new("RGB", (W, H), accent), (0, 0), glow)
    return img


def _shade(img):
    """Затемнение снизу и слева — чтобы заголовок читался на любом фото."""
    from PIL import Image
    mask = Image.new("L", (W, H), 0)
    px = mask.load()
    for y in range(H):
        vy = max(0.0, (y - H * 0.25) / (H * 0.75)) ** 1.3
        for x in range(0, W, 4):
            vx = max(0.0, 1 - x / (W * 0.9)) * 0.45
            v = int(255 * min(0.92, 0.18 + vy * 0.8 + vx * vy))
            for i in range(4):
                if x + i < W:
                    px[x + i, y] = v
    return Image.composite(Image.new("RGB", (W, H), (6, 7, 12)), img, mask)


def _wrap(draw, text, font, width):
    # короткие предлоги/союзы не оставляем в конце строки: «в\u00a0субботу»
    text = re.sub(r"(?<![\w])([А-Яа-яЁёA-Za-z]{1,2}) ", "\\1\u00a0", " ".join(text.split()))
    text = text.replace(" — ", "\u00a0— ").replace(" – ", "\u00a0– ")  # тире не уходит в начало строки
    text = re.sub(r"(\d) (?=[а-яё])", "\\1\u00a0", text)  # «23 декабря» — вместе
    words, lines, cur = text.split(" "), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= width or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit_title(draw, title, width, max_lines=3):
    for size in (76, 68, 60, 54, 48, 42, 38):
        f = _font("Montserrat-ExtraBold.ttf", size)
        lines = _wrap(draw, title, f, width)
        if len(lines) <= max_lines:
            return f, lines, size
    f = _font("Montserrat-ExtraBold.ttf", 38)
    lines = _wrap(draw, title, f, width)[:max_lines]
    lines[-1] = textwrap.shorten(lines[-1] + " …", 60, placeholder="…")
    return f, lines, 38


def clean_title(title):
    t = re.sub(r"<[@#:&!][^>]*>|\*\*|__|~~|`", "", str(title or ""))
    t = re.sub(r"^[^\wА-Яа-яЁё«\"(]+", "", t)  # эмодзи и значки в начале (📢, 📰) шрифт не рисует
    return " ".join(t.split())[:140] or "Новости"


def _sticker(img, text, accent, xy, angle=-4):
    """Плашка-стикер: заливка цветом семьи, тёмный текст, лёгкий наклон."""
    from PIL import Image, ImageDraw
    f = _font("Montserrat-ExtraBold.ttf", 26)
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    w = int(probe.textlength(text, font=f)) + 44
    tile = Image.new("RGBA", (w + 20, 70), (0, 0, 0, 0))
    td = ImageDraw.Draw(tile)
    td.rounded_rectangle((14, 14, w + 14, 64), radius=14, fill=(0, 0, 0, 120))  # тень
    td.rounded_rectangle((6, 6, w + 6, 56), radius=14, fill=accent + (255,), outline=(255, 255, 255, 230), width=3)
    td.text((28, 15), text, font=f, fill=(18, 16, 22))
    tile = tile.rotate(angle, resample=Image.BICUBIC, expand=True)
    img.paste(tile, xy, tile)


def poster(title, family="", kind="НОВОСТИ", background=None, accent=None, when=None, style="serious"):
    """PNG-байты обложки 1280×720. background — байты картинки (или None). style: serious · fun (стикер, маркер)."""
    from PIL import Image, ImageDraw
    accent = _rgb(accent)
    img = None
    if background:
        try:
            img = _shade(_cover_crop(Image.open(io.BytesIO(background))))
        except Exception:  # noqa: BLE001 — битая картинка → градиент
            img = None
    if img is None:
        img = _gradient(accent)
    d = ImageDraw.Draw(img)
    pad = 64
    fun = style == "fun"
    tag = " · ".join(x for x in (str(family or "").strip()[:40], kind) if x).upper()
    if fun:
        _sticker(img, tag, accent, (pad - 14, pad - 18))
        d = ImageDraw.Draw(img)
    else:  # плашка «семья · вид»
        small = _font("Montserrat-Bold.ttf", 24)
        tw = d.textlength(tag, font=small)
        d.rounded_rectangle((pad, pad, pad + tw + 36, pad + 46), radius=23, fill=(8, 9, 14), outline=accent, width=2)
        d.text((pad + 18, pad + 9), tag, font=small, fill=accent)
    # заголовок снизу
    f, lines, size = _fit_title(d, clean_title(title), W - pad * 2 - (16 if fun else 0))
    gap = int(size * (1.22 if fun else 1.12))
    date_f = _font("Montserrat-Medium.ttf", 26)
    y = H - pad - 30 - 34 - gap * len(lines)
    for i, ln in enumerate(lines):
        if fun:  # маркер под строкой: последняя — цветом семьи, остальные — тёмные
            lw = d.textlength(ln, font=f)
            top = y + int(size * 0.18)
            col = accent if i == len(lines) - 1 else (14, 14, 20)
            d.rounded_rectangle((pad - 12, top, pad + lw + 12, top + int(size * 0.98)), radius=10, fill=col)
            ink = (18, 16, 22) if i == len(lines) - 1 else (250, 248, 240)
            d.text((pad, y), ln, font=f, fill=ink)
        else:
            d.text((pad + 2, y + 3), ln, font=f, fill=(0, 0, 0))
            d.text((pad, y), ln, font=f, fill=(245, 242, 235))
        y += gap
    y += 26
    d.rectangle((pad, y + 12, pad + 90, y + 17), fill=accent)
    d.text((pad + 110, y), date_ru(when), font=date_f, fill=(205, 205, 212))
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


async def fetch_image(url, session=None):
    """Фото новости по ссылке → байты или None (только https, только картинка, ≤8 МБ)."""
    import aiohttp
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > 1000:
        return None
    own = session is None
    s = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
    try:
        async with s.get(url, allow_redirects=True) as r:
            if r.status != 200 or not str(r.headers.get("Content-Type", "")).startswith("image/"):
                return None
            data = await r.content.read(MAX_BYTES + 1)
            return data if 0 < len(data) <= MAX_BYTES else None
    except Exception:  # noqa: BLE001 — сеть/таймаут: просто без фото
        return None
    finally:
        if own:
            await s.close()


async def ai_background(bot, guild, title, text, style="serious"):
    """Картинка ИИ под новость → байты или None (нет ИИ, отказ, сервис занят)."""
    from core import imagine
    try:
        ask = AI_FUN if style == "fun" else AI_ASK
        spec = await imagine.compose(bot.ai_for(guild), ask.format(title=clean_title(title),
                                                                   text=" ".join(str(text or "").split())[:300]))
        pics = bot.get_cog("Pictures")
        cf = pics.creds(guild)[0] if pics else imagine.creds(bot.db, guild.id)
        data, _ = await imagine.draw(spec["prompt"], "wide", cf)
        return data
    except Exception as e:  # noqa: BLE001
        log.info("Обложка: картинка ИИ не вышла — %s", str(e)[:150] or type(e).__name__)
        return None


def family_look(bot, guild):
    """(название семьи, цвет) для обложки."""
    try:
        name = bot.family(guild).get("name") or ""
    except Exception:  # noqa: BLE001
        name = ""
    color = bot.db.gget(guild.id, "family:color") if guild else None
    return name, _rgb(color) if color else GOLD


async def cover(bot, guild, title, text="", mode="ai", photo=None, kind="НОВОСТИ", style=None):
    """PNG обложки или None (mode none/own — обложку не делаем)."""
    if mode not in ("ai", "photo", "plain"):
        return None
    if style not in STYLES:  # по умолчанию — весело (решение владельца 2026-12-15); своё — guild_settings covers:style
        style = (bot.db.gget(guild.id, "covers:style") if guild else None) or "fun"
        style = style if style in STYLES else "fun"
    bg = photo if mode == "photo" and photo else None
    if mode in ("ai", "photo") and not bg:
        bg = await ai_background(bot, guild, title, text, style)
    name, accent = family_look(bot, guild)
    return await asyncio.to_thread(poster, title, name, kind, bg, accent, None, style)
