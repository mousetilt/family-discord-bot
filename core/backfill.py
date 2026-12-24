# -*- coding: utf-8 -*-
"""Восстановление истории для сайта, один раз на семью.

* Войс — из журнала действий (`member_log`, модуль journal): «зашёл / вышел / перешёл / выключил микрофон…» с точным
  временем превращаются в события «записи войса» (`voice_ev`, + снимки раз в 30 минут) и в сессии статистики
  (`voice_sess`). Берётся только то, что было ДО начала собственной записи (`cutoff`) — без двойного счёта.
* Сообщения — из истории каналов Discord (`msg_day`), тоже только до начала учёта (`stats:since`).
Флаги в guild_settings: `backfill:voice`, `backfill:msg:<канал>`, `backfill:msgs`."""
import asyncio
import datetime as dt
import logging
import re
import time

from core import stats, voicelog

log = logging.getLogger("backfill")

SNAP_EVERY = 1800
MAX_SESSION = 12 * 3600       # «зашёл» без «вышел» дольше этого — потерянное событие, не считаем
MSG_DAYS = 180                # сколько истории сообщений поднимать
MSG_PER_CHANNEL = 30000
MSG_TRIES = 5  # столько запусков подряд пробуем дочитать каналы, которые не дались сразу
CH_RX = re.compile(r"<#(\d+)>")
JOIN_FLAGS = (("микро выкл", voicelog.MUTE), ("звук выкл", voicelog.MUTE | voicelog.DEAF),
              ("камера", voicelog.VIDEO), ("стрим", voicelog.STREAM))
# строка журнала (тип mic) → события записи; порядок важен: «выключил» содержит «включил»
MIC = (("выключил звук", ("deaf", "mute")), ("включил звук", ("undeaf", "unmute")),
       ("выключил микрофон", ("mute",)), ("включил микрофон", ("unmute",)),
       ("выключил камеру", ("unvideo",)), ("включил камеру", ("video",)),
       ("закончил стрим", ("unstream",)), ("начал стрим", ("stream",)),
       ("снят серверный мут", ("sunmute",)), ("серверный мут микрофона", ("smute",)),
       ("снята серверная заглушка", ("sundeaf",)), ("серверная заглушка звука", ("sdeaf",)))


def parse(row, where):
    """Строка журнала → [(channel_id, kind, flags_hint)]. where — текущий канал человека (для серверного мута)."""
    text, kind = str(row["text"] or ""), row["kind"]
    chans = [int(x) for x in CH_RX.findall(text)]
    if kind == "voice":
        if "→" in text and len(chans) >= 2:
            return [(chans[0], "leave", 0), (chans[1], "join", 0)]
        if not chans:
            return []
        if "зашёл в" in text:
            tail = text.split("зашёл в", 1)[1]
            fl = 0
            m = re.search(r"\(([^)]*)\)\s*$", tail)
            if m:
                for word, f in JOIN_FLAGS:
                    if word in m.group(1):
                        fl |= f
            return [(chans[0], "join", fl)]
        if "вышел из" in text or "отключён от" in text:
            return [(chans[0], "leave", 0)]
        return []
    if kind == "mic":
        ch = chans[0] if chans else where
        if ch is None:
            return []
        for word, kinds in MIC:
            if word in text:
                return [(ch, k, None) for k in kinds]
    return []


def journal_events(rows):
    """Строки журнала (по времени) → события voice_ev [(uid, ch, kind, flags, ts)] с верными флагами состояния."""
    state, out = {}, []
    for r in rows:
        uid = r["user_id"]
        if not uid:
            continue
        cur = state.get(uid)
        for ch, kind, fl in parse(r, cur[0] if cur else None):
            ev = {"user_id": uid, "channel_id": ch, "kind": kind, "flags": fl or 0}
            voicelog.apply(state, ev)  # микрофон без входа — сидел до начала журнала, apply сам «посадит»
            if kind in voicelog.KIND_FLAG:
                ev["flags"] = state.get(uid, [ch, 0])[1]
            out.append((uid, ch, kind, ev["flags"], float(r["ts"])))
    return out


def sessions_of(events, cutoff, skip=()):
    """События → сессии войса [(uid, ch, start, end)]."""
    open_, out = {}, []

    def close(uid, end):
        o = open_.pop(uid, None)
        if o and o[0] not in skip and 5 <= end - o[1] <= MAX_SESSION:
            out.append((uid, o[0], int(o[1]), int(end)))

    for uid, ch, kind, _, ts in events:
        if kind == "join":
            close(uid, ts)
            open_[uid] = (ch, ts)
        elif kind == "leave":
            if uid in open_ and open_[uid][0] == ch:
                close(uid, ts)
        elif uid not in open_:  # микрофон в канале, а входа не видели (сидел до начала журнала)
            open_[uid] = (ch, ts)
    for uid in list(open_):
        close(uid, cutoff)
    return out


def with_snaps(events):
    """+ снимки «кто где» раз в 30 минут — проигрыватель начинает с ближайшего, а не с 12 часов событий."""
    if not events:
        return []
    out, state = [], {}
    nxt = (int(events[0][4]) // SNAP_EVERY + 1) * SNAP_EVERY
    for e in events:
        uid, ch, kind, fl, ts = e
        while ts >= nxt:
            out.append((0, None, "snap", 0, float(nxt)))
            out.extend((u, c, "here", f, float(nxt)) for u, (c, f) in state.items())
            nxt += SNAP_EVERY
        voicelog.apply(state, {"user_id": uid, "channel_id": ch, "kind": kind, "flags": fl})
        out.append(e)
    return out


def recording_start(db, gid):
    r = db.one("SELECT MIN(ts) t FROM voice_ev WHERE guild_id=?", gid)
    return float(r["t"]) if r and r["t"] else time.time()


def voice_from_journal(db, gid, afk_id=None, force=False):
    """Войс из журнала → voice_ev + voice_sess. Возвращает (событий, сессий). Один раз (флаг backfill:voice)."""
    if db.gget(gid, "backfill:voice") and not force:
        return 0, 0
    try:
        db.one("SELECT 1 FROM member_log LIMIT 1")
    except Exception:  # noqa: BLE001 — журнала нет (модуль не грузился)
        return 0, 0
    voicelog.ensure(db)
    stats.ensure(db)
    cutoff = recording_start(db, gid)
    rows = db.all("SELECT user_id, kind, text, ts FROM member_log WHERE guild_id=? AND kind IN ('voice','mic') "
                  "AND ts>=? AND ts<? ORDER BY ts, id", gid, int(time.time() - stats.STATS_DAYS * 86400), cutoff)
    allev = journal_events(rows)
    sess = sessions_of(allev, cutoff, skip={afk_id} if afk_id else set())
    keep = time.time() - voicelog.KEEP_DAYS * 86400
    events = [e for e in allev if e[4] >= keep]
    full = with_snaps(events)
    c = db.c
    c.executemany("INSERT INTO voice_ev(guild_id, user_id, channel_id, kind, flags, ts) VALUES(?,?,?,?,?,?)",
                  [(gid, u, ch, k, f, ts) for u, ch, k, f, ts in full])
    have = db.one("SELECT MIN(start) t FROM voice_sess WHERE guild_id=?", gid)
    lim = min(cutoff, have["t"]) if have and have["t"] else cutoff
    c.executemany("INSERT INTO voice_sess(guild_id, user_id, channel_id, start, end) VALUES(?,?,?,?,?)",
                  [(gid, u, ch, a, min(b, int(lim))) for u, ch, a, b in sess if a < lim and min(b, lim) - a >= 5])
    c.execute("INSERT OR REPLACE INTO guild_settings(guild_id, key, value) VALUES(?,?,?)",
              (gid, "backfill:voice", str(int(time.time()))))
    c.commit()
    if rows:
        db.gset(gid, "backfill:from", str(int(rows[0]["ts"])))
    return len(events), len(sess)


def stats_since(db, gid):
    """С какого момента сообщения считаются сами (раньше — поднимаем из истории каналов)."""
    v = db.gget(gid, "stats:since")
    if v:
        try:
            return float(v)
        except ValueError:
            pass
    t = recording_start(db, gid)
    db.gset(gid, "stats:since", str(int(t)))
    return t


async def messages_from_history(bot, guild, days=MSG_DAYS, per_channel=MSG_PER_CHANNEL):
    """Сообщения из истории каналов Discord → msg_day (по каналу за раз, каждый канал — один раз)."""
    db, gid = bot.db, guild.id
    if db.gget(gid, "backfill:msgs"):
        return 0
    stats.ensure(db)
    since = stats_since(db, gid)
    before = dt.datetime.fromtimestamp(since, dt.timezone.utc)
    after = dt.datetime.fromtimestamp(max(0, since - days * 86400), dt.timezone.utc)
    me = guild.me
    chans = list(getattr(guild, "text_channels", []) or []) + list(getattr(guild, "voice_channels", []) or [])
    total, missed = 0, 0
    for ch in chans:
        key = f"backfill:msg:{ch.id}"
        if db.gget(gid, key):
            continue
        try:
            p = ch.permissions_for(me)
            if not (p.view_channel and p.read_message_history):
                missed += 1
                continue
            acc = {}
            n = 0
            async for m in ch.history(limit=per_channel, before=before, after=after, oldest_first=False):
                n += 1
                if m.author.bot:
                    continue
                k = (m.author.id, stats.day_of(m.created_at.timestamp()))
                acc[k] = acc.get(k, 0) + 1
            db.c.executemany(
                "INSERT INTO msg_day(guild_id, user_id, day, channel_id, n) VALUES(?,?,?,?,?) "
                "ON CONFLICT(guild_id, user_id, day, channel_id) DO UPDATE SET n=n+excluded.n",
                [(gid, uid, day, ch.id, cnt) for (uid, day), cnt in acc.items()])
            db.c.execute("INSERT OR REPLACE INTO guild_settings(guild_id, key, value) VALUES(?,?,?)",
                         (gid, key, str(sum(acc.values()))))
            db.c.commit()
            total += sum(acc.values())
        except Exception as e:  # noqa: BLE001 — нет доступа / канал удалили: просто пропускаем
            missed += 1
            log.info("История сообщений %s: %s", getattr(ch, "name", ch), e)
        await asyncio.sleep(0.5)
    tries = int(db.gget(gid, "backfill:tries") or 0) + 1
    db.gset(gid, "backfill:tries", tries)
    if not missed or tries >= MSG_TRIES:  # не всё прочитали — ещё попытка при следующем запуске, но не бесконечно
        db.gset(gid, "backfill:msgs", str(int(time.time())))
    log.info("История сообщений %s: поднято %d", guild.name, total)
    return total
