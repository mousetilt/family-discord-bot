# -*- coding: utf-8 -*-
"""Оформление домашней семьи: герб владельца (assets/family/arch.webp) на бордовом фоне с росписью в духе хохломы
(tools/flora.py). Сам герб не перерисовываем — только перекрашиваем чёрное в кремовое, чтобы читался на тёмном.
Запуск: python tools/brand_family.py [папка] — по умолчанию пишет в assets/."""
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flora  # noqa: E402 — соседний файл

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
CREAM, PEACH, RED, WINE = (242, 232, 216), (232, 190, 160), (208, 20, 24), (64, 2, 4)


def font(name, size):
    return ImageFont.truetype(os.path.join(FONTS, name), size)


def load(name):
    return Image.open(os.path.join(ROOT, "assets", "family", name)).convert("RGB")


def ground(w, h, s, seed, dim=0.82, ink=(166, 13, 25)):
    """Бордовый фон, целиком заросший росписью; dim — насколько она темнее к середине, чтобы герб и текст читались."""
    glow = Image.new("L", (w, h), 0)
    ImageDraw.Draw(glow).ellipse((w * 0.16, h * 0.12, w * 0.84, h * 0.88), fill=int(255 * dim))
    glow = glow.filter(ImageFilter.GaussianBlur(min(w, h) * 0.2))
    paint = Image.composite(Image.new("RGB", (w, h), (84, 4, 10)), Image.new("RGB", (w, h), ink), glow)
    return Image.composite(paint, Image.new("RGB", (w, h), (58, 2, 6)), flora.grow(w, h, s, seed))


def hero(im, cx, cy, size):
    """Герб-арка с тёмным ореолом, чтобы отделялась от росписи."""
    a = arch_light(size)
    x, y = cx - size // 2, cy - size // 2
    m = Image.new("L", im.size, 0)
    m.paste(a.getchannel("A"), (x, y))
    m = m.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(size / 42)).point(lambda v: min(255, int(v * 1.5)))
    im = Image.composite(Image.new("RGB", im.size, (44, 1, 4)), im, m)
    im.paste(a, (x, y), a)
    return im


def arch_light(size):
    """Герб-арка для тёмного фона: чёрное и надпись — кремовые, птицы и цветы — красные."""
    a = load("arch.webp")
    r, g, b = a.split()
    low = ImageChops.darker(ImageChops.darker(r, g), b)
    cover = low.point(lambda v: max(0, min(255, int((238 - v) * 255 / 205))))
    red = ImageChops.subtract(r, ImageChops.lighter(g, b)).point(lambda v: min(255, int(v * 255 / 110)))
    ImageDraw.Draw(red).rectangle((190, 586, 1050, 818), fill=0)  # надпись «УЛЬЯНОВЫ»
    im = Image.composite(Image.new("RGB", a.size, (222, 30, 34)), Image.new("RGB", a.size, CREAM), red)
    im.putalpha(cover)
    return im.resize((size, size), Image.LANCZOS)


def calm(im, box, strength=0.86, blur=26):
    """Приглушить узор под текстом: мягкое бордовое пятно."""
    m = Image.new("L", im.size, 0)
    ImageDraw.Draw(m).rounded_rectangle(box, 40, fill=int(255 * strength))
    return Image.composite(Image.new("RGB", im.size, WINE), im, m.filter(ImageFilter.GaussianBlur(blur)))


def text(im, xy, s, f, fill, spacing=0):
    """Надпись по центру с мягкой тенью."""
    w = sum(f.getlength(c) + spacing for c in s) - spacing
    for color, shift, blur in (((20, 0, 0), 2, 3), (fill, 0, 0)):
        m = Image.new("L", im.size, 0)
        d, x = ImageDraw.Draw(m), xy[0] - w / 2
        for c in s:
            d.text((x + shift, xy[1] + shift), c, font=f, fill=255)
            x += f.getlength(c) + spacing
        im.paste(Image.new("RGB", im.size, color), (0, 0), m.filter(ImageFilter.GaussianBlur(blur)) if blur else m)
    return im


def star(d, x, y, r, fill):
    k = r * 0.28
    d.polygon([(x, y - r), (x + k, y - k), (x + r, y), (x + k, y + k), (x, y + r), (x - k, y + k), (x - r, y), (x - k, y - k)], fill=fill)


def rule(im, cx, y, half):
    d = ImageDraw.Draw(im)
    for s in (-1, 1):
        d.line((cx + s * 20, y, cx + s * half, y), fill=PEACH, width=2)
    star(d, cx, y, 12, RED)


def frame(im, m, w=2):
    d = ImageDraw.Draw(im)
    x1, y1 = im.width - m - 1, im.height - m - 1
    d.rectangle((m, m, x1, y1), outline=CREAM, width=w)
    d.rectangle((m + w + 4, m + w + 4, x1 - w - 4, y1 - w - 4), outline=(168, 60, 52), width=1)
    for x, y in ((m, m), (x1, m), (m, y1), (x1, y1)):
        star(d, x, y, 15, CREAM)
        star(d, x, y, 9, RED)


def icon():
    """Иконка сервера: герб крупно, но целиком в круге; роспись темнее — в мелком размере она не должна спорить с гербом."""
    return hero(ground(1024, 1024, 1.5, 11, ink=(132, 9, 19)), 512, 518, 1010)


def emblem():
    return hero(ground(1024, 1024, 1.25, 23), 512, 516, 990)


def banner(w=960, h=540):
    im = hero(ground(w, h, 0.95, 7), w // 2, 246, 470)
    im = calm(im, (w // 2 - 190, 486, w // 2 + 190, 522), 0.7, 12)
    return text(im, (w // 2, 484), "Честь · Верность · Семья", font("CormorantSC-Bold.ttf", 30), CREAM, 1)


def splash(w=1920, h=1080):
    im = hero(ground(w, h, 1.7, 5), w // 2, h // 2, 900)
    for cx, s in ((300, "Честь"), (w - 300, "Верность")):
        im = calm(im, (cx - 190, 470, cx + 190, 610), 0.8, 40)
        im = text(im, (cx, 452), s, font("CormorantSC-Bold.ttf", 92), CREAM, 2)
        rule(im, cx, 592, 150)
    frame(im, 26, 3)
    return im


def welcome_bg(w=1100, h=400):
    """Фон карточек: слева круг с аватаром, посередине текст (рисует core/images.brand_card), справа герб."""
    im = calm(ground(w, h, 0.72, 31, dim=0.45), (262, 62, 752, 338), 0.9, 30)
    im = hero(im, 922, 202, 340)
    frame(im, 10)
    return im


def make(job):
    name, out = job
    im = JOBS[name]()
    im.convert("RGB").save(os.path.join(out, name), optimize=True)
    return f"{name} {im.size} {os.path.getsize(os.path.join(out, name)) // 1024} КБ"


JOBS = {"emblem.png": emblem, "family/icon.png": icon, "banner.png": banner, "splash.png": splash, "welcome_bg.png": welcome_bg}


def main(out):
    from concurrent.futures import ProcessPoolExecutor
    os.makedirs(os.path.join(out, "family"), exist_ok=True)
    with ProcessPoolExecutor() as ex:
        for line in ex.map(make, [(n, out) for n in JOBS]):
            print(line)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "assets"))
