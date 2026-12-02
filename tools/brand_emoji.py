"""Эмодзи приложения в стиле логотипа сайта: золотая плитка 135° + значок Segoe UI Emoji. 128×128 PNG."""
import json, sys
# Запуск из корня проекта (Windows): python tools/brand_emoji.py — рисует assets/emoji/*.png по core/appemoji.LIST
if len(sys.argv) < 4:
    sys.path.insert(0, ".")
    from core import appemoji
    _tmp = "emoji_list.tmp.json"
    json.dump([{"name": n, "glyph": g.replace("️", ""), "bg": b} for n, g, b in appemoji.LIST],
              open(_tmp, "w", encoding="utf-8"), ensure_ascii=False)
    sys.argv = [sys.argv[0], "assets/emoji", _tmp, "emoji_preview.png"]
from PIL import Image, ImageDraw, ImageFont, ImageFilter
OUT, LIST, PREV = sys.argv[1], sys.argv[2], sys.argv[3]
SETS = {  # фон плитки: золото (обычные), зелёный/красный/жёлтый/серый (статусы)
    "gold": ((217, 178, 95), (138, 106, 42)),
    "green": ((96, 214, 160), (30, 140, 96)),
    "red": ((246, 128, 136), (180, 48, 62)),
    "amber": ((246, 200, 110), (196, 130, 30)),
    "dark": ((48, 56, 76), (21, 26, 36)),
}
F = ImageFont.truetype("C:/Windows/Fonts/seguiemj.ttf", 300)

def lin(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

def glyph(ch, px):
    im = Image.new("RGBA", (520, 520), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((60, 60), ch, font=F, embedded_color=True)
    bb = im.getbbox()
    im = im.crop(bb)
    k = px / max(im.size)
    return im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)

def tile(ch, colors, S=512):
    a, b = colors
    g = Image.new("RGB", (64, 64)); p = g.load()
    for y in range(64):
        for x in range(64):
            p[x, y] = lin(a, b, (x + y) / 126)
    g = g.resize((S, S), Image.BICUBIC).convert("RGBA")
    m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, S - 1, S - 1], radius=int(S * 24 / 84), fill=255)
    out = Image.new("RGBA", (S, S), (0, 0, 0, 0)); out.paste(g, (0, 0), m)
    e = glyph(ch, int(S * 0.60))
    pad = 40
    sh = Image.new("RGBA", (e.width + 2 * pad, e.height + 2 * pad), (0, 0, 0, 0))
    al = Image.new("L", sh.size, 0); al.paste(e.getchannel("A").point(lambda v: int(v * .32)), (pad, pad))
    sh.putalpha(al.filter(ImageFilter.GaussianBlur(10)))
    x, y = (S - e.width) // 2, (S - e.height) // 2
    out.alpha_composite(sh, (x - pad, y - pad + 12))
    out.alpha_composite(e, (x, y))
    return out.resize((128, 128), Image.LANCZOS)

items = json.load(open(LIST, encoding="utf-8"))
cols = 10
prev = Image.new("RGB", (cols * 76 + 8, ((len(items) + cols - 1) // cols) * 76 + 8), (49, 51, 56))
for i, it in enumerate(items):
    im = tile(it["glyph"], SETS[it.get("bg", "gold")])
    im.save(f"{OUT}/{it['name']}.png", optimize=True)
    sm = im.resize((64, 64), Image.LANCZOS)
    prev.paste(sm, (8 + (i % cols) * 76, 8 + (i // cols) * 76), sm)
prev.save(PREV)
print(len(items))
