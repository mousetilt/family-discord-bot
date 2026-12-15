# -*- coding: utf-8 -*-
"""Казна картинками (Pillow, без сети): табло для закреплённой панели канала казны и «чек» к каждой операции.

`board(data)` — 1280×720: баланс крупно, приход/расход/взносы за неделю, должники, штрафы, график баланса за 30 дней,
последние операции. `receipt(kind, amount, ...)` — 1200×400: что случилось, сумма, кто, за что, баланс после.
Данные собирает cogs/treasury.py (`board_data`); здесь только рисование — тесты вызывают напрямую."""
import datetime as dt
import io
import re

from core.newsart import FONTS, GOLD, _rgb

BG, PANEL, LINE = (13, 15, 22), (24, 27, 38), (44, 48, 64)
TEXT, MUTED = (242, 240, 234), (150, 154, 170)
GREEN, ORANGE, RED, GRAY = (76, 199, 128), (242, 153, 74), (235, 87, 87), (140, 144, 160)
MSK = dt.timezone(dt.timedelta(hours=3))
KINDS = {  # вид → (надпись, цвет, знак)
    "in": ("ПРИХОД", GREEN, "+"), "due": ("ВЗНОС", GREEN, "+"), "out": ("РАСХОД", ORANGE, "−"),
    "fine": ("ШТРАФ", RED, ""), "fine_paid": ("ШТРАФ ОПЛАЧЕН", GREEN, "+"), "fine_cancel": ("ШТРАФ ОТМЕНЁН", GRAY, ""),
    "salary": ("ЗАРПЛАТЫ", ORANGE, "−"),
    "recount": ("ПЕРЕРАСЧЁТ", GOLD, ""),
}


def _font(name, size):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(str(FONTS / name), size)
    except OSError:
        return ImageFont.load_default()


def money(n):
    return f"{int(n or 0):,}".replace(",", " ")


def short(n):
    """3 450 000 → «3,45 млн», 900 000 → «900 тыс» — для плиток."""
    n = int(n or 0)
    a = abs(n)
    if a >= 1_000_000_000:
        t = f"{a / 1e9:.2f}".rstrip("0").rstrip(".") + " млрд"
    elif a >= 1_000_000:
        t = f"{a / 1e6:.2f}".rstrip("0").rstrip(".") + " млн"
    elif a >= 10_000:
        t = f"{a / 1e3:.1f}".rstrip("0").rstrip(".") + " тыс"
    else:
        t = money(a)
    return ("−" if n < 0 else "") + t.replace(".", ",")


def plain(s, n=60):
    """Текст для картинки: без эмодзи и разметки Discord (шрифт их не рисует)."""
    s = re.sub(r"<[@#:&!][^>]*>|\*\*|__|~~|`", "", str(s or ""))
    s = "".join(ch for ch in s if ord(ch) < 0x2190 or ch in "№—–«»•")
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _fit(d, text, font, width):
    while text and d.textlength(text, font=font) > width:
        text = text[:-2] + "…" if len(text) > 2 else ""
    return text


def _bg(w, h, accent):
    from PIL import Image, ImageDraw, ImageFilter
    img = Image.new("RGB", (w, h), BG)
    glow = Image.new("L", (w, h), 0)
    ImageDraw.Draw(glow).ellipse((-w * 0.25, -h * 0.6, w * 0.55, h * 0.55), fill=70)
    img.paste(Image.new("RGB", (w, h), accent), (0, 0), glow.filter(ImageFilter.GaussianBlur(140)))
    return img


def _tile(d, box, label, value, color=TEXT, sub=None):
    x0, y0, x1, y1 = box
    d.rounded_rectangle(box, radius=18, fill=PANEL, outline=LINE, width=1)
    d.text((x0 + 22, y0 + 16), label.upper(), font=_font("Montserrat-Bold.ttf", 17), fill=MUTED)
    for size in (40, 36, 32, 28, 25):
        vf = _font("Montserrat-ExtraBold.ttf", size)
        if d.textlength(value, font=vf) <= x1 - x0 - 44:
            break
    d.text((x0 + 22, y0 + 50 + (40 - size) // 2), _fit(d, value, vf, x1 - x0 - 44), font=vf, fill=color)
    if sub:
        sf = _font("Montserrat-Medium.ttf", 17)
        d.text((x0 + 22, y1 - 32), _fit(d, sub, sf, x1 - x0 - 44), font=sf, fill=MUTED)


def _chart(d, box, points, accent):
    x0, y0, x1, y1 = box
    d.rounded_rectangle(box, radius=18, fill=PANEL, outline=LINE, width=1)
    d.text((x0 + 22, y0 + 16), "БАЛАНС ЗА 30 ДНЕЙ", font=_font("Montserrat-Bold.ttf", 17), fill=MUTED)
    vals = [v for _, v in points]
    if len(vals) < 2 or max(vals) == min(vals) == 0:
        d.text((x0 + 22, y0 + 60), "Мало операций для графика", font=_font("Montserrat-Medium.ttf", 20), fill=MUTED)
        return
    lo, hi = min(vals + [0]), max(vals + [0])
    if hi == lo:
        hi = lo + 1
    px0, px1, py0, py1 = x0 + 24, x1 - 24, y0 + 64, y1 - 40
    xy = [(px0 + (px1 - px0) * i / (len(vals) - 1), py1 - (py1 - py0) * (v - lo) / (hi - lo)) for i, v in enumerate(vals)]
    zero = py1 - (py1 - py0) * (0 - lo) / (hi - lo)
    d.line([(px0, zero), (px1, zero)], fill=LINE, width=1)
    area = [(xy[0][0], zero)] + xy + [(xy[-1][0], zero)]
    fill = tuple(int(c * 0.28 + b * 0.72) for c, b in zip(accent, PANEL))
    d.polygon(area, fill=fill)
    d.line(xy, fill=accent, width=3, joint="curve")
    ex, ey = xy[-1]
    d.ellipse((ex - 6, ey - 6, ex + 6, ey + 6), fill=accent, outline=PANEL, width=2)
    sf = _font("Montserrat-Medium.ttf", 15)
    d.text((px0, y1 - 30), points[0][0], font=sf, fill=MUTED)
    lab = points[-1][0]
    d.text((px1 - d.textlength(lab, font=sf), y1 - 30), lab, font=sf, fill=MUTED)
    top = f"макс. {money(max(vals))}"
    d.text((x1 - 24 - d.textlength(top, font=sf), y0 + 18), top, font=sf, fill=MUTED)


def board(data):
    """data: family, balance, week_in, week_out, week_due, dues (str|None), debtors (int|None), fines_people,
    fines_sum, points [(подпись, баланс)], recent [(kind, amount, кто, за что, 'дд.мм')], accent, updated (unix)."""
    from PIL import ImageDraw
    W, H = 1280, 720
    accent = _rgb(data.get("accent")) if data.get("accent") else GOLD
    img = _bg(W, H, accent)
    d = ImageDraw.Draw(img)
    pad = 56
    tag = f"{plain(data.get('family'), 30).upper()} · КАЗНА".lstrip(" ·")
    tf = _font("Montserrat-Bold.ttf", 22)
    tw = d.textlength(tag, font=tf)
    d.rounded_rectangle((pad, pad - 8, pad + tw + 36, pad + 34), radius=21, fill=(8, 9, 14), outline=accent, width=2)
    d.text((pad + 18, pad), tag, font=tf, fill=accent)
    upd = dt.datetime.fromtimestamp(int(data.get("updated") or 0), MSK).strftime("обновлено %d.%m в %H:%M МСК")
    uf = _font("Montserrat-Medium.ttf", 18)
    d.text((W - pad - d.textlength(upd, font=uf), pad + 4), upd, font=uf, fill=MUTED)
    # баланс
    bal = int(data.get("balance") or 0)
    d.text((pad, 118), "В КАЗНЕ", font=_font("Montserrat-Bold.ttf", 22), fill=MUTED)
    bf = _font("Montserrat-ExtraBold.ttf", 92)
    btxt = ("−" if bal < 0 else "") + money(abs(bal))
    d.text((pad, 146), btxt, font=bf, fill=RED if bal < 0 else TEXT)
    d.text((pad + d.textlength(btxt, font=bf) + 16, 196), "вирт", font=_font("Montserrat-Bold.ttf", 30), fill=accent)
    win, wout, wdue = (int(data.get(k) or 0) for k in ("week_in", "week_out", "week_due"))
    delta = win + wdue - wout
    df_ = _font("Montserrat-Bold.ttf", 22)
    dtxt = f"{'▲ +' if delta >= 0 else '▼ −'}{money(abs(delta))} за 7 дней"
    d.text((pad, 256), dtxt, font=df_, fill=GREEN if delta > 0 else RED if delta < 0 else MUTED)
    # плитки недели
    tw3, ty = (600 - 2 * 16) // 3, 312
    _tile(d, (pad, ty, pad + tw3, ty + 160), "Приход", "+" + short(win), GREEN, "за 7 дней")
    _tile(d, (pad + tw3 + 16, ty, pad + 2 * tw3 + 16, ty + 160), "Расход", "−" + short(wout), ORANGE, "за 7 дней")
    _tile(d, (pad + 2 * (tw3 + 16), ty, pad + 600, ty + 160), "Взносы", short(wdue), TEXT, "за 7 дней")
    # должники и штрафы
    by = ty + 176
    deb = data.get("debtors")
    _tile(d, (pad, by, pad + 292, H - pad), "Должники по взносу", "—" if deb is None else str(deb),
          RED if deb else GREEN, data.get("dues") or "взнос не настроен")
    fp, fs = int(data.get("fines_people") or 0), int(data.get("fines_sum") or 0)
    _tile(d, (pad + 308, by, pad + 600, H - pad), "Штрафы не оплачены", short(fs) if fs else "нет",
          RED if fs else GREEN, f"{fp} чел." if fp else "все чисто")
    # график
    _chart(d, (pad + 640, 118, W - pad, 396), data.get("points") or [], accent)
    # последние операции
    rx0, ry0, rx1, ry1 = pad + 640, 412, W - pad, H - pad
    d.rounded_rectangle((rx0, ry0, rx1, ry1), radius=18, fill=PANEL, outline=LINE, width=1)
    d.text((rx0 + 22, ry0 + 16), "ПОСЛЕДНИЕ ОПЕРАЦИИ", font=_font("Montserrat-Bold.ttf", 17), fill=MUTED)
    rows = (data.get("recent") or [])[:5]
    af, nf, df = _font("Montserrat-Bold.ttf", 19), _font("Montserrat-Medium.ttf", 17), _font("Montserrat-Medium.ttf", 15)
    y = ry0 + 50
    if not rows:
        d.text((rx0 + 22, y), "Операций пока не было", font=nf, fill=MUTED)
    for kind, amount, who, reason, day in rows:
        _, col, sign = KINDS.get(kind, ("", TEXT, ""))
        amt = f"{sign}{money(amount)}"
        d.text((rx0 + 22, y), amt, font=af, fill=col)
        dw = d.textlength(day, font=df)
        d.text((rx1 - 22 - dw, y + 3), day, font=df, fill=MUTED)
        x = rx0 + 22 + 150
        desc = " · ".join(x2 for x2 in (plain(who, 22), plain(reason, 40)) if x2) or "—"
        d.text((x, y + 1), _fit(d, desc, nf, rx1 - 22 - dw - 14 - x), font=nf, fill=TEXT)
        y += 37
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def receipt(kind, amount, who="", reason="", actor="", balance=None, family="", accent=None, when=None, extra=""):
    """Карточка операции 1200×400."""
    from PIL import ImageDraw
    W, H = 1200, 400
    label, col, sign = KINDS.get(kind, ("ОПЕРАЦИЯ", TEXT, ""))
    accent = _rgb(accent) if accent else GOLD
    img = _bg(W, H, col)
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 12, H), fill=col)
    pad = 56
    tf = _font("Montserrat-Bold.ttf", 22)
    d.text((pad, 44), label, font=tf, fill=col)
    fam = plain(family, 30).upper()
    if fam:
        fw = d.textlength(fam + " · КАЗНА", font=tf)
        d.text((W - pad - fw, 44), fam + " · КАЗНА", font=tf, fill=accent)
    af = _font("Montserrat-ExtraBold.ttf", 86)
    amt = f"{sign}{money(amount)}"
    d.text((pad, 82), amt, font=af, fill=TEXT if kind != "fine_cancel" else MUTED)
    d.text((pad + d.textlength(amt, font=af) + 14, 128), "вирт", font=_font("Montserrat-Bold.ttf", 30), fill=accent)
    if kind == "fine_cancel":
        y = 82 + 52
        d.line((pad, y, pad + d.textlength(amt, font=af), y), fill=MUTED, width=6)
    nf = _font("Montserrat-Bold.ttf", 30)
    line1 = " · ".join(x for x in (plain(who, 34), plain(reason, 60)) if x) or plain(extra, 80)
    d.text((pad, 196), _fit(d, line1, nf, W - 2 * pad), font=nf, fill=TEXT)
    if extra and line1 != plain(extra, 80):
        d.text((pad, 238), _fit(d, plain(extra, 90), _font("Montserrat-Medium.ttf", 22), W - 2 * pad),
               font=_font("Montserrat-Medium.ttf", 22), fill=MUTED)
    d.line((pad, H - 92, W - pad, H - 92), fill=LINE, width=2)
    mf = _font("Montserrat-Medium.ttf", 22)
    left = f"Провёл: {plain(actor, 30)}" if actor else ""
    d.text((pad, H - 70), left, font=mf, fill=MUTED)
    if balance is not None:
        bt = f"Баланс: {'−' if balance < 0 else ''}{money(abs(balance))}"
        bf = _font("Montserrat-Bold.ttf", 26)
        d.text((W - pad - d.textlength(bt, font=bf), H - 73), bt, font=bf, fill=RED if balance < 0 else TEXT)
    stamp = dt.datetime.fromtimestamp(int(when or dt.datetime.now().timestamp()), MSK).strftime("%d.%m.%Y %H:%M МСК")
    sw = d.textlength(stamp, font=mf)
    d.text(((W - sw) / 2, H - 70), stamp, font=mf, fill=MUTED)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
