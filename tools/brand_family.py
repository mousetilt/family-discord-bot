# -*- coding: utf-8 -*-
"""Оформление домашней семьи из двух гербов владельца: woman.webp (девушка в кокошнике) и arch.webp (кокошник-арка) — оба
прямо на бордовом фоне с росписью в духе хохломы (tools/flora.py). Лица и буквы не перерисовываем.
Запуск: python tools/brand_family.py [папка] — по умолчанию пишет в assets/."""
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flora  # noqa: E402 — соседний файл

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
CREAM, PEACH, RED, WINE = (242, 232, 216), (232, 190, 160), (208, 20, 24), (64, 2, 4)
WORD_Y = 716  # на гербе с девушкой ниже — надпись
FIGURE = [(627, 18), (705, 66), (806, 142), (876, 226), (894, 300), (884, 384), (846, 432), (892, 466), (944, 536), (980, 636),
          (1006, 690), (1010, 716), (246, 716), (250, 690), (276, 636), (312, 536), (364, 466), (410, 432), (372, 384), (360, 300),
          (376, 226), (448, 142), (549, 66)]
WHOLE = FIGURE[:11] + [(1022, 720), (1022, 1006), (960, 1000), (926, 1080), (700, 1160), (627, 1196), (554, 1160), (330, 1080),
                       (296, 1000), (230, 1006), (230, 720)] + FIGURE[13:]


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


def figure(im, xy, height, whole=False):
    """Девушка с герба (whole — вместе с надписью и птицами) с мягким краем поверх узора; xy — середина и верх."""
    src = load("woman.webp")
    m = Image.new("L", src.size, 0)
    ImageDraw.Draw(m).polygon(WHOLE if whole else FIGURE, fill=255)
    m = m.filter(ImageFilter.GaussianBlur(9))
    box = (0, 0, src.width, 1210 if whole else WORD_Y)
    k = height / box[3]
    size = (round(src.width * k), height)
    im.paste(src.crop(box).resize(size, Image.LANCZOS), (round(xy[0] - 627 * k), xy[1]), m.crop(box).resize(size, Image.LANCZOS))
    return im


def girl(im, xy, height, whole=False):
    """Девушка прямо на росписи: вокруг фон темнеет мягко, без краёв и рамок."""
    probe = figure(Image.new("RGB", im.size, (0, 0, 0)), xy, height, whole).convert("L").point(lambda v: 255 if v > 26 else 0)
    m = probe.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(height / 30)).point(lambda v: min(255, int(v * 1.35)))
    return figure(Image.composite(Image.new("RGB", im.size, (50, 1, 5)), im, m), xy, height, whole)


def icon():
    """Иконка сервера: только портрет — лицо узнаётся и в мелком круге."""
    return girl(ground(1024, 1024, 1.5, 11, ink=(140, 10, 20)), (512, 60), 964)


def emblem():
    return girl(ground(1024, 1024, 1.25, 23), (512, 22), 980, whole=True)


def arch():
    return hero(ground(512, 512, 0.75, 19), 256, 258, 490)


def banner(w=960, h=540):
    im = girl(ground(w, h, 0.95, 7, dim=0.4), (258, 10), h - 10)
    im = hero(im, 744, 216, 404)
    im = calm(im, (580, 424, 908, 498), 0.88, 16)
    text(im, (744, 414), "Честь · Верность · Семья", font("CormorantSC-Bold.ttf", 28), CREAM, 1)
    return text(im, (744, 461), "РОССИЯ ОНЛАЙН · АРБАТСКИЙ", font("Montserrat-Bold.ttf", 13), PEACH, 3)


def splash(w=1920, h=1080):
    im = girl(ground(w, h, 1.7, 5), (w // 2, 50), 980, whole=True)
    for cx, s in ((330, "Честь"), (w - 330, "Верность")):
        im = calm(im, (cx - 190, 470, cx + 190, 610), 0.86, 40)
        im = text(im, (cx, 452), s, font("CormorantSC-Bold.ttf", 92), CREAM, 2)
        rule(im, cx, 592, 150)
    frame(im, 26, 3)
    return im


def welcome_bg(w=1100, h=400):
    """Фон карточек: слева круг с аватаром, посередине текст (рисует core/images.brand_card), справа девушка."""
    im = calm(ground(w, h, 0.72, 31, dim=0.3), (262, 62, 752, 338), 0.92, 28)
    im = girl(im, (930, 18), h - 28)
    frame(im, 10)
    return im


def make(job):
    name, out = job
    im = JOBS[name]()
    im.convert("RGB").save(os.path.join(out, name), optimize=True)
    return f"{name} {im.size} {os.path.getsize(os.path.join(out, name)) // 1024} КБ"


JOBS = {"emblem.png": emblem, "family/arch.png": arch, "family/icon.png": icon, "banner.png": banner, "splash.png": splash, "welcome_bg.png": welcome_bg}


def main(out):
    from concurrent.futures import ProcessPoolExecutor
    os.makedirs(os.path.join(out, "family"), exist_ok=True)
    with ProcessPoolExecutor() as ex:
        for line in ex.map(make, [(n, out) for n in JOBS]):
            print(line)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "assets"))
