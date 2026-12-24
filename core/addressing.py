# -*- coding: utf-8 -*-
"""Обращаются ли к Швейцару. Без ИИ: имя с опечатками и в падежах («швецар», «швейцр», «швейцару», «швейцарик»,
«shveitsar»), «бот,» в начале фразы. «Швейцария», «швейцарский» — не обращение.
followup — продолжение разговора без имени: человек только что говорил с ботом в этом канале, и дешёвая модель
решает по смыслу, ему ли новое сообщение (light, ≤60 токенов).
Свои имена бота у семьи — own(bot, guild): поле «Как ещё его звать» на сайте и ник бота на сервере. Имя из нескольких слов («Валерий
Алексеевич Легасов») узнаём по имени, отчеству и короткой форме («Валера»); фамилия семьи отдельно — не обращение: она у всех одна.
Имя из поля ловим в любом месте фразы (его ввели нарочно), из ника — только на месте обращения: «Валера, включи», а не «видел Валеру».
Ввели в поле фамилию семьи («Легасов») — она тоже имя только на месте обращения и только в том виде, как ввели: «Легасов, включи», а не
«Легасовы, в войс» и не «у Легасова»."""
import re
from functools import lru_cache

NAME = "швейцар"
FOLLOW_SEC = 90  # сколько после ответа бота следующая фраза того же человека может быть ему без обращения
_WORD = re.compile(r"[a-zа-яё]+", re.I)
_LAT = re.compile(r"^(?:sh|s)v[ae][iyj]?(?:ts|tz|c|z)ar\w*$", re.I)
_NOT = re.compile(r"^(?:швейцари(?:я|и|ю|ей|ях|ям|ями)|швейцар(?:ск|ец|ц|к|ок)\w*)$")  # страна, прилагательное, её жители
_SUFFIX = ("ушка", "ушке", "ушку", "ушки", "ичек", "чику", "чика", "чик", "ику", "ика", "ик", "ом", "ам", "ов", "у",
           "а", "е", "ы", "ь")
# чем может кончаться своё имя: падежи и ласкательное. «Максу», «Максик» — да, «максимум» — уже другое слово
_ENDS = frozenset((*_SUFFIX, "и", "ю", "я", "о", "ем", "ой", "ей", "иком", "ике", "ики", "чиком", "чике", "ушкой", "ок", "ка",
                   "очка", "очке", "очку", "енька"))
_START_BOT = re.compile(r"^\s*(?:бот|ботик|ботяра|помощник)\s*[,!:—-]", re.I)
_START = re.compile(r"^\s*[a-zа-яё]+\s*[,!:.\-—]?\s*", re.I)


def _dist(a, b):
    """Расстояние Левенштейна (короткие слова — быстро и без библиотек)."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def is_name(word):
    """Слово — это имя бота (с опечаткой/в падеже)?"""
    w = str(word or "").lower().replace("ё", "е")
    if len(w) < 5 or _NOT.match(w):
        return False
    if _LAT.match(w):
        return True
    if not w.startswith(("ш", "щ")):
        return False
    stems = {w}
    for s in _SUFFIX:
        if w.endswith(s) and len(w) - len(s) >= 5:
            stems.add(w[:-len(s)])
    return any(_dist(s, NAME) <= (1 if len(s) <= 7 else 2) for s in stems)


# назвали бота «Валерий» — позовут и «Валера»
_SHORT = {k: v.split() for k, v in {
    "александр": "саша саня шура", "алексей": "леша леха", "анатолий": "толя толик", "андрей": "андрюха андрюша", "антон": "антоха", "аркадий": "аркаша",
    "борис": "боря", "вадим": "вадик", "валентин": "валик", "валерий": "валера валерка", "василий": "вася", "виктор": "витя", "виталий": "виталик",
    "владимир": "вова володя", "владислав": "влад владик", "геннадий": "гена", "георгий": "гоша жора", "григорий": "гриша", "даниил": "даня данила",
    "дмитрий": "дима димон", "евгений": "женя", "иван": "ваня", "игорь": "игорек", "илья": "илюха", "кирилл": "кирюха", "константин": "костя", "леонид": "леня",
    "максим": "макс", "михаил": "миша", "николай": "коля", "олег": "олежка", "павел": "паша", "петр": "петя", "роман": "рома", "сергей": "серега сережа",
    "станислав": "стас", "степан": "степа", "федор": "федя", "юрий": "юра", "ярослав": "ярик", "анастасия": "настя", "анна": "аня", "валерия": "лера",
    "екатерина": "катя", "елена": "лена", "мария": "маша", "наталья": "наташа", "ольга": "оля", "татьяна": "таня"}.items()}
# слова из ника и полного имени, которые именем не бывают: «Бот семьи Легасовых», «Дворецкий дома»
_PLAIN = frozenset("бот боты bot семья семьи семье семейный клан клана дом дома сервер сервера помощник помощница главный главная старый старая господин "
                   "админ администратор администрация модератор ассистент секретарь охранник мистер дядя тетя наш наша мой моя official официальный family discord дискорд для при под над или".split())
_FATHER = re.compile(r"[а-я]{3,}(?:ович|евич|ич|овна|евна|ична)$")  # отчество
_ADJ = re.compile(r"(?:ый|ий|ой|ая|яя|ое|ее|ые|ие)$")  # «Личный Секретарь», «Ульяновский»: прилагательное — не имя
_LATIN = str.maketrans({"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
                        "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y",
                        "ь": "", "э": "e", "ю": "yu", "я": "ya"})
_HEY = re.compile(r"\W*(?:(?:эй|ну|а|и|о|ой|так|слушай|слышь|короче|алло|ало|привет|здравствуй|здорово|пожалуйста|блин)\W+){1,3}", re.I)
_ENDING = re.compile(r"(?:ых|их|ым|ой|ая|ую|ом|ы|и|а|у|е|я)$")


class Names(list):
    """Слова, на которые бот отзывается. sets — по каждому полному имени все его слова («… Легасов» — часть обращения только рядом с именем);
    full — первое полное имя, title — как звать его коротко."""
    sets, full, title = (), "", ""
    # считаются только на месте обращения. Из ника: "name" — имя человека, "word" — просто слово; "kin" — ввели фамилию семьи
    soft: dict[str, str] = {}

    def mates(self, word):
        """Слова того же полного имени, что и word."""
        return next((x for x in self.sets if is_extra(word, x)), ())


def full_names(raw):
    """Имена, как их ввели: «барон, Валерий Алексеевич Легасов» → ["Барон", "Валерий Алексеевич Легасов"]."""
    out = []
    for x in str(raw or "").replace(";", ",").split(","):
        n = " ".join(_WORD.findall(x))[:40].strip()
        if len(n) >= 3 and n.lower() not in {o.lower() for o in out}:
            out.append(n[:1].upper() + n[1:])
    return out[:10]


def _low(w):
    return str(w).lower().replace("ё", "е")


def _people():
    """Имена людей: по ним в нике отличаем «Валерий Алексеевич» от «Личный Секретарь»."""
    from .forum import FULL_NAMES
    return frozenset(_SHORT) | frozenset(x for v in _SHORT.values() for x in v) | frozenset(map(_low, FULL_NAMES.split() if isinstance(FULL_NAMES, str) else FULL_NAMES))


def _kin(surnames):
    """Фамилия семьи во всех видах: «Легасовы», «Легасовых», «Legasov»."""
    out = {_ENDING.sub("", w) for f in surnames for w in map(_low, _WORD.findall(str(f or ""))) if len(w) >= 4 and w not in _PLAIN}
    return out | {w.translate(_LATIN) for w in out}


def _more(words):
    """К именам — короткие формы, к отчествам — разговорные («Алексеевич» → «Алексеич», «Иванович» → «Иваныч»)."""
    for w in list(words):
        words += _SHORT.get(w, [])
        words.append(re.sub(r"евич$", "еич", re.sub(r"ович$", "ыч", w)))
    return list(dict.fromkeys(words))


def _split(full, surnames):
    """Имя из поля на сайте → (слова-обращения, остальные его слова)."""
    parts, kin, words, tail = full.split(), _kin(surnames), [], []
    if len(parts) == 1:  # одно слово ввели сами — значит, так и зовут
        return _more([_low(parts[0])]), []
    for n, p in enumerate(parts):
        w = _low(p)
        person = w in _people() or _FATHER.fullmatch(w)
        if not person and (len(w) < 3 or w in _PLAIN or is_name(w) or _ENDING.sub("", w) in kin or _ADJ.search(w)):
            tail.append(w)
        elif person or n == 0 or (p[:1].isupper() and len(w) >= 4):
            words.append(w)
        else:
            tail.append(w)
    if not words and tail:  # «Личный Секретарь» ввели сами — зовут, значит, секретарём
        words.append(next((w for w in reversed(tail) if not _ADJ.search(w) and _ENDING.sub("", w) not in kin), tail[0]))
        tail.remove(words[0])
    return _more(words), tail


def _from_nick(nick, surnames):
    """Ник бота на сервере → (слова-обращения, остальные, "name" · "word"). «Швейцар», «Бот семьи Легасовых», «Личный Секретарь» — не имя."""
    parts, kin = [_low(p) for p in _WORD.findall(str(nick or ""))], _kin(surnames)
    if not parts or any(is_name(w) for w in parts):
        return [], [], ""
    people = [w for w in parts if (w in _people() and _ENDING.sub("", w) not in kin) or _FATHER.fullmatch(w)]
    if people:
        return _more(people), [w for w in parts if w not in people], "name"
    word = next((w for w in parts if len(w) >= 4 and w not in _PLAIN and _ENDING.sub("", w) not in kin and w not in kin and not _ADJ.search(w)), None)
    return ([word], [w for w in parts if w != word], "word") if word else ([], [], "")


@lru_cache(maxsize=256)
def names_of(raw, surnames=(), nick=""):
    """Свои имена бота у семьи (сайт → «Профиль», ключ bot:names; nick — его ник на сервере): «Барон, Кеша» → ["барон", "кеша"]."""
    out, sets, soft = Names(), [], {}
    kin = _kin(surnames)
    given = [(n, *_split(n, surnames), "kin" if " " not in n and _ENDING.sub("", _low(n)) in kin else "") for n in full_names(raw)]
    words, tail, level = _from_nick(nick, surnames)
    if words:
        given.append((" ".join(_WORD.findall(str(nick))), words, tail, level))
    for n, words, tail, level in given:
        soft.update({w: level for w in words if level and w not in out})
        out += [w for w in words if w not in out]
        sets.append((*words, *tail))
        out.full = out.full or n
        out.title = out.title or next((p for p in n.split() if _low(p) == words[0]), n.split()[0])
    del out[30:]
    out.sets, out.soft = tuple(sets), soft
    return out


def _hit(text, m, names):
    """Слово m во фразе — обращение по одному из своих имён? Слово из ника — только у запятой, имя человека из ника и фамилия семьи из
    поля — ещё и в начале фразы."""
    if not is_extra(m.group(0), names):
        return False
    soft = getattr(names, "soft", None) or {}
    word = _low(m.group(0))
    # фамилия семьи в другом виде («Легасовы», «Легасова») — это о людях, а не к боту
    levels = [soft.get(n) for n in names if is_extra(word, (n,)) and (soft.get(n) != "kin" or len(word) == len(n))]
    if not levels:
        return False
    if not all(levels):
        return True
    before, after = text[:m.start()], text[m.end():]
    if re.match(r"\s*[,!]", after) or re.search(r"[,!?]\s*$", before):
        return True
    return ("name" in levels or "kin" in levels) and (not _WORD.search(before) or bool(_HEY.fullmatch(before)))


def own(bot, guild):
    """Имена бота на этом сервере: свои из настроек и его ник."""
    try:
        raw, nick = bot.db.gget(guild.id, "bot:names") or "", getattr(getattr(guild, "me", None), "nick", None)
        fam = bot.family(guild) or {}
        kin = tuple(str(fam.get(k) or "") for k in ("name", "gen"))  # фамилия семьи — не имя бота
        return names_of(str(raw), kin, nick if isinstance(nick, str) else "")
    except Exception:  # noqa: BLE001 — нет сервера или базы: остаётся обычное имя
        return Names()


def call_name(bot, guild):
    """Как звать бота на этом сервере: «Валерий» или «Швейцар»."""
    return own(bot, guild).title or "Швейцар"


def is_extra(word, names):
    """Слово — одно из своих имён семьи (в падеже, ласкательно или с одной опечаткой)?"""
    w = str(word or "").lower().replace("ё", "е")
    for n in names or ():
        if w == n:
            return True
        if len(n) >= 4 and w.startswith(n) and w[len(n):] in _ENDS:
            return True
        if len(n) >= 5 and abs(len(w) - len(n)) <= 1 and _dist(w, n) <= 1:
            return True
    return False


def called(text, names=()):
    """Обратились к боту по имени (где угодно во фразе) или «бот, …» в начале. names — свои имена семьи."""
    text = str(text or "")
    if _START_BOT.match(text):
        return True
    text = text[:400]
    return any(is_name(m.group(0)) or _hit(text, m, names) for m in _WORD.finditer(text))


def strip_call(text, names=()):
    """Убрать обращение в начале («Швецар, включи…» → «включи…»)."""
    text = str(text or "")
    m = _START_BOT.match(text)
    if m:
        return text[m.end():].strip()
    m = _START.match(text)
    first = _WORD.match(text.strip())
    if m and first and (is_name(first.group(0)) or is_extra(first.group(0), names)):
        text, mates = text[m.end():].strip(), names.mates(first.group(0)) if isinstance(names, Names) else ()
        while mates and (w := _WORD.match(text)) and is_extra(w.group(0), mates):  # «Валерий Алексеевич, …» — одно обращение
            text = _START.sub("", text, count=1).strip()
        return text
    return text.strip()


def spans(text, names=(), also=None):
    """Где во фразе обращение → [(начало, конец)]. Соседние слова одного имени — одно обращение. also(слово) — ещё одна проверка (голос)."""
    text, out, mates = str(text or "")[:600], [], ()
    for m in _WORD.finditer(text):
        w = m.group(0)
        if mates and not text[out[-1][1]:m.start()].strip() and is_extra(w, mates):
            out[-1] = (out[-1][0], m.end())
        elif is_name(w) or _hit(text, m, names) or (also and also(w)):
            out.append((m.start(), m.end()))
            mates = names.mates(w) if isinstance(names, Names) else ()
        else:
            mates = ()
    return out


FOLLOW_SYSTEM = """Ты решаешь, обращается ли человек к боту-помощнику «Швейцар» в общем чате Discord. Ниже — его
недавний разговор с ботом и новое сообщение ЭТОГО ЖЕ человека (без обращения по имени). to_bot=true, если это
продолжение разговора с ботом: ответ на его реплику, уточнение просьбы («а теперь громче», «нет, в балкон», «и Петю
тоже»), новая просьба к нему или вопрос ему. to_bot=false, если человек говорит с другими людьми, о своём, реагирует
на чужое сообщение или просто ставит «ок/ахах/спс» (на «спасибо» отвечать не нужно). Сомневаешься — false.
Верни JSON: {"to_bot": true|false}"""


def follow_prompt(turns, chat, text):
    hist = "\n".join(f"Человек: {q}\nБот: {a}" for q, a in turns[-3:])
    return (f"{chat}Разговор с ботом:\n{hist}\n\nНовое сообщение человека: {str(text)[:300]}")
