# -*- coding: utf-8 -*-
"""Красивые карточки: приветствие, «новый член семьи»."""
import io
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import config

GOLD_STOPS = [(0.0, (255, 255, 255)), (0.45, (239, 233, 223)), (0.8, (201, 193, 180)), (1.0, (143, 135, 124))]
CREAM = (214, 207, 196)
WHITE = (255, 250, 240)


@lru_cache(maxsize=64)
def font(name, size):
    for path in (config.FONTS / name, "DejaVuSans-Bold.ttf", "arialbd.ttf"):
        try:
            return ImageFont.truetype(str(path), size)
        except OSError:
            continue
    return ImageFont.load_default()


def _gradient(w, h, stops=GOLD_STOPS):
    grad = Image.new("RGB", (1, max(h, 1)))
    for y in range(h):
        t = y / max(h - 1, 1)
        for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
            if p0 <= t <= p1:
                k = (t - p0) / (p1 - p0 or 1)
                grad.putpixel((0, y), tuple(int(c0[i] + (c1[i] - c0[i]) * k) for i in range(3)))
                break
    return grad.resize((max(w, 1), max(h, 1)))


def text_width(text, f, spacing=0):
    return sum(f.getlength(ch) for ch in text) + spacing * max(len(text) - 1, 0)


def fit_font(text, name, max_w, start, min_size=16, spacing=0):
    size = start
    while size > min_size and text_width(text, font(name, size), spacing) > max_w:
        size -= 2
    return font(name, size)


def draw_text(img, xy, text, f, fill=WHITE, spacing=0, gold=False, shadow=True, anchor_center=False):
    """Текст с тенью, межбуквенным интервалом и (опционально) золотым градиентом."""
    w = int(text_width(text, f, spacing)) + 4
    asc, desc = f.getmetrics()
    h = asc + desc + 4
    x, y = xy
    if anchor_center:
        x = int(x - w / 2)
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    cx = 0
    for ch in text:
        d.text((cx, 0), ch, font=f, fill=255)
        cx += f.getlength(ch) + spacing
    if shadow:
        sh = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sh.putalpha(mask.filter(ImageFilter.GaussianBlur(3)).point(lambda v: int(v * 0.75)))
        img.alpha_composite(sh, (x + 2, y + 3))
    fill_img = _gradient(w, h).convert("RGBA") if gold else Image.new("RGBA", (w, h), fill + (255,))
    fill_img.putalpha(mask)
    img.alpha_composite(fill_img, (x, y))
    return w


def wrap(text, f, max_w, max_lines=2):
    words, lines, cur = text.split(), [], ""
    for wd in words:
        test = (cur + " " + wd).strip()
        if text_width(test, f) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = wd
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while text_width(lines[-1] + "…", f) > max_w and " " in lines[-1]:
            lines[-1] = lines[-1].rsplit(" ", 1)[0]
        lines[-1] += "…"
    return lines


def load_avatar(data, size):
    try:
        im = Image.open(io.BytesIO(data)) if data else None
        im = im.convert("RGBA") if im else None
    except Exception:
        im = None
    if im is None:
        im = Image.new("RGBA", (size, size), (15, 15, 15, 255))
        d = ImageDraw.Draw(im)
        d.text((size // 2, size // 2), "?", font=font("Montserrat-Bold.ttf", size // 2), fill=(232, 226, 214), anchor="mm")
    return ImageOps.fit(im, (size, size), Image.LANCZOS)


def circle(im, size):
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    out = im.copy()
    out.putalpha(mask.resize((size, size), Image.LANCZOS))
    return out


def rounded(im, radius):
    w, h = im.size
    mask = Image.new("L", (w * 4, h * 4), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w * 4 - 1, h * 4 - 1), radius=radius * 4, fill=255)
    out = im.copy()
    out.putalpha(mask.resize((w, h), Image.LANCZOS))
    return out


def _png(img):
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    buf.seek(0)
    return buf


CARD_SIZE = (1100, 400)


def card_background(src=None):
    """Фон карточки: свой (путь или байты — обрезаем под 1100×400 и чуть затемняем, чтобы текст читался),
    стандартный (src="default", только домашняя семья) или нейтральный тёмный без чужих гербов (src=None)."""
    w, h = CARD_SIZE
    if src == "default":
        return Image.open(config.ASSETS / "welcome_bg.png").convert("RGBA").resize(CARD_SIZE)
    if src is not None:
        try:
            im = Image.open(io.BytesIO(src) if isinstance(src, (bytes, bytearray)) else src).convert("RGBA")
            im = ImageOps.fit(im, CARD_SIZE, Image.LANCZOS)
            shade = Image.linear_gradient("L").rotate(90).resize(CARD_SIZE)  # слева светлее, справа (текст) темнее
            dark = Image.new("RGBA", CARD_SIZE, (0, 0, 0, 0))
            dark.putalpha(shade.point(lambda v: 70 + v * 110 // 255))
            im.alpha_composite(dark)
            return im
        except Exception:  # noqa: BLE001 — битый файл: нейтральный фон
            pass
    bg = Image.new("RGBA", CARD_SIZE, (16, 15, 18, 255))
    glow = Image.new("RGBA", CARD_SIZE, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((-200, -260, 620, 660), fill=(201, 162, 85, 38))
    bg.alpha_composite(glow.filter(ImageFilter.GaussianBlur(90)))
    frame = Image.new("RGBA", CARD_SIZE, (0, 0, 0, 0))
    ImageDraw.Draw(frame).rounded_rectangle((10, 10, w - 11, h - 11), radius=18, outline=(201, 162, 85, 90), width=2)
    bg.alpha_composite(frame)
    return bg


BRAND_CREAM, BRAND_PEACH, BRAND_RED = (246, 238, 226), (236, 194, 164), (208, 20, 24)


def brand_card(bg, avatar_bytes, title, name, subtitle):
    """Карточка домашней семьи: бордовый узор, светлый текст, справа — портрет с герба (он уже на фоне)."""
    size, cx, cy, x, maxw = 212, 158, 200, 296, 440
    k = 3  # круги рисуем крупно и уменьшаем — ровный край
    ring = Image.new("RGBA", (244 * k, 244 * k), (0, 0, 0, 0))
    d = ImageDraw.Draw(ring)
    for r, color in ((121, (24, 0, 0)), (118, BRAND_CREAM), (113, BRAND_RED), (108, (24, 0, 0))):
        d.ellipse(((122 - r) * k, (122 - r) * k, (122 + r) * k, (122 + r) * k), fill=color + (255,))
    bg.alpha_composite(ring.resize((244, 244), Image.LANCZOS), (cx - 122, cy - 122))
    bg.alpha_composite(circle(load_avatar(avatar_bytes, size), size), (cx - size // 2, cy - size // 2))
    f_title = fit_font(title.upper(), "Montserrat-ExtraBold.ttf", maxw, 26, 16, spacing=4)
    draw_text(bg, (x, 98), title.upper(), f_title, fill=BRAND_PEACH, spacing=4)
    f_name = fit_font(name, "Montserrat-Bold.ttf", maxw, 56, 24)
    if text_width(name, f_name) > maxw:  # очень длинное имя — с многоточием, на портрет не залезаем
        while name and text_width(name + "…", f_name) > maxw:
            name = name[:-1]
        name = name.rstrip() + "…"
    draw_text(bg, (x, 138), name, f_name, fill=BRAND_CREAM)
    line = ImageDraw.Draw(bg)
    line.line((x + 14, 226, x + maxw - 40, 226), fill=BRAND_PEACH + (255,), width=2)
    line.polygon([(x, 217), (x + 3, 223), (x + 9, 226), (x + 3, 229), (x, 235), (x - 3, 229), (x - 9, 226), (x - 3, 223)],
                 fill=BRAND_RED + (255,))
    f_sub = font("Montserrat-Medium.ttf", 23)
    for i, ln in enumerate(wrap(subtitle, f_sub, maxw, 3)):
        draw_text(bg, (x, 246 + i * 32), ln, f_sub, fill=(232, 216, 202))
    return _png(bg)


def welcome_card(avatar_bytes, title, name, subtitle, background="default"):
    bg = card_background(background)
    if background == "default":
        return brand_card(bg, avatar_bytes, title, name, subtitle)
    size = 236
    cx, cy = 185, 200
    glow = Image.new("RGBA", bg.size, (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((cx - 135, cy - 135, cx + 135, cy + 135), fill=(232, 226, 214, 70))
    bg.alpha_composite(glow.filter(ImageFilter.GaussianBlur(18)))
    ring = Image.new("RGBA", bg.size, (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((cx - 127, cy - 127, cx + 127, cy + 127), fill=(232, 226, 214, 255))
    bg.alpha_composite(ring)
    av = circle(load_avatar(avatar_bytes, size), size)
    bg.alpha_composite(av, (cx - size // 2, cy - size // 2))

    x, maxw = 392, 650
    draw_text(bg, (x, 84), title.upper(), font("Montserrat-ExtraBold.ttf", 30), spacing=6, gold=True)
    f_name = fit_font(name, "Montserrat-Bold.ttf", maxw, 64, 30)
    draw_text(bg, (x, 134), name, f_name)
    line = Image.new("RGBA", (maxw, 3), (0, 0, 0, 0))
    lg = _gradient(maxw, 3).convert("RGBA")
    fade = Image.linear_gradient("L").rotate(90).resize((maxw, 3))
    lg.putalpha(ImageOps.invert(fade))
    line.alpha_composite(lg)
    bg.alpha_composite(line, (x, 236))
    f_sub = font("Montserrat-Medium.ttf", 26)
    for i, ln in enumerate(wrap(subtitle, f_sub, maxw, 2)):
        draw_text(bg, (x, 256 + i * 36), ln, f_sub, fill=CREAM)
    return _png(bg)
