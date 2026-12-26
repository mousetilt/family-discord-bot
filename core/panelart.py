# -*- coding: utf-8 -*-
"""Живые картинки панелей (Pillow, без сети и без Discord): общий стиль и детали, из которых собирается любая панель.

Стиль: у домашней семьи — бордовый фон с хохломой, кремовый текст и герб (как на карточках новичков); у остальных — те же
узоры в цвете семьи (`family:color`). Каждая функция ниже — одна панель: получает обычные словари (их собирает
core/boards.py) и отдаёт JPEG. Аватарки приходят готовыми байтами. Подключение к Discord — core/livepanel.py.
Discord показывает картинку шириной около 550 точек, поэтому мельче 21 пт здесь ничего не пишем."""
import datetime as dt
import hashlib
import io
import math
import statistics
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from core import config, design, iconart
from core.newsart import FONTS
from core.treasuryart import KINDS, MSK, money, plain, short

W, PAD = 1200, 48
GREEN, AMBER, RED, BLUE = (112, 204, 132), (240, 180, 92), (238, 74, 70), (132, 178, 236)


def mix(a, b, k):
    """k=1 — чистый a, k=0 — чистый b."""
    return tuple(int(x * k + y * (1 - k)) for x, y in zip(a, b, strict=True))


class Theme:
    """Тема семьи (core/design) → цвета кортежами. look["design"] — полная тема; нет её — стандартная."""

    def __init__(self, look):
        self.home = bool(look.get("home"))
        d = look.get("design") or design.full(self.home, look.get("accent"))
        c = {k: design.rgb(d[k]) for k in design.COLORS}
        self.base, self.deep, self.ink, self.box, self.line = c["bg"], c["bg2"], c["ink"], c["box"], c["line"]
        self.text, self.muted, self.accent, self.gold = c["text"], c["muted"], c["accent"], c["gold"]
        self.ornament, self.strength, self.frame, self.crest = d["ornament"], float(d["strength"]), d["frame"], d["crest"]
        self.radius, self.alpha, self.dark, self.blur = int(d["radius"]), float(d["alpha"]), float(d["dark"]), int(d["blur"])
        self.icons, self.title, self.sub = bool(d["icons"]), d.get("title") or "", d.get("sub") or ""
        self.icon_key = None if d.get("fill") == "gold" and d.get("tile") == "rounded" and d.get("glyph") == "color" else iconart.look(d)
        self.tile, self.own = d["tile"], look.get("own") or {}  # own — свои значки семьи: имя → байты
        self.head = {"ruslan": ruslan, "cormorant": cormorant}.get(d["font"], heavy)
        self.back = design.mix(self.box, design.mix(self.base, self.deep, 0.5), self.alpha)  # что под текстом на плашке

    def tone(self, color):
        """Цвет состояния (зелёный, жёлтый, красный) — чтобы читался и на светлой плашке."""
        if not color:
            return color
        edge, step = ((0, 0, 0) if design.light(self.back) > 0.35 else (255, 255, 255)), 0
        while design.contrast(color, self.back) < 3.2 and step < 12:
            color, step = design.mix(edge, color, 0.1), step + 1
        return color


@lru_cache(maxsize=64)
def font(name, size):
    try:
        return ImageFont.truetype(str(FONTS / name), size)
    except OSError:
        return ImageFont.load_default()


def bold(size):
    return font("Montserrat-Bold.ttf", size)


def medium(size):
    return font("Montserrat-Medium.ttf", size)


def heavy(size):
    return font("Montserrat-ExtraBold.ttf", size)


def ruslan(size):
    return font("RuslanDisplay.ttf", size)


def cormorant(size):
    return font("CormorantSC-Bold.ttf", int(size * 1.12))


def fit(text, f, width):
    """Обрезать текст с «…», чтобы влез."""
    text = str(text)
    if f.getlength(text) <= width:
        return text
    while text and f.getlength(text.rstrip() + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…" if text else ""


def fitted(text, make, sizes, width):
    """Подобрать кегль: (шрифт, текст)."""
    for size in sizes:
        if make(size).getlength(str(text)) <= width:
            return make(size), str(text)
    return make(sizes[-1]), fit(text, make(sizes[-1]), width)


@lru_cache(maxsize=1)
def _ornament():
    with Image.open(config.ASSETS / "ornament.png") as im:
        return im.convert("L")


@lru_cache(maxsize=48)
def _round(w, h, r):
    m = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), r * 2, fill=255)
    return m.resize((w, h), Image.LANCZOS)


def icon(name, size, t=None):
    """Значок: свой у семьи, золотая плитка главного сервера или в стиле темы t."""
    mine = iconart.own(t.own.get(name), t.tile, size) if t is not None else None
    if mine is not None:
        return mine
    return iconart.tile(name, t.icon_key, size) if t is not None and t.icon_key else _gold(name, size)


@lru_cache(maxsize=48)
def _gold(name, size):
    try:
        with Image.open(config.ASSETS / "emoji" / f"{name}.png") as im:
            return im.convert("RGBA").resize((size, size), Image.LANCZOS)
    except OSError:
        return None


@lru_cache(maxsize=1)
def _crest():
    try:
        with Image.open(config.ASSETS / "family" / "crest.png") as im:
            return im.convert("RGBA")
    except OSError:
        return None


@lru_cache(maxsize=12)
def _pattern(kind, h):
    """Узор 1200×h маской: рисуем вдвое крупнее и уменьшаем — линии ровные."""
    k, w = 2, W * 2
    im = Image.new("L", (w, h * k), 0)
    d = ImageDraw.Draw(im)
    if kind == "diag":
        for x in range(-h * k, w, 52):
            d.line((x, h * k, x + h * k, 0), fill=150 if x // 52 % 3 else 255, width=4 if x // 52 % 3 else 9)
    elif kind == "grid":
        for v in range(0, w, 96):
            d.line((v, 0, v, h * k), fill=150, width=3)
        for v in range(0, h * k, 96):
            d.line((0, v, w, v), fill=150, width=3)
        for x in range(0, w, 96):
            for y in range(0, h * k, 96):
                d.rectangle((x - 7, y - 7, x + 7, y + 7), fill=255)
    elif kind == "waves":
        for n, y in enumerate(range(-40, h * k + 80, 46)):
            pts = [(x, y + math.sin(x / 120 + n * 0.55) * 26 + math.sin(x / 47 + n) * 6) for x in range(0, w + 16, 16)]
            d.line(pts, fill=255 if n % 3 == 0 else 140, width=7 if n % 3 == 0 else 4, joint="curve")
    elif kind == "hex":
        r = 58
        for row, y in enumerate(range(0, h * k + r * 2, int(r * 1.5))):
            for x in range(0, w + r * 2, int(r * 1.74)):
                cx = x + (r * 0.87 if row % 2 else 0)
                p = [(cx + math.cos(math.pi / 6 + math.pi / 3 * i) * (r - 5), y + math.sin(math.pi / 6 + math.pi / 3 * i) * (r - 5)) for i in range(7)]
                full_ = (row * 7 + x // 100 * 5) % 11 == 0
                d.polygon(p[:6], fill=150 if full_ else None)
                d.line(p, fill=230, width=4, joint="curve")
    elif kind == "dots":
        for row, y in enumerate(range(0, h * k + 40, 40)):
            for x in range(0, w + 40, 40):
                r = 3 + 9 * (0.5 + 0.5 * math.sin(x / 260 + y / 180))
                cx = x + (20 if row % 2 else 0)
                d.ellipse((cx - r, y - r, cx + r, y + r), fill=255)
    elif kind == "stars":
        for row, y in enumerate(range(30, h * k + 120, 120)):
            for x in range(30, w + 140, 140):
                star(d, x + (70 if row % 2 else 0), y, 34 if (row + x // 140) % 2 else 18, 255)
    elif kind == "lace":
        for row, y in enumerate(range(0, h * k + 80, 62)):
            for x in range(-40, w + 80, 80):
                cx = x + (40 if row % 2 else 0)
                for r, on in ((40, 255), (34, 0), (26, 200), (20, 0)):
                    d.pieslice((cx - r, y - r, cx + r, y + r), 0, 180, fill=on)
                d.ellipse((cx - 6, y + 4, cx + 6, y + 16), fill=255)
    return im.resize((W, h), Image.LANCZOS)


def _ground(t, h, key, image=None):
    """Фон: своя картинка или переход с узором. У каждой панели — свой кусок узора (key), к середине он почти гаснет."""
    im = Image.composite(Image.new("RGB", (W, h), t.deep), Image.new("RGB", (W, h), t.base), Image.linear_gradient("L").resize((W, h)))
    if image:
        try:
            with Image.open(io.BytesIO(image)) as pic:
                own = ImageOps.fit(pic.convert("RGB"), (W, h), Image.LANCZOS)
            im = Image.blend(own.filter(ImageFilter.GaussianBlur(t.blur)) if t.blur else own, im, t.dark)
        except Exception:  # noqa: BLE001 — битая картинка не должна ронять панель: остаётся обычный фон
            image = None
    if t.ornament == "none" or not t.strength:
        return im
    seed = int(hashlib.md5(str(key).encode()).hexdigest(), 16)
    if t.ornament == "flora":
        o = _ornament()
        x, y = seed % (o.width - W + 1), (seed >> 16) % max(1, o.height - h + 1)
        o = o.crop((x, y, x + W, y + h))
    else:
        o = _pattern(t.ornament, h)
    if seed >> 40 & 1:
        o = ImageOps.mirror(o)
    if seed >> 41 & 1:
        o = ImageOps.flip(o)
    top = 215 if t.ornament == "flora" else 190
    shade = Image.new("L", (48, 24), int(top * t.strength))
    ImageDraw.Draw(shade).ellipse((3, 2, 44, 21), fill=int(52 * t.strength))
    shade = shade.filter(ImageFilter.GaussianBlur(4)).resize((W, h), Image.BICUBIC)
    return Image.composite(Image.new("RGB", (W, h), t.ink), im, ImageChops.multiply(o, shade))


def star(d, x, y, r, fill):
    k = r * 0.28
    d.polygon([(x, y - r), (x + k, y - k), (x + r, y), (x + k, y + k), (x, y + r), (x - k, y + k), (x - r, y), (x - k, y - k)], fill=fill)


class Board:
    """Холст панели: шапка, рамка и детали. Все координаты — в точках картинки 1200×h."""

    def __init__(self, look, title, icon_name=None, sub="", key="", h=600, hint="", updated=None):
        self.t, self.h, self.look = Theme(look), h, look
        title, sub = self.t.title or title, self.t.sub or sub  # своё название панели
        self.im = _ground(self.t, h, key or title, look.get("image"))
        self.d = ImageDraw.Draw(self.im)
        t, d, m = self.t, self.d, 14
        line = mix(t.text, t.base, 0.75)
        if t.frame in ("stars", "thin"):
            d.rectangle((m, m, W - m - 1, h - m - 1), outline=line, width=2)
        if t.frame == "stars":
            d.rectangle((m + 6, m + 6, W - m - 7, h - m - 7), outline=t.line, width=1)
        for x, y in ((m, m), (W - m - 1, m), (m, h - m - 1), (W - m - 1, h - m - 1)):
            if t.frame == "stars":
                star(d, x, y, 15, t.text)
                star(d, x, y, 9, t.accent)
            elif t.frame == "corners":
                dx, dy = 1 if x < W / 2 else -1, 1 if y < h / 2 else -1
                d.line((x, y + dy * 54, x, y, x + dx * 54, y), fill=t.gold, width=5)
        x, right = PAD, W - PAD - self._crest_at_corner()
        ic = icon(icon_name, 84, t) if icon_name and t.icons else None
        if ic is not None:
            self.im.paste(ic, (x, 42), ic)
            x += 104
        f, s = fitted(plain(title, 60), t.head, (60, 54, 48, 42, 36) if t.head is not heavy else (50, 45, 40, 36, 32), right - x)
        d.text((x, 76 if sub else 86), s, font=f, fill=t.text, anchor="lm")
        if sub:
            d.text((x + 2, 118), fit(plain(sub, 120), medium(25), right - x), font=medium(25), fill=t.muted, anchor="lm")
        y = h - 40
        if hint:
            d.text((PAD, y), fit(plain(hint, 140), medium(21), 760), font=medium(21), fill=t.muted, anchor="lm")
        if updated:
            stamp = dt.datetime.fromtimestamp(int(updated), MSK).strftime("обновлено %d.%m в %H:%M")
            d.text((W - PAD, y), stamp, font=medium(21), fill=t.muted, anchor="rm")
        self.top, self.bottom = 156, h - 66  # между ними — содержимое панели

    def _crest_at_corner(self):
        """Герб справа сверху: у домашней — свой, у остальных — иконка сервера. → сколько места занял."""
        if self.t.crest == "none":
            return 0
        if self.t.home and self.t.crest == "own" and not self.look.get("emblem") and _crest() is not None:
            c = _crest().resize((132, 132), Image.LANCZOS)
            self.im.paste(c, (W - PAD - 126, 22), c)
            return 150
        pic = (self.look.get("emblem") if self.t.crest == "own" else None) or self.look.get("crest")
        if pic:
            self.avatar(W - PAD - 48, 84, 44, pic, "")
            return 120
        return 0

    # ---------- детали ----------
    def box(self, x0, y0, x1, y1, title=None, k=None, line=None):
        """Полупрозрачная плашка; title — заголовок внутри. → y, с которого писать содержимое."""
        r, k = self.t.radius, self.t.alpha if k is None else k
        w, h, m = int(x1 - x0), int(y1 - y0), _round(int(x1 - x0), int(y1 - y0), r)
        part = self.im.crop((x0, y0, x0 + w, y0 + h))
        self.im.paste(Image.blend(part, Image.new("RGB", (w, h), self.t.box), k), (x0, y0), m)
        self.d.rounded_rectangle((x0, y0, x0 + w - 1, y0 + h - 1), r, outline=line or self.t.line, width=2)
        if title:
            self.d.text((x0 + 24, y0 + 32), fit(title.upper(), bold(21), w - 48), font=bold(21), fill=self.t.gold, anchor="lm")
        return y0 + (58 if title else 18)

    def tile(self, x0, y0, x1, y1, label, value, color=None, sub=None, icon_name=None):
        """Плитка: подпись, крупное значение, пояснение."""
        self.box(x0, y0, x1, y1)
        left, w, c = x0 + 24, x1 - x0 - 48, (y0 + y1) / 2
        ic = icon(icon_name, 60, self.t) if icon_name else None
        if ic is not None:
            self.im.paste(ic, (int(left - 4), int(c - 30)), ic)
            left, w = left + 72, w - 72
        lf = bold(21)
        self.d.text((left, y0 + 30), fit(label.upper(), lf, w), font=lf, fill=self.t.muted, anchor="lm")
        f, s = fitted(value, heavy, (54, 48, 42, 36, 30, 26), w)
        self.d.text((left, c + (6 if sub else 14)), s, font=f, fill=self.t.tone(color) or self.t.text, anchor="lm")
        if sub:
            self.d.text((left, y1 - 26), fit(plain(sub, 60), medium(21), w), font=medium(21), fill=self.t.muted, anchor="lm")

    def tiles(self, y0, y1, items, x0=PAD, x1=W - PAD, gap=16):
        """Ряд одинаковых плиток: items — [(подпись, значение, цвет, пояснение, значок)], хвост можно не писать."""
        w = (x1 - x0 - gap * (len(items) - 1)) / len(items)
        for i, it in enumerate(items):
            label, value, color, sub, ic = (tuple(it) + (None,) * 5)[:5]
            self.tile(int(x0 + i * (w + gap)), y0, int(x0 + i * (w + gap) + w), y1, label, value, color, sub, ic)

    def rows(self, x0, y0, x1, y1, title, rows, empty="Пока пусто", step=42, more=None):
        """Список: rows — [(слева, справа, цвет правого)]. Не влезло — «и ещё N»."""
        y, d = self.box(x0, y0, x1, y1, title) + 16, self.d
        room = max(1, int((y1 - 10 - y + step / 2) // step))
        rows, extra = list(rows), more or 0
        if len(rows) > room or extra:
            extra += len(rows) - min(len(rows), room - 1)
            rows = rows[:room - 1]
        if not rows and not extra:
            d.text((x0 + 24, y), empty, font=medium(24), fill=self.t.muted, anchor="lm")
        for left, right, color in ((tuple(r) + (None, None))[:3] for r in rows):
            rw = 0
            if right:
                f = bold(22)
                right = fit(right, f, (x1 - x0) * 0.5)
                rw = f.getlength(right) + 20
                d.text((x1 - 24, y), right, font=f, fill=self.t.tone(color) or self.t.muted, anchor="rm")
            d.text((x0 + 24, y), fit(left, medium(24), x1 - x0 - 48 - rw), font=medium(24), fill=self.t.text, anchor="lm")
            y += step
        if extra:
            d.text((x0 + 24, y), f"и ещё {extra}", font=medium(22), fill=self.t.muted, anchor="lm")

    def bars(self, x0, y0, x1, y1, title, items, empty="Пока пусто", unit=""):
        """Полоски: items — [(подпись, число, цвет)]."""
        y, d, t = self.box(x0, y0, x1, y1, title) + 6, self.d, self.t
        if not items:
            return d.text((x0 + 24, y + 12), empty, font=medium(24), fill=t.muted, anchor="lm")
        step = min(56, (y1 - 12 - y) / len(items))
        top = max([v for _, v, *_ in items] + [1])
        lw = min((x1 - x0) * 0.44, max(medium(23).getlength(str(i[0])) for i in items) + 16)
        for it in items:
            label, v, color = (tuple(it) + (None,))[:3]
            cy, bx0, bx1 = y + step / 2, x0 + 24 + lw, x1 - 92
            d.text((x0 + 24, cy), fit(label, medium(23), lw - 12), font=medium(23), fill=t.text, anchor="lm")
            d.rounded_rectangle((bx0, cy - 9, bx1, cy + 9), 9, fill=mix(t.line, t.box, 0.5))
            if v:
                d.rounded_rectangle((bx0, cy - 9, bx0 + max(18, (bx1 - bx0) * v / top), cy + 9), 9, fill=t.tone(color) or t.accent)
            d.text((x1 - 24, cy), f"{v}{unit}", font=bold(24), fill=t.text, anchor="rm")
            y += step

    def ring(self, cx, cy, r, part, total, label="", color=None):
        """Кольцо «сколько из скольких»."""
        k, n, w = 3, int(r * 2 + 8), int(r * 0.2)
        im = Image.new("RGBA", (n * k, n * k), (0, 0, 0, 0))
        d, b = ImageDraw.Draw(im), (4 * k, 4 * k, (n - 4) * k, (n - 4) * k)
        d.arc(b, 0, 360, fill=mix(self.t.line, self.t.box, 0.7) + (255,), width=w * k)
        share = min(1.0, part / total) if total else 0
        if share:
            d.arc(b, -90, -90 + 360 * share, fill=(color or self.t.accent) + (255,), width=w * k)
        im = im.resize((n, n), Image.LANCZOS)
        self.im.paste(im, (int(cx - n / 2), int(cy - n / 2)), im)
        f, s = fitted(f"{part}", heavy, (int(r * 0.72), int(r * 0.56), int(r * 0.44)), r * 1.3)
        self.d.text((cx, cy - r * 0.12), s, font=f, fill=self.t.text, anchor="mm")
        self.d.text((cx, cy + r * 0.34), f"из {total}", font=medium(max(21, int(r * 0.24))), fill=self.t.muted, anchor="mm")
        if label:
            self.d.text((cx, cy + r + 30), label, font=medium(23), fill=self.t.muted, anchor="mm")

    def progress(self, x0, y, x1, share, color=None, marks=(), thick=26):
        """Длинная полоса; marks — [(доля, подпись, достигнуто)]."""
        t, d, r = self.t, self.d, thick // 2
        d.rounded_rectangle((x0, y - r, x1, y + r), r, fill=mix(t.box, t.base, 0.8), outline=t.line, width=2)
        if share > 0:
            d.rounded_rectangle((x0 + 3, y - r + 3, x0 + 3 + max(thick - 6, (x1 - x0 - 6) * min(1, share)), y + r - 3), r - 3, fill=color or t.accent)
        for pos, label, done in marks:
            x = x0 + (x1 - x0) * pos
            star(d, x, y, thick * 0.92, t.text)
            star(d, x, y, thick * 0.58, GREEN if done else mix(t.box, t.accent, 0.5))
            d.text((min(max(x, x0 + 20), x1 - 20), y + thick + 12), label, font=bold(22), fill=t.text if done else t.muted, anchor="mm")

    def avatar(self, cx, cy, r, data, name="", ring=None):
        """Круглая аватарка из байтов; нет картинки — первая буква имени."""
        k, s = 2, int(r * 2)
        face = None
        if data:
            try:
                with Image.open(io.BytesIO(data)) as im:
                    face = ImageOps.fit(im.convert("RGB"), (s * k, s * k), Image.LANCZOS)
            except Exception:  # noqa: BLE001 — битая картинка из сети не должна ронять панель
                face = None
        if face is None:
            pale = design.light(self.t.back) > 0.35  # на светлой теме смесь с главным цветом выцветает в розовый или голубой
            face = Image.new("RGB", (s * k, s * k), mix(self.t.text, self.t.box, 0.12) if pale else mix(self.t.accent, self.t.box, 0.45))
            ch = (plain(name, 3).strip() or "?")[0].upper()
            ImageDraw.Draw(face).text((s, s), ch, font=heavy(int(r * 1.1 * k)), fill=self.t.text, anchor="mm")
        m = Image.new("L", face.size, 0)
        ImageDraw.Draw(m).ellipse((0, 0, s * k - 1, s * k - 1), fill=255)
        self.d.ellipse((cx - r - 4, cy - r - 4, cx + r + 4, cy + r + 4), fill=ring or self.t.gold)
        self.im.paste(face.resize((s, s), Image.LANCZOS), (int(cx - r), int(cy - r)), m.resize((s, s), Image.LANCZOS))

    def people(self, x0, y0, x1, y1, title, people, empty="Никого", more=0, r=48):
        """Люди в ряд: people — [(имя, аватар, подпись)]. Размер аватарок — по высоте плашки."""
        y = self.box(x0, y0, x1, y1, title)
        r = max(22, min(r, int((y1 - y - (76 if any(len(p) > 2 and p[2] for p in people) else 50)) / 2)))
        if not people:
            return self.d.text((x0 + 24, y + 16), empty, font=medium(24), fill=self.t.muted, anchor="lm")
        step = max(r * 2 + 36, 128)
        n = int((x1 - x0 - 30) // step)
        people, more = list(people), more
        if len(people) > n or more:
            more += len(people) - min(len(people), n - 1)
            people = people[:n - 1]
        x, cy = x0 + 15 + step / 2, y + r + 4
        for name, data, sub in ((tuple(p) + (None, None))[:3] for p in people):
            self.avatar(x, cy, r, data, name)
            self.d.text((x, cy + r + 22), fit(plain(name, 40), medium(21), step - 10), font=medium(21), fill=self.t.text, anchor="mm")
            if sub:
                self.d.text((x, cy + r + 47), fit(plain(sub, 40), bold(21), step - 8), font=bold(21), fill=self.t.gold, anchor="mm")
            x += step
        if more:
            self.d.ellipse((x - r, cy - r, x + r, cy + r), fill=mix(self.t.accent, self.t.box, 0.35), outline=self.t.line, width=2)
            self.d.text((x, cy), f"+{more}", font=heavy(28), fill=self.t.text, anchor="mm")

    def chips(self, x, y, items, x1=W - PAD, size=23):
        """Плашки-метки в строку с переносом: items — [(текст, цвет)]. → y под ними."""
        f, x0, h = bold(size), x, size + 25
        for text, color in items:
            text = plain(text, 60)
            w = f.getlength(text) + 58
            if x + w > x1 and x > x0:
                x, y = x0, y + h + 12
            c = color or self.t.gold
            self.d.rounded_rectangle((x, y, x + w, y + h), h // 2, fill=mix(c, self.t.box, 0.2), outline=c, width=2)
            self.d.ellipse((x + 17, y + h / 2 - 6, x + 29, y + h / 2 + 6), fill=c)
            self.d.text((x + 40, y + h / 2), text, font=f, fill=self.t.text, anchor="lm")
            x += w + 12
        return y + h

    def chart(self, x0, y0, x1, y1, title, points, color=None, empty="Мало данных для графика"):
        """График: points — [(подпись, число)]."""
        y, d, t, color = self.box(x0, y0, x1, y1, title), self.d, self.t, color or self.t.accent
        vals = [v for _, v in points]
        if len(vals) < 2 or not any(vals):
            return d.text((x0 + 24, y + 16), empty, font=medium(24), fill=t.muted, anchor="lm")
        px0, px1, py0, py1, top = x0 + 26, x1 - 26, y + 14, y1 - 50, max(vals)
        xy = [(px0 + (px1 - px0) * i / (len(vals) - 1), py1 - (py1 - py0) * v / top) for i, v in enumerate(vals)]
        d.polygon([(px0, py1)] + xy + [(px1, py1)], fill=mix(color, t.box, 0.32))
        d.line(xy, fill=color, width=5, joint="curve")
        d.line((px0, py1, px1, py1), fill=t.line, width=2)
        ex, ey = xy[-1]
        d.ellipse((ex - 8, ey - 8, ex + 8, ey + 8), fill=t.text, outline=color, width=4)
        d.text((px0, y1 - 26), points[0][0], font=medium(21), fill=t.muted, anchor="lm")
        d.text((px1, y1 - 26), points[-1][0], font=medium(21), fill=t.muted, anchor="rm")
        d.text((x1 - 24, y0 + 32), f"макс. {short(top)}", font=medium(21), fill=t.muted, anchor="rm")

    def jpg(self):
        out = io.BytesIO()
        self.im.save(out, "JPEG", quality=91, subsampling=0)
        return out.getvalue()


def plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def usual(spans):
    """Обычное время ответа словами («за 3 часа») — середина списка секунд. Ответов меньше трёх — None: судить рано."""
    spans = [s for s in spans if s >= 0]
    if len(spans) < 3:
        return None
    s = statistics.median(spans)
    if s < 45 * 60:
        return f"за {max(1, round(s / 300)) * 5} минут"
    if s < 36 * 3600:
        n = max(1, round(s / 3600))
        return f"за {n} {plural(n, 'час', 'часа', 'часов')}"
    n = round(s / 86400)
    return f"за {n} {plural(n, 'день', 'дня', 'дней')}"


# ---------- панели ----------
def _two_lines(text, sizes, width):
    """Имя в одну строку или в две (по словам), кегль — первый, при котором влезло целиком. → (шрифт, строки)."""
    for size in sizes:
        f, words, first = medium(size), text.split(" "), ""
        while words and (not first or f.getlength(f"{first} {words[0]}") <= width):
            first = f"{first} {words.pop(0)}".strip()
        lines = [first] + ([" ".join(words)] if words else [])
        if all(f.getlength(x) <= width for x in lines):
            break
    return f, [fit(x, f, width) for x in lines]


def _more_room(people):
    """На сколько выше сделать картинку: больше четырёх человек — это уже два ряда."""
    return 60 if len(people) > 4 else 0


def _faces(b, x0, y0, x1, y1, title, people, empty):
    """Люди: аватар, рядом имя целиком и подпись. До четырёх — крупно в один ряд, больше — в два ряда, лишние — «+N»."""
    top, low, n = b.box(x0, y0, x1, y1, title), y1 - 16, len(people)
    if not n:
        return b.d.text(((x0 + x1) / 2, (top + low) / 2), empty, font=medium(30), fill=b.t.muted, anchor="mm")
    cols, lines = (n, 1) if n <= 4 else (3, 2) if n <= 6 else (4, 2)
    w, h = (x1 - x0 - 32) / cols, (low - top) / lines
    r = int(min(h / 2 - 6, 50 if cols < 4 else 38 if lines == 1 else 34))
    size, room_ = 30 if cols < 3 else 25 if lines == 1 else 23, w - r * 2 - 42
    shown = people if n <= cols * lines else people[:cols * lines - 1]
    for i, (name, data, sub) in enumerate((tuple(p) + (None, None))[:3] for p in shown):
        name = plain(name, 40) or "без имени"
        f, parts = _two_lines(name, (size, 23, 21), room_)
        texts = [(s, f, b.t.text) for s in parts]
        if sub:
            texts.append((sub, bold(21), b.t.gold))
        # мало людей — ставим посередине своей доли, рядами — ровно по левому краю
        wide = r * 2 + 16 + max(f.getlength(s) for s, f, _ in texts)
        x = x0 + 16 + i % cols * w + ((w - wide) / 2 if cols < 3 else 14)
        cy = top + (i // cols + 0.5) * h
        b.avatar(x + r, cy, r, data, name)
        step = min(size + 6, (h - 4) / len(texts))
        for j, (s, f, color) in enumerate(texts):
            b.d.text((x + r * 2 + 16, cy + (j - (len(texts) - 1) / 2) * step), s, font=f, fill=color, anchor="lm")
    if len(shown) < n:
        x, cy = x0 + 16 + (cols - 1) * w + 14, top + (lines - 0.5) * h
        b.d.ellipse((x, cy - r, x + r * 2, cy + r), fill=mix(b.t.accent, b.t.box, 0.35), outline=b.t.line, width=2)
        b.d.text((x + r, cy), f"+{n - len(shown)}", font=heavy(23), fill=b.t.text, anchor="mm")
        b.d.text((x + r * 2 + 16, cy), "и другие", font=medium(size), fill=b.t.muted, anchor="lm")


def room(look, d):
    """Личная комната. d: name, owner, people [(имя, аватар, подпись)], limit, locked, hidden, private, bitrate, updated."""
    private, owner, name = d.get("private"), plain(d["owner"], 40), plain(d["name"], 60)
    if name in ("", owner, f"Стрим · {owner}"):  # имя по умолчанию — это имя хозяина, оно и так под заголовком
        name = "Закрытый стрим" if private else "Личная комната"
    b = Board(look, name, "live" if private else "room", f"Хозяин: {owner}", "room", 540 + _more_room(d["people"]),
              "Сами сюда не зайдут — пусти, кого хочешь, кнопкой" if private else "Все выйдут — комната удалится сама", d.get("updated"))
    n, limit = len(d["people"]), int(d.get("limit") or 0)
    b.tiles(b.top, b.top + 112, [
        ("Вход", "Закрыт" if d.get("locked") else "Открыт", RED if d.get("locked") else GREEN),
        ("Мест", f"{n} из {limit}" if limit else "без лимита", AMBER if limit and n >= limit else None),
        ("Комнату видят", "только свои" if d.get("hidden") else "все", AMBER if d.get("hidden") else None),
        ("Звук", f"{d.get('bitrate') or 64} кбит/с")])
    _faces(b, PAD, b.top + 128, W - PAD, b.bottom, f"Сейчас в комнате: {n}", d["people"], "Пока никого")
    return b.jpg()


def clock(sec):
    """Секунды → «3:05», «1:02:10»."""
    sec = max(0, int(sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def _disc(t, s):
    """Обложки нет — виниловая пластинка в цветах темы."""
    k, n = 2, s * 2
    im = Image.composite(Image.new("RGB", (n, n), mix(t.accent, t.box, 0.75)), Image.new("RGB", (n, n), mix(t.accent, t.box, 0.25)),
                         Image.linear_gradient("L").resize((n, n)))
    d, c, dark = ImageDraw.Draw(im), n / 2, mix(t.box, (0, 0, 0), 0.35)
    for share, fill in ((0.84, dark), (0.72, mix(dark, t.text, 0.93)), (0.70, dark), (0.58, mix(dark, t.text, 0.93)), (0.56, dark), (0.36, t.accent), (0.09, dark)):
        r = c * share
        d.ellipse((c - r, c - r, c + r, c + r), fill=fill)
    for a in (-60, 120):  # блик
        d.arc((c * 0.24, c * 0.24, n - c * 0.24, n - c * 0.24), a, a + 34, fill=mix(t.text, dark, 0.35), width=5 * k)
    return im.resize((s, s), Image.LANCZOS)


def _cover(b, x, y, s, data, paused=False):
    """Обложка трека квадратом со скруглением; на паузе — приглушена, поверх две полоски."""
    face = None
    if data:
        try:
            with Image.open(io.BytesIO(data)) as im:
                face = ImageOps.fit(im.convert("RGB"), (s, s), Image.LANCZOS)
        except Exception:  # noqa: BLE001 — битая картинка из сети не должна ронять панель
            face = None
    face = face or _disc(b.t, s)
    if paused:
        face = Image.blend(face, Image.new("RGB", (s, s), (0, 0, 0)), 0.5)
        d, c, w, h = ImageDraw.Draw(face), s / 2, s * 0.09, s * 0.19
        for left in (c - w * 1.7, c + w * 0.7):
            d.rounded_rectangle((left, c - h, left + w, c + h), w * 0.3, fill=(255, 255, 255))
    r = min(b.t.radius, 26)
    b.im.paste(face, (x, y), _round(s, s, r))
    b.d.rounded_rectangle((x, y, x + s - 1, y + s - 1), r, outline=b.t.line, width=2)


def music(look, d):
    """Музыка. d: state play · pause · idle, title, artist, cover (байты), who, where, ears (сколько слушают), radio, duration, started (когда по
    часам начался трек) или pos (на паузе — сколько прозвучало), volume, loop, auto, mic, next [(название, длительность)], total, updated."""
    idle, paused, ears = d.get("state") not in ("play", "pause"), d.get("state") == "pause", int(d.get("ears") or 0)
    sub = f"{plain(d['where'], 50)} · {plural(ears, 'слушает', 'слушают', 'слушают')} {ears}" if d.get("where") else "Песни, радио и очередь для всей семьи"
    b = Board(look, "Музыка", "music", sub, "music", 440 if idle else 760,
              f"В войсе можно сказать: «{plain(d.get('call') or 'Швейцар', 24)}, включи…»" if d.get("mic") else "Кнопки под картинкой", d.get("updated"))
    t, top = b.t, b.top
    if idle:
        b.box(PAD, top, W - PAD, b.bottom)
        s = b.bottom - top - 44
        _cover(b, PAD + 22, top + 22, s, None)
        x, y = PAD + 22 + s + 34, (top + b.bottom) / 2
        b.d.text((x, y - 46), "Тишина", font=heavy(56), fill=t.text, anchor="lm")
        b.d.text((x, y + 12), "Нажми «Включить песню» или выбери радио", font=medium(28), fill=t.text, anchor="lm")
        b.d.text((x, y + 54), f"Громкость {int(d.get('volume') or 0)}% · автоплей {'включён' if d.get('auto') else 'выключен'}", font=medium(24), fill=t.muted, anchor="lm")
        return b.jpg()
    b.box(PAD, top, W - PAD, top + 290)
    _cover(b, PAD + 22, top + 22, 246, d.get("cover"), paused)
    x0, x1 = PAD + 300, W - PAD - 28
    who = fit(f"включил {plain(d['who'], 40)}" if d.get("who") else "подобрал автоплей", medium(22), 380)
    b.d.text((x1, top + 38), who, font=medium(22), fill=t.muted, anchor="rm")
    b.d.text((x0, top + 38), "НА ПАУЗЕ" if paused else "РАДИО" if d.get("radio") else "СЕЙЧАС ИГРАЕТ", font=bold(22), fill=t.tone(AMBER) if paused else t.gold, anchor="lm")
    f, lines = _two_lines(plain(d.get("title"), 160) or "Без названия", (44, 38, 33, 29), x1 - x0)
    f = font("Montserrat-Bold.ttf", f.size)
    y = top + (92 if len(lines) > 1 else 104)
    for line in lines:
        b.d.text((x0, y), fit(line, f, x1 - x0), font=f, fill=t.text, anchor="lm")
        y += f.size + 6
    if d.get("artist"):
        b.d.text((x0, y + 4), fit(plain(d["artist"], 80), medium(27), x1 - x0), font=medium(27), fill=t.muted, anchor="lm")
    total = int(d.get("duration") or 0)
    if d.get("radio") or not total:
        b.d.text((x0, top + 246), "Прямой эфир" if d.get("radio") else "Длительность неизвестна", font=medium(24), fill=t.muted, anchor="lm")
    else:
        pos = d.get("pos")
        if pos is None:
            pos = (d.get("updated") or 0) - (d.get("started") or d.get("updated") or 0)
        pos = max(0, min(total, int(pos)))
        b.progress(x0, top + 218, x1, pos / total, t.tone(AMBER) if paused else None, thick=20)
        b.d.text((x0, top + 254), clock(pos), font=bold(24), fill=t.text, anchor="lm")
        b.d.text((x1, top + 254), clock(total), font=bold(24), fill=t.muted, anchor="rm")
    y, mid, n = top + 306, 740, int(d.get("total") or 0)
    b.rows(PAD, y, mid, b.bottom, f"Дальше · {n}" if n else "Дальше", [(f"{i}. {plain(name, 90)}", clock(sec) if sec else None)
                                                                      for i, (name, sec) in enumerate((d.get("next") or [])[:4], 1)],
           "Очередь пуста — подберу похожее" if d.get("auto") and not d.get("radio") else "Очередь пуста", step=40)
    b.rows(mid + 16, y, W - PAD, b.bottom, "Сейчас", [
        ("Громкость", f"{int(d.get('volume') or 0)}%", t.text), ("Повтор", d.get("loop") or "выкл", GREEN if d.get("loop") not in (None, "выкл") else None),
        ("Автоплей", "вкл" if d.get("auto") else "выкл", GREEN if d.get("auto") else None),
        ("Команды голосом", "слушаю" if d.get("mic") else "выкл", GREEN if d.get("mic") else None)], step=40)
    return b.jpg()


def notify(look, d):
    """Уведомления. d: items [(название, сколько подписано, значок)], total, updated."""
    b = Board(look, "Уведомления", "bell", "Выбери, о чём тебя звать: кнопки под картинкой", "selfroles", 560,
              "Нажал кнопку — подписался, нажал ещё раз — отписался", d.get("updated"))
    items, total = d["items"], max(1, int(d.get("total") or 1))
    gap = 16 if len(items) < 6 else 10  # шесть карточек: иначе «Мероприятия» не помещаются
    w = (W - 2 * PAD - gap * (len(items) - 1)) / max(1, len(items))
    for i, (name, n, ic) in enumerate(items):
        x0, x1 = int(PAD + i * (w + gap)), int(PAD + i * (w + gap) + w)
        b.box(x0, b.top, x1, b.bottom)
        c, im = (x0 + x1) / 2, icon(ic, 92, b.t)
        if im is not None:
            b.im.paste(im, (int(c - 46), b.top + 22), im)
        font, text = fitted(name, bold, (26, 24, 21), w - gap)
        b.d.text((c, b.top + 146), text, font=font, fill=b.t.text, anchor="mm")
        b.d.text((c, b.top + 212), str(n), font=heavy(66), fill=b.t.gold, anchor="mm")
        b.d.text((c, b.top + 264), plural(n, "подписан", "подписаны", "подписано") if n else "пока никто", font=medium(21), fill=b.t.muted, anchor="mm")
        b.progress(x0 + 24, b.top + 304, x1 - 24, n / total, thick=16)
    return b.jpg()


def boosts(look, d):
    """Бусты. d: count, level, goal (число, что откроем) | None, goals [(число, коротко)], people, updated."""
    count, goals = int(d["count"]), d["goals"]
    share, prev = 1.0, 0  # цели — через равные промежутки, иначе «2» и «3» слипаются
    for i, (n, _) in enumerate(goals):
        if count < n:
            share = (i + (count - prev) / (n - prev)) / len(goals)
            break
        prev = n
    need = d["goal"][0] - count if d.get("goal") else 0
    left = f"До цели «{d['goal'][1]}» ещё {need} {plural(need, 'буст', 'буста', 'бустов')}" if need else "Максимальный уровень. Спасибо каждому!"
    b = Board(look, "Бусты сервера", "premium", left, "boosts", 690 + _more_room(d["people"]), "Спасибо каждому, кто поддерживает семью",
              d.get("updated"))
    b.tiles(b.top, b.top + 132, [("Бустов", str(count), b.t.gold, None, "premium"), ("Уровень", f"{d['level']} из 3", None, None, "star"),
                                 ("Бустеров", str(len(d["people"])), None, None, "crown")])
    b.box(PAD, b.top + 148, W - PAD, b.top + 268)
    b.progress(PAD + 34, b.top + 192, W - PAD - 90, share, (244, 127, 255),
               [((i + 1) / len(goals), f"{n} · {what}", count >= n) for i, (n, what) in enumerate(goals)], 28)
    _faces(b, PAD, b.top + 284, W - PAD, b.bottom, "Зал почёта", [(p[0], p[1]) for p in d["people"]], "Пока пусто — стань первым!")
    return b.jpg()


def black(look, d):
    """Чёрный список. d: total, forever, temp, month, rows [(кто, причина, срок)], updated."""
    high = 428 + 42 * min(6, max(2, len(d["rows"])))  # короткий список — картинка ниже
    b = Board(look, "Чёрный список", "lock", "Кого мы не принимаем. Бот проверяет каждую заявку", "blacklist", high,
              "Проверить человека может любой из семьи", d.get("updated"))
    b.tiles(b.top, b.top + 124, [("Всего", str(d["total"]), b.t.gold), ("Навсегда", str(d["forever"]), RED if d["forever"] else None),
                                 ("На срок", str(d["temp"]), AMBER if d["temp"] else None), ("За 30 дней", f"+{d['month']}" if d["month"] else "0")])
    b.rows(PAD, b.top + 140, W - PAD, b.bottom, "Последние записи",
           [(f"{plain(w, 46)} — {plain(r, 60)}", u, RED if u == "навсегда" else AMBER) for w, r, u in d["rows"]],
           "Список пуст. Пусть так и останется", more=max(0, d["total"] - len(d["rows"])))
    return b.jpg()


PERSON_MAX, WHO_MAX = 10, 14  # база данных: сколько ответов и строк помещается на картинку, остальное — текстом под ней


def quest(look, d):
    """База данных. d: done, total, vacation, left [имена], fresh [(имя, когда)], updated."""
    b = Board(look, "База данных", "books", "Игровые данные семьи: счёт, телефон, персонажи", "quest", 640,
              "Чужие данные видишь только ты: ответ бота скрыт от остальных", d.get("updated"))
    done, total, cx, x, mid = d["done"], d["total"], PAD + 170, PAD + 356, b.top + 194
    b.box(PAD, b.top, PAD + 340, b.bottom)
    b.ring(cx, b.top + 158, 118, done, total, "заполнили", GREEN if total and done >= total else None)
    if d.get("vacation"):
        label = f"в отпуске: {d['vacation']}"
        b.chips(cx - bold(23).getlength(label) / 2 - 29, b.bottom - 72, [(label, BLUE)])
    if d["left"]:
        y = b.box(x, b.top, W - PAD, mid, f"Ещё не заполнили: {len(d['left'])}")
        _crowd(b, x + 24, y + 14, W - PAD - 24, mid - 14, d["left"])
    else:
        color = GREEN if total else b.t.muted
        b.box(x, b.top, W - PAD, mid, line=color if total else None)
        b.d.text(((x + W - PAD) / 2, (b.top + mid) / 2), "Заполнили все до одного!" if total else "Пока некому заполнять", font=ruslan(44), fill=color,
                 anchor="mm")
    b.rows(x, mid + 16, W - PAD, b.bottom, "Последние изменения", [(plain(n, 40), t) for n, t in (d.get("fresh") or [])[:3]],
           "Пока никто ничего не менял")
    return b.jpg()


def _names(b, x0, y, x1, y1, names, size=25, step=38):
    """Имена через запятую в несколько строк; не влезли — «и ещё N»."""
    f, line, lines, i = medium(size), "", [], 0
    room = max(1, int((y1 - y) // step) + 1)
    names = [plain(n, 28) for n in names]
    while i < len(names):
        add = names[i] + ("," if i < len(names) - 1 else "")
        if f.getlength((line + " " + add).strip()) > x1 - x0:
            lines.append(line)
            line = ""
            if len(lines) == room:
                break
            line = add
        else:
            line = (line + " " + add).strip()
        i += 1
    if line and len(lines) < room:
        lines.append(line)
    if i < len(names):
        tail = f" и ещё {len(names) - i}"
        lines[-1] = fit(lines[-1].rstrip(","), f, x1 - x0 - f.getlength(tail)) + tail
    for s in lines:
        b.d.text((x0, y), s, font=f, fill=b.t.text, anchor="lm")
        y += step


def _crowd(b, x0, y, x1, y1, names, size=25, step=38):
    """Как _names, но последнее имя не режет: влезают только целые имена, остальные — «и ещё N»."""
    f, room, names = medium(size), max(1, int((y1 - y) // step) + 1), [plain(n, 28) for n in names]

    def lay(k):
        tail, lines = f" и ещё {len(names) - k}" if k < len(names) else "", [""]
        for i, name in enumerate(names[:k]):
            word = name + ("," if i < k - 1 else tail)
            if lines[-1] and f.getlength(f"{lines[-1]} {word}") > x1 - x0:
                lines.append(word)
            else:
                lines[-1] = f"{lines[-1]} {word}".strip()
        return lines
    low, high = 1, len(names)
    while low < high:  # сколько имён помещается вместе с хвостом
        k = (low + high + 1) // 2
        low, high = (k, high) if len(lay(k)) <= room else (low, k - 1)
    for i, line in enumerate(lay(low)):
        b.d.text((x0, y + i * step), line, font=f, fill=b.t.text, anchor="lm")


def person(look, d):
    """Данные одного человека. d: name, rank, avatar, note, updated, fields [(вопрос, ответ или None, вид, что писать вместо пустого,
    замок)] — хвост можно не писать. Длинный ответ занимает всю ширину и две строки."""
    gap, x0, rows, half = 14, PAD + 236, [], False
    w = (W - PAD - x0 - gap) // 2
    for f in d["fields"][:PERSON_MAX]:
        cell = (tuple(f) + (None,) * 4)[:5]
        long = bool(cell[1]) and bold(25).getlength(plain(cell[1], 200)) > w - 44
        if half and not long:
            rows[-1].append(cell)
        else:
            rows.append([cell])
        half = not long and len(rows[-1]) == 1
    two = [len(r) == 1 and bool(r[0][1]) and bold(25).getlength(plain(r[0][1], 200)) > W - PAD - x0 - 44 for r in rows]  # в две строки
    tall = [136 if t else 106 for t in two] if len(rows) > 1 else [188]
    b = Board(look, d["name"], "me", d.get("rank") or "", f"person{d['name']}", 222 + sum(tall) + gap * (len(tall) - 1),
              d.get("note") or "Это видишь только ты", d.get("updated"))
    b.box(PAD, b.top, PAD + 220, b.bottom)
    b.avatar(PAD + 110, (b.top + b.bottom) / 2, 78, d.get("avatar"), d["name"])
    for i, row in enumerate(rows):
        for j, (q, v, kind, empty, lock) in enumerate(row):
            x, y, h = x0 + j * (w + gap), b.top + sum(tall[:i]) + gap * i, tall[i]
            x1 = W - PAD if len(row) == 1 or j else x + w
            must = not v and not empty  # обязательное и пустое — янтарём, «по желанию» — спокойно
            b.box(x, y, x1, y + h, line=mix(AMBER, b.t.box, 0.7) if must else None)
            ic, room = icon("lock", 30, b.t) if lock else None, x1 - x - 44
            if ic is not None:
                b.im.paste(ic, (x1 - 46, y + 14), ic)
            b.d.text((x + 22, y + 30), fit(plain(q, 90), medium(21), room - (40 if lock else 0)), font=medium(21), fill=b.t.muted, anchor="lm")
            text = plain(v, 200) if v else empty or "не заполнено"
            color = AMBER if must or kind == "task" and v != "засчитано" else GREEN if kind == "task" else b.t.text if v else b.t.muted
            if two[i]:
                for k, s in enumerate(_halves(text, medium(24), room)):
                    b.d.text((x + 22, y + h - 62 + 32 * k), s, font=medium(24), fill=color, anchor="lm")
                continue
            f, s = fitted(text, heavy if kind == "number" and v else bold, (36, 32, 28, 25) if v else (28,), room)
            b.d.text((x + 22, y + h - 34), s, font=f, fill=color, anchor="lm")
    return b.jpg()


def _halves(text, f, width):
    """Разложить текст на две строки по словам; не влез — «…»."""
    words, first = text.split(), ""
    while words and f.getlength(f"{first} {words[0]}".strip()) <= width:
        first = f"{first} {words.pop(0)}".strip()
    return ([first] if first else []) + ([fit(" ".join(words), f, width)] if words else [])


def whole(text):
    """Ответ виден на картинке person целиком — повторять его текстом под ней незачем."""
    said = " ".join(str(text).split())
    return plain(said, 200) == said and " ".join(_halves(said, medium(24), W - 2 * PAD - 280)) == said


def who(look, d):
    """Кто заполнил. d: yes [имена], no [(имя, сколько осталось)], vacation [имена], updated. Строк не больше WHO_MAX, остальные — «и ещё N»."""
    left = [(plain(x, 40), f"осталось {k}", AMBER) for x, k in d["no"]] + [(plain(x, 40), "в отпуске", BLUE) for x in d["vacation"]]
    n, c = max(3, min(WHO_MAX, max(len(d["yes"]), len(left)))), W // 2
    sub = f"Готово: {len(d['yes'])} · осталось: {len(d['no'])}" + (f" · в отпуске: {len(d['vacation'])}" if d["vacation"] else "")
    b = Board(look, "Кто заполнил данные", "stats", sub, "who", 156 + 58 + 12 + n * 38 + 66, d.get("hint") or "", d.get("updated"))
    if len(d["yes"]) > n:  # всех строками не показать — подряд через запятую влезает втрое больше
        y = b.box(PAD, b.top, c - 8, b.bottom, f"Заполнили: {len(d['yes'])}")
        _crowd(b, PAD + 24, y + 16, c - 32, b.bottom - 14, d["yes"], 24)
    else:
        b.rows(PAD, b.top, c - 8, b.bottom, f"Заполнили: {len(d['yes'])}", [(plain(x, 40), "готово", GREEN) for x in d["yes"]], "Пока никто", step=38)
    b.rows(c + 8, b.top, W - PAD, b.bottom, f"Ещё не всё: {len(d['no'])}", left, "Все молодцы!", step=38)
    return b.jpg()


def summary(look, d):
    """Общая панель-сводка. d: title, icon, sub, key, hint, updated, h, tiles [(подпись, значение, цвет, пояснение, значок)],
    blocks [{kind: rows | bars | chart | people | names, title, items, empty, k (доля ширины), more, color, r}] — в ряд под плитками,
    wide — такой же блок во всю ширину под ними."""
    blocks, wide, tiles = d.get("blocks") or [], d.get("wide"), d.get("tiles") or []
    b = Board(look, d["title"], d.get("icon"), d.get("sub") or "", d.get("key") or d["title"], d.get("h") or 620, d.get("hint") or "", d.get("updated"))
    y = b.top
    if tiles:
        tall = 132 if any(len(t) > 3 and t[3] for t in tiles) else 112
        b.tiles(y, y + tall, tiles)
        y += tall + 16
    low = b.bottom - (d.get("wide_h") or 178) - 16 if wide and blocks else b.bottom
    if blocks:
        total, x = sum(q.get("k") or 1 for q in blocks), PAD
        room_ = W - 2 * PAD - 16 * (len(blocks) - 1)
        for i, q in enumerate(blocks):
            x1 = W - PAD if i == len(blocks) - 1 else int(x + room_ * (q.get("k") or 1) / total)
            _block(b, q, int(x), y, x1, low)
            x = x1 + 16
    if wide:
        _block(b, wide, PAD, low + 16 if blocks else y, W - PAD, b.bottom)
    return b.jpg()


def _block(b, q, x0, y0, x1, y1):
    kind, items = q.get("kind") or "rows", q.get("items") or []
    empty = {"empty": q["empty"]} if q.get("empty") else {}
    if kind == "bars":
        b.bars(x0, y0, x1, y1, q["title"], items, **empty)
    elif kind == "chart":
        b.chart(x0, y0, x1, y1, q["title"], items, q.get("color"), **empty)
    elif kind == "people":
        b.people(x0, y0, x1, y1, q["title"], items, more=q.get("more") or 0, r=q.get("r") or 48, **empty)
    elif kind == "names" and items:
        y = b.box(x0, y0, x1, y1, q["title"])
        _names(b, x0 + 24, y + 14, x1 - 24, y1 - 14, items)
    else:
        b.rows(x0, y0, x1, y1, q["title"], items, more=q.get("more") or 0, **empty)


def wrap_names(names, f, width, room=99):
    """Имена через запятую построчно, каждое целиком; не влезли в room строк — в конце «и ещё N»."""
    names = [fit(plain(n, 32), f, width - 10) for n in names]
    for k in range(min(len(names), room * 20), 0, -1):
        rest = [f"и ещё {len(names) - k}"] if k < len(names) else []
        lines = [""]
        for s in [n + "," for n in names[:k - 1]] + [names[k - 1]] + rest:
            if lines[-1] and f.getlength(f"{lines[-1]} {s}") > width:
                lines.append(s)
            else:
                lines[-1] = f"{lines[-1]} {s}".strip()
        if len(lines) <= room or k == 1:
            return lines[:room]
    return []


def under_face(name, r=55):
    """Имя под аватаркой (Board.people радиуса r): не влезает — первая часть, «Анна-Мария» → «Анна», а не «Анна-Мар…»."""
    return name if medium(21).getlength(name) <= r * 2 + 26 else (name.replace("-", " ").split() or [name])[0]


def jobs(look, d):
    """Кто где работает. d: places [(место, [имена])], left — имена тех, кто не отметился, total — сколько отметились, updated.
    Высота ряда — по числу людей в нём, вся картинка — до 760 точек (выше Discord её уменьшает), остальные — «и ещё N»."""
    places, left, gap, step, f, f2 = list(d["places"]), list(d.get("left") or []), 14, 29, medium(21), medium(25)
    if len(places) > 12:  # мест много — рисуем те, где кто-то есть
        places = [p for p in places if p[1]] or places[:12]
    total = d.get("total") or sum(len(names) for _, names in places)
    w = (W - 2 * PAD - 2 * gap) / 3
    rows = [places[i:i + 3] for i in range(0, len(places), 3)]
    need = [max(1, *(len(wrap_names(names, f, w - 44)) for _, names in r)) for r in rows]
    room = 760 - 156 - 66 - gap * max(0, len(rows) - 1) - 72 * len(rows)
    while sum(need) * step > room and max(need, default=1) > 1:
        need[need.index(max(need))] -= 1
    spare = room - sum(need) * step - gap - 72  # хватает ли места ещё и на имена тех, кто не отметился
    tail = wrap_names(left, f2, W - 2 * PAD - 48, spare // 38 + 1) if left and spare >= 0 else []
    high = [72 + n * step for n in need]
    b = Board(look, "Кто где работает", "jobs", "Нажми кнопку со своим местом, и все увидят, где ты", "jobs",
              156 + sum(high) + gap * max(0, len(rows) - 1) + (gap + 62 + len(tail) * 38 if tail else 0) + 66,
              " · ".join(([f"Отметились: {total}"] if total else ["Пока никто не отметился, будь первым"])
                         + ([f"ещё нет: {len(left)}"] if left and not tail else [])), d.get("updated"))
    y = b.top
    for r, h, n in zip(rows, high, need, strict=True):
        for i, (place, names) in enumerate(r):
            x, num = int(PAD + i * (w + gap)), str(len(names))
            b.box(x, y, int(x + w), y + h, line=b.t.gold if names else None)
            b.d.text((x + w - 24, y + 36), num, font=heavy(38), fill=b.t.gold if names else b.t.muted, anchor="rm")
            pf, title = fitted(plain(place, 40), bold, (24, 22, 21), w - 56 - heavy(38).getlength(num))
            b.d.text((x + 22, y + 34), title, font=pf, fill=b.t.text, anchor="lm")
            for k, line in enumerate(wrap_names(names, f, w - 44, n) or ["никого"]):
                b.d.text((x + 22, y + 71 + k * step), line, font=f, fill=b.t.text if names else b.t.muted, anchor="lm")
        y += h + gap
    if tail:
        b.box(PAD, y, W - PAD, b.bottom, f"Ещё не отметились: {len(left)}")
        for k, line in enumerate(tail):
            b.d.text((PAD + 24, y + 72 + k * 38), line, font=f2, fill=b.t.text, anchor="lm")
    return b.jpg()


def _pairs(b, x0, x1, y, step, rows):
    """Строки «слева — справа»: rows — [([подписи, от длинной к короткой], [значения так же], цвет)]. Берём самую полную пару, что влезает."""
    f, f2, room = medium(23), bold(22), x1 - x0 - 72
    for left, right, color in rows:
        pairs = [(a, v) for v in right for a in left]
        a, v = next((p for p in pairs if f.getlength(p[0]) + f2.getlength(p[1]) <= room), (left[-1], fit(right[-1], f2, room * 0.6)))
        b.d.text((x1 - 24, y), v, font=f2, fill=b.t.tone(color) or b.t.muted, anchor="rm")
        b.d.text((x0 + 24, y), fit(a, f, room - f2.getlength(v)), font=f, fill=b.t.text, anchor="lm")
        y += step


def company(look, d):
    """Контракты компании. d: cls, xp, need, next, left, today, week, share, contracts [(название, короткое, откроется примерно в «01:55» или None, в работе до или None)], top [(имя, число)],
    prices [(название, короткое, потолок, товар сейчас, цена сейчас, выгодно)], updated. До пяти контрактов — цены внизу во всю ширину;
    больше — справа под людьми: выше 760 точек Discord картинку уменьшает."""
    deals, costs, top = list(d["contracts"]), list(d.get("prices") or []), list(d.get("top") or [])[:5]
    wide = len(deals) < 6
    tiles, gap, head, foot = (110, 16, 74, 24) if wide else (110, 10, 64, 20)
    room = 760 - 156 - 66 - tiles - gap  # что осталось спискам
    if wide:
        n = max(len(deals), 5)
        step = min(42, (room - (gap + head + foot if costs else 0) - head - foot) // (n - 1 + max(0, len(costs) - 1)))
        first = head + foot + (n - 1) * step
        high = first + (gap + head + foot + (len(costs) - 1) * step if costs else 0)
    else:
        step = min(42, (room - head - foot) // (len(deals) - 1))
        low = head + foot + (len(costs) - 1) * 30 if costs else 0
        high = max(head + foot + (len(deals) - 1) * step, low + (gap if costs else 0) + head + foot + 56)
        first = high
    b = Board(look, "Контракты компании", "jobs", "Взяли контракт — нажми его кнопку, сдали — нажми ещё раз", "company", 156 + tiles + gap + high + 66,
              "За контракт 8 XP, перерыв 8 часов", d.get("updated"))
    t, y, xp, need = b.t, b.top, money(d["xp"]), d.get("need")
    x = PAD
    for w, label, value, color in (
            (292, f"Класс {d['cls']}", f"{xp} из {money(need)} XP" if need else f"{xp} XP", None),
            (272, f"До класса {d['next']}", f"{d['left']} {plural(d['left'], 'контракт', 'контракта', 'контрактов')}", AMBER) if need else
            (272, "За неделю", f"{d['week']} {plural(d['week'], 'контракт', 'контракта', 'контрактов')}", AMBER),
            (246, "Сегодня сдали", str(d["today"]), GREEN if d["today"] else None),
            (W - 2 * PAD - 292 - 272 - 246 - 3 * gap, "Участникам", f"{d['share']} % награды", GREEN)):
        b.tile(x, y, x + w, y + tiles, label, value, color)
        x += w + gap
    y += tiles + gap
    mid = PAD + (W - 2 * PAD - gap) // 2
    b.box(PAD, y, mid, y + first, "Контракты")
    _pairs(b, PAD, mid, y + head, step, [([name, small], [f"откроется ≈ {till}" if till else f"в работе до {busy}" if busy else "можно брать"],
                                          t.muted if till else BLUE if busy else GREEN) for name, small, till, busy in deals])
    x, title, none = mid + gap, "Кто сдаёт, за неделю", "Пока никто, будь первым"
    if wide:
        b.box(x, y, W - PAD, y + first, title)
        _pairs(b, x, W - PAD, y + head, step, [([plain(n, 40)], [f"{k} {plural(k, 'контракт', 'контракта', 'контрактов')}"], t.gold) for n, k in top])
        end = y + first + gap
    else:
        end = y + high - low
        b.box(x, y, W - PAD, end - (gap if costs else 0), title)
        for i, line in enumerate(wrap_names([f"{fit(plain(n, 40), medium(23), 360)} — {k}" for n, k in top], medium(23), W - PAD - x - 48, 3)):
            b.d.text((x + 24, y + head + i * 28), line, font=medium(23), fill=t.text, anchor="lm")
    if not top:
        b.d.text((x + 24, y + head), none, font=medium(23), fill=t.muted, anchor="lm")
    if costs:
        x = PAD if wide else x
        b.box(x, end, W - PAD, b.bottom, "До какой цены покупать")
        _pairs(b, x, W - PAD, end + head, step if wide else 30, [
            ([name, small], [f"{most}, {now}", f"{most}, {brief}"] if now else [most], GREEN if good else AMBER) for name, small, most, now, brief, good in costs])
    return b.jpg()


def apply(look, d):
    """Подать заявку (видят гости). d: steps [(значок, заголовок, пояснение)], members, month, wait (строка или None), closed, updated."""
    b = Board(look, "Стать частью семьи", "apps", "Набор закрыт, загляни позже" if d.get("closed") else "Нажми кнопку под картинкой: бот проведёт по шагам",
              "apply", 600, "О каждом шаге бот напишет в личку", d.get("updated"))
    steps, gap = d["steps"][:5], 34
    w, y1 = (W - 2 * PAD - gap * (len(steps) - 1)) / len(steps), b.top + 222
    for i, (ic, name, text) in enumerate(steps):
        x0, x1 = int(PAD + i * (w + gap)), int(PAD + i * (w + gap) + w)
        b.box(x0, b.top, x1, y1)
        c, im = (x0 + x1) / 2, icon(ic, 84, b.t)
        if im is not None:
            b.im.paste(im, (int(c - 42), b.top + 22), im)
        f, s = fitted(name, bold, (27, 24, 21), w - 20)
        b.d.text((c, b.top + 138), s, font=f, fill=b.t.text, anchor="mm")
        b.d.text((c, b.top + 178), fit(text, medium(21), w - 18), font=medium(21), fill=b.t.muted, anchor="mm")
        if i < len(steps) - 1:
            star(b.d, x1 + gap / 2, (b.top + y1) / 2, 15, b.t.text)
            star(b.d, x1 + gap / 2, (b.top + y1) / 2, 9, b.t.accent)
    tiles = [("Уже с нами", str(d["members"]), b.t.gold)] if d["members"] else []
    if d["month"]:  # ноль не показываем; скорость обещаем, только когда она посчитана по ответам
        tiles.append(("Приняли за месяц", str(d["month"]), GREEN))
    b.tiles(y1 + 16, b.bottom, tiles + [("Отвечаем обычно", d["wait"]) if d.get("wait") else ("Ответ придёт", "в личку")])
    return b.jpg()


def treasury(look, d):
    """Табло казны — данные Treasury.board_data()."""
    b = Board(look, "Казна семьи", "treasury", d.get("dues") or "Взнос не настроен", "treasury", 720, "Обновляется после каждой операции",
              d.get("updated"))
    t, bal, mid = b.t, int(d.get("balance") or 0), W // 2 + 20
    win, wout, wdue = (int(d.get(k) or 0) for k in ("week_in", "week_out", "week_due"))
    delta = win + wdue - wout
    b.box(PAD, b.top, mid - 8, b.top + 178)
    b.d.text((PAD + 26, b.top + 34), "СЕЙЧАС В КАЗНЕ", font=bold(21), fill=t.muted, anchor="lm")
    f, s = fitted(("−" if bal < 0 else "") + money(abs(bal)), heavy, (82, 72, 62, 52, 44), mid - PAD - 60)
    b.d.text((PAD + 26, b.top + 92), s, font=f, fill=b.t.tone(RED) if bal < 0 else t.gold, anchor="lm")
    moved = f"{'+' if delta > 0 else '−'}{money(abs(delta))} за 7 дней" if delta else "за 7 дней без изменений"
    b.d.text((PAD + 26, b.top + 148), moved, font=bold(24), fill=b.t.tone(GREEN) if delta > 0 else RED if delta < 0 else t.muted, anchor="lm")
    y = b.top + 194
    b.tiles(y, y + 116, [("Приход", "+" + short(win) if win else "0", GREEN if win else None),
                         ("Расход", "−" + short(wout) if wout else "0", AMBER if wout else None), ("Взносы", short(wdue))], PAD, mid - 8, 12)
    deb, fp, fs = d.get("debtors"), int(d.get("fines_people") or 0), int(d.get("fines_sum") or 0)
    b.tiles(y + 132, b.bottom, [("Должники", "—" if deb is None else str(deb) if deb else "нет", None if deb is None else RED if deb else GREEN,
                                 "взноса нет" if deb is None else "по взносу" if deb else "сдали все"),
                                ("Штрафы", short(fs) if fs else "нет", RED if fs else GREEN, f"не оплатили: {fp}" if fp else "все чисто")],
            PAD, mid - 8, 12)
    pts = d.get("points") or []
    b.chart(mid + 8, b.top, W - PAD, b.top + 204, "Баланс за 30 дней", [(p, max(0, v)) for p, v in pts], t.gold,
            "Весь месяц в минусе" if pts and min(v for _, v in pts) < 0 else "Мало операций для графика")
    rows = []
    for kind, amount, who_, reason, day in d.get("recent") or []:
        sign = KINDS.get(kind, ("", ""))[1]
        desc = " · ".join(x for x in (plain(who_, 22), plain(reason, 40)) if x) or "—"
        rows.append((f"{day}  {desc}", f"{sign}{short(amount)}", GREEN if sign == "+" else AMBER if sign == "−" else t.muted))
    b.rows(mid + 8, b.top + 220, W - PAD, b.bottom, "Последние операции", rows, "Операций пока не было", step=40)
    return b.jpg()


RECEIPT = {"in": ("treasury", GREEN), "due": ("ok", GREEN), "out": ("salary", AMBER), "salary": ("salary", AMBER), "fine": ("fine", RED),
           "fine_paid": ("ok", GREEN), "fine_cancel": ("no", None), "recount": ("stats", None)}


def receipt(look, d):
    """Чек к операции казны. d: kind, amount, who, reason, extra, actor, balance (число или None), when (unix)."""
    kind, bal = d.get("kind"), d.get("balance")
    label, sign = KINDS.get(kind, ("ОПЕРАЦИЯ", ""))
    ic, color = RECEIPT.get(kind, ("treasury", None))
    actor = plain(d.get("actor"), 40)
    b = Board(look, label.capitalize(), ic, f"{plain(look['name'], 40)} · казна" if look.get("name") else "Казна семьи", "receipt", 400,
              f"Провёл: {actor}" if actor else "")
    t, right = b.t, W - PAD
    if bal is not None:  # справа — сколько осталось
        right = W - PAD - 356
        b.tile(right + 16, b.top, W - PAD, b.bottom, "Стало в казне", ("−" if bal < 0 else "") + money(abs(bal)), RED if bal < 0 else t.gold)
    b.box(PAD, b.top, right, b.bottom)
    x, w = PAD + 28, right - PAD - 56
    f, s = fitted(sign + money(d.get("amount")), heavy, (82, 72, 62, 52, 44), w)
    b.d.text((x, b.top + 54), s, font=f, fill=color or (t.muted if kind == "fine_cancel" else t.gold), anchor="lm")
    if kind == "fine_cancel":  # отменён — сумма зачёркнута
        b.d.line((x, b.top + 56, x + f.getlength(s), b.top + 56), fill=t.text, width=6)
    who_, why, extra = (plain(str(d.get(k) or "").replace("−", "–"), 120) for k in ("who", "reason", "extra"))
    lines = [f"{who_} · {why}" if who_ and why else who_ or why, extra] if extra else [who_, why]
    line, extra = ([v for v in lines if v] + ["", ""])[:2]
    b.d.text((x, b.top + (112 if extra else 126)), fit(line, bold(28), w), font=bold(28), fill=t.text, anchor="lm")
    if extra:
        b.d.text((x, b.top + 150), fit(extra, medium(22), w), font=medium(22), fill=t.muted, anchor="lm")
    if d.get("when"):
        stamp = dt.datetime.fromtimestamp(int(d["when"]), MSK).strftime("%d.%m.%Y в %H:%M")
        b.d.text((W - PAD, b.h - 40), stamp, font=medium(21), fill=t.muted, anchor="rm")
    return b.jpg()
