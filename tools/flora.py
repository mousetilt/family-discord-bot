# -*- coding: utf-8 -*-
"""Роспись в духе хохломы, нарисованная кодом: травка, листья с прожилками, цветы, ягоды, завитки. Возвращает маску
(255 — рисунок), цвет накладывает tools/brand_family.py. Всё считаем крупно и уменьшаем — края ровные."""
import math

from PIL import Image, ImageChops, ImageDraw, ImageFilter

K = 3  # во сколько раз крупнее рисуем


class Pen:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.im = Image.new("L", (w * K, h * K), 0)
        self.d = ImageDraw.Draw(self.im)

    def poly(self, pts, fill=255):
        self.d.polygon([(x * K, y * K) for x, y in pts], fill=fill)

    def dot(self, x, y, r, fill=255):
        self.d.ellipse(((x - r) * K, (y - r) * K, (x + r) * K, (y + r) * K), fill=fill)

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

    def layer(self, draw, *args, gap=2.2, **kw):
        """Нарисовать элемент поверх остальных с просветом вокруг — иначе листья и цветы слипаются в пятно."""
        base, self.im = self.im, Image.new("L", self.im.size, 0)
        self.d = ImageDraw.Draw(self.im)
        draw(self, *args, **kw)
        box = self.im.getbbox()
        if box:
            r = int(gap * K)
            box = (max(0, box[0] - r * 2), max(0, box[1] - r * 2), min(base.width, box[2] + r * 2), min(base.height, box[3] + r * 2))
            new = self.im.crop(box)
            halo = new.filter(ImageFilter.MaxFilter(r * 2 + 1))
            base.paste(ImageChops.lighter(ImageChops.subtract(base.crop(box), halo), new), box[:2])
        self.im = base
        self.d = ImageDraw.Draw(base)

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


def dots(pen, p, ang, n=5, step=11, r=4.2):
    for i in range(n):
        pen.dot(*polar(p, ang, step * i), r * (1 - 0.13 * i))


def corner(s):
    """Букет левого верхнего угла (квадрат 380·s) — остальные углы получаются отражением."""
    t = round(380 * s)
    pen = Pen(t, t)

    def at(a, b):
        return a * s, b * s
    rad = math.radians
    put = pen.layer
    for p, a, n, side in (((40, 30), 8, 250, 1), ((30, 40), 82, 250, -1), ((110, 70), 22, 215, -1), ((70, 110), 68, 215, 1),
                          ((120, 110), 38, 190, 1), ((110, 120), 55, 190, -1), ((-10, 150), 60, 150, -1), ((150, -10), 30, 150, 1)):
        put(fern, at(*p), rad(a), n * s, side, 9, 12 * s)
    for p, a, r, side in (((250, 118), 20, 27, 1), ((118, 250), 70, 27, -1), ((206, 196), 45, 22, 1)):
        put(curl, at(*p), rad(a), r * s, side, 9 * s)
    put(leaf, at(104, 58), rad(12), 150 * s, 0.33)
    put(leaf, at(58, 104), rad(78), 150 * s, 0.33)
    put(leaf, at(118, 118), rad(45), 128 * s, 0.35)
    put(leaf, at(-22, 40), rad(-4), 96 * s, 0.4)
    put(leaf, at(40, -22), rad(94), 96 * s, 0.4)
    put(berries, at(286, 60), rad(8), 8.5 * s)
    put(berries, at(60, 286), rad(82), 8.5 * s)
    put(berries, at(222, 168), rad(30), 7.5 * s)
    put(flower, at(226, 30), 36 * s, 0.9)
    put(flower, at(30, 226), 36 * s, 0.3)
    put(flower, at(92, 92), 58 * s, 0.35)
    put(flower, at(178, 104), 30 * s, 0.2)
    put(flower, at(104, 178), 30 * s, 0.8)
    dots(pen, at(214, 226), rad(47), 6, 13 * s, 4.8 * s)
    return pen.done()


def middle(s):
    """Украшение середины верхней кромки (360·s × 130·s)."""
    w, h = round(360 * s), round(130 * s)
    pen = Pen(w, h)
    for k in (-1, 1):
        base = (w / 2 + k * 22 * s, 4 * s)
        pen.layer(fern, base, math.atan2(0.34, k), 168 * s, k, 8, 11 * s)
        pen.layer(fern, base, math.atan2(1.0, k), 104 * s, -k, 6, 9 * s)
        pen.layer(leaf, base, math.atan2(0.52, k), 84 * s, 0.34)
        pen.layer(curl, (w / 2 + k * 104 * s, 52 * s), math.atan2(0.5, k), 15 * s, k, 6 * s)
    pen.layer(flower, (w / 2, 14 * s), 38 * s, math.pi / 2)
    dots(pen, (w / 2, 66 * s), math.pi / 2, 5, 11 * s, 4 * s)
    return pen.done()


def border(w, h, s, corners="tl tr bl br", mid=True, s_mid=None):
    """Роспись по краям холста, середина пустая."""
    out = Image.new("L", (w, h), 0)

    def put(im, x, y):
        out.paste(ImageChops.lighter(out.crop((x, y, x + im.width, y + im.height)), im), (x, y))
    c = corner(s)
    for k in corners.split():
        im = c if k[1] == "l" else c.transpose(Image.FLIP_LEFT_RIGHT)
        im = im if k[0] == "t" else im.transpose(Image.FLIP_TOP_BOTTOM)
        put(im, 0 if k[1] == "l" else w - im.width, 0 if k[0] == "t" else h - im.height)
    if mid:
        m = middle(s_mid or s)
        put(m, (w - m.width) // 2, 0)
        put(m.transpose(Image.FLIP_TOP_BOTTOM), (w - m.width) // 2, h - m.height)
    return out
