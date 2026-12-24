# -*- coding: utf-8 -*-
"""Оформление домашней семьи из двух гербов владельца: woman.webp (девушка на бордовом с узором) и arch.webp (кокошник-арка
на светлом). Основа — бордовый фон; STYLE "flora" — роспись по краям в духе хохломы (tools/flora.py), "stars" — узор из
орнамента с герба. Сами гербы не перерисовываем.
Запуск: python tools/brand_family.py [папка] [flora|stars] — по умолчанию пишет в assets/."""
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flora  # noqa: E402 — соседний файл

STYLE = "flora"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
CREAM, PEACH, RED, WINE = (242, 232, 216), (232, 190, 160), (208, 20, 24), (64, 2, 4)
QUARTER = (121, 118, 242, 240)  # от центра одного мотива до центра соседнего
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


def pattern(w, h, scale=0.62, cx=None, cy=None):
    """Бордовый фон с узором; cx, cy — куда поставить центр мотива."""
    q = load("woman.webp").crop(QUARTER)
    t = Image.new("RGB", (q.width * 2, q.height * 2))
    t.paste(q, (0, 0))
    t.paste(q.transpose(Image.FLIP_LEFT_RIGHT), (q.width, 0))
    t.paste(t.crop((0, 0, t.width, q.height)).transpose(Image.FLIP_TOP_BOTTOM), (0, q.height))
    t = t.resize((round(t.width * scale), round(t.height * scale)), Image.LANCZOS)
    out = Image.new("RGB", (w, h))
    x0 = (cx if cx is not None else w // 2) % t.width - t.width
    y0 = (cy if cy is not None else h // 2) % t.height - t.height
    for x in range(x0, w, t.width):
        for y in range(y0, h, t.height):
            out.paste(t, (x, y))
    return out


def ground(w, h, s, mid=False, corners="tl tr bl br", scale=0.62, cx=None, cy=None):
    """Фон в выбранном стиле: s — размер росписи по углам, scale/cx/cy — для узора."""
    if STYLE != "flora":
        return pattern(w, h, scale, cx, cy)
    glow = Image.new("L", (w, h), 0)
    ImageDraw.Draw(glow).ellipse((w * 0.14, h * 0.12, w * 0.86, h * 0.88), fill=255)
    glow = glow.filter(ImageFilter.GaussianBlur(min(w, h) * 0.17))
    paint = Image.composite(Image.new("RGB", (w, h), (182, 15, 28)), Image.new("RGB", (w, h), (112, 6, 14)), glow)
    return Image.composite(paint, Image.new("RGB", (w, h), (66, 3, 7)), flora.border(w, h, s, corners, mid))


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


def plate(im, box, radius=26):
    """Светлая плашка с тенью и двойной рамкой, в ней герб-арка."""
    x0, y0, x1, y1 = box
    sh = Image.new("L", im.size, 0)
    ImageDraw.Draw(sh).rounded_rectangle((x0 + 4, y0 + 8, x1 + 4, y1 + 8), radius, fill=170)
    im = Image.composite(Image.new("RGB", im.size, (18, 0, 0)), im, sh.filter(ImageFilter.GaussianBlur(14)))
    k = 3
    art = load("arch.webp")
    p = Image.new("RGB", ((x1 - x0) * k, (y1 - y0) * k), art.getpixel((8, 8)))
    side = round(min(p.size) * 0.94)
    p.paste(art.crop((40, 20, 1214, 1234)).resize((round(side * 1174 / 1214), side), Image.LANCZOS),
            ((p.width - round(side * 1174 / 1214)) // 2, (p.height - side) // 2))
    d = ImageDraw.Draw(p)
    d.rounded_rectangle((9 * k, 9 * k, p.width - 9 * k, p.height - 9 * k), (radius - 8) * k, outline=RED, width=2 * k)
    m = Image.new("L", p.size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, p.width - 1, p.height - 1), radius * k, fill=255)
    size = (x1 - x0, y1 - y0)
    im.paste(p.resize(size, Image.LANCZOS), (x0, y0), m.resize(size, Image.LANCZOS))
    return im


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
    """Иконка сервера: Discord режет её в круг и показывает мелко — только портрет, без надписи."""
    im = ground(1024, 1024, 1.25, scale=1.05)
    if STYLE != "flora":
        im = calm(im, (190, 90, 834, 1100), 0.7, 70)
    return figure(im, (512, 66), 960)


def emblem():
    if STYLE != "flora":
        return load("woman.webp").resize((1024, 1024), Image.LANCZOS)
    return figure(ground(1024, 1024, 1.1), (512, 26), 972, whole=True)


def arch_icon():
    """Герб-арка квадратом — значок летописи."""
    if STYLE != "flora":
        return load("arch.webp").resize((512, 512), Image.LANCZOS)
    im = ground(512, 512, 0.5)
    a = arch_light(476)
    im.paste(a, (18, 14), a)
    return im


def banner(w=960, h=540):
    if STYLE == "flora":
        im = ground(w, h, 0.84, corners="tl bl")
        right = ground(w, h, 0.62, corners="tr br")
        im.paste(right.crop((w // 2, 0, w, h)), (w // 2, 0))
        im = figure(im, (262, 12), h - 12)
        im = calm(im, (556, 52, 916, 492), 0.55, 30)
        a = arch_light(424)
        im.paste(a, (736 - 212, 34), a)
        return text(im, (736, 462), "Честь · Верность · Семья", font("CormorantSC-Bold.ttf", 29), CREAM, 1)
    im = figure(pattern(w, h, 0.56, 262, 60), (262, 12), h - 12)
    im = plate(im, (536, 34, 936, 434))
    im = calm(im, (548, 456, 924, 524), 0.94, 12)
    return text(im, (736, 470), "Честь · Верность · Семья", font("CormorantSC-Bold.ttf", 29), CREAM, 1)


def splash(w=1920, h=1080):
    im = figure(ground(w, h, 1.5, scale=0.95), (w // 2, 50), 980, whole=True)
    for cx, s in ((330, "Честь"), (w - 330, "Верность")):
        if STYLE != "flora":
            im = calm(im, (cx - 190, 440, cx + 190, 610), 0.8, 40)
        im = text(im, (cx, 452), s, font("CormorantSC-Bold.ttf", 92), CREAM, 2)
        rule(im, cx, 592, 150)
    frame(im, 26, 3)
    return im


def welcome_bg(w=1100, h=400):
    """Фон карточек: слева круг с аватаром, посередине текст (рисует core/images.brand_card), справа портрет."""
    im = ground(w, h, 0.6, scale=0.5, cx=940, cy=200)
    im = calm(im, (258, 44, 760, 352), 0.95 if STYLE != "flora" else 0.9, 26)
    im = figure(im, (930, 20), h - 30)
    frame(im, 10)
    return im


def main(out):
    os.makedirs(os.path.join(out, "family"), exist_ok=True)
    for name, im in (("emblem.png", emblem()), ("family/icon.png", icon()),
                     ("family/arch.png", arch_icon()), ("banner.png", banner()),
                     ("splash.png", splash()), ("welcome_bg.png", welcome_bg())):
        im.convert("RGB").save(os.path.join(out, name), optimize=True)
        print(name, im.size, os.path.getsize(os.path.join(out, name)) // 1024, "КБ")


if __name__ == "__main__":
    STYLE = sys.argv[2] if len(sys.argv) > 2 else STYLE
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "assets"))
