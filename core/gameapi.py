# -*- coding: utf-8 -*-
"""Официальный публичный API игры (Россия Онлайн / Majestic): цены маркетплейса, ПСН, капты, рейтинг организаций.

• Ключ у КАЖДОЙ семьи свой: его выпускает и вводит только владелец сервера (сайт → «Игра»). Условия API запрещают
  передавать ключ другим, поэтому ключ одной семьи для другой не берётся никогда — запасного ключа хоста нет.
  `game:key` — зашифрован (core/secret), вырезается из копий базы (cogs/daily) и не переносится (core/portable).
• Лимит — 5 запросов в минуту на ключ (`Gate`). Поэтому люди читают только базу, а в сеть ходит один цикл (cogs/game.py).
• Где показываем данные — обязана быть строка источника (`source`): это условие API.
• Документация (открыта): https://api.majestic-files.net/id/docs/external-api
"""
import asyncio
import datetime as dt
import difflib
import hashlib
import re
import time
import weakref

import aiohttp

from . import projects, secret

API = "https://api.majestic-files.net"
KEY = "game:key"
LIMIT, WINDOW = 5, 62
CABINET = "https://id.majestic-rp.ru/api"
# проект семьи → (код проекта в API, домен, который условия API велят указывать источником)
PROJECTS = {"ro": ("russiaonline", "majestic-rp.ru"), "majestic": ("majestic", "majestic-rp.ru")}
SERVERS = {"russiaonline": [("ro1", "Арбатский"), ("ro2", "Тверской"), ("ro3", "Кутузовский"), ("ro4", "Пресненский")]}
MARKET = {  # вид → (поле ответа, из чего складывается код товара, поле названия, подпись)
    "vehicles": ("vehicleStatistics", ("model",), "modelName", "транспорт"),
    "items": ("itemStatistics", ("itemId",), "itemName", "предмет"),
    "houses": ("houseStatistics", ("houseId",), "itemName", "дом"),
    "apartments": ("apartmentStatistics", ("apartmentId",), "itemName", "квартира"),
    "warehouses": ("warehouseStatistics", ("warehouseId",), "itemName", "склад"),
    "offices": ("officeStatistics", ("officeId",), "itemName", "офис"),
    "clothes": ("clothesStatistics", ("component", "drawable", "texture", "gender", "isProp"), "itemName", "одежда"),
}
ZONES = {"multipurpose": ("premises", "🏢", "ПСН"), "captures": ("zones", "⚔️", "Зона каптов"),
         "mansions": ("mansions", "🏛", "Особняк")}
# есть в документации, но у проекта могут быть закрыты: отказ тут — не повод считать ключ плохим
OPTIONAL = {"arena", "family-wars", "mansions"}
PERIODS = {"week": "за неделю", "period": "за период", "season": "за сезон"}
KEEP_DAILY, KEEP_WEEKLY = 35, 400  # дней: каждый день / только понедельники

SCHEMA = """
CREATE TABLE IF NOT EXISTS game_prices(guild_id INTEGER NOT NULL, kind TEXT NOT NULL, item TEXT NOT NULL, name TEXT,
    day TEXT NOT NULL, avg INTEGER, low INTEGER, high INTEGER, sold INTEGER, PRIMARY KEY(guild_id, kind, item, day));
CREATE TABLE IF NOT EXISTS game_zones(guild_id INTEGER NOT NULL, kind TEXT NOT NULL, zone INTEGER NOT NULL,
    family_id INTEGER, family TEXT, since INTEGER, PRIMARY KEY(guild_id, kind, zone));
CREATE TABLE IF NOT EXISTS game_zone_log(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, kind TEXT,
    zone INTEGER, old_id INTEGER, old TEXT, new_id INTEGER, new TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS game_rating(guild_id INTEGER NOT NULL, period TEXT NOT NULL, family_id INTEGER NOT NULL,
    place INTEGER, prev INTEGER, name TEXT, tag TEXT, influence INTEGER, PRIMARY KEY(guild_id, period, family_id));
CREATE TABLE IF NOT EXISTS game_rating_day(guild_id INTEGER NOT NULL, period TEXT NOT NULL, day TEXT NOT NULL,
    family_id INTEGER NOT NULL, name TEXT, place INTEGER, influence INTEGER, PRIMARY KEY(guild_id, period, day, family_id));
CREATE TABLE IF NOT EXISTS game_arena(guild_id INTEGER NOT NULL, id INTEGER NOT NULL, mode TEXT, status TEXT, creator TEXT,
    leader TEXT, bank INTEGER, tax INTEGER, created INTEGER, start INTEGER, finish INTEGER, PRIMARY KEY(guild_id, id));
CREATE TABLE IF NOT EXISTS game_wars(guild_id INTEGER NOT NULL, id INTEGER NOT NULL, zone INTEGER, place TEXT, att_id INTEGER,
    att TEXT, def_id INTEGER, def TEXT, winner INTEGER, att_n INTEGER, def_n INTEGER, status TEXT, start INTEGER,
    finish INTEGER, PRIMARY KEY(guild_id, id));
CREATE TABLE IF NOT EXISTS game_war_people(guild_id INTEGER NOT NULL, war INTEGER NOT NULL, player TEXT NOT NULL,
    family_id INTEGER, family TEXT, damage INTEGER, kills INTEGER, PRIMARY KEY(guild_id, war, player));
CREATE TABLE IF NOT EXISTS game_sync(guild_id INTEGER NOT NULL, what TEXT NOT NULL, ok_ts INTEGER DEFAULT 0,
    try_ts INTEGER DEFAULT 0, err TEXT, PRIMARY KEY(guild_id, what));
"""
TABLES = ("game_prices", "game_zones", "game_zone_log", "game_rating", "game_rating_day", "game_arena", "game_wars",
          "game_war_people", "game_sync")


def ensure(db):
    db.c.executescript(SCHEMA)
    if "title" not in {r[1] for r in db.c.execute("PRAGMA table_info(game_zones)")}:  # таблица версии 2026.12.14.3
        db.c.execute("ALTER TABLE game_zones ADD COLUMN title TEXT")
        db.c.commit()


class ApiError(Exception):
    """Текст — для человека."""


class KeyRefused(ApiError):
    """Ключ не приняли (отозван, ошибка в ключе, доступ закрыт администрацией)."""


class NotFound(ApiError):
    """У этого проекта такого раздела или сервера нет."""


# ─────────────── ключ ───────────────
def clean_key(raw):
    """Ключ из формы → строка или None (не похоже на ключ)."""
    k = str(raw or "").strip()
    return k if re.fullmatch(r"[!-~]{12,300}", k) else None


def key_of(db, gid):
    """Ключ ТОЛЬКО этой семьи (или None)."""
    raw = db.gget(gid, KEY)
    return (secret.decrypt(raw) or None) if raw else None


def project(db, gid):
    """('russiaonline', 'russia.online') или None — у проекта семьи такого API нет."""
    return PROJECTS.get(projects.key_of(db, gid))


def source(db, gid, ts=None):
    p = project(db, gid)
    return f"-# Данные получены с {p[1] if p else 'majestic-rp.ru'}" + (f" · обновлено <t:{int(ts)}:R>" if ts else "")


# ─────────────── запросы ───────────────
class Gate:
    """Не больше LIMIT запросов за WINDOW секунд на один ключ — остальные ждут очереди."""

    def __init__(self):
        self.used, self.locks = {}, {}

    async def wait(self, key):
        h = hashlib.sha256(key.encode()).hexdigest()[:16]
        async with self.locks.setdefault(h, asyncio.Lock()):
            while True:
                t = time.monotonic()
                q = self.used[h] = [x for x in self.used.get(h, []) if t - x < WINDOW]
                if len(q) < LIMIT:
                    q.append(t)
                    return
                await asyncio.sleep(WINDOW - (t - q[0]) + 0.1)


gate = Gate()


async def _http(url, headers=None, params=None):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as s:
        async with s.get(url, headers=headers, params=params) as r:
            try:
                body = await r.json(content_type=None)
            except ValueError:
                body = None
            return r.status, body


async def call(key, path, **params):
    """GET /v1/ext/<path> → словарь ответа. Ошибки — ApiError с понятным текстом (ключа в тексте нет)."""
    await gate.wait(key)
    try:
        st, body = await _http(f"{API}/v1/ext/{path}", {"X-API-KEY": key, "X-LANGUAGE": "ru"}, params or None)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise ApiError(f"сервер игры не ответил ({type(e).__name__})") from None
    if st in (401, 403):
        raise KeyRefused("ключ не приняли: он неверный, отозван или доступ к API закрыт")
    if st in (400, 404):
        raise NotFound(f"такого раздела или сервера в API нет (код {st})")
    if st == 429:
        raise ApiError("слишком много запросов с этим ключом — подождём")
    if st != 200:
        raise ApiError(f"сервер игры ответил ошибкой {st}")
    if isinstance(body, dict) and isinstance(body.get("result"), dict):
        body = body["result"]
    if not isinstance(body, dict):
        raise ApiError("сервер игры прислал непонятный ответ")
    return body


async def servers(proj):
    """[(id, название)] серверов проекта — открытый список, ключ не нужен. Не вышло — известные."""
    try:
        st, body = await _http(f"{API}/meta/servers", params={"project": proj, "region": "ru"})
        rows = ((body or {}).get("result") or {}).get("servers") or [] if st == 200 else []
        out = [(str(r["id"]), str(r["name"])) for r in rows if r.get("id") and r.get("name")]
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, AttributeError, TypeError, KeyError):
        out = []
    return out or SERVERS.get(proj, [])


async def probe(key, server):
    """Проверка ключа настоящим запросом → код сервера так, как его понимает API (RO1 или ro1)."""
    last = None
    for sid in dict.fromkeys((server.upper(), server)):
        try:
            await call(key, f"captures/{sid}")
            return sid
        except NotFound as e:
            last = e
    raise last


# ─────────────── разбор ответов ───────────────
def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError, OverflowError):
        return None


def _unix(v):
    if isinstance(v, str) and "-" in v:  # 2026-05-16T17:00:00.000Z
        try:
            d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
            return int((d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)).timestamp())
        except ValueError:
            return None
    n = _int(v)
    return None if not n or n <= 0 else n // 1000 if n > 10 ** 11 else n


def today():
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)).strftime("%Y-%m-%d")


def title(what):
    """Раздел API — словами."""
    if what in MARKET:
        return f"цены: {MARKET[what][3]}"
    if what.startswith("rating:"):
        return f"рейтинг {PERIODS.get(what.split(':')[1], '')}".strip()
    return {"captures": "зоны каптов", "multipurpose": "ПСН", "mansions": "особняки", "arena": "арена", "family-wars": "войны семей"}.get(what, what)


def not_yet(db, gid, name, whats):
    """Данных раздела нет: ещё не загружали — или API отказал либо прислал пустой список (тогда «подожди» — неправда)."""
    rows = [r for r in db.all("SELECT what, err FROM game_sync WHERE guild_id=?", gid) if r["what"] in whats]
    if len(rows) < len(whats) or not all(r["err"] for r in rows):
        return f"⏳ {name}: ещё не загрузилось — после подключения ключа это занимает несколько минут."
    return f"⚠️ {name}: данных нет — {rows[0]['err'].lstrip('-')}. Проверяю дальше сам; подробности у владельца сервера: сайт → «Игра»."


def save_market(db, gid, kind, body, day=None):
    """Цены за последние 7 дней → точка истории на сегодня. Возвращает, сколько товаров записано."""
    field, keys, title, _ = MARKET[kind]
    day, rows = day or today(), []
    for r in body.get(field) or []:
        avg = _int(r.get("averagePrice")) if isinstance(r, dict) else None
        if not avg or avg <= 0 or r.get(keys[0]) is None:
            continue  # ничего не продано — цены нет
        rows.append((gid, kind, ":".join(str(r.get(k)) for k in keys), str(r.get(title) or r.get(keys[0]))[:120], day, avg,
                     _int(r.get("minPrice")), _int(r.get("maxPrice")), _int(r.get("soldCount")) or 0))
    if not rows:
        return 0
    _shelf(db).pop((gid, kind), None)
    db.c.executemany("INSERT OR REPLACE INTO game_prices(guild_id, kind, item, name, day, avg, low, high, sold) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", rows)
    if kind == "clothes":  # одежды тысячи — историю по ней не копим
        db.q("DELETE FROM game_prices WHERE guild_id=? AND kind=? AND day<>?", gid, kind, day)
    db.q("DELETE FROM game_prices WHERE guild_id=? AND kind=? AND (day<date(?, ?) OR (day<date(?, ?) AND "
         "strftime('%w', day)<>'1'))", gid, kind, day, f"-{KEEP_WEEKLY} days", day, f"-{KEEP_DAILY} days")
    db.c.commit()
    return len(rows)


def save_zones(db, gid, kind, body):
    """Кто что держит → список перемен [(зона, old_id, old, new_id, new)]. Первая загрузка — молча."""
    rows = {}
    for r in body.get(ZONES[kind][0]) or []:
        z = _int(r.get("zoneId")) if isinstance(r, dict) else None
        if z is not None:
            fid = _int(r.get("familyId"))
            rows[z] = (fid, str(r.get("familyName") or f"семья №{fid}")[:60] if fid else None, _unix(r.get("controlStartTime")),
                       str(r.get("mansionName") or "")[:60] or None)
    if not rows:
        return []  # пустой ответ — сбой, а не «всё освободилось»
    old = {r["zone"]: r for r in db.all("SELECT * FROM game_zones WHERE guild_id=? AND kind=?", gid, kind)}
    out = [(z, old[z]["family_id"], old[z]["family"], fid, name) for z, (fid, name, _, _) in sorted(rows.items())
           if z in old and old[z]["family_id"] != fid]
    for z, (fid, name, since, title) in rows.items():
        db.q("INSERT OR REPLACE INTO game_zones(guild_id, kind, zone, family_id, family, since, title) VALUES(?,?,?,?,?,?,?)",
             gid, kind, z, fid, name, since, title)
    for z, oi, o, ni, n in out:
        db.q("INSERT INTO game_zone_log(guild_id, kind, zone, old_id, old, new_id, new, ts) VALUES(?,?,?,?,?,?,?,?)",
             gid, kind, z, oi, o, ni, n, int(time.time()))
    db.q("DELETE FROM game_zone_log WHERE guild_id=? AND ts<?", gid, int(time.time()) - 180 * 86400)
    return out


def save_rating(db, gid, period, body):
    rows = []
    for r in body.get("organizations") or []:
        fid, place = (_int(r.get("familyId")), _int(r.get("rank"))) if isinstance(r, dict) else (None, None)
        if fid and place:
            rows.append((gid, period, fid, place, _int(r.get("prevRank")), str(r.get("name") or f"семья №{fid}")[:60],
                         str(r.get("tag") or "")[:20], _int(r.get("influence"))))
    if not rows:
        return 0
    db.q("DELETE FROM game_rating WHERE guild_id=? AND period=?", gid, period)
    db.c.executemany("INSERT OR REPLACE INTO game_rating(guild_id, period, family_id, place, prev, name, tag, influence) "
                     "VALUES(?,?,?,?,?,?,?,?)", rows)
    if period != "period":  # история мест — точка в день
        day = today()
        db.c.executemany("INSERT OR REPLACE INTO game_rating_day(guild_id, period, day, family_id, name, place, influence) "
                         "VALUES(?,?,?,?,?,?,?)", [(gid, period, day, r[2], r[5], r[3], r[7]) for r in rows])
        db.c.execute("DELETE FROM game_rating_day WHERE guild_id=? AND day<date(?, '-120 days')", (gid, day))
    db.c.commit()
    return len(rows)


def save_arena(db, gid, body):
    rows = []
    for r in body.get("matches") or []:
        i = _int(r.get("id")) if isinstance(r, dict) else None
        if i:
            rows.append((gid, i, str(r.get("gamemode") or "—")[:40], str(r.get("status") or "")[:30],
                         str(r.get("creatorLogin") or "")[:60], str(r.get("leaderLogin") or "")[:60], _int(r.get("bank")),
                         _int(r.get("bankTax")), _unix(r.get("createDate")), _unix(r.get("startDate")), _unix(r.get("endDate"))))
    db.c.executemany("INSERT OR REPLACE INTO game_arena(guild_id, id, mode, status, creator, leader, bank, tax, created, start, "
                     "finish) VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.c.execute("DELETE FROM game_arena WHERE guild_id=? AND created<?", (gid, int(time.time()) - 90 * 86400))
    db.c.commit()
    return len(rows)


def save_wars(db, gid, body):
    n = 0
    for r in body.get("captures") or []:
        i = _int(r.get("id")) if isinstance(r, dict) else None
        if not i:
            continue
        n += 1
        db.c.execute("INSERT OR REPLACE INTO game_wars(guild_id, id, zone, place, att_id, att, def_id, def, winner, att_n, def_n, "
                     "status, start, finish) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (gid, i, _int(r.get("gangZoneId")), str(r.get("selectedMapName") or "")[:60], _int(r.get("attackersId")),
                      str(r.get("attackersName") or "")[:60], _int(r.get("defendersId")), str(r.get("defendersName") or "")[:60],
                      _int(r.get("winner")), _int(r.get("uniqueAttackers")), _int(r.get("uniqueDefenders")),
                      str(r.get("status") or "")[:30], _unix(r.get("startAt")), _unix(r.get("endAt"))))
        teams = r.get("players")
        for p in [p for t in (teams.values() if isinstance(teams, dict) else []) if isinstance(t, list) for p in t]:
            if isinstance(p, dict) and p.get("name"):
                db.c.execute("INSERT OR REPLACE INTO game_war_people(guild_id, war, player, family_id, family, damage, kills) "
                             "VALUES(?,?,?,?,?,?,?)", (gid, i, str(p["name"])[:60], _int(p.get("familyId")),
                                                       str(p.get("familyName") or "")[:60], _int(p.get("damage")), _int(p.get("kills"))))
    old = int(time.time()) - 90 * 86400
    db.c.execute("DELETE FROM game_war_people WHERE guild_id=? AND war IN (SELECT id FROM game_wars WHERE guild_id=? AND start<?)",
                 (gid, gid, old))
    db.c.execute("DELETE FROM game_wars WHERE guild_id=? AND start<?", (gid, old))
    db.c.commit()
    return n


def wipe(db, gid):
    _shelf(db).clear()
    for t in TABLES:
        db.q(f"DELETE FROM {t} WHERE guild_id=?", gid)


# ─────────────── наша семья ───────────────
_LAT = dict(zip("абвгдезийклмнопрстуфхцыэ", "abvgdeziiklmnoprstufhcie"))
_LAT.update({"ё": "e", "ж": "zh", "ч": "ch", "ш": "sh", "щ": "sh", "ю": "yu", "я": "ya", "ъ": "", "ь": ""})


def norm(s):
    return re.sub(r"[^0-9a-zа-я]+", "", str(s or "").lower().replace("ё", "е"))


def latin(s):
    return "".join(_LAT.get(c, c) for c in norm(s)).replace("y", "i")  # «ы», «й», y и i пишут кто как


def families(db, gid):
    """{id: название} — все семьи, которых видно в рейтинге и на точках."""
    out = {r["family_id"]: r["family"] for r in db.all("SELECT DISTINCT family_id, family FROM game_zones WHERE guild_id=? "
                                                       "AND family_id IS NOT NULL", gid)}
    out.update({r["family_id"]: r["name"] for r in db.all("SELECT family_id, name FROM game_rating WHERE guild_id=?", gid)})
    return out


def our(db, gid):
    """Номер нашей семьи в игре: выбранный на сайте или найденный по названию (если совпала ровно одна)."""
    raw = str(db.gget(gid, "game:family") or "")
    if raw.isdigit():
        return int(raw)
    from .family import profile
    p = profile(db, gid)
    want = {latin(p.get(k)) for k in ("name", "gen", "title")} - {""}
    hit = [i for i, n in families(db, gid).items() if latin(n) in want]
    return hit[0] if len(hit) == 1 else None


# ─────────────── ответы (только из базы) ───────────────
def _esc(s):
    return re.sub(r"([*_`~|>\\\[\]])", r"\\\1", str(s or "")).replace("@", "@​").replace("<", "‹")


def money(db, gid, n):
    return f"{int(n):,}".replace(",", " ") + " " + (projects.info(db, gid).get("money") or "₽")


def synced(db, gid, *what):
    marks = ",".join("?" * len(what))
    r = db.one(f"SELECT MIN(ok_ts) t FROM game_sync WHERE guild_id=? AND what IN ({marks}) AND ok_ts>0", gid, *what)
    return r["t"] if r else None


_shelves: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()  # база → {(семья, вид): [готовые к поиску товары]}


def _shelf(db):
    return _shelves.setdefault(db, {})


def _goods(db, gid, kind):
    """Свежие цены раздела с готовыми для поиска строками: [(строка, название, латиницей, код, части)]. Собираем один раз
    на загрузку цен: одежды тысячи, переводить её в латиницу на каждый вопрос — секунды."""
    if (gid, kind) not in _shelf(db):
        rows = db.all("SELECT p.* FROM game_prices p JOIN (SELECT item, MAX(day) d FROM game_prices WHERE guild_id=? AND kind=? GROUP BY "
                      "item) x ON p.item=x.item AND p.day=x.d WHERE p.guild_id=? AND p.kind=?", gid, kind, gid, kind)
        _shelf(db)[(gid, kind)] = [(r, norm(r["name"]), latin(r["name"]), latin(r["item"]) if kind == "vehicles" else "",
                                    tuple({latin(p) for p in [r["name"], *str(r["name"]).split()]})) for r in rows]
    return _shelf(db)[(gid, kind)]


def _score(words, q, ql, n, nl, item):
    """Точное вхождение: 100 — само название, 80… — все слова, 65 — кусок слитно, 0 — нет. words — [(слово, латиницей)]."""
    if q == n or ql == nl:
        return 100
    both = f"{n} {nl} {item}"
    if all(w in both or lat in both for w, lat in words):
        return 80 - min(len(n), 40) / 4
    return 65 if len(ql) >= 4 and (ql in nl or ql in item) else 0


def _alike(matcher, parts):
    """Похоже с опечаткой → 0…60. Дешёвые оценки — первыми: полное сравнение нужно единицам."""
    best = 0
    for p in parts:
        matcher.set_seq1(p)
        if matcher.real_quick_ratio() >= 0.78 and matcher.quick_ratio() >= 0.78:
            best = max(best, matcher.ratio())
    return best * 60 if best >= 0.78 else 0


def find(db, gid, query, kind=None, limit=5):
    """Товары по названию (кириллицей, латиницей, с опечаткой) — свежие цены, лучшее совпадение первым."""
    q, ql = norm(query), latin(query)
    if not q:
        return []
    words = [(norm(w), latin(w)) for w in str(query).split() if norm(w)]
    goods = [x for k in ([kind] if kind in MARKET else MARKET) for x in _goods(db, gid, k)]
    got = [(s, r["sold"] or 0, r) for r, n, nl, item, _ in goods if (s := _score(words, q, ql, n, nl, item)) > 0]
    if not got:  # точного нет — ищем с опечаткой
        m = difflib.SequenceMatcher(None, "", ql)
        got = [(s, r["sold"] or 0, r) for r, _, _, _, parts in goods if (s := _alike(m, parts)) > 0]
    got.sort(key=lambda x: (-x[0], -x[1]))
    return [r for _, _, r in got[:limit]]


def history(db, gid, kind, item):
    return db.all("SELECT day, avg, low, high, sold FROM game_prices WHERE guild_id=? AND kind=? AND item=? ORDER BY day",
                  gid, kind, item)


def price_text(db, gid, query, kind=None):
    """→ (текст, (заголовок, колонки, строки) для графика или None)."""
    if not db.one("SELECT 1 FROM game_prices WHERE guild_id=? LIMIT 1", gid):
        return not_yet(db, gid, "Цены", [kind] if kind in MARKET else list(MARKET)), None
    rows = find(db, gid, query, kind)
    if not rows:
        return (f"Не нашёл «{_esc(str(query)[:60])}» среди проданного за последнюю неделю. Назови иначе, как в игре: "
                "API показывает только то, что продавалось.\n" + source(db, gid, synced(db, gid, *MARKET))), None
    r = rows[0]
    m = lambda n: money(db, gid, n)  # noqa: E731
    text = f"💵 **{_esc(r['name'])}** ({MARKET[r['kind']][3]}): в среднем **{m(r['avg'])}**"
    if r["low"] and r["high"] and r["low"] != r["high"]:
        text += f", от {m(r['low'])} до {m(r['high'])}"
    text += f". Продано за 7 дней: {r['sold']}."
    if r["sold"] and r["sold"] < 3:
        text += " Продаж мало, цена может быть случайной."
    hist = history(db, gid, r["kind"], r["item"])
    last = dt.date.fromisoformat(r["day"])
    if (dt.date.fromisoformat(today()) - last).days >= 2:
        text += f"\n⚠️ Последние данные за {last.strftime('%d.%m')}: с тех пор продаж не было или API молчит."
    week = [h for h in hist if (last - dt.date.fromisoformat(h["day"])).days >= 7]
    if week and week[-1]["avg"]:
        old = week[-1]
        pc = round((r["avg"] - old["avg"]) * 100 / old["avg"])
        when = dt.date.fromisoformat(old["day"]).strftime("%d.%m")
        text += f"\n{'📈' if pc > 0 else '📉' if pc < 0 else '➖'} К {when}: {pc:+d} % (было {m(old['avg'])})."
    if len(rows) > 1:
        text += "\nПохожее: " + " · ".join(f"{_esc(x['name'])} — {m(x['avg'])}" for x in rows[1:4])
    chart = (str(r["name"]), ["День", "Средняя цена"], [[h["day"], h["avg"]] for h in hist]) if len(hist) >= 3 else None
    return text + "\n" + source(db, gid, synced(db, gid, r["kind"])), chart


def place_line(db, gid, period="week"):
    """«№3 за неделю (было №5), влияние 12 500» для нашей семьи или None."""
    fid = our(db, gid)
    r = db.one("SELECT * FROM game_rating WHERE guild_id=? AND period=? AND family_id=?", gid, period, fid) if fid else None
    if not r:
        return None
    s = f"**№{r['place']}** {PERIODS[period]}"
    if r["prev"] and r["prev"] != r["place"]:
        s += f" ({'🔺' if r['prev'] > r['place'] else '🔻'} было №{r['prev']})"
    return s + (f", влияние {r['influence']:,}".replace(",", " ") if r["influence"] is not None else "")


def rating_text(db, gid, period="week", top=10):
    period = period if period in PERIODS else "week"
    rows = db.all("SELECT * FROM game_rating WHERE guild_id=? AND period=? ORDER BY place", gid, period)
    if not rows:
        return not_yet(db, gid, f"Рейтинг {PERIODS[period]}", [f"rating:{period}"])
    fid = our(db, gid)
    out = [f"🏆 **Рейтинг организаций {PERIODS[period]}**"]
    for r in rows[:top]:
        mark = "👉 " if r["family_id"] == fid else ""
        infl = f" · {r['influence']:,}".replace(",", " ") if r["influence"] is not None else ""
        out.append(f"{mark}**{r['place']}.** {_esc(r['name'])}{infl}")
    mine = place_line(db, gid, period)
    if mine:
        out.append(f"\nНаша семья: {mine}")
    elif fid:
        out.append(f"\nНашей семьи в рейтинге {PERIODS[period]} нет.")
    else:
        out.append("\nКакая семья наша, я пока не знаю: выберите её на сайте → «Игра».")
    return "\n".join(out) + "\n" + source(db, gid, synced(db, gid, f"rating:{period}"))


def zones_text(db, gid, kind=None):
    fid, out = our(db, gid), []
    kinds = [kind] if kind in ZONES else list(ZONES)
    for k in kinds:
        rows = db.all("SELECT * FROM game_zones WHERE guild_id=? AND kind=? ORDER BY zone", gid, k)
        if not rows:
            continue
        _, icon, title = ZONES[k]
        named = {r["zone"]: _esc(r["title"]) for r in rows if r["title"]}
        held = {}
        for r in rows:
            if r["family_id"]:
                held.setdefault((r["family_id"], r["family"]), []).append(r["zone"])
        free = sum(not r["family_id"] for r in rows)
        out.append(f"{icon} **{title}** — всего {len(rows)}" + (f", свободно {free}" if free else ""))
        for (i, name), z in sorted(held.items(), key=lambda x: -len(x[1]))[:8]:
            nums = ", ".join(named.get(x) or f"№{x}" for x in z[:12]) + ("…" if len(z) > 12 else "")
            out.append(f"{'👉 ' if i == fid else ''}{_esc(name)} — {len(z)} ({nums})")
        if fid and not any(i == fid for i, _ in held):
            out.append("За нами сейчас ничего нет.")
    if not out:
        return not_yet(db, gid, "Точки", [kind] if kind in ZONES else ["captures", "multipurpose"])
    if not fid:
        out.append("\nКакая семья наша, я пока не знаю: выберите её на сайте → «Игра».")
    return "\n".join(out)[:1700] + "\n" + source(db, gid, synced(db, gid, *kinds))


def change_lines(kind, changes, fid, only_ours=False, titles=None):
    """Перемены на точках → строки для канала: наши потери и захваты — первыми."""
    _, icon, title = ZONES[kind]
    ours, rest = [], []
    for z, oi, o, ni, n in changes:
        o, n = _esc(o), _esc(n)
        what = f"{title} «{_esc(titles[z])}»" if (titles or {}).get(z) else f"{title} №{z}"
        if fid and ni == fid:
            ours.append(f"🟢 **{what} теперь за нами**" + (f", забрали у «{o}»" if oi else ""))
        elif fid and oi == fid:
            ours.append(f"🔴 **{what}: потеряли**" + (f", теперь у «{n}»" if ni else ", сейчас ничья"))
        else:
            rest.append(f"{icon} {what}: " + (f"«{o}» → «{n}»" if oi and ni else f"заняла «{n}»" if ni else
                                                    f"«{o}» потеряла, сейчас ничья"))
    return ours + ([] if only_ours else rest)


# ─────────────── организации ───────────────
def orgs(db, gid):
    """Все организации, которых видно в API (рейтинги + кто держит точки) → [{id, name, tag, week, season, period, …}]."""
    out = {}

    def one(i, name):
        return out.setdefault(i, {"id": i, "name": name, "tag": "", **{p: None for p in PERIODS}, **{f"infl_{p}": None for p in PERIODS},
                                  **{k: 0 for k in ZONES}})
    for r in db.all("SELECT family_id, family, kind, COUNT(*) n FROM game_zones WHERE guild_id=? AND family_id IS NOT NULL "
                    "GROUP BY family_id, kind", gid):
        one(r["family_id"], r["family"])[r["kind"]] = r["n"]
    for r in db.all("SELECT * FROM game_rating WHERE guild_id=?", gid):
        o = one(r["family_id"], r["name"])
        o.update({"name": r["name"], "tag": r["tag"] or o["tag"], r["period"]: r["place"], f"infl_{r['period']}": r["influence"]})
    far = 10 ** 9
    return sorted(out.values(), key=lambda o: (o["season"] or far, o["week"] or far, o["period"] or far, str(o["name"]).lower()))


def find_org(db, gid, query):
    """Организация по названию, тегу или номеру → словарь orgs() или None."""
    q, ql = norm(query), latin(query)
    if not q:
        return None
    best, top = None, 0
    for o in orgs(db, gid):
        n, t = latin(o["name"]), latin(o["tag"])
        s = (100 if ql in (n, t) or q == str(o["id"]) else 80 if len(ql) >= 3 and ql in n else
             60 * difflib.SequenceMatcher(None, ql, n).ratio())
        if s > top:
            best, top = o, s
    return best if top >= 45 else None


def orgs_table(db, gid):
    fid = our(db, gid)
    rows = [[o["season"], ("» " if o["id"] == fid else "") + str(o["name"]), o["tag"] or None, o["infl_season"], o["week"],
             o["multipurpose"] or None, o["captures"] or None] for o in orgs(db, gid)]
    return ["Место (сезон)", "Организация", "Тег", "Влияние", "Место (неделя)", "ПСН", "Зоны"], rows


def orgs_text(db, gid):
    """«Какие организации есть на сервере»: сколько их и названия, сколько влезет (полностью — таблицей)."""
    rows = orgs(db, gid)
    if not rows:
        return not_yet(db, gid, "Организации", ["rating:week", "rating:season"]), None
    fid, names, used = our(db, gid), [], 0
    for o in rows:
        s = f"**{_esc(o['name'])}**" if o["id"] == fid else _esc(o["name"])
        if used + len(s) > 1300:
            names.append(f"…и ещё {len(rows) - len(names)}, полный список в таблице")
            break
        names.append(s)
        used += len(s) + 2
    ranked = sum(bool(o["season"] or o["week"] or o["period"]) for o in rows)
    text = (f"🏛 **Организации на сервере: {len(rows)}** (в рейтинге {ranked})\n" + ", ".join(names) +
            "\n-# Это все, кого отдаёт API игры: кто есть в рейтинге или держит точки.")
    return text + "\n" + source(db, gid, synced(db, gid, "rating:season", "rating:week")), orgs_table(db, gid)


def org_text(db, gid, query):
    """Карточка одной организации → (текст, график влияния по дням или None)."""
    o = find_org(db, gid, query)
    if not o:
        return (f"Организации «{_esc(str(query)[:60])}» в данных игры нет: API показывает тех, кто в рейтинге или держит точки.\n"
                + source(db, gid)), None
    i, out = o["id"], [f"🏛 **{_esc(o['name'])}**" + (f" ({_esc(o['tag'])})" if o["tag"] else "") + f" · номер {o['id']}"]
    for p, word in PERIODS.items():
        if o[p]:
            infl = o[f"infl_{p}"]
            out.append(f"🏆 {word}: **№{o[p]}**" + (f", влияние {infl:,}".replace(",", " ") if infl is not None else ""))
    if not any(o[p] for p in PERIODS):
        out.append("🏆 В рейтинге её нет.")
    for k, (_, icon, title) in ZONES.items():
        z = db.all("SELECT zone, title, since FROM game_zones WHERE guild_id=? AND kind=? AND family_id=? ORDER BY since", gid, k, i)
        if z:
            out.append(f"{icon} {title}: {len(z)} — " + ", ".join(
                (_esc(r["title"]) if r["title"] else f"№{r['zone']}") + (f" (с <t:{r['since']}:d>)" if r["since"] else "") for r in z[:6])
                + ("…" if len(z) > 6 else ""))
    t = int(time.time()) - 30 * 86400
    got = db.one("SELECT SUM(new_id=?) a, SUM(old_id=?) b FROM game_zone_log WHERE guild_id=? AND ts>?", i, i, gid, t)
    if got and (got["a"] or got["b"]):
        out.append(f"🔄 За 30 дней забрали точек: {got['a'] or 0}, потеряли: {got['b'] or 0}")
    w = db.one("SELECT COUNT(*) n, SUM(winner=?) w FROM game_wars WHERE guild_id=? AND (att_id=? OR def_id=?) AND winner IS NOT NULL",
               i, gid, i, i)
    if w and w["n"]:
        out.append(f"⚔️ Войн за 90 дней: {w['n']}, побед: {w['w'] or 0}")
    hist = db.all("SELECT day, influence FROM game_rating_day WHERE guild_id=? AND period='season' AND family_id=? ORDER BY day", gid, i)
    hist = [[h["day"], h["influence"]] for h in hist if h["influence"] is not None]
    chart = (f"{o['name']}: влияние за сезон", ["День", "Влияние"], hist) if len(hist) >= 3 else None
    return "\n".join(out) + "\n" + source(db, gid, synced(db, gid, "rating:week")), chart


# ─────────────── маркетплейс целиком ───────────────
VIEWS = {"top": "что чаще продают", "expensive": "самое дорогое", "cheap": "самое дешёвое", "up": "что подорожало за неделю",
         "down": "что подешевело за неделю", "total": "обороты по разделам"}


def latest(db, gid, kind=None):
    """Свежий срез цен (по каждому разделу — последний загруженный день)."""
    sql = ("SELECT p.* FROM game_prices p JOIN (SELECT kind k, MAX(day) d FROM game_prices WHERE guild_id=? GROUP BY kind) x "
           "ON p.kind=x.k AND p.day=x.d WHERE p.guild_id=?")
    return db.all(sql + (" AND p.kind=?" if kind in MARKET else ""), gid, gid, *([kind] if kind in MARKET else []))


def market_text(db, gid, view="top", kind=None, low=None, high=None, top=15):
    """Обзор рынка игры → (текст, (колонки, строки) таблицы или None). low/high — границы средней цены."""
    view = view if view in VIEWS else "top"
    rows = latest(db, gid, kind)
    if not rows:
        return not_yet(db, gid, "Цены", [kind] if kind in MARKET else list(MARKET)), None
    m = lambda n: money(db, gid, n)  # noqa: E731
    foot = "\n" + source(db, gid, synced(db, gid, *([kind] if kind in MARKET else MARKET)))
    if view == "total":
        agg = {}
        for r in rows:
            a = agg.setdefault(r["kind"], [0, 0, 0])
            a[0] += 1
            a[1] += r["sold"] or 0
            a[2] += (r["sold"] or 0) * r["avg"]
        data = [[MARKET[k][3], a[0], a[1], a[2]] for k, a in sorted(agg.items(), key=lambda x: -x[1][2])]
        text = "🛒 **Маркетплейс за 7 дней**\n" + "\n".join(f"{n}: продано {s}, примерно на {m(t)}" for n, _, s, t in data)
        return text + "\n-# Оборот — средняя цена × число продаж." + foot, (["Раздел", "Видов товара", "Продано", "Оборот"], data)
    rows = [r for r in rows if (low is None or r["avg"] >= low) and (high is None or r["avg"] <= high)]
    cols, what = ["Товар", "Вид", "Средняя", "От", "До", "Продано"], ""
    if view in ("up", "down"):
        day = max((r["day"] for r in rows), default=today())
        past = {(h["kind"], h["item"]): h["avg"] for h in db.all(
            "SELECT kind, item, avg FROM game_prices WHERE guild_id=? AND day<=date(?, '-6 days') AND day>=date(?, '-14 days') "
            "ORDER BY day", gid, day, day)}
        if not past:
            return "Что подорожало и подешевело, смогу сказать, когда накоплю цены хотя бы за неделю." + foot, None
        diff = [(round((r["avg"] - past[(r["kind"], r["item"])]) * 100 / past[(r["kind"], r["item"])]), r) for r in rows
                if past.get((r["kind"], r["item"])) and (r["sold"] or 0) >= 2]  # одна случайная продажа — не тренд
        diff = [(p, r) for p, r in diff if (p > 0 if view == "up" else p < 0)]
        diff.sort(key=lambda x: -abs(x[0]))
        data = [[r["name"], MARKET[r["kind"]][3], past[(r["kind"], r["item"])], r["avg"], p, r["sold"]] for p, r in diff[:top]]
        cols = ["Товар", "Вид", "Было", "Стало", "Изменение, %", "Продано"]
        lines = [f"{i}. {_esc(d[0])}: {m(d[2])} → **{m(d[3])}** ({d[4]:+d} %)" for i, d in enumerate(data, 1)]
    else:
        key = {"top": lambda r: -(r["sold"] or 0), "expensive": lambda r: -r["avg"], "cheap": lambda r: r["avg"]}[view]
        data = [[r["name"], MARKET[r["kind"]][3], r["avg"], r["low"], r["high"], r["sold"]] for r in sorted(rows, key=key)[:top]]
        lines = [f"{i}. {_esc(d[0])}: **{m(d[2])}**, продано {d[5]}" for i, d in enumerate(data, 1)]
        what = f"\nВсего подходит: {len(rows)}." if low is not None or high is not None else ""
    limits = (f" от {m(low)}" if low is not None else "") + (f" до {m(high)}" if high is not None else "")
    head = f"🛒 **Маркетплейс: {VIEWS[view]}**" + (f" · {MARKET[kind][3]}" if kind in MARKET else "") + limits
    if not data:
        return head + "\nПодходящего среди проданного за неделю нет." + foot, None
    return head + "\n" + "\n".join(lines[:10]) + what + foot, (cols, data)


# ─────────────── арена, войны, история точек ───────────────
def arena_text(db, gid, days=7):
    """Матчи арены за N дней → (текст, таблица матчей или None)."""
    days = max(1, min(90, int(days or 7)))
    rows = db.all("SELECT * FROM game_arena WHERE guild_id=? AND COALESCE(start, created)>? ORDER BY COALESCE(start, created) DESC",
                  gid, int(time.time()) - days * 86400)
    ts = synced(db, gid, "arena")
    if not rows:
        return (f"За {days} дн. матчей арены в данных игры нет.\n" + source(db, gid, ts) if ts else
                "Данных арены пока нет: раздел ещё не загрузился или закрыт для этого ключа."), None
    modes, makers = {}, {}
    for r in rows:
        modes[r["mode"]] = modes.get(r["mode"], 0) + 1
        if r["creator"]:
            makers[r["creator"]] = makers.get(r["creator"], 0) + 1
    bank = [r["bank"] for r in rows if r["bank"]]
    out = [f"🥊 **Арена за {days} дн.: матчей {len(rows)}**",
           "Режимы: " + ", ".join(f"{_esc(k)} — {n}" for k, n in sorted(modes.items(), key=lambda x: -x[1])[:6])]
    if bank:
        out.append(f"Банки: всего {money(db, gid, sum(bank))}, самый большой {money(db, gid, max(bank))}")
    if makers:
        out.append("Чаще создают: " + ", ".join(f"{_esc(k)} ({n})" for k, n in sorted(makers.items(), key=lambda x: -x[1])[:5]))

    def when(t):
        return dt.datetime.fromtimestamp(t + 10800, dt.timezone.utc).strftime("%d.%m %H:%M") if t else None
    data = [[when(r["start"] or r["created"]), r["mode"], r["creator"] or None, r["bank"],
             round((r["finish"] - r["start"]) / 60) if r["start"] and r["finish"] else None, r["status"]] for r in rows]
    return "\n".join(out) + "\n" + source(db, gid, ts), (["Начало (МСК)", "Режим", "Создал", "Банк", "Минут", "Статус"], data)


def _top(d, n=6):
    return ", ".join(f"{_esc(k)} — {v}" for k, v in sorted(d.items(), key=lambda x: -x[1])[:n])


def changes_text(db, gid, days=7, kind=None, name=None):
    """Кто какие точки забирал и терял за N дней (с тех пор, как бот следит)."""
    days = max(1, min(180, int(days or 7)))
    o = find_org(db, gid, name) if name else None
    if name and not o:
        return f"Организации «{_esc(str(name)[:60])}» в данных игры нет.\n" + source(db, gid)
    rows = [r for r in db.all("SELECT * FROM game_zone_log WHERE guild_id=? AND ts>? ORDER BY id DESC", gid,
                              int(time.time()) - days * 86400)
            if (kind not in ZONES or r["kind"] == kind) and (not o or o["id"] in (r["old_id"], r["new_id"]))]
    foot = "\n" + source(db, gid, synced(db, gid, *([kind] if kind in ZONES else ("captures", "multipurpose"))))
    if not rows:
        return f"За {days} дн. точки не переходили из рук в руки. Слежу с момента подключения ключа." + foot
    took, lost = {}, {}
    for r in rows:
        if r["new_id"]:
            took[r["new"]] = took.get(r["new"], 0) + 1
        if r["old_id"]:
            lost[r["old"]] = lost.get(r["old"], 0) + 1
    out = [f"🔄 **Смен владельца у точек за {days} дн.: {len(rows)}**"]
    out += [f"{word}: {_top(d)}" for d, word in ((took, "Забирали"), (lost, "Теряли")) if d]
    titles = {(r["kind"], r["zone"]): r["title"] for r in db.all("SELECT kind, zone, title FROM game_zones WHERE guild_id=? AND "
                                                                 "title IS NOT NULL", gid)}
    for r in rows[:8]:
        t = titles.get((r["kind"], r["zone"]))
        out.append(f"<t:{r['ts']}:R> {ZONES[r['kind']][1]} {ZONES[r['kind']][2]} " + (f"«{_esc(t)}»" if t else f"№{r['zone']}") +
                   f": {_esc(r['old']) if r['old_id'] else 'ничья'} → {_esc(r['new']) if r['new_id'] else 'ничья'}")
    return "\n".join(out) + foot


def wars_text(db, gid, days=7, name=None):
    days = max(1, min(90, int(days or 7)))
    ts = synced(db, gid, "family-wars")
    if not ts:
        return changes_text(db, gid, days, "captures", name)  # раздел «войны» проекту не открыт — отвечаем по смене зон
    o = find_org(db, gid, name) if name else None
    if name and not o:
        return f"Организации «{_esc(str(name)[:60])}» в данных игры нет.\n" + source(db, gid, ts)
    rows = [r for r in db.all("SELECT * FROM game_wars WHERE guild_id=? AND start>? ORDER BY start DESC", gid,
                              int(time.time()) - days * 86400) if not o or o["id"] in (r["att_id"], r["def_id"])]
    if not rows:
        return f"Войн за {days} дн. в данных игры нет.\n" + source(db, gid, ts)
    out = [f"⚔️ **Войны семей за {days} дн.: {len(rows)}**"]
    for r in rows[:10]:
        win = r["att"] if r["winner"] == r["att_id"] else r["def"] if r["winner"] == r["def_id"] else None
        out.append(f"<t:{r['start']}:R> {_esc(r['att'])} ({r['att_n'] or '?'}) напали на {_esc(r['def'])} ({r['def_n'] or '?'})"
                   + (f", {_esc(r['place'])}" if r["place"] else "") + (f". Победа: **{_esc(win)}**" if win else ""))
    ids = [r["id"] for r in rows[:200]]
    best = db.all(f"SELECT player, family, SUM(kills) k, SUM(damage) d FROM game_war_people WHERE guild_id=? AND war IN "
                  f"({','.join('?' * len(ids))}) GROUP BY player ORDER BY k DESC, d DESC LIMIT 5", gid, *ids)
    if best:
        out.append("Больше всех убийств: " + ", ".join(f"{_esc(b['player'])} ({_esc(b['family'])}) — {b['k'] or 0}" for b in best))
    return "\n".join(out)[:1700] + "\n" + source(db, gid, ts)
