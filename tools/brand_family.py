# -*- coding: utf-8 -*-
"""Оформление домашней семьи из двух гербов владельца: girl.webp (девушка на бумаге) — на белой тарелке с кружевным краем,
arch.webp (кокошник-арка) — кремовый на бордовом. Фон — роспись в духе хохломы (tools/flora.py). Лица и буквы не
перерисовываем. Запуск: python tools/brand_family.py [папка] — по умолчанию пишет в assets/."""
import math
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flora  # noqa: E402 — соседний файл

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
CREAM, PEACH, RED, WINE, INK = (242, 232, 216), (232, 190, 160), (208, 20, 24), (64, 2, 4), (30, 20, 20)
PORTRAIT = (232, 0, 1022, 752)  # девушка без надписи; середина лица — x = 627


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


def paper(size):
    """Бумага из пустого угла герба: зеркальная мозаика без швов, чуть теплее — в тон кремовому гербу."""
    p = load("girl.webp").crop((4, 4, 344, 404))
    row = Image.new("RGB", (p.width * 2, p.height * 2))
    for x, a in ((0, p), (p.width, p.transpose(Image.FLIP_LEFT_RIGHT))):
        row.paste(a, (x, 0))
        row.paste(a.transpose(Image.FLIP_TOP_BOTTOM), (x, p.height))
    out = Image.new("RGB", (size, size))
    for x in range(0, size, row.width):
        for y in range(0, size, row.height):
            out.paste(row, (x, y))
    return ImageChops.multiply(out, Image.new("RGB", out.size, (255, 249, 239)))


def girl(box=None):
    """Рисунок с герба на чистом белом — для умножения на бумагу."""
    src = load("girl.webp")
    base = ImageStat.Stat(src.crop((4, 4, 344, 404))).mean
    return (src.crop(box) if box else src).point([min(255, int(v * 255 / (m - 7))) for m in base for v in range(256)])


def dish(im, cx, cy, r, whole=False):
    """Белая тарелка с кружевным краем: на ней портрет или (whole) весь герб с надписью."""
    k, q = 3, r * 0.034
    n = 2 * int(r + q * 2) + 2
    edge = Image.new("RGBA", (n * k, n * k), (0, 0, 0, 0))
    d, c = ImageDraw.Draw(edge), n * k / 2

    def ring(rad, fill=None, outline=None, width=1):
        rad *= k
        d.ellipse((c - rad, c - rad, c + rad, c + rad), fill=fill, outline=outline, width=int(max(1, width * k)))
    count = int(2 * math.pi * r / (q * 1.72))
    for i in range(count):  # кружево: фестоны с дырочками
        a = 2 * math.pi * i / count
        x, y = c + math.cos(a) * r * k, c + math.sin(a) * r * k
        d.ellipse((x - q * k, y - q * k, x + q * k, y + q * k), fill=CREAM + (255,))
        x, y = c + math.cos(a) * (r + q * 0.12) * k, c + math.sin(a) * (r + q * 0.12) * k
        d.ellipse((x - q * k * 0.4, y - q * k * 0.4, x + q * k * 0.4, y + q * k * 0.4), fill=(74, 3, 8, 255))
    ring(r * 0.972, fill=CREAM + (255,))
    ring(r * 0.955, outline=RED + (255,), width=r * 0.017)
    for i in range(count):
        a = 2 * math.pi * (i + 0.5) / count
        x, y, z = c + math.cos(a) * r * 0.921 * k, c + math.sin(a) * r * 0.921 * k, r * 0.0062 * k
        d.ellipse((x - z, y - z, x + z, y + z), fill=INK + (255,))
    ring(r * 0.904, outline=INK + (255,), width=max(1.2, r * 0.006))
    edge = edge.resize((n, n), Image.LANCZOS)
    face, inner = paper(n), r * 0.898
    if whole:
        art, side = girl(), int(inner * 1.96)
        art = art.resize((side, side), Image.LANCZOS)
        at = (n // 2 - side // 2, n // 2 - int(side * 0.497))
    else:
        art = girl(PORTRAIT)
        high = int(inner * 1.985)
        art = art.resize((int(art.width * high / art.height), high), Image.LANCZOS)
        at = (n // 2 - art.width // 2, n // 2 - int(inner * 0.972))
    layer = Image.new("RGB", (n, n), (255, 255, 255))
    layer.paste(art, at)
    face = ImageChops.multiply(face, layer)
    m = Image.new("L", (n * k, n * k), 0)
    ImageDraw.Draw(m).ellipse((c - inner * k, c - inner * k, c + inner * k, c + inner * k), fill=255)
    x, y = int(cx - n / 2), int(cy - n / 2)
    shade = Image.new("L", im.size, 0)
    ImageDraw.Draw(shade).ellipse((cx - r * 1.02, cy - r * 0.99, cx + r * 1.02, cy + r * 1.05), fill=210)
    im = Image.composite(Image.new("RGB", im.size, (26, 0, 2)), im, shade.filter(ImageFilter.GaussianBlur(r * 0.055)))
    im.paste(edge, (x, y), edge)
    im.paste(face, (x, y), m.resize((n, n), Image.LANCZOS))
    return im


def icon():
    """Иконка сервера: в мелком круге узнаётся лицо, край — роспись."""
    return dish(ground(1024, 1024, 1.5, 11, dim=0), 512, 512, 424)


def emblem():
    return dish(ground(1024, 1024, 1.25, 23, dim=0), 512, 512, 474, whole=True)


def arch():
    return hero(ground(512, 512, 0.75, 19), 256, 258, 490)


def banner(w=960, h=540):
    im = dish(ground(w, h, 0.95, 7, dim=0.25), 282, 304, 292)
    im = hero(im, 772, 204, 376)
    im = calm(im, (612, 408, 932, 482), 0.88, 16)
    text(im, (772, 398), "Честь · Верность · Семья", font("CormorantSC-Bold.ttf", 27), CREAM, 1)
    return text(im, (772, 444), "РОССИЯ ОНЛАЙН · АРБАТСКИЙ", font("Montserrat-Bold.ttf", 13), PEACH, 3)


def splash(w=1920, h=1080):
    im = ground(w, h, 1.7, 5, dim=0.25)
    frame(im, 26, 3)
    im = dish(im, w // 2, h // 2, 484, whole=True)
    for cx, s in ((236, "Честь"), (w - 236, "Верность")):
        im = calm(im, (cx - 180, 470, cx + 180, 610), 0.86, 40)
        im = text(im, (cx, 456), s, font("CormorantSC-Bold.ttf", 82), CREAM, 2)
        rule(im, cx, 586, 140)
    return im


def welcome_bg(w=1100, h=400):
    """Фон карточек: слева круг с аватаром, посередине текст (рисует core/images.brand_card), справа тарелка."""
    im = calm(ground(w, h, 0.72, 31, dim=0.3), (262, 62, 736, 338), 0.92, 26)
    frame(im, 10)
    return dish(im, 952, 226, 200)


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
