# -*- coding: utf-8 -*-
"""Общие разборщики человеческих фраз: суммы («50к», «1.5кк») и время («завтра 18:30», «через 2 часа»).
Раньше у казны и рынка, у сборов и отложенных объявлений были свои версии, понимавшие разное."""
import datetime as dt
import re

from . import config

MAX_AMOUNT = 10 ** 12
_MULT = [("ккк", 10 ** 9), ("kkk", 10 ** 9), ("млрд", 10 ** 9), ("кк", 10 ** 6), ("kk", 10 ** 6), ("млн", 10 ** 6),
         ("лям", 10 ** 6), ("м", 10 ** 6), ("m", 10 ** 6), ("к", 10 ** 3), ("k", 10 ** 3), ("тыс", 10 ** 3), ("тыщ", 10 ** 3)]
MSK = dt.timezone(dt.timedelta(hours=config.GATHER_UTC_OFFSET))  # часовой пояс семьи (по умолчанию Москва)


# ─────────────────────────────── суммы ───────────────────────────────
def as_id(v):
    """Номер из адреса или формы → int; не номер или больше, чем помещается в базу, — None (а не ошибка 500)."""
    s = str(v if v is not None else "").strip()
    return int(s) if re.fullmatch(r"[0-9]{1,19}", s) and int(s) < 2 ** 63 else None


def parse_amount(s):
    """«50к» → 50000, «1.2кк» / «1,2 ляма» → 1200000, «2м» → 2000000, «1 200 000» → 1200000.
    Мусор, ≤0 и неоднозначное («1.5» без «к/кк» — 1,5 вирта или 15?) → None: лучше переспросить."""
    if isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        n = int(s)
        return n if 0 < n <= MAX_AMOUNT else None
    t = str(s or "").lower().replace("ё", "е")
    t = re.sub(r"(вирт\w*|руб\w*|\$|₽)", "", t)
    t = t.replace(" ", "").replace(" ", "").replace("_", "")
    m = re.fullmatch(r"(\d+(?:[.,]\d+)*)([a-zа-я]*)", t)
    if not m:
        return None
    num, suf = m.groups()
    mult = 1
    if suf:
        # короткие суффиксы (к, кк, м…) — точно; слова (ляма, тысяч, млн…) — по началу. «5кг» — не 5000.
        for name, k in _MULT:
            if suf == name or (len(name) >= 3 and suf.startswith(name)):
                mult = k
                break
        else:
            return None
        try:
            val = float(num.replace(",", "."))
        except ValueError:
            return None
    else:  # без суффикса точки/запятые — разделители разрядов («1.500.000»)
        if any(len(g) != 3 for g in re.split(r"[.,]", num)[1:]):
            return None
        val = float(num.replace(",", "").replace(".", ""))
    n = int(round(val * mult))
    return n if 0 < n <= MAX_AMOUNT else None


def is_zero(s):
    """Явный ноль («0», «0к», «убрать», «нет») — а не непонятная сумма: у обоих parse_amount даёт None."""
    t = str(s).strip().lower()
    return t in ("-", "ноль", "нет", "убрать", "убери", "отключить", "выключить") or bool(re.fullmatch(r"0+([.,]0+)?\s*[a-zа-я]*", t))


_SUF = r"(?:ккк|kkk|млрд|кк|kk|млн|лям\w*|тыс\w*|тыщ\w*|к|k|м|m)"
_RANGE = re.compile(rf"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:-|–|—|до)\s*(\d+(?:[.,]\d+)?)\s*({_SUF})(?![а-яa-z])")


def find_amount(text):
    """Сумма в свободном тексте: «1.5кк, торг» → 1500000, «договорная» → None (для цены на рынке). Сначала — числа с «к/кк»,
    потом от четырёх знаков, потом любые: «2 машины по 50к» — это 50 000. «от 2 до 3кк» — от двух миллионов."""
    s, found = str(text or "").lower(), []
    if m := _RANGE.search(s):
        lo, hi = parse_amount(m[1] + m[3]), parse_amount(m[2] + m[3])
        return lo if lo and hi and lo <= hi else hi
    for m in re.finditer(rf"\d[\d\s., ]*\s*{_SUF}?(?![а-яa-z])", s):
        raw = m.group(0).strip(" .,")
        if n := parse_amount(raw):
            year = re.fullmatch(r"(?:19|20)\d\d", raw)  # «Elegy 2023 года» — не цена, если есть что-то ещё
            found.append((0 if re.search(r"[a-zа-я]$", raw) else 1 if n >= 1000 and not year else 2, n))
    return min(found, key=lambda x: x[0])[1] if found else None


def fmt_amount(n):
    return f"{int(n):,}".replace(",", " ") + " вирт"


# ─────────────────────────────── время ───────────────────────────────
WEEKDAYS = [  # основа (любой падеж) → номер дня недели, пн=0 … вс=6; «ё» уже заменена на «е»
    (r"понедельник\w*|пн", 0), (r"вторник\w*|вт", 1), (r"сред[аеуы]|ср", 2), (r"четверг\w*|чт", 3),
    (r"пятниц\w*|пт", 4), (r"суббот\w*|сб", 5), (r"воскресень\w*|вс", 6),
]
WEEKDAY_RX = [(re.compile(rf"(?<!\w)(?:{p})(?!\w)"), n) for p, n in WEEKDAYS]
NEXT_WEEK = re.compile(r"следующ\w*\s+(?:\w+\s+)?(?:понедельник|вторник|сред|четверг|пятниц|суббот|воскресень|"
                       r"пн|вт|ср|чт|пт|сб|вс)|через\s+неделю")


def _weekday(s):
    for rx, n in WEEKDAY_RX:
        if rx.search(s):
            return n
    return None


_NUM = {"один": 1, "одну": 1, "пару": 2, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
        "восемь": 8, "девять": 9, "десять": 10, "одиннадцать": 11, "двенадцать": 12}
_N = r"(\d+|" + "|".join(_NUM) + ")"
_MONTHS = ["янв", "фев", "мар", "апр", "ма[йя]", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
_MONTH = (r"(янв(?:ар[ьяе])?|фев(?:рал[ьяе])?|мар(?:та?|те)?|апр(?:ел[ьяе])?|ма[йяе]|июн[ьяе]?|июл[ьяе]?|авг(?:уста?|усте)?|"
          r"сент?(?:ябр[ьяе])?|окт(?:ябр[ьяе])?|ноя(?:б|бр[ьяе])?|дек(?:абр[ьяе])?)\b\.?")
_IN = re.compile(rf"\bчерез\s+(?:{_N}\s*)?(минут\w*|мин|час\w*|ч|дн\w*|день|сут\w*|недел\w*|нед|месяц\w*|мес)\b\.?")
_HALF = re.compile(r"\bчерез\s+(полчаса|пол\s+часа|полтора\s+часа)\b")
_CLOCK = re.compile(r"(?<![\d.])([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?(?!\d)(?:\s*(?:часов|часа|час|ч)\b\.?)?")
# «в 20-00», «сегодня 20 00» — тоже время, но только сразу после «в / к / на / завтра…» и не «в 8-10 человек»
_CLOCK_LOOSE = re.compile(r"(?<!\w)(?:в|к|на|сегодня|завтра|послезавтра)\s+(?:в\s+)?([01]?\d|2[0-3])[- ]([0-5][05])"
                          r"(?![\d.:/-])(?!\s*(?:чел|мин|игрок|машин))(?:\s*(?:часов|часа|час|ч)\b\.?)?")
_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?:t(?=\d)|(?!\d))")
_DATE = re.compile(r"(?<!\d)(\d{1,2})([./])(\d{1,2})(?:[./](\d{2,4}))?(?!\d)")
_DATE_WORD = re.compile(rf"(?<!\d)(\d{{1,2}})(?:-?го)?\s+{_MONTH}(?:\s+(\d{{4}})(?:\s*г(?:ода|од)?\b\.?)?)?")
_DATE_DAY = re.compile(r"(?<!\d)(\d{1,2})(?:-?го(?:\s+числа)?|\s+числа)\b")
_PART = r"(утра|утром|дня|днем|вечера|вечером|ночи|ночью)"
_HOUR = re.compile(rf"\b(?:(?:в|к|с)\s+{_N}(?:\s*(?:часов|часа|час|ч)\b\.?)?(?:\s+{_PART})?|{_N}\s+(?:часов\s+|часа\s+)?{_PART})(?!\w)")
_TILL = re.compile(r"^\s*(?:[-–—]|до)\s*(?:[01]?\d|2[0-3])(?:[:.-][0-5]\d)?(?!\d)")  # «20:00–22:00»: нам нужно начало
# что осталось неразобранным и похоже на дату или время — повод переспросить, а не взять остальное
_SUSPECT = re.compile(rf"\d|\bчерез\b|\b{_MONTH}|\b(?:сегодня|завтра|послезавтра|вчера|позавчера)\b|недел|месяц|выходн|"
                      r"полчас|\bчас(?:а|ов|ик\w*)?\b|минут|полдень|полдня|полноч|половин|\bпол\w+ого\b|\bчисл[ао]\b|"
                      r"следующ|нов(?:ый|ом|ого)\s+год|\bназад\b|\bбез\s+(?:четверти|пят)")

# время ЧЧ:ММ уже есть: «на 2 часа», «за 10 минут», «сервер 5» ему не мешают. Мешают второе время, вторая дата, другой день
_ALSO = re.compile(rf"\bчерез\b|\b{_MONTH}|\d\s*(?:{'|'.join(_MONTHS)})\w*|\b(?:сегодня|завтра|послезавтра|вчера|позавчера)\b|"
                   r"недел|месяц|выходн|полдень|полдня|полноч|половин|\bпол(?!час)\w+ого\b|\bчисл[ао]\b|следующ|"
                   r"нов(?:ый|ом|ого)\s+год|\bназад\b|\bбез\s+(?:четверти|пят)|\bза\s+[\w ]{1,20}\s+до\b|"
                   r"\d[:./]\d|\d-(?:00|15|30|45)(?!\d)|\d{4}|"
                   # «или в 21», «и к 9»: второй час; «25 в 20:00»: число без месяца
                   r"\b(?:в|к|с|до|или|либо)\s+\d{1,2}(?=\s*(?:$|[|,;.)]|час|ч\b|утр|вечер|дня|ноч|или\b|и\s+\d))|"
                   r"(?:^|\|)[\s,(]*(?:на\s+)?\d{1,2}[\s,)]*(?:(?:в|к|на|с)\s+)?(?:\||$)")
_WD_DAY = re.compile(r"^\s*,?\s*(\d{1,2})(?=\s*,?\s*(?:(?:в|к|на|с)\s+)?(?:\||$))")  # «в понедельник 28 в 20:00»


def _num(raw, default=1):
    return default if raw is None else int(raw) if raw.isdigit() else _NUM[raw]


def _hour(h, part):
    """Час с учётом «утра / дня / вечера / ночи» → 0…24 (24 — полночь в конце дня) или None, если так не говорят."""
    if part is None:
        return h if h <= 23 else None
    if h > 12:
        return h if h <= 23 else None  # «20 вечера»
    if part.startswith("утр"):
        return h if 1 <= h <= 11 else None
    if part.startswith("дн"):
        return h if h in (10, 11, 12) else h + 12 if 1 <= h <= 6 else None
    if part.startswith("вечер"):
        return h + 12 if 3 <= h <= 11 else None
    return 24 if h == 12 else h + 12 if h >= 9 else h if h <= 5 else None


def parse_when(text, base=None, max_days=60, grace_min=0):
    """«20:00», «20.30», «в 9», «в 8 вечера», «в час ночи», «в полночь», «завтра 18:30», «послезавтра в 7», «25.11 19:00»,
    «31 декабря в 23:00», «5 числа в 19:00», «через 40 минут / 2 часа / 3 дня», «через неделю в 20:00», «суббота 21:00»,
    «в пятницу 20:00», «следующий понедельник 20:00» (время семьи, по умолчанию Москва) → datetime в UTC или None.
    grace_min — сколько минут «в прошлом» ещё считать этим временем (сбор, который только что начался);
    уже прошедшее сегодня время без «сегодня» — это завтра, прошедшая дата без года — следующий год.
    Осталось непонятое слово, похожее на дату или время («в выходные», второе время), — None: лучше переспросить. Но
    если ЧЧ:ММ названо, длительность и посторонние числа («на 2 часа», «сервер 5») не мешают."""
    s = " ".join(str(text or "").lower().replace("ё", "е").split())
    s = _ISO.sub(lambda m: f"{m[3]}.{m[2]}.{m[1]} ", s)  # «2026-12-25 20:00»
    base = (base or dt.datetime.now(dt.timezone.utc)).astimezone(MSK)
    grace = dt.timedelta(minutes=grace_min)

    def take(rx):
        """Найти и вырезать кусок фразы → match или None."""
        nonlocal s
        m = re.search(rx, s)
        if m:
            s = s[:m.start()] + " | " + s[m.end():]
        return m
    clock = wd_day = False  # время ЧЧ:ММ названо явно · число сказано при дне недели
    next_wd = bool(NEXT_WEEK.search(s)) and not re.search(r"через\s+неделю", s)
    # 1) «через …»
    ahead, exact = dt.timedelta(0), None  # на сколько дней вперёд · точный момент (минуты и часы)
    weeks = months = 0
    if m := take(_HALF):
        exact = base + dt.timedelta(minutes=90 if m.group(1).startswith("полтора") else 30)
    elif m := take(_IN):
        n, unit = _num(m.group(1)), m.group(2)
        if n > 10 ** 5:
            return None
        if unit.startswith("мин"):
            exact = base + dt.timedelta(minutes=n)
        elif unit.startswith("ч"):
            extra = take(r"\|\s*(?:и\s+)?(\d{1,3})\s*мин\w*")  # «через 1 час 20 минут»
            exact = base + dt.timedelta(hours=n, minutes=int(extra.group(1)) if extra else 0)
        elif unit.startswith("нед"):
            weeks = n
        elif unit.startswith("мес"):
            months = n
        else:
            ahead = dt.timedelta(days=n)
    # 2) время суток; «20.30» без другого времени — это время, а не дата
    tm, hh, mm = take(_CLOCK), None, 0
    if not tm and (tm := _CLOCK_LOOSE.search(s)):  # слово дня («завтра 20 00») оставляем — оно ещё нужно
        s = s[:tm.start(1)] + " | " + s[tm.end():]
    if tm:
        i = s.find(" | ", tm.start()) + 3
        clock = True
        if till := _TILL.match(s[i:]):
            s = s[:i] + s[i + till.end():]
    date = _DATE.search(s)
    if date and not tm and date.group(2) == "." and not date.group(4) and int(date.group(1)) <= 23 \
            and int(date.group(3)) <= 59 and len(date.group(3)) == 2 and not re.search(_HOUR, s[:date.start()] + s[date.end():]):
        tm, date = take(_DATE), None
        hh, mm = int(tm.group(1)), int(tm.group(3))
    elif tm:
        hh, mm = int(tm.group(1)), int(tm.group(2))
    # 3) дата
    day = None  # (год или None, месяц или None, число)
    if date:
        take(_DATE)
        y = date.group(4)
        day = ((int(y) + 2000 if len(y) == 2 else int(y)) if y else None, int(date.group(3)), int(date.group(1)))
    elif m := take(_DATE_WORD):
        mon = next(i for i, p in enumerate(_MONTHS, 1) if re.match(p if p != "ма[йя]" else "ма[йяе]", m.group(2)))
        day = (int(m.group(3)) if m.group(3) else None, mon, int(m.group(1)))
    elif m := take(_DATE_DAY):
        day = (None, None, int(m.group(1)))
    # 4) «в 9», «в 8 вечера», «в час ночи», «в полночь»
    part = None
    if hh is None:
        if m := take(r"\b(?:в\s+)?(полночь|полдень)\b"):
            hh = 24 if m.group(1) == "полночь" else 12
        elif m := take(r"\bв\s+час\s+(ночи|дня)\b"):
            hh = 1 if m.group(1) == "ночи" else 13
        elif m := take(_HOUR):
            hh, part = _num(m.group(1) or m.group(3)), m.group(2) or m.group(4)
            part = part or ((p := take(rf"\b{_PART}\b")) and p.group(1))  # «завтра вечером в 8»
            hh = _hour(hh, part)
            if hh is None:
                return None
    elif p := take(rf"\b{_PART}\b"):  # «8:30 вечера»
        part = p.group(1)
        hh = _hour(hh, part) if hh else hh
        if hh is None:
            return None
    # 5) день недели и «сегодня / завтра»
    words = [w for w in ("послезавтра", "завтра", "сегодня") if take(rf"\b{w}\b")]
    wd = _weekday(s)
    if wd is not None:
        for rx, n in WEEKDAY_RX:
            if n == wd and (m := take(rx)) and not day and (d := _WD_DAY.match(s[m.start() + 3:])):
                day = (None, None, int(d.group(1)))
                s = s[:m.start() + 3] + s[m.start() + 3 + d.end():]
                wd_day = True
    cal_week = bool(take(r"\bна\s+следующ\w*\s+недел\w*"))
    take(r"\bследующ\w*") if next_wd and wd is not None else None
    if (_ALSO if clock else _SUSPECT).search(s) or _weekday(s) is not None or len(words) > 1 or (cal_week and wd is None):
        return None
    if exact is not None:  # «через 2 часа» — остальное (день, время) противоречит
        if hh is not None or day or wd is not None or words:
            return None
        t = exact
    else:
        if hh is None:
            if not (ahead or weeks or months) or day or wd is not None or words:
                return None
            t = base
        else:
            t = base.replace(hour=hh % 24, minute=mm, second=0, microsecond=0) + dt.timedelta(days=hh // 24)
        try:
            if day:
                if ahead or weeks or months:
                    return None
                t = _on_date(day, hh, mm, base, grace)
                if wd_day and (t - dt.timedelta(days=hh // 24)).weekday() != wd:
                    return None  # «в понедельник 27», а 27-е — воскресенье
            elif wd is not None:
                if ahead or months or (words and (base + dt.timedelta(days=_DAY_WORDS[words[0]])).weekday() != wd):
                    return None
                delta = (wd - base.weekday()) % 7
                t += dt.timedelta(days=delta)
                if cal_week:  # «на следующей неделе в понедельник» — по календарю
                    t += dt.timedelta(days=wd - base.weekday() + 7 - delta)
                elif delta == 0 and t < base - grace:
                    t += dt.timedelta(days=7)  # «во вторник 9:00», а сегодня вторник и уже 21:00
                if next_wd or weeks:
                    t += dt.timedelta(days=7 * max(1, weeks))  # «следующую субботу», «через неделю в субботу»
            elif ahead or weeks or months:
                if words:
                    return None
                t += ahead + dt.timedelta(days=7 * weeks)
                if months:
                    y, mo = divmod(t.month - 1 + months, 12)
                    t = t.replace(year=t.year + y, month=mo + 1)
            else:
                shift = _DAY_WORDS[words[0]] if words else 0
                t += dt.timedelta(days=shift)
                if not shift and t < base - grace and (not words or (part or "").startswith("ноч")):
                    t += dt.timedelta(days=1)  # «в 20:00», а уже 21:00 — значит завтра; «сегодня в 2 ночи» — тоже
        except (ValueError, OverflowError):
            return None
    if t < base - grace or t - base > dt.timedelta(days=max_days):
        return None
    return t.astimezone(dt.timezone.utc)


_DAY_WORDS = {"сегодня": 0, "завтра": 1, "послезавтра": 2}


def _on_date(day, hh, mm, base, grace):
    """Дата (год и месяц могут быть не названы — ближайшая будущая) + время → datetime МСК. Нет такой даты — ValueError."""
    y, mo, d = day
    tail = dt.timedelta(days=hh // 24)  # «31 декабря в полночь» — конец этого дня

    def make(year, month):
        return dt.datetime(year, month, d, hh % 24, mm, tzinfo=MSK) + tail
    if mo is None:  # «5 числа»: этот месяц или ближайший, где такое число есть
        for i in range(12):
            k = base.month - 1 + i
            try:
                t = make(base.year + k // 12, k % 12 + 1)
            except ValueError:
                continue
            if t >= base - grace:
                return t
        raise ValueError(d)
    t = make(y or base.year, mo)
    return make(t.year + 1, mo) if y is None and t < base - grace else t


# ─────────────────────────────── срок (отпуск и т.п.) ───────────────────────────────
FOREVER_DAYS = 3650  # «бессрочно / до возвращения» — 10 лет, снимается вручную («вернулся»)
_UNITS = [(re.compile(p), n) for p, n in ((r"д|дн|ден[ьё]к|день|дня|дней|сут\w*", 1), (r"нед\w*", 7), (r"мес\w*", 30),
                                          (r"год|года|году|годик|лет", 365))]
# числа словами в сроке: «две недели», «около двух недель», «полтора месяца», «двадцать пять дней»
_COUNT = {**_NUM, "одна": 1, "одно": 1, "одного": 1, "двух": 2, "пара": 2, "пары": 2, "трех": 3, "четырех": 4, "пяти": 5, "шести": 6,
          "семи": 7, "восьми": 8, "девяти": 9, "десяти": 10, "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16,
          "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19, "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
          "шестьдесят": 60, "девяносто": 90, "сто": 100, "полтора": 1.5, "полторы": 1.5, "пол": 0.5}
_FULL = re.compile(r"рабоч|календарн|полн|цел")  # «7 рабочих дней»


def _duration(s):
    """«2 недели», «три месяца», «1.5 месяца», «год и 2 месяца» → дней или None («несколько дней» — не срок)."""
    total, n, was = 0.0, None, False
    for w in re.findall(r"\d+(?:[.,]\d+)?|[а-яa-z]+", s):
        if w[0].isdigit():
            n = float(w.replace(",", "."))
            continue
        if w in _COUNT:
            n = n + _COUNT[w] if n and n >= 20 and _COUNT[w] < 10 else _COUNT[w]  # «двадцать пять»
            continue
        half = w.startswith("пол") and len(w) > 5  # «полмесяца», «полгода»
        k = next((k for rx, k in _UNITS if rx.fullmatch(w[3:] if half else w)), None)
        if k:
            if n is not None and n < 0:
                return None
            total, n, was = total + k * (0.5 if half else 1 if n is None else n), None, True
        elif w in ("несколько", "много", "неск"):
            n = -1.0
        elif not _FULL.match(w):
            n = None
    return max(1, round(total)) if was and total > 0 else None


# ─────────────────────────────── через сколько (перерыв контракта) ───────────────────────────────
_NOW = {"сейчас", "уже", "сразу", "можно", "уже можно", "можно сейчас", "можно уже", "прямо сейчас", "готово", "без перерыва"}
_LEAD = re.compile(r"^(?:(?:еще|осталось|через|где то|примерно|около|ровно|на)\s+)+")
_TIMER = re.compile(r"(\d{1,2})[:.]([0-5]\d)")
_SPAN = re.compile(r"(?:(?:(?P<h>\d+(?:\.\d+)?) )?(?P<hu>час(?:а|ов|ик|ика|иков)?|ч))?"
                   r"(?:(?:^| )(?:и )?(?P<m>\d+(?:\.\d+)?)(?P<mu> (?:минут[ауы]?|минуток|мин|м))?)?")


def parse_span(text):
    """Сколько времени: «3 часа 20 минут», «3ч 20м», «3:20», «40», «1.5 часа», «полтора часа», «0», «сейчас» → секунды; не понял — None.
    Голое число — минуты, но от десяти: «3» — это и часы, и минуты. «21:30» — скорее время на часах, тоже None."""
    s = " ".join(str(text or "").lower().replace("ё", "е").split()).strip(" .!")
    s = _LEAD.sub("", s)
    if s in _NOW or re.fullmatch(r"0+(?:\s*(?:час\w*|ч|минут\w*|мин|м))?", s) or s == "ноль":
        return 0
    if m := re.fullmatch(r"(\d{1,2}):([0-5]\d):([0-5]\d)", s):  # так показывает таймер
        return int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3])
    if m := _TIMER.fullmatch(s):
        return int(m[1]) * 3600 + int(m[2]) * 60 if int(m[1]) <= 8 else None
    s = re.sub(r"\bполчас(?:а|ика|ик)\b", "30 мин", s.replace(",", ".") if re.search(r"\d,\d", s) else s)
    s = re.sub(r"(\d+) с половиной\b", r"\1.5", s)
    out, tens = [], False
    for w in re.findall(r"\d+(?:\.\d+)?|[а-я]+|[^\s.,]", s):  # числа словами — цифрами: «двадцать пять»
        n = _COUNT.get(w)
        if n is None:
            out.append(w)
        elif tens and n < 10:
            out[-1] = str(int(out[-1]) + n)
        else:
            out.append(str(n))
        tens = n is not None and n >= 20
    m = _SPAN.fullmatch(" ".join(out))
    if not m or not (m["hu"] or m["m"]) or not m["hu"] and not m["mu"] and ("." in m["m"] or int(m["m"]) < 10):
        return None
    return round(float(m["h"] or 1) * 3600 if m["hu"] else 0) + round(float(m["m"] or 0) * 60)


def parse_left(text, base=None):
    """Через сколько: как parse_span, а ещё время на часах — «в 21:30», «завтра в 9:00» (прошло меньше часа назад — уже можно).
    → секунды от base (0 — сейчас) или None."""
    s = " ".join(str(text or "").lower().replace("ё", "е").split()).strip(" .!")
    if (sec := parse_span(s)) is not None:
        return sec
    if not re.search(r"(?:^|\s)(?:в|к|до|во)\s", s):
        return None
    base = base or dt.datetime.now(dt.timezone.utc)
    at = parse_when(s, base, grace_min=60)
    return max(0, round((at - base).total_seconds())) if at else None


_DOTTED = re.compile(r"(?<![\d.,])(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?!\d)")
_UNIT_NEXT = re.compile(r"\s*(?:нед|мес|год|лет|дн|сут)")
_TO = r"(?:\s*[-–—]\s*|\s*,?\s+(?:по|до)\s+)"  # «с 25 декабря по 8 января», «25.12-08.01»
_FROM = re.compile(r"(?<![а-яa-z\d])[сc]о?\s+(?=\S)")
_BARE = re.compile(rf"(?<![\w.,])(?:{_DOTTED.pattern}|{_DATE_WORD.pattern}|\d{{1,2}}(?=\s*[-–—]\s*\d{{1,2}}\s+{_MONTH}))"
                   rf"(?={_TO}\d|\s+на\s)")  # начало без «с»: «28 декабря на неделю», «25-28 декабря»


def _start_day(t, local):
    """Начало срока в начале строки t: «28 декабря», «28.12», «завтра», «понедельника», «5 числа» → (дата, год назван?, остаток) или None."""
    if (m := _DOTTED.match(t)) and (m[3] or not _UNIT_NEXT.match(t[m.end():])) or (m := _DATE_WORD.match(t)):
        day = _until_day(m[0], local)
        return day and (day, bool(m[3]), t[m.end():])
    if m := re.match(r"(сегодня|завтра|послезавтра)(?:шн\w+(?:\s+дня)?)?(?![а-я])", t):
        return local.date() + dt.timedelta(days=_DAY_WORDS[m[1]]), True, t[m.end():]
    if m := re.match(r"следующей\s+недели", t):
        return local.date() + dt.timedelta(days=7 - local.weekday()), True, t[m.end():]
    if m := re.match(rf"(?:конца\s+(?:недели|месяца|года|{_MONTH})|нов\w+\s+года)", t):
        day = _until_day("до " + m[0], local)
        return day and (day, True, t[m.end():])
    if (m := re.match(r"(следующ\w+\s+)?([а-я]+)", t)) and (wd := _weekday(m[2])) is not None:
        days = (wd - local.weekday()) % 7
        return local.date() + dt.timedelta(days=(days or 7) if m[1] else days), True, t[m.end():]
    if (m := re.match(r"(\d{1,2})(?:-?(?:го|е|ое))?(?:\s+числа)?", t)) and (
            m[0] != m[1] or re.match(rf"{_TO}\d|\s+на\s|\s*$", t[m.end():])):
        day = _until_day("до " + m[1], local)
        return day and (day, True, t[m.end():])
    return None


def _from_day(s, local):
    """Срок с названным началом: «с 28 декабря на 10 дней», «на 2 недели с завтра», «с 25.12 по 08.01» → последний день. Начала в
    тексте нет — None, начало есть, а конца нет — False. Уже начавшийся отпуск («с 20-го», а сегодня 24-е) считаем от его начала."""
    for m in [*_FROM.finditer(s), *_BARE.finditer(s)]:
        bare = m.re is _BARE
        if bare and re.search(r"(?:^|\s)(?:до|по|к)\s*$", s[:m.start()]):
            continue
        got = _start_day(s[m.start() if bare else m.end():], local)
        if not got:
            continue
        day, exact, tail = got
        rest = s[:m.start()] + (" | " if s[:m.start()].strip() else " ") + tail
        starts = [day]
        if not exact and (day - local.date()).days > 300:  # ближайшая такая дата прошла недавно — отпуск уже идёт
            starts.insert(0, day - dt.timedelta(days=365 + ((day - dt.timedelta(days=365)).day != day.day)))
        for at in starts:
            if e := re.search(r"(?:(?<![а-я])(?:до|по)\s+|^\s*[-–—]\s*)(.+)", rest):
                to = "до " + re.sub(r"\s+(?:число|числа)\b", "", e[1])
                soon = re.match(r"до\s+(?:завтра|послезавтра|сегодня)\b", to)
                end = _until_day(to, local if soon else dt.datetime(at.year, at.month, at.day, tzinfo=MSK))
            else:
                n = _duration(rest)
                end = at + dt.timedelta(days=n) if n else _until_day(rest, dt.datetime(at.year, at.month, at.day, tzinfo=MSK))
            if end and end >= max(at, local.date()):
                return end
        if not bare:
            return False
    return None


def _until_day(s, local):
    """«до 15 марта», «до конца месяца», «до марта», «до 15 числа», «до понедельника», «до завтра» → дата или None."""
    def month(raw):
        return next(i for i, p in enumerate(_MONTHS, 1) if re.match(p if p != "ма[йя]" else "ма[йяе]", raw))

    def ahead(mo, d, y=None):
        day = dt.date(y or local.year, mo, d)
        return day.replace(year=day.year + 1) if y is None and day < local.date() else day

    def end_of(mo):
        first = ahead(mo % 12 + 1, 1)
        day = first - dt.timedelta(days=1)
        return day if day >= local.date() else first.replace(year=first.year + 1) - dt.timedelta(days=1)
    try:
        if (m := _DOTTED.search(s)) and (m[3] or not _UNIT_NEXT.match(s[m.end():])):  # «1.5 месяца» — срок, а не первое мая
            return ahead(int(m[2]), int(m[1]), (int(m[3]) + 2000 if len(m[3]) == 2 else int(m[3])) if m[3] else None)
        if m := _DATE_WORD.search(s):
            return ahead(month(m[2]), int(m[1]), int(m[3]) if m[3] else None)
        if m := re.search(rf"\bконца\s+{_MONTH}", s):
            return end_of(month(m[1]))
        if m := re.search(r"\bконца\s+(недели|месяца|года)", s):
            return end_of(local.month) if m[1] == "месяца" else end_of(12) if m[1] == "года" else \
                local.date() + dt.timedelta(days=6 - local.weekday())
        if re.search(r"\bдо\s+нов\w+\s+год", s):
            return ahead(1, 1)
        if m := re.search(rf"\bдо\s+{_MONTH}", s):
            return ahead(month(m[1]), 1)
        if m := re.search(r"\bдо\s+(\d{1,2})(?:-?го)?(?:\s+числа)?\s*$", s):
            day = local.date().replace(day=1)
            for _ in range(12):
                try:
                    if (x := day.replace(day=int(m[1]))) >= local.date():
                        return x
                except ValueError:
                    pass
                day = (day + dt.timedelta(days=32)).replace(day=1)
    except ValueError:  # 31 февраля
        return None
    if m := re.search(r"\bдо\s+(завтра|послезавтра)\b", s):
        return local.date() + dt.timedelta(days=_DAY_WORDS[m[1]])
    if re.search(r"\bдо\b", s) and (wd := _weekday(s)) is not None:
        return local.date() + dt.timedelta(days=(wd - local.weekday()) % 7 or 7)
    return None


def parse_period(text, base=None, max_days=FOREVER_DAYS):
    """Срок до даты (конец дня МСК) → datetime UTC или None. Понимает: число дней (7), «2 недели», «3 месяца»,
    «год», «полгода», «до 15.03», «до 15.03.2027», «15.03.27», «бессрочно», «до возвращения», «армия»,
    числа словами («три месяца», «полтора месяца») и дни словами («до 15 марта», «до конца месяца», «до понедельника»),
    срок с началом («с 28 декабря на 10 дней», «с 25.12 по 08.01», «с завтра на неделю») и ISO-даты.
    Прошедшая дата без года — следующий год. Больше max_days — max_days."""
    base = base or dt.datetime.now(dt.timezone.utc)
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        days = int(text)
        return base + dt.timedelta(days=max(1, min(max_days, days))) if days > 0 else None
    s = " ".join(str(text or "").lower().replace("ё", "е").split())
    s = re.sub(r"(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)", r"\3.\2.\1", s)  # ISO: так дату любит писать ИИ
    if not s:
        return None
    if re.search(r"бессроч|до возвращ|пока не верн|неопредел|навсегда|арми|служб", s):
        return base + dt.timedelta(days=max_days)
    local = base.astimezone(MSK)
    day = _from_day(s, local)
    if day is False:
        return None
    if day := day or _until_day(s, local):
        end = dt.datetime(day.year, day.month, day.day, 23, 59, tzinfo=MSK).astimezone(dt.timezone.utc)
        return min(end, base + dt.timedelta(days=max_days)) if end > base else None
    if days := _duration(s):
        return base + dt.timedelta(days=min(max_days, days))
    m = re.fullmatch(r"\d+", s)
    if m:
        return base + dt.timedelta(days=max(1, min(max_days, int(s))))
    return None
