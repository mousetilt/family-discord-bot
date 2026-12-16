# -*- coding: utf-8 -*-
"""Вся статистика слежки текстом для ЛС — то же, что страницы сайта /admin/watch и /admin/tg (cogs/onlinewatch.py шлёт).

Только данные и текст, без Discord. Время — по часам ПК владельца (tgonline.zone)."""
import datetime as dt
import math
import time

from core import presence as pr, tgonline as tg

LIMIT = 1900
PERIODS = ((1, "сутки"), (7, "7 дней"), (30, "30 дней"), (90, "90 дней"))
DAYS_BACK = 2        # за столько последних дней — каждый заход в Telegram и каждая смена статуса
LOG_MAX = 60
SEND_HOUR = 9        # ежедневная статистика — утром, когда вчерашний день закончился


def has_data(db, wid):
    return bool(pr.targets(db, wid) or tg.state(db, wid)["beat"])


def due(sent, z, now=None):
    """Пора слать? → отметка дня для watch:sent или None. Первый раз — сразу."""
    t = dt.datetime.fromtimestamp(now or time.time(), z)
    today, early = t.date(), t.hour < SEND_HOUR
    if not sent:
        return (today - dt.timedelta(days=1) if early else today).isoformat()
    return today.isoformat() if not early and str(sent) < today.isoformat() else None


def chunks(lines, limit=LIMIT):
    """Строки → сообщения не длиннее limit."""
    out, cur = [], ""
    for line in lines:
        line = line[:limit - 1]
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur.rstrip())
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur.rstrip())
    return out


def table(rows):
    return ["```"] + rows + ["```"]


def telegram(db, wid, now):
    """Telegram + свой Discord: сейчас, дни, итоги по периодам, каждый период за последние дни."""
    out = [tg.render(db, wid, 14, now=now)]
    rows = []
    for d, name in PERIODS:
        r = tg.report(db, wid, d, now)
        rows.append(f"{'сегодня' if d == 1 else name:8} TG {tg.dur(r['total'])}, {tg.times(r['count'])}, дольше всего "
                    f"{tg.dur(r['longest'])}" + (f" · DS {tg.dur(sum(x['dsec'] for x in r['days'].values()))} · всего "
                                                 f"{tg.dur(r['all'])}" if r["ids"] else ""))
    lines = ["**✈️ Telegram и Discord по периодам**"] + table(rows)
    rep = tg.report(db, wid, 30, now)
    lines += [f"Чаще всего в сети: {pr.peak_hours(rep['hours'])}", "", "**Все заходы за последние дни**"]
    rep, z = tg.report(db, wid, DAYS_BACK, now), tg.zone(db, wid)
    items = sorted([("✈️", g) for g in tg.groups(rep["sessions"])] + [("🎧", g) for g in tg.groups(rep["dsessions"])],
                   key=lambda x: -x[1]["start"])
    day = None
    for icon, g in items:
        k = tg.day_of(g["start"], z)
        if k != day:
            day = k
            lines.append(f"__{tg.day_name(k, now, z)}__")
        a, b = tg.group_line(g, z)
        lines.append(f"{icon} `{a}` {b}")
    return out + chunks(lines if items else lines + ["Заходов не было."])


def person(db, name, uid, state, activity, z, now):
    st, dev, game = state
    cur = pr.STATUS.get(st, st)
    if st in pr.ON:
        cur += (f" · {pr.DEVICE.get(dev, dev)}" if dev else "") + (f" · 🎮 {game}" if game else "")
    reps = {d: pr.report(db, uid, now - d * 86400, now, z) for d, _ in PERIODS}
    big = reps[90]
    lines = [f"**👁 {name}** — сейчас {cur}"]
    if st not in pr.ON and big["last_on"]:
        lines.append(f"Последний раз в сети: {tg.moment(big['last_on'], now, z)}")
    if not big["since"]:
        return ["\n".join(lines + ["Данных пока нет — журнал начнётся, когда сменится статус."])]
    known = max(1, math.ceil((now - big["since"]) / 86400))
    for d, label in PERIODS:
        r = reps[d]
        voice, msgs = activity(now - d * 86400, now)
        lines.append(f"**За {label}:** в сети {pr.dur(r['online'])} · заходов {r['sessions']} · в среднем "
                     f"{pr.dur(r['online'] / min(d, known))} в день · дольше всего подряд {pr.dur(r['longest'])} · "
                     f"войс семьи {pr.dur(voice)} · сообщений {msgs}"
                     + (f" · ❔ нет данных {pr.dur(r['unknown'])}" if r["unknown"] else ""))
    days = [(k, v) for k, v in big["days"].items() if k >= pr.day_of(big["since"], z)][-14:]
    top = max([v for _, v in days] or [0])
    lines += ["", "**В сети по дням**"] + table([
        f"{dt.date.fromisoformat(k):%d.%m} {'пн вт ср чт пт сб вс'.split()[dt.date.fromisoformat(k).weekday()]} "
        f"{pr.bar(v, top)} {pr.dur(v)}" for k, v in days[::-1]])
    hours, month = reps[30]["hours"], reps[30]
    lines.append(f"**Когда в сети (30 дней):** чаще всего {pr.peak_hours(hours)}")
    if month["devices"]:
        lines.append("**С чего:** " + ", ".join(f"{pr.DEVICE.get(k, k)} {pr.dur(v)}" for k, v in
                                                sorted(month["devices"].items(), key=lambda x: -x[1])))
    if month["games"]:
        lines.append("**Игры:** " + ", ".join(f"{k} {pr.dur(v)}" for k, v in
                                              sorted(month["games"].items(), key=lambda x: -x[1])[:10]))
    out = chunks(lines)
    rows = db.all("SELECT * FROM presence_log WHERE user_id=? AND ts>=? ORDER BY ts DESC, id DESC LIMIT ?", uid,
                  int(now - DAYS_BACK * 86400), LOG_MAX)
    if rows:
        log = [f"**{name} — смены статуса** (последние {len(rows)})"]
        for r in rows:
            log.append(f"`{dt.datetime.fromtimestamp(r['ts'], z):%d.%m %H:%M}` {pr.STATUS.get(r['status'], r['status'])}"
                       + (f" · {pr.DEVICE.get(r['device'], r['device'])}" if r["device"] else "")
                       + (f" · 🎮 {r['game']}" if r["game"] else ""))
        out += chunks(log)
    return out


def texts(db, wid, people, now=None):
    """people — [(имя, uid, (статус, устройство, игра), activity(с, по) → (войс, сообщения))] → сообщения для ЛС."""
    now = now or time.time()
    z = tg.zone(db, wid)
    out = telegram(db, wid, now) if tg.state(db, wid)["beat"] else []
    for name, uid, state, activity in people:
        out += person(db, name, uid, state, activity, z, now)
    return out or ["**👁 Слежка** — пока ни за кем не следишь. Добавь людей: `/бот онлайн`."]
