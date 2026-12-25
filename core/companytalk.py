# -*- coding: utf-8 -*-
"""Компания семьи словами: частые фразы без ИИ («мы сдали рыбу», «что по контрактам?») и готовые ответы. Счёт — core/company.
Здесь нет Discord: имена людей подставляет тот, кто зовёт (who: id → строка или None — человек ушёл, в списке он не нужен)."""
import re

from core import company as co, gameapi

WHICH = "Какой именно контракт сдали"  # по этим словам узнаём свой вопрос: ответ «рыбу» — это отметка
OFF = "Учёт контрактов компании у семьи выключен (сайт → «Модули» → «Компания»)."
_WORD = re.compile(r"[a-zа-я0-9]+")
_DONE = re.compile(r"(?:сдал|закрыл|выполнил|сделал|завершил|закончил|добил)[аио]?|сдан[аоы]?|закрыт[аоы]?|выполнен[аоы]?|отмет(?:ь|ьте)")
_AGAIN = re.compile(r"\bеще раз\b|\bповторно\b|\bзаново\b|\bвторой раз\b")
# во фразе об отметке, кроме глагола и контракта, может быть только это: «сдал рыбу Пете», «закрыли лес на рынке» — уже не о том
_FILL = set("мы я уже только что контракт контракты контракта контракту всей семьей наконец все там на по у нас наш наши и ок так ну еще раз "
            "повторно заново второй компании для пожалуйста сейчас".split())
_ASK = set("что как чо че там у нас по с со нам нашей наш наши наша компании компания компанией когда снова опять можно брать взять берем "
           "возьмем сейчас сегодня скоро сколько осталось до следующего класса класс классу рейтинг рейтинга хр xp опыта опыт буквы c с b в б плюс "
           "минус нужно надо еще почем цене цена цены цену какой какая какие каких какую покупать купить закупать закупаться брали для "
           "выгодно выгоднее дешевле кто сдавал сдавали сдал сдали сдает сдала закрыл закрыли неделю неделе за эту этой на больше всех топ "
           "покажи скажи расскажи подскажи дела обстоят статус и а ну же ли есть все раз последний открыт открыты открыто доступны доступен "
           "свободны свободен готов готовы перерыв перерыва перерыве кд кулдаун откат участникам делать пойти пойдем чем где из то".split())
# части названий: сами по себе контракт не называют
_NAME = ("дары", "даров", "ягод", "городск", "тих", "охот", "служб")
_XP = re.compile(r"(?:(?:запиши|поставь|отметь|обнови)\w*\s+)?(?:(?:у|в|для)\s+)?(?:(?:рейтинг|опыт)\s+)?(?:нашей\s+)?компани[ияюе]\s+(?:(?:сейчас|уже|теперь|стало|рейтинг|опыт)\s+)*"
                 r"(\d[\d ]{0,8}?)\s*(xp|хр|икспи|экспы|опыта|рейтинга|очков)?")
_UNDO = re.compile(r"(?:ой\s+)?(?:я\s+)?(?:ошибся|ошиблась|отмени|отмена|верни)(?:\s+(?:ошибся|ошиблась|отмени|верни|последнее|это|отметку|контракт|как было|пожалуйста))*")


def _clean(text):
    return " ".join(_WORD.findall(str(text or "").lower().replace("ё", "е")))


def _key(word):
    """Контракт по одному слову или None."""
    return co.find(word) if len(word) > 2 else None


def key_of(value):
    """Контракт из поля действия: ключ, название или слова человека."""
    v = str(value or "").strip().lower()
    return v if v in co.CONTRACTS else co.find(v)


def undo_words(text):
    return bool(_UNDO.fullmatch(_clean(text)))


def intent(text):
    """Фраза целиком о контрактах компании → действия помощника; что-то ещё в ней есть — None (пусть разбирает ИИ)."""
    said, words = str(text or "").strip(), _clean(text).split()
    if not words or len(words) > 14:
        return None
    line = " ".join(words)
    if "?" not in said and (m := _XP.fullmatch(line)) and (m[2] or "рейтинг" in line or "опыт" in line):
        return [{"type": "company_set", "xp": int(m[1].replace(" ", ""))}]
    keys = list(dict.fromkeys(k for w in words if (k := _key(w))))
    rest = [w for w in words if not _key(w) and not w.startswith(_NAME)]
    about_contract = any(w.startswith("контракт") for w in words)
    asks = "?" in said or any(w in ("кто", "когда", "что", "какие", "какой", "сколько") for w in words if line != "только что")
    done = [w for w in rest if _DONE.fullmatch(w)]
    if done and "?" not in said and all(w in _FILL or w in done for w in rest) and (keys or about_contract):
        again = {"again": True} if _AGAIN.search(line) else {}
        return [{"type": "contract_done", "contract": k, **again} for k in keys] or [{"type": "contract_done", **again}]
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
    """Почему действие не выполнить (contract_done · company_set) или None."""
    if a["type"] == "company_set":
        return None if number(a.get("xp")) is not None else "Не понял рейтинг. Скажи числом, как в игре: «у компании 120 XP»."
    key = key_of(a.get("contract"))
    if key is None:
        names = [co.CONTRACTS[k].short.lower() for k in co.opened(db, gid)]
        return f"{WHICH}: {', '.join(names[:-1])}{' или ' if len(names) > 1 else ''}{names[-1]}?"
    if key not in co.opened(db, gid):
        c = co.CONTRACTS[key]
        return (f"Контракт «{c.name}» у компании не открыт (нужен класс {c.cls} и лицензия), поэтому не записал. Уже купили лицензию — "
                "пусть руководство отметит контракт открытым на панели компании.")
    return None


def number(v):
    s = re.sub(r"[\s_]|xp$|хр$", "", str(v if v is not None else "").lower())
    return int(s) if s.isdecimal() and int(s) <= 1_000_000 else None


# ---------- изменения ----------
class Back:
    """Откат отметки: свою ошибку отменяет и рядовой — по этому классу помощник узнаёт, что отменяют именно её."""

    def __init__(self, db, gid, did, uid, after):
        self.db, self.gid, self.did, self.uid, self.after = db, gid, did, uid, after

    async def __call__(self):
        co.undo(self.db, self.gid, self.did, self.uid)
        self.after()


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
    return co.at_clock(ts, now) if voice else f"в <t:{ts}:t>"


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
    items = [(co.CONTRACTS[k], co.ready_at(db, gid, k, now)) for k in co.opened(db, gid)]
    free = [c.name if voice else f"{c.icon} {c.name}" for c, at in items if not at]
    busy = [f"{'' if voice else c.icon + ' '}{c.name} — {_when(at, voice, now)}" for c, at in sorted(items, key=lambda x: x[1]) if at]
    out = [("Можно брать: " if voice else "✅ Можно брать: ") + ", ".join(free) + "." if free else "Сейчас все контракты на перерыве."]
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
        out.append(f"Сейчас перерыв, снова можно брать {_when(at, voice, now)}." if at else "Можно брать прямо сейчас.")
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
