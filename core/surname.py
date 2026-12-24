# -*- coding: utf-8 -*-
"""Фамилия семьи в нике: «Ivan_Petrov» в семье «Ульяновы» → «Ivan_Ulyanov», «Мария Петрова [77]» → «Мария Ульянова [77]». Без Discord.

change(ник, название семьи, шаблон, static) → новый ник или None. Имя и ID остаются, меняется только фамилия: по полу, -ские → -ский и
-ская, несклоняемая — как есть. Не поняли ник, название семьи или пол — None: лучше не тронуть, чем испортить.
Пол — по имени (словарь pymorphy3 из core/names; без него — по окончанию, Никита и Саша не женские) и по старой фамилии.
Тумблер — `hr:surname`; зовут cogs/nickcheck.family_nick (ник принятого и «готовый ник») и карточка нового члена семьи."""
import re

from . import names

MAX, PLAIN = 32, "Имя Фамилия [ID]"  # знаков в нике Discord; обычный вид ника
WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
RU, EN = re.compile(r"[а-яё'’-]+", re.I), re.compile(r"[a-z'’-]+", re.I)
EXTRA = set("семья семьи клан дом династия род фамилия family clan house the fam famq".split())  # слова вокруг фамилии в названии
OY = ("трубецк", "шаховск", "донск", "крамск")  # -ские → -ской; остальные -ский
# имена, на которых ошибается правило «на -а — женское, на согласную — мужское», и те, что словарь путает; остальные знает словарь
HE = set("лев никита илья данила кузьма фома савва лука миша ваня дима коля серёжа сережа лёша леша вова петя гоша гриша юра толя костя стёпа "
         "степа жора алёша алеша лёва лева яша федя витя боря тёма тема рома даня валера мустафа муса иса "
         "luca nikola joshua mike george steve dave luke jake blake chase kyle pete joe lee charlie tommy tony jimmy johnny bobby billy danny "
         "harry larry jerry terry henry anthony jeremy gregory rocky ricky freddy eddie marco leo diego mario pedro pablo antonio roberto "
         "francesco giovanni luigi vito carlo bruno angelo enrico matteo lorenzo bruce clyde andre pierre "
         "john james robert michael william david richard joseph thomas charles christopher daniel matthew mark donald steven paul andrew "
         "joshua kenneth kevin brian timothy ronald edward jason jeffrey ryan jacob nicholas eric jonathan stephen justin scott brandon "
         "benjamin samuel frank alexander patrick jack dennis tyler aaron jose adam nathan zachary walter arthur roger jesse austin albert "
         "ralph roy eugene vincent russell louis philip victor martin ezra akira hiro kenji max oscar oliver ethan logan lucas mason noah "
         "ivan petr oleg igor sergey dmitry maxim artem roman anton pavel egor kirill denis ilya nikita alexey vladislav gleb timur "
         "ruslan marat semen konstantin vadim stepan fedor viktor vladimir boris yuri".split())
SHE = set("любовь николь адель кармен элис нинель "
          "kate alice mary emily nicole jane rose chloe zoe lucy sophie marie anne ann julie natalie stephanie valerie melanie grace claire "
          "charlotte scarlett elizabeth margaret judith ruth sarah hannah leah deborah rachel abigail megan karen carmen helen ellen vivian "
          "evelyn lauren jennifer esther heather amber ashley kelly molly polly betty nancy wendy cindy amy ivy daisy lily penny jenny katie "
          "audrey hailey michelle maria violet madison harper april summer isabel isabella sophia olivia emma ava mia amelia ella aria "
         "camila victoria stella hazel aurora ariana gabriella bella diana angelina monica jessica rebecca linda barbara patricia laura "
         "anna elena olga natalia irina ekaterina svetlana tatiana marina daria polina alina ksenia valeria veronika karina yulia "
         "julia anastasia nastya eva alisa margarita milana sofia".split())
BOTH = set("саша женя слава паша валя шура sasha zhenya jenya slava pasha valya shura alex robin jordan taylor morgan casey riley avery "
           "quinn andrea skyler dakota".split())  # бывают и те, и другие
# знаменитые фамилии, которых нет в словаре или которые пишутся не по буквам
FOREIGN = {"корлеоне": "Corleone", "капоне": "Capone", "шелби": "Shelby", "медичи": "Medici", "эскобар": "Escobar", "сопрано": "Soprano"}
LATIN = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                 (x.strip("-") for x in "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya".split()), strict=True))
BACK = (("shch", "щ"), ("sch", "ш"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("ch", "ч"), ("sh", "ш"), ("yo", "ё"), ("yu", "ю"), ("iu", "ю"),
        ("ya", "я"), ("ia", "ия"), ("ye", "е"), ("ph", "ф"), ("th", "т"), ("ck", "к"), ("ee", "и"), ("x", "кс"),
        *zip("abcdefghijklmnopqrstuvwz", "абкдефгхийклмнопкрстувуз", strict=True))


def _case(word):
    """«УЛЬЯНОВЫ», «ivan» → «Ульяновы», «Ivan»; «McDonald» — как есть."""
    return "-".join(p[:1].upper() + p[1:].lower() for p in word.split("-")) if word.isupper() or word.islower() else word


def _parse(low):
    """→ (разборы словаря, знает ли он это слово)."""
    m = names._MORPH
    return (m.parse(low), m.word_is_known(low)) if m is not None else ([], False)


def _proper(low):
    """Слово прежде всего имя собственное: словарь его не знает или на первом месте у него фамилия, имя или место."""
    ps, known = _parse(low)
    return not known or any(mark in ps[0].tag for mark in ("Surn", "Geox", "Name"))


# ---------- фамилия из названия семьи ----------
def _pair(he):
    """Мужская форма → (он, она)."""
    low = he.lower()
    if re.search(r"(ов|ев|ёв|ин|ын)$", low):
        return he, he + "а"
    if re.search(r"(ый|ой|[гкхжшчщ]ий)$", low):
        return he, he[:-2] + "ая"
    return he, he


def _ru(word):
    low = word.lower()
    if low in FOREIGN:
        return word, word
    ps, known = _parse(low)
    own = [p for p in ps if "Surn" in p.tag]
    if re.search(r"[сц]к(ие|их)$", low):  # Вяземские, «семья Вяземских»
        oy = low[:-2] in OY or any(p.normal_form == low[:-2] + "ой" for p in ps)
        return _pair(word[:-2] + ("ой" if oy else "ий"))
    m = re.search(r"(?:ов|ев|ёв|ин|ын)(ы|ых|)$|(?:ов|ев|ёв)(а)$", low)  # Ульяновы, «семья Ульяновых», Ульянов
    if m and (own or not known):  # …но не «Совы» и не «Магазин»: это слово словарь знает не как фамилию
        return _pair(word[:len(word) - len(m[1] or m[2] or "")])
    if re.search(r"[сц]к(ий|ой)$", low):
        return _pair(word)
    if re.search(r"[сц]кая$", low):  # «Ульяновская Династия» — это не фамилия
        return None
    if re.search(r"(ых|их)$", low):  # Черных, Седых; но не «Псих»
        return (word, word) if not known or own or any("ADJF" in p.tag for p in ps) else None
    if not ps:  # словаря нет — берём только явные фамилии
        return (word, word) if re.search(r"(ко|аго|яго|дзе|швили|ян|чук)$", low) else None
    if many := next((p for p in own if {"plur", "nomn"} in p.tag), None):  # Петросяны, Ковальчуки, Толстые
        return _pair(_case(many.normal_form))
    if own:
        return (word, word) if any("Fixd" in p.tag for p in own[:1]) else _pair(word)
    if known:  # «Братство», «Волки», «Империя» — не фамилия
        named = any("Name" in p.tag and {"sing", "nomn"} in p.tag for p in ps) or not any("nomn" in p.tag for p in ps)
        return (word, word) if named else None
    return None if low.endswith("ы") else (word, word)


def _en(word):
    low = word.lower()
    if re.search(r"..(ov|ev|kin)y$|..(ov|ev)s$", low):  # Ulyanovy, Romanovs
        return word[:-1], word[:-1] + "a"
    if re.search(r"..(ov|ev)$", low):
        return word, word + "a"
    if m := re.search(r"sk(ie|iye|iy|ii|y)$", low):
        stem = word[:len(word) - len(m[1])]
        return stem + "y", stem + "aya"
    return word, word


def forms(family):
    """Название семьи → (мужская фамилия, женская) или None: «Ульяновы» → («Ульянов», «Ульянова»), «Белые волки» → None."""
    words = [w for w in WORD.findall(str(family or "")) if w.lower() not in EXTRA]
    if len(words) > 1:  # «Ульяновы RP», «Великие Вороновы»: берём слово, которое точно фамилия во множественном числе
        words = [w for w in words if re.search(r"(ов|ев|ёв|ин|ын)(ы|ых)$", w.lower()) and _proper(w.lower())]
    if len(words) != 1:
        return None
    word = _case(words[0])
    make = _ru if RU.fullmatch(word) else _en if EN.fullmatch(word) else None
    parts = [make(p) for p in word.split("-")] if make else [None]  # Римские-Корсаковы → Римский-Корсаков
    return None if None in parts else tuple("-".join(p[i] for p in parts) for i in (0, 1))


def latin(word):
    """Фамилия латиницей, как пишут в игре: Ульянов → Ulyanov, Вяземский → Vyazemsky, Зайцев → Zaitsev."""
    out = []
    for p in word.lower().split("-"):
        s = FOREIGN.get(p) or re.sub(r"[ыи]й$", "y", p)
        s = re.sub(r"ь(?=е)|й(?=[бвгджзклмнпрстфхцчшщ])", "и", s)       # Васильев, Михайлов
        s = re.sub(r"(^|[аеиоуыэюяьъ])ё", r"\1йо", s)                   # Соловьёв, но Королёв → Korolev
        out.append("".join(LATIN.get(ch, ch) for ch in s))
    return "-".join(s[:1].upper() + s[1:] for s in out)


# ---------- пол ----------
def _back(low):
    """Имя латиницей → как оно могло бы писаться по-русски (только чтобы найти в словаре): ilya → иля, илья."""
    s = re.sub(r"(?<=[aeiou])y$", "й", low)
    for a, b in BACK:
        s = s.replace(a, b)
    s = s.replace("y", "и")
    out = [s, re.sub(r"(?<=[бвгджзклмнпрстфхцчшщ])(?=[яюё])", "ь", s)]
    if s.endswith("и"):
        out += [s + "й", s[:-1] + "й"]  # dmitry → дмитрий, sergei → сергей
    return out


def sexes(name):
    """Чьё имя: {"m"}, {"f"}, оба или пусто — такого имени не знаем."""
    low = name.lower().split("-")[0]
    for w in [low] if RU.fullmatch(low) else [low, *_back(low)]:
        for box, who in ((BOTH, {"m", "f"}), (HE, {"m"}), (SHE, {"f"})):
            if w in box:
                return who
        ps, known = _parse(w)
        got = set()
        for p in ps if known else ():
            if "Name" in p.tag and {"sing", "nomn"} in p.tag:
                got |= {"m", "f"} if "ms-f" in p.tag else {"m"} if p.tag.gender == "masc" else {"f"}
        if got:
            return got
    return set()


def sex(name, old=""):
    """«m», «f» или None: имя → старая фамилия → последняя буква имени."""
    got, low, last = sexes(name), name.lower(), old.lower()
    if len(got) == 1:
        return min(got)
    hard = bool(re.search(r"[бвгджзйклмнпрстфхцчшщbcdfghjklmnpqrstvwxz]$", low))
    if re.search(r"(ова|ева|ёва|[сц]кая|ova|eva|skaya|skaia)$", last) or not hard and re.search(r"(ина|ына|ая|ina|yna)$", last):
        return "f"
    if re.search(r"(ов|ев|ёв|ин|ын|[сц]кий|[сц]кой|ый|ov|ev|sky|skiy|skii|ski)$", last):
        return "m"
    if not got and EN.fullmatch(low):
        return None  # незнакомое имя латиницей: Violet и Akira по последней букве не угадать
    if re.search(r"[аяa]$", low):
        return "m" if got else "f"  # Саша и Женя без подсказки — не женские
    return "m" if hard and not got else None


# ---------- ник ----------
CLEAR = r"(ов|ев|ёв|[сц]кий|[сц]кой|ова|ева|ёва|[сц]кая|ov|ev|sky|skiy|ova|eva|skaya)$"  # это точно фамилия
LIKELY = r"(ин|ын|ина|ына|ко|in|yn|ina|yna|ko)$|" + CLEAR                                  # похоже на фамилию


def _surname_too(low):
    """Это имя бывает и фамилией."""
    return low in ("kim", "smith", "lee", "li", "pak", "park", "ли", "пак") or any("Surn" in p.tag for p in _parse(low)[0])


def split(nick):
    """Где в нике имя и фамилия: → (отрезок имени, отрезок фамилии или None); не понять — None. Прозвища в кавычках, метки в
    скобках и должности через «|» не в счёт, «Петров Иван» и отчества понимаем."""
    flat = re.sub(r"«[^»]*»|\"[^\"]*\"|“[^”]*”", lambda m: " " * len(m[0]), nick)
    pairs, single = [], []
    for part in re.finditer(r"[^|/\\•·,;:\[\](){}<>]+", flat):
        ws = [(part.start() + m.start(), part.start() + m.end()) for m in WORD.finditer(part[0])]
        said = [nick[a:b] for a, b in ws]
        if len(ws) == 1 and said[0].count("-") == 1:  # «Ivan-Petrov»; но «Анна-Мария» — одно имя
            (a, b), (x, y) = ws[0], said[0].split("-")
            if sexes(x) and not sexes(y):
                ws, said = [(a, a + len(x)), (b - len(y), b)], [x, y]
        if len(ws) == 3 and re.search(r"(вич|вна|ична|vich|vna)$", said[1].lower()):
            ws, said = [ws[0], ws[2]], [said[0], said[2]]
        elif len(ws) == 3 and re.search(r"(вич|вна|ична|vich|vna)$", said[2].lower()):
            ws, said = [ws[1], ws[0]], [said[1], said[0]]
        if len(ws) == 2:
            if len(said[1]) == 1 and flat[ws[1][1]:ws[1][1] + 1] == ".":  # «Иван П.»
                ws[1] = (ws[1][0], ws[1][1] + 1)
            one, two = said[0].lower(), said[1].lower()
            if not sexes(one) and sexes(two):
                ws.reverse()  # «Петров Иван», «Цой Виктор»
            elif sexes(one) and sexes(two) and _surname_too(one):
                continue  # «Ким Алексей», «Смит Джон»: где тут имя, не угадать
            elif re.search(CLEAR, one) and not sexes(one) and not re.search(LIKELY, two):
                continue  # фамилия впереди, а второе слово — неизвестно что
            pairs.append((ws[0], ws[1]))
        elif len(ws) == 1 and sexes(said[0]):
            single.append((ws[0], None))
    found = pairs or single
    if len(found) > 1:  # «Иван Петров | Главный Кадровик»
        found = [f for f in found if sexes(nick[slice(*f[0])])]
    return found[0] if len(found) == 1 else None


def _by_template(template, name, surname, number):
    """«Имя Фамилия [ID]» → ник; ID неизвестен — его место с рамкой убираем."""
    said = {"Имя": name, "Фамилия": surname, "ID": number}
    parts = re.split(r"(Имя|Фамилия|ID)", template)
    if not number and "ID" in parts:
        i = parts.index("ID")
        parts[i - 1:i + 2] = [" " if 1 < i < len(parts) - 2 else ""]
    return "".join(said[p] if p in said else p for p in parts).strip()


def change(nick, family, template=None, static=None, sure=False):
    """Ник с фамилией семьи или None. template — «Имя Фамилия [ID]»; без него меняем фамилию прямо в нике, остальное не трогаем.
    sure — ник с сервера, а не из анкеты: там бывает что угодно, поэтому первое слово должно быть известным именем."""
    nick = " ".join(str(nick or "").split())
    pair, where = forms(family), split(nick)
    if pair is None or where is None or template and "Фамилия" not in template:
        return None
    (a, b), last = where
    first, old = nick[a:b], nick[slice(*last)] if last else ""
    if sure and not sexes(first):
        return None
    if EN.fullmatch(first):
        pair = tuple(p if EN.fullmatch(p) else latin(p) for p in pair)
    elif not RU.fullmatch(first) or not RU.fullmatch(pair[0]):
        return None  # имя кириллицей, а фамилия семьи латиницей: по буквам обратно не перевести
    who = sex(first, old) if pair[0] != pair[1] else "m"
    if who is None:
        return None
    surname, numbers = pair[who == "f"], sorted(re.findall(r"\d{1,10}", nick), key=len)
    number = str(static).strip() if str(static or "").strip().isdigit() else numbers[-1] if numbers else ""

    def glue(name):
        if template:
            return _by_template(template, name, surname, number)
        out, at = "", 0
        for x, y, text in sorted([(a, b, name), (*last, surname) if last else (b, b, " " + surname)]):
            out, at = out + nick[at:x] + text, y
        return out + nick[at:]
    name = _case(first)
    extra = len(glue(name)) - MAX
    if extra > 0 and not template:  # не влезло — сначала убираем лишнее (должность, метки)
        return change(nick, family, PLAIN, static, sure)
    if extra > 0:  # всё равно не влезло: ID и фамилия важнее — укорачиваем имя
        name = name[:max(0, len(name) - extra)].rstrip("-'’")
    return glue(name) if name else None
