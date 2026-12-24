# -*- coding: utf-8 -*-
"""Оформление домашней семьи: arch.webp — герб владельца (кокошник-арка), maiden.webp — девушка в этом кокошнике (собрана из
картинки владельца и герба, прозрачный фон). Оба — прямо на бордовом фоне с росписью в духе хохломы (tools/flora.py).
Запуск: python tools/brand_family.py [папка] — по умолчанию пишет в assets/."""
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flora  # noqa: E402 — соседний файл

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
CREAM, PEACH, RED, WINE = (242, 232, 216), (232, 190, 160), (208, 20, 24), (64, 2, 4)
MID, TOP, BUST, LOW = 842, 44, 1690, 2620  # maiden.webp: середина лица, верх кокошника, низ портрета, низ герба с надписью
WORD = [(204, 578), (1050, 578), (1050, 680), (1058, 760), (1058, 1253), (196, 1253), (196, 740), (204, 680)]  # надпись и птицы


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


def maiden(whole=False):
    """Девушка на прозрачном фоне; whole — ниже надпись и птицы с герба, плечи под ними растворяются."""
    m = Image.open(os.path.join(ROOT, "assets", "family", "maiden.webp")).convert("RGBA")
    if not whole:
        return m
    show = Image.new("L", m.size, 255)
    show.paste(ImageOps.invert(Image.linear_gradient("L").resize((m.width, 170))), (0, 1540))
    show.paste(0, (0, 1710, m.width, m.height))
    m.putalpha(ImageChops.multiply(m.getchannel("A"), show))
    e, keep = arch_light(1254), Image.new("L", (1254, 1254), 0)
    ImageDraw.Draw(keep).polygon(WORD, fill=255)
    e.putalpha(ImageChops.multiply(e.getchannel("A"), keep))
    e = e.crop((196, 578, 1058, 1225)).resize((1293, 970), Image.LANCZOS)
    out = Image.new("RGBA", (m.width, LOW + 20), (0, 0, 0, 0))
    out.alpha_composite(m)
    out.alpha_composite(e, (MID - 646, 1645))
    return out


def girl(im, xy, height, whole=False):
    """Девушка прямо на росписи: вокруг фон темнеет мягко, без краёв и рамок. xy — середина и верх кокошника."""
    m, k = maiden(whole), height / ((LOW if whole else BUST) - TOP)
    m = m.resize((round(m.width * k), round(m.height * k)), Image.LANCZOS)
    at, shade = (round(xy[0] - MID * k), round(xy[1] - TOP * k)), Image.new("L", im.size, 0)
    shade.paste(m.getchannel("A"), at)
    shade = shade.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(height / 30)).point(lambda v: min(255, int(v * 1.35)))
    im = Image.composite(Image.new("RGB", im.size, (44, 1, 5)), im, shade)
    im.paste(m, at, m)
    return im


def icon():
    """Иконка сервера: только портрет — лицо узнаётся и в мелком круге."""
    return girl(ground(1024, 1024, 1.5, 11, ink=(140, 10, 20)), (512, 44), 1010)


def emblem():
    return girl(ground(1024, 1024, 1.25, 23), (512, 24), 976, whole=True)


def arch():
    return hero(ground(512, 512, 0.75, 19), 256, 258, 490)


def banner(w=960, h=540):
    im = girl(ground(w, h, 0.95, 7, dim=0.4), (252, 12), 560)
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
    im = girl(im, (928, 20), 408)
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
