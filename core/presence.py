# -*- coding: utf-8 -*-
"""Слежка за онлайном выбранных людей — ЛИЧНЫЙ инструмент владельца бота (cogs/onlinewatch.py).

Кто за кем следит — watch_targets (watcher_id → user_id), видит только сам следящий. Пишем только смену статуса
Discord у тех, за кем кто-то следит (presence_log: статус, устройство, игра), без текста сообщений. Пока бот
лежал — запись «unknown»: это время в онлайн не считаем. Хранится KEEP_DAYS дней. Без Discord и сети — тесты берут
прямо отсюда (tests/test_presence.py)."""
import datetime as dt
import time

KEEP_DAYS = 90
MSK = dt.timezone(dt.timedelta(hours=3))
ON = ("online", "idle", "dnd")
UNKNOWN = "unknown"
STATUS = {"online": "🟢 в сети", "idle": "🌙 отошёл", "dnd": "⛔ не беспокоить", "offline": "⚫ не в сети",
          UNKNOWN: "❔ неизвестно (бот был без связи или вас ничто не объединяет)"}
DEVICE = {"desktop": "ПК", "mobile": "телефон", "web": "браузер"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_targets(
    watcher_id INTEGER NOT NULL, user_id INTEGER NOT NULL, added_ts INTEGER NOT NULL, notify INTEGER DEFAULT 0,
    PRIMARY KEY(watcher_id, user_id));
CREATE TABLE IF NOT EXISTS presence_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, ts INTEGER NOT NULL, status TEXT NOT NULL,
    device TEXT DEFAULT '', game TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_presence_u ON presence_log(user_id, ts);
"""
TABLES = ("watch_targets", "presence_log")  # личное владельца — в копии базы семьям не уходит (daily.strip_foreign)


# о чём писать в ЛС следящему (watch_targets.events, через запятую)
KINDS = {"online": ("🟢", "Зашёл в сеть"), "offline": ("⚫", "Вышел из сети (сколько пробыл)"),
         "voice": ("🎙", "Войс: зашёл, вышел, перешёл, стрим"),
         "message": ("💬", "Написал сообщение"), "edit": ("✏️", "Изменил сообщение"),
         "delete": ("🗑", "Удалил сообщение"), "member": ("🏷", "Сменил ник, вышел с сервера")}


def ensure(db):
    db.c.executescript(SCHEMA)
    cols = {r[1] for r in db.c.execute("PRAGMA table_info(watch_targets)")}
    if "events" not in cols:
        db.c.execute("ALTER TABLE watch_targets ADD COLUMN events TEXT DEFAULT ''")
        db.c.execute("UPDATE watch_targets SET events='online' WHERE notify=1")
        db.c.commit()
    if not db.get("watch:offline_init"):  # «вышел из сети» появилось позже: кому писали про вход — пишем и про выход
        db.c.execute("UPDATE watch_targets SET events=events || ',offline' WHERE ','||events||',' LIKE '%,online,%' "
                     "AND ','||events||',' NOT LIKE '%,offline,%'")
        db.c.commit()
        db.set("watch:offline_init", 1)


# ---------- кто за кем ----------
def targets(db, watcher):
    return [dict(r) for r in db.all("SELECT * FROM watch_targets WHERE watcher_id=? ORDER BY added_ts", watcher)]


def watched(db):
    """Все, за кем следит хоть кто-то: {user_id}."""
    return {r["user_id"] for r in db.all("SELECT DISTINCT user_id FROM watch_targets")}


def add(db, watcher, uid, now=None):
    db.q("INSERT OR IGNORE INTO watch_targets(watcher_id, user_id, added_ts) VALUES(?,?,?)",
         watcher, uid, int(now or time.time()))


def remove(db, watcher, uid):
    db.q("DELETE FROM watch_targets WHERE watcher_id=? AND user_id=?", watcher, uid)
    if uid not in watched(db):  # больше никто не следит — историю не держим
        db.q("DELETE FROM presence_log WHERE user_id=?", uid)


def keep_only(db, owners):
    """Следить может только владелец бота. Перестал им быть — его список и настройки удаляются. → сколько строк убрали."""
    gone = {r["watcher_id"] for r in db.all("SELECT DISTINCT watcher_id FROM watch_targets")} - set(owners)
    n = 0
    for wid in gone:
        for t in targets(db, wid):
            remove(db, wid, t["user_id"])
            n += 1
        for key in (f"watch:daily:{wid}", f"watch:sent:{wid}"):
            db.q("DELETE FROM settings WHERE key=?", key)
    return n


def events_of(row):
    return [k for k in str((row or {}).get("events") or "").split(",") if k in KINDS]


def set_events(db, watcher, uid, kinds):
    kinds = [k for k in KINDS if k in set(kinds)]
    db.q("UPDATE watch_targets SET events=?, notify=? WHERE watcher_id=? AND user_id=?",
         ",".join(kinds), 1 if kinds else 0, watcher, uid)


def set_notify(db, watcher, uid, on):
    """Старое «писать, когда заходит» — только событие online."""
    row = db.one("SELECT * FROM watch_targets WHERE watcher_id=? AND user_id=?", watcher, uid)
    kinds = [k for k in events_of(dict(row) if row else None) if k != "online"] + (["online"] if on else [])
    set_events(db, watcher, uid, kinds)


def notify_whom(db, uid, kind="online"):
    return [r["watcher_id"] for r in db.all("SELECT watcher_id, events FROM watch_targets WHERE user_id=?", uid)
            if kind in events_of(dict(r))]


# ---------- запись ----------
def state_of(member):
    """Discord-участник → (статус, устройство, игра)."""
    st = str(getattr(member, "status", "offline") or "offline")
    if st not in ON:
        st = "offline"
    dev = ""
    if st != "offline":
        for k in ("desktop", "mobile", "web"):
            if str(getattr(member, f"{k}_status", "offline")) != "offline":
                dev = k
                break
    game = ""
    for a in getattr(member, "activities", ()) or ():
        kind = str(getattr(getattr(a, "type", None), "name", ""))
        if kind in ("playing", "streaming") and getattr(a, "name", None):
            game = str(a.name)[:80]
            break
    return st, dev, game


def last(db, uid):
    r = db.one("SELECT * FROM presence_log WHERE user_id=? ORDER BY ts DESC, id DESC LIMIT 1", uid)
    return dict(r) if r else None


def log(db, uid, status, device="", game="", now=None):
    """Пишет, только если что-то поменялось. → True, если записали."""
    prev = last(db, uid)
    if prev and (prev["status"], prev["device"] or "", prev["game"] or "") == (status, device or "", game or ""):
        return False
    db.q("INSERT INTO presence_log(user_id, ts, status, device, game) VALUES(?,?,?,?,?)",
         uid, int(now or time.time()), status, device or "", game or "")
    return True


def came_online(before, after):
    """Человек ПОЯВИЛСЯ (а не сменил «в сети» на «отошёл»)."""
    return before not in ON and after in ON


def mark_down(db, since, uids):
    """Бот лежал с since — у всех вписываем «неизвестно» на это время."""
    for uid in uids:
        prev = last(db, uid)
        if prev and prev["status"] != UNKNOWN and prev["ts"] < since:
            db.q("INSERT INTO presence_log(user_id, ts, status) VALUES(?,?,?)", uid, int(since), UNKNOWN)


def prune(db, days=KEEP_DAYS, now=None):
    db.q("DELETE FROM presence_log WHERE ts<?", int(now or time.time()) - days * 86400)


# ---------- разбор ----------
def segments(db, uid, frm, to):
    """Отрезки [(начало, конец, статус, устройство, игра)] внутри [frm, to)."""
    # статус на начало отрезка — последняя запись до него; остальную историю не читаем
    rows = [dict(r) for r in reversed(db.all("SELECT * FROM presence_log WHERE user_id=? AND ts<? ORDER BY ts DESC, id DESC LIMIT 1",
                                             uid, min(frm, to)))]
    rows += [dict(r) for r in db.all("SELECT * FROM presence_log WHERE user_id=? AND ts>=? AND ts<? ORDER BY ts, id", uid, frm, to)]
    out = []
    for i, r in enumerate(rows):
        a = r["ts"]
        b = rows[i + 1]["ts"] if i + 1 < len(rows) else to
        a, b = max(a, frm), min(b, to)
        if b > a:
            out.append((a, b, r["status"], r["device"] or "", r["game"] or ""))
    return out


def run_start(db, uid, now):
    """Когда начался последний заход (подряд «в сети/отошёл/не беспокоить»)."""
    start = None
    for a, _, st, *_ in reversed(segments(db, uid, now - 7 * 86400, now)):
        if st in ON:
            start = a
        elif start is not None:
            break
    return start or now


def day_of(ts, z=MSK):
    return dt.datetime.fromtimestamp(ts, z).strftime("%Y-%m-%d")


def _split_days(a, b, z=MSK):
    while a < b:
        nxt = int((dt.datetime.fromtimestamp(a, z).replace(hour=0, minute=0, second=0, microsecond=0)
                   + dt.timedelta(days=1)).timestamp())
        yield a, min(b, nxt)
        a = min(b, nxt)


def _split_hours(a, b, z=MSK):
    while a < b:
        nxt = (a // 3600 + 1) * 3600
        yield dt.datetime.fromtimestamp(a, z).hour, min(b, nxt) - a
        a = min(b, nxt)


def report(db, uid, frm, to, z=MSK, segs=None):
    """segs — готовые отрезки за больший срок (один запрос на несколько отчётов)."""
    segs = segments(db, uid, frm, to) if segs is None else [
        (max(a, frm), min(b, to), *rest) for a, b, *rest in segs if min(b, to) > max(a, frm)]
    out = {"online": 0, "unknown": 0, "sessions": 0, "days": {}, "hours": [0] * 24, "games": {}, "devices": {},
           "status": {}, "last_on": None, "since": None, "longest": 0}
    d = dt.datetime.fromtimestamp(frm, z).date()
    end = dt.datetime.fromtimestamp(max(frm, to - 1), z).date()
    while d <= end:
        out["days"][d.isoformat()] = 0
        d += dt.timedelta(days=1)
    first = db.one("SELECT MIN(ts) t FROM presence_log WHERE user_id=?", uid)
    out["since"] = first["t"] if first and first["t"] else None
    run_a, prev_on = None, False
    for a, b, st, dev, game in segs:
        out["status"][st] = out["status"].get(st, 0) + (b - a)
        if st == UNKNOWN:
            out["unknown"] += b - a
        on = st in ON
        if on:
            out["online"] += b - a
            out["last_on"] = b
            if dev:
                out["devices"][dev] = out["devices"].get(dev, 0) + (b - a)
            if game:
                out["games"][game] = out["games"].get(game, 0) + (b - a)
            for x, y in _split_days(a, b, z):
                k = day_of(x, z)
                if k in out["days"]:
                    out["days"][k] += y - x
            for h, sec in _split_hours(a, b, z):
                out["hours"][h] += sec
            if not prev_on:
                out["sessions"] += 1
                run_a = a
            out["longest"] = max(out["longest"], b - run_a)
        prev_on = on
    return out


def dur(sec):
    sec = int(sec or 0)
    if sec < 60:
        return "меньше минуты" if sec else "0 мин"
    if sec < 3600:
        return f"{sec // 60} мин"
    return f"{sec // 3600} ч {sec % 3600 // 60:02d} мин"


def when(ts, now=None):
    if not ts:
        return "—"
    now = int(now or time.time())
    t = dt.datetime.fromtimestamp(ts, MSK)
    ago = now - ts
    if ago < 60:
        rel = "только что"
    elif ago < 3600:
        rel = f"{ago // 60} мин назад"
    elif ago < 86400:
        rel = f"{ago // 3600} ч назад"
    else:
        rel = f"{ago // 86400} дн. назад"
    return f"{t:%d.%m %H:%M} МСК ({rel})"


def peak_hours(hours, top=3):
    """Часы, когда чаще всего в сети: «20–23, 14–15»."""
    if not any(hours):
        return "—"
    best = sorted(range(24), key=lambda h: -hours[h])[:max(top * 2, 1)]
    best = sorted(h for h in best if hours[h] > 0 and hours[h] >= max(hours) * 0.4)
    spans, start, prev = [], None, None
    for h in best:
        if start is None:
            start = prev = h
        elif h == prev + 1:
            prev = h
        else:
            spans.append((start, prev))
            start = prev = h
    if start is not None:
        spans.append((start, prev))
    return ", ".join(f"{a:02d}–{b + 1:02d}" for a, b in spans[:top])


def bar(sec, top, width=12):
    n = 0 if not top else round(width * sec / top)
    return "█" * n + "·" * (width - n)


def render(name, now_state, rep, days, now=None):
    """Текст отчёта (≤ ~1800 знаков)."""
    st, dev, game = now_state
    cur = STATUS.get(st, st)
    if st in ON and dev:
        cur += f" · {DEVICE.get(dev, dev)}"
    if st in ON and game:
        cur += f" · 🎮 {game}"
    lines = [f"**{name}** — сейчас {cur}"]
    if st not in ON:
        lines.append(f"Последний раз в сети: {when(rep['last_on'], now)}")
    total = rep["online"]
    lines += ["", f"**За {days} дн.:** в сети {dur(total)} · заходов {rep['sessions']} · "
                  f"в среднем {dur(total / max(1, days))} в день · дольше всего подряд {dur(rep['longest'])}",
              f"Чаще всего в сети: {peak_hours(rep['hours'])} МСК"]
    if rep["devices"]:
        lines.append("С чего: " + ", ".join(f"{DEVICE.get(k, k)} {dur(v)}" for k, v in
                                            sorted(rep["devices"].items(), key=lambda x: -x[1])))
    if rep["games"]:
        lines.append("Игры: " + ", ".join(f"{k} {dur(v)}" for k, v in
                                          sorted(rep["games"].items(), key=lambda x: -x[1])[:4]))
    if rep["unknown"]:
        lines.append(f"❔ {dur(rep['unknown'])} бот не видел его статус — это время не считано.")
    days_list = list(rep["days"].items())[-14:]
    top = max([v for _, v in days_list] or [0])
    if days_list:
        lines += ["", "```"]
        for k, v in days_list:
            d = dt.date.fromisoformat(k)
            lines.append(f"{d:%d.%m} {'пн вт ср чт пт сб вс'.split()[d.weekday()]} {bar(v, top)} {dur(v)}")
        lines.append("```")
    if rep["since"]:
        lines.append(f"-# Слежу с {when(rep['since'], now)}. Видишь только ты.")
    return "\n".join(lines)[:1900]
