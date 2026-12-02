"""Аватарка и баннер как логотип сайта: золотая плитка 135° (#d9b25f → #8a6a2a) и эмодзи 🎩 (Segoe UI Emoji)."""
import sys
# Запуск из корня проекта (Windows): python tools/brand_images.py assets/brand assets/fonts preview.png
from PIL import Image, ImageDraw, ImageFont, ImageFilter
OUT, FONTS, PREV = sys.argv[1], sys.argv[2], sys.argv[3]
EMOJI = "C:/Windows/Fonts/seguiemj.ttf"
BG = (13, 16, 23); GOLD = (217, 178, 95); GOLD2 = (241, 209, 138); GOLD_D = (138, 106, 42)
BLURPLE = (88, 101, 242); WHITE = (232, 235, 242); MUTED = (141, 151, 171)

def lin(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

def diag(w, h, a=GOLD, b=GOLD_D):  # linear-gradient(135deg, a, b) как в CSS
    g = Image.new("RGB", (256, 256)); px = g.load()
    for y in range(256):
        for x in range(256):
            px[x, y] = lin(a, b, (x + y) / 510)
    return g.resize((w, h), Image.BICUBIC)

def emoji(px):
    """🎩 шириной ~px, обрезанная по содержимому."""
    f = ImageFont.truetype(EMOJI, 400)
    im = Image.new("RGBA", (640, 640), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((60, 60), "\U0001F3A9", font=f, embedded_color=True)
    im = im.crop(im.getbbox())
    return im.resize((px, round(im.height * px / im.width)), Image.LANCZOS)

def put_emoji(img, cx, cy, px):
    e = emoji(px)
    pad = int(px * 0.15)
    sh = Image.new("RGBA", (e.width + 2 * pad, e.height + 2 * pad), (0, 0, 0, 0))
    a = Image.new("L", sh.size, 0); a.paste(e.getchannel("A").point(lambda v: int(v * 0.30)), (pad, pad))
    sh.putalpha(a.filter(ImageFilter.GaussianBlur(px * 0.035)))
    img.alpha_composite(sh, (int(cx - e.width / 2 - pad), int(cy - e.height / 2 + px * 0.04 - pad)))
    img.alpha_composite(e, (int(cx - e.width / 2), int(cy - e.height / 2)))

def glow(img, cx, cy, r, color, alpha):
    m = Image.new("L", img.size, 0)
    ImageDraw.Draw(m).ellipse([cx - r, cy - r, cx + r, cy + r], fill=int(255 * alpha))
    img.paste(Image.new("RGB", img.size, color), (0, 0), m.filter(ImageFilter.GaussianBlur(r * 0.5)))

def tile(img, x, y, s, radius):
    m = Image.new("L", img.size, 0)
    ImageDraw.Draw(m).rounded_rectangle([x, y, x + s, y + s], radius=radius, fill=255)
    big = Image.new("RGB", img.size); big.paste(diag(int(s) + 3, int(s) + 3), (int(x), int(y)))
    img.paste(big, (0, 0), m)

N = 1024
# 1) основная: вся аватарка — логотип сайта (Discord сам обрежет кругом)
a = diag(N, N).convert("RGBA")
put_emoji(a, N / 2, N / 2, int(N * 0.54))
a.convert("RGB").save(f"{OUT}/avatar.png", optimize=True)
# 2) вариант: тёмный фон сайта со свечением, по центру плитка-логотип
b = Image.new("RGB", (N, N), BG)
glow(b, N * .5, N * .45, N * .5, GOLD, .35)
tile(b, N * .2, N * .2, N * .6, N * .6 * 24 / 84)
b = b.convert("RGBA"); put_emoji(b, N / 2, N / 2, int(N * .6 * 44 / 84 * 1.05))
b.convert("RGB").save(f"{OUT}/avatar_tile.png", optimize=True)

# баннер как «шапка» главной: тёмный фон, свечения, плитка, заголовок белый→золото→белый
W, H = 1360, 480
c = Image.new("RGB", (W, H), BG)
glow(c, W * .18, H * .2, H * .8, GOLD, .30)
glow(c, W * .95, H * 1.05, H * .9, BLURPLE, .40)
ts = H * .5; tx, ty = W * .08, (H - ts) / 2
tile(c, tx, ty, ts, ts * 24 / 84)
c = c.convert("RGBA"); put_emoji(c, tx + ts / 2, ty + ts / 2, int(ts * 44 / 84 * 1.05))
d = ImageDraw.Draw(c)
f = ImageFont.truetype(f"{FONTS}/Montserrat-ExtraBold.ttf", int(H * .2))
f2 = ImageFont.truetype(f"{FONTS}/Montserrat-Medium.ttf", int(H * .068))
x = tx + ts + W * .045; ty1 = H * .25
bb = d.textbbox((x, ty1), "Швейцар", font=f)
mask = Image.new("L", c.size, 0); ImageDraw.Draw(mask).text((x, ty1), "Швейцар", font=f, fill=255)
grad = Image.new("RGB", c.size, WHITE); gd = ImageDraw.Draw(grad); w = bb[2] - bb[0]
for i in range(int(w) + 1):
    gd.line([(bb[0] + i, 0), (bb[0] + i, H)], fill=lin(WHITE, GOLD2, 1 - abs(i / w - .5) * 2))
c.paste(grad, (0, 0), mask)
d.text((x, H * .56), "бот для RP-семей в Discord", font=f2, fill=MUTED)
d.text((x, H * .68), "ИИ-помощник · юрист · кадры · казна", font=f2, fill=MUTED)
c.convert("RGB").save(f"{OUT}/banner.png", optimize=True)

p = Image.new("RGB", (2 * 520 + 20, 540), (40, 40, 40))
for i, n in enumerate(("avatar", "avatar_tile")):
    im = Image.open(f"{OUT}/{n}.png").resize((500, 500), Image.LANCZOS)
    m = Image.new("L", (500, 500), 0); ImageDraw.Draw(m).ellipse([0, 0, 499, 499], fill=255)
    p.paste(im, (10 + i * 520, 20), m)
p.save(PREV)
