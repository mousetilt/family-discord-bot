# -*- coding: utf-8 -*-
"""Данные для живых картинок хаба, каналов модулей и чёрного списка: (bot, guild) → словарь для core/panelart.

Только база этой семьи и то, что Discord уже прислал боту (роли, войсы), — ни одного запроса в сеть. Каждый показатель
считается отдельно (`take`): сломался один — на картинке «—», причина в журнале ошибок, остальная панель живёт. В ряду
«люди» на месте аватарки лежит сам участник: байты подставляет Hub.faces. Тексты и кнопки панелей — cogs/hub.py."""
import datetime as dt
import json
import logging
import re
import time
import unicodedata

from core import config, gameapi as ga, quest, sitepost, stats
from core.botcore import now, now_iso, parse_dt
from core.panelart import AMBER, BLUE, GREEN, RED, plural
from core.treasuryart import plain, short

log = logging.getLogger("family-bot.boards")
TZ = dt.timezone(dt.timedelta(hours=config.GATHER_UTC_OFFSET))
NO = "—"
GOLD = (236, 196, 136)
STARS = 8                # столько людей влезает в ряд «звёзды недели»
PENDING_SEC = 48 * 3600  # заявка в казну ждёт решения двое суток (cogs/treasury.PENDING_TTL)


# ─────────────── мелочи ───────────────
def take(what, fn, *args, default=None):
    """Один показатель: сломался — default и запись в журнал, панель остаётся живой."""
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 — один показатель не должен ронять всю панель
        log.exception("Панель, показатель «%s»", what)
        return default


def num(v):
    return NO if v is None else str(v)


def total(db, sql, *args):
    return int(db.one(sql, *args)[0] or 0)


def ago(days):
    return (now() - dt.timedelta(days=days)).isoformat()


def waits(iso):
    """Сколько ждёт: «меньше часа», «5 ч», «3 дня». Без минут — иначе картинка менялась бы каждый раз."""
    sec = max(0, int((now() - parse_dt(iso)).total_seconds()))
    if sec < 3600:
        return "меньше часа"
    return f"{sec // 3600} ч" if sec < 86400 else f"{sec // 86400} {plural(sec // 86400, 'день', 'дня', 'дней')}"


def late(iso, hours=24):
    return (now() - parse_dt(iso)).total_seconds() > hours * 3600


def clock(ts):
    """unix → («20:00», «сегодня»); дальше завтрашнего дня — дата."""
    d, today = dt.datetime.fromtimestamp(ts, TZ), dt.datetime.now(TZ).date()
    return f"{d:%H:%M}", {0: "сегодня", 1: "завтра"}.get((d.date() - today).days, f"{d:%d.%m}")


def when(ts):
    t, day = clock(ts)
    return f"{day} {t}"


def day(iso):
    return f"{parse_dt(iso).astimezone(TZ):%d.%m}"


def tall(rows, sub=False):
    """Высота картинки panelart.summary, в которой список под плитками вмещает ровно rows строк (sub — плитки с пояснением)."""
    return 416 + 42 * rows + (20 if sub else 0)


def lines(*lists, least=3, most=5):
    """Сколько строк отвести спискам: коротким — меньше, чтобы на картинке не было пустой дыры."""
    return max(least, min(most, max(len(x) for x in lists)))


def brief(name, size=18):
    """Длинное имя — короче, целыми словами: в строке важно и то, что идёт после имени."""
    if len(name) <= size:
        return name
    out = name.split(" ")[0]
    for w in name.split(" ")[1:]:
        if len(out) + len(w) + 1 > size:
            break
        out += " " + w
    return plain(out, size)


def readable(name):
    """Имя для картинки: фигурные буквы — обычными, без эмодзи и пометок в скобках («[Кадры] Андрей Легасов [137700]»)."""
    s = plain(unicodedata.normalize("NFKC", str(name or "")), 60)
    return plain(re.sub(r"[\[({][^\])}]*[\])}]|[|/]\s*\d+\s*$", " ", s), 40) or plain(s, 40)


def person(g, uid, spare=None):
    """Подпись человека: имя на сервере (не читается — логин), ушёл — запасное имя."""
    m = g.get_member(int(uid)) if uid else None
    return (readable(m.display_name) or plain(m.name, 30) if m is not None else "") or plain(spare, 30) or "ушёл с сервера"


def named(g, text, size=90):
    """Строка журнала для картинки: вместо упоминаний — имена, вместо стрелок — то, что есть в шрифте."""
    return plain(re.sub(r"<@!?(\d+)>", lambda m: brief(person(g, m[1])), str(text or "")).replace("→", "»"), size)


# ─────────────── общие показатели ───────────────
def in_voice(bot, g):
    """Сколько людей сейчас в войсах (без ботов и без AFK)."""
    afk = getattr(bot.ch(g, "afk"), "id", 0)
    return sum(not m.bot for c in [*g.voice_channels, *g.stage_channels] if c.id != afk for m in c.members)


def gathers(bot, g):
    """Сборы, которые ещё не начались: [(unix, что, где)] по времени."""
    out, t = [], time.time()
    for r in bot.db.all("SELECT data FROM events WHERE guild_id=? AND created_at>?", g.id, ago(31)):
        d = json.loads(r["data"])
        if d.get("ts") and d["ts"] > t and not d.get("checked"):
            out.append((int(d["ts"]), str(d.get("what") or "сбор"), str(d.get("where") or "")))
    return sorted(out)


def scheduled(bot, g):
    """Объявления по расписанию: [(unix, чем назвать)]."""
    return [(r["run_at"], sitepost.head(r, 60)) for r in bot.db.all(
        "SELECT title, text, run_at FROM scheduled WHERE guild_id=? AND status='wait' ORDER BY run_at LIMIT 20", g.id)]


def stars(bot, g):
    """Кто больше всех сидел в войсе за неделю: [(имя, участник, «31 ч»)] — только семья."""
    frm, to, _ = stats.period("week")
    live = stats.live_sessions(bot, g, frm, to)
    spent = {u: d["voice"] for u, d in stats.totals(bot.db, g.id, frm, to, extra=live).items() if d["voice"] >= 600}
    top = sorted(((spent[m.id], m) for m in bot.family_members(g) if m.id in spent), key=lambda x: (-x[0], x[1].id))[:STARS]
    names = [person(g, m.id) for _, m in top]
    first = [n.replace("_", " ").split(" ")[0] for n in names]  # под кружком мало места: имени хватит, если оно не повторяется
    return [(f if first.count(f) == 1 else n, m, f"{sec // 3600} ч" if sec >= 3600 else "до часа")
            for f, n, (sec, m) in zip(first, names, top, strict=True)]


def trouble(bot, g):
    """Что у бота не работает: [короткие названия]. Чужой семье — только её ИИ и голос: память хостинга не её забота."""
    names = {"ai": "ИИ", "whisper": "слух", "voice": "голос", "mem": "память"}  # коротко: на плитке мало места
    mt, home = bot.get_cog("Maintenance"), bot.is_home(g)
    bad = [k for k, *_ in (mt.problems() if mt else []) if home or k == "voice"]
    ai = None if home else bot.ai_for(g)
    if ai is not None and ai.on and getattr(ai, "fail_since", None):
        bad.insert(0, "ai")
    return [names.get(k, k) for k in bad]


# ─────────────── хаб ───────────────
def member(bot, g):
    """Панель участника."""
    people, voice = take("состав", lambda: len(bot.family_members(g))), take("в войсе", in_voice, bot, g)
    soon, best = take("ближайший сбор", gathers, bot, g), take("звёзды войса", stars, bot, g, default=[])
    if soon:
        t, d = clock(soon[0][0])
        gather = ("Ближайший сбор", t, AMBER, f"{d} · {plain(soon[0][1], 40)}")
    else:
        gather = ("Ближайший сбор", NO if soon is None else "пока нет", None, "объявят — позову")
    return {"title": "Панель участника", "icon": "me", "sub": "Нажми раздел, и бот покажет его кнопки", "key": "panel", "h": 604 if best else 470,
            "hint": "Ответы бота видишь только ты",
            "tiles": [("В семье", num(people), None, plural(people or 0, "человек", "человека", "человек")),
                      ("Сейчас в войсе", num(voice), GREEN if voice else None, "заходи, если скучно" if voice else "стань первым"), gather],
            "wide": {"kind": "people", "title": "Звёзды недели в войсе", "items": best, "empty": "За неделю в войсе ещё никого не было"}}


def waiting(bot, g):
    """Что ждёт решения руководства: [(подпись, сколько или None — не посчиталось, цвет)]."""
    db, gid = bot.db, g.id
    out = [("Заявки в семью", take("заявки", total, db, "SELECT COUNT(*) FROM applications WHERE guild_id=? AND "
                                   "status IN ('new','taken','interview')", gid), AMBER),
           # без номера сообщения и ветки обращение до руководства не дошло — отвечать там не на что
           ("Обращения к руководству", take("обращения", total, db, "SELECT COUNT(*) FROM appeals WHERE guild_id=? AND status='open' "
                                             "AND (message_id IS NOT NULL OR thread_id IS NOT NULL)", gid), RED)]
    if bot.feature(g, "treasury"):
        out.append(("Подтвердить в казне", take("операции казны", total, db, "SELECT COUNT(*) FROM treasury_pending WHERE "
                                               "guild_id=? AND status='wait' AND ts>?", gid, int(time.time()) - PENDING_SEC), AMBER))
    out.append(("Срок новичка вышел", take("испытательный срок", total, db, "SELECT COUNT(*) FROM mentorships WHERE guild_id=? "
                                           "AND status='active' AND due_at<=?", gid, now_iso()), AMBER))
    if bot.feature(g, "hr:quest"):
        out.append(("Задания новичков на зачёт", take("задания новичков", to_judge, bot, g), AMBER))
    return out


def to_judge(bot, g):
    """Задания-дела, которые новичок отметил, а наставник ещё не засчитал."""
    ids = {t["id"] for t in quest.tasks(bot.db, g.id) if t["kind"] == "task"}
    return sum(r["task"] in ids for r in bot.db.all("SELECT task FROM quest_answers WHERE guild_id=? AND ok=0", g.id))


def treasury_tile(bot, g):
    tr = bot.get_cog("Treasury")
    bal = take("баланс казны", tr.balance, g.id) if tr else None
    return ("В казне", NO if bal is None else short(bal), RED if (bal or 0) < 0 else None)


def lead(bot, g):
    """Панель руководства: что ждёт решения, что впереди, всё ли в порядке с ботом."""
    todo, voice, bad = waiting(bot, g), take("в войсе", in_voice, bot, g), take("сторож", trouble, bot, g)
    n = sum(k or 0 for _, k, _ in todo)
    plan = [(ts, f"Сбор: {plain(what, 60)}") for ts, what, _ in take("сборы", gathers, bot, g, default=[])]
    plan += [(ts, f"Объявление: {plain(head, 60)}") for ts, head in take("объявления", scheduled, bot, g, default=[])]
    state = (NO, None) if bad is None else ("в порядке", GREEN) if not bad else (f"сбой: {bad[0]}", RED)
    need, soon = [(t, num(k), c if k else None) for t, k, c in todo if k != 0], [(t, when(ts)) for ts, t in sorted(plan)]
    return {"title": "Панель руководства", "icon": "crown", "sub": "Нажми раздел, потом действие: бот сам спросит, кого и что",
            "key": "lead", "h": tall(lines(need, soon)), "hint": "Время московское",
            "tiles": [("Ждут решения", str(n), AMBER if n else GREEN), ("В войсе", num(voice), GREEN if voice else None),
                      treasury_tile(bot, g) if bot.feature(g, "treasury") else ("В семье", num(take("состав", lambda: len(bot.family_members(g))))),
                      ("Бот", *state)],
            "blocks": [{"title": "Что требует внимания", "items": need, "empty": "Всё разобрано"},
                       {"title": "Ближайшее", "items": soon, "empty": "Сборов и объявлений в планах нет"}]}


# ─────────────── каналы модулей ───────────────
STAGE = {"new": ("новая", AMBER), "taken": ("взяли", BLUE), "interview": ("собеседование", BLUE)}


def queue(bot, g):
    """Заявки, которые ждут решения: сначала те, что никто не взял, старые выше."""
    rows = bot.db.all("SELECT id, user_id, nick, status, created_at FROM applications WHERE guild_id=? AND status IN "
                      "('new','taken','interview') ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'taken' THEN 1 ELSE 2 END, id", g.id)
    return [(plain(a["nick"], 30) or person(g, a["user_id"], f"Заявка №{a['id']}"), f"{STAGE[a['status']][0]} · {waits(a['created_at'])}",
             RED if a["status"] == "new" and late(a["created_at"]) else STAGE[a["status"]][1]) for a in rows]


def review(bot, g):
    """Канал заявок: этапы, кто ждёт, итоги месяца."""
    db, gid, since = bot.db, g.id, ago(30)
    by = take("этапы заявок", lambda: {r["status"]: r["n"] for r in db.all(
        "SELECT status, COUNT(*) n FROM applications WHERE guild_id=? AND status IN ('exam','verify','new','taken','interview') "
        "GROUP BY status", gid)})
    n = {k: None if by is None else by.get(k, 0) for k in ("exam", "verify", "new", "taken", "interview")}
    going = None if by is None else n["exam"] + n["verify"]
    term = take("испытательный срок", total, db, "SELECT COUNT(*) FROM mentorships WHERE guild_id=? AND status='active'", gid)
    month = [("Приняли", GREEN, "SELECT COUNT(*) FROM applications WHERE guild_id=? AND status='accepted' AND decided_at>?"),
             ("Отказали", RED, "SELECT COUNT(*) FROM applications WHERE guild_id=? AND status='denied' AND decided_at>?"),
             ("Не сдали тест", AMBER, "SELECT COUNT(*) FROM applications WHERE guild_id=? AND status='exam_failed' AND created_at>?"),
             ("Не закончили", None, "SELECT COUNT(*) FROM applications WHERE guild_id=? AND status='abandoned' AND created_at>?")]
    who = take("очередь заявок", queue, bot, g, default=[])
    return {"title": "Набор в семью", "icon": "apps", "sub": f"Новичков на испытательном сроке: {num(term)}", "key": "review",
            "h": tall(lines(who, least=4, most=7), True),
            "hint": "Решение — кнопками под карточкой заявки",
            "tiles": [("Новые", num(n["new"]), AMBER if n["new"] else None, "ещё никто не взял"),
                      ("Взяли", num(n["taken"]), BLUE if n["taken"] else None, "рекрутёр смотрит"),
                      ("Собеседование", num(n["interview"]), BLUE if n["interview"] else None, "ждут разговора"),
                      ("Заполняют", num(going), None, "анкета и тест")],
            "blocks": [{"title": "Ждут решения", "items": who, "k": 1.3,
                        "empty": "Все заявки разобраны"},
                       {"kind": "bars", "title": "За 30 дней", "items": [
                           (t, v, c) for t, c, sql in month if (v := take(t, total, db, sql, gid, since)) is not None]}]}


def ranks(bot, g):
    """Сколько людей на каждом уровне: [(название роли семьи, число)] — по старшему из рангов человека."""
    def title(key, spare):
        return plain(getattr(bot.role(g, key), "name", ""), 22) or spare
    ids = {k: bot.role_ids(g, v) for k, v in (("lead", config.LEAD), ("senior", ["senior"]), ("newbie", ["newbie"]))}
    n = dict.fromkeys(("lead", "senior", "member", "newbie"), 0)
    for m in bot.family_members(g):
        have = {r.id for r in m.roles}
        n[next((k for k in ("lead", "senior", "newbie") if have & ids[k]), "member")] += 1
    return [("Руководство", n["lead"]), (title("senior", "Старший состав"), n["senior"]), (title("member", "Члены семьи"), n["member"]),
            (title("newbie", "Новички"), n["newbie"])]


def happened(bot, g, limit=5):
    """Последние события кадров: [(строка, «23.12», цвет)] — ровно столько, сколько влезает."""
    db, gid, out = bot.db, g.id, []
    for r in db.all("SELECT user_id, reason, active, created_at ts FROM warns WHERE guild_id=? ORDER BY id DESC LIMIT ?", gid, limit):
        out.append((r["ts"], f"Выговор: {brief(person(g, r['user_id']))}, {plain(r['reason'], 60)}", RED if r["active"] else None))
    for r in db.all("SELECT user_id, nick, decided_at ts FROM applications WHERE guild_id=? AND status='accepted' AND decided_at "
                    "IS NOT NULL ORDER BY decided_at DESC LIMIT ?", gid, limit):
        out.append((r["ts"], f"Теперь в семье: {person(g, r['user_id'], r['nick'])}", GREEN))
    for r in db.all("SELECT newbie_id, status, closed_at ts FROM mentorships WHERE guild_id=? AND status IN ('done','failed') AND "
                    "closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT ?", gid, limit):
        ok = r["status"] == "done"
        out.append((r["ts"], f"Срок {'пройден' if ok else 'не пройден'}: {person(g, r['newbie_id'])}", GREEN if ok else RED))
    for r in db.all("SELECT user_id, kind, text, created_at ts FROM chronicle WHERE guild_id=? AND kind IN ('rank','post') "
                    "ORDER BY id DESC LIMIT ?", gid, limit):
        what = plain(str(r["text"]).rpartition(":")[2], 30).strip(" .") if r["kind"] == "post" else "Старший состав"
        out.append((r["ts"], f"{what}: {person(g, r['user_id'])}", BLUE))
    return [(text, day(ts), color) for ts, text, color in sorted((x for x in out if x[0]), key=lambda x: x[0], reverse=True)[:limit]]


def staff(bot, g):
    """Канал выговоров — «Отдел кадров»: состав, отпуска, выговоры, последние события."""
    db, levels = bot.db, take("ранги", ranks, bot, g)
    vac = bot.role(g, "vacation")
    rest = take("отпуска", lambda: sum(vac in m.roles for m in bot.family_members(g))) if vac else 0
    bad = take("выговоры", total, db, "SELECT COUNT(DISTINCT user_id) FROM warns WHERE guild_id=? AND active=1", g.id)
    new = levels[-1][1] if levels else None
    return {"title": "Отдел кадров", "icon": "staff", "sub": "Ранги, выговоры и отпуска", "key": "warns", "h": tall(5),
            "hint": f"Выговоров до разбора исключения: {bot.num(g, 'warn_limit')}",
            "tiles": [("В семье", num(sum(n for _, n in levels) if levels else None)), ("Новичков", num(new), GREEN if new else None),
                      ("В отпуске", num(rest), BLUE if rest else None), ("С выговорами", num(bad), RED if bad else GREEN)],
            "blocks": [{"kind": "bars", "title": "По рангам", "items": levels or [], "empty": "Не посчиталось"},
                       {"title": "Последние события", "items": take("события кадров", happened, bot, g, default=[]), "k": 1.25,
                        "empty": "Пока тихо"}]}


def flags(bot, g, days=14):
    """Сообщения, которые остановила модерация: [(дата МСК, статус)] за days дней, без ссор (их не наказывают)."""
    return [(parse_dt(r["created_at"]), r["status"]) for r in bot.db.all(
        "SELECT created_at, status FROM flags WHERE guild_id=? AND status<>'conflict' AND created_at>?", g.id, ago(days))]


def raid(bot, g):
    """Режим рейда: (значение, цвет, пояснение)."""
    sec = bot.get_cog("Security")
    if sec is None or not sec.raid_active(g):
        return "выключен", GREEN, "вход обычный"
    until = int(bot.db.gget(g, "raid:until") or 0)
    return "включён", RED, f"до {clock(until)[0]}" if until else "вход закрыт"


def moderation(bot, g):
    """Канал модерации: нарушения, что ждёт разбора, режим рейда."""
    seen, t = take("нарушения", flags, bot, g), now()
    today, by = t.astimezone(TZ).date(), {}
    for d, _ in seen or []:
        by[d.astimezone(TZ).date()] = by.get(d.astimezone(TZ).date(), 0) + 1
    days = [today - dt.timedelta(days=13 - i) for i in range(14)]
    hours, week = (None if seen is None else sum((t - d).total_seconds() < s for d, _ in seen) for s in (86400, 7 * 86400))
    opened = take("ждут разбора", lambda: [
        (f"{brief(person(g, r['user_id']))}: {plain(r['category'], 40).lower()}", waits(r["created_at"]), RED if late(r["created_at"]) else AMBER)
        for r in bot.db.all("SELECT user_id, category, created_at FROM flags WHERE guild_id=? AND status='open' ORDER BY id DESC", g.id)])
    return {"title": "Модерация", "icon": "shield", "sub": "Что бот заметил в чатах и что ждёт вашего решения", "key": "modqueue",
            "h": tall(lines(opened or [], least=5 if by else 3), True),
            "hint": "Решение — кнопками под карточкой сообщения",
            "tiles": [("За сутки", num(hours), AMBER if hours else GREEN, "нарушений"), ("За неделю", num(week), None, "нарушений"),
                      ("Ждут разбора", num(None if opened is None else len(opened)), AMBER if opened else GREEN, "без решения"),
                      ("Режим рейда", *take("режим рейда", raid, bot, g, default=(NO, None, None)))],
            "blocks": [{"kind": "chart", "title": "Нарушения за 14 дней", "items": [(f"{d:%d.%m}", by.get(d, 0)) for d in days], "color": AMBER,
                        "empty": "Две недели тишины"},
                       {"title": "Ждут разбора", "items": opened or [], "empty": "Всё разобрано" if opened is not None else "Не посчиталось"}]}


def garage(bot, g):
    """Автопарк: у кого какая машина и что с ними делали."""
    db, gid = bot.db, g.id
    cars = take("машины", db.all, "SELECT * FROM vehicles WHERE guild_id=? AND status<>'gone' ORDER BY status DESC, model, id", gid)
    n = None if cars is None else {"all": len(cars), "fix": sum(v["status"] == "repair" for v in cars), "free": sum(not v["user_id"] for v in cars)}
    rows = [(plain(v["model"], 40) + (f" · {plain(v['plate'], 12)}" if v["plate"] else ""), "в ремонте" if v["status"] == "repair" else
             person(g, v["user_id"]) if v["user_id"] else "общая", AMBER if v["status"] == "repair" else None if v["user_id"] else GREEN)
            for v in cars or []]
    log_ = take("история машин", lambda: [
        (named(g, re.sub(r"№\d+ | \[[^\]]*\]", "", str(r["details"] or ""))), f"{dt.datetime.fromtimestamp(r['ts'], TZ):%d.%m}")
        for r in db.all("SELECT details, ts FROM vehicle_log WHERE guild_id=? ORDER BY id DESC LIMIT 8", gid)], default=[])
    size = lines(rows, log_[:5], most=8)
    return {"title": "Автопарк семьи", "icon": "car", "sub": "Чья машина, что в ремонте и кто что менял", "key": "garage",
            "h": tall(size),
            "hint": "Полный список — кнопка «Машины семьи»",
            "tiles": [("Машин", num(n and n["all"])), ("В строю", num(n and n["all"] - n["fix"]), GREEN if n and n["all"] > n["fix"] else None),
                      ("В ремонте", num(n and n["fix"]), AMBER if n and n["fix"] else None), ("Общих", num(n and n["free"]))],
            "blocks": [{"title": "Машины", "items": rows, "empty": "Пока ни одной машины" if cars is not None else "Не посчиталось"},
                       {"title": "Последнее", "items": log_[:size], "empty": "Истории пока нет"}]}


RELATION = {"war": RED, "tension": AMBER, "ally": GREEN, "pact": GREEN, "neutral": None}


def diplomacy(bot, g):
    """Дипломатия: отношения с семьями, договоры, открытые переговоры."""
    db, gid, order = bot.db, g.id, list(RELATION)
    rel = take("отношения", lambda: sorted(
        ((r["family"], r["status"]) for r in db.all("SELECT family, status FROM relations WHERE guild_id=?", gid) if r["status"] in RELATION),
        key=lambda x: (order.index(x[1]), x[0].lower())))
    deals = take("договоры", db.all, "SELECT title, family, until FROM treaties WHERE guild_id=? AND active=1 AND (until IS NULL OR until>?) "
                 "ORDER BY until IS NULL, until", gid, now_iso())
    talks = take("переговоры", lambda: sum(g.get_channel(r["channel_id"]) is not None for r in db.all(
        "SELECT channel_id FROM negotiations WHERE guild_id=? AND status='open'", gid)))
    soon = (now() + dt.timedelta(days=3)).isoformat()
    friends, wars = (None if rel is None else sum(s in kinds for _, s in rel) for kinds in (("ally", "pact"), ("war",)))
    signed = [(f"{brief(plain(t['family'], 40))}: {plain(t['title'], 50)}", f"до {day(t['until'])}" if t["until"] else "бессрочно",
               AMBER if t["until"] and t["until"] < soon else None) for t in deals or []]
    return {"title": "Дипломатия", "icon": "diplo", "sub": "Кто нам друг, кто враг и что подписано", "key": "diplo",
            "h": tall(lines(rel or [], deals or [], most=8)),
            "hint": "Протоколы переговоров приходят сюда сами",
            "tiles": [("Союзников", num(friends), GREEN if friends else None), ("Войн", num(wars), RED if wars else GREEN),
                      ("Договоров", num(None if deals is None else len(deals))), ("Переговоров", num(talks), AMBER if talks else None)],
            "blocks": [{"title": "Отношения", "items": [(plain(f, 40), config.RELATIONS[s][1], RELATION[s]) for f, s in rel or []],
                        "empty": "Официальных отношений пока нет"},
                       {"title": "Договоры", "items": signed, "empty": "Действующих договоров нет"}]}


def held(db, gid, kind, fid):
    """«2 из 12»: сколько точек за нами."""
    r = db.one("SELECT COUNT(*) n, SUM(family_id=?) our FROM game_zones WHERE guild_id=? AND kind=?", fid or -1, gid, kind)
    return f"{r['our'] or 0} из {r['n']}" if r["n"] else NO


def game(bot, g):
    """События игры: место семьи, точки, кто поднялся и что отбили. Источник данных в подписи — условие API игры."""
    db, gid = bot.db, g.id
    fid = take("наша семья в игре", ga.our, db, gid)
    top = take("рейтинг", db.all, "SELECT * FROM game_rating WHERE guild_id=? AND period='week' ORDER BY place", gid, default=[])
    our = next((r for r in top if fid and r["family_id"] == fid), None)
    was = our["prev"] if our and our["prev"] != our["place"] else None
    best = [r for r in top[:5] if r is not our][:4 if our else 5]
    table = [(f"{r['place']}. {plain(r['name'], 30)}", NO if r["influence"] is None else short(r["influence"]), GOLD if r is our else None)
             for r in sorted([*best, our] if our else best, key=lambda r: r["place"])]
    moves = take("перемены на точках", lambda: [
        (f"{ga.ZONES[r['kind']][2]} №{r['zone']}: {plain(r['old'], 20) or 'ничья'} » {plain(r['new'], 20) or 'ничья'}",
         f"{dt.datetime.fromtimestamp(r['ts'], TZ):%d.%m}", GREEN if fid and r["new_id"] == fid else RED if fid and r["old_id"] == fid else None)
        for r in db.all("SELECT * FROM game_zone_log WHERE guild_id=? ORDER BY id DESC LIMIT 5", gid)], default=[])
    shut = take("загрузка рейтинга", db.one, "SELECT err FROM game_sync WHERE guild_id=? AND what='rating:week'", gid)
    return {"title": "События игры", "icon": "stats", "key": "game", "h": tall(lines(table, moves), True),
            "sub": "Рейтинг семей, ПСН и зоны каптов" if fid else "Выберите свою семью на сайте бота, вкладка «Игра»",
            "hint": plain(ga.source(db, gid).replace("-#", ""), 80),
            "tiles": [("Мы в рейтинге", f"№{our['place']}" if our else "нет" if top and fid else NO, GREEN if was and was > our["place"] else
                       RED if was else GOLD if our else None, f"было №{was}" if was else "за неделю"),
                      ("Влияние", short(our["influence"]) if our and our["influence"] is not None else NO, None, "за неделю"),
                      *((title, take(title, held, db, gid, kind, fid, default=NO), None, "за нами")
                        for title, kind in (("ПСН", "multipurpose"), ("Зоны каптов", "captures")))],
            "blocks": [{"title": "Рейтинг за неделю", "items": table,
                        "empty": "Игра не отдаёт рейтинг" if shut and shut["err"] else "Рейтинг ещё не загрузился"},
                       {"title": "Кто что забрал", "items": moves, "k": 1.2, "empty": "Точки пока не меняли хозяев"}]}


# ─────────────── чёрный список ───────────────
def listed(db, gid):
    """Действующие записи ЧС (срок не вышел), новые первыми."""
    return db.all("SELECT * FROM blacklist WHERE guild_id=? AND active=1 AND (until IS NULL OR until>?) ORDER BY id DESC", gid, now_iso())


def black_who(g, r):
    """Кто в записи ЧС: ник, иначе имя на сервере, иначе Static ID."""
    who = plain(r["nick"], 30) or (person(g, r["discord_id"], f"Discord {r['discord_id']}") if r["discord_id"] else "")
    return " · ".join(x for x in (who, r["static_id"] and f"ID {plain(r['static_id'], 12)}") if x) or f"запись №{r['id']}"


def black(bot, g):
    """Панель чёрного списка (рисунок — panelart.black)."""
    rows, since = listed(bot.db, g.id), ago(30)
    return {"total": len(rows), "forever": sum(not r["until"] for r in rows), "temp": sum(bool(r["until"]) for r in rows),
            "month": sum((r["created_at"] or "") > since for r in rows),
            "rows": [(black_who(g, r), plain(r["reason"], 80) or "без причины", f"до {day(r['until'])}" if r["until"] else "навсегда")
                     for r in rows[:10]]}
