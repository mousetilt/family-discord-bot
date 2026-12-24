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

from core import config, net, plots, uploads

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
          "Придумай смешную визуальную метафору с гиперболой. Главное в кадре — ПРЕДМЕТЫ, животные, машины или "
          "обстановка (без крупных человеческих лиц и рук — нейросеть рисует их криво); один крупный понятный объект. "
          "СТИЛЬ (перенеси в prompt дословно, по-английски): {art}. Чёткая детализированная картинка, крупный главный "
          "объект, высокое качество. Без текста, без надписей, без букв, без логотипов.")
STYLES = ("fun", "serious")
# художественные стили весёлых обложек — чередуются, подряд не повторяются (covers:recent)
ART = {
    "comic": ("комикс поп-арт", "bold pop-art comic book illustration, thick clean ink outlines, halftone dots, "
                                "dynamic angle, saturated colors, sharp details"),
    "toon3d": ("3D-мультфильм", "high quality 3D animated movie still, expressive cartoon characters, soft studio "
                                "lighting, vibrant colors, crisp detail"),
    "flat": ("плоская векторная графика", "clean flat vector illustration, bold geometric shapes, limited vivid "
                                          "palette, crisp edges, minimal shading"),
    "retro": ("ретро-плакат", "vintage retro poster illustration, bold simple shapes, warm limited palette, screen "
                              "print texture, strong silhouette"),
    "clay": ("пластилин", "claymation stop-motion scene, plasticine characters, miniature handmade set, soft "
                          "lighting, sharp focus"),
    "neon": ("неон-синтвейв", "synthwave neon night scene, glowing magenta and cyan lights, retro-futuristic, sharp "
                              "silhouettes, high contrast"),
    "anime": ("аниме", "anime key visual illustration, vibrant colors, cinematic lighting, detailed background, "
                       "clean line art"),
    "paper": ("бумажная аппликация", "layered paper-cut collage art, craft paper textures, playful depth, bright "
                                     "colors, crisp edges"),
}
SERIOUS_ART = "cinematic photorealistic shot, dramatic lighting, sharp focus, high detail"
TRIES = 3            # сколько раз рисовать, пока картинка не пройдёт проверку
PASS_SCORE = 7       # оценка ИИ-проверяющего (1–10), с которой картинку берём сразу
MIN_SCORE = 6        # ниже — картинку не ставим вовсе (обложка без рисунка)
CHECK_SYSTEM = """Ты строгий арт-директор. Тебе дают картинку-обложку для объявления в Discord и тему.
Оцени качество. Верни JSON: {"score":1-10,"sharp":true,"faces_ok":true,"text":false,"fits":true,"why":"коротко"}.
score — общее качество как обложки: чёткость, композиция, нет ли каши и артефактов. sharp — картинка резкая, не мутная.
faces_ok — нет уродливых лиц, лишних пальцев, сломанной анатомии (нет людей — true). text — есть ли в САМОЙ картинке
буквы или надписи. Мелкий значок «pollinations.ai» в правом нижнем углу — это подпись сервиса, её НЕ учитывай вовсе (ни в
text, ни в score). fits — подходит ли к теме. Будь строг: мутное, кривое, со слипшимися лицами — не выше 5."""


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
    """Вырезать 16:9 и привести к размеру обложки. Режем ДО изменения размера: иначе узкая полоска раздулась бы до
    1280×96000. Крайние пропорции и огромные картинки — ValueError (обложка выйдет без фото)."""
    from PIL import Image
    if max(img.size) > 12 * min(img.size):
        raise ValueError("слишком узкая картинка")
    uploads.shrink(img, W)
    k = max(W / img.width, H / img.height)
    w, h = min(img.width, max(1, round(W / k))), min(img.height, max(1, round(H / k)))
    x, y = (img.width - w) // 2, (img.height - h) // 3  # чуть выше центра — лица/главное чаще сверху
    return img.crop((x, y, x + w, y + h)).convert("RGB").resize((W, H), Image.LANCZOS)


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


def _pieces(draw, word, font, width):
    """Слово длиннее строки — кусками: иначе оно уехало бы за край обложки."""
    out = [""]
    for ch in word:
        if out[-1] and draw.textlength(out[-1] + ch, font=font) > width:
            out.append("")
        out[-1] += ch
    return out


def _wrap(draw, text, font, width):
    # короткие предлоги/союзы не оставляем в конце строки: «в\u00a0субботу»
    text = re.sub(r"(?<![\w])([А-Яа-яЁёA-Za-z]{1,2}) ", "\\1\u00a0", " ".join(text.split()))
    text = text.replace(" — ", "\u00a0— ").replace(" – ", "\u00a0– ")  # тире не уходит в начало строки
    text = re.sub(r"(\d) (?=[а-яё])", "\\1\u00a0", text)  # «23 декабря» — вместе
    lines, cur = [], ""
    for w in (part for word in text.split(" ") for part in _pieces(draw, word, font, width)):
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
    while len(lines[-1]) > 1 and draw.textlength(lines[-1] + "…", font=f) > width:
        lines[-1] = lines[-1][:-1].rstrip()
    lines[-1] += "…"
    return f, lines, 38


def clean_title(title):
    t = re.sub(r"<[@#:&!][^>]*>|\*\*|__|~~|`", "", str(title or ""))
    t = plots.clean(t, 1000) if t.strip() else ""  # эмодзи и значки шрифт не рисует — вместо них были бы квадраты
    t = re.sub(r"^[^\w«\"(]+", "", t)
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
    s = session or net.public_session(timeout=aiohttp.ClientTimeout(total=25))
    try:
        async with (net.open_public(s, url) if own else s.get(url, allow_redirects=True)) as r:
            if r.status != 200 or not str(r.headers.get("Content-Type", "")).startswith("image/"):
                return None
            return await net.read_limited(r, MAX_BYTES) or None
    except Exception:  # noqa: BLE001 — сеть/таймаут: просто без фото
        return None
    finally:
        if own:
            await s.close()


def pick_art(db, gid, art=None):
    """Стиль весёлой обложки: заданный или случайный из тех, что не были в последних 3 обложках семьи."""
    import random
    if art in ART:
        return art
    recent = [x for x in str((db.gget(gid, "covers:recent") if gid else "") or "").split(",") if x]
    pool = [k for k in ART if k not in recent[-3:]] or list(ART)
    return random.choice(pool)


def remember_art(db, gid, art):
    if not gid or art not in ART:
        return
    recent = [x for x in str(db.gget(gid, "covers:recent") or "").split(",") if x in ART]
    db.gset(gid, "covers:recent", ",".join((recent + [art])[-5:]))


def tech_check(data):
    """Техническая проверка картинки без ИИ → (оценка 0–10, причина или ''). Мутное, пустое, мелкое — низко."""
    from PIL import Image, ImageFilter, ImageStat
    try:
        im = uploads.shrink(Image.open(io.BytesIO(data)), 1024)
        im.load()
    except Exception:  # noqa: BLE001
        return 0, "битый файл"
    if im.width < 512 or im.height < 288:
        return 2, "слишком маленькая"
    g = im.convert("L")
    g.thumbnail((1024, 1024))
    spread = ImageStat.Stat(g).stddev[0]
    if spread < 18:
        return 2, "почти однотонная"
    # резкость: сколько деталей теряется, если картинку чуть размыть. Резкая теряет много (отношение ~0.7),
    # мутная почти ничего (~0.9+) — замерено на обложках Pollinations
    edges = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).mean[0] or 0.001
    soft = ImageStat.Stat(g.filter(ImageFilter.GaussianBlur(2)).filter(ImageFilter.FIND_EDGES)).mean[0]
    ratio = soft / edges
    score = max(0.0, min(10.0, (0.95 - ratio) / 0.025))
    return round(score, 1), ("мутная" if score < 4 else "")


async def ai_check(ai, data, title):
    """Оценка ИИ со зрением → dict или None (зрения нет / не ответил)."""
    if not getattr(ai, "vision", False):
        return None
    from core import imagine
    try:
        jpg = (await asyncio.to_thread(imagine.prepare, data))[0]
        d = await ai.ask_json(CHECK_SYSTEM, f"Тема обложки: {clean_title(title)}", max_tokens=200, light=True,
                              images=[("image/jpeg", jpg)])
    except Exception as e:  # noqa: BLE001
        log.info("Обложка: проверка ИИ не вышла — %s", str(e)[:120])
        return None
    if not isinstance(d, dict):
        return None
    try:
        score = float(d.get("score") or 0)
    except (TypeError, ValueError):
        score = 0
    if d.get("sharp") is False or d.get("faces_ok") is False:
        score = min(score, 5)
    if d.get("text") is True:
        score = min(score, 6)
    if d.get("fits") is False:
        score = min(score, 5)
    return {"score": max(0.0, min(10.0, score)), "why": str(d.get("why") or "")[:120]}


async def ai_background(bot, guild, title, text, style="serious", art=None, info=None):
    """Картинка ИИ под новость → байты или None. До TRIES попыток: каждую проверяем (техника + ИИ со зрением),
    берём первую хорошую, иначе лучшую из прошедших техническую проверку. info (dict) — что вышло: стиль, попытки, оценка."""
    from core import imagine
    info = info if info is not None else {}
    ai = bot.ai_for(guild)
    gid = getattr(guild, "id", None)
    if style == "fun":
        art = pick_art(bot.db, gid, art)
        ask = AI_FUN.format(title=clean_title(title), text=" ".join(str(text or "").split())[:300], art=ART[art][1])
    else:
        art = None
        ask = AI_ASK.format(title=clean_title(title), text=" ".join(str(text or "").split())[:300]) + " " + SERIOUS_ART
    info.update(art=art, art_name=ART[art][0] if art else "кино-кадр", tries=0, score=None, notes=[])
    try:
        spec = await imagine.compose(ai, ask)
    except Exception as e:  # noqa: BLE001
        log.info("Обложка: описание не составлено — %s", str(e)[:150] or type(e).__name__)
        info["notes"].append("ИИ не составил описание")
        return None
    prompt = spec["prompt"]
    if art and ART[art][1].split(",")[0] not in prompt:
        prompt = (prompt + ", " + ART[art][1])[:imagine.PROMPT_MAX]
    pics = bot.get_cog("Pictures")
    cf = pics.creds(guild)[0] if pics else imagine.creds(bot.db, gid)
    best = None
    for n in range(1, TRIES + 1):
        if pics and not pics.take_cover(guild):  # общий с «нарисуй…» лимит семьи, место занимаем до рисования
            info["notes"].append("картинки семьи на сегодня кончились")
            break
        info["tries"] = n
        try:
            data, _ = await imagine.draw(prompt, "wide", cf)
        except Exception as e:  # noqa: BLE001 — сервис занят/отказ: дальше пробовать бессмысленно
            if pics:
                imagine.bump(bot.db, gid, n=-1)
            log.info("Обложка: картинка ИИ не вышла — %s", str(e)[:150] or type(e).__name__)
            info["notes"].append("сервис картинок не ответил")
            break
        tech, why = await asyncio.to_thread(tech_check, data)
        if why:
            info["notes"].append(f"попытка {n}: {why}")
            continue
        judge = await ai_check(ai, data, title)
        score = judge["score"] if judge else tech
        if judge and judge["why"]:
            info["notes"].append(f"попытка {n}: {judge['score']:.0f}/10 — {judge['why']}")
        if not best or score > best[0]:
            best = (score, data)
        if score >= (PASS_SCORE if judge else 6):
            break
    if not best:
        return None
    if best[0] < MIN_SCORE:  # все попытки плохие — лучше чистая обложка без рисунка, чем каша
        info["score"] = round(best[0], 1)
        info["notes"].append(f"лучшая — {best[0]:.0f}/10, ниже {MIN_SCORE}: ставлю обложку без рисунка")
        return None
    info["score"] = round(best[0], 1)
    remember_art(bot.db, gid, art)
    return best[1]


def family_look(bot, guild):
    """(название семьи, цвет) для обложки."""
    try:
        name = bot.family(guild).get("name") or ""
    except Exception:  # noqa: BLE001
        name = ""
    color = bot.db.gget(guild.id, "family:color") if guild else None
    return name, _rgb(color) if color else GOLD


async def cover(bot, guild, title, text="", mode="ai", photo=None, kind="НОВОСТИ", style=None, art=None, info=None):
    """PNG обложки или None (mode none/own — обложку не делаем)."""
    if mode not in ("ai", "photo", "plain"):
        return None
    if style not in STYLES:  # по умолчанию — весело (решение владельца 2026-12-15); своё — guild_settings covers:style
        style = (bot.db.gget(guild.id, "covers:style") if guild else None) or "fun"
        style = style if style in STYLES else "fun"
    bg = photo if mode == "photo" and photo else None
    if mode in ("ai", "photo") and not bg:
        bg = await ai_background(bot, guild, title, text, style, art, info)
    name, accent = family_look(bot, guild)
    return await asyncio.to_thread(poster, title, name, kind, bg, accent, None, style)
