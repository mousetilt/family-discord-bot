# -*- coding: utf-8 -*-
"""Подробная статистика для сайта: сессии войса (кто, в каком канале, с какого по какое время) и сообщения по дням и
каналам. Пишет её cogs/activity.py, читает сайт (вкладки «Статистика» и «Человек»). Хранится STATS_DAYS дней.
Отсюда же «с кем был в войсе»: пересечение сессий в одном канале."""
import bisect
import datetime as dt
import functools
import time

STATS_DAYS = 400
MSK = dt.timezone(dt.timedelta(hours=3))
EPOCH = dt.date(1970, 1, 1).toordinal()

SCHEMA = """
CREATE TABLE IF NOT EXISTS voice_sess(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER,
    start INTEGER NOT NULL, end INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_voice_sess_g ON voice_sess(guild_id, start);
CREATE INDEX IF NOT EXISTS ix_voice_sess_c ON voice_sess(guild_id, channel_id, start);
CREATE TABLE IF NOT EXISTS msg_day(
    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, day TEXT NOT NULL, channel_id INTEGER NOT NULL DEFAULT 0,
    n INTEGER DEFAULT 0, PRIMARY KEY(guild_id, user_id, day, channel_id));
"""


def ensure(db):
    db.c.executescript(SCHEMA)


@functools.lru_cache(maxsize=1024)
def _day(n):
    return dt.date.fromordinal(EPOCH + n).isoformat()


def day_of(ts):
    return _day(int((ts + 3 * 3600) // 86400))  # МСК; вызывается на каждую сессию — strftime здесь слишком дорог


def add_voice(db, gid, uid, channel_id, start, end):
    start, end = int(start), int(end)
    if end - start < 5:  # мгновенные перескоки — шум
        return
    db.q("INSERT INTO voice_sess(guild_id, user_id, channel_id, start, end) VALUES(?,?,?,?,?)",
         gid, uid, channel_id, start, end)


def add_msg(db, gid, uid, channel_id, ts=None):
    db.q("INSERT INTO msg_day(guild_id, user_id, day, channel_id, n) VALUES(?,?,?,?,1) "
         "ON CONFLICT(guild_id, user_id, day, channel_id) DO UPDATE SET n=n+1",
         gid, uid, day_of(ts or time.time()), channel_id or 0)


def prune(db, days=STATS_DAYS):
    cut = int(time.time()) - days * 86400
    db.q("DELETE FROM voice_sess WHERE end<?", cut)
    db.q("DELETE FROM msg_day WHERE day<?", day_of(cut))


# ---------- период ----------
def period(kind, frm=None, to=None, now=None):
    """'day'|'week'|'month'|'all'|'custom' (+ даты ГГГГ-ММ-ДД, МСК) → (начало, конец) в unix, подпись."""
    now = int(now or time.time())
    today = dt.datetime.fromtimestamp(now, MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    if kind == "day":
        return int(today.timestamp()), now, "сегодня"
    if kind == "month":  # целые сутки по Москве: сообщения хранятся по дням, иначе пограничный день попадал бы в оба отрезка
        return int(today.timestamp()) - 29 * 86400, now, "30 дней"
    if kind == "all":
        return 0, now, "всё время"
    if kind == "custom":
        try:
            a = dt.datetime.strptime(str(frm), "%Y-%m-%d").replace(tzinfo=MSK)
            b = dt.datetime.strptime(str(to), "%Y-%m-%d").replace(tzinfo=MSK) + dt.timedelta(days=1)
            if b > a:
                return int(a.timestamp()), min(int(b.timestamp()), now), f"{a:%d.%m.%Y} — {(b - dt.timedelta(days=1)):%d.%m.%Y}"
        except (TypeError, ValueError):
            pass
    return int(today.timestamp()) - 6 * 86400, now, "7 дней"


def before(db, gid, frm, to, uids, extra=()):
    """▲/▼ к прошлому отрезку такой же длины → {что: (сейчас, тогда)}; None вместо «тогда» — сравнивать не с чем.
    Войс — с теми же часами (сегодня к 10 утра — со вчера к 10 утра). Сообщения и число активных — только за полные дни:
    по часам их не разложить, утро против целого вчерашнего дня всегда выглядело бы провалом."""
    shift = -(-(to - frm) // 86400) * 86400
    full = (int(to) + 10800) // 86400 * 86400 - 10800  # начало последнего, ещё не полного дня

    def add(a, b, live=()):
        got = [d for u, d in totals(db, gid, a, b, extra=live).items() if u in uids]
        return (sum(d["voice"] for d in got), sum(d["msgs"] for d in got), sum(1 for d in got if d["voice"] or d["msgs"]))
    out = {"voice": (add(frm, to, extra)[0], add(frm - shift, to - shift)[0]), "msgs": (0, None), "active": (0, None)}
    if full > frm:
        a, b = add(frm, full, extra), add(frm - shift, full - shift)
        out.update(msgs=(a[1], b[1]), active=(a[2], b[2]))
    return out


def _clip(a, b, frm, to):
    return max(0, min(b, to) - max(a, frm))


def live_sessions(bot, guild, frm, to):
    """Идущие прямо сейчас сессии войса (ещё не записаны) — чтобы сегодняшние цифры не отставали."""
    out = []
    now = time.time()
    for (gid, uid), start in list(getattr(bot, "voice_sessions", {}).items()):
        if gid != guild.id:
            continue
        m = guild.get_member(uid)
        ch = m.voice.channel.id if m and m.voice and m.voice.channel else None
        try:
            st = int(start.timestamp())
        except AttributeError:
            continue
        out.append({"user_id": uid, "channel_id": ch, "start": st, "end": int(now)})
    return out


def sessions(db, gid, frm, to, uid=None, extra=()):
    sql = "SELECT user_id, channel_id, start, end FROM voice_sess WHERE guild_id=? AND end>? AND start<?"
    args = [gid, frm, to]
    if uid:
        sql += " AND user_id=?"
        args.append(uid)
    rows = [dict(r) for r in db.all(sql, *args)]
    rows += [x for x in extra if (not uid or x["user_id"] == uid) and x["end"] > frm and x["start"] < to]
    return rows


def totals(db, gid, frm, to, extra=(), uid=None):
    """{uid: {"voice": сек, "msgs": n, "days": активных дней, "last": последний unix}}. uid — только этот человек."""
    out = {}
    who = uid or 0  # 0 — все
    # складывает сама база (человек × день): год сессий большой семьи в Python — это уже заметная пауза бота
    rows = [tuple(r) for r in db.all(
        "SELECT user_id, SUM(MIN(end, ?) - MAX(start, ?)), CAST((MAX(start, ?) + 10800) / 86400 AS INTEGER) d, "
        "MAX(MIN(end, ?)) FROM voice_sess WHERE guild_id=? AND end>? AND start<? AND end>start AND (?=0 OR user_id=?) "
        "GROUP BY user_id, d", to, frm, frm, to, gid, frm, to, who, who)]
    rows += [(s["user_id"], sec, int((max(s["start"], frm) + 10800) // 86400), min(s["end"], to)) for s in extra
             if (not uid or s["user_id"] == uid) and (sec := _clip(s["start"], s["end"], frm, to)) > 0]
    for u, sec, n, last in rows:
        d = out.setdefault(u, {"voice": 0, "msgs": 0, "days": set(), "last": 0})
        d["voice"] += sec
        d["days"].add(_day(n))
        d["last"] = max(d["last"], last)
    for r in db.all("SELECT user_id, day, SUM(n) n FROM msg_day WHERE guild_id=? AND day>=? AND day<=? AND "
                    "(?=0 OR user_id=?) GROUP BY user_id, day", gid, day_of(frm), day_of(max(frm, to - 1)), who, who):
        d = out.setdefault(r["user_id"], {"voice": 0, "msgs": 0, "days": set(), "last": 0})
        d["msgs"] += r["n"]
        d["days"].add(r["day"])
    for d in out.values():
        d["days"] = len(d["days"])
    return out


def _timeline(spans):
    """[(начало, конец)] → функция «сколько секунд человек пробыл в канале к моменту t» (сессии внахлёст считаются
    каждая). Точки по порядку + накопленная сумма: ответ — двоичным поиском, без перебора сессий."""
    marks = {}
    for a, b in spans:
        marks[a] = marks.get(a, 0) + 1
        marks[b] = marks.get(b, 0) - 1
    ts = sorted(marks)
    acc, live, total = [], [], 0
    n = 0
    for i, t in enumerate(ts):
        total += n * (t - ts[i - 1]) if i else 0
        n += marks[t]
        acc.append(total)
        live.append(n)

    def at(t):
        i = bisect.bisect_right(ts, t) - 1
        return acc[i] + live[i] * (t - ts[i]) if i >= 0 else 0
    return at


def together(db, gid, uid, frm, to, extra=()):
    """С кем человек был в одном войсе: [(uid, сек)] по убыванию. Чужую сессию сверяем не с каждой своей, а с готовой
    временной шкалой канала — год истории большой семьи считается за доли секунды."""
    mine = {}
    for a in sessions(db, gid, frm, to, uid=uid, extra=extra):
        lo, hi = max(a["start"], frm), min(a["end"], to)
        if a["channel_id"] is not None and hi > lo:
            mine.setdefault(a["channel_id"], []).append((lo, hi))
    acc = {}
    for ch, spans in mine.items():
        at = _timeline(spans)
        lo, hi = min(a for a, _ in spans), max(b for _, b in spans)
        rows = db.all("SELECT user_id, start, end FROM voice_sess WHERE guild_id=? AND channel_id=? AND end>? AND "
                      "start<?", gid, ch, lo, hi)
        rows += [(x["user_id"], x["start"], x["end"]) for x in extra if x["channel_id"] == ch]
        for who, a, b in rows:
            if who != uid and b > a:
                sec = at(b) - at(a)
                if sec > 0:
                    acc[who] = acc.get(who, 0) + sec
    return sorted(acc.items(), key=lambda x: -x[1])


def by_channel(db, gid, uid, frm, to, extra=()):
    """Где человек сидел/писал: {channel_id: {"voice": сек, "msgs": n}}."""
    out = {}
    for s in sessions(db, gid, frm, to, uid=uid, extra=extra):
        sec = _clip(s["start"], s["end"], frm, to)
        if sec > 0:
            out.setdefault(s["channel_id"], {"voice": 0, "msgs": 0})["voice"] += sec
    for r in db.all("SELECT channel_id, SUM(n) n FROM msg_day WHERE guild_id=? AND user_id=? AND day>=? AND day<=? "
                    "GROUP BY channel_id", gid, uid, day_of(frm), day_of(max(frm, to - 1))):
        out.setdefault(r["channel_id"], {"voice": 0, "msgs": 0})["msgs"] += r["n"]
    return out


def daily(db, gid, uid, frm, to, extra=(), max_days=60):
    """По дням (последние max_days дней периода): [(день, сек войса, сообщений)]."""
    frm = max(frm, to - max_days * 86400)
    days = {}
    d = dt.datetime.fromtimestamp(frm, MSK).date()
    end = dt.datetime.fromtimestamp(max(frm, to - 1), MSK).date()
    while d <= end:
        days[d.isoformat()] = [0, 0]
        d += dt.timedelta(days=1)
    for s in sessions(db, gid, frm, to, uid=uid, extra=extra):
        a, b = max(s["start"], frm), min(s["end"], to)
        while a < b:  # сессию через полночь делим по дням
            nxt = int((dt.datetime.fromtimestamp(a, MSK).replace(hour=0, minute=0, second=0, microsecond=0)
                       + dt.timedelta(days=1)).timestamp())
            k = day_of(a)
            if k in days:
                days[k][0] += min(b, nxt) - a
            a = min(b, nxt)
    for r in db.all("SELECT day, SUM(n) n FROM msg_day WHERE guild_id=? AND user_id=? AND day>=? AND day<=? "
                    "GROUP BY day", gid, uid, day_of(frm), day_of(max(frm, to - 1))):
        if r["day"] in days:
            days[r["day"]][1] += r["n"]
    return [(k, v[0], v[1]) for k, v in days.items()]


def hours(sec):
    sec = int(sec or 0)
    if sec < 3600:
        return f"{sec // 60} мин"
    return f"{sec // 3600} ч {sec % 3600 // 60:02d} мин"


def heatmap(db, gid, frm, to, extra=()):
    """Когда семья в войсе: [день недели 0=пн][час 0..23] → человеко-секунды (МСК)."""
    grid = [[0] * 24 for _ in range(7)]
    for s in sessions(db, gid, frm, to, extra=extra):
        a, b = max(s["start"], frm), min(s["end"], to)
        while a < b:
            d = dt.datetime.fromtimestamp(a, MSK)
            nxt = int((d.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)).timestamp())
            grid[d.weekday()][d.hour] += min(b, nxt) - a
            a = min(b, nxt)
    return grid


def family_daily(db, gid, frm, to, extra=()):
    """Вся семья по дням: [(день, человеко-секунды войса, сообщений, людей)]."""
    days = {}
    d = dt.datetime.fromtimestamp(frm, MSK).date()
    end = dt.datetime.fromtimestamp(max(frm, to - 1), MSK).date()
    while d <= end:
        days[d.isoformat()] = [0, 0, set()]
        d += dt.timedelta(days=1)
    for s in sessions(db, gid, frm, to, extra=extra):
        a, b = max(s["start"], frm), min(s["end"], to)
        while a < b:
            nxt = int((dt.datetime.fromtimestamp(a, MSK).replace(hour=0, minute=0, second=0, microsecond=0)
                       + dt.timedelta(days=1)).timestamp())
            k = day_of(a)
            if k in days:
                days[k][0] += min(b, nxt) - a
                days[k][2].add(s["user_id"])
            a = min(b, nxt)
    for r in db.all("SELECT day, user_id, SUM(n) n FROM msg_day WHERE guild_id=? AND day>=? AND day<=? "
                    "GROUP BY day, user_id", gid, day_of(frm), day_of(max(frm, to - 1))):
        if r["day"] in days:
            days[r["day"]][1] += r["n"]
            days[r["day"]][2].add(r["user_id"])
    return [(k, v[0], v[1], len(v[2])) for k, v in days.items()]
