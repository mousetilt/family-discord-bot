# -*- coding: utf-8 -*-
"""«Запись войса» для сайта: каждое событие голосовых каналов (вход, выход, переход, микрофон, наушники, стрим,
камера, серверный мут) с точным временем — чтобы на сайте «проиграть» любой отрезок, как будто смотришь Discord.
Пишет cogs/activity.py (on_voice_state_update + снимок раз в 30 мин и при старте), читает сайт (вкладка «Войс»).
Хранится KEEP_DAYS дней."""
import time

KEEP_DAYS = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS voice_ev(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER,
    kind TEXT NOT NULL, flags INTEGER DEFAULT 0, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_voice_ev ON voice_ev(guild_id, ts);
"""
# флаги состояния человека в войсе
MUTE, DEAF, SMUTE, SDEAF, STREAM, VIDEO = 1, 2, 4, 8, 16, 32
TOGGLES = (("self_mute", MUTE, "mute", "unmute"), ("self_deaf", DEAF, "deaf", "undeaf"),
           ("mute", SMUTE, "smute", "sunmute"), ("deaf", SDEAF, "sdeaf", "sundeaf"),
           ("self_stream", STREAM, "stream", "unstream"), ("self_video", VIDEO, "video", "unvideo"))
KIND_FLAG = {on: (flag, True) for _, flag, on, _ in TOGGLES}
KIND_FLAG.update({off: (flag, False) for _, flag, _, off in TOGGLES})


def ensure(db):
    db.c.executescript(SCHEMA)


def flags_of(state):
    f = 0
    for attr, flag, _, _ in TOGGLES:
        if getattr(state, attr, False):
            f |= flag
    return f


def record(db, member, before, after, ts=None):
    """Разница двух состояний войса → строки событий."""
    ts = ts or time.time()
    gid, uid = member.guild.id, member.id
    bc, ac = getattr(before, "channel", None), getattr(after, "channel", None)
    rows = []
    if bc != ac:
        if bc is not None:
            rows.append((bc.id, "leave", 0))
        if ac is not None:
            rows.append((ac.id, "join", flags_of(after)))
    elif ac is not None:
        for attr, _, on, off in TOGGLES:
            a, b = bool(getattr(before, attr, False)), bool(getattr(after, attr, False))
            if a != b:
                rows.append((ac.id, on if b else off, flags_of(after)))
    for ch, kind, fl in rows:
        db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, flags, ts) VALUES(?,?,?,?,?,?)",
             gid, uid, ch, kind, fl, ts)
    return rows


def snapshot(db, guild, ts=None):
    """Кто где сидит прямо сейчас (при старте бота и раз в 30 минут) — точка отсчёта для проигрывания."""
    ts = ts or time.time()
    db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, flags, ts) VALUES(?,?,?,?,?,?)",
         guild.id, 0, None, "snap", 0, ts)
    stages = getattr(guild, "stage_channels", None)
    for vc in [*(getattr(guild, "voice_channels", None) or []), *(stages if isinstance(stages, (list, tuple)) else [])]:
        for m in vc.members:
            db.q("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, flags, ts) VALUES(?,?,?,?,?,?)",
                 guild.id, m.id, vc.id, "here", flags_of(m.voice) if m.voice else 0, ts)


def prune(db, days=KEEP_DAYS):
    db.q("DELETE FROM voice_ev WHERE ts<?", time.time() - days * 86400)


def apply(state, row):
    """Одно событие → состояние {uid: [channel_id, flags]}."""
    uid, kind = row["user_id"], row["kind"]
    if kind == "join" or kind == "here":
        state[uid] = [row["channel_id"], row["flags"] or 0]
    elif kind == "leave":
        if uid in state and state[uid][0] == row["channel_id"]:
            del state[uid]
    elif kind in KIND_FLAG:
        flag, on = KIND_FLAG[kind]
        cur = state.setdefault(uid, [row["channel_id"], 0])
        cur[0] = row["channel_id"]
        cur[1] = (cur[1] | flag) if on else (cur[1] & ~flag)


def state_at(db, gid, ts):
    """Кто где был в момент ts: от последнего снимка (не старше 2 ч) вперёд по событиям; нет снимка — 12 ч событий."""
    snap = db.one("SELECT MAX(ts) t FROM voice_ev WHERE guild_id=? AND kind='snap' AND ts<=? AND ts>=?",
                  gid, ts, ts - 7200)
    t0 = snap["t"] if snap and snap["t"] else None
    state = {}
    if t0 is not None:
        for r in db.all("SELECT * FROM voice_ev WHERE guild_id=? AND kind='here' AND ts=?", gid, t0):
            apply(state, r)
        rows = db.all("SELECT * FROM voice_ev WHERE guild_id=? AND ts>? AND ts<=? AND kind NOT IN ('snap','here') "
                      "ORDER BY ts, id", gid, t0, ts)
    else:
        rows = db.all("SELECT * FROM voice_ev WHERE guild_id=? AND ts>? AND ts<=? AND kind NOT IN ('snap','here') "
                      "ORDER BY ts, id", gid, ts - 12 * 3600, ts)
    for r in rows:
        apply(state, r)
    return state


def unfinished(db, gid, start, end):
    """Кто сидел в войсе в момент end (бот упал и не записал) → [(uid, channel_id, с какого времени)]: от входа в канал,
    но не раньше start — запуска бота, при котором это записано."""
    out = []
    for uid, (ch, _) in state_at(db, gid, end).items():
        j = db.one("SELECT MAX(ts) t FROM voice_ev WHERE guild_id=? AND user_id=? AND channel_id=? AND kind='join' AND "
                   "ts>=? AND ts<=?", gid, uid, ch, start, end)
        out.append((uid, ch, max(start, (j["t"] if j else None) or start)))
    return out


def replay(db, gid, start, end, limit=20000):
    """Для проигрывателя: начальное состояние + события отрезка. Снимки внутри отрезка — поправка: чего бот не видел, пока был
    выключен (кто вышел, зашёл или перешёл), дописываем событием в момент снимка — иначе ушедший «сидел» бы до конца."""
    init = state_at(db, gid, start)
    evs = db.all("SELECT user_id, channel_id, kind, flags, ts FROM voice_ev WHERE guild_id=? AND ts>? AND ts<=? "
                 "AND kind NOT IN ('snap','here') ORDER BY ts, id LIMIT ?", gid, start, end, limit)
    if len(evs) == limit:
        end = evs[-1]["ts"]  # дальше событий не показываем — и снимки сверять не с чем
    snaps = {}
    for r in db.all("SELECT user_id, channel_id, kind, flags, ts FROM voice_ev WHERE guild_id=? AND ts>? AND ts<=? "
                    "AND kind IN ('snap','here')", gid, start, end):
        snaps.setdefault(r["ts"], {}).update({r["user_id"]: [r["channel_id"], r["flags"] or 0]} if r["kind"] == "here" else {})
    state, out, marks = {k: list(v) for k, v in init.items()}, [], sorted(snaps)

    def fix(ts):
        here = snaps[ts]
        for uid in [u for u in state if u not in here or here[u][0] != state[u][0]]:
            out.append([ts, uid, state.pop(uid)[0], "leave", 0])
        for uid, (ch, fl) in here.items():
            if uid not in state:
                out.append([ts, uid, ch, "join", fl])
                state[uid] = [ch, fl]
    for r in evs:
        while marks and marks[0] < r["ts"]:
            fix(marks.pop(0))
        apply(state, r)
        out.append([r["ts"], r["user_id"], r["channel_id"], r["kind"], r["flags"] or 0])
    for ts in marks:
        fix(ts)
    return {"start": start, "end": end, "init": {str(k): v for k, v in init.items()}, "events": out}
