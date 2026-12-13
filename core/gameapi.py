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
ZONES = {"multipurpose": ("premises", "🏢", "ПСН"), "captures": ("zones", "⚔️", "Зона каптов")}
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
CREATE TABLE IF NOT EXISTS game_sync(guild_id INTEGER NOT NULL, what TEXT NOT NULL, ok_ts INTEGER DEFAULT 0,
    try_ts INTEGER DEFAULT 0, err TEXT, PRIMARY KEY(guild_id, what));
"""
TABLES = ("game_prices", "game_zones", "game_zone_log", "game_rating", "game_sync")


def ensure(db):
    db.c.executescript(SCHEMA)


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
    n = _int(v)
    return None if not n or n <= 0 else n // 1000 if n > 10 ** 11 else n


def today():
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)).strftime("%Y-%m-%d")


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
            rows[z] = (fid, str(r.get("familyName") or f"семья №{fid}")[:60] if fid else None, _unix(r.get("controlStartTime")))
    if not rows:
        return []  # пустой ответ — сбой, а не «всё освободилось»
    old = {r["zone"]: r for r in db.all("SELECT * FROM game_zones WHERE guild_id=? AND kind=?", gid, kind)}
    out = [(z, old[z]["family_id"], old[z]["family"], fid, name) for z, (fid, name, _) in sorted(rows.items())
           if z in old and old[z]["family_id"] != fid]
    for z, (fid, name, since) in rows.items():
        db.q("INSERT OR REPLACE INTO game_zones(guild_id, kind, zone, family_id, family, since) VALUES(?,?,?,?,?,?)",
             gid, kind, z, fid, name, since)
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
    db.c.commit()
    return len(rows)


def wipe(db, gid):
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


def _score(words, q, ql, name, item):
    n, nl = norm(name), latin(name)
    if q == n or ql == nl:
        return 100
    both = n + " " + nl + " " + latin(item)
    if all(w in both or latin(w) in both for w in words):
        return 80 - min(len(n), 40) / 4
    if len(ql) >= 4 and (ql in nl or ql in latin(item)):
        return 65
    best = max((difflib.SequenceMatcher(None, ql, latin(part)).ratio() for part in [name, *str(name).split()]), default=0)
    return best * 60 if best >= 0.78 else 0


def find(db, gid, query, kind=None, limit=5):
    """Товары по названию (кириллицей, латиницей, с опечаткой) — свежие цены, лучшее совпадение первым."""
    q, ql = norm(query), latin(query)
    if not q:
        return []
    words = [norm(w) for w in str(query).split() if norm(w)]
    sql = ("SELECT p.* FROM game_prices p JOIN (SELECT kind, item, MAX(day) d FROM game_prices WHERE guild_id=? GROUP BY kind, "
           "item) x ON p.kind=x.kind AND p.item=x.item AND p.day=x.d WHERE p.guild_id=?")
    args = [gid, gid]
    if kind in MARKET:
        sql, args = sql + " AND p.kind=?", args + [kind]
    got = [(s, r["sold"] or 0, r) for r in db.all(sql, *args)
           if (s := _score(words, q, ql, r["name"], r["item"] if r["kind"] == "vehicles" else "")) > 0]
    got.sort(key=lambda x: (-x[0], -x[1]))
    return [r for _, _, r in got[:limit]]


def history(db, gid, kind, item):
    return db.all("SELECT day, avg, low, high, sold FROM game_prices WHERE guild_id=? AND kind=? AND item=? ORDER BY day",
                  gid, kind, item)


def price_text(db, gid, query, kind=None):
    """→ (текст, (заголовок, колонки, строки) для графика или None)."""
    if not db.one("SELECT 1 FROM game_prices WHERE guild_id=? LIMIT 1", gid):
        return "⏳ Цены ещё не загрузились: после подключения ключа это занимает несколько минут.", None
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
        return "⏳ Рейтинг ещё не загрузился: после подключения ключа это занимает несколько минут."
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
        held = {}
        for r in rows:
            if r["family_id"]:
                held.setdefault((r["family_id"], r["family"]), []).append(r["zone"])
        free = sum(not r["family_id"] for r in rows)
        out.append(f"{icon} **{title}** — всего {len(rows)}" + (f", свободно {free}" if free else ""))
        for (i, name), z in sorted(held.items(), key=lambda x: -len(x[1]))[:8]:
            nums = ", ".join(f"№{x}" for x in z[:12]) + ("…" if len(z) > 12 else "")
            out.append(f"{'👉 ' if i == fid else ''}{_esc(name)} — {len(z)} ({nums})")
        if fid and not any(i == fid for i, _ in held):
            out.append("За нами сейчас ничего нет.")
    if not out:
        return "⏳ Данные по точкам ещё не загрузились: после подключения ключа это занимает несколько минут."
    if not fid:
        out.append("\nКакая семья наша, я пока не знаю: выберите её на сайте → «Игра».")
    return "\n".join(out)[:1700] + "\n" + source(db, gid, synced(db, gid, *kinds))


def change_lines(kind, changes, fid, only_ours=False):
    """Перемены на точках → строки для канала: наши потери и захваты — первыми."""
    _, icon, title = ZONES[kind]
    ours, rest = [], []
    for z, oi, o, ni, n in changes:
        o, n = _esc(o), _esc(n)
        if fid and ni == fid:
            ours.append(f"🟢 **{title} №{z} теперь наша**" + (f", забрали у «{o}»" if oi else ""))
        elif fid and oi == fid:
            ours.append(f"🔴 **{title} №{z} потеряна**" + (f", теперь у «{n}»" if ni else ", сейчас ничья"))
        else:
            rest.append(f"{icon} {title} №{z}: " + (f"«{o}» → «{n}»" if oi and ni else f"заняла «{n}»" if ni else
                                                    f"«{o}» потеряла, сейчас ничья"))
    return ours + ([] if only_ours else rest)
