# -*- coding: utf-8 -*-
"""Таблицы и графики картинкой для ответов Швейцара (core/analyst.py). Pillow, тёмная тема Discord.
Данные — как пришли из запроса: ничего не досчитываем. Цвета — проверенные на различимость (дальтонизм, контраст)."""
import csv
import io
import math
import re
import unicodedata

from PIL import Image, ImageDraw

from .images import font

BG, INK, MUTED, GRID, AXIS = "#191919", "#efefef", "#9c9c9c", "#303030", "#474747"
SERIES = ("#338ced", "#e76624", "#00a888")
TABLE_ROWS = 25
BARS = 20
S = 2  # рисуем вдвое крупнее — чётко на телефоне
REG, BOLD = "Montserrat-Medium.ttf", "Montserrat-Bold.ttf"


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def clean(v, n=48):
    """Ячейка → текст, который шрифт умеет показать (эмодзи и украшения ников убираем)."""
    if v is None:
        return "—"
    if num(v):
        if isinstance(v, float) and not math.isfinite(v):
            return "—"
        return f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", " ") if isinstance(v, float) else f"{v:,}".replace(",", " ")
    s = str(v)
    s = "".join(ch if ch in "№«»—–…₽" else unicodedata.normalize("NFKC", ch) for ch in s)
    s = "".join(ch for ch in s if ch in "№—–…«»₽" or 0x20 <= ord(ch) < 0x250 or 0x400 <= ord(ch) < 0x460)
    s = " ".join(s.split())
    return (s[:n - 1] + "…" if len(s) > n else s) or "—"


def _png(im):
    b = io.BytesIO()
    im.save(b, "PNG", optimize=True)
    return b.getvalue()


def table(cols, rows, more=False):
    """→ PNG: до TABLE_ROWS строк; числа — вправо. more — строк было больше, чем их осталось для файла."""
    f, fb = font(REG, 15 * S), font(BOLD, 14 * S)
    cut = rows[:TABLE_ROWS]
    cells = [[clean(v) for v in r] for r in cut]
    heads = [clean(c, 28) for c in cols]
    right = [any(num(r[i]) for r in cut) and all(r[i] is None or num(r[i]) for r in cut) for i in range(len(cols))]
    pad, rh = 14 * S, 32 * S
    w = [int(max([fb.getlength(heads[i])] + [f.getlength(r[i]) for r in cells])) + pad * 2 for i in range(len(cols))]
    foot = 26 * S if len(rows) > len(cut) else 0
    W, H = max(sum(w), 260 * S), rh * (len(cells) + 1) + 8 * S + foot
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)

    def line(y, vals, fnt, fill):
        x = 0
        for i, v in enumerate(vals):
            if right[i]:
                d.text((x + w[i] - pad, y), v, font=fnt, fill=fill, anchor="rm")
            else:
                d.text((x + pad, y), v, font=fnt, fill=fill, anchor="lm")
            x += w[i]
    line(rh // 2 + 2 * S, heads, fb, MUTED)
    d.line([(0, rh), (W, rh)], fill=AXIS, width=S)
    for n, r in enumerate(cells):
        y = rh * (n + 1) + 4 * S
        line(y + rh // 2, r, f, INK)
        if n < len(cells) - 1:
            d.line([(pad, y + rh), (W - pad, y + rh)], fill=GRID, width=1)
    if foot:
        d.text((pad, H - foot // 2 - 2 * S), f"Показаны первые {len(cut)}, " + (f"в файле — первые {len(rows)}" if more else "все — в файле"), font=font(REG, 12 * S),
               fill=MUTED, anchor="lm")
    return _png(im)


def ticks(top):
    """Круглые деления от нуля до ≥ top."""
    if top <= 0:
        return [0, 1]
    p = 10 ** math.floor(math.log10(top / 4))
    step = next(p * k for k in (1, 2, 2.5, 5, 10) if p * k * 4 >= top - 1e-9)
    out = [0]
    while out[-1] < top - 1e-9:
        out.append(round(out[-1] + step, 10))
    return out


def _t(v):
    return clean(int(v) if float(v).is_integer() else float(v))


def bars(title, cols, rows):
    """Горизонтальные столбцы: первая колонка — подпись, первая числовая — значение. None — рисовать нечего."""
    i = next((k for k in range(1, len(cols)) if any(num(r[k]) for r in rows)), None)
    if i is None:
        return None
    data = [(clean(r[0], 26), r[i]) for r in rows if num(r[i])][:BARS]
    if len(data) < 2 or min(v for _, v in data) < 0:
        return None
    f, fb, ft = font(REG, 14 * S), font(BOLD, 14 * S), font(BOLD, 18 * S)
    pad, rh, bar, W = 20 * S, 32 * S, 18 * S, 760 * S
    left = pad + int(max(f.getlength(n) for n, _ in data)) + 12 * S
    top = pad + 54 * S
    room = W - left - pad - int(max(fb.getlength(_t(v)) for _, v in data)) - 10 * S
    H = top + rh * len(data) + pad
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((pad, pad), clean(title or cols[i], 60), font=ft, fill=INK)
    d.text((pad, pad + 28 * S), clean(cols[i], 60), font=font(REG, 13 * S), fill=MUTED)
    best = max(v for _, v in data) or 1
    for n, (name, v) in enumerate(data):
        y = top + rh * n + rh // 2
        d.text((left - 12 * S, y), name, font=f, fill=INK, anchor="rm")
        ln = max(int(room * v / best), 3 * S) if v > 0 else 0
        if ln:
            d.rounded_rectangle([left, y - bar // 2, left + ln, y + bar // 2], min(4 * S, ln // 2), fill=SERIES[0],
                                corners=(False, True, True, False))
        d.text((left + ln + 8 * S, y), _t(v), font=fb, fill=INK, anchor="lm")
    d.line([(left, top), (left, H - pad)], fill=AXIS, width=S)
    return _png(im)


def lines(title, cols, rows):
    """Динамика: первая колонка — дата/период, дальше до 3 числовых рядов на одной шкале. None — рисовать нечего."""
    idx = [k for k in range(1, len(cols)) if any(num(r[k]) for r in rows)][:len(SERIES)]
    if not idx or len(rows) < 2 or any(num(r[k]) and r[k] < 0 for r in rows for k in idx):
        return None
    f, ft = font(REG, 13 * S), font(BOLD, 18 * S)
    marks = ticks(max(r[k] for r in rows for k in idx if num(r[k])))
    W, H, pad = 760 * S, 400 * S, 20 * S
    left = pad + int(max(f.getlength(_t(t)) for t in marks)) + 10 * S
    top, bottom, right = pad + 66 * S, H - pad - 26 * S, W - pad
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.text((pad, pad), clean(title or cols[idx[0]], 60), font=ft, fill=INK)
    x, ly = pad, pad + 38 * S
    for n, k in enumerate(idx):  # один ряд — подпись величины, несколько — легенда
        if len(idx) > 1:
            d.line([(x, ly), (x + 16 * S, ly)], fill=SERIES[n], width=3 * S)
            x += 22 * S
        d.text((x, ly), clean(cols[k], 26), font=f, fill=MUTED, anchor="lm")
        x += int(f.getlength(clean(cols[k], 26))) + 20 * S

    def py(v):
        return bottom - (bottom - top) * v / marks[-1]

    def px(n):
        return left + 14 * S + (right - left - 28 * S) * n / (len(rows) - 1)
    for t in marks:
        d.line([(left, py(t)), (right, py(t))], fill=AXIS if t == 0 else GRID, width=S if t == 0 else 1)
        d.text((left - 8 * S, py(t)), _t(t), font=f, fill=MUTED, anchor="rm")
    labels = [clean(re.sub(r"^\d{4}-(\d\d)-(\d\d)$", r"\2.\1", str(r[0])), 12) for r in rows]
    fit = max(1, int((right - left) // (max(f.getlength(t) for t in labels) + 14 * S)))
    for n in range(0, len(rows), max(1, -(-len(rows) // fit))):
        d.text((px(n), bottom + 8 * S), labels[n], font=f, fill=MUTED, anchor="ma")
    for n, k in enumerate(idx):
        seg, last = [], None
        for j in range(len(rows) + 1):
            if j < len(rows) and num(rows[j][k]):
                seg.append((px(j), py(rows[j][k])))
                last = seg[-1]
                continue
            if len(seg) > 1:  # дыра в данных — разрыв линии, а не выдуманный ноль
                d.line(seg, fill=SERIES[n], width=2 * S, joint="curve")
            elif seg:
                a, b = seg[0]
                d.ellipse([a - 3 * S, b - 3 * S, a + 3 * S, b + 3 * S], fill=SERIES[n])
            seg = []
        if last:
            a, b = last
            d.ellipse([a - 6 * S, b - 6 * S, a + 6 * S, b + 6 * S], fill=BG)
            d.ellipse([a - 4 * S, b - 4 * S, a + 4 * S, b + 4 * S], fill=SERIES[n])
    return _png(im)


def chart(kind, title, cols, rows):
    return lines(title, cols, rows) if kind == "line" else bars(title, cols, rows)


def to_csv(cols, rows):
    """Таблица для Excel (кириллица, «;»). ЕДИНСТВЕННЫЙ способ отдать CSV: в ячейках бывает то, что ввёл посторонний."""
    def cell(v):
        # ячейка, похожая на формулу, в Excel выполнится — обезвреживаем (пробелы перед знаком Excel пропускает)
        return "" if v is None else "'" + v if isinstance(v, str) and (v[:1] in ("\t", "\r") or v.strip()[:1] in tuple("=+-@")) else v
    b = io.StringIO()
    w = csv.writer(b, delimiter=";")
    w.writerow(cols)
    w.writerows([[cell(v) for v in r] for r in rows])
    return ("﻿" + b.getvalue()).encode("utf-8")


def files(res):
    """Ответ аналитика → [(имя, байты)] для Discord."""
    out = []
    if res.get("chart"):
        pic = chart(*res["chart"])
        if pic:
            out.append(("chart.png", pic))
    if res.get("table"):
        cols, rows = res["table"]
        out.append(("table.png", table(cols, rows, bool(res.get("more")))))
        if len(rows) > TABLE_ROWS:
            out.append(("table.csv", to_csv(cols, rows)))
    return out
