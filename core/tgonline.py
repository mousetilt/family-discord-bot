# -*- coding: utf-8 -*-
"""Журнал онлайна второго аккаунта Telegram — ЛИЧНОЕ владельца бота.

Пишет программа на ПК владельца (tg-online/tg_online.py): только она входит в Telegram, сюда приходят лишь отрезки
«зашёл — вышел» (`POST /api/v1/tg`, ключ — core/webapi.py). Доступа к Telegram, номера и имени аккаунта у бота нет.
Ключ записи — (владелец, начало), поэтому повторная отправка ничего не двоит. Показ — сайт `/admin/tg`
(core/webtg.py) и `/бот телеграм`. Пока программа не работала — tg_gaps («нет данных»), в онлайн не считаем."""
import datetime as dt
import math
import time

from core import presence as pr

KEEP_DAYS = 365
LOST_SEC = 300        # метки программы нет дольше — данных «сейчас» нет
BEAT_PAD = 90         # открытая сессия не длиннее последней метки + запас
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
    db.c.executescript(SCHEMA)


def state(db, uid):
    r = db.one("SELECT * FROM tg_state WHERE user_id=?", uid)
    return dict(r) if r else {"user_id": uid, "beat": 0, "notify": 0}


def set_notify(db, uid, on):
    db.q("INSERT INTO tg_state(user_id, notify) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET notify=excluded.notify",
         uid, 1 if on else 0)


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
    """Приём от программы: {beat, sessions: [[start, end|null, note]], gaps: [[start, end]]}.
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
    old = now - KEEP_DAYS * 86400
    db.q("DELETE FROM tg_sessions WHERE user_id=? AND start<?", uid, old)
    db.q("DELETE FROM tg_gaps WHERE user_id=? AND end<?", uid, old)
    return None, fresh


def day_start(now=None, back=0):
    """Полночь МСК сегодня минус back дней."""
    d = dt.datetime.fromtimestamp(now or time.time(), pr.MSK).replace(hour=0, minute=0, second=0, microsecond=0)
    return (d - dt.timedelta(days=back)).timestamp()


def sessions(db, uid, frm, to):
    """[(начало, конец, идёт ли сейчас, заметка)] внутри [frm, to). Открытая без свежих меток обрывается по метке."""
    beat = state(db, uid)["beat"] or 0
    out = []
    for r in db.all("SELECT * FROM tg_sessions WHERE user_id=? AND start<? AND (end IS NULL OR end>=?) ORDER BY start",
                    uid, to, frm):
        a, b, note = r["start"], r["end"], r["note"] or ""
        live = b is None and to - beat <= LOST_SEC
        if b is None:
            b = to if live else max(a, min(to, beat + BEAT_PAD))
            if not live:
                note = note or "связь с программой пропала"
        a, b = max(a, frm), min(b, to)
        if b >= a:
            out.append((a, b, live, note))
    return out


def gaps(db, uid, frm, to):
    out = [(max(r["start"], frm), min(r["end"], to)) for r in db.all(
        "SELECT * FROM tg_gaps WHERE user_id=? AND start<? AND end>? ORDER BY start", uid, to, frm)]
    beat = state(db, uid)["beat"] or 0
    if beat and to - beat > LOST_SEC:
        out.append((max(beat, frm), to))
    return [(a, b) for a, b in out if b > a]


def report(db, uid, days, now=None):
    now = now or time.time()
    frm = day_start(now, days - 1)
    ss, gg = sessions(db, uid, frm, now), gaps(db, uid, frm, now)
    first = db.one("SELECT MIN(start) m FROM tg_sessions WHERE user_id=?", uid)["m"]
    by = {}
    for i in range(days):
        by[pr.day_of(day_start(now, days - 1 - i) + 3600)] = {"sec": 0, "n": 0, "bars": [], "gaps": []}
    hours = [0] * 24
    for a, b, live, _note in ss:
        by[pr.day_of(a)]["n"] += 1
        for x, y in pr._split_days(a, b):
            d = by[pr.day_of(x)]
            d["sec"] += y - x
            d["bars"].append((x, y))
        for h, sec in pr._split_hours(a, b):
            hours[h] += sec
    for a, b in gg:
        for x, y in pr._split_days(a, b):
            by[pr.day_of(x)]["gaps"].append((x, y))
    total = sum(b - a for a, b, *_ in ss)
    seen = max(1, len([k for k in by if first and k >= pr.day_of(first)]))  # дни, когда журнал уже вёлся
    beat = state(db, uid)["beat"] or 0
    return {"sessions": ss, "days": by, "hours": hours, "total": total, "count": len(ss), "avg": total / seen,
            "longest": max((b - a for a, b, *_ in ss), default=0), "gap": sum(b - a for a, b in gg),
            "first": first, "beat": beat, "alive": bool(beat) and now - beat <= LOST_SEC,
            "live": ss[-1] if ss and ss[-1][2] else None}


def dur(sec):
    sec = int(max(0, sec or 0))
    if sec < 60:
        return f"{sec} с"
    if sec < 600:
        return f"{sec // 60} мин {sec % 60:02d} с"
    return pr.dur(sec)


def now_line(db, uid, rep, now=None):
    """Что сейчас: (значок и текст, подробность)."""
    now = now or time.time()
    if not rep["beat"]:
        return "❔ Данных ещё нет", "программа на ПК ни разу не присылала журнал"
    if not rep["alive"]:
        return "❔ Неизвестно", f"программа на ПК молчит, последняя связь {pr.when(int(rep['beat']), int(now))}"
    if rep["live"]:
        r = db.one("SELECT MAX(start) m FROM tg_sessions WHERE user_id=? AND end IS NULL", uid)
        return "🟢 В сети", f"уже {dur(now - r['m'])}"
    r = db.one("SELECT MAX(end) m FROM tg_sessions WHERE user_id=?", uid)
    return "⚫ Не в сети", f"был {pr.when(int(r['m']), int(now))}" if r["m"] else "ещё не заходил"


def hm(ts):
    return f"{dt.datetime.fromtimestamp(ts, pr.MSK):%H:%M}"


def render(db, uid, days, url="", now=None):
    """Отчёт для Discord (≤1900 знаков)."""
    now = now or time.time()
    rep = report(db, uid, days, now)
    cur, sub = now_line(db, uid, rep, now)
    lines = [f"**✈️ Telegram** — {cur} · {sub}", "",
             f"**{'Сегодня' if days == 1 else f'За {days} дн.'}:** в сети {dur(rep['total'])} · заходов {rep['count']} · "
             f"дольше всего {dur(rep['longest'])}"]
    if days > 1:
        lines.append(f"В среднем {dur(rep['avg'])} в день · чаще всего {pr.peak_hours(rep['hours'])} МСК")
        items = list(rep["days"].items())[-14:]
        top = max(d["sec"] for _, d in items)
        lines.append("```")
        for k, d in items:
            lines.append(f"{dt.date.fromisoformat(k):%d.%m} {pr.bar(d['sec'], top)} {dur(d['sec'])} · {d['n']}")
        lines.append("```")
    last = rep["sessions"][-10:][::-1]
    if last:
        lines += ["", "**Последние заходы (МСК)**"]
        lines += [f"{dt.datetime.fromtimestamp(a, pr.MSK):%d.%m} · {hm(a)} → {'сейчас' if live else hm(b)} · {dur(b - a)}"
                  for a, b, live, _ in last]
    if rep["gap"] >= 60:
        lines.append(f"-# ❔ {pr.dur(rep['gap'])} программа на ПК не работала — за это время данных нет.")
    if url:
        lines.append(f"[Открыть весь журнал на сайте]({url}/admin/tg)")
    return "\n".join(lines)[:1900]
