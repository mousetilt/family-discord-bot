# -*- coding: utf-8 -*-
"""Вся статистика слежки текстом для ЛС — то же, что страницы сайта /admin/watch и /admin/tg (cogs/onlinewatch.py шлёт).

Только данные и текст, без Discord. Время — по часам ПК владельца (tgonline.zone)."""
import datetime as dt
import math
import time

from core import presence as pr, tgonline as tg

LIMIT = 1900
PERIODS = ((1, "сутки"), (7, "7 дней"), (30, "30 дней"), (90, "90 дней"))
DAYS_BACK = 2        # за столько последних дней — каждый заход в сообщениях; остальное — файлом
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
    """Telegram + свой Discord: сейчас, дни, итоги по периодам, каждый заход за последние дни."""
    out = [tg.render(db, wid, 14, now=now)]
    rows = []
    for d, name in PERIODS:
        r = tg.report(db, wid, d, now)
        rows.append(f"{'сегодня' if d == 1 else name:8} TG {tg.dur(r['total'])}, {tg.times(r['count'])}, дольше всего "
                    f"{tg.dur(r['longest'])}" + (f" · DS {tg.dur(sum(x['dsec'] for x in r['days'].values()))} · всего "
                                                 f"{tg.dur(r['all'])}" if r["ids"] else ""))
    lines = ["**✈️ Telegram и Discord по периодам**"] + table(rows)
    rep = tg.report(db, wid, 30, now)
    lines += [f"Чаще всего в сети: {pr.peak_hours(rep['hours'])}", "", ""]
    z = tg.zone(db, wid)
    ss = tg.sessions(db, wid, tg.day_start(now, DAYS_BACK - 1, z), now, now)
    return out + chunks(lines[:-1] + ["**✈️ Telegram — каждый заход**"] + visits(ss, z, now))


def visits(ss, z, now, mark="`"):
    """Каждый заход отдельно, по дням, свежие сверху: «23:19:05 → 23:21:40 · 2 мин 35 с»."""
    out, by = [], {}
    for x in ss:
        by.setdefault(tg.day_of(x[0], z), []).append(x)
    for k in sorted(by, reverse=True):
        out.append(f"{tg.day_name(k, now, z)} — {tg.times(len(by[k]))}, {tg.hms(sum(int(b) - int(a) for a, b, *_ in by[k]))}")
        for a, b, live, note in reversed(by[k]):
            end = "ещё в сети" if live else tg.hm(b, z, True)
            if tg.day_of(a, z) != tg.day_of(b, z) and not live:
                end += f" ({dt.datetime.fromtimestamp(b, z):%d.%m})"
            out.append(f"{mark}{tg.hm(a, z, True)} → {end}{mark} {tg.hms(int(b) - int(a))}" + (f" · {note}" if note else ""))
    return out or ["Заходов не было."]


def full_log(db, wid, people, now=None):
    """Файл: все заходы и смены статуса, что есть в базе (до 90 дней)."""
    now = now or time.time()
    z, frm = tg.zone(db, wid), now - 90 * 86400
    out = [f"Время — {tg.zone_name(z)}. Зашёл → вышел, сколько был."]
    if tg.state(db, wid)["beat"]:
        out += ["", "===== TELEGRAM ====="] + visits(tg.sessions(db, wid, frm, now, now), z, now, "")
        lost = tg.gaps(db, wid, frm, now, now)
        if lost:
            out += ["", "Программа не работала (данных нет):"] + [
                f"{dt.datetime.fromtimestamp(a, z):%d.%m %H:%M:%S} → {dt.datetime.fromtimestamp(b, z):%d.%m %H:%M:%S}"
                for a, b in lost]
    for name, uid in people:
        out += ["", f"===== DISCORD: {name} ====="] + visits(tg.discord_sessions(db, [uid], frm, now, now), z, now, "")
        out += ["", "Смены статуса:"]
        for r in db.all("SELECT * FROM presence_log WHERE user_id=? AND ts>=? ORDER BY ts DESC, id DESC", uid, int(frm)):
            out.append(f"{dt.datetime.fromtimestamp(r['ts'], z):%d.%m %H:%M:%S} {pr.STATUS.get(r['status'], r['status'])}"
                       + (f" · {pr.DEVICE.get(r['device'], r['device'])}" if r["device"] else "")
                       + (f" · {r['game']}" if r["game"] else ""))
    return "\n".join(out)


def person(db, name, uid, state, activity, z, now):
    st, dev, game = state
    cur = pr.STATUS.get(st, st)
    if st in pr.ON:
        cur += (f" · {pr.DEVICE.get(dev, dev)}" if dev else "") + (f" · 🎮 {game}" if game else "")
    segs = pr.segments(db, uid, now - 90 * 86400, now)  # одно чтение на все периоды
    reps = {d: pr.report(db, uid, now - d * 86400, now, z, segs) for d, _ in PERIODS}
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
    ss = tg.discord_sessions(db, [uid], tg.day_start(now, DAYS_BACK - 1, z), now, now)
    return out + chunks([f"**🎧 {name} в Discord — каждый заход**"] + visits(ss, z, now))


def texts(db, wid, people, now=None):
    """people — [(имя, uid, (статус, устройство, игра), activity(с, по) → (войс, сообщения))] → сообщения для ЛС."""
    now = now or time.time()
    z = tg.zone(db, wid)
    out = telegram(db, wid, now) if tg.state(db, wid)["beat"] else []
    for name, uid, state, activity in people:
        out += person(db, name, uid, state, activity, z, now)
    return out or ["**👁 Слежка** — пока ни за кем не следишь. Добавь людей: `/бот онлайн`."]
