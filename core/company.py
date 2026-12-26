# -*- coding: utf-8 -*-
"""Компания семьи в игре («Россия Онлайн», обновление 25.12.2026): контракты, перерывы, рейтинг. Без Discord и сети.

В официальном API игры компаний нет (проверено 25.12.2026), поэтому счёт ведём сами: взяли контракт — отметили, сдали — отметили.
Состояния контракта: свободен → в работе (work) → перерыв (ready_at). XP даёт только сдача, и в перерыв второй сдачи не бывает.
Конец перерыва — примерный: в игре точного времени не видно, а «Сдали» жмут не сразу. Поэтому, если человек видит в игре, что контракт
открылся, верим ему, а не счёту: «взяли раньше срока» (company:early).
Цифры сняты с экрана игры и продиктованы Главой, правятся здесь. Рейтинг: последнее число, которое назвало руководство
(company:xp на момент company:xp_ts), плюс 8 за каждый контракт, отмеченный после. Всё по guild_id."""
import datetime as dt
import math
import time
from typing import NamedTuple

XP = 8              # рейтинга за один контракт
REST = 8 * 3600     # перерыв: раньше тот же контракт снова не взять
WORK = 24 * 3600    # столько в игре даётся на взятый контракт
REST_MAX = REST     # дальше этого конец перерыва руками не поставить: «в 16:30», сказанное в 18:00, — это не завтра, а ошибка
TRUST = 3600        # до конца перерыва не больше часа — «взяли» словами принимаем сразу, раньше — только отдельной кнопкой
EARLIER = 720       # «сдали раньше»: не больше чем на столько минут
SHARE = 25          # доля компании с награды, %; остальное — участникам по вкладу
MSK = dt.timezone(dt.timedelta(hours=3))
CLASSES = (("C−", 0), ("C", 500), ("C+", 1100), ("B−", 1750), ("B", 3500))
START = ("fish", "herbs", "city", "build")  # открыты у новой компании бесплатно

SCHEMA = """
CREATE TABLE IF NOT EXISTS company_done(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
    contract TEXT NOT NULL, ts INTEGER NOT NULL, by_id INTEGER);
CREATE INDEX IF NOT EXISTS company_done_i ON company_done(guild_id, contract, ts);
CREATE TABLE IF NOT EXISTS company_who(done_id INTEGER NOT NULL, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    ts INTEGER NOT NULL, PRIMARY KEY(done_id, user_id));
CREATE TABLE IF NOT EXISTS company_work(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, contract TEXT NOT NULL,
    ts INTEGER NOT NULL, by_id INTEGER, after_id INTEGER NOT NULL);
"""  # company_work: одна строка на контракт; after_id — последняя сдача на момент взятия, новее неё — взятое уже сдали


class Contract(NamedTuple):
    key: str
    icon: str
    name: str
    short: str          # подпись кнопки
    cls: str            # с какого класса доступен
    goal: str           # что сделать
    need: int
    unit: str           # «кг», «шт» — сдаём товар; «₽» — засчитывается заработок
    reward: int
    licence: int        # цена лицензии, если контракт не открыт сразу
    words: tuple        # начала слов, по которым узнаём контракт в речи
    goods: tuple = ()   # что можно купить на маркетплейсе (названия как в игре)


CONTRACTS = {c.key: c for c in (
    Contract("fish", "🎣", "Дары реки", "Рыба", "C−", "сдать 35 кг рыбы", 35, "кг", 70_000, 0, ("рыб", "река", "реки", "реке", "реку", "улов"),
             ("Жерех", "Кумжа", "Язь", "Ленок", "Судак обыкновенный", "Арктический голец", "Таймень", "Голавль",
              "Обыкновенная щука", "Сом обыкновенный")),
    Contract("herbs", "🌿", "Травы и ягоды", "Травы", "C−", "сдать 65 трав или ягод", 65, "шт", 95_000, 0,
             ("трав", "ягод", "клубник"), ("Травы", "Клубника")),
    Contract("city", "🚕", "Городские перевозки", "Перевозки", "C−", "заработать 15 000 ₽ в такси, на автобусе или мусоровозе",
             15_000, "₽", 65_000, 0, ("перевоз", "такси", "таксова", "автобус", "мусор")),
    Contract("build", "⛏", "Стройка и шахта", "Стройка", "C−", "заработать 15 000 ₽ на стройке или в карьере",
             15_000, "₽", 55_000, 0, ("стройк", "строит", "шахт", "карьер")),
    Contract("scrap", "🔩", "Вторсырьё", "Вторсырьё", "C", "сдать 120 находок металлоискателя", 120, "шт", 135_000, 675_000,
             ("вторсыр", "металлоиск", "находк"), ("Бракованная батарейка",)),
    Contract("crop", "🌾", "Урожай", "Урожай", "C", "сдать 125 шт урожая", 125, "шт", 145_000, 725_000,
             ("урожа", "пшениц", "картош", "капуст"), ("Пшеница", "Картошка", "Капуста")),
    Contract("shroom", "🍄", "Тихая охота", "Грибы", "C+", "сдать 400 грибов", 400, "шт", 170_000, 850_000,
             ("гриб", "тихая", "тихую", "тихой", "шампиньон"),
             ("Шампиньон обыкновенный", "Вёшенка обыкновенная", "Подболотник")),
    Contract("ore", "🪨", "Руда", "Руда", "C+", "сдать 700 шт руды", 700, "шт", 210_000, 1_000_000, ("руда", "руду", "руды", "рудой"),
             ("Кремниевая руда", "Хромовая руда", "Марганцевая руда", "Железная руда", "Серебряная руда")),
    Contract("wood", "🪵", "Лесозаготовка", "Лес", "B−", "сдать 200 брёвен", 200, "шт", 245_000, 1_220_000,
             ("лес", "бревн", "брёвн", "древес"), ("Сосновое бревно", "Дубовое бревно", "Березовое бревно", "Кленовое бревно")),
    Contract("post", "📦", "Доставка", "Доставка", "B−", "заработать 65 000 ₽ почтальоном, инкассатором или дальнобойщиком",
             65_000, "₽", 145_000, 725_000, ("достав", "почта", "почту", "почтой", "почтал", "инкасс", "дальнобо")),
    Contract("service", "🚒", "Городские службы", "Службы", "B", "заработать 55 000 ₽ электриком или пожарным",
             55_000, "₽", 120_000, 600_000, ("служб", "электрик", "пожарн")),
)}


def ensure(db):
    db.c.executescript(SCHEMA)


def find(text):
    """Контракт по словам человека: «сдали рыбу», «закрыл перевозки». → ключ, None — не понял или назвали несколько."""
    words = [w.strip("«»\"'.,!?;:()—-") for w in str(text or "").lower().replace("ё", "е").split()]
    hits = {k for k, c in CONTRACTS.items() for w in words for s in c.words if w.startswith(s.replace("ё", "е"))}
    return hits.pop() if len(hits) == 1 else None


# ---------- деньги ----------
def pay(key):
    """Сколько достаётся участникам (всем вместе)."""
    return CONTRACTS[key].reward * (100 - SHARE) // 100


def ceiling(key):
    """До какой цены за штуку (кг) можно покупать товар, чтобы участник не ушёл в минус. None — контракт на заработок."""
    c = CONTRACTS[key]
    return None if c.unit == "₽" else pay(key) // c.need


def offers(db, gid, key, min_sold=100):
    """Чем выгодно закрыть контракт по ценам маркетплейса: [(товар, цена, останется участникам)], лучшие первыми. У рыбы
    цена за штуку, а сдаём килограммы — «останется» None. Нет данных игры — пусто."""
    c, out = CONTRACTS[key], []
    for name in c.goods:
        try:
            r = db.one("SELECT avg, sold FROM game_prices WHERE guild_id=? AND kind='items' AND name=? ORDER BY day DESC LIMIT 1",
                       int(gid), name)
        except Exception:  # noqa: BLE001 — модуля «Данные из игры» нет: таблицы нет
            return []
        if r and r["avg"] and (r["sold"] or 0) >= min_sold:
            out.append((name, int(r["avg"]), None if c.unit == "кг" else pay(key) - int(r["avg"]) * c.need))
    return sorted(out, key=lambda x: x[1])


# ---------- рейтинг и класс ----------
def xp(db, gid):
    base, ts = int(db.gget(gid, "company:xp") or 0), int(db.gget(gid, "company:xp_ts") or 0)
    return base + XP * db.one("SELECT COUNT(*) n FROM company_done WHERE guild_id=? AND ts>?", int(gid), ts)["n"]


def set_xp(db, gid, value, now=None):
    """Руководство назвало число из игры: дальше считаем от него (отметки до этого момента в нём уже учтены)."""
    db.gset(gid, "company:xp", max(0, min(1_000_000, int(value))))
    db.gset(gid, "company:xp_ts", int(now or time.time()))


def rank(value):
    """→ (класс, следующий класс или None, сколько рейтинга для него нужно или None)."""
    cur, nxt = CLASSES[0][0], None
    for name, need in CLASSES:
        if value >= need:
            cur = name
        elif nxt is None:
            nxt = (name, need)
    return cur, *(nxt or (None, None))


def left(value):
    """Сколько контрактов до следующего класса (0 — дальше класса не знаем)."""
    need = rank(value)[2]
    return math.ceil((need - value) / XP) if need else 0


def opened(db, gid):
    """Какие контракты у компании открыты: отмечает руководство, у новой — четыре бесплатных."""
    raw = db.gget(gid, "company:open")
    keys = [k for k in str(raw).split(",") if k in CONTRACTS] if raw else []
    return keys or list(START)


def set_opened(db, gid, keys):
    db.gset(gid, "company:open", ",".join(k for k in CONTRACTS if k in set(keys)) or ",".join(START))


def licences(db, gid):
    """Что по классу уже можно купить, но ещё не открыто: [(ключ, цена)]."""
    order = [n for n, _ in CLASSES]
    now, have = order.index(rank(xp(db, gid))[0]), set(opened(db, gid))
    return [(k, c.licence) for k, c in CONTRACTS.items() if k not in have and order.index(c.cls) <= now]


# ---------- отметки ----------
def last(db, gid, key):
    return db.one("SELECT * FROM company_done WHERE guild_id=? AND contract=? ORDER BY ts DESC, id DESC LIMIT 1", int(gid), key)


def own_rest(db, gid, key):
    """Время, которое поставило руководство: настройка company:rest:<ключ> = «конец перерыва:номер сдачи:последняя сдача на тот момент».
    Номер 0 — сдачу никто не отметил. → (конец, номер) или None — не ставили либо запись о прежней сдаче (была новая)."""
    try:
        end, did, *seen = (int(x) for x in str(db.gget(gid, f"company:rest:{key}") or "").split(":"))
    except ValueError:
        return None
    r = last(db, gid, key)
    n = r["id"] if r else 0
    return (end, did) if (n == did if did else not seen or n <= seen[0]) else None


def counted(db, gid, key):
    """Перерыв по нашему счёту → (когда кончается, номер сдачи; 0 — её не отметили). Время руководства главнее расчётного."""
    r = last(db, gid, key)
    return own_rest(db, gid, key) or ((r["ts"] + REST, r["id"]) if r else (0, 0))


def early(db, gid, key):
    """Контракт взяли раньше срока → когда взяли, иначе 0. Настройка company:early:<ключ> = «номер взятия:конец перерыва, который тогда шёл».
    Перерыв сдвинуло руководство, контракт сдали, взятие сняли — признак сам теряет силу, а вернулось всё как было — снова верен."""
    num, _, end = str(db.gget(gid, f"company:early:{key}") or "").partition(":")
    if not (num.isdecimal() and end.isdecimal() and int(end) == counted(db, gid, key)[0]):
        return 0
    r = db.one("SELECT ts FROM company_work WHERE id=? AND guild_id=? AND contract=?", int(num), int(gid), key)
    return r["ts"] if r else 0


def _early_to(db, gid, key):
    """Конец прошлого перерыва поправили, а новый контракт уже взяли раньше срока: взятие остаётся в силе."""
    num = str(db.gget(gid, f"company:early:{key}") or "").partition(":")[0]
    db.gset(gid, f"company:early:{key}", f"{num}:{counted(db, gid, key)[0]}")


def rest(db, gid, key):
    """Последний перерыв контракта → (когда кончается, номер сдачи; 0 — её не отметили). Взяли раньше срока — кончился тогда же."""
    end, did = counted(db, gid, key)
    took = early(db, gid, key)
    return min(end, took) if took else end, did


def ready_at(db, gid, key, now=None):
    """Когда контракт можно брать снова (время unix); 0 — уже можно."""
    end = rest(db, gid, key)[0]
    return end if end > int(now or time.time()) else 0


def set_rest(db, gid, key, ready, now=None):
    """Руководство поставило конец перерыва (кнопку забыли нажать или нажали поздно); ready ≤ now — «можно брать сейчас». Идёт перерыв
    отмеченной сдачи — время относится к ней, не идёт — сдачу забыли отметить: её запишет первый, кто нажмёт кнопку (done)."""
    if key not in CONTRACTS:
        raise ValueError(key)
    now, ready = int(now or time.time()), int(ready)
    if ready > now + REST_MAX:
        raise ValueError(ready)
    with db.tx():
        (end, did), r, took = counted(db, gid, key), last(db, gid, key), early(db, gid, key)
        # взяли раньше срока, а нового времени на целый час больше: это уже перерыв после следующей, забытой сдачи
        going = end > now and not (took and ready > end + TRUST)
        # «сейчас» по ошибке и тут же поправили: перерыв всё ещё о той же сдаче, а не о забытой
        fixed = bool(did and r and did == r["id"] and r["ts"] + REST > now and 0 <= now - end <= 600)
        if going or ready > now:  # перерыва нет и не нужен — менять нечего
            did = did if going or fixed else 0
            old = str(db.gget(gid, f"company:rest:{key}") or "").split(":")
            forgot = f":{old[3]}" if did and len(old) == 4 and old[1] == str(did) else ""  # время старше самой отметки
            db.gset(gid, f"company:rest:{key}", f"{max(ready, 0)}:{did}:{r['id'] if r else 0}{forgot}")
            if took and ready <= now:  # «можно брать сейчас» — а его уже и взяли
                _early_to(db, gid, key)
            elif took and ready == end:  # руководство подтвердило прежнее время — значит, взятие было ошибкой
                db.gdel(gid, f"company:early:{key}")


def owner(db, done_id):
    """Кто может сказать «сдали раньше»: записавший сдачу, а убрал себя — первый из оставшихся. Перерыв общий на всю семью."""
    r, who = db.one("SELECT by_id FROM company_done WHERE id=?", int(done_id)), mates(db, done_id)
    return (r["by_id"] if r["by_id"] in who else who[0]) if r and who else None


def shift(db, gid, done_id, uid, minutes):
    """Участник говорит: сдали на N минут раньше, чем нажали кнопку. Сдвигаются время сдачи и конец перерыва (поставленный руководством —
    нет: он уже точный). → "" — готово, иначе почему нет: range · gone (сдачи нет или человек не в ней) · old (была сдача новее) ·
    before (вышло бы раньше прошлой сдачи)."""
    if not 1 <= int(minutes) <= EARLIER:
        return "range"
    with db.tx():
        r = db.one("SELECT * FROM company_done WHERE id=? AND guild_id=?", int(done_id), int(gid))
        if not r or uid != owner(db, r["id"]):
            return "gone"
        two = db.all("SELECT id, ts FROM company_done WHERE guild_id=? AND contract=? ORDER BY ts DESC, id DESC LIMIT 2", int(gid), r["contract"])
        ts = r["ts"] - int(minutes) * 60
        if two[0]["id"] != r["id"]:
            return "old"
        if len(two) > 1 and ts <= two[1]["ts"]:
            return "before"
        took = early(db, gid, r["contract"])
        db.q("UPDATE company_done SET ts=? WHERE id=?", ts, r["id"])
        if took:
            _early_to(db, gid, r["contract"])
    return ""


def _forget_rest(db, gid, key, done_id):
    """Сдачу убрали — вместе с ней и время, которое к ней поставили. Но если руководство поставило его раньше отметки (кнопку забыли),
    перерыв в игре идёт и без неё: время остаётся, сдача снова «забытая»."""
    old = str(db.gget(gid, f"company:rest:{key}") or "").split(":")
    if old[1:2] == [str(int(done_id))]:
        if len(old) == 4:
            db.gset(gid, f"company:rest:{key}", f"{old[0]}:0:{old[3]}")
        else:
            db.gdel(gid, f"company:rest:{key}")


def mates(db, done_id):
    return [r["user_id"] for r in db.all("SELECT user_id FROM company_who WHERE done_id=? ORDER BY ts, rowid", int(done_id))]


def done(db, gid, key, uid, now=None):
    """Человек отметил: контракт сдан. → словарь: what — new (новая сдача, +8) · mate (его уже отметили в этот перерыв, человек
    добавлен в участники) · same (он уже отмечен); id, ready, xp. Пока идёт перерыв отмеченной сдачи, второй не бывает: в игре тот же
    контракт раньше не сдать. Руководство поставило время, а сдачу забыли отметить — первый её записывает, время остаётся."""
    if key not in CONTRACTS:
        raise ValueError(key)
    now = int(now or time.time())
    with db.tx():
        r = last(db, gid, key)
        end, did = rest(db, gid, key)
        forgot = end > now and not did
        if end > now and did:
            what = "same" if uid in mates(db, did) else "mate"
        else:
            what = "new"
            did = db.q("INSERT INTO company_done(guild_id, contract, ts, by_id) VALUES(?,?,?,?)", int(gid), key, now, int(uid)).lastrowid
            if forgot:  # иначе время прошлой сдачи само теряет силу (own_rest), а отменят эту — снова верно
                db.gset(gid, f"company:rest:{key}", f"{end}:{did}:{did}:{r['id'] if r else 0}")
        if what != "same":
            db.q("INSERT OR IGNORE INTO company_who(done_id, guild_id, user_id, ts) VALUES(?,?,?,?)", did, int(gid), int(uid), now)
    return {"what": what, "id": did, "ready": ready_at(db, gid, key, now), "xp": xp(db, gid)}


# ---------- в работе ----------
def work(db, gid, key, now=None):
    """Контракт взяли и ещё не сдали → строка company_work (ts, by_id) или None. Запись о взятии сама теряет силу, когда после неё
    появилась сдача или руководство поставило перерыв, а убрали их — снова верна. Не сдали за сутки — контракт свободен, без XP."""
    r = db.one("SELECT * FROM company_work WHERE guild_id=? AND contract=? ORDER BY id DESC LIMIT 1", int(gid), key)
    if not r or r["ts"] + WORK <= int(now or time.time()) or rest(db, gid, key)[0] > r["ts"]:
        return None
    newer = db.one("SELECT 1 FROM company_done WHERE guild_id=? AND contract=? AND id>?", int(gid), key, r["after_id"])
    return None if newer else r


def take(db, gid, key, uid, now=None, sure=False):
    """Человек отметил: контракт взяли. → словарь: what — taken · busy (уже в работе) · rest (перерыв); id, by, till (до какого времени
    в работе либо когда кончится перерыв), early — сколько секунд перерыва ещё оставалось по нашему счёту. В последний час перерыва
    верим на слово; sure — человек прямо сказал, что в игре контракт уже открылся: верим и раньше."""
    if key not in CONTRACTS:
        raise ValueError(key)
    now = int(now or time.time())
    with db.tx():
        if (ready := ready_at(db, gid, key, now)) and not sure and ready - now > TRUST:
            return {"what": "rest", "id": 0, "by": None, "till": ready, "early": 0}
        if r := work(db, gid, key, now):
            return {"what": "busy", "id": r["id"], "by": r["by_id"], "till": r["ts"] + WORK, "early": 0}
        n = db.one("SELECT MAX(id) n FROM company_done WHERE guild_id=? AND contract=?", int(gid), key)["n"] or 0
        db.q("DELETE FROM company_work WHERE guild_id=? AND contract=?", int(gid), key)
        num = db.q("INSERT INTO company_work(guild_id, contract, ts, by_id, after_id) VALUES(?,?,?,?,?)", int(gid), key, now, int(uid), n).lastrowid
        if ready:  # перерыв не стираем: снимут взятие — он вернётся сам
            db.gset(gid, f"company:early:{key}", f"{num}:{ready}")
    return {"what": "taken", "id": num, "by": int(uid), "till": now + WORK, "early": max(0, ready - now)}


def untake(db, gid, key, num, uid=None, now=None):
    """Снять с работы именно это взятие: взявший по ошибке — своё (uid), руководство — любое (uid=None). → вышло ли."""
    with db.tx():
        r = work(db, gid, key, now)
        if not r or r["id"] != int(num) or uid is not None and r["by_id"] != uid:
            return False
        db.q("DELETE FROM company_work WHERE id=?", r["id"])
    return True


def _delete(db, gid, key, done_id):
    took = early(db, gid, key)
    db.q("DELETE FROM company_done WHERE id=?", int(done_id))
    db.q("DELETE FROM company_who WHERE done_id=?", int(done_id))
    _forget_rest(db, gid, key, done_id)
    if took:
        _early_to(db, gid, key)


def undo(db, gid, done_id, uid):
    """Человек ошибся: убрать его отметку. Больше никто не отмечен — сдачи не было вовсе. → ключ контракта или None."""
    with db.tx():
        r = db.one("SELECT * FROM company_done WHERE id=? AND guild_id=?", int(done_id), int(gid))
        if not r or not db.q("DELETE FROM company_who WHERE done_id=? AND user_id=?", r["id"], int(uid)).rowcount:
            return None
        if not mates(db, r["id"]):
            _delete(db, gid, r["contract"], r["id"])
    return r["contract"]


def drop(db, gid, done_id):
    """Руководство убирает сдачу целиком. → была ли такая."""
    with db.tx():
        r = db.one("SELECT contract FROM company_done WHERE id=? AND guild_id=?", int(done_id), int(gid))
        if r:
            _delete(db, gid, r["contract"], done_id)
    return bool(r)


# ---------- сводка ----------
def day_start(now=None):
    d = dt.datetime.fromtimestamp(now or time.time(), MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def count(db, gid, since):
    return db.one("SELECT COUNT(*) n FROM company_done WHERE guild_id=? AND ts>=?", int(gid), int(since))["n"]


def top(db, gid, since, limit=10):
    """Кто сколько контрактов сдавал: [(user_id, число)]."""
    return [(r["user_id"], r["n"]) for r in db.all(
        "SELECT w.user_id, COUNT(*) n, MAX(d.ts) t FROM company_who w JOIN company_done d ON d.id=w.done_id "
        "WHERE d.guild_id=? AND d.ts>=? GROUP BY w.user_id ORDER BY n DESC, t LIMIT ?", int(gid), int(since), limit)]


def recent(db, gid, limit=10):
    """Последние сдачи: [(строка company_done, [участники])]."""
    return [(r, mates(db, r["id"])) for r in db.all(
        "SELECT * FROM company_done WHERE guild_id=? ORDER BY ts DESC, id DESC LIMIT ?", int(gid), limit)]


def pace(db, gid, now=None):
    """Темп: контрактов в день за последние трое суток (или с первой отметки, если она позже) → (темп, когда будет следующий
    класс — unix) либо (None, None), пока отметок мало."""
    now = int(now or time.time())
    since = now - 3 * 86400
    first = db.one("SELECT MIN(ts) t FROM company_done WHERE guild_id=?", int(gid))["t"]
    n = count(db, gid, since)
    if n < 4 or not first:
        return None, None
    per = n / max(0.5, (now - max(since, first)) / 86400)
    need = left(xp(db, gid))
    return round(per, 1), int(now + need / per * 86400) if need else None


def state(db, gid, now=None):
    """Всё для панели и справок одним словарём (имена людей подставляет ког)."""
    now = int(now or time.time())
    value = xp(db, gid)
    cls, nxt, need = rank(value)
    per, eta = pace(db, gid, now)
    items = []
    for k in opened(db, gid):
        c, r = CONTRACTS[k], last(db, gid, k)
        best, w = offers(db, gid, k)[:1], work(db, gid, k, now)
        items.append({"key": k, "icon": c.icon, "name": c.name, "short": c.short, "goal": c.goal, "unit": c.unit, "pay": pay(k),
                      "ready": ready_at(db, gid, k, now), "last": r["ts"] if r else 0, "mates": mates(db, r["id"]) if r else [],
                      "work": w["ts"] + WORK if w else 0, "work_id": w["id"] if w else 0, "taker": w["by_id"] if w else None,
                      "ceiling": ceiling(k), "offer": best[0] if best else None})
    return {"xp": value, "cls": cls, "next": nxt, "need": need, "left": left(value), "contracts": items,
            "today": count(db, gid, day_start(now)), "week": count(db, gid, now - 7 * 86400), "top": top(db, gid, now - 7 * 86400),
            "pace": per, "eta": eta, "licences": licences(db, gid)}


# ---------- слова ----------
WRONG = "Перерыв у бота неверный? Его поправят совет и старший состав."
OPENED = "В игре уже открылся, взяли"  # подпись кнопки «взяли раньше срока»
ONCE = ("В игре один и тот же контракт раньше чем через 8 часов снова не сдать, поэтому вторую сдачу не записываю. Перерыв у бота неверный — "
        "скажи совету или старшему составу: они правят его кнопкой «⚙️ Поправить».")


def clock(ts, now=None):
    """Время по Москве: «01:55», не сегодня — «26.12 в 01:55» (для картинки и голоса; в чате — метка Discord)."""
    d, today = dt.datetime.fromtimestamp(ts, MSK), dt.datetime.fromtimestamp(now or time.time(), MSK).date()
    return f"{d:%H:%M}" if d.date() == today else f"{d:%d.%m} в {d:%H:%M}"


def at_clock(ts, now=None):
    """Для голоса: «в 01:55», «завтра в 01:55», «26.12 в 01:55»."""
    now = now or time.time()
    d, today = dt.datetime.fromtimestamp(ts, MSK), dt.datetime.fromtimestamp(now, MSK).date()
    return f"завтра в {d:%H:%M}" if d.date() - today == dt.timedelta(days=1) else ("в " if d.date() == today else "") + clock(ts, now)


def span(sec):
    """Сколько осталось: «2 ч 10 мин», «40 мин» (неполная минута — целая)."""
    h, m = divmod(max(1, math.ceil(sec / 60)), 60)
    return " ".join(x for x in (f"{h} ч" if h else "", f"{m} мин" if m else "") if x)


def about(ts, stamp=True, now=None):
    """Конец перерыва — всегда «примерно»: «примерно в 01:55»."""
    return "примерно " + (f"в <t:{int(ts)}:t>" if stamp else at_clock(ts, now))


def rest_text(key, ready, now=None, stamp=True):
    """Что ответить тому, кто поменял перерыв."""
    now = int(now or time.time())
    if ready <= now:
        return f"🟢 «{CONTRACTS[key].name}»: перерыва нет, можно брать сейчас."
    return f"⏳ «{CONTRACTS[key].name}»: снова можно брать {f'в <t:{ready}:t>' if stamp else at_clock(ready, now)}, через {span(ready - now)}."


def rest_note(key, old, new):
    """Строка журнала о правке перерыва: было → стало (0 — перерыва нет)."""
    was, now = (f"до {clock(at, at)}" if at else "можно брать" for at in (old, new))
    return f"перерыв «{CONTRACTS[key].name}»: {was} → {now}"


def done_text(res, key, stamp=True):
    """Что ответить человеку, который отметил контракт (res — ответ done). stamp — время меткой Discord, иначе словами."""
    c, need = CONTRACTS[key], rank(res["xp"])[2]
    when = about(res["ready"], stamp)
    if res["what"] == "same":
        return f"Ты уже отмечен: «{c.name}». Снова можно брать {when}. {WRONG}"
    if res["what"] == "mate":
        return f"🤝 «{c.name}» уже отметили, добавил тебя в участники. Снова можно брать {when}. {WRONG}"
    return f"✅ «{c.name}» сдан: +{XP} XP, теперь **{res['xp']}**{f' из {need}' if need else ''}. Снова можно брать {when}."


def take_text(res, key, stamp=True, who=None):
    """Что ответить тому, кто взял контракт (res — ответ take). who — кто взял раньше (строка), если уже в работе."""
    c = CONTRACTS[key]
    when = f"<t:{res['till']}:t>" if stamp else clock(res["till"], res["till"])
    if res["what"] == "rest":
        return (f"⏳ «{c.name}» по нашему счёту ещё на перерыве, взять можно {about(res['till'], stamp)}. В игре уже открылся — нажми его кнопку "
                f"на панели компании, а потом «{OPENED}».")
    if res["what"] == "busy":
        return f"🔵 «{c.name}» уже в работе до {when}{f', взял {who}' if who else ''}. Сдадите — нажмите его кнопку на панели компании или скажите мне."
    ahead = f" По нашему счёту перерыв шёл бы ещё {span(res['early'])}, но игре виднее." if res["early"] else ""
    return f"▶️ «{c.name}» в работе до {when}.{ahead} Сдадите — нажмите его кнопку на панели компании или скажите мне, тогда и будет +{XP} XP."
