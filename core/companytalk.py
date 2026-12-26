# -*- coding: utf-8 -*-
"""Компания семьи словами: частые фразы без ИИ («мы сдали рыбу», «что по контрактам?») и готовые ответы. Счёт — core/company.
Здесь нет Discord: имена людей подставляет тот, кто зовёт (who: id → строка или None — человек ушёл, в списке он не нужен)."""
import re

from core import company as co, gameapi
from core.parse import parse_left, parse_span

WHICH = "Какой именно контракт сдали"  # по этим словам узнаём свой вопрос: ответ «рыбу» — это отметка
WHICH_TAKE = "Какой именно контракт взяли"
OFF = "Учёт контрактов компании у семьи выключен (сайт → «Модули» → «Компания»)."
_WORD = re.compile(r"[a-zа-я0-9]+")
# Без ИИ засчитываем только ясное «мы сдали рыбу»: лишняя отметка портит общий счёт семьи, поэтому слова — точными формами
# («почти» не «почта», «травма» не «травы», «карьеру» не «карьер»), а сомнительное отдаём ИИ.
_FAST = {w: k for k, forms in {
    "fish": "рыба рыбу рыбы рыбой рыбе рыбку", "herbs": "трав трава траву травы травой травам ягоды ягоду ягод клубника клубнику клубники",
    "city": "перевозки перевозку перевозка перевозок перевозкам такси автобус мусоровоз",
    "build": "стройка стройку стройки стройкой стройке шахта шахту шахты карьер карьере", "scrap": "вторсырье вторсырья",
    "crop": "урожай урожая", "shroom": "грибы грибов грибам", "ore": "руда руду руды руде", "wood": "лесозаготовка лесозаготовку лесозаготовки лес леса",
    "post": "доставка доставку доставки доставке", "service": "службы службам"}.items() for w in forms.split()}
# полное название — одним словом
_TITLES = [(re.compile(rx), w) for rx, w in (
    (r"\bдар(?:ы|ов|ам) реки\b", "рыба"), (r"\bтрав\w{1,3} и ягод\w*\b", "травы"), (r"\bстройк\w и шахт\w\b", "стройка"),
    (r"\bгородск\w+ перевоз\w+\b", "перевозки"), (r"\bгородск\w+ служб\w*\b", "службы"), (r"\bтих\w+ охот\w*\b", "грибы"))]
_DID = re.compile(r"(?:сдал|закрыл|выполнил|добил)[аи]?")
# эти слова — отметка, только если назван сам контракт: «закончил таксовать» и «стройка закрыта» — не о сдаче
_DID_CONTRACT = re.compile(r"(?:завершил|закончил|сделал)[аи]?|сдан[аоы]?|закрыт[аоы]?|выполнен[аоы]?|готов[аоы]?")
_TELL = re.compile(r"^(?:отметь|запиши|засчитай|запомни)(?:те)? что ")
_TOOK = re.compile(r"(?:взял|начал)[аи]?")
# «взяли такси», «начал карьеру» — чаще не о контракте: без слова «контракт» решает ИИ
_NOT_TAKEN = {"такси", "автобус", "мусоровоз", "карьер", "карьере", "лес", "леса"}
# во фразе об отметке, кроме глагола и контракта, может быть только это: «сдал рыбу Пете», «почти сдали», «ну что, сдали» — не наше
_FILL = set("мы я уже контракт контракты контракта контракту всей семьей наконец все вместе и сегодня сейчас еще раз повторно заново второй "
            "компании для пожалуйста ура".split())
_FILL_TAKE = _FILL - {"наконец", "ура"} | {"в", "работу", "делать", "выполнять"}
_ASK = set("что как чо че там у нас по с со нам нашей наш наши наша компании компания компанией когда снова опять можно брать взять берем "
           "возьмем сейчас сегодня скоро сколько осталось до следующего класса класс классу рейтинг рейтинга хр xp опыта опыт буквы c с b в б плюс "
           "минус нужно надо еще почем цене цена цены цену какой какая какие каких какую покупать купить закупать закупаться брали для "
           "выгодно выгоднее дешевле кто сдавал сдавали сдал сдали сдает сдала закрыл закрыли неделю неделе за эту этой на больше всех топ "
           "покажи скажи расскажи подскажи дела обстоят статус и а ну же ли есть все раз последний открыт открыты открыто доступны доступен "
           "свободны свободен работе готов готовы перерыв перерыва перерыве кд кулдаун откат участникам делать пойти пойдем чем где из то".split())
_XP = re.compile(r"(?:(?:запиши|поставь|отметь|обнови)\w*\s+)?(?:(?:у|в|для)\s+)?(?:(?:рейтинг|опыт)\s+)?(?:нашей\s+)?компани[ияюе]\s+(?:(?:сейчас|уже|теперь|стало|рейтинг|опыт)\s+)*"
                 r"(\d[\d ]{0,8}?)\s*(xp|хр|икспи|экспы|опыта|рейтинга|очков)?")
# перерыв поправляет руководство: приказ («поставь КД на рыбу 3 часа», «сними КД с трав») или ясное утверждение («у трав КД ещё 40 минут»)
_K, _CD = r"(?:контракт\w* )?(?:(?:на|у|для|по|с) )?(?P<k>[а-я]+)", r"(?:кд|перерыв|кулдаун)"
_PUT = r"(?:поставь|выставь|установи|поменяй|измени|смени|сделай)(?:те)?"
_REST_PUT = [re.compile(rx) for rx in (
    rf"{_PUT} {_CD} (?:на|у|для|по) {_K} (?P<t>.+)", rf"{_PUT} (?:на|у|для) {_K} {_CD} (?P<t>.+)")]
_REST_IS = re.compile(rf"(?:на|у|по) {_K} (?:сейчас )?{_CD} (?P<t>.+)")
_REST_OFF = re.compile(rf"(?:сними|убери|сбрось|обнули)(?:те)? {_CD} (?:на|у|для|по|с) {_K}")
_REST_FREE = re.compile(rf"{_K} (?:уже |снова )?можно (?:брать|взять)(?: (?:уже|снова|сейчас))?")
_UNDO = re.compile(r"(?:ой\s+)?(?:я\s+)?(?:ошибся|ошиблась|отмени|отмена|верни)(?:\s+(?:ошибся|ошиблась|отмени|верни|последнее|это|отметку|контракт|как было|пожалуйста))*")


def _clean(text):
    return " ".join(_WORD.findall(str(text or "").lower().replace("ё", "е")))


def _line(text):
    """Слова фразы: полные названия контрактов — одним словом, «только что» убрано."""
    line = _clean(text)
    for rx, w in _TITLES:
        line = rx.sub(w, line)
    return " ".join(line.replace("только что", " ").split())


def _keys(words):
    return list(dict.fromkeys(_FAST[w] for w in words if w in _FAST))


def _marked(line, spoken):
    """Фраза целиком о том, что контракт сдан → [ключи] ([] — контракт не назван), иначе None. spoken — голос без знаков препинания:
    «рыбу сдали» может быть вопросом, поэтому нужно «мы», «я» или слово «контракт»."""
    told = bool(_TELL.match(line))
    words = _TELL.sub("", line).split()
    named = any(w.startswith("контракт") for w in words)
    done = [i for i, w in enumerate(words) if _DID.fullmatch(w) or named and _DID_CONTRACT.fullmatch(w)]
    keys, fill = _keys(words), _FILL | ({"на", "по", "про"} if named else set())
    if not done or not (keys or named) or any(w not in fill and w not in _FAST and i not in done for i, w in enumerate(words)):
        return None
    sure = told or named or "мы" in words or "я" in words
    first = next((i for i, w in enumerate(words) if w in _FAST), len(words))
    if not sure and (spoken or first < done[0]):
        return None
    return keys


def _taken(line, spoken):
    """Фраза целиком о том, что контракт взяли в работу → [ключи] ([] — не назван), иначе None. Правила — как у _marked."""
    told = bool(_TELL.match(line))
    words = _TELL.sub("", line).split()
    named = any(w.startswith("контракт") for w in words)
    verb = [i for i, w in enumerate(words) if _TOOK.fullmatch(w)]
    keys, fill = _keys(words), _FILL_TAKE | ({"на", "по", "про"} if named else set())
    if not verb or not (keys or named) or any(w not in fill and w not in _FAST and i not in verb for i, w in enumerate(words)):
        return None
    if not named and _NOT_TAKEN & set(words):
        return None
    first = next((i for i, w in enumerate(words) if w in _FAST), len(words))
    if not (told or named or "мы" in words or "я" in words or "работу" in words) and (spoken or first < verb[0]):
        return None
    return keys


def answer(text):
    """Ответ на наш вопрос «какой именно контракт?» → ключи. Не чистый ответ («рыбу не сдавали», «почём рыба?») — [] (решит ИИ)."""
    words = _line(text).split()
    clean = all(w in _FAST or w in ("это", "контракт", "на", "по", "и", "мы", "сдали", "закрыли", "сдал", "сдала", "взяли", "взял", "взяла") for w in words)
    return _keys(words) if clean and "?" not in str(text or "") and len(words) <= 8 else []


def key_of(value):
    """Контракт из поля действия: ключ, название или слова человека."""
    v = str(value or "").strip().lower()
    return v if v in co.CONTRACTS else co.find(v)


def undo_words(text):
    return bool(_UNDO.fullmatch(_clean(text)))


def _rest(said, voice):
    """Фраза целиком о перерыве контракта → действие company_rest или None. Просто сказанное, а не приказ, легко спутать с вопросом:
    голосом такое решает ИИ, «рыбу можно брать сейчас» без точки — тоже."""
    line = " ".join(said.lower().replace("ё", "е").split())
    end, line = line[-1:], line.rstrip(" .!")
    for rx, w in _TITLES:
        line = rx.sub(w, line)
    line = re.sub(r",? пожалуйста$", "", line)
    told = _TELL.sub("", re.sub(r"[,:] ", " ", line)) if _TELL.match(re.sub(r"[,:] ", " ", line)) else None
    if m := _REST_OFF.fullmatch(line):
        when = "0"
    elif m := next((m for rx in _REST_PUT if (m := rx.fullmatch(line))), None):
        when = m["t"]
    elif m := None if voice and not told else _REST_IS.fullmatch(told or line):
        when = m["t"]
    elif m := _REST_FREE.fullmatch(told or line) if told or not voice and end in (".", "!") else None:
        when = "0"
    key = _FAST.get(m["k"]) if m else None
    if not key or not 0 <= (parse_left(when) if parse_left(when) is not None else -1) <= co.REST_MAX:
        return None
    sec = parse_span(when)  # «в 21:30» — время на часах: считаем, когда будем записывать
    return {"type": "company_rest", "contract": key, **({"at": when} if sec is None else {"minutes": round(sec / 60)})}


def intent(text, voice=False):
    """Фраза целиком о контрактах компании → действия помощника; что-то ещё в ней есть — None (пусть решает ИИ)."""
    said, line = str(text or "").strip(), _line(text)
    words = line.split()
    if not words or len(words) > 14:
        return None
    if "?" not in said and (m := _XP.fullmatch(line)) and (m[2] or "рейтинг" in line or "опыт" in line):
        return [{"type": "company_set", "xp": int(m[1].replace(" ", ""))}]
    if "?" not in said and (rest := _rest(said, voice)):
        return [rest]
    if "?" not in said:
        spoken = voice and not re.search(r"[.,!]", said)
        for kind, understand in (("contract_done", _marked), ("contract_take", _taken)):
            if (told := understand(line, spoken)) is not None:
                return [{"type": kind, "contract": k} for k in told] or [{"type": kind}]
    keys = _keys(words)
    rest = [w for w in words if w not in _FAST]
    about_contract = any(w.startswith("контракт") for w in words)
    asks = "?" in said or any(w in ("кто", "когда", "что", "какие", "какой", "сколько") for w in words)
    if all(w.startswith("контракт") or w in _ASK for w in rest) and len(keys) < 2:
        firm = "компани" in line or about_contract
        klass = re.search(r"\bдо\b.*\bкласс", line) or ("компани" in line and re.search(r"\b(?:класс|рейтинг|опыт|xp|хр)", line))
        if klass and not keys:
            return [{"type": "company", "about": "class"}]
        if keys and (firm or re.search(r"\b(?:когда|снова|перерыв\w*|кд|кулдаун|откат)\b", line)):
            return [{"type": "company", "contract": keys[0]}]
        if firm and not keys and (asks or re.match(r"(?:покажи|скажи|расскажи|подскажи|статус|топ|контракты$)", line)):
            top = re.search(r"\bкто\b|\bтоп\b", line)
            return [{"type": "company", **({"about": "top"} if top else {})}]
    return None


# ---------- почему отметить нельзя ----------
def refuse(db, gid, a):
    """Почему действие не выполнить (contract_take · contract_done · company_set · company_rest) или None."""
    if a["type"] == "company_set":
        return None if number(a.get("xp")) is not None else "Не понял рейтинг. Скажи числом, как в игре: «у компании 120 XP»."
    key = key_of(a.get("contract"))
    if key is None:
        names = [co.CONTRACTS[k].short.lower() for k in co.opened(db, gid)]
        which = {"contract_done": WHICH, "contract_take": WHICH_TAKE}.get(a["type"], "У какого контракта поправить перерыв")
        return f"{which}: {', '.join(names[:-1])}{' или ' if len(names) > 1 else ''}{names[-1]}?"
    if key not in co.opened(db, gid):
        c = co.CONTRACTS[key]
        return (f"Контракт «{c.name}» у компании не открыт (нужен класс {c.cls} и лицензия), поэтому не записал. Уже купили лицензию — "
                "пусть руководство отметит контракт открытым на панели компании.")
    if a["type"] == "company_rest":
        sec = rest_sec(a.get("minutes"), a.get("at"))
        if sec is None:
            return "Не понял, через сколько можно брать. Скажи, например: «поставь КД на рыбу 3 часа», «… до 21:30» или «рыбу можно брать сейчас»."
        if sec > co.REST_MAX:
            return "Перерыв длиннее 8 часов не ставлю: в игре он не бывает дольше. Уже кончился — скажи «можно брать сейчас»."
    return None


def rest_sec(m, at):
    """Через сколько секунд контракт можно брать (поля minutes или at действия) или None. Модель может прислать в minutes и слова."""
    if at and (sec := parse_left(at)) is not None:
        return sec  # названо время на часах — оно точнее: рядом с ним модель иногда пишет minutes: 0
    if m is None or isinstance(m, bool) or str(m).strip() == "":
        return None
    s = str(m).strip()
    return round(float(s) * 60) if re.fullmatch(r"\d{1,6}(?:\.\d+)?", s) else parse_left(s)


def number(v):
    s = re.sub(r"[\s_]|xp$|хр$", "", str(v if v is not None else "").lower())
    return int(s) if s.isdecimal() and int(s) <= 1_000_000 else None


# ---------- изменения ----------
class Gone(Exception):
    """Отменять нечего: отметку уже убрали."""


class Back:
    """Откат отметки: свою ошибку отменяет и рядовой — по этому классу помощник узнаёт, что отменяют именно её."""

    def __init__(self, db, gid, did, uid, after):
        self.db, self.gid, self.did, self.uid, self.after = db, gid, did, uid, after

    async def __call__(self):
        if co.undo(self.db, self.gid, self.did, self.uid) is None:
            raise Gone("этой отметки уже нет")
        self.after()


class BackTake(Back):
    """Откат взятия: снимаем с работы, если его с тех пор не сдали и не сняли."""

    def __init__(self, db, gid, key, num, uid, after):
        super().__init__(db, gid, num, uid, after)
        self.key = key

    async def __call__(self):
        if not co.untake(self.db, self.gid, self.key, self.did, self.uid):
            raise Gone("контракт уже не в работе")
        self.after()


class BackRest(Back):
    """Откат правки перерыва: возвращаем прежнее время, если его с тех пор не трогали и контракт не сдавали."""

    def __init__(self, db, gid, key, old, after):
        super().__init__(db, gid, 0, 0, after)
        self.key, self.old = key, old  # old — {настройка: прежнее значение или None}
        self.mine = self.now()

    def now(self):
        r = co.last(self.db, self.gid, self.key)
        return *(self.db.gget(self.gid, f"company:{x}:{self.key}") for x in ("rest", "early")), r["id"] if r else 0

    async def __call__(self):
        if self.now() != self.mine:
            raise Gone("перерыв с тех пор уже изменился")
        with self.db.tx():
            for name, was in self.old.items():
                self.db.gdel(self.gid, name) if was is None else self.db.gset(self.gid, name, was)
        self.after()


def set_rest(db, gid, key, sec, after, voice=False, now=None):
    """→ (ответ, строка для журнала, как вернуть прежнее)."""
    now = int(now or co.time.time())
    old, was = {k: db.gget(gid, k) for k in (f"company:rest:{key}", f"company:early:{key}")}, co.ready_at(db, gid, key, now)
    co.set_rest(db, gid, key, now + sec, now)
    return (co.rest_text(key, now + sec, now, not voice), co.rest_note(key, was, co.ready_at(db, gid, key, now)),
            BackRest(db, gid, key, old, after))


def set_xp(db, gid, value):
    """→ (ответ, как вернуть прежнее число)."""
    old = {k: db.gget(gid, k) for k in ("company:xp", "company:xp_ts")}
    co.set_xp(db, gid, value)

    def back():
        with db.tx():
            for k, v in old.items():
                db.gdel(gid, k) if v is None else db.gset(gid, k, v)
    return "🏢 Записал. " + rating(db, gid), back


# ---------- справки ----------
def money(n):
    return f"{int(n):,} ₽".replace(",", " ")


def many(n):
    return "контракт" if n % 10 == 1 and n % 100 != 11 else "контракта" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "контрактов"


def _when(ts, voice, now=None):
    return co.about(ts, not voice, now)


def _working(w, who, voice):
    """«до 17:47, взял Ваня» — о контракте в работе."""
    till, name = w["ts"] + co.WORK, who(w["by_id"]) if w["by_id"] else None
    return f"до {co.clock(till, till) if voice else f'<t:{till}:t>'}" + (f", взял {name}" if name else "")


def rating(db, gid):
    v = co.xp(db, gid)
    cls, nxt, need = co.rank(v)
    n = co.left(v)
    return f"Рейтинг компании — **{v}**{f' из {need}' if need else ''}, класс **{cls}**" + \
        (f". До класса {nxt} — ещё {n} {many(n)}." if nxt else ".")


def pace(db, gid, now=None):
    per, eta = co.pace(db, gid, now)
    if not per:
        return "Когда будет следующий класс, пока не скажу: мало отметок." if co.left(co.xp(db, gid)) else ""
    day = co.dt.datetime.fromtimestamp(eta, co.MSK).strftime("%d.%m") if eta else ""
    return f"Темп — {str(per).replace('.', ',')} в день" + (f", следующий класс — примерно {day}." if day else ".")


def top(db, gid, who, now=None):
    now = int(now or co.time.time())
    rows = [(n, c) for uid, c in co.top(db, gid, now - 7 * 86400, 200) if (n := who(uid))][:10]
    n = co.count(db, gid, now - 7 * 86400)
    return f"За неделю сдали {n} {many(n)}" + (": " + ", ".join(f"{w} — {c}" for w, c in rows) + "." if rows else ".")


def board(db, gid, who, voice=False, about=None, now=None):
    """Справка о компании: about — class (рейтинг и темп) · top (кто сколько сдал) · иначе всё. voice — коротко, без меток."""
    head = " ".join(x for x in (rating(db, gid), pace(db, gid, now)) if x)
    if about == "class":
        return "🏢 " + head
    if about == "top":
        return "🏢 " + top(db, gid, who, now)
    works = {k: w for k in co.opened(db, gid) if (w := co.work(db, gid, k, now))}
    items = [(co.CONTRACTS[k], co.ready_at(db, gid, k, now)) for k in co.opened(db, gid) if k not in works]
    free = [c.name if voice else f"{c.icon} {c.name}" for c, at in items if not at]
    busy = [f"{'' if voice else c.icon + ' '}{c.name} — {_when(at, voice, now)}" for c, at in sorted(items, key=lambda x: x[1]) if at]
    out = [("Можно брать: " if voice else "✅ Можно брать: ") + ", ".join(free) + "." if free else "Свободных контрактов сейчас нет." if works else "Сейчас все контракты на перерыве."]
    if works:
        out.append(("В работе: " if voice else "🔵 В работе: ") + ", ".join(
            f"{'' if voice else co.CONTRACTS[k].icon + ' '}{co.CONTRACTS[k].name} — {_working(w, who, voice)}" for k, w in works.items()) + ".")
    if busy:
        out.append(("Перерыв закончится: " if voice else "⏳ Перерыв закончится: ") + ", ".join(busy) + ".")
    if voice:
        return " ".join([*out, rating(db, gid)])
    out = ["🏢 " + head, *out, "📊 " + top(db, gid, who, now)]
    if buy := co.licences(db, gid):
        out.append("🔓 По классу уже можно купить: " + ", ".join(f"{co.CONTRACTS[k].name} — {money(p)}" for k, p in buy) + ".")
    return "\n".join(out)


def contract(db, gid, key, who, voice=False, now=None):
    """Справка об одном контракте: что сделать, когда можно брать, деньги, почём покупать."""
    c, now = co.CONTRACTS[key], int(now or co.time.time())
    is_open, at, r = key in co.opened(db, gid), co.ready_at(db, gid, key, now), co.last(db, gid, key)
    out = [f"{c.icon} **{c.name}** — {c.goal}."]
    if not is_open:
        out.append(f"У компании ещё не открыт: нужен класс {c.cls}" + (f", лицензия стоит {money(c.licence)}." if c.licence else "."))
    else:
        w = co.work(db, gid, key, now)
        out.append(f"Сейчас перерыв, снова можно брать {_when(at, voice, now)}." if at else
                   f"Сейчас в работе {_working(w, who, voice)}." if w else "Можно брать прямо сейчас.")
    if not voice:
        out.append(f"Участникам на всех — {money(co.pay(key))}: компания забирает {co.SHARE}% награды.")
    limit, offers = co.ceiling(key), co.offers(db, gid, key)
    if limit:
        out.append(f"Покупать — не дороже {money(limit)} за {'кг' if c.unit == 'кг' else 'штуку'}, иначе участники в минусе.")
        good = [x for x in offers if x[2] is None or x[2] > 0]
        if good:
            out.append("Дешевле всего на маркетплейсе: " + ", ".join(
                f"{n} — {money(p)}" + (f" (останется {money(rest)})" if rest is not None else "") for n, p, rest in good[:1 if voice else 3])
                + (" за штуку, а сдаём килограммами — смотри на вес." if c.unit == "кг" else "."))
        elif offers:
            n, p, _ = offers[0]
            out.append(f"Сейчас покупать невыгодно: дешевле всего {n} — {money(p)}.")
        if offers and not voice:
            out.append(gameapi.source(db, gid))
    if r and not voice:
        people = [x for u in co.mates(db, r["id"]) if (x := who(u))]
        out.insert(-1 if out[-1].startswith("-#") else len(out), f"Последний раз сдали <t:{r['ts']}:R>" + (f": {', '.join(people[:20])}." if people else "."))
    return (" " if voice else "\n").join(out)
