# -*- coding: utf-8 -*-
"""«Портрет» участника по фактам из базы: активность, споры, нарушения, выговоры, штрафы, с кем сидит.

* `team(bot, g)` — сводка для старшего состава (сайт `/team/<id>`): ярлыки (мотор семьи, пропал, конфликтный,
  спокойный, душа компании…) и короткий совет руководству на каждого. Только цифры базы — ИИ ничего не выдумывает,
  по кнопке он лишь пересказывает ЭТИ цифры (`ai_notes`, кэш `team:ai`).
* `advice_for(bot, g, member)` — личные рекомендации участнику («Мой профиль»)."""
import datetime as dt
import json
import time

from core import stats

DAY = 86400
TAGS = {
    "motor": ("🔥", "Мотор семьи", "много в войсе — на нём держится движ"),
    "talker": ("🗣", "Болтун", "много пишет в чатах"),
    "soul": ("🤝", "Душа компании", "сидит с самыми разными людьми"),
    "calm": ("🕊", "Спокойный", "активен, ни споров, ни нарушений"),
    "spat": ("🟡", "Бывают споры", "один спор или нарушение за месяц"),
    "conflict": ("⚠️", "Конфликтный", "несколько споров/нарушений за месяц или выговоры"),
    "lone": ("🐺", "Одиночка", "в войсе почти всегда один или с одним и тем же"),
    "fading": ("📉", "Сдаёт", "в войсе заметно меньше, чем обычно"),
    "gone": ("😴", "Пропал", "давно не появлялся"),
    "debtor": ("💸", "Должник", "есть неоплаченный штраф"),
    "newbie": ("🆕", "Новичок", "на испытательном сроке"),
    "vacation": ("🌙", "В отпуске", "отдыхает — неактив не считается"),
}
TIPS = {
    "conflict": "поговорите один на один, прежде чем решать; не ставьте старшим над теми, с кем спорит",
    "gone": "напишите в ЛС — может, что-то случилось или пора в отпуск",
    "fading": "спросите, всё ли в порядке: активность падает",
    "motor": "хорошая кандидатура на повышение или организацию сборов",
    "soul": "его можно звать мирить и знакомить новичков",
    "lone": "позовите в общий войс, познакомьте с семьёй",
    "debtor": "напомните про штраф",
    "newbie": "проверьте, есть ли наставник и как идёт чек-лист",
}


def _fmt_h(sec):
    h = sec / 3600
    return f"{h:.1f} ч" if h < 10 else f"{round(h)} ч"


def partners(db, gid, frm, to):
    """{uid: {другие uid, с кем пересекался в одном войсе}} — одним проходом по сессиям."""
    by_ch = {}
    for s in stats.sessions(db, gid, frm, to):
        if s["channel_id"] is not None:
            by_ch.setdefault(s["channel_id"], []).append(s)
    out = {}
    for rows in by_ch.values():
        rows.sort(key=lambda s: s["start"])
        for i, a in enumerate(rows):
            for b in rows[i + 1:]:
                if b["start"] >= a["end"]:
                    break
                if a["user_id"] != b["user_id"] and min(a["end"], b["end"]) - max(a["start"], b["start"]) >= 300:
                    out.setdefault(a["user_id"], set()).add(b["user_id"])
                    out.setdefault(b["user_id"], set()).add(a["user_id"])
    return out


def _count(db, sql, *args):
    try:
        r = db.one(sql, *args)
        return int(r["n"] or 0) if r else 0
    except Exception:  # noqa: BLE001 — таблицы может не быть (модуль не грузился)
        return 0


def facts(bot, g, member, now=None, ctx=None):
    """Цифры по одному человеку. ctx — общие для семьи расчёты (чтобы не считать на каждого заново)."""
    now = int(now or time.time())
    db, gid, uid = bot.db, g.id, member.id
    ctx = ctx if ctx is not None else context(bot, g, now)
    w, m = ctx["week"].get(uid, {}), ctx["month"].get(uid, {})
    since = dt.datetime.fromtimestamp(now - 30 * DAY, dt.timezone.utc).replace(tzinfo=None).isoformat()
    f = {
        "voice7": w.get("voice", 0), "msgs7": w.get("msgs", 0), "days7": w.get("days", 0),
        "voice30": m.get("voice", 0), "msgs30": m.get("msgs", 0), "last": max(w.get("last", 0), m.get("last", 0)),
        "partners": len(ctx["partners"].get(uid, ())),
        "warns": _count(db, "SELECT COUNT(*) n FROM warns WHERE guild_id=? AND user_id=? AND active=1", gid, uid),
        "fines": _count(db, "SELECT COUNT(*) n FROM fines WHERE guild_id=? AND user_id=? AND paid=0", gid, uid),
        "violations": _count(db, "SELECT COUNT(*) n FROM flags WHERE guild_id=? AND user_id=? AND status<>'conflict' "
                                 "AND created_at>=?", gid, uid, since),
        "conflicts": _count(db, "SELECT COUNT(*) n FROM flags WHERE guild_id=? AND user_id=? AND status='conflict' "
                                "AND created_at>=?", gid, uid, since),
        "persona": _count(db, "SELECT score n FROM persona WHERE guild_id=? AND user_id=?", gid, uid),
    }
    vac, new = bot.role(g, "vacation"), bot.role(g, "newbie")
    f["vacation"] = bool(vac and vac in member.roles)
    f["newbie"] = bool(new and new in member.roles)
    if getattr(member, "voice", None) and getattr(member.voice, "channel", None):
        f["last"] = now
    try:  # не только войс: кто каждый день пишет в чат, тот не пропал
        from core.people import last_seen
        d = last_seen(bot, g, member)
        f["last"] = max(f["last"], int(d.timestamp()) if d else 0)
    except Exception:  # noqa: BLE001
        pass
    return f


def context(bot, g, now=None):
    now = int(now or time.time())
    live = stats.live_sessions(bot, g, now - 30 * DAY, now)
    week = stats.totals(bot.db, g.id, now - 7 * DAY, now, extra=live)
    month = stats.totals(bot.db, g.id, now - 30 * DAY, now, extra=live)
    v = sorted((d["voice"] for d in week.values() if d["voice"] > 0), reverse=True)
    ms = sorted((d["msgs"] for d in week.values() if d["msgs"] > 0), reverse=True)
    return {"week": week, "month": month, "partners": partners(bot.db, g.id, now - 30 * DAY, now),
            "v_top": v[max(0, len(v) // 5 - 1)] if v else 0, "m_top": ms[max(0, len(ms) // 5 - 1)] if ms else 0,
            "now": now}


def tags_of(f, ctx):
    now = ctx["now"]
    out = []
    if f["vacation"]:
        out.append("vacation")
    if f["newbie"]:
        out.append("newbie")
    if f["voice7"] >= max(5 * 3600, ctx["v_top"]):
        out.append("motor")
    if f["msgs7"] >= max(50, ctx["m_top"]):
        out.append("talker")
    if f["partners"] >= 8:
        out.append("soul")
    bad = f["conflicts"] + f["violations"]
    if bad >= 2 or f["warns"] >= 2:
        out.append("conflict")
    elif bad == 1 or f["warns"] == 1:
        out.append("spat")
    elif f["days7"] >= 3:
        out.append("calm")
    if f["voice30"] >= 3 * 3600 and f["partners"] <= 1:
        out.append("lone")
    if f["voice30"] >= 5 * 3600 and f["voice7"] < 0.3 * f["voice30"] / 4.3 and not f["vacation"]:
        out.append("fading")
    if not f["vacation"] and (not f["last"] or now - f["last"] >= 5 * DAY):
        out.append("gone")
    if f["fines"]:
        out.append("debtor")
    return out


def line(f):
    parts = [f"войс 7 дн: {_fmt_h(f['voice7'])}", f"сообщений: {f['msgs7']}", f"дней актива: {f['days7']}"]
    if f["partners"]:
        parts.append(f"сидел с {f['partners']} людьми за месяц")
    for k, t in (("conflicts", "споров"), ("violations", "нарушений"), ("warns", "выговоров"), ("fines", "штрафов")):
        if f[k]:
            parts.append(f"{t}: {f[k]}")
    return " · ".join(parts)


def team(bot, g, now=None):
    """[(member, facts, tags, tip)] — все из семьи, проблемные сверху."""
    ctx = context(bot, g, now)
    rows = []
    for m in bot.family_members(g):
        f = facts(bot, g, m, ctx["now"], ctx)
        t = tags_of(f, ctx)
        tip = "; ".join(TIPS[x] for x in t if x in TIPS)[:240]
        rows.append((m, f, t, tip))
    weight = {"conflict": 0, "gone": 1, "fading": 2, "debtor": 3, "spat": 4, "newbie": 5}
    rows.sort(key=lambda r: (min([weight.get(x, 9) for x in r[2]] or [9]), -r[1]["voice7"]))
    return rows


def advice_for(bot, g, member, now=None):
    """Личные рекомендации участнику: [(иконка, текст)]."""
    ctx = context(bot, g, now)
    f = facts(bot, g, member, ctx["now"], ctx)
    out = []
    if f["warns"]:
        out.append(("⚖️", f"У тебя активных выговоров: {f['warns']}. Ещё немного — и разговор будет серьёзный. "
                          "Пару недель без нарушений — и они сгорят."))
    if f["fines"]:
        out.append(("💸", f"Неоплаченных штрафов: {f['fines']}. Закрой их у казначея — Швейцар напоминать не устанет."))
    if f["conflicts"] >= 2:
        out.append(("🧊", "За месяц ты несколько раз ввязывался в споры. Остынь — руководство это видит."))
    try:
        r = bot.db.one("SELECT due_at, checklist FROM mentorships WHERE guild_id=? AND newbie_id=? AND status='active' "
                       "ORDER BY id DESC LIMIT 1", g.id, member.id)
    except Exception:  # noqa: BLE001
        r = None
    if r:
        left = ""
        try:
            due = dt.datetime.fromisoformat(r["due_at"])
            days = (due.replace(tzinfo=None) - dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)).days
            left = f" Осталось дней: {max(0, days)}."
        except (TypeError, ValueError):
            pass
        undone = 0
        try:
            undone = sum(1 for x in json.loads(r["checklist"] or "[]") if isinstance(x, dict) and not x.get("done"))
        except ValueError:
            pass
        out.append(("🎓", f"Испытательный срок идёт.{left}" + (f" Не выполнено пунктов чек-листа: {undone} — "
                                                               "спроси наставника." if undone else "")))
    if not f["vacation"] and f["last"] and ctx["now"] - f["last"] >= 5 * DAY:
        out.append(("😴", "Тебя давно не было. Уезжаешь — оформи отпуск, чтобы не попасть в неактив."))
    try:
        if bot.feature(g, "jobs") and not bot.db.one("SELECT 1 FROM member_jobs WHERE guild_id=? AND user_id=?",
                                                    g.id, member.id):
            out.append(("💼", "Ты не отметил, где работаешь в игре — канал «кто где работает», одна кнопка."))
    except Exception:  # noqa: BLE001
        pass
    if f["persona"] <= -30:
        out.append(("🎩", "Швейцар на тебя обижен. Пообщайся с ним по-человечески — он отходчивый. Почти."))
    t = tags_of(f, ctx)
    if "motor" in t:
        out.append(("🔥", "Ты среди самых активных в войсе на этой неделе. Руководство это видит — так держать."))
    if "lone" in t:
        out.append(("🤝", "Ты часто сидишь в войсе один. Заходи в общий — там веселее."))
    if not out:
        out.append(("✅", "Всё чисто: ни выговоров, ни долгов. Швейцар доволен (не говори ему, что я сказал)."))
    return out


# ---------- ИИ: пересказ цифр для руководства ----------
SYSTEM = ("Ты помощник руководства RP-семьи. Тебе дают людей с ЯРЛЫКАМИ и ЦИФРАМИ из базы. Для каждого напиши 1 "
          "короткое предложение, что учесть руководству (кому что поручить, за кем присмотреть). Строго по данным, "
          "ничего не выдумывай, без оскорблений. И 2-3 общих совета по составу.")


async def ai_notes(bot, g, rows):
    ai = bot.ai_for(g)
    if not getattr(ai, "on", False) or not rows:
        return None
    lines = [f"{m.id} | {m.display_name} | " + ", ".join(TAGS[t][1] for t in tags) + f" | {line(f)}"
             for m, f, tags, _ in rows[:60]]
    try:
        data = await ai.ask_json(SYSTEM, "Люди (id | имя | ярлыки | цифры):\n" + "\n".join(lines) +
                                 '\n\nВерни JSON {"people":[{"id":"…","note":"…"}],"advice":["…"]}', max_tokens=2500)
    except Exception:  # noqa: BLE001
        return None
    ids = {str(m.id) for m, *_ in rows}
    out = {"people": {}, "advice": [], "ts": int(time.time())}
    if isinstance(data, dict):
        for x in data.get("people") or []:
            if isinstance(x, dict) and str(x.get("id")) in ids and x.get("note"):
                out["people"][str(x["id"])] = str(x["note"])[:220]
        out["advice"] = [str(a)[:300] for a in (data.get("advice") or []) if isinstance(a, str)][:4]
    bot.db.gset(g.id, "team:ai", json.dumps(out, ensure_ascii=False))
    return out
