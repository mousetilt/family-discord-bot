# -*- coding: utf-8 -*-
"""Казна для картинок: суммы словами, чистый текст, виды операций. Сами рисунки (табло и чек) — core/panelart: `treasury`,
`receipt`; данные собирает cogs/treasury.py."""
import datetime as dt
import re

MSK = dt.timezone(dt.timedelta(hours=3))
KINDS = {  # вид → (надпись на чеке, знак перед суммой)
    "in": ("ПРИХОД", "+"), "due": ("ВЗНОС", "+"), "out": ("РАСХОД", "−"), "fine": ("ШТРАФ", ""), "fine_paid": ("ШТРАФ ОПЛАЧЕН", "+"),
    "fine_cancel": ("ШТРАФ ОТМЕНЁН", ""), "salary": ("ЗАРПЛАТЫ", "−"), "recount": ("ПЕРЕРАСЧЁТ", ""),
}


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
