# -*- coding: utf-8 -*-
"""Журнал онлайна второго аккаунта Telegram — ЛИЧНОЕ владельца бота.

Пишет программа на ПК владельца (tg-online/tg_online.py): только она входит в Telegram, сюда приходят лишь отрезки
«зашёл — вышел» (`POST /api/v1/tg`, ключ — core/webapi.py). Доступа к Telegram, номера и имени аккаунта у бота нет.
Discord: свои аккаунты владельца из списка слежки (tg_state.discord — id через запятую; выбор на странице журнала)
добавляются второй полосой, итог дня — «хоть где-то», пересечения не двоятся.
Ключ записи — (владелец, начало), поэтому повторная отправка ничего не двоит. Показ — сайт `/admin/tg`
(core/webtg.py) и `/бот телеграм`. Пока программа не работала — tg_gaps («нет данных»), в онлайн не считаем."""
import datetime as dt
import math
import time

from core import presence as pr

KEEP_DAYS = 365
LOST_SEC = 300        # метки программы нет дольше — данных «сейчас» нет
BEAT_PAD = 90         # открытая сессия не длиннее последней метки + запас
PAUSE = 600           # пауза короче — тот же период активности
MAX_ROWS = 500        # за один запрос
TABLES = ("tg_sessions", "tg_gaps", "tg_state")
SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_sessions(
    user_id INTEGER NOT NULL, start REAL NOT NULL, end REAL, note TEXT DEFAULT '', PRIMARY KEY(user_id, start));
CREATE TABLE IF NOT EXISTS tg_gaps(
    user_id INTEGER NOT NULL, start REAL NOT NULL, end REAL NOT NULL, PRIMARY KEY(user_id, start));
CREATE TABLE IF NOT EXISTS tg_state(user_id INTEGER PRIMARY KEY, beat REAL DEFAULT 0, notify INTEGER DEFAULT 0);
"""


def ensure(db):
    pr.ensure(db)  # список слежки — свои аккаунты Discord берём оттуда
    db.c.executescript(SCHEMA)
    cols = {r[1] for r in db.c.execute("PRAGMA table_info(tg_state)")}
    if "discord" not in cols:
        db.c.execute("ALTER TABLE tg_state ADD COLUMN discord TEXT")  # свои аккаунты Discord; NULL — не выбирал
        db.c.commit()
    if "tz" not in cols:
        db.c.execute("ALTER TABLE tg_state ADD COLUMN tz INTEGER")  # минуты от UTC — как на ПК владельца
        db.c.commit()


def zone(db, uid):
    """Часы владельца (их присылает программа); ещё не присылала — МСК."""
    m = state(db, uid).get("tz")
    return pr.MSK if m is None else dt.timezone(dt.timedelta(minutes=m))


def zone_name(z):
    m = int(z.utcoffset(None).total_seconds()) // 60
    return f"UTC{'+' if m >= 0 else '−'}{abs(m) // 60}" + (f":{abs(m) % 60:02d}" if m % 60 else "")


def state(db, uid):
    r = db.one("SELECT * FROM tg_state WHERE user_id=?", uid)
    return dict(r) if r else {"user_id": uid, "beat": 0, "notify": 0, "tz": None, "discord": None}


def set_notify(db, uid, on):
    db.q("INSERT INTO tg_state(user_id, notify) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET notify=excluded.notify",
         uid, 1 if on else 0)


def discord_ids(db, uid):
    """Свои аккаунты Discord — только из списка слежки владельца. Не выбирал, а в списке один — берём его."""
    mine = [r["user_id"] for r in pr.targets(db, uid)]
    raw = state(db, uid).get("discord")
    if raw is None:
        if len(mine) != 1:
            return []
        set_discord(db, uid, mine)  # запоминаем: добавит в слежку ещё кого-то — чужой сюда не попадёт
        return mine
    have_ = {int(x) for x in raw.split(",") if x.isdigit()}
    return [u for u in mine if u in have_]


def set_discord(db, uid, ids):
    mine = {r["user_id"] for r in pr.targets(db, uid)}
    db.q("INSERT INTO tg_state(user_id, discord) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET "
         "discord=excluded.discord", uid, ",".join(str(u) for u in ids if u in mine))


def union(parts):
    """Склеивает пересекающиеся отрезки [(a, b)]."""
    out = []
    for a, b in sorted(parts):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def discord_sessions(db, ids, frm, to, now=None):
    """Как sessions(), но из presence_log: подряд идущие «в сети/отошёл/не беспокоить» — один заход; заметка — с чего и
    во что играл. Несколько аккаунтов — заходы вперемешку, в заметке имя не нужно: время считаем через union."""
    now, out = now or to, []
    for u in ids:
        run = None
        for a, b, st, dev, game in pr.segments(db, u, frm, to):
            if st not in pr.ON:
                run = None
                continue
            if run is None or a > run["b"]:
                run = {"a": a, "b": b, "notes": []}
                out.append(run)
            run["b"] = b
            for n in (pr.DEVICE.get(dev, ""), f"🎮 {game}" if game else ""):
                if n and n not in run["notes"]:
                    run["notes"].append(n)
    return sorted((r["a"], r["b"], r["b"] >= now, ", ".join(r["notes"][:5])) for r in out)


def discord_gaps(db, ids, frm, to):
    return union([(a, b) for u in ids for a, b, st, *_ in pr.segments(db, u, frm, to) if st == pr.UNKNOWN])


def _ts(v, now):
    """Число секунд в разумных пределах или None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v) if 1.5e9 < v < now + 300 else None


def have(db, uid):
    """С какого места программе слать дальше: начало последней ЗАКРЫТОЙ сессии и последнего простоя."""
    s = db.one("SELECT MAX(start) m FROM tg_sessions WHERE user_id=? AND end IS NOT NULL", uid)
    g = db.one("SELECT MAX(start) m FROM tg_gaps WHERE user_id=?", uid)
    return {"sessions": s["m"] or 0, "gaps": g["m"] or 0}


def push(db, uid, body, now=None):
    """Приём от программы: {beat, tz, sessions: [[start, end|null, note]], gaps: [[start, end]]}.
    → (ошибка | None, началась ли только что новая сессия)."""
    now = now or time.time()
    rows, gaps = body.get("sessions") or [], body.get("gaps") or []
    if not isinstance(rows, list) or not isinstance(gaps, list) or len(rows) + len(gaps) > MAX_ROWS:
        return f"sessions и gaps — списки, вместе не больше {MAX_ROWS}", False
    clean, gclean = [], []
    for r in rows:
        if not isinstance(r, list) or len(r) < 2:
            return "Строка сессии — [начало, конец, заметка]", False
        a, b = _ts(r[0], now), None if r[1] is None else _ts(r[1], now)
        if a is None or (r[1] is not None and (b is None or b < a)):
            return "Неверное время в сессии", False
        clean.append((a, b, str(r[2] or "")[:100] if len(r) > 2 else ""))
    for r in gaps:
        a, b = (_ts(r[0], now), _ts(r[1], now)) if isinstance(r, list) and len(r) == 2 else (None, None)
        if a is None or b is None or b < a:
            return "Неверное время в простое", False
        gclean.append((a, b))
    fresh = False
    for a, b, note in clean:
        if b is None and now - a < LOST_SEC and not db.one(
                "SELECT 1 x FROM tg_sessions WHERE user_id=? AND start=?", uid, a):
            fresh = True
        db.q("INSERT INTO tg_sessions(user_id, start, end, note) VALUES(?,?,?,?) ON CONFLICT(user_id, start) DO "
             "UPDATE SET end=COALESCE(excluded.end, end), note=excluded.note", uid, a, b, note)
    for a, b in gclean:
        db.q("INSERT OR REPLACE INTO tg_gaps(user_id, start, end) VALUES(?,?,?)", uid, a, b)
    beat = _ts(body.get("beat"), now)
    if beat:
        db.q("INSERT INTO tg_state(user_id, beat) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET "
             "beat=MAX(beat, excluded.beat)", uid, beat)
    tz = body.get("tz")
    if isinstance(tz, int) and not isinstance(tz, bool) and abs(tz) <= 14 * 60:
        db.q("INSERT INTO tg_state(user_id, tz) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET tz=excluded.tz", uid, tz)
    old = now - KEEP_DAYS * 86400
    db.q("DELETE FROM tg_sessions WHERE user_id=? AND start<?", uid, old)
    db.q("DELETE FROM tg_gaps WHERE user_id=? AND end<?", uid, old)
    return None, fresh


def just_left(db, uid, before, now=None):
    """Заходы, которые закрылись только что (после начала before): [(начало, конец)]. Старое, досланное пачкой, — нет."""
    now = now or time.time()
    return [(r["start"], r["end"]) for r in db.all(
        "SELECT start, end FROM tg_sessions WHERE user_id=? AND start>? AND end>? ORDER BY start",
        uid, before, now - LOST_SEC)]


def day_start(now=None, back=0, z=pr.MSK):
    """Полночь сегодня минус back дней."""
    d = dt.datetime.fromtimestamp(now or time.time(), z).replace(hour=0, minute=0, second=0, microsecond=0)
    return (d - dt.timedelta(days=back)).timestamp()


def day_of(ts, z=pr.MSK):
    return f"{dt.datetime.fromtimestamp(ts, z):%Y-%m-%d}"


def split_days(a, b, z):
    while a < b:
        nxt = day_start(a, -1, z)
        yield a, min(b, nxt)
        a = nxt


def split_hours(a, b, z):
    while a < b:
        t = dt.datetime.fromtimestamp(a, z)
        nxt = (t.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)).timestamp()
        yield t.hour, min(b, nxt) - a
        a = nxt


def sessions(db, uid, frm, to, now=None):
    """[(начало, конец, идёт ли сейчас, заметка)] внутри [frm, to). Открытая без свежих меток обрывается по метке."""
    now = now or to
    beat = state(db, uid)["beat"] or 0
    out = []
    for r in db.all("SELECT * FROM tg_sessions WHERE user_id=? AND start<? AND (end IS NULL OR end>=?) ORDER BY start",
                    uid, to, frm):
        a, b, note = r["start"], r["end"], r["note"] or ""
        live = b is None and now - beat <= LOST_SEC
        if b is None:
            b = now if live else max(a, min(now, beat + BEAT_PAD))
            if not live:
                note = note or "связь с программой пропала"
        if b < frm:
            continue
        out.append((max(a, frm), min(b, to), live and b <= to, note))
    return out


def gaps(db, uid, frm, to, now=None):
    now = now or to
    rows = [(r["start"], r["end"]) for r in db.all(
        "SELECT * FROM tg_gaps WHERE user_id=? AND start<? AND end>? ORDER BY start", uid, to, frm)]
    beat = state(db, uid)["beat"] or 0
    if beat and now - beat > LOST_SEC:
        rows.append((beat, now))
    return [(max(a, frm), min(b, to)) for a, b in rows if min(b, to) > max(a, frm)]


def groups(ss, pause=PAUSE):
    """Заходы с короткими паузами — один период: [{start, end, sec (реально в сети), live, items}]."""
    out = []
    for x in ss:
        if not out or x[0] - out[-1]["end"] > pause:
            out.append({"start": x[0], "end": x[1], "sec": 0, "live": False, "items": []})
        g = out[-1]
        g["end"] = max(g["end"], x[1])
        g["sec"] = sum(b - a for a, b in union([i[:2] for i in g["items"]] + [x[:2]]))
        g["live"] = g["live"] or x[2]
        g["items"].append(x)
    return out


def report(db, uid, days, now=None):
    now = now or time.time()
    z = zone(db, uid)
    frm = day_start(now, days - 1, z)
    ss, gg = sessions(db, uid, frm, now), gaps(db, uid, frm, now)
    first = db.one("SELECT MIN(start) m FROM tg_sessions WHERE user_id=?", uid)["m"]
    by = {}
    for i in range(days):
        by[day_of(day_start(now, days - 1 - i, z), z)] = {"sec": 0, "n": 0, "bars": [], "gaps": [], "dsec": 0, "dn": 0,
                                                                 "dbars": [], "dgaps": [], "all": 0}
    hours = [0] * 24
    for a, b, *_ in ss:
        by[day_of(a, z)]["n"] += 1
        for x, y in split_days(a, b, z):
            d = by[day_of(x, z)]
            d["sec"] += y - x
            d["bars"].append((x, y))
    for a, b in gg:
        for x, y in split_days(a, b, z):
            by[day_of(x, z)]["gaps"].append((x, y))
    ids = discord_ids(db, uid)
    ds = discord_sessions(db, ids, frm, now, now)
    for a, b, *_ in ds:
        by[day_of(a, z)]["dn"] += 1
    du = union([x[:2] for x in ds])
    for a, b in du:
        for x, y in split_days(a, b, z):
            by[day_of(x, z)]["dsec"] += y - x
            by[day_of(x, z)]["dbars"].append((x, y))
    for a, b in discord_gaps(db, ids, frm, now):
        for x, y in split_days(a, b, z):
            by[day_of(x, z)]["dgaps"].append((x, y))
    both = union([x[:2] for x in ss] + du)  # сидел сразу в двух — считаем один раз
    for a, b in both:
        for x, y in split_days(a, b, z):
            by[day_of(x, z)]["all"] += y - x
        for h, sec in split_hours(a, b, z):
            hours[h] += sec
    for u in ids:
        t = db.one("SELECT MIN(ts) m FROM presence_log WHERE user_id=?", u)["m"]
        first = min(x for x in (first, t) if x) if first or t else None
    if first:  # дни до начала журнала — не «ноль», их просто нет
        by = {k: v for k, v in by.items() if k >= day_of(first, z)}
    total = sum(b - a for a, b, *_ in ss)
    beat = state(db, uid)["beat"] or 0
    return {"sessions": ss, "days": by, "hours": hours, "total": total, "count": len(ss), "ids": ids, "dsessions": ds,
            "all": sum(b - a for a, b in both), "avg": sum(b - a for a, b in both) / max(1, len(by)),
            "longest": max((b - a for a, b, *_ in ss), default=0), "gap": sum(b - a for a, b in gg), "zone": z,
            "first": first, "beat": beat, "alive": bool(beat) and now - beat <= LOST_SEC,
            "live": ss[-1] if ss and ss[-1][2] else None}


def dur(sec):
    sec = int(max(0, sec or 0))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    return f"{sec // 3600} ч {sec % 3600 // 60} мин"


def exact(sec):
    """Длина одного захода: до 10 минут — с секундами."""
    sec = int(max(0, sec))
    return f"{sec // 60} мин {sec % 60:02d} с" if 60 <= sec < 600 else dur(sec) if sec else "меньше секунды"


def hms(sec):
    """Всегда с секундами: «1 ч 02 мин 35 с»."""
    sec = int(max(0, sec or 0))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h} ч {m:02d} мин {s:02d} с" if h else f"{m} мин {s:02d} с" if m else f"{s} с"


def times(n):
    n10, n100 = n % 10, n % 100
    return f"{n} " + ("заход" if n10 == 1 and n100 != 11 else
                      "захода" if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else "заходов")


def hm(ts, z=pr.MSK, sec=False):
    return dt.datetime.fromtimestamp(ts, z).strftime("%H:%M:%S" if sec else "%H:%M")


def day_name(key, now, z=pr.MSK):
    d = dt.date.fromisoformat(key)
    today = dt.datetime.fromtimestamp(now, z).date()
    short = f"{d:%d.%m}, {'пн вт ср чт пт сб вс'.split()[d.weekday()]}"
    return {0: f"Сегодня ({short})", 1: f"Вчера ({short})"}.get((today - d).days, short)


def moment(ts, now, z=pr.MSK):
    """«сегодня в 03:23 (6 ч назад)»."""
    days = (dt.datetime.fromtimestamp(now, z).date() - dt.datetime.fromtimestamp(ts, z).date()).days
    day = {0: "сегодня", 1: "вчера"}.get(days) or f"{dt.datetime.fromtimestamp(ts, z):%d.%m}"
    ago = now - ts
    rel = "только что" if ago < 60 else f"{int(ago // 60)} мин назад" if ago < 3600 else \
        f"{int(ago // 3600)} ч назад" if ago < 86400 else f"{int(ago // 86400)} дн. назад"
    return f"{day} в {hm(ts, z)} ({rel})"


def now_line(db, uid, rep, now=None):
    """Что сейчас: (значок и текст, подробность)."""
    now, z = now or time.time(), rep["zone"]
    last = db.one("SELECT start, end FROM tg_sessions WHERE user_id=? AND end IS NOT NULL ORDER BY start DESC LIMIT 1", uid)
    was = f"Последний раз был {moment(last['end'], now, z)}, провёл {exact(last['end'] - last['start'])}" if last else ""
    if not rep["beat"]:
        return "❔ Данных ещё нет", "Программа на ПК ни разу не присылала журнал."
    if not rep["alive"]:
        return "❔ Не знаю: программа на ПК не на связи", (
            f"Последние данные — {moment(rep['beat'], now, z)}. " + (was + "." if was else ""))
    if rep["live"]:
        r = db.one("SELECT MAX(start) m FROM tg_sessions WHERE user_id=? AND end IS NULL", uid)
        return "🟢 Сейчас в сети", f"Зашёл в {hm(r['m'], z)}, уже {exact(now - r['m'])}."
    return "⚫ Сейчас не в сети", was + "." if was else "Ещё не заходил."


def discord_now(db, rep, now=None):
    """То же для Discord."""
    now, z = now or time.time(), rep["zone"]
    ds, last = rep["dsessions"], [pr.last(db, u) for u in rep["ids"]]
    live = [x for x in ds if x[2]]
    if live:
        st = {r["status"] for r in last if r}
        word = "🟢 Сейчас в сети" if "online" in st else "⛔ В сети, «не беспокоить»" if "dnd" in st else "🌙 В сети, но отошёл"
        a = min(x[0] for x in live)
        return word, f"Зашёл {moment(a, now, z)}" + (f": {live[-1][3]}." if live[-1][3] else ".")
    if not any(last):
        return "❔ Данных ещё нет", "Журнал Discord начнётся, когда статус сменится."
    if all(not r or r["status"] == pr.UNKNOWN for r in last):
        return "❔ Не знаю", "Бот был выключен — жду смены статуса."
    if not ds:
        return "⚫ Сейчас не в сети", "За выбранный период не заходил."
    b = max(x[1] for x in ds)
    return "⚫ Сейчас не в сети", f"Последний раз был {moment(b, now, z)}."


def group_line(g, z=pr.MSK):
    """«01:02 – 01:30» и «в сети 24 мин · 14 заходов»."""
    a, b = hm(g["start"], z), "сейчас" if g["live"] else hm(g["end"], z)
    span = a if a == b else f"{a} – {b}"
    n = len(g["items"])
    return span, f"в сети {exact(g['sec'])}" + (f" · {times(n)}" if n > 1 else "")


def render(db, uid, days, url="", now=None):
    """Отчёт для Discord (≤1900 знаков)."""
    now = now or time.time()
    rep = report(db, uid, days, now)
    z = rep["zone"]
    cur, sub = now_line(db, uid, rep, now)
    lines = [f"**✈️ Telegram — {cur}**", sub]
    if rep["ids"]:
        lines += ["**🎧 Discord — {}**".format(*discord_now(db, rep, now)), discord_now(db, rep, now)[1]]
    lines += ["",
             f"**{'Сегодня' if days == 1 else f'За {days} дн.'}:** в сети {dur(rep['all'])}"
             + (f" (Telegram {dur(rep['total'])}, Discord {dur(sum(d['dsec'] for d in rep['days'].values()))})"
                if rep["ids"] else f", {times(rep['count'])}")
             + (f", в среднем {dur(rep['avg'])} в день" if days > 1 else "")]
    if days > 1 and rep["days"]:
        items = list(rep["days"].items())[-14:]
        top = max(d["all"] for _, d in items)
        lines.append("```")
        for k, d in items[::-1]:
            lines.append(f"{dt.date.fromisoformat(k):%d.%m} {pr.bar(d['all'], top)} {dur(d['all'])}"
                         + (f" · TG {dur(d['sec'])} · DS {dur(d['dsec'])}" if rep["ids"] else f", {times(d['n'])}"))
        lines.append("```")
    tail = []
    if rep["gap"] >= 60:
        tail.append(f"-# ❔ {dur(rep['gap'])} программа на ПК не работала — за это время данных нет.")
    tail.append(f"-# Время — {zone_name(z)}" + (", как на твоём ПК." if state(db, uid)["tz"] is not None else " (Москва)."))
    if url:
        tail.append(f"[Открыть весь журнал на сайте]({url}/admin/tg)")
    last = sorted([("✈️", g) for g in groups(rep["sessions"])] + [("🎧", g) for g in groups(rep["dsessions"])],
                  key=lambda x: x[1]["end"])[-9:][::-1]
    if last:
        lines += ["", "**Когда был в последнее время**"]
        day = None
        for icon, g in last:
            k = day_of(g["start"], z)
            if k != day:
                day = k
                lines.append(f"__{day_name(k, now, z)}__")
            a, b = group_line(g, z)
            lines.append(f"{icon} `{a}` {b}")
    end = "\n".join(tail)
    return "\n".join(lines)[:1890 - len(end)] + "\n" + end
