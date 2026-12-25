# -*- coding: utf-8 -*-
"""Форум «Россия Онлайн» (XenForo): вход аккаунтом семьи, список тем раздела, посты темы, поиск фамилии семьи.
Бот на форуме ТОЛЬКО читает. Сеть — через core.kb (одна сессия на клиента, браузерные заголовки, повторы при
анти-флуде) плюс своя пауза между любыми двумя запросами. Разбор и поиск фамилии — чистые функции (есть тесты)."""
import asyncio
import functools
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .kb import (FORUM_HOST, FetchBlocked, LoginRequired, _clean_block, _get, _headers, forum_turn, new_session, parse_thread,
                 stem)

BASE = "https://forum.russia.online"

# раздел форума (сервер «Арбатский») → (название, тип дела, статус тем в разделе)
SECTIONS = {
    1634: ("Жалобы на сотрудников госорганизаций", "жалоба", "pending"),
    1635: ("Жалобы на сотрудников госорганизаций · рассмотренные", "жалоба", "reviewed"),
    1513: ("Жалобы на игроков", "жалоба", "pending"),
    1514: ("Жалобы на игроков · рассмотренные", "жалоба", "reviewed"),
    1515: ("Жалобы на игроков · отклонённые", "жалоба", "rejected"),
    1517: ("Жалобы на лидеров фракций", "жалоба", "pending"),
    1518: ("Жалобы на лидеров фракций · рассмотренные", "жалоба", "reviewed"),
    1519: ("Жалобы на администрацию", "жалоба", "pending"),
    1520: ("Жалобы на администрацию · рассмотренные", "жалоба", "reviewed"),
    1490: ("Верховный суд", "иск", "pending"),
    1491: ("Верховный суд · рассмотренные", "иск", "reviewed"),
    1492: ("Апелляционный суд", "апелляция", "pending"),
    1493: ("Апелляционный суд · рассмотренные", "апелляция", "reviewed"),
    1494: ("Конституционный суд", "иск", "pending"),
    1495: ("Конституционный суд · рассмотренные", "иск", "reviewed"),
    1496: ("Районный суд", "иск", "pending"),
    1497: ("Районный суд · рассмотренные", "иск", "reviewed"),
    1486: ("Министерство юстиции / прокуратура", "прокуратура", "pending"),
    1487: ("Министерство юстиции / прокуратура · рассмотренные", "прокуратура", "reviewed"),
}
LAW_SECTIONS = {1471: "", 1474: "Указ: "}  # «Законодательная база» и указы → база юриста (раздел laws), приставка к названию
STATUS = {"pending": "🟡 на рассмотрении", "reviewed": "🟢 рассмотрено", "rejected": "⚫ отклонено",
          "closed": "🔒 закрыто"}
KIND_ICON = {"жалоба": "📝", "иск": "⚖️", "апелляция": "🔁", "прокуратура": "🏛"}


class LoginError(Exception):
    """Не удалось войти на форум (неверные данные, двухфакторка, капча) — без смены данных не повторяем."""


class NotNow(ConnectionError):
    """Форум не впустил, но данные ни при чём (техработы, перегрузка, страница без формы входа) — попробуем в следующий раз."""


class Stopped(LoginError):
    """Аккаунт отключили или сменили, пока шла проверка: этим клиентом больше не ходим."""


# ---------- разбор страниц ----------
def thread_id(href):
    """Номер темы нашего форума: относительная ссылка или forum.russia.online. Чужой сайт — None (там тема 12345 — другая)."""
    try:
        host = urlsplit(str(href or "")).hostname
    except ValueError:
        return None
    if host and host not in (FORUM_HOST, "www." + FORUM_HOST):
        return None
    m = re.search(r"/threads/(?:[^/?#]*\.)?(\d+)(?:/|$|\?|#)", href or "")
    return int(m.group(1)) if m else None


def thread_url(tid):
    return f"{BASE}/threads/{tid}/"


def _ts(el):
    try:
        return int(el.get("data-timestamp")) if el is not None else 0
    except (TypeError, ValueError):
        return 0


def parse_forum_list(html):
    """Страница раздела → [{id, title, url, author, start_ts, last_ts, prefix, locked}]."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for it in soup.select(".structItem--thread"):
        links = [a for a in it.select(".structItem-title a") if thread_id(a.get("href"))]
        if not links:
            continue
        a = links[-1]  # первая ссылка бывает префиксом («Рассмотрено»), заголовок — последняя
        tid = thread_id(a["href"])
        start = it.select_one(".structItem-startDate time[data-timestamp]") or \
            it.select_one(".structItem-startDate [data-timestamp]")
        latest = it.select_one(".structItem-latestDate[data-timestamp]") or \
            it.select_one(".structItem-latestDate [data-timestamp]")
        out.append({
            "id": tid, "title": a.get_text(" ", strip=True), "url": thread_url(tid),
            "author": it.get("data-author") or "", "start_ts": _ts(start), "last_ts": _ts(latest) or _ts(start),
            "prefix": " ".join(x.get_text(" ", strip=True) for x in it.select(".structItem-title .label")),
            "locked": bool(it.select_one(".structItem-status--locked")),
            "sticky": "structItem--sticky" in (it.get("class") or []) or "is-sticky" in (it.get("class") or [])
            or bool(it.find_parent(class_="structItemContainer-group--sticky")),
        })
    return out


def parse_thread_page(html):
    """Страница темы → (meta {title, prefix, forum_id, locked, pages}, [{id, author, ts, text}])."""
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.select_one("h1.p-title-value")
    prefix = " ".join(x.get_text(" ", strip=True) for x in h1.select(".label")) if h1 else ""
    forum_id = None
    for a in soup.select(".p-breadcrumbs a[href*='/forums/']"):
        m = re.search(r"/forums/(?:[^/]*\.)?(\d+)/", a.get("href") or "")
        if m:
            forum_id = int(m.group(1))  # последняя крошка — раздел, где тема лежит сейчас
    pages = 1
    for a in soup.select(".pageNav-main a"):
        t = a.get_text(strip=True)
        if t.isdigit():
            pages = max(pages, int(t))
    locked = bool(soup.select_one(".blockStatus--locked")) or "Тема закрыта" in soup.get_text(" ", strip=True)[:20000]
    posts = []
    for art in soup.select("article.message--post") or soup.select("article.message"):
        pid = re.search(r"(\d+)", art.get("data-content") or art.get("id") or "")
        body = art.select_one(".message-body .bbWrapper") or art.select_one(".bbWrapper")
        t = art.select_one(".message-attribution-main time[data-timestamp]") or art.select_one("time[data-timestamp]")
        posts.append({"id": int(pid.group(1)) if pid else 0, "author": art.get("data-author") or "",
                      "ts": _ts(t), "text": _clean_block(body) if body else ""})
    title = h1.get_text(" ", strip=True) if h1 else (soup.title.get_text(strip=True) if soup.title else "")
    if prefix and title.startswith(prefix):
        title = title[len(prefix):].strip()
    return {"title": title, "prefix": prefix, "forum_id": forum_id, "locked": locked, "pages": pages}, posts


def status_from(forum_id, prefix="", locked=False):
    """Статус дела: раздел «рассмотренные/отклонённые» главнее, потом префикс темы, потом замок."""
    sec = SECTIONS.get(forum_id, ("", "", "pending"))[2]
    if sec != "pending":
        return sec
    p = (prefix or "").lower()
    if "отклон" in p or "отказ" in p:
        return "rejected"
    if any(w in p for w in ("рассмотрено", "решено", "одобрено", "удовлетвор")):
        return "reviewed"
    if locked or "закрыт" in p:
        return "closed"
    return "pending"


# ---------- кого ищем ----------
def norm(s):
    """ё→е, «_»→пробел, лишние пробелы — но строки сохраняем («Ответчик: …» разбирается построчно)."""
    s = str(s or "").replace("ё", "е").replace("Ё", "Е").replace("_", " ")
    return "\n".join(" ".join(ln.split()) for ln in s.splitlines() if ln.strip())


LAT1 = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k",
        "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h",
        "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "iu", "я": "ia"}


def lat_key(word):
    """Грубый ключ для сравнения имени кириллицей и латиницей: Феликс/Felix → «feli», Ваня/Vanya → «vani»."""
    w = "".join(LAT1.get(ch, ch) for ch in word.lower())
    return w.replace("y", "i").replace("j", "i").replace("ks", "x").replace("kh", "h")[:4]


TRANSLIT = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "(?:y|i|j)",
            "к": "[kc]", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
            "ф": "f", "х": "(?:h|kh)", "ц": "(?:c|ts)", "ч": "ch", "ш": "sh", "щ": "(?:sch|shch)", "ъ": "", "ы": "y",
            "ь": "", "э": "e", "ю": "(?:yu|iu|ju)", "я": "(?:ya|ia|ja)"}


def surname_stem(family_name):
    """Семья во множественном числе → фамилия: «Ульяновы» → «Ульянов», «Ковальские» → «Ковальский», «Чёрные» → «Черный».
    «Шелби», «Корлеоне» — как есть; где не понять («Новики», «Монтекки») — оба варианта через запятую."""
    w = norm(family_name).split()
    w = w[-1] if w else ""
    if len(w) <= 4:
        return w
    if re.search(r"[сц]кие$|[гкхжшщ]ие$|[бвдзлмнпрстф]ые$", w):
        return w[:-1] + "й"
    if w.endswith("ы"):
        return w[:-1]
    if re.search(r"[гкхжшчщ]и$", w):
        return f"{w[:-1]}, {w}"
    return f"{w[:-1]}ь, {w}" if w.endswith("ли") else w


_ADJ = "ий ый ой ая ого ому им ым ом ую ей ие ые их ых ими ыми".split()
_ADJ_LAT = "(?:y|iy|ii|yi|i|aya|aia|aja|oy|oi|ogo|omu|im|ym|om|uyu|uiu|ie|ye|yie|ih|ikh|yh|ykh)"
_ENDS = {  # последняя буква → окончания (кириллица, латиница); первой — сама фамилия
    "а": ("а ы у е и ой ою ей".split(), "(?:a|y|i|u|e|oy|oi)"),
    "я": ("я и ю е ей ею".split(), "(?:ya|ia|ja|i|yu|iu|e|ey|ei)"),
    "й": ("й я ю ем е и ев".split(), "(?:y|i|j|ya|ia|yu|iu|em|e)"),
    "ь": ("ь я ю ем е и ей".split(), "(?:ya|ia|yu|iu|em|e|i|ey)?"),
}


def _surname_parts(word):
    """Фамилия (строчными, ё→е) → (неизменяемая часть, окончания, окончания латиницей, искать только с заглавной)."""
    m = re.fullmatch(r"(.+(?:ск|цк))(?:ий|ой|ая|ие|ого|их)?", word)
    if m and len(word) > 4:
        return m.group(1), _ADJ, _ADJ_LAT, False
    m = re.fullmatch(r"(.{2,}(?:[ое]в|[иы]н))(?:а|у|ым|ых|ы|ой|ом|е)?", word)
    if m:
        return m.group(1), ["", *"а у ым ых ы ой ом е".split()], "(?:a|u|ym|ykh|ih|y|oy|om|e)?", len(m.group(1)) < 4
    m = re.fullmatch(r"(.{3,})(?:ый|ий|ой|ая|ые|ие|ых|их)", word)
    if m:  # «Черный», «Толстой» — обычные слова, поэтому только с заглавной
        return m.group(1), _ADJ, _ADJ_LAT, True
    short = len(word) < 4
    if word[-1] in "оеиуюэы":  # Шевченко, Корлеоне, Шелби, Ли — не склоняются
        return (word[:-1], [word[-1]], "(?:i|y|ie|ey)", short) if word[-1] == "и" else (word, [""], "", short)
    if word[-1] in _ENDS and len(word) > 2:
        return (word[:-1], *_ENDS[word[-1]], short)
    return word, ["", *"а у ом ем ым е ы и ой ых".split()], "(?:a|u|ym|ykh|ih|y|oy|om|e|i)?", short


def _surnames(spec):
    """«Ковальский, Corleone» → [слово строчными]; латинице добавляем вариант кириллицей."""
    out = []
    for w in norm(spec).replace("\n", ",").lower().split(","):
        w = " ".join(w.split())
        if len(w) < 2:
            continue
        out.append(w)
        if _is_lat(w):
            out.append(re.sub(r"ий$", "и", _to_cyr(w)) if w.endswith("y") else _to_cyr(w))
    return out


@functools.lru_cache(maxsize=2048)
def surname_rx(spec):
    """Фамилия во всех формах: Ульянов, Ульянова, Ульянову… Ковальский, Ковальского, Ковальской… плюс латиницей (Ulyanov /
    Ulianov) — на форуме ники бывают и так. Несколько вариантов — через запятую. Короткие («Ли», «Цой») и похожие на
    обычное слово («Черный») — только с заглавной буквы. Нечего искать — None."""
    parts = []
    for w in _surnames(spec):
        base, ends, lat_ends, strict = _surname_parts(w)
        lat = "".join(TRANSLIT.get(ch, re.escape(ch)) for ch in base)
        lat = lat.replace("l(?:ya|ia|ja)", "l(?:ya|ia|ja|a)")  # Ulyanov / Ulianov / Ulanov
        one = rf"{re.escape(base)}(?:{'|'.join(ends)})|{lat}{lat_ends}"
        parts.append(rf"(?=(?-i:[A-ZА-Я]))(?:{one})" if strict else one)
    return re.compile(rf"(?<!\w)(?:{'|'.join(parts)})(?!\w)", re.I) if parts else None


def surname_examples(spec, n=4):
    """Что именно ищем — чтобы человек проверил: «Ковальский, Ковальская, Ковальского, Kovalskiy»."""
    out = []
    for w in _surnames(spec):
        base, ends, _, _ = _surname_parts(w)
        soft = base[-1:] in "гкхжшщч"
        forms = [w] if _is_lat(w) else [base + e for e in ends if not (soft and e[:1] == "ы") and (soft or e != "ий")]
        first = next((f for f in forms if f == w), None)
        out += [x.title() for x in ([first] if first else []) + [f for f in forms if f != first][:n - 1]]
    return list(dict.fromkeys(out))


HEAD_TITLES = "Лидер Правительства, Премьер-министр"


def titles_rx(titles):
    """«Лидер Правительства, Премьер-министр» → регулярка с падежами («лидера правительства», «премьер-министру»)."""
    parts = []
    for t in str(titles or "").split(","):
        words = norm(t).lower().split()
        if not words:
            continue
        parts.append(r"\s+".join(r"[\s\-]*".join(re.escape(stem(x)) + r"\w*" for x in w.split("-") if x)
                                 for w in words))
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + ")", re.I) if parts else None


# метки в строке «Ник нарушителя: …» / «Ответчик: …» и слова перед именем — кто есть кто
DEF_LABEL = re.compile(r"ответчик|обвиняем|нарушител|на кого|в отношении|подозреваем|ник сотрудника(?!.*помощ)|"
                       r"ник игрока, на|ник лидера(?!\s+семь)|ник администратора|обжалу|чьи действия|лицо, на|кого обвиня", re.I)
PLA_LABEL = re.compile(r"истец|заявител|ваш ник|ваш игровой|ваш ста|ваш id|ваше имя|от кого|податель|потерпевш", re.I)
WIT_LABEL = re.compile(r"свидетел|очевид|третьи лица|присутствовал", re.I)
DEF_WORDS = re.compile(r"(?<!\w)(?:против|vs\.?|в отношении|обвиня\w*|обжал\w*|действия|иск к|сотрудника|игрока|"
                       r"проверить|привлечь|наказать|на)(?!\w)", re.I)
PLA_WORDS = re.compile(r"(?<!\w)(?:от|я,|истец|заявитель)(?!\w)", re.I)
WIT_WORDS = re.compile(r"(?<!\w)(?:свидетел\w*|очевид\w*|присутствовал\w*|вместе с|с ним был\w*)(?!\w)", re.I)
# «по делу Ульянова», «приговора Ульянова», «нападение на Ваню Ульянова [1]» — это про него, но жалоба не на него
NOT_DEF = re.compile(r"(?<!\w)(?i:по\s+(?:делу|иску)|приговора|нападени[еия]\s+на|напал\w*\s+на|задержавш\w+|в\s+интересах)\s+"
                     r"(?:[A-ZА-Я][\w\-]*\s+){0,3}[\[(]?\s*(?:\d+\s*)?$")
# где ответчик назван однозначно: такая метка, «vs» или такие слова в заголовке — и сразу имя
SURE_LABEL = re.compile(r"ответчик|обвиняем|нарушител|на кого|подозреваем|ник игрока, на|лицо, на|кого обвиня|"
                        r"ник (?:сотрудника|лидера|администратора)\s*(?:$|[(/]|,?\s*на\s)", re.I)
# кто помогает сторонам или решает дело: «Адвокат ответчика», «Свидетели нарушения» — это не сам ответчик
_AIDE = r"(?:адвокат|представител|защитник|свидетел|очевид|суд(?:ья|ьи|ье|ью|ей)|прокурор|секретар|доверенн|рядом|помощ|помог)\w*"
AIDE_OF = re.compile(rf"(?<!\w){_AIDE}(?:\s+(?!на\s)\w+){{0,2}}?\s+"
                     r"(?:ответчик|обвиняем|нарушител|нарушени|подозреваем|ист(?:ец|ц)|заявител|потерпевш)", re.I)
AIDE_ONLY = re.compile(rf"\W*{_AIDE}(?:\s+по\s+делу)?\s*$", re.I)
AIDE_NEXT = re.compile(rf"[^\W\d_][^\n]*?(?<!\w)({_AIDE})(?!\w)[^.,;]*$", re.I)  # «Петров. Судья Ульянов», но не «судья Ульянов»
_SENTENCE = re.compile(r"(?<!\w)(?!(?:сотр|гос|адм|зам|гражд)\.)\w{3,}[\])]?\.\s")
SURE_TITLE = re.compile(r"(?<!\w)(?:жалоб[аыу]\s+на|(?:иск|исковое заявление|заявление)\s+к|(?<!действия )(?<!действий )против)"
                        r"(?!\w)\s*:?", re.I)
_ROLE_WORD = re.compile(r"(?:граждан|гр$|сотрудник|игрок|лидер|id$|static$|статик$)", re.I)


def _nearest(near):
    """Ближайшее к фамилии слово-маркер (не дальше трёх слов) → роль или None."""
    best, pos = None, -1
    for rx, role in ((DEF_WORDS, "defendant"), (PLA_WORDS, "plaintiff"), (WIT_WORDS, "witness")):
        for m in rx.finditer(near):
            if len(near[m.end():].split()) <= 3 and m.end() > pos:
                best, pos = role, m.end()
    return best


def _aide(words):
    return "witness" if WIT_LABEL.search(words) else "mention"


def _label_role(before):
    """Метка строки перед именем: «1. Ник нарушителя: », «Ответчик: Петров. Судья: » → (роль или None, метка, что после неё)."""
    cuts = [m.start() for m in re.finditer(":", before)]
    for i in range(len(cuts) - 1, -1, -1):
        label = before[cuts[i - 1] + 1 if i else 0:cuts[i]]
        if i:  # после первой метки идёт чьё-то имя: сама новая метка — за точкой или словом о роли
            label = re.split(rf"[.;]\s+|,\s+(?={_AIDE}|ист|ответчик)", label, flags=re.I)[-1]
        value = before[cuts[i] + 1:]
        if AIDE_OF.search(label) or AIDE_ONLY.match(label):
            return _aide(label), label, value
        for rx, role in ((DEF_LABEL, "defendant"), (PLA_LABEL, "plaintiff"), (WIT_LABEL, "witness")):
            if rx.search(label):
                m = AIDE_NEXT.match(value.strip())  # «Ответчик: Петров, адвокат Ульянов»
                # «ФСБ, прокурор Ульянов», «гос. адвокат Ульянов»: перед должностью ведомство или сокращение, а не ответчик
                if m and not all(w.strip(",;—-").isupper() or w.endswith(".") for w in value.strip()[:m.start(1)].split()):
                    role = _aide(m[1])
                return role, label, value
    return None, "", ""


def _after_vs(before):
    """Что стоит между последним «vs» и именем; None — «vs» нет или после него уже началось другое предложение."""
    parts = re.split(r"(?<!\w)vs(?!\w)\.?", before, flags=re.I)
    return parts[-1] if len(parts) > 1 and not _SENTENCE.search(parts[-1]) else None


def _role_at(text, start, end):
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line = text[line_start:line_end if line_end >= 0 else len(text)]
    before_in_line = text[line_start:start]
    if role := _label_role(before_in_line)[0]:
        return role
    near = before_in_line[-60:]
    versus = re.search(r"\bvs\b", line, re.I)
    if versus and (m := AIDE_NEXT.match(before_in_line) or re.match(rf"\W*({_AIDE})\s+(?:\w+\s+)?$", before_in_line, re.I)) \
            and not re.search(r"\bvs\b", before_in_line[m.start(1):], re.I) \
            and not re.search(rf"\bvs\b\.?\s*{_AIDE}\W[^.,;]*$", before_in_line, re.I):
        return _aide(m[1])  # «Иванов vs Петров. Судья Ульянов» — но «Иванов vs судья Ульянов» против него
    if _after_vs(before_in_line) is not None:
        return "defendant"  # «Мавроди vs Ульянов» — после vs ответчик
    if re.search(r"\bvs\b", line[len(before_in_line):], re.I):
        return "plaintiff"  # «Ульянов vs Мавроди» — до vs истец
    if NOT_DEF.search(before_in_line):
        return "mention"
    return _nearest(near) or "mention"


def _only_name(gap, title=False):
    """Между меткой и фамилией — только имя (или список имён через запятую и «и»): «Ответчик: Ваня [1], Ульянов».
    В заголовке строже: не больше двух слов и без чужих фамилий."""
    words = [w for w in re.findall(r"[A-Za-zА-Яа-я]+", gap) if not _ROLE_WORD.match(w) and not (w.isupper() and 1 < len(w) <= 5)]
    if title:
        return len(words) <= 2 and all(_namelike(w) and not _surnamelike(w) for w in words)
    return all(w.lower() == "и" or _namelike(w) for w in words)


def _named_defendant(full, start, title_len):
    """Ответчик назван однозначно: строка «Ответчик:», имя сразу после «vs» или вплотную за «жалоба на» в заголовке."""
    before = full[full.rfind("\n", 0, start) + 1:start]
    role, label, value = _label_role(before)
    if role == "defendant" and SURE_LABEL.search(label) and _only_name(value):
        return True
    vs = _after_vs(before)
    if vs is not None and _only_name(vs):
        return True
    if start >= title_len:
        return False
    heads = list(SURE_TITLE.finditer(before))
    return bool(heads) and _only_name(before[heads[-1].end():], title=True)


ROLE_RANK = {"defendant": 3, "plaintiff": 2, "witness": 1, "mention": 0}


# ---------- имена: разные полные имена — разные люди ----------
FULL_NAMES = """александр алексей анатолий андрей антон аркадий арсений артем артур богдан борис вадим валентин валерий василий
виктор виталий владимир владислав вячеслав геннадий георгий герман глеб григорий давид данила даниил денис дмитрий евгений егор
иван игорь илья кирилл константин лев леонид макар максим марат марк матвей мирон михаил никита николай олег павел петр платон
роман руслан святослав семен сергей станислав степан тимофей тимур федор филипп эдуард юрий ян ярослав феликс юлиан александра
алена алина алиса алла анастасия ангелина анна антонина валентина валерия варвара вера вероника виктория галина дарья диана ева
евгения екатерина елена елизавета жанна злата инна ирина иванна карина кира кристина ксения лариса лидия любовь людмила маргарита
марина мария милана надежда наталья нина оксана олеся ольга полина раиса светлана софья таисия тамара татьяна ульяна юлия яна
яника""".split()
_FLEETING = {"павел": "павл", "лев": "льв"}
_CYR = [("shch", "щ"), ("sch", "щ"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("ch", "ч"), ("sh", "ш"), ("ph", "ф"), ("yo", "е"),
        ("ya", "я"), ("ia", "ия"), ("yu", "ю"), ("ju", "ю"), ("ja", "я"), ("ye", "е"), ("ck", "к"), ("x", "кс"),
        *zip("abvgdeziyjklmnoprstufhcwq", "абвгдезиийклмнопрстуфхквк", strict=True)]


def _simple(w):
    """Написание без мелочей: Даниил = Данил, Наталья = Наталия, Кирилл = Кирил."""
    w = re.sub(r"ь(?=[аеиюя])", "и", str(w or "").lower().replace("ё", "е"))
    return re.sub(r"и+", "и", w).replace("лл", "л")


def _is_lat(w):
    return bool(re.search(r"[a-z]", w))


def _to_cyr(w):
    """Имя латиницей → кириллицей, приблизительно: Alexey → алексей, Vanya → ваня, Dmitry → дмитрий."""
    w = re.sub(r"([aeou])[yi]$", r"\1й", w)
    w = re.sub(r"(?<=[^aeiouyй])(?:iy|ii|y)$", "ий", w)
    for a, b in _CYR:
        w = w.replace(a, b)
    return w


def name_key(w):
    """Имя целиком — для сравнения кириллицы с латиницей: Алексей = Alexey = Aleksei, Артём = Artyom."""
    w = "".join(LAT1.get(ch, ch) for ch in _simple(w)).replace("ck", "k").replace("ph", "f").replace("w", "v")
    w = w.replace("y", "i").replace("j", "i").replace("ks", "x").replace("kh", "h").replace("ts", "c")
    w = w.replace("io", "e").replace("ie", "e").replace("ander", "andr").replace("ll", "l")
    return re.sub(r"i+", "i", w)


@functools.lru_cache(maxsize=4096)
def name_forms(name):
    """Имя во всех падежах: «ваня» → {ваня, вани, ване, ваню, ваней}, «игорь» → {игорь, игоря, …}."""
    n = _to_cyr(name) if _is_lat(name) else str(name).lower().replace("ё", "е")
    b, end = n[:-1], n[-1:]
    if end == "а":
        ends = ("ы", "и", "е", "у", "ой", "ою", "ей")
    elif end == "я":
        ends = ("и", "е", "ю", "ей", "ею")
    elif end == "й":
        ends = ("я", "ю", "ем", "е", "и")
    elif end == "ь":
        ends = ("я", "ю", "ем", "е", "и", "ью")
    elif end in "оеиуэыю":
        ends = ()
    else:
        b, ends = _FLEETING.get(n, n), ("а", "у", "ом", "ем", "е")
    return frozenset(_simple(x) for x in (n, *(b + e for e in ends)))


@functools.lru_cache(maxsize=4096)
def _form_keys(name):
    return frozenset(name_key(f) for f in name_forms(name)) | {name_key(name)}


def _exact(name, word):
    if _is_lat(name) or _is_lat(word):
        return name_key(word) in _form_keys(name)
    return _simple(word) in name_forms(name)


@functools.lru_cache(maxsize=4096)
def _full_name(word):
    return any(_exact(n, word) for n in FULL_NAMES)


@functools.lru_cache(maxsize=20000)
def same_name(name, word):
    """Имя человека и слово из текста (оба строчными) → 2 — то же имя (падеж, латиница), 1 — похоже на сокращение или
    прозвище от него («Алекс», «Андрюха»), 0 — другое. Алексей и Александр, Мария и Марина — другое."""
    if len(name) < 3 or len(word) < 3:
        return 0
    if _exact(name, word):
        return 2
    if stem(name) != stem(word) and lat_key(name) != lat_key(word):
        return 0
    if not _full_name(word):
        return 1
    return int(not _full_name(name) and name_key(word).startswith(name_key(name)))  # в списке «Алекс», на форуме «Алексей»


def _one_human(a, b):
    """Две записи об одном человеке (ручной список без статика + ростер)?"""
    fa, fb = (norm(p.get("name")).lower().split() for p in (a, b))
    differ = any(a.get(k) and b.get(k) and str(a[k]) != str(b[k]) for k in ("static", "user_id"))
    return not differ and bool(fa and fb) and same_name(fa[0], fb[0]) == 2


def match_name(people, words, rx=None):
    """Чьё имя среди слов. → (человек или None, подходило ли сразу несколько — тогда не гадаем)."""
    best, top = 1, []
    for p in people:
        raw = norm(p.get("name")).split()
        first = [w.lower() for w in raw]
        if rx and len(first) > 1 and rx.search(raw[0]):
            first = first[1:]  # в списке «Фамилия Имя»
        level = max((same_name(first[0], w) for w in words), default=0) if first else 0
        if level > best:
            best, top = level, []
        if level == best:
            top.append(p)
    if len(top) > 1 and all(_one_human(top[0], p) for p in top[1:]):
        top = [next((p for p in top if p.get("user_id")), top[0])]
    return (top[0], False) if len(top) == 1 else (None, bool(top))


def _by_static(people, text):
    for p in people:
        st = str(p.get("static") or "").strip()
        if st and re.search(rf"(?<!\d){re.escape(st)}(?!\d)", text):
            return p
    return None


_W = r"[A-Za-zА-Яа-я]"
_PATR = r"(?:\s+[А-Яа-я]+(?:вич|вн)[а-я]{0,2})?"  # отчество
_INS = r"""[«"“„'(\[]([^«»"“”„()\[\]\n]{1,30})[»"”“')\]]"""  # прозвище в кавычках или скобках
_LEFT = re.compile(rf"""(?<!{_W})({_W}{{2,}}){_PATR}(?:\s*{_INS}\s*|\s*[«"“„'(\[]\s*|-)$""")
_LEFT_COMMA = re.compile(rf"(?:^|:)\s*({_W}{{2,}}){_PATR}\s*,\s*$")  # запятая — только когда в строке больше ничего нет
_LEFT_INS = re.compile(rf"{_INS}\s*$")
_RIGHT = [re.compile(rf"""\s*{sep}({_W}{{2,}})(?!{_W}){_PATR}(?=\s*(?:$|[^\sA-Za-zА-Яа-я]|(?:за|статик|static|id)(?!{_W})))""", re.I)
          for sep in (rf"{_INS}\s*,?\s*", r"""(?:,|[«"“„'(\[]|(?<=[^\s])-)\s*""")]
_NOT_NAME = re.compile(r"(?:ответчи|обвиняе|нарушител|подозрева|истец|истц|заявител|свидетел|очевид|потерпев|жалоб|иск|дел[оау]$|"
                       r"граждан|господин|сотрудни|игрок|лидер|глав|член|ник|имя|статик|static|против|прошу|vs)", re.I)
_SURNAME = re.compile(r"(?:[ое]в|[иы]н|ск(?:ий|ой)|цк(?:ий|ой)|енко|[oe]v|in|sk[iy]y?|enko)(?:а|у|ы|ым|ых|ой|е|a|u)?$", re.I)


def _namelike(w):
    """Слово похоже на чьё-то имя: с заглавной (но не «ФСБ» и не «Ответчик») или полное имя из списка."""
    return bool(w) and (_full_name(w.lower()) or w[0].isupper() and not (w.isupper() and len(w) <= 5) and not _NOT_NAME.match(w))


def _surnamelike(w):
    return bool(_SURNAME.search(w)) and not _full_name(w.lower())


def _apart(left, right):
    """Имя, отделённое от фамилии запятой, скобкой, дефисом или прозвищем: «Ульянов, Ваня», «Ваня (Ульянов)»,
    «Ваня «Ваньок» Ульянов». «Кротов Иван (Ульянов)» и «Ульянов, Иван Кротов» — чужие люди, их не берём."""
    left, out = left[-120:], []
    m = _LEFT.search(left) or _LEFT_COMMA.search(left)
    if m:
        before = re.search(rf"({_W}+)\s+$", left[:m.start(1)])
        if not (before and _namelike(before.group(1))):
            out.append(m.group(1))
    ins = _LEFT_INS.search(left)
    if ins and not (m and _namelike(m.group(1))):  # «Ваня» Ульянов — в кавычках само имя
        out.append(ins.group(1).strip())
    n = [x for x in (rx.match(right[:120]) for rx in _RIGHT) if x]
    if n:
        out.append(n[0].group(n[0].lastindex))
    return [w for w in out if re.fullmatch(rf"{_W}{{2,}}", w) and not _surnamelike(w)]


def _alone(left, right):
    """«Ник нарушителя: Ваня, сотрудник ФСБ, Ульянов» — в строке с меткой названо ровно одно имя: оно и есть."""
    label, colon, value = left.rpartition(":")
    value = f"{value} | {right}"
    if not colon or len(value) > 90 or not any(rx.search(left.split(":")[0]) for rx in (DEF_LABEL, PLA_LABEL, WIT_LABEL)):
        return []
    if any(rx.search(value) for rx in (DEF_LABEL, PLA_LABEL, WIT_LABEL, PLA_WORDS, WIT_WORDS)):
        return []  # в строке есть и кто-то ещё: «Ульянов, свидетель Иван»
    names = [w for w in re.findall(rf"{_W}{{2,}}", value) if _namelike(w)]
    return names if len(names) == 1 and not _surnamelike(names[0]) else []


def beside(full, start, end):
    """Слова вплотную к фамилии в той же строке — там стоит имя: «Ваня Ульянов», «Ульянов Ваня», «Ваня Петрович Ульянов»,
    а если вплотную никто не назван — «Ульянов, Ваня», «Ваня (Ульянов)», «Ваня «Ваньок» Ульянов».
    Чужое имя рядом («Истец Иван Мавроди подаёт на Ульянова») сюда не попадает. → [слово, …], как написаны."""
    left = full[full.rfind("\n", 0, start) + 1:start]
    right = full[end:].split("\n", 1)[0]
    m = re.search(r"([A-Za-zА-Яа-я]{2,})(?:\s+[А-Яа-я]+(?:вич|вн)[а-я]{0,2})?\s+$", left)
    n = re.match(r"\s+([A-Za-zА-Яа-я]{2,})", right)
    near = [x.group(1) for x in (m, n) if x]
    if any(_namelike(w) for w in near):
        return near
    return near + (_apart(left, right) or _alone(left, right))


def named_near(text, rx):
    """Как в тексте назван человек с фамилией семьи: слова рядом с ней, похожие на имя. [] — фамилия без имени."""
    t = norm(text)
    return [w for m in rx.finditer(t) for w in beside(t, m.start(), m.end()) if _namelike(w)]


def find_person(people, text, rx=None):
    """Кто из семьи назван в коротком тексте: по статику, иначе по имени. people — [{name, static, …}]. rx — фамилия семьи:
    если она в тексте есть, имя берём только рядом с ней. Подходит несколько — None (не гадаем)."""
    t = norm(text)
    p = _by_static(people, t)
    if p:
        return p
    marks = list(rx.finditer(t)) if rx else []
    if not marks:
        return match_name(people, re.findall(r"[a-zа-я]+", t.lower()), rx)[0]
    found = [match_name(people, [w.lower()], rx)[0] for m in marks for w in beside(t, m.start(), m.end())]
    found = [p for i, p in enumerate(found) if p and p not in found[:i]]
    return found[0] if len(found) == 1 else None


def analyze(title, text, author, rx, people=(), head_rx=None, ignore=()):
    """Есть ли в теме член семьи и в какой роли. → None (нет) или {role, who (запись из people или None), name (как написано),
    head (дело против Главы по должности/имени), unsure (под имя подходят несколько — надо уточнить), sure (ответчик назван
    однозначно, см. _named_defendant, и тему подал не наш — мнение ИИ это не отменяет)}."""
    full = norm(title) + "\n" + norm(text)
    low = full.lower()
    if any(w and norm(w).lower() in low for w in ignore):
        return None
    hits = []  # (начало, конец, по должности Главы, кто — если найден по статику)
    for m in (rx.finditer(full) if rx else []):
        hits.append((m.start(), m.end(), False, None))
    for m in (head_rx.finditer(full) if head_rx else []):
        hits.append((m.start(), m.end(), True, None))
    for p in people:
        st = str(p.get("static") or "").strip()
        if len(st) >= 4:
            for m in re.finditer(rf"(?<!\d){re.escape(st)}(?!\d)", full):
                hits.append((m.start(), m.end(), False, p))
    if not hits:
        return None
    ours = bool(author and (rx and rx.search(norm(author)) or _by_static(people, norm(author))))
    cands = []
    for s, e, by_title, preset in hits:
        near = [] if by_title or preset else beside(full, s, e)
        who, unsure = preset, False
        for w in near:
            if not who:
                who, many = match_name(people, [w.lower()], rx)
                unsure = unsure or many
        name = full[max(0, s - 25):e].split("\n")[-1].split(":")[-1].strip()
        if near and near[-1][:1].isupper() and full[e:].lstrip(" ,-(«[\"“„'").startswith(near[-1]):
            name += " " + near[-1]  # «Ульянов Сергей»
        role = _role_at(full, s, e)
        direct = role == "defendant" and _named_defendant(full, s, len(norm(title)))
        cands.append({"role": role, "direct": direct, "who": who, "name": name, "head": by_title or bool(who and who.get("head")),
                      "unsure": unsure and not who, "static": bool(preset),
                      "named": not who and any(w[:1].isupper() for w in near)})  # рядом чьё-то имя, но не из наших
    rank = max(ROLE_RANK[c["role"]] for c in cands)
    top = [c for c in cands if ROLE_RANK[c["role"]] == rank]
    # точнее всего статик, потом узнанное имя, потом — первое упоминание
    best = next((c for c in top if c["static"]), None) or next((c for c in top if c["who"]), None) or top[0]
    direct = any(c["direct"] for c in top)
    best["sure"] = direct and not ours
    if ours and (best["role"] == "mention" or best["role"] == "defendant" and not direct):
        best["role"] = "plaintiff"  # тему подал сам член семьи: «на судью по делу Ульянова» — жалуется он, а не на него
    if best["who"] is None and not best["head"]:
        # «Мавроди vs Ульянов», а в тексте просто «Ваня Ульянов»: он там один — значит, о нём и речь
        others = [c["who"] for c in cands if c["who"] and c["role"] == "mention" and (c["static"] or not best["named"])]
        others = [p for i, p in enumerate(others) if p not in others[:i]]
        if len(others) == 1:
            best.update(who=others[0], head=bool(others[0].get("head")), unsure=False)
    return {k: best[k] for k in ("role", "who", "name", "head", "unsure", "sure")}


SELF_WORDS = {"я", "меня", "мне", "себя", "самого себя"}
_INTENT = [
    re.compile(r"(?:провер\w*|пробей|пробить|прочекай|чекни|глянь|посмотри|поищи|найди)\s+(?P<who>[^,.!?]{1,40}?)\s+"
               r"(?:по|на)\s+форум", re.I),
    re.compile(r"(?:есть|нет|имеются|появились)\s+(?:ли\s+)?на\s+(?P<who>[^,.!?]{1,40}?)\s+"
               r"(?:жалоб|иск|обращени|дел[оа]?\b|заявлени)", re.I),
    re.compile(r"(?:жалоб\w*|иск\w*|обращени\w*|дел[оа]?)\s+(?:на|против)\s+(?P<who>меня|мне)(?!\w)", re.I),
    re.compile(r"(?:провер\w*|пробей|прочекай|чекни|глянь|посмотри)\s+по\s+форуму\s+(?P<who>[^,.!?]{1,40}?)\s*[.!?]*$",
               re.I),
    re.compile(r"(?:^|\s)(?:пробей|прочекай|чекни)\s+(?P<who>[^,.!?\s]+(?:\s+[^,.!?\s]+)?)\s*[.!?]*\s*$", re.I),
]


# «на кого-то из семьи / на наших / по всем» — охват «вся семья»
_FAM = (r"(?:кого[- ]?(?:то|нибудь|либо)\s+из\s+(?:наших|нас|семьи|своих)|наших|нас|своих|нашу\s+семью|семью|"
        r"всю\s+семью|всех(?:\s+наших)?|всех\s+из\s+семьи|кого[- ]?(?:то|нибудь|либо))")
_CASE = r"(?:жалоб|иск|обращени|дел[оа]?\b|дела\b|заявлени)"
_FAMILY = [
    re.compile(rf"(?:на|против)\s+{_FAM}(?!\w).{{0,40}}?{_CASE}", re.I),
    re.compile(rf"{_CASE}\w*.{{0,30}}?(?:на|против)\s+{_FAM}(?!\w)", re.I),
    re.compile(r"(?:провер\w*|пробей|прочекай|чекни|глянь|посмотри)\s+(?:по\s+форуму\s+)?"
               r"(?:всю\s+семью|нашу\s+семью|семью|всех(?:\s+наших)?|наших)(?!\w)", re.I),
    re.compile(rf"(?:^|\s)у\s+(?:кого[- ]?(?:то|нибудь|либо)\s+из\s+(?:наших|нас|семьи|своих)|наших|всех\s+наших)(?!\w)"
               rf".{{0,30}}?{_CASE}", re.I),
    re.compile(rf"по\s+(?:всей\s+семье|всем(?:\s+нашим)?|нашим)(?!\w).{{0,30}}?(?:форум|{_CASE})", re.I),
]
_SELF_STATUS = re.compile(r"(?:на|против)\s+меня\s+(?:есть|висят|висит|имеются)\s+(?:ли\s+)?(?:\w+\s+)?"
                          r"(?:открыт|не\s*рассмотр|незакрыт|не\s+закрыт|рассмотр|отклон|закрыт|активн|висящ)", re.I)


def forum_status(text):
    """Какие дела показывать: «не рассмотренные / висят / открытые» → open; «рассмотренные / чем кончилось /
    закрытые» → reviewed; иначе all. Отрицание проверяем первым: «не рассмотренные» — это open."""
    t = str(text or "").lower().replace("ё", "е")
    if re.search(r"не\s*рассмотр|не\s*закрыт|не\s*решен|открыт|вис[яи]т|висящ|на\s+рассмотрени|активн|текущ|"
                 r"в\s+процессе|ещ[её]\s+идут|не\s+отвечен", t):
        return "open"
    if re.search(r"рассмотрен|отклон|закрыт|чем\s+(?:все\s+)?(?:кончил|закончил)|итог|решени[ея]\s+по|решили|"
                 r"вынесл|прошедш|старые\s+дела", t):
        return "reviewed"
    return "all"


def forum_intent(text):
    """«проверь меня по форуму», «пробей Петю», «есть на меня жалобы?», «на кого-то из семьи есть не рассмотренные
    жалобы?» → {"target_name": None|кто, "fresh": bool, "scope": self|member|family, "status": open|reviewed|all};
    иначе None. Ловит без ИИ: такой вопрос не должен уходить юристу в правила."""
    t = " ".join(re.sub(r"(?i)^\s*швейцар\w*[\s,:!]*", "", str(text or "")).replace("ё", "е").split())
    fresh = bool(re.search(r"посвеж|свеж|прямо сейчас|сейчас же|актуальн|заново", t, re.I))
    for rx in _FAMILY:  # раньше «на <кого>»: «кого-то из семьи» — не имя человека
        if rx.search(t):
            return {"target_name": None, "fresh": fresh, "scope": "family", "status": forum_status(t)}
    if _SELF_STATUS.search(t):
        return {"target_name": None, "fresh": fresh, "scope": "self", "status": forum_status(t)}
    for rx in _INTENT:
        m = rx.search(t)
        if not m:
            continue
        who = m.group("who").strip(" -—").lower()
        if who.startswith("форум") or who in {"правила", "закон", "законы"} or                 (who.split()[0] in {"мне", "нам"} and len(who.split()) > 1):  # «пробей мне трек» — не про форум
            continue  # «есть ли на форуме жалобы на ДМ» — это не про человека
        who = re.sub(r"^(?:ещ[её]\s+|пожалуйста\s+|плиз\s+)", "", who)
        # «есть ли на меня не рассмотренные жалобы» — «не рассмотренные» не часть имени
        who = re.sub(r"\s+(?:не\s*)?(?:рассмотренн|открыт|закрыт|отклонен|висящ|активн)\w*$", "", who).strip()
        target = None if who in SELF_WORDS else who
        return {"target_name": target, "fresh": fresh, "scope": "self" if target is None else "member",
                "status": forum_status(t)}
    return None


def case_number(title):
    m = re.search(r"№\s*([0-9]+(?:[\-/][0-9]+)?)", title or "")
    return m.group(1) if m else ""


# ---------- сеть ----------
class ForumClient:
    """Сессия общего аккаунта семьи (или гость, если входа нет). Ходим сохранённой кукой сессии; пароль нужен только,
    когда кука протухла (форум отдал страницу входа) — тогда входим заново и отдаём новые куки в on_cookies."""

    def __init__(self, login=None, password=None, cookies=None, on_cookies=None):
        self.login, self.password = login, password
        self.cookies = {k: v for k, v in (cookies or {}).items() if str(k).startswith("xf_")}
        self.on_cookies = on_cookies
        self.session = None
        self.logged_in = False
        self.closed = False  # аккаунт отключили или сменили — начатая проверка дальше не идёт

    async def close(self):
        self.closed = True
        if self.session and not self.session.closed:
            await self.session.close()
        self.session, self.logged_in = None, False

    async def _pause(self):
        self._alive()
        await forum_turn()  # очередь к форуму общая на весь бот
        self._alive()

    def _alive(self):
        if self.closed:
            raise Stopped("аккаунт форума отключили или сменили")

    def _open(self):
        self._alive()
        if self.session is None or self.session.closed:
            self.session, self.logged_in = new_session(), False
            if self.cookies:
                from yarl import URL
                self.session.cookie_jar.update_cookies(self.cookies, response_url=URL(f"{BASE}/"))
                self.logged_in = True  # пробуем сохранённую сессию; не пустят — войдём паролем

    def export_cookies(self):
        return {c.key: c.value for c in (self.session.cookie_jar if self.session else []) if c.key.startswith("xf_")}

    async def sign_in(self):
        if not (self.login and self.password):
            raise LoginError("вход на форум не настроен — владелец сервера: /форум вход")
        self._open()
        await self._pause()
        html = await _get(self.session, f"{BASE}/login/")
        if 'data-logged-in="true"' in html[:3000]:
            self.logged_in = True
            return
        tok = BeautifulSoup(html, "html.parser").select_one("input[name=_xfToken]")
        if not tok or not tok.get("value"):
            raise NotNow("форум не отдал форму входа — попробую позже")
        await self._pause()
        data = {"login": self.login, "password": self.password, "remember": "1", "_xfToken": tok["value"],
                "_xfRedirect": f"{BASE}/"}
        async with self.session.post(f"{BASE}/login/login", data=data, allow_redirects=True,
                                     headers={**_headers(f"{BASE}/login/"), "Origin": BASE}) as r:
            body = await r.text(errors="replace")
            where, status = str(r.url), r.status
        self._alive()
        if status == 429:
            raise FetchBlocked(status)
        if status >= 500:  # форум споткнулся, а не отверг пароль
            raise NotNow(f"форум ответил на вход ошибкой {status} — попробую позже")
        if 'data-logged-in="true"' in body[:3000]:
            self.logged_in = True
            self.cookies = self.export_cookies()
            if self.on_cookies:
                try:
                    self.on_cookies(self.cookies)
                except Exception:  # noqa: BLE001 — не сохранили куку: просто войдём паролем в следующий раз
                    pass
            return
        if "two-step" in where or "two-step" in body[:30000]:
            raise LoginError("на аккаунте включена двухфакторная защита — для аккаунта бота её нужно выключить")
        low = body.lower()
        if "captcha" in low or "turnstile" in low:
            raise LoginError("форум попросил капчу — войди этим аккаунтом в браузере один раз и попробуй снова")
        err = BeautifulSoup(body, "html.parser").select_one(".blockMessage--error, .formRow-explain--error")
        if not err:  # отказа нет — значит, пароль никто и не проверял
            raise NotNow("форум не ответил на вход — попробую позже")
        raise LoginError(err.get_text(" ", strip=True)[:200] or "неверный логин или пароль")

    async def get(self, url):
        """Страница форума под аккаунтом (или гостем); вылетела сессия — один раз заходим заново паролем."""
        self._open()
        if not self.logged_in and self.password:
            await self.sign_in()
        await self._pause()
        try:
            return await _get(self.session, url)
        except LoginRequired:
            if not self.password:
                raise  # гость: раздел только для своих — нужен /форум вход
            self.logged_in = False
            await self.sign_in()
            await self._pause()
            return await _get(self.session, url)

    async def forum_page(self, fid, page=1):
        return await asyncio.to_thread(parse_forum_list, await self.get(f"{BASE}/forums/{fid}/" + (f"page-{page}" if page > 1 else "")))

    async def thread(self, tid, latest=False):
        return await asyncio.to_thread(parse_thread_page, await self.get(f"{BASE}/threads/{tid}/" + ("latest" if latest else "")))

    async def document(self, tid, max_pages=10):
        """Тема-документ (закон, указ, форма): все посты автора темы, до max_pages страниц → (название, текст)."""
        base = f"{BASE}/threads/{tid}/"
        title, author, posts, pages = await asyncio.to_thread(parse_thread, await self.get(base))
        for p in range(2, min(pages, max_pages) + 1):
            _, _, more, _ = await asyncio.to_thread(parse_thread, await self.get(f"{base}page-{p}"), author)
            posts += more
        return title, "\n\n".join(posts).strip()
