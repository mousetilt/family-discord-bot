# -*- coding: utf-8 -*-
"""Обращаются ли к Швейцару. Без ИИ: имя с опечатками и в падежах («швецар», «швейцр», «швейцару», «швейцарик»,
«shveitsar»), «бот,» в начале фразы. «Швейцария», «швейцарский» — не обращение.
followup — продолжение разговора без имени: человек только что говорил с ботом в этом канале, и дешёвая модель
решает по смыслу, ему ли новое сообщение (light, ≤60 токенов).
Свои имена бота у семьи — own(bot, guild): поле «Как ещё его звать» на сайте и ник бота на сервере. Имя из нескольких слов («Валерий
Алексеевич Легасов») узнаём по имени, отчеству и короткой форме («Валера»); фамилия семьи отдельно — не обращение: она у всех одна."""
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
    "артем": "тема", "борис": "боря", "вадим": "вадик", "валентин": "валик", "валерий": "валера валерка", "василий": "вася", "виктор": "витя", "виталий": "виталик",
    "владимир": "вова володя", "владислав": "влад владик", "вячеслав": "слава", "геннадий": "гена", "георгий": "гоша жора", "григорий": "гриша", "даниил": "даня данила",
    "дмитрий": "дима димон", "евгений": "женя", "иван": "ваня", "игорь": "игорек", "илья": "илюха", "кирилл": "кирюха", "константин": "костя", "леонид": "леня",
    "максим": "макс", "михаил": "миша", "николай": "коля", "олег": "олежка", "павел": "паша", "петр": "петя", "роман": "рома", "сергей": "серега сережа",
    "станислав": "стас", "степан": "степа", "федор": "федя", "юрий": "юра", "ярослав": "ярик", "анастасия": "настя", "анна": "аня", "валерия": "лера",
    "екатерина": "катя", "елена": "лена", "мария": "маша", "наталья": "наташа", "ольга": "оля", "светлана": "света", "татьяна": "таня"}.items()}
# слова из ника, которые именем не бывают: «Бот семьи Легасовых», «Дворецкий дома»
_PLAIN = frozenset("бот боты bot семья семьи семье семейный клан клана дом дома сервер сервера помощник помощница главный главная старый старая господин "
                   "мистер дядя тетя наш наша мой моя official официальный family discord дискорд для при под над или".split())
_FATHER = re.compile(r"[а-я]{3,}(?:ович|евич|ич|овна|евна|ична)$")  # отчество
_ENDING = re.compile(r"(?:ых|их|ым|ой|ая|ую|ом|ы|и|а|у|е|я)$")


class Names(list):
    """Слова, на которые бот отзывается. sets — по каждому полному имени все его слова («… Легасов» — часть обращения только рядом с именем);
    full — первое полное имя, title — как звать его коротко."""
    sets, full, title = (), "", ""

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


def _split(full, surnames, nick=False):
    """Полное имя → (слова-обращения, остальные его слова)."""
    parts = full.split()
    kin = {_ENDING.sub("", w) for f in surnames for w in map(_low, _WORD.findall(str(f or ""))) if len(w) >= 4 and w not in _PLAIN}
    words, tail = [], []
    for n, p in enumerate(parts):
        w = _low(p)
        if len(parts) == 1 and not nick:  # одно слово ввели сами — значит, так и зовут
            words.append(w)
        elif len(w) < 3 or w in _PLAIN or is_name(w) or _ENDING.sub("", w) in kin:
            tail.append(w)
        elif _FATHER.fullmatch(w) or n == 0 or (p[:1].isupper() and len(w) >= 4):
            words.append(w)
        else:
            tail.append(w)
    if not words and not nick and tail:
        words.append(tail.pop(0))
    for w in list(words):  # «Алексеевич» в речи — «Алексеич», «Иванович» — «Иваныч»
        words += _SHORT.get(w, []) + [re.sub(r"евич$", "еич", re.sub(r"ович$", "ыч", w))]
    return list(dict.fromkeys(words)), tail


@lru_cache(maxsize=256)
def names_of(raw, surnames=(), nick=""):
    """Свои имена бота у семьи (сайт → «Профиль», ключ bot:names; nick — его ник на сервере): «Барон, Кеша» → ["барон", "кеша"]."""
    out, sets = Names(), []
    given = [(n, False) for n in full_names(raw)] + [(n, True) for n in full_names(str(nick or "").replace(",", " "))[:1]]
    for n, is_nick in given:
        words, tail = _split(n, surnames, is_nick)
        if words:
            out += [w for w in words if w not in out]
            sets.append((*words, *tail))
            out.full = out.full or n
            out.title = out.title or next((p for p in n.split() if _low(p) == words[0]), n.split()[0])
    del out[30:]
    out.sets = tuple(sets)
    return out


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
    return any(is_name(w) or is_extra(w, names) for w in _WORD.findall(text[:400]))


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
        elif is_name(w) or is_extra(w, names) or (also and also(w)):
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
