# -*- coding: utf-8 -*-
"""Значки под тему семьи: плитка нужной формы и цвета + значок (assets/glyphs, цветной или в два цвета темы). Без Discord и сети.
Одни и те же значки — в картинках панелей (core/panelart) и в эмодзи на кнопках (core/appemoji)."""
import io
import math
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from core import config, design

GLYPHS = config.ASSETS / "glyphs"
BIG = 512


@lru_cache(maxsize=64)
def glyph(name):
    try:
        with Image.open(GLYPHS / f"{name}.png") as im:
            return im.convert("RGBA")
    except OSError:
        return None


def look(theme):
    """Из полной темы (design.full) — только то, от чего зависят значки: по этому ключу и храним готовые."""
    return tuple(theme.get(k) for k in ("tile", "fill", "glyph", "accent", "box", "gold", "text", "line", "bg"))


def _shape(kind, s):
    m, o = Image.new("L", (s, s), 0), 10  # отступ от края: иначе кант рвётся там, где фигура касается границы
    d, a = ImageDraw.Draw(m), s - 1 - o
    if kind == "circle":
        d.ellipse((o, o, a, a), fill=255)
    elif kind == "square":
        d.rounded_rectangle((o, o, a, a), s // 24, fill=255)
    elif kind in ("hex", "diamond"):
        n, r = (6 if kind == "hex" else 4), s / 2 - o
        d.polygon([(s / 2 + math.sin(2 * math.pi * i / n) * r, s / 2 - math.cos(2 * math.pi * i / n) * r) for i in range(n)], fill=255)
    else:
        d.rounded_rectangle((o, o, a, a), int(s * 0.28), fill=255)
    return m


def _duo(g, dark, light):
    """Цветной значок → в два цвета темы, как гравюра: тени — dark, свет — light."""
    a = g.getchannel("A")
    grey = ImageOps.autocontrast(g.convert("RGB").convert("L"), cutoff=2, mask=a.point(lambda v: 255 if v > 128 else 0))
    out = ImageOps.colorize(grey, dark, light).convert("RGBA")
    out.putalpha(a)
    return out


@lru_cache(maxsize=600)
def _tile(name, key, size):
    tile, fill, mode, accent, box, gold, text, line, _bg = key
    g = glyph(name)
    if g is None:
        return None
    accent, box, gold, text, line = (design.rgb(c) for c in (accent, box, gold, text, line))
    top, low = {"box": (design.mix(box, line, 0.8), box), "gold": ((217, 178, 95), (138, 106, 42)), "light": ((255, 255, 255), (238, 236, 230))}.get(
        fill, (design.mix(accent, (255, 255, 255), 0.86), design.mix(accent, (0, 0, 0), 0.55)))
    s, out = BIG, Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    if tile != "none":
        m = _shape(tile, s)
        grad = Image.composite(Image.new("RGB", (s, s), low), Image.new("RGB", (s, s), top), Image.linear_gradient("L").resize((s, s)))
        out.paste(grad, (0, 0), m)
        edge = ImageChops.subtract(m, m.filter(ImageFilter.MinFilter(17)))  # тонкий кант
        out.paste(Image.new("RGB", (s, s), gold if fill in ("box", "light") else design.mix(top, (255, 255, 255), 0.7)), (0, 0), edge)
    back = design.mix(top, low, 0.5)
    if mode == "duo":
        dark = design.light(back) < 0.35  # на тёмной плитке значок светлый, на светлой — тёмный
        g = _duo(g, design.mix(back, text, 0.45) if dark else (12, 12, 12), text if dark else (225, 222, 215))
    k = {"none": 0.96, "hex": 0.56, "diamond": 0.48, "circle": 0.6}.get(tile, 0.62)
    e = g.resize((int(s * k),) * 2, Image.LANCZOS)
    at = ((s - e.width) // 2,) * 2
    shade = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    shade.paste((0, 0, 0, 90), (at[0], at[1] + 10), e.getchannel("A"))
    if tile != "none":
        out.alpha_composite(shade.filter(ImageFilter.GaussianBlur(9)))
    out.alpha_composite(e, at)
    return out.resize((size, size), Image.LANCZOS)


def tile(name, theme, size):
    """Значок в стиле темы — картинка size×size с прозрачностью; нет такого значка — None."""
    return _tile(name, theme if isinstance(theme, tuple) else look(theme), size)


@lru_cache(maxsize=48)
def _own(data, shape, size):
    try:
        with Image.open(io.BytesIO(data)) as im:
            clear, im = im.mode == "RGBA", im.convert("RGBA")
    except Exception:  # noqa: BLE001 — битый файл не должен ронять панель: останется обычный значок
        return None
    out = Image.new("RGBA", (BIG, BIG), (0, 0, 0, 0))
    if clear:  # вырезанный значок — целиком, как есть
        im = ImageOps.contain(im, (int(BIG * 0.96),) * 2, Image.LANCZOS)
        out.alpha_composite(im, ((BIG - im.width) // 2, (BIG - im.height) // 2))
    else:  # снимок с фоном — по форме плитки темы, чтобы не выбивался из ряда
        out.paste(ImageOps.fit(im, (BIG, BIG), Image.LANCZOS), (0, 0), _shape("square" if shape == "none" else shape, BIG))
    return out.resize((size, size), Image.LANCZOS)


def own(data, shape, size):
    """Свой значок семьи (байты из uploads) вместо плитки: shape — форма плитки темы. Не открылся — None."""
    return _own(bytes(data), shape, size) if data else None


def own_png(data, shape, size=128):
    """То же — байты PNG для эмодзи."""
    return _bytes(own(data, shape, size))


def png(name, theme, size=128):
    """То же — байты PNG (эмодзи для Discord)."""
    return _bytes(tile(name, theme, size))


def _bytes(im):
    if im is None:
        return None
    b = io.BytesIO()
    im.save(b, "PNG", optimize=True)
    return b.getvalue()
