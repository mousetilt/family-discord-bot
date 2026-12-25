# -*- coding: utf-8 -*-
"""Нечёткое сравнение имён и названий для помощника.
• similarity(a, b) — 0..1. Есть rapidfuzz (C, быстрый) — через него, иначе difflib (как раньше).
• forms(word) — слово и его начальные формы: «Пете» → {«пете», «петя»}, «Димону» → {«димону», «димон»}.
  Есть pymorphy3 — по словарю русского языка; нет — простые окончания падежей (лучше, чем ничего).
Обе библиотеки необязательные: не встали на хосте — бот работает как раньше.
• short_names(люди, семья) — короткие имена для картинок панелей."""
import collections
import difflib
import functools
import re
import unicodedata

try:  # pragma: no cover — зависит от окружения
    from rapidfuzz import fuzz as _fuzz
except Exception:  # noqa: BLE001
    _fuzz = None

try:  # pragma: no cover
    import pymorphy3 as _pm
    _MORPH = _pm.MorphAnalyzer()
except Exception:  # noqa: BLE001 — нет пакета или словаря
    _MORPH = None

# окончания падежей имён: «Пете/Петю/Пети/Петей» → «Петя», «Димону/Димона/Димоном» → «Димон»
_ENDINGS = [("ей", "я"), ("ою", "а"), ("ой", "а"), ("ом", ""), ("ем", "й"), ("ую", "а"), ("ю", "я"), ("е", "я"),
            ("е", "а"), ("у", "а"), ("у", ""), ("и", "я"), ("ы", "а"), ("а", ""), ("я", "й")]


def similarity(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if _fuzz is not None:
        return _fuzz.ratio(a, b) / 100.0
    return difflib.SequenceMatcher(None, a, b).ratio()


# одно и то же имя, которое похожестью букв не узнать: «Лёха» — это «Лёша», «Димон» — «Дима». Паши с Сашей тут нет и быть не должно.
_SAME = ("лёха лёша lyoha lyosha", "дима димон димка", "саша саня санёк санька sanyok", "рома ромка", "тоха тоша", "ваня ванёк ванька vanyok",
         "даня данька", "вадим вадик", "витя витёк витька vityok", "хасан khasan")
# кириллица → латиница (ей же помощник сравнивает имена с никами)
TRANSLIT = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k",
            "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h",
            "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya"}


def _sound(w):
    """Одно имя, записанное латиницей по-разному: Yulia/Yulya, Sergei/Sergey, Yegor/Egor, Annna/Ana."""
    return re.sub(r"(.)\1+", r"\1", re.sub(r"^ye", "e", w.replace("i", "y").replace("j", "y")))


_GROUP = {_sound("".join(TRANSLIT.get(c, c) for c in n.replace("ё", "е"))): i for i, g in enumerate(_SAME) for n in g.split()}


def _one_name(x, y):
    a, b = _sound(x), _sound(y)
    return a == b or (a in _GROUP and _GROUP[a] == _GROUP.get(b))


def alike(a, b):
    """similarity для имён людей (латиницей). В коротком имени одна буква — уже другой человек: «Паша» и «Саша», «Оля» и «Коля»,
    «Маша» и «Миша» похожи на 0.8–0.9, но это не они: таким — не больше 0.79. «Вова» → «Vovan» — по-прежнему он."""
    s = similarity(a, b)
    if s >= 1:
        return s
    wa, wb = a.split(), b.split()
    if wa and len(wa) == len(wb) and all(map(_one_name, wa, wb)) and any(_sound(x) in _GROUP for x in wa):
        return max(s, 0.97)  # одно имя по-разному: чуть ниже точного — названный точно выигрывает, а подошли только такие двое — бот переспросит
    if s < 0.8:
        return s
    if len(wa) > 1 and len(wa) == len(wb):  # «Паша Ульянов» и «Саша Ульянов»: фамилия не прячет разные имена
        same = all(_sound(x) == _sound(y) or alike(x, y) >= 0.8 for x, y in zip(wa, wb, strict=True))
        return s if same else 0.79
    short, x, y = min(len(a), len(b)), _sound(a), _sound(b)
    if short > 6 or x == y:
        return s
    if x[:1] != y[:1] or (short <= 5 and s < 0.9 and not a.startswith(b) and not b.startswith(a)):
        return 0.79
    return s


@functools.lru_cache(maxsize=4096)
def forms(word):
    """Слово (в нижнем регистре) + его возможные начальные формы."""
    w = str(word or "").lower().replace("ё", "е").strip()
    out = {w} if w else set()
    if len(w) < 3 or not any("а" <= ch <= "я" for ch in w):
        return frozenset(out)
    if _MORPH is not None:
        try:
            for p in _MORPH.parse(w):  # все разборы: у «Толе» и «Коле» нужное имя — не в первых трёх
                out.add(p.normal_form.replace("ё", "е"))
        except Exception:  # noqa: BLE001
            pass
        return frozenset(out)
    for end, repl in _ENDINGS:
        if w.endswith(end) and len(w) - len(end) >= 2:
            out.add(w[: len(w) - len(end)] + repl)
    return frozenset(out)


def _readable(s):
    """Только то, что есть в шрифте картинок: латиница, кириллица, цифры, знаки. «𝓝𝓲𝓴𝓪» → «Nika»."""
    s = unicodedata.normalize("NFKC", str(s or ""))
    return " ".join("".join(c if " " <= c <= "\u024f" or "\u0400" <= c <= "\u04ff" else " " for c in s).split())


def short_names(people, family="", unique=True):
    """{id: имя для картинки} — без ID, скобок и фамилии семьи (она у всех одна): «Андрей Легасов [137700]» → «Андрей».
    Вышло одинаково у двоих — им оставляем ник целиком, иначе их не различить (unique=False — не надо: рядом аватарка)."""
    root = re.sub(r"[ыи]$", "", str(family or "").strip().lower())
    sur = re.compile(re.escape(root) + r"(а|ы|у|ой|ых|ым)?") if len(root) > 2 else None
    out = {}
    for m in people:
        full = _readable(m.display_name)
        if not re.search(r"[^\W\d_]", full):  # ник из одних значков — берём имя аккаунта
            full = _readable(getattr(m, "name", "")) or "без имени"
        parts = re.split(r"[|/]", re.sub(r"[\[({][^\])}]*[\])}]|#?\d{3,}", " ", full))
        words = next((p.replace("_", " ").split() for p in parts if re.search(r"[^\W\d_]", p)), []) or [full]
        out[m.id] = (" ".join(w for w in words if not (sur and sur.fullmatch(w.lower()))) or " ".join(words), full)
    many = collections.Counter(short.lower() for short, _ in out.values())
    return {uid: short if not unique or many[short.lower()] == 1 else full for uid, (short, full) in out.items()}


def available():
    return {"rapidfuzz": _fuzz is not None, "pymorphy3": _MORPH is not None}
