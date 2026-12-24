# -*- coding: utf-8 -*-
"""Роспись в духе хохломы, нарисованная кодом: травка, листья с прожилками, цветы, ягоды, завитки. Возвращает маску
(255 — рисунок), цвет накладывает tools/brand_family.py. Всё считаем крупно и уменьшаем — края ровные."""
import math
import random

from PIL import Image, ImageChops, ImageDraw, ImageFilter

K = 2  # во сколько раз крупнее рисуем


class Pen:
    def __init__(self, w, h, ox=0.0, oy=0.0):
        self.w, self.h, self.ox, self.oy = w, h, ox, oy
        self.im = Image.new("L", (w * K, h * K), 0)
        self.d = ImageDraw.Draw(self.im)

    def poly(self, pts, fill=255):
        self.d.polygon([((x - self.ox) * K, (y - self.oy) * K) for x, y in pts], fill=fill)

    def dot(self, x, y, r, fill=255):
        x, y = x - self.ox, y - self.oy
        self.d.ellipse(((x - r) * K, (y - r) * K, (x + r) * K, (y + r) * K), fill=fill)

    def dot_at(self, p, r):
        self.dot(*p, r)

    def ribbon(self, pts, width, fill=255, peak=0.45):
        """Мазок кистью вдоль точек: тонкий в начале и в конце, толще всего на peak."""
        n = len(pts) - 1
        a, b = [], []
        for i, (x, y) in enumerate(pts):
            x0, y0 = pts[max(0, i - 1)]
            x1, y1 = pts[min(n, i + 1)]
            q = math.hypot(x1 - x0, y1 - y0) or 1
            t = i / n
            s = t / peak if t < peak else (1 - t) / (1 - peak)
            r = width / 2 * math.sin(max(0.0, min(1.0, s)) * math.pi / 2)
            a.append((x - (y1 - y0) / q * r, y + (x1 - x0) / q * r))
            b.append((x + (y1 - y0) / q * r, y - (x1 - x0) / q * r))
        self.poly(a + b[::-1], fill)

    def stamp(self, draw, at, reach, *args, gap=2.0, tone=1.0):
        """Элемент поверх остальных с просветом вокруг. at, reach — где он и насколько далеко тянется, tone — яркость:
        травка темнее листьев, листья темнее цветов — появляется глубина."""
        r = int(reach) + 6
        t = Pen(2 * r, 2 * r, int(at[0]) - r, int(at[1]) - r)
        draw(t, at, *args)
        x, y = t.ox * K, t.oy * K
        box = (max(0, x), max(0, y), min(self.im.width, x + t.im.width), min(self.im.height, y + t.im.height))
        if box[0] >= box[2] or box[1] >= box[3]:
            return
        cut = (box[0] - x, box[1] - y, box[2] - x, box[3] - y)
        halo = t.im.filter(ImageFilter.MaxFilter(int(gap * K) * 2 + 1)).crop(cut)
        ink = t.im.crop(cut).point(lambda v: int(v * tone))
        self.im.paste(ImageChops.lighter(ImageChops.subtract(self.im.crop(box), halo), ink), box[:2])

    def hole(self, rnd, blur):
        """Самое пустое место рисунка: x, y и половина стороны пустого квадрата вокруг."""
        t = self.im.reduce(4 * K).filter(ImageFilter.GaussianBlur(blur / 4))
        low = t.getextrema()[0]
        i = rnd.choice([i for i, v in enumerate(t.getdata()) if v <= low + 1])
        x, y, r = (i % t.width + 0.5) * 4, (i // t.width + 0.5) * 4, 0
        while r < 80 and not self.im.crop(tuple(int(v * K) for v in (x - r - 2, y - r - 2, x + r + 2, y + r + 2))).getbbox():
            r += 2
        return x, y, r

    def done(self):
        return self.im.resize((self.w, self.h), Image.LANCZOS)


def bez(p0, p1, p2, n=26):
    return [((1 - t) ** 2 * p0[0] + 2 * t * (1 - t) * p1[0] + t * t * p2[0],
             (1 - t) ** 2 * p0[1] + 2 * t * (1 - t) * p1[1] + t * t * p2[1]) for t in (i / n for i in range(n + 1))]


def polar(p, ang, r):
    return p[0] + math.cos(ang) * r, p[1] + math.sin(ang) * r


def blade(pen, p, ang, length, bend, width, fill=255):
    """Одна травинка: изогнутый мазок от p."""
    mid, end = polar(p, ang, length * 0.55), polar(p, ang + bend, length)
    pen.ribbon(bez(p, mid, end), width, fill)


def fern(pen, p, ang, length, side=1, n=7, width=9):
    """Веточка травки: дугой, мазки по обе стороны уменьшаются к концу."""
    stem = bez(p, polar(p, ang, length * 0.6), polar(p, ang + side * 0.75, length), 40)
    pen.ribbon(stem, width * 0.55, peak=0.2)
    for i in range(1, n + 1):
        k = int(40 * i / (n + 1.2))
        a = math.atan2(stem[k + 1][1] - stem[k][1], stem[k + 1][0] - stem[k][0])
        q = 1 - 0.55 * i / n
        blade(pen, stem[k], a - side * 0.75, length * 0.42 * q, -side * 0.55, width * q)
        blade(pen, stem[k], a + side * 0.62, length * 0.34 * q, side * 0.6, width * 0.85 * q)
    blade(pen, stem[-6], math.atan2(stem[-1][1] - stem[-6][1], stem[-1][0] - stem[-6][0]), length * 0.26, side * 0.5, width * 0.8)


def curl(pen, p, ang, size, side=1, width=8):
    """Завиток: спираль с каплей на конце."""
    c = polar(p, ang, size)
    a0 = ang + math.pi
    pts = [polar(c, a0 + side * t * 4.6, size * (1 - t * 0.8)) for t in (i / 40 for i in range(41))]
    pen.ribbon(pts, width, peak=0.35)
    pen.dot(*pts[-1], width * 0.62)


def leaf(pen, p, ang, length, fat=0.36):
    """Крупный лист с прорезанными прожилками."""
    end = polar(p, ang, length)
    a = bez(p, polar(polar(p, ang, length * 0.38), ang + math.pi / 2, length * fat * 1.35), end)
    b = bez(p, polar(polar(p, ang, length * 0.38), ang - math.pi / 2, length * fat * 1.35), end)
    pen.poly(a + b[::-1])
    pen.ribbon(bez(polar(p, ang, length * 0.06), polar(p, ang + 0.05, length * 0.5), polar(p, ang, length * 0.9)), length * 0.035, 0, 0.3)
    for i in range(5):
        q = polar(p, ang, length * (0.2 + 0.13 * i))
        for s in (1, -1):
            blade(pen, q, ang + s * 0.62, length * (0.27 - 0.032 * i), -s * 0.35, length * 0.026, 0)


def flower(pen, p, r, turn=0.0, petals=5):
    """Цветок: лепестки с прожилками, вокруг середины — просвет и кольцо."""
    for i in range(petals):
        a = turn + 2 * math.pi * i / petals
        w = math.pi / petals * 0.93
        pts = [polar(p, a, r * 0.16)] + bez(polar(p, a - w, r * 0.5), polar(p, a - w * 1.05, r * 1.02), polar(p, a - 0.1, r)) \
            + bez(polar(p, a + 0.1, r), polar(p, a + w * 1.05, r * 1.02), polar(p, a + w, r * 0.5))
        pen.poly(pts)
        for s in (-0.22, 0, 0.22):
            pen.ribbon([polar(p, a + s, r * (0.36 + 0.4 * t / 12)) for t in range(13)], r * 0.05, 0, 0.3)
    pen.dot(*p, r * 0.27, 0)
    pen.dot(*p, r * 0.2)
    pen.dot(*p, r * 0.1, 0)


def berries(pen, p, ang, r, n=3):
    """Кисть ягод с бликами."""
    for i in range(n):
        q = polar(p, ang + (i - (n - 1) / 2) * 0.62, r * 4.2)
        pen.ribbon([p, polar(p, ang + (i - (n - 1) / 2) * 0.4, r * 2.2), q], r * 0.5, peak=0.3)
        pen.dot(*q, r)
        pen.dot(q[0] - r * 0.3, q[1] - r * 0.3, r * 0.24, 0)


def daisy(pen, p, r, turn=0.0, petals=11):
    """Ромашка: узкие лепестки в два ряда."""
    for row, q in ((petals, 1.0), (petals, 0.62)):
        for i in range(row):
            a = turn + 2 * math.pi * (i + (0.5 if q < 1 else 0)) / row
            pen.ribbon([polar(p, a, r * q * (0.3 + 0.7 * t / 14)) for t in range(15)], r * 0.36 * q, 255 if q == 1 else 0, 0.72)
    pen.dot(*p, r * 0.3, 0)
    pen.dot(*p, r * 0.23)
    for i in range(6):
        pen.dot(*polar(p, turn + i * math.pi / 3, r * 0.13), r * 0.035, 0)


def rose(pen, p, r, turn=0.0):
    """Розан: лепестки кругами, один за другим."""
    for q, n, sh in ((1.0, 7, 0.0), (0.7, 6, 0.4), (0.42, 5, 0.1)):
        for i in range(n):
            c = polar(p, turn + sh + 2 * math.pi * i / n, r * q * 0.62)
            pen.dot(*c, r * q * 0.42, 0)
            pen.dot(*c, r * q * 0.42 - 1.7)
    pen.dot(*p, r * 0.17, 0)
    pen.dot(*p, r * 0.11)


def tulip(pen, p, r, turn=0.0):
    """Тюльпан сбоку: три лепестка и чашечка, растёт в сторону turn."""
    for a, w, q in ((-0.5, 0.5, 0.95), (0.5, 0.5, 0.95), (0.0, 0.52, 1.0)):
        end, base = polar(p, turn + a * 0.7, r * q), polar(p, turn + math.pi, r * 0.5)
        for k in (0, 1):
            b = r * w - k * 2.2
            pen.poly(bez(base, polar(polar(p, turn + a, r * 0.1), turn + math.pi / 2, b), end)
                     + bez(end, polar(polar(p, turn + a, r * 0.1), turn - math.pi / 2, b), base), 0 if k == 0 else 255)
        pen.ribbon([polar(polar(p, turn + math.pi, r * 0.25), turn + a * 0.5, r * 0.09 * t) for t in range(11)], r * 0.06, 0)
    pen.dot(*polar(p, turn + math.pi, r * 0.52), r * 0.15)


def firebud(pen, p, r, turn=0.0):
    """Жар-цвет: веер капель, как на кокошнике герба."""
    root = polar(p, turn + math.pi, r * 0.62)
    for a, q in ((-1.15, 0.86), (1.15, 0.86), (-0.58, 1.18), (0.58, 1.18), (0.0, 1.5)):
        pts = [polar(root, turn + a * (0.55 + 0.45 * t / 16), r * q * (0.16 + 0.84 * t / 16)) for t in range(17)]
        pen.ribbon(pts, r * 0.44, peak=0.72)
        pen.ribbon(pts[5:14], r * 0.13, 0, 0.6)
    pen.dot(*root, r * 0.13)


def berry(pen, p, r, turn=0.0):
    """Клубника: ягода в крапинку с листиками."""
    tip = polar(p, turn, r)
    a, b = polar(p, turn + 2.0, r * 0.95), polar(p, turn - 2.0, r * 0.95)
    pen.poly(bez(a, polar(p, turn + 1.0, r * 1.15), tip) + bez(tip, polar(p, turn - 1.0, r * 1.15), b) + bez(b, polar(p, turn + math.pi, r * 0.95), a))
    for q, n in ((0.1, 3), (-0.28, 4), (0.48, 2)):
        for i in range(n):
            pen.dot(*polar(polar(p, turn, r * q), turn + math.pi / 2, (i - (n - 1) / 2) * r * 0.36), r * 0.055, 0)
    for k in (-0.9, -0.35, 0.35, 0.9):
        blade(pen, polar(p, turn + math.pi, r * 0.5), turn + math.pi + k, r * 0.66, k * 0.7, r * 0.2)


def split_leaf(pen, p, ang, length):
    """Лист наполовину сплошной, наполовину из мазков."""
    end = polar(p, ang, length)
    mid = bez(p, polar(polar(p, ang, length * 0.5), ang + math.pi / 2, length * 0.07), end)
    pen.poly(bez(p, polar(polar(p, ang, length * 0.4), ang + math.pi / 2, length * 0.52), end) + mid[::-1])
    for i in range(1, 8):
        q = mid[2 + i * 3]
        blade(pen, q, ang - 0.85, length * (0.34 - 0.03 * abs(i - 3)), 0.5, length * 0.06)
    pen.ribbon(mid, length * 0.035)


def sprig(pen, p, ang, length, side):
    """Веточка: три листика разной длины из одной точки."""
    for k, q in ((-0.75, 0.72), (0.0, 1.0), (0.75, 0.62)):
        leaf(pen, p, ang + k * side, length * q, 0.3)


def tuft(pen, p, ang, length, width):
    """Кустик травы: три мазка."""
    for k, q in ((-0.55, 0.85), (0.0, 1.0), (0.55, 0.8)):
        blade(pen, p, ang + k, length * q, k + 0.2, width)


PETALS = {flower: (5, 6, 7, 8), daisy: (9, 11, 13, 15)}


def grow(w, h, s, seed):
    """Роспись на всё поле. Крупные цветы — каждый своего вида, размера и поворота — соединены стеблями, вокруг них листья.
    Потом ищем на самом рисунке пустые места и заполняем их веточками, травкой и ягодами, пока просветов не останется.
    seed — «почерк»: у каждой картинки свой рисунок."""
    rnd = random.Random(seed)
    pen, big = Pen(w, h), []
    for _ in range(90):  # цветок — в самое свободное из случайных мест
        x, y = max(((rnd.uniform(-20, w + 20), rnd.uniform(-20, h + 20)) for _ in range(60)),
                   key=lambda p: min((math.hypot(p[0] - a, p[1] - b) - r for a, b, r in big), default=0))
        if min((math.hypot(x - a, y - b) - r for a, b, r in big), default=1e9) < 72 * s:
            break
        big.append((x, y, rnd.uniform(33, 54) * s))
    for i in range(1, len(big)):  # стебель — от ближайшего соседа
        x, y, _ = big[i]
        a, b, _ = min(big[:i], key=lambda c: math.hypot(c[0] - x, c[1] - y))
        q = math.hypot(a - x, b - y)
        if q < 330 * s:
            side = rnd.choice((-1, 1)) * rnd.uniform(0.25, 0.5) * q
            mid = ((x + a) / 2 - (b - y) / q * side, (y + b) / 2 + (a - x) / q * side)
            pen.ribbon(bez((a, b), mid, (x, y), 40), 6.5 * s, 185)
    for x, y, r in big:  # листья — под цветами
        a0, n = rnd.uniform(0, 6.28), rnd.choice((3, 4, 5))
        for i in range(n):
            a, size = a0 + 6.283 * i / n + rnd.uniform(-0.35, 0.35), r * rnd.uniform(1.1, 1.8)
            if rnd.random() < 0.65:
                pen.stamp(leaf, polar((x, y), a, r * 0.72), size * 1.25, a, size, rnd.uniform(0.27, 0.42), tone=0.86)
            else:
                pen.stamp(split_leaf, polar((x, y), a, r * 0.72), size * 1.25, a, size, tone=0.86)
    kinds = [flower, rose, daisy, tulip, firebud, berry]
    for i, (x, y, r) in enumerate(big):
        if i % len(kinds) == 0:
            rnd.shuffle(kinds)
        kind = kinds[i % len(kinds)]
        more = (rnd.choice(PETALS[kind]),) if kind in PETALS else ()
        pen.stamp(kind, (x, y), r * 1.9, r, rnd.uniform(0, 6.28), *more)
    for _ in range(700):
        x, y, r = pen.hole(rnd, 9 * s)
        if r < 5 * s:
            break
        a = math.atan2(y - h / 2, x - w / 2) + rnd.choice((-1, 1)) * rnd.uniform(0.8, 2.0)  # завитки идут вокруг середины
        root, side, pick = polar((x, y), a + math.pi, r * 1.05), rnd.choice((-1, 1)), rnd.random()
        if r >= 22 * s and pick < 0.6:
            pen.stamp(fern, root, r * 3.2, a, r * 2.4, side, rnd.choice((6, 7, 8)), rnd.uniform(8, 11) * s, tone=0.74)
        elif r >= 12 * s:
            if pick < 0.3:
                kind = rnd.choice((flower, daisy, rose))
                pen.stamp(kind, (x, y), r * 1.8, r * 1.06, rnd.uniform(0, 6), *((rnd.choice(PETALS[kind]),) if kind in PETALS else ()), tone=0.94)
            elif pick < 0.55:
                pen.stamp(sprig, root, r * 2.9, a, r * 2.2, side, tone=0.82)
            elif pick < 0.78:
                pen.stamp(berries, root, r * 2.9, a, r * 0.36, tone=0.92)
            else:
                pen.stamp(curl, polar((x, y), a + math.pi, r * 0.8), r * 2.6, a, r * 0.86, side, 7.5 * s, tone=0.8)
        elif r >= 7.5 * s:
            pen.stamp(tuft, root, r * 2.7, a, r * 2.2, 6.5 * s, gap=1.4, tone=0.74)
        else:
            pen.stamp(Pen.dot_at, (x, y), r * 1.5, r * 0.6, gap=1, tone=0.8)
    return pen.done()
