# -*- coding: utf-8 -*-
"""Оформление живых панелей — у каждой семьи своё (сайт → «Оформление»). Здесь без Discord и сети: темы, проверка, хранение.

Тема — словарь: цвета COLORS (#rrggbb) и остальное из LIMITS/CHOICES. Чего в ней нет, берётся из основы: у главного сервера — хохлома
с гербом (она только его), у остальных — «Спокойный» в цвете семьи. Слои: основа → `design:base` (для всех панелей) →
`design:panel:<ключ>` (только для одной; там же свой заголовок и подпись). Рисует core/panelart, подключает core/livepanel.look.
Чужой словарь (с сайта, от ИИ, из файла) — только через clean(); нечитаемые сочетания подправляет readable()."""
import json
import re

BASE, PANEL, HIST = "design:base", "design:panel:", "design:hist"
COLORS = {"bg": "Фон сверху", "bg2": "Фон снизу", "ink": "Узор", "box": "Плашки", "line": "Линии", "text": "Текст", "muted": "Подписи",
          "accent": "Главный цвет", "gold": "Числа и заголовки плашек"}
CHOICES = {
    "ornament": {"none": "Без узора", "diag": "Косые линии", "waves": "Волны", "hex": "Соты", "grid": "Сетка", "dots": "Точки", "stars": "Звёзды",
                 "lace": "Кружево", "flora": "Хохлома"},
    "font": {"montserrat": "Современный", "cormorant": "Классический", "ruslan": "Старославянский"},
    "frame": {"stars": "Линия со звёздами", "thin": "Тонкая линия", "corners": "Уголки", "none": "Без рамки"},
    "crest": {"server": "Иконка сервера", "own": "Своя картинка", "none": "Без значка"},
    "tile": {"rounded": "Скруглённый квадрат", "circle": "Круг", "square": "Квадрат", "hex": "Шестиугольник", "diamond": "Ромб", "none": "Без плитки"},
    "fill": {"accent": "Главный цвет", "box": "Как плашки", "light": "Светлая", "gold": "Золотая"},
    "glyph": {"color": "Цветные", "duo": "В два цвета, как гравюра"},
}
LIMITS = {"strength": (0.0, 1.0, 0.5), "dark": (0.0, 0.9, 0.5), "blur": (0, 20, 6), "radius": (0, 32, 20), "alpha": (0.3, 1.0, 0.78)}
FLAGS = {"icons": True}
LOOK = (*COLORS, "ornament", "strength", "font", "frame", "tile", "fill", "glyph", "radius", "alpha")  # что меняет готовый стиль и вариант от ИИ
TEXTS = {"title": 40, "sub": 90}  # только у отдельной панели
HOME_ONLY = "flora"  # роспись главного сервера другим не отдаём
ICONS = {  # значок (assets/glyphs, appemoji.LIST) → как назвать его человеку; семья может заменить любой своей картинкой — поле own общей темы
    "shveicar": "Швейцар", "home": "Главная", "help": "Помощь", "apps": "Заявки", "staff": "Кадры", "stats": "Статистика", "shield": "Защита",
    "diplo": "Дипломатия", "treasury": "Казна", "salary": "Зарплаты", "fine": "Штрафы", "books": "База знаний", "car": "Автопарк",
    "settings": "Настройки", "me": "Человек", "vacation": "Отпуск", "room": "Войс", "market": "Рынок", "learn": "Обучение", "lawyer": "Юрист",
    "voice": "Микрофон", "news": "Объявления", "events": "Сборы", "jobs": "Работа", "ai": "ИИ", "search": "Поиск", "site": "Сайт", "crown": "Корона",
    "star": "Звезда", "newbie": "Новичок", "music": "Музыка", "gift": "Подарок", "premium": "Премиум", "bell": "Напоминание", "scroll": "Свиток",
    "ok": "Галочка", "good": "Зелёный кружок", "no": "Крестик", "bad": "Красный кружок", "live": "Прямой эфир", "warn": "Предупреждение",
    "neutral": "Жёлтый кружок", "wait": "Ожидание", "lock": "Замок"}
OWN_MAX = 20  # своих значков у семьи: каждый — ещё и эмодзи приложения, а их у бота 2000 на все семьи
OWN_RX = re.compile(r"ic-[0-9a-f]{16}\.png")  # такие имена даёт uploads.save_design
KEEP = 10  # столько прошлых оформлений можно вернуть
_HEX = re.compile(r"#?([0-9a-fA-F]{6})")


# ---------- цвета ----------
def rgb(color, default=(0, 0, 0)):
    m = _HEX.fullmatch(str(color or "").strip())
    return tuple(int(m[1][i:i + 2], 16) for i in (0, 2, 4)) if m else default


def hexed(c):
    return "#" + "".join(f"{max(0, min(255, int(x))):02x}" for x in c)


def mix(a, b, k):
    """k=1 — чистый a, k=0 — чистый b."""
    return tuple(int(x * k + y * (1 - k)) for x, y in zip(a, b, strict=True))


def light(c):
    """Яркость по WCAG: 0 — чёрный, 1 — белый."""
    r, g, b = ((x / 255 / 12.92 if x <= 10 else ((x / 255 + 0.055) / 1.055) ** 2.4) for x in c)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a, b):
    x, y = sorted((light(a), light(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


def from_accent(color):
    """Вся палитра из одного цвета семьи."""
    a = rgb(color, (217, 178, 95))
    return {k: hexed(v) for k, v in {
        "bg": mix(a, (16, 18, 27), 0.2), "bg2": (11, 12, 18), "ink": mix(a, (20, 23, 34), 0.45), "box": (16, 18, 27), "line": mix(a, (48, 52, 70), 0.45),
        "text": (243, 241, 235), "muted": (172, 176, 192), "accent": a, "gold": mix(a, (255, 255, 255), 0.8)}.items()}


# ---------- готовые стили ----------
def _pal(bg, bg2, ink, box, line, text, muted, accent, gold, **more):
    return {**dict(zip(COLORS, (bg, bg2, ink, box, line, text, muted, accent, gold), strict=True)), **more}


PRESETS = {  # ключ → (название, тема); «clean» — без цветов: они берутся из цвета семьи
    "clean": ("Спокойный", {"ornament": "diag", "strength": 0.45, "font": "montserrat", "frame": "thin"}),
    "noir": ("Нуар", _pal("#1c1b1a", "#0a0a0a", "#3a342a", "#121110", "#5c5138", "#f3ead7", "#b3a88f", "#c9a24b", "#e2c27a",
                         ornament="diag", strength=0.35, font="cormorant", frame="corners", radius=6)),
    "neon": ("Неон", _pal("#1a0b3a", "#07040f", "#5b2bd8", "#0f0822", "#6a35ff", "#f2ecff", "#b3a4e6", "#ff3ea5", "#35e8ff",
                         ornament="hex", strength=0.7, font="montserrat", frame="thin", radius=14)),
    "ice": ("Лёд", _pal("#123a5c", "#081826", "#4aa3d8", "#0b2134", "#3f86b3", "#eef8ff", "#a9cbe0", "#4fc3f7", "#bfe9ff",
                       ornament="stars", strength=0.55, font="montserrat", frame="stars")),
    "ocean": ("Океан", _pal("#0c3b46", "#04161b", "#1f8c93", "#072229", "#2b7f86", "#eafbf8", "#9fcac6", "#23c4b4", "#ffd58a",
                           ornament="waves", strength=0.65, font="montserrat", frame="none")),
    "forest": ("Лес", _pal("#1c3a24", "#0a160d", "#3f7a48", "#0f2114", "#4b7f50", "#f2f6e9", "#b2c7a8", "#8bc34a", "#e6d28a",
                          ornament="waves", strength=0.4, font="cormorant", frame="thin")),
    "royal": ("Империя", _pal("#34104f", "#13051e", "#7a3fb0", "#1c0a2b", "#8b5cb8", "#f7eeff", "#c9b2dc", "#d4a83a", "#f0cf72",
                             ornament="stars", strength=0.45, font="cormorant", frame="stars")),
    "mafia": ("Мафия", _pal("#241314", "#090505", "#5e1518", "#150a0b", "#6e2326", "#f5ecea", "#b99c99", "#c62828", "#e8b4a8",
                           ornament="grid", strength=0.4, font="cormorant", frame="corners", radius=4)),
    "gzhel": ("Гжель", _pal("#12306f", "#081634", "#4f7fe0", "#0b1c45", "#5b83d6", "#f4f8ff", "#b9caee", "#5b9bff", "#dfe9ff",
                           ornament="lace", strength=0.75, font="ruslan", frame="stars")),
    "sunset": ("Закат", _pal("#7a2f4d", "#1d0f2e", "#ff8a5c", "#2a1330", "#a8556a", "#fff3ea", "#e0b7b4", "#ff7a59", "#ffd08a",
                            ornament="dots", strength=0.5, font="montserrat", frame="none", radius=26)),
    "graphite": ("Графит", _pal("#2a2d33", "#17191d", "#4a4f59", "#1e2025", "#454a54", "#f1f2f4", "#a5abb7", "#7d8cff", "#d6dbff",
                               ornament="none", strength=0.0, font="montserrat", frame="none", radius=12)),
    "light": ("Светлый", _pal("#f3efe6", "#e2dbcd", "#cfc3ab", "#fffdf8", "#d8cdb8", "#2a2620", "#7a7264", "#b4552d", "#8a4a22",
                             ornament="lace", strength=0.5, font="cormorant", frame="thin", alpha=0.86)),
}
# оформление главного сервера: хохлома и герб (см. tools/brand_family.py)
HOME = _pal("#400308", "#1e0104", "#a40d1a", "#160205", "#88282a", "#f7eede", "#deb29e", "#e6282c", "#ecc488",
            ornament="flora", strength=1.0, font="ruslan", frame="stars", crest="own", tile="rounded", fill="gold", glyph="color")


# ---------- проверка ----------
def clean(raw, panel=False, home=False):
    """Чужой словарь → только известные поля с разумными значениями. Непонятное молча отбрасываем."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k in COLORS:
        if m := _HEX.fullmatch(str(raw.get(k) or "").strip()):
            out[k] = "#" + m[1].lower()
    for k, names in CHOICES.items():
        if raw.get(k) in names and not (raw[k] == HOME_ONLY and not home):
            out[k] = raw[k]
    for k, (lo, hi, _) in LIMITS.items():
        try:
            v = float(raw[k])
        except (KeyError, TypeError, ValueError):
            continue
        if v == v:  # не NaN
            out[k] = int(max(lo, min(hi, v))) if isinstance(lo, int) else round(max(lo, min(hi, v)), 2)
    for k in FLAGS:
        if k in raw:
            out[k] = str(raw[k]).lower() not in ("0", "false", "none", "", "off")
    for k in ("image", "emblem"):  # имена файлов семьи в uploads — путь сюда не пройдёт
        if re.fullmatch(r"[\w-]{1,60}\.(?:png|jpg|jpeg|webp)", str(raw.get(k) or "")):
            out[k] = str(raw[k])
        elif k in raw and not raw[k]:
            out[k] = ""
    if not panel and isinstance(raw.get("own"), dict):  # свои значки — одни на все панели: они же стоят на кнопках
        own = {k: v for k, v in raw["own"].items() if k in ICONS and isinstance(v, str) and OWN_RX.fullmatch(v)}
        if own:
            out["own"] = dict(list(own.items())[:OWN_MAX])
    if panel:
        for k, n in TEXTS.items():
            t = " ".join(str(raw.get(k) or "").split())[:n]
            if t:
                out[k] = t
    return out


def readable(t):
    """Чтобы текст читался на плашке: подтягиваем цвета к белому или чёрному, пока контраст не станет нормальным."""
    t = dict(t)
    back = mix(rgb(t["box"]), mix(rgb(t["bg"]), rgb(t["bg2"]), 0.5), float(t.get("alpha", 0.78)))
    edge = (255, 255, 255) if light(back) < 0.35 else (0, 0, 0)
    for k, need in (("text", 7.0), ("muted", 4.5), ("gold", 4.5), ("accent", 2.4)):
        c, step = rgb(t[k]), 0
        while contrast(c, back) < need and step < 20:
            c, step = mix(edge, c, 0.12), step + 1
        t[k] = hexed(c)
    return t


# ---------- сборка и хранение ----------
def default(home, accent=None):
    if home:
        return dict(HOME)
    return {**from_accent(accent), **PRESETS["clean"][1], "crest": "server", "tile": "rounded", "fill": "accent", "glyph": "color"}


def full(home, accent, *layers):
    """Основа + слои → полная тема, готовая для рисования."""
    t = {**{k: v[2] for k, v in LIMITS.items()}, **FLAGS, "image": "", "emblem": "", "own": {}, **default(home, accent)}
    for x in layers:
        t.update(x or {})
    return readable(t)


def _read(db, gid, key, panel, home):
    try:
        return clean(json.loads(db.gget(gid, key) or "{}"), panel, home)
    except (TypeError, ValueError):
        return {}


def saved(db, gid, panel=None, home=False):
    """Что семья сохранила: для всех панелей или только для одной."""
    return _read(db, gid, PANEL + panel, True, home) if panel else _read(db, gid, BASE, False, home)


def load(db, gid, panel=None, home=False, accent=None):
    """Тема панели целиком. panel — ключ из PANELS (None — общая)."""
    return full(home, accent, saved(db, gid, home=home), saved(db, gid, panel, home) if panel else None)


def _snapshot(db, gid):
    return {r["key"]: r["value"] for r in db.all("SELECT key, value FROM guild_settings WHERE guild_id=? AND (key=? OR key LIKE ?)", gid, BASE, PANEL + "%")}


def _no_icons(snap):
    """Снимок без своих значков: по нему видно, что поменялись только они."""
    out = {}
    for k, v in snap.items():
        t = json.loads(v)
        if t := {x: y for x, y in t.items() if x != "own"} if k == BASE else t:
            out[k] = t
    return out


def _only_icons(a, b):
    try:
        return _no_icons(a) == _no_icons(b)
    except (TypeError, ValueError, AttributeError):
        return False


def save(db, gid, theme, panel=None, home=False):
    """Применить тему (пустая — вернуть стандартную). Прошлое оформление — в историю."""
    hist = history(db, gid)
    now = _snapshot(db, gid)
    key, new = (PANEL + panel if panel else BASE), clean(theme, bool(panel), home)
    after = {k: v for k, v in now.items() if k != key} | ({key: json.dumps(new, ensure_ascii=False)} if new else {})
    # значки меняют по одному и подряд: вся серия — один шаг, иначе десяток значков вытеснил бы прошлое оформление.
    # Убрали все свои значки разом (сброс) — шаг отдельный: их ещё можно вернуть
    series = '"own"' in after.get(BASE, "") and bool(hist) and _only_icons(hist[-1], now) and _only_icons(now, after)
    if not hist or hist[-1] != now and not series:
        hist.append(now)
    db.gset(gid, HIST, json.dumps(hist[-KEEP:], ensure_ascii=False))
    if new:
        db.gset(gid, key, json.dumps(new, ensure_ascii=False))
    else:
        db.gdel(gid, key)
    return new


def load_file(db, gid, themes):
    """Темы из файла настроек {ключ: тема}: свои фон, герб и значки семьи остаются (в файле их не бывает), всё вместе — один шаг истории."""
    past, now = history(db, gid), _snapshot(db, gid)
    for key, t in themes.items():
        panel = key[len(PANEL):] if key.startswith(PANEL) else None
        mine = saved(db, gid, panel, True)
        keep = {k: mine[k] for k in ("image", "emblem", "own") if k in mine}
        if mine.get("emblem") and mine.get("crest"):
            keep["crest"] = mine["crest"]  # иначе свой герб остался бы в базе, но не на панелях
        save(db, gid, {**t, **keep}, panel)
    if _snapshot(db, gid) != now and (not past or past[-1] != now):
        past.append(now)
    db.gset(gid, HIST, json.dumps(past[-KEEP:], ensure_ascii=False))


def history(db, gid):
    try:
        h = json.loads(db.gget(gid, HIST) or "[]")
    except (TypeError, ValueError):
        return []
    return [x for x in h if isinstance(x, dict)] if isinstance(h, list) else []


def undo(db, gid):
    """Вернуть прошлое оформление. → True, если было что возвращать."""
    hist, now = history(db, gid), _snapshot(db, gid)
    while hist and hist[-1] == now:
        hist.pop()
    if not hist:
        return False
    old = hist.pop()
    for k in now:
        db.gdel(gid, k)
    for k, v in old.items():
        if k == BASE or k.startswith(PANEL):
            db.gset(gid, k, v)
    db.gset(gid, HIST, json.dumps(hist, ensure_ascii=False))
    return True
