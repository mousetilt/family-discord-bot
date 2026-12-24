# -*- coding: utf-8 -*-
"""Оформление домашней семьи из одного герба (assets/family/source.webp): иконка, баннер, заставка приглашения, фон
карточек. Герб не перерисовываем — вырезаем части и кладём на ту же бумагу умножением, поэтому краёв не видно.
Запуск: python tools/brand_family.py [папка] — по умолчанию пишет в assets/."""
import os
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
INK, RED = (22, 20, 20), (200, 8, 12)
PORTRAIT, WORD, FLOWER = (232, 0, 1022, 752), (204, 755, 1036, 1046), (286, 960, 970, 1250)
# граница между буквами и узором под ними и хвост косы между «Ь» и «Я» — сняты с герба, точки на исходнике 1254×1254
EDGE = [(0, 1046), (286, 1046), (288, 1000), (300, 998), (350, 989), (400, 976), (450, 972), (500, 967), (550, 965), (627, 962),
        (700, 964), (735, 971), (790, 973), (850, 977), (900, 990), (950, 1003), (966, 1010), (970, 1046), (1254, 1046)]
BRAID = [(457, 740), (545, 740), (530, 758), (524, 766), (516, 776), (508, 787), (505, 800), (500, 822), (470, 822), (457, 800)]


def font(name, size):
    return ImageFont.truetype(os.path.join(FONTS, name), size)


def source():
    return Image.open(os.path.join(ROOT, "assets", "family", "source.webp")).convert("RGB")


def paper(w, h, src):
    """Бумага из пустого угла герба: зеркальная мозаика — швов не видно."""
    p = src.crop((4, 4, 344, 404))
    row = Image.new("RGB", (p.width * 2, p.height * 2))
    row.paste(p, (0, 0))
    row.paste(p.transpose(Image.FLIP_LEFT_RIGHT), (p.width, 0))
    row.paste(row.crop((0, 0, row.width, p.height)).transpose(Image.FLIP_TOP_BOTTOM), (0, p.height))
    out = Image.new("RGB", (w, h))
    for x in range(0, w, row.width):
        for y in range(0, h, row.height):
            out.paste(row, (x, y))
    return out


def clean(im, src):
    """Бумага куска → чистый белый (для умножения), рисунок остаётся."""
    base = ImageStat.Stat(src.crop((4, 4, 344, 404))).mean
    lut = [min(255, int(v * 255 / (m - 7))) for m in base for v in range(256)]
    return im.point(lut)


def put(canvas, piece, xy, size):
    piece = piece.resize(size, Image.LANCZOS)
    layer = Image.new("RGB", canvas.size, (255, 255, 255))
    layer.paste(piece, xy)
    return ImageChops.multiply(canvas, layer)


def erase(im, box, points):
    ImageDraw.Draw(im).polygon([(x - box[0], y - box[1]) for x, y in points], fill=(255, 255, 255))


def part(src, box, fade=0, left=0):
    """Кусок герба на белом; fade и left — сколько точек снизу и слева растворить в бумагу."""
    im = clean(src.crop(box), src)
    if fade or left:
        m = Image.new("L", im.size, 255)
        d = ImageDraw.Draw(m)
        for k in range(left):
            d.line((k, 0, k, im.height), fill=int(255 * k / left))
        if fade:
            low = Image.new("L", im.size, 255)
            d = ImageDraw.Draw(low)
            for k in range(fade):
                d.line((0, im.height - fade + k, im.width, im.height - fade + k), fill=int(255 * (1 - (k + 1) / fade)))
            m = ImageChops.multiply(m, low)
        im = Image.composite(im, Image.new("RGB", im.size, (255, 255, 255)), m)
    return im


def wordmark(src):
    """Надпись «УЛЬЯНОВЫ» отдельно: без косы и без узора."""
    im = part(src, WORD)
    erase(im, WORD, EDGE + [(1254, 1254), (0, 1254)])
    erase(im, WORD, BRAID)
    return im


def flower(src):
    """Птицы и цветок отдельно: без низа букв."""
    im = part(src, FLOWER)
    erase(im, FLOWER, EDGE + [(1254, 0), (0, 0)])
    return im


def text(d, xy, s, f, fill, spacing=0, center=True):
    w = sum(f.getlength(c) + spacing for c in s) - spacing
    x = xy[0] - (w / 2 if center else 0)
    for c in s:
        d.text((x, xy[1]), c, font=f, fill=fill)
        x += f.getlength(c) + spacing
    return w


def rule(d, cx, y, half, gap=16, w=2):
    for s in (-1, 1):
        d.line((cx + s * gap, y, cx + s * half, y), fill=INK, width=w)
    r = 7
    d.polygon([(cx, y - r), (cx + r, y), (cx, y + r), (cx - r, y)], fill=RED)


def frame(im, m, w=3):
    d = ImageDraw.Draw(im)
    W, H = im.size
    d.rectangle((m, m, W - m - 1, H - m - 1), outline=INK, width=w)
    d.rectangle((m + w + 4, m + w + 4, W - m - w - 5, H - m - w - 5), outline=RED, width=1)
    for x, y in ((m, m), (W - m - 1, m), (m, H - m - 1), (W - m - 1, H - m - 1)):
        r = 9
        d.polygon([(x, y - r), (x + r, y), (x, y + r), (x - r, y)], fill=RED)


def emblem(src):
    return src.resize((1024, 1024), Image.LANCZOS)


def icon(src):
    """Иконка сервера: Discord режет её в круг и показывает мелко — только портрет, без надписи."""
    im = paper(1024, 1024, src)
    p = part(src, PORTRAIT, fade=60)
    k = 1000 / 790
    im = put(im, p, (12, 40), (1000, int(752 * k)))
    return im


def banner(src, W=960, H=540):
    im = paper(W, H, src)
    p = part(src, PORTRAIT)
    im = put(im, p, (6, 10), (int(p.width * (H - 10) / p.height), H - 10))
    cx = 762
    w = wordmark(src)
    im = put(im, w, (cx - 184, 112), (368, int(w.height * 368 / w.width)))
    f = flower(src)
    im = put(im, f, (cx - 128, 352), (256, int(f.height * 256 / f.width)))
    d = ImageDraw.Draw(im)
    text(d, (cx, 72), "СЕМЬЯ", font("Montserrat-Bold.ttf", 20), INK, 12)
    text(d, (cx, 268), "РОССИЯ ОНЛАЙН · АРБАТСКИЙ", font("Montserrat-Bold.ttf", 15), INK, 3)
    text(d, (cx, 296), "Честь · Верность · Семья", font("CormorantSC-Bold.ttf", 27), RED, 1)
    return im


def splash(src, W=1920, H=1080):
    im = paper(W, H, src)
    e = clean(src, src)
    im = put(im, e, ((W - 940) // 2, 62), (940, 940))
    f = flower(src)
    for x in (70, W - 70 - 430):
        im = put(im, f, (x, H - 250), (430, int(f.height * 430 / f.width)))
    d = ImageDraw.Draw(im)
    text(d, (285, 420), "Честь", font("CormorantSC-Bold.ttf", 92), INK, 2)
    text(d, (W - 285, 420), "Верность", font("CormorantSC-Bold.ttf", 92), INK, 2)
    rule(d, 285, 548, 150)
    rule(d, W - 285, 548, 150)
    frame(im, 26, 4)
    return im


def welcome_bg(src, W=1100, H=400):
    """Фон карточек: слева круг с аватаром, посередине текст (рисует core/images.welcome_card), справа портрет."""
    im = paper(W, H, src)
    p = part(src, (318, 0, 936, 720), fade=80, left=70)
    h = H - 30
    w = int(p.width * h / p.height)
    im = put(im, p, (W - 18 - w, 19), (w, h))
    frame(im, 10, 3)
    return im


def main(out):
    src = source()
    os.makedirs(os.path.join(out, "family"), exist_ok=True)
    for name, im in (("emblem.png", emblem(src)), ("family/icon.png", icon(src)), ("banner.png", banner(src)),
                     ("splash.png", splash(src)), ("welcome_bg.png", welcome_bg(src))):
        im.convert("RGB").save(os.path.join(out, name), optimize=True)
        print(name, im.size, os.path.getsize(os.path.join(out, name)) // 1024, "КБ")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "assets"))
