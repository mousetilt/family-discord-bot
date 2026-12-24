# -*- coding: utf-8 -*-
"""Юридические разборщики (чистые функции, есть тесты): сокращения в вопросе, ссылки на статьи/пункты, проверка
цитат по реальной базе, разница законов «по статьям», шаблоны документов для форума «Арбатского»."""
import re

# сокращения, которыми пишут на форуме → слова, по которым их найдёт поиск по базе
ABBR = {
    "ук": "уголовный кодекс", "упк": "уголовно-процессуальный кодекс", "коап": "административных правонарушениях",
    "кап": "административных правонарушениях", "тк": "трудовой кодекс", "пдд": "правила дорожного движения",
    "гк": "гражданский кодекс", "фз": "федеральный закон", "фкз": "федеральный конституционный закон",
    "вс": "верховный суд", "кс": "конституционный суд", "ас": "апелляционный суд", "ск": "следственный комитет",
    "фсо": "федеральной службе охраны", "фсб": "федеральной службе безопасности", "мвд": "полиции",
    "гп": "генеральной прокуратуре", "дм": "dm deathmatch убийство без причины", "рк": "revenge kill",
    "пг": "powergaming", "мг": "metagaming", "нрп": "nonrp", "ро": "",
}
CODES = {  # код в ссылке → (что должно быть в названии документа, чего быть не должно)
    "ук": (("уголовн",), ("процесс",)), "упк": (("процесс",), ()), "коап": (("административ",), ()),
    "кап": (("административ",), ()), "тк": (("трудов",), ()), "пдд": (("дорожн",), ()), "гк": (("граждан",), ()),
    "конституци": (("конституци",), ("закон",)),
}
_KODEX = r"\w*\s+кодекс\w{0,3}"
FULL_CODES = (  # полное название в любом падеже → код
    (r"уголовно[- ]процессуальн" + _KODEX, "упк"), (r"уголовн" + _KODEX, "ук"), (r"административн" + _KODEX, "коап"),
    (r"кодекс\w{0,3}\s+(?:РО\s+)?об\s+административн\w+(?:\s+правонарушени\w+)?", "коап"), (r"трудов" + _KODEX, "тк"),
    (r"гражданск" + _KODEX, "гк"), (r"правил\w{0,3}\s+дорожн\w+(?:\s+движени\w+)?", "пдд"), (r"конституци\w*", "конституци"))
CODE_RX = "(?P<code>УК|УПК|КоАП|КАП|ТК|ПДД|ГК|" + "|".join(rx for rx, _ in FULL_CODES) + ")"
NO_CODE = "этого документа в базе нет, проверить не могу"
NO_SURE = "по названиям не понял, есть ли этот документ в базе, — проверь сам"
NOT_LAW = ("practice", "forms")  # в жалобах и бланках чужие ссылки — они ничего не доказывают
CITE = re.compile(
    r"(?:(?:ч\.|часть|части|частью)\s*\d+\s*)?"
    r"(?P<kind>ст\.|стать[яиеюй]|статьей|статьёй|п\.|пункт[а-я]*|пп\.)\s*(?P<num>\d+(?:\.\d+)*)(?!\d)"
    rf"(?:\s*(?:ч\.\s*\d+\s*)?(?:РО\s*)?{CODE_RX}\b)?", re.I)


def norm(s):
    return str(s or "").replace("ё", "е").replace("Ё", "Е")


# темы, которые в законах сервера называются иначе: (как спрашивают, чем искать в базе, подсказка юристу)
TOPICS = (
    (re.compile(r"миранд|зачит\w*\s+(?:\w+\s+)?прав|прав\w*\s+(?:при\s+)?(?:задерж|арест)", re.I),
     "права задержанного разъяснить права задержание арест хранить молчание не свидетельствовать против себя адвокат "
     "защитник телефонный звонок причина основание задержания представиться удостоверение процессуальные действия",
     "ТЕМА — «правило Миранды» (зачитать права при задержании). В законах этого слова может не быть: ищи права "
     "задержанного и обязанности сотрудника при задержании. Есть — собери из них ТЕКСТ, который сотрудник зачитает "
     "вслух, ничего обязательного не пропусти, и перечисли порядок: представиться, назвать причину, зачитать права, "
     "спросить, понятны ли они, выполнить положенное (адвокат, звонок — если они есть в нормах). Нет в документах — всё "
     "равно дай текст, пометив «типовой для RP, точной нормы в базе нет»: «Вы задержаны по подозрению в … . Вы имеете "
     "право хранить молчание. Всё, что вы скажете, может быть использовано против вас в суде. Вы имеете право на "
     "адвоката; если его нет, он может быть предоставлен. Вам понятны ваши права?»"),
)


def topic_hints(q):
    """Подсказки юристу по темам вопроса (или пусто)."""
    return "\n".join(h for rx, _, h in TOPICS if rx.search(norm(q)))


def expand_query(q):
    """«ДМ по УК» → «ДМ по УК dm deathmatch … уголовный кодекс»: поиск по словам сокращений не понимает."""
    words = re.findall(r"[a-zа-яё]+", norm(q).lower())
    extra = [ABBR[w] for w in words if ABBR.get(w)] + [more for rx, more, _ in TOPICS if rx.search(norm(q))]
    return (q + " " + " ".join(extra)).strip() if extra else q


def citations(text):
    """Все ссылки на статьи/пункты: [{raw, kind: article|point, num, code}] (без повторов)."""
    out, seen = [], set()
    for m in CITE.finditer(norm(text)):
        kind = "article" if m.group("kind").lower().startswith("ст") else "point"
        code = (m.group("code") or "").lower()
        code = next((c for rx, c in FULL_CODES if re.fullmatch(rx, code, re.I)), code)
        key = (kind, m.group("num"), code)
        if key in seen:
            continue
        seen.add(key)
        out.append({"raw": m.group(0).strip(), "kind": kind, "num": m.group("num"), "code": code})
    return out


def _short(code, text):
    """Аббревиатура отдельным словом: «УК РО», «ук_ро», «УК-2026»; «УПК» и «Наука» — не «УК». КАП и КоАП — одно и то же."""
    names = "коап|кап" if code in ("коап", "кап") else re.escape(code)
    return code != "конституци" and bool(re.search(rf"(?<![а-яa-z])(?:{names})(?![а-яa-z])", text))


def _names(code, text):
    """Названо ли в тексте (norm, строчными) то, что скрывается за кодом: аббревиатура или полное название."""
    full = "коап" if code == "кап" else code
    return _short(code, text) or any(c == full and re.search(rx, text, re.I) for rx, c in FULL_CODES)


def title_fits(code, title):
    """Подходит ли документ под код из ссылки («УК» — уголовный кодекс, но не уголовно-процессуальный)."""
    if code not in CODES:
        return True
    want, bad = CODES[code]
    t = norm(title).lower()
    if _short(code, t):
        return True
    return any(w in t for w in want) and not any(b in t for b in bad)


def _docs_for(code, docs):
    """Где искать ссылку: документ этого кода, без кода — вся база (без жалоб и бланков)."""
    return [d for d in docs if d.get("category") not in NOT_LAW and title_fits(code, d.get("title") or "")]


def _unnamed(docs):
    """Документы, по названию которых не понять, какой это кодекс."""
    return [d for d in docs if d.get("category") not in NOT_LAW and not any(title_fits(c, d.get("title") or "") for c in CODES)]


def _headings(d):
    """Строки, похожие на заголовок документа (через перевод строки): короткие, без «статья …» и без точки в конце."""
    lines = (x.strip().lower() for x in norm(d.get("content") or d.get("text") or "").splitlines() if len(x) <= 80)
    return "\n".join(x for x in lines if x and not re.match(r"ст(?:\.|ать)|\d|п\.", x) and not x.endswith((".", ";", ",")))


def exists(c, docs):
    """Есть ли статья/пункт в базе. «ст. 12» засчитываем и при «Статья 12.1» (часть нумерации)."""
    n = re.escape(c["num"])
    pats = [rf"(?:стать[яи]|ст\.)\s*{n}(?!\d)", rf"(?m)^\s*{n}(?:\.(?!\d)|\s|\)|$)"]
    if c["kind"] == "point":
        pats += [rf"(?:п\.|пункт\w*)\s*{n}(?!\d)", rf"(?m)^\s*{n}\.\d"]
    rx = [re.compile(p, re.I) for p in pats]
    return any(r.search(norm(d.get("content") or d.get("text") or "")) for d in _docs_for(c["code"], docs) for r in rx)


def verify(text, docs):
    """Самопроверка ответа юриста: ссылки, которых нет в базе (или нет самого кодекса), помечаются ⚠️. → (текст, [непроверенные raw]).
    Кодекс не нашёлся по названию — ищем документ с непонятным названием, внутри которого есть его заголовок («Законы сервера»
    одним файлом). «Этого документа в базе нет» — только если такой статьи нет и в прочих документах с непонятным названием."""
    missing, unnamed = [], None
    for c in citations(text):
        if exists(c, docs):
            continue
        note = ""
        if not _docs_for(c["code"], docs):
            if unnamed is None:
                unnamed = [(d, _headings(d)) for d in _unnamed(docs)]
            mine = [d for d, h in unnamed if _names(c["code"], h)]
            here = exists({**c, "code": ""}, mine or [d for d, _ in unnamed])
            if mine and here:
                continue
            note = "" if mine else f" ({NO_SURE if here else NO_CODE})"
        missing.append((c["raw"], note))
    out = text
    for raw, _ in missing:  # raw найден в тексте с «е» вместо «ё» — ищем в исходном с любой из двух
        pat = re.escape(raw).replace("е", "[её]").replace("Е", "[ЕЁ]")
        out = re.sub(rf"(?<![\w.]){pat}(?![\d])", lambda m: m.group(0) + " ⚠️", out)
    return out, [raw + note for raw, note in missing]


def asked_refs(q):
    """Номера статей/пунктов, о которых прямо спросили («что за ст. 12.3 УК») — такие куски идут ИИ первыми."""
    return citations(q)


ART_HEAD = re.compile(r"(?im)^\s*стать[яи]\s+(\d+(?:\.\d+)*)")
POINT_HEAD = re.compile(r"(?m)^\s*(\d+(?:\.\d+)+)\.?\s")


def article_map(text):
    """Текст закона → {номер статьи/пункта: текст}. Статей нет — режем по пунктам «1.2.»."""
    t = norm(text)
    heads = list(ART_HEAD.finditer(t)) or list(POINT_HEAD.finditer(t))
    out = {}
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(t)
        body = " ".join(t[m.start():end].split())
        out.setdefault(m.group(1), body)
    return out


def _nat(n):
    return [int(x) for x in n.split(".") if x.isdigit()]


def diff_articles(old, new):
    """Что поменялось в законе: (добавлены, удалены, изменены) — списки номеров по порядку."""
    a, b = article_map(old), article_map(new)
    added = sorted((k for k in b if k not in a), key=_nat)
    removed = sorted((k for k in a if k not in b), key=_nat)
    changed = sorted((k for k in b if k in a and a[k] != b[k]), key=_nat)
    return added, removed, changed


def diff_line(title, old, new):
    added, removed, changed = diff_articles(old, new)
    parts = []
    for label, xs in (("изменены", changed), ("добавлены", added), ("удалены", removed)):
        if xs:
            parts.append(f"{label}: " + ", ".join(xs[:12]) + (f" и ещё {len(xs) - 12}" if len(xs) > 12 else ""))
    return f"«{title}» — " + ("; ".join(parts) if parts else "текст поправлен (без смены номеров статей)")


def _head(body, n=70):
    """«Статья 12.5. Незаконная охота …» → коротко, для списка изменений."""
    body = " ".join(str(body or "").split())
    return body[:n] + ("…" if len(body) > n else "")


def _lines(text):
    """Значимые строки (короткие «12:00», «Ответить», счётчики — шум страницы, не меняют смысл)."""
    return [" ".join(x.split()) for x in norm(text).splitlines() if len(x.strip()) > 25]


def change_report(old, new, limit=6):
    """Что поменялось в документе для людей: [строки] или [] (по смыслу ничего). Есть статьи/пункты — по ним
    (появились · пропали · изменены, с заголовками), нет — по строкам текста (что добавлено и что убрано)."""
    a, b = article_map(old or ""), article_map(new or "")
    out = []
    if a or b:
        added = sorted((k for k in b if k not in a), key=_nat)
        removed = sorted((k for k in a if k not in b), key=_nat)
        changed = sorted((k for k in b if k in a and a[k] != b[k]), key=_nat)
        for sign, label, keys, src in (("➕", "появилось", added, b), ("➖", "пропало", removed, a),
                                       ("✏️", "изменено", changed, b)):
            if not keys:
                continue
            shown = "; ".join(_head(src[k]) for k in keys[:limit])
            more = f" … и ещё {len(keys) - limit}" if len(keys) > limit else ""
            out.append(f"{sign} {label} ({len(keys)}): {shown}{more}")
        if out:
            return out
    lo, ln = _lines(old or ""), _lines(new or "")
    so, sn = set(lo), set(ln)
    plus = [x for x in ln if x not in so]
    minus = [x for x in lo if x not in sn]
    for sign, label, xs in (("➕", "появилось", plus), ("➖", "пропало", minus)):
        if xs:
            shown = "; ".join(f"«{_head(x, 90)}»" for x in xs[:min(limit, 3)])
            more = f" … и ещё {len(xs) - 3} строк" if len(xs) > 3 else ""
            out.append(f"{sign} {label}: {shown}{more}")
    return out


# ---------- шаблоны документов ----------
_HEAD = ("Кому: {to}\nОт: [Имя Фамилия], static [заполнить], [организация и должность — если есть]\n"
         "Связь: Discord [заполнить], телефон в игре [заполнить]\n")
_TAIL = ("\nПриложения (доказательства): [ссылки на видео/скриншоты с датой и временем — заполнить]\n"
         "Дата: [ДД.ММ.ГГГГ]\nПодпись: [Имя Фамилия]")
TEMPLATES = {
    "supreme": ("Исковое заявление в Верховный суд", _HEAD.format(to="Верховный суд") +
                "Ответчик: [Имя Фамилия], static [заполнить], [должность]\n\nИСКОВОЕ ЗАЯВЛЕНИЕ\n\n"
                "1. Обстоятельства дела: [что, где, когда — по порядку]\n2. Нарушенные нормы: [статьи и пункты]\n"
                "3. Почему дело подсудно Верховному суду: [заполнить]\n4. Исковые требования: [что просите]\n"
                "5. Ходатайства: [о вызове свидетелей, истребовании доказательств — если нужно]" + _TAIL),
    "appeal": ("Апелляционная жалоба", _HEAD.format(to="Апелляционный суд") +
               "Обжалуемое решение: [суд, номер дела, дата решения, ссылка]\n\nАПЕЛЛЯЦИОННАЯ ЖАЛОБА\n\n"
               "1. Решение суда первой инстанции: [кратко]\n2. С чем не согласен и почему: [ошибки в фактах/нормах]\n"
               "3. Нормы, нарушенные судом: [статьи]\n4. Требования: [отменить/изменить решение, принять новое]\n"
               "5. Срок подачи соблюдён: [дата решения → дата жалобы]" + _TAIL),
    "constitutional": ("Обращение в Конституционный суд", _HEAD.format(to="Конституционный суд") +
                       "\nОБРАЩЕНИЕ (ЖАЛОБА) О ПРОВЕРКЕ КОНСТИТУЦИОННОСТИ\n\n"
                       "1. Оспариваемый акт/действие: [закон, указ, статья — ссылка]\n"
                       "2. Какие статьи Конституции нарушены: [заполнить]\n3. Как это затронуло заявителя: [заполнить]\n"
                       "4. Требования: [признать не соответствующим Конституции]" + _TAIL),
    "district": ("Исковое заявление в Районный суд", _HEAD.format(to="Районный суд") +
                 "Ответчик: [Имя Фамилия], static [заполнить]\n\nИСКОВОЕ ЗАЯВЛЕНИЕ\n\n"
                 "1. Обстоятельства дела: [что, где, когда]\n2. Нарушенные нормы: [статьи]\n"
                 "3. Требования: [компенсация/наказание/обязать — конкретно, с суммами]\n"
                 "4. Ходатайства: [если нужно]" + _TAIL),
    "prosecutor": ("Обращение в прокуратуру", _HEAD.format(to="Генеральная прокуратура") +
                   "\nОБРАЩЕНИЕ (ЗАЯВЛЕНИЕ О ПРОВЕРКЕ)\n\n"
                   "1. В отношении кого: [Имя Фамилия, static, организация, должность]\n"
                   "2. Что произошло: [факты с датой и временем]\n3. Какие нормы нарушены: [статьи]\n"
                   "4. Прошу: [провести проверку, привлечь к ответственности, передать материалы в суд]" + _TAIL),
    "sk": ("Заявление в Следственный комитет", _HEAD.format(to="Следственный комитет") +
           "\nЗАЯВЛЕНИЕ О ПРЕСТУПЛЕНИИ\n\n1. Подозреваемый: [Имя Фамилия, static — если известен]\n"
           "2. Событие: [что, где, когда]\n3. Признаки состава: [статьи УК]\n"
           "4. Прошу: [возбудить уголовное дело, провести следственные действия]" + _TAIL),
    "motion": ("Ходатайство", _HEAD.format(to="[суд/прокуратура, номер дела]") +
               "\nХОДАТАЙСТВО\n\n1. По делу: [номер, ссылка на тему]\n"
               "2. Прошу: [вызвать свидетеля / приобщить доказательство / отложить заседание / отвод судьи]\n"
               "3. Обоснование: [почему это важно для дела, норма]" + _TAIL),
    "response": ("Отзыв на исковое заявление", _HEAD.format(to="[суд], дело №[заполнить]") +
                 "Истец: [Имя Фамилия]\n\nОТЗЫВ НА ИСКОВОЕ ЗАЯВЛЕНИЕ\n\n"
                 "1. С какими доводами истца не согласен: [по пунктам]\n2. Наша версия событий: [факты]\n"
                 "3. Нормы, на которые опираемся: [статьи]\n4. Доказательства защиты: [заполнить]\n"
                 "5. Прошу: [в иске отказать полностью/частично]" + _TAIL),
}
TEMPLATE_HINTS = [  # слово в просьбе → шаблон (первое совпадение)
    ("отзыв", "response"), ("ходатайств", "motion"), ("апелляц", "appeal"), ("конституцион", "constitutional"),
    ("прокурат", "prosecutor"), ("следствен", "sk"), (" ск", "sk"), ("верховн", "supreme"), (" вс", "supreme"),
    ("районн", "district"), ("иск", "district"),
]
# раздел форума → тип шаблона (для «реальных» форм из закреплённых тем)
SECTION_TEMPLATE = {1490: "supreme", 1492: "appeal", 1494: "constitutional", 1496: "district", 1486: "prosecutor"}


def pick_template(text):
    t = " " + norm(text).lower()
    for word, key in TEMPLATE_HINTS:
        if word in t:
            return key
    return None
