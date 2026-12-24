# -*- coding: utf-8 -*-
"""Приветствие на сайте: «Добрый вечер, Даша 👋» + шуточный подкол в характере Швейцара по РЕАЛЬНЫМ цифрам
человека (войс, сообщения, с кем сидит, выговоры, штрафы, отношение Швейцара) + сводка недели. Без ИИ —
мгновенно и бесплатно; фраза меняется раз в день (seed — день + человек)."""
import datetime as dt
import random
import time

from . import stats

MSK = dt.timezone(dt.timedelta(hours=3))


def part_of_day(now=None):
    h = dt.datetime.fromtimestamp(now or time.time(), MSK).hour
    if 5 <= h < 12:
        return "Доброе утро"
    if 12 <= h < 17:
        return "Добрый день"
    if 17 <= h < 23:
        return "Добрый вечер"
    return "Доброй ночи"


def night_part(a, b):
    """Сколько секунд отрезка a–b пришлось на ночь (00:00–06:00 МСК)."""
    out, day = 0, (int(a) + 10800) // 86400 * 86400 - 10800  # полночь МСК дня, в котором отрезок начался
    while day < b:
        out += max(0, min(b, day + 6 * 3600) - max(a, day))
        day += 86400
    return out


def facts(bot, g, uid, now=None):
    """Цифры человека за 7 дней — только из базы."""
    now = int(now or time.time())
    frm = now - 7 * 86400
    db = bot.db
    live = stats.live_sessions(bot, g, frm, now)
    tot = stats.totals(db, g.id, frm, now, extra=live)
    me = tot.get(uid, {"voice": 0, "msgs": 0, "days": 0})
    fam = [m.id for m in bot.family_members(g)] or list(tot)
    order = sorted(fam, key=lambda u: -tot.get(u, {}).get("voice", 0))
    place = order.index(uid) + 1 if uid in order and me["voice"] else None
    buddy = stats.together(db, g.id, uid, frm, now, extra=live)[:1]
    try:
        warns = db.one("SELECT COUNT(*) n FROM warns WHERE guild_id=? AND user_id=? AND active=1", g.id, uid)["n"]
    except Exception:  # noqa: BLE001
        warns = 0
    try:
        fine = db.one("SELECT COALESCE(SUM(amount),0) s FROM fines WHERE guild_id=? AND user_id=? AND paid=0",
                      g.id, uid)["s"]
    except Exception:  # noqa: BLE001
        fine = 0
    try:
        r = db.one("SELECT score FROM persona WHERE guild_id=? AND user_id=?", g.id, uid)
        score = int(r["score"]) if r else 0
    except Exception:  # noqa: BLE001
        score = 0
    night = sum(night_part(max(s_["start"], frm), min(s_["end"], now))
                for s_ in stats.sessions(db, g.id, frm, now, uid=uid, extra=live))
    return {"voice": me["voice"], "msgs": me["msgs"], "days": me["days"], "place": place, "of": len(order),
            "buddy": buddy[0] if buddy else None, "warns": warns, "fine": fine, "score": score,
            "night": night}


def jabs(f, name_of, owner=False):
    """Подколы по цифрам — от самых метких к общим."""
    h = stats.hours(f["voice"])
    out = []
    if owner:
        out.append("Хозяин пожаловал. Всё работает… ну, почти всё. Не проверяй журнал ошибок.")
    if f["fine"]:
        from .parse import fmt_amount
        out.append(f"За тобой висит неоплаченный штраф на {fmt_amount(f['fine'])}. Швейцар всё помнит 👀")
    if f["warns"]:
        out.append(f"Активных выговоров: {f['warns']}. Коллекционируешь или просто нравится внимание?")
    if f["place"] == 1 and f["voice"] >= 3600:
        out.append(random.choice([f"{h} в войсе за неделю — больше всех в семье. Тебе там прописку ещё не выдали?",
                                  "Король войса этой недели. Трава снаружи по тебе скучает 🌱"]))
    elif f["voice"] >= 20 * 3600:
        out.append(f"{h} в войсе за неделю. Это уже не хобби, это вторая работа.")
    if f["voice"] == 0:
        out.append(random.choice(["За неделю ни минуты в войсе. Мы уже думали подавать в розыск.",
                                  "0 минут в войсе за неделю. Микрофон хоть живой? Или ты?"]))
    if f["night"] >= 3 * 3600:
        out.append("Сова: ночью тебя в войсе застать проще, чем днём. Спать — это тоже активность, если что.")
    if f["msgs"] >= 300:
        out.append(f"{f['msgs']} сообщений за неделю. Клавиатура просит пощады.")
    elif f["msgs"] == 0 and f["voice"] > 0:
        out.append("Говоришь — да, пишешь — ноль. Чат обиделся.")
    if f["buddy"] and f["buddy"][1] >= 1800:
        out.append(f"Чаще всего ты сидишь в войсе с {name_of(f['buddy'][0])} ({stats.hours(f['buddy'][1])}). "
                   "Мы ничего не подозреваем. Почти.")
    if f["score"] <= -20:
        out.append("Швейцар на тебя всё ещё в обиде. Подумай над своим поведением.")
    elif f["score"] >= 40:
        out.append("Ты у Швейцара в любимчиках. Только не зазнавайся.")
    if not out:
        out.append(random.choice(["Неделя у тебя ровная: ни подвигов, ни косяков. Подозрительно спокойно.",
                                  "Всё чинно и благородно. Швейцар одобряет. Пока что.",
                                  "Ничего криминального за неделю. Скучно, но похвально."]))
    return out


def greeting(bot, g, uid, name, owner=False, now=None, f=None):
    """→ {"hello", "jab", "chips": [(подпись, значение)]} для шапки сайта. f — уже посчитанные facts()."""
    now = now or time.time()
    try:
        f = f or facts(bot, g, uid, now)
    except Exception:  # noqa: BLE001 — приветствие не должно ломать страницу
        f = None

    def name_of(u):
        m = g.get_member(int(u))
        return m.display_name if m else "кем-то"
    rnd = random.Random(f"{dt.datetime.fromtimestamp(now, MSK):%Y-%m-%d}:{uid}")
    state = random.getstate()
    random.seed(rnd.random())
    try:
        lines = jabs(f, name_of, owner) if f else ["Рад видеть. Цифры подтянутся чуть позже."]
    finally:
        random.setstate(state)
    jab = lines[0] if len(lines) == 1 else lines[rnd.randrange(min(2, len(lines)))]
    chips = []
    if f:
        chips = [("🎙 Войс за неделю", stats.hours(f["voice"])),
                 ("🏆 Место в семье", f"#{f['place']} из {f['of']}" if f["place"] else "—"),
                 ("💬 Сообщений", f["msgs"]), ("📅 Активных дней", f"{f['days']} из 7")]
        if f["buddy"]:
            chips.append(("🤝 Чаще всего с", name_of(f["buddy"][0])))
    return {"hello": f"{part_of_day(now)}, {name}", "jab": jab, "chips": chips}


def badges(f):
    """Значки за неделю по цифрам (для профиля): [(эмодзи, название, за что)]."""
    if not f:
        return []
    out = []
    if f["place"] == 1 and f["voice"] >= 3600:
        out.append(("👑", "Король войса", "Больше всех в войсе за неделю"))
    elif f["place"] and f["place"] <= 3 and f["voice"] >= 3600:
        out.append(("🏅", "Тройка лидеров", f"#{f['place']} по войсу за неделю"))
    if f["voice"] >= 20 * 3600:
        out.append(("🏠", "Живёт в войсе", "20+ часов за неделю"))
    if f["night"] >= 3 * 3600:
        out.append(("🦉", "Сова", "3+ часа в войсе с полуночи до 6 утра"))
    if f["msgs"] >= 300:
        out.append(("🗣", "Болтун", "300+ сообщений за неделю"))
    elif f["msgs"] >= 100:
        out.append(("💬", "На связи", "100+ сообщений за неделю"))
    if f["days"] >= 7:
        out.append(("🔥", "Каждый день", "Был активен все 7 дней"))
    if f["buddy"] and f["buddy"][1] >= 5 * 3600:
        out.append(("🤝", "Неразлучные", "5+ часов в войсе с одним человеком"))
    if not f["warns"] and f["voice"] >= 5 * 3600:
        out.append(("😇", "Святой", "Активен и без выговоров"))
    if f["voice"] == 0 and f["msgs"] == 0:
        out.append(("👻", "Призрак", "Ни слова и ни минуты за неделю"))
    return out
