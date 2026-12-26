# -*- coding: utf-8 -*-
"""Действия бота из Claude владельца (подмешано в core/webmcp): Claude готовит — выполняет только кнопка «Выполнить» в личке Discord.

Путь один: actions (что умею) → prepare (проверить и прислать карточку) → кнопка → Assistant.run → action_status (чем кончилось).
Что держит бот, а не модель:
  • prepare ничего не выполняет; проверки те же, что у Швейцара по шагам (steps.check), непонятное — отказ словами, без карточки;
  • имена, войсы, время превращаются в точные id и даты ещё до карточки (freeze): кнопка сработает ровно над тем, что показано;
  • нажать может только хозяин ключа. Номер карточки сам по себе ничего не открывает — в кнопке ещё случайная метка (nonce);
  • строку очереди занимает условный UPDATE до первого await, поэтому второе нажатие ничего не делает;
  • перед выполнением всё проверяется заново (changed): владелец ли, права, модули, люди на месте, та же ли картина. И не один раз, а перед
    каждым пунктом: первое дело карточки могло изменить то, что показано у второго. Разошлось — дальше не делаем;
  • в копии базы карточек нет, из старой копии они не оживают (cogs/daily.drop_jobs).
Тексты действий в журнал бота не пишем."""
import contextvars
import json
import logging
import re
import secrets
import time
import traceback
import types
import unicodedata

import discord

from . import config, listed, rooms, steps, toolbox
from .botcore import MAIL_MAX, ONLY_USERS, norm_nick, present
from .companytalk import rest_sec
from .parse import MSK, fmt_amount, is_zero, parse_amount, parse_period, parse_when

log = logging.getLogger("family-bot.mcpactions")

KEY: contextvars.ContextVar = contextvars.ContextVar("mcp_key", default=None)  # отпечаток ключа, с которым пришёл этот запрос (core/webmcp.mcp_answer)
READY = True    # замок: False — действий нет ни у Claude, ни на сайте, ждущие карточки не выполнить
ACTS = ("actions", "prepare", "action_status")
ACT = "web:mcp_act"   # «0» — готовить действия нельзя; нет ключа — можно
TTL = 30 * 60         # столько карточка ждёт кнопку
WAITING, PER_DAY = 3, 20
BATCH = 8             # действий в одном вызове prepare
KEEP_DAYS = 14        # потом карточка стирается: внутри тексты и имена людей
PART, PARTS = 3900, 5  # знаков в одном сообщении карточки и сколько сообщений
SHOW = 5
SCHEMA = """CREATE TABLE IF NOT EXISTS mcp_jobs(
 id INTEGER PRIMARY KEY AUTOINCREMENT, nonce TEXT NOT NULL, user_id INTEGER NOT NULL, guild_id INTEGER NOT NULL,
 plan TEXT NOT NULL, shown TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'wait', result TEXT,
 created INTEGER NOT NULL, until INTEGER NOT NULL, done INTEGER)"""
STATE = {"wait": "⏳ ждёт кнопки", "run": "⚙️ выполняется", "done": "✅ сделано", "part": "⚠️ сделано не всё", "fail": "❌ не вышло",
         "refused": "⛔ не выполнено: проверка перед выполнением не прошла", "cancel": "✖️ отменено", "old": "⌛ истекло, не выполнено",
         "lost": "❌ карточка не дошла, не выполнено",
         "broken": "❓ бот перезапустился во время выполнения: часть могла быть сделана — проверь журнал действий на сервере"}

HERE = "это работает только в самом канале Discord — отсюда не могу. Пусть владелец попросит бота прямо там."
NOT_HERE = {"purge": HERE, "slowmode": HERE, "poll": HERE,
            "image_edit": "картинку сюда не приложить — пусть владелец пришлёт её боту в Discord.",
            "undo": "отменить последнее владелец может сам: написать боту «отмени» в течение 10 минут."}
# раздел → с какого действия он начинается (порядок — как в toolbox.TOOLS): новое действие попадает в свой раздел само
TOPICS = {"self": ("Для самого владельца", "remind"), "voice": ("Войс и музыка", "music_play"), "messages": ("Сообщения и сборы", "gather"),
          "staff": ("Кадры и наказания", "accept"), "treasury": ("Казна", "treasury_in"), "other": ("Автопарк, дипломатия, дела, бот", "car_add")}
# длиннее бот молча обрежет при выполнении — лучше сказать сразу
LONG = {("announce", "text"): 3500, ("dm", "text"): 1500, ("ask_yesno", "text"): 1500, ("chronicle", "text"): 800, ("say", "text"): 400,
        ("vacation", "reason"): 200, ("vacation", "until"): 60, ("car_add", "model"): 60, ("car_add", "note"): 200, ("car_status", "note"): 200,
        ("car_remove", "reason"): 200, ("relation_set", "family"): 60, ("case_add", "defendant"): 120, ("case_add", "applicant"): 100,
        ("case_add", "case_no"): 20, "plate": 12, "static": 10,
        ("alarm", "text"): 300, ("remind", "text"): 300, ("invite", "text"): 200, ("ask_voice", "question"): 400, "title": 200, "what": 200,
        "when": 100, "where": 100, "query": 200, "nick": 32, "reason": 300, "text": 1000}
MONEY_WHY = 80
# эти поля строка действия (Assistant.describe) называет сама и целиком; остальные идут под ней отдельными строками. Новое поле без записи
# здесь на карточке всё равно видно, а лишняя запись его спрячет — тест перебирает все поля всех действий
TOLD = {"vacation": "days until reason", "contract_take": "contract", "contract_done": "contract", "company_set": "xp",
        "company_rest": "contract minutes at", "music_volume": "percent", "say": "to to_name all", "ask_voice": "report_to report_to_name",
        "move": "source to to_name", "disconnect": "source", "voice_mute": "source", "voice_unmute": "source", "protocol": "on",
        "gather": "what when where", "announce": "title voice at", "dm": "source filter", "ask_yesno": "group filter", "rank": "rank",
        "post": "post add", "promote_newbies": "only_active", "mentor_assign": "mentor", "warn": "reason fine", "mute": "minutes reason",
        "nick": "nick", "expel": "reason", "bl_add": "reason days", "raid": "on", "treasury_in": "amount reason", "treasury_out": "amount reason",
        "treasury_due": "amount", "dues_set": "amount period", "salary_pay": "amount reason", "salary_role": "role amount reason",
        "salary_ranks": "reason", "salary_rate_set": "role amount", "fine_add": "amount reason", "fine_paid": "id", "car_add": "model plate",
        "car_give": "plate model", "car_status": "plate model status cost", "car_remove": "plate model reason", "relation_set": "family status",
        "case_add": "kind defendant static applicant"}
PEOPLE = {"users", "user", "names"}  # поимённо — строкой «Люди»
TEXTS = ("text", "question")         # длинный текст — отдельным блоком, целиком
BLANK = {*TEXTS, "query", "reason", "summary", "url", "nick"}  # чего нет в TOLD, строка действия не повторяет
# здесь людей может быть несколько; остальные действия бот делает с одним (listed.SINGLE до карточки уже разложен по людям)
MANY_PEOPLE = {"dm", "ask_yesno", "move", "disconnect", "voice_mute", "voice_unmute", "mute", "unmute", "salary_pay"}
# второй раз над тем же человеком на одной карточке: строка про второе дело описывала бы то, чего к нему уже нет
ONCE = {"rank", "nick", "vacation", "vacation_end", "mentor_assign", "unwarn", "bl_add", "accept", "fine_paid", "treasury_due", "mute", "unmute"}
# выплата «по ставкам» и «всем с ролью» стоит после такого дела — получили бы не те и не столько, как на карточке
PAYDAY = {"salary_ranks", "salary_role"}
MOVES = {"salary_rate_set", "rank", "accept", "promote_newbies", "vacation", "vacation_end", "expel", "bl_add", "kick", "ban", "post"}
RANKED = {"rank", "expel", "accept", "promote_newbies", "bl_add"}  # меняют ранг, и строка их от него зависит: второе такое дело описало бы уже прошлый
LAST = {"nick", "accept", "kick", "ban"}                 # после них у человека другое имя или его уже нет: над ним они — последнее дело
VALUES = {"due": "взнос", "fine": "штраф", "lock": "закрыть", "unlock": "открыть", "hide": "скрыть", "show": "показать", "limit": "лимит людей",
          "name": "переименовать", True: "да", False: "нет"}
WORDS = {"minutes": "минут", "days": "дней", "until": "до", "reason": "причина", "nick": "ник", "static": "Static ID", "note": "заметка",
         "where": "где", "when": "когда", "at": "когда", "title": "заголовок", "fine": "штраф", "amount": "сумма", "cost": "цена", "op": "что сделать",
         "value": "значение", "what": "что", "query": "что", "question": "вопрос", "summary": "суть", "case_no": "номер дела", "url": "ссылка",
         "section": "куда подано", "min_days": "срок, дней", "percent": "громкость", "hours": "часов", "group": "кому"}


class Say(Exception):
    """Инструмент не смог ответить — понятная причина для Claude."""


# ---------- общее с core/webmcp ----------
def scrub(text):
    """Последний рубеж: ключ или ссылку входа могли прислать в чат или занести в текст ошибки сами люди."""
    from cogs.errorwatch import SECRETS
    for rx, sub in SECRETS:
        if sub != "<id>":
            text = rx.sub(sub, text)
    text = re.sub(r"\bshvc?_[\w-]{20,}", "<ключ бота>", text)
    return re.sub(r"(/magic\?t=|/verify/)[\w.%=-]{8,}", r"\1<скрыто>", text)


def place(e):
    """Где сломалось — без текста ошибки."""
    tb = traceback.extract_tb(e.__traceback__)
    return f"{type(e).__name__} в " + (f"{tb[-1].name}, строка {tb[-1].lineno}" if tb else "?")


def ensure(db):
    db.c.execute(SCHEMA)
    db.q("UPDATE mcp_jobs SET status='broken' WHERE status='run'")  # бот перезапустился посреди дела: второй раз не начинаем
    prune(db)


def prune(db):
    """Старые карточки — вон: внутри тексты и имена. Зовут запуск бота, суточная уборка (cogs/journal) и каждая новая карточка."""
    db.q("DELETE FROM mcp_jobs WHERE created<?", int(time.time()) - KEEP_DAYS * 86400)


def state(r):
    return "old" if r["status"] == "wait" and r["until"] <= time.time() else r["status"]


# ---------- какие действия есть ----------
def section(name):
    """Раздел действия."""
    starts, now_ = {first: key for key, (_, first) in TOPICS.items()}, "self"
    for t in toolbox.TOOLS:
        now_ = starts.get(t, now_)
        if t == name:
            break
    return now_


def is_read(t):
    from cogs import assistant as base
    return toolbox.TOOLS[t].reads or t in base.ASK


def field(name, spec, must):
    """Поле действия одной строкой: обязательное — со звёздочкой."""
    about = [spec["description"]] if spec.get("description") else []
    if name in ("users", "names", "filter"):
        about = []  # они общие, описаны один раз
    if "enum" in spec:
        about.append(" | ".join(map(str, spec["enum"])))
    elif spec["type"] == "boolean":
        about.append("true/false")
    elif "minimum" in spec:
        about.append(f"число {spec['minimum']}–{spec['maximum']}")
    return name + ("*" if must else "") + (f" ({'; '.join(about)})" if about else "")


def catalog(have, topic=None):
    """Список действий по разделам — для инструмента actions."""
    out = []
    for key, (title, _) in TOPICS.items():
        rows = [f"• {t.name} — {t.when}" + (" Поля: " + ", ".join(field(k, s, k in t.required) for k, s in t.fields.items()) if t.fields else "")
                for t in toolbox.TOOLS.values() if t.name in have and section(t.name) == key]
        if rows and topic in (None, key):
            out.append(f"{title.upper()} ({key})\n" + "\n".join(rows))
    return "\n\n".join(out)


# ---------- проверить и закрепить ----------
def context(g, me, channel, why):
    """Просьба владельца из лички — в том виде, в каком её ждёт помощник."""
    return types.SimpleNamespace(guild=g, author=me, channel=channel, content=f"Claude владельца, по кнопке. {why}".strip(), mentions=[], id=None,
                                 reference=None, dm=True, attachments=[])


def stamp(when_):
    return f"{when_.astimezone(MSK):%d.%m.%Y %H:%M}"


def idle(cog, ctx, a):
    """Поле, которое бот не станет учитывать (или поймёт не так, как написано): на карточке его не видно, поэтому не берём. → что не так или None."""
    g, t, named = ctx.guild, a["type"], bool(a.get("users") or a.get("user") or a.get("names"))

    def both(*names):
        return f"поля {' и '.join(names)} вместе не работают — оставь одно."
    if named and (k := next((k for k in ("source", "filter", "group") if a.get(k)), None)):
        return both("users/names", k)
    if t == "say" and sum((named, bool(a.get("to") or a.get("to_name")), bool(a.get("all")))) > 1:
        return both("users/names", "to/to_name", "all")
    if a.get("to") and a.get("to_name") and cog.find_voice(g, None, a["to_name"]) != cog.find_voice(g, a["to"]):
        return "to и to_name — разные каналы: оставь одно."
    if t == "vacation" and a.get("days") and a.get("until"):
        return both("days", "until")
    if t == "company_rest" and a.get("at") and a.get("minutes") is not None:
        return both("minutes", "at")
    if t == "room" and a.get("op") in ("limit", "name") and not a.get("value"):
        return "для limit и name нужно value."
    if t == "room" and a.get("op") == "limit" and not re.fullmatch(r"\d{1,2}", str(a["value"]).strip()):
        return "лимит комнаты — целое число от 0 до 99, 0 — без лимита."
    if t == "room" and a.get("op") == "name":
        vr, vc = cog.bot.get_cog("VoiceRooms"), ctx.author.voice.channel if ctx.author.voice else None
        row = vr.row(vc.id) if vr and vc else None
        name, room = " ".join(rooms.bare_name(a["value"]).split()), rooms.bare_name(rooms.full_name("ы" * 200, bool(row and row["private"])))
        if len(name) > len(room):
            return f"название комнаты длиннее {len(room)} знаков — Discord обрежет. Сократи."
    if t == "room" and a.get("op") not in ("limit", "name") and a.get("value"):
        return "value нужно только для limit и name — убери."
    if t == "paid_claim" and a.get("what") == "fine" and a.get("amount"):
        return "сумму оплаты штрафа бот берёт из самого штрафа — убери amount."
    if t == "dues_set" and is_zero(a.get("amount")) and a.get("period"):
        return "взнос отключается целиком — убери period."
    if t == "warn" and a.get("fine") and is_zero(a["fine"]):
        return "штраф 0 — это без штрафа: убери fine."
    if t == "car_status" and a.get("cost") and is_zero(a["cost"]):
        return "ремонт за 0 записывать некуда: убери cost."
    if t in ("car_give", "car_status", "car_remove") and a.get("plate") and a.get("model"):
        car = gar.find(g, a["plate"]) if (gar := cog.bot.get_cog("Garage")) else None
        if car and str(a["model"]).lower() not in car["model"].lower():
            return f"по номеру это «{car['model']}», а не «{a['model']}» — оставь что-то одно."
    return None


def out_of_range(fields, a):
    """Число, которое бот при выполнении молча поправил бы: → что не так или None."""
    for k, spec in fields.items():
        v = a.get(k)
        if spec["type"] == "object" and isinstance(v, dict):
            if bad := out_of_range(spec["properties"], v):
                return bad
        elif "minimum" in spec and isinstance(v, int) and not spec["minimum"] <= v <= spec["maximum"]:
            return f"{k}: можно от {spec['minimum']} до {spec['maximum']}."
    return None


def freeze(cog, ctx, a):
    """Всё, что к нажатию могло бы поменяться само («вся семья», «кто в войсе», «через 2 часа»), — в точные id и даты. → почему нельзя или None."""
    g, t = ctx.guild, a["type"]
    if t == "dm" and a.get("source") == "family" and not a.get("_ids"):
        a["_ids"], a["_group"] = [m.id for m in cog.bot.family_members(g) if not m.bot and m.id != ctx.author.id], "вся семья"
    if a.get("_ids") is not None and t in ("dm", "ask_yesno"):
        a.pop("source", None)
        if len(a["_ids"]) > MAIL_MAX:
            return f"получателей {len(a['_ids'])}, а за раз можно {MAIL_MAX} — раздели по признаку."
    if t in ("move", "disconnect", "voice_mute", "voice_unmute"):
        people = cog.targets(ctx, a)
        if not people:
            return "не понял, о ком речь, или в войсе сейчас никого."
        for k in ("names", "source", "_mixed"):
            a.pop(k, None)
        a["users"], a["user"] = [m.id for m in people], people[0].id
        if t == "move":
            to = cog.find_voice(g, a.get("to"), a.get("to_name"))
            if to is None:
                return "не нашёл такой голосовой канал."
            a["to"], a["to_name"] = to.id, to.name
    if t == "say":
        if (a.get("to") or a.get("to_name")) and cog.find_voice(g, a.get("to"), a.get("to_name")) is None:
            return "не нашёл такой голосовой канал."
        rooms, where = cog.say_channel(g, ctx.author, a)
        if not rooms:
            return where + "."
        if len(rooms) == 1:
            for k in ("users", "user", "names", "all", "to_name", "_mixed"):
                a.pop(k, None)
            a["to"] = rooms[0]
    if t == "ask_voice" and (a.get("report_to") or a.get("report_to_name")):
        nm, to = a.pop("report_to_name", None), a.get("report_to")
        ask = {"type": "dm", "names": [nm]} if nm else None
        if ask and (two := cog.ambiguous(g, ask)):
            return "непонятно, кому ответ: " + " или ".join(f"{m.display_name} (id {m.id})" for m in two[0][1]) + ". Укажи report_to."
        rep = cog.report_target(g, {"report_to_name": nm} if nm else {"report_to": to})
        if rep is None or (to and rep.id != to):
            return "не нашёл, кому прислать ответ, — сверь report_to и report_to_name."
        a["report_to"] = rep.id
    if t == "mentor_assign":
        men, newbie = cog.bot.get_cog("Mentorship"), cog.one(g, a)
        if a.get("mentor") and not g.get_member(a["mentor"]):
            return f"на сервере нет наставника с id {a['mentor']}."
        if not a.get("mentor") and men and newbie:  # свободного выбираем сейчас: на карточке — тот, кто им и станет
            if men.mentor_of(g, newbie):
                return f"у {newbie.display_name} уже есть наставник — скажи, кого назначить вместо него."
            pick = men.pick_mentor(g, newbie.id)
            if pick is None:
                return "свободного наставника нет — назови его сам."
            a["mentor"] = pick.id
    if t == "vacation" and a.get("until") and parse_period(a["until"]) is None:
        return "не понял срок until. Пример: «3 месяца», «15.03.2027», «бессрочно»."
    if t == "car_status" and a.get("cost"):  # не записал бы расход — а на карточке он есть
        tr = cog.bot.get_cog("Treasury")
        if not tr or tr.why_not(g, ctx.author):
            return "расход на ремонт сейчас не записать: казна выключена или закрыта для тебя. Убери cost."
    if t == "invite" and not a.get("text"):
        from cogs.assistant import INVITE_NOTE
        a["text"] = INVITE_NOTE
    if a.get("static") and not str(a["static"]).isdigit():
        return "Static ID — только цифры."
    if t in ("announce", "gather") and not cog.bot.ch(g, "news" if t == "announce" else "gather"):
        return f"у семьи не назначен канал {'объявлений' if t == 'announce' else 'сборов'} — публиковать некуда (сайт → «Каналы»)."
    k = {"announce": "at", "gather": "when"}.get(t, "")
    if a.get(k) and (start := parse_when(a[k])):
        a[k], a["_at"] = stamp(start), int(start.timestamp())
    if t == "company_rest" and a.get("at") and (sec := rest_sec(None, a["at"])):
        a["_at"] = int(time.time()) + sec
    return None


def one_action(cog, ctx, raw, why):
    """Одно действие от Claude → (план, None) или (None, почему нельзя)."""
    from cogs import assistant as base
    raw = dict(raw)
    t = raw.pop("type", None)
    tool = toolbox.TOOLS.get(t) if isinstance(t, str) else None
    if tool is None:
        return None, "нет такого действия. Какие есть — actions."
    if is_read(t):
        return None, f"«{t}» — справка, её не готовят: смотри person, query, overview и другие инструменты просмотра."
    if t in NOT_HERE:
        return None, f"«{t}»: {NOT_HERE[t]}"
    if extra := [k for k in raw if k not in tool.fields]:
        return None, f"«{t}»: нет поля {', '.join(str(k)[:40] for k in extra[:5])}. Есть: {', '.join(tool.fields) or 'полей нет'}."
    if scrub(text := json.dumps(raw, ensure_ascii=False)) != text:
        return None, f"«{t}»: в тексте что-то похожее на ключ, почту или ссылку входа — такое через бота не отправляю."
    for k, v in raw.items():
        most = MONEY_WHY if t in base.TREASURY_ACTS and k == "reason" else LONG.get((t, k)) or LONG.get(k, 300)
        if isinstance(v, str) and len(v.strip()) > most:
            return None, f"«{t}»: поле {k} длиннее {most} знаков — бот обрезал бы его. Сократи."
    if (raw.get("users") or raw.get("user")) and raw.get("names"):
        return None, f"«{t}»: назови людей одним полем — users или names."
    plan, bad = steps.check(cog, ctx, why, t, raw)
    if plan is None:
        return None, f"«{t}»: {bad}"
    g = ctx.guild
    for a in plan:
        if gone := [str(i) for i in cog.ids(a.get("users") or ([a["user"]] if a.get("user") else [])) if not g.get_member(i)]:
            return None, f"«{t}»: на сервере нет людей с id {', '.join(gone[:5])}."
        if bad := out_of_range(tool.fields, a) or idle(cog, ctx, a):
            return None, f"«{t}»: {bad}"
        if t not in MANY_PEOPLE and len(cog.find_members(g, a)) > 1:
            return None, f"«{t}» — для одного человека за раз: сделай отдельное действие на каждого."
        if (bad := freeze(cog, ctx, a)) or (bad := cog.problem(ctx, a)):
            return None, f"«{t}»: {bare(bad)}"
    steps.newbies(cog, ctx, plan)
    if any(a["type"] == "promote_newbies" and not a.get("_ids") for a in plan):
        return None, "«promote_newbies»: готовых к переводу новичков сейчас нет."
    return plan, None


def clash(cog, ctx, plan):
    """Дела, которые на одной карточке мешают друг другу: второе показали бы не таким, каким оно выйдет после первого. → [что не так].
    Чего не заметили здесь, остановит сверка перед самим делом (changed), но тогда карточка выполнится наполовину."""
    g, bad, black = ctx.guild, [], []
    bl, tr = cog.bot.get_cog("Blacklist"), cog.bot.get_cog("Treasury")
    done: list[tuple[str, set[int]]] = []
    for a in cog.staged(g, plan, ctx.author):
        t = a["type"]
        who = {m.id for m in people_of(cog, g, a)} | {int(a[k]) for k in ("mentor", "report_to") if a.get(k)}
        before = {x for x, _ in done}
        if t in PAYDAY and before & MOVES:
            bad.append(f"«{t}» стоит после «{sorted(before & MOVES)[0]}» — а оно меняет, кому и сколько платить. Поставь выплату раньше или сделай "
                       "отдельной карточкой.")
        if t == "salary_ranks" and t in before:
            bad.append("«salary_ranks» на карточке дважды — оставь одно.")
        for x, ids in done:
            if both := ids & who:
                name = plain(cog.name(g, min(both)))
                if x in LAST:
                    bad.append(f"«{x}» для {name} стоит перед «{t}» — после него это уже другое имя или человека нет. Поставь «{x}» последним.")
                elif x in RANKED and t in RANKED:
                    bad.append(f"«{x}» и «{t}» оба меняют место {name} в семье — сделай их разными карточками.")
        if t == "bl_add" and bl:
            _, static, nick, _ = bl.entry(g, cog.one(g, a), a.get("static"), a.get("nick"))
            if any((static and static == s) or (nick and norm_nick(nick) == n) for s, n in black):
                bad.append("два «bl_add» с одинаковым Static ID или ником: второй переписал бы первого — сделай их разными карточками.")
            black.append((static, norm_nick(nick) if nick else None))
        if t == "car_status" and tr and (cost := parse_amount(a.get("cost"))) and cost > (have := tr.balance(g.id) - a["_spent"]):
            bad.append(f"«{t}»: в казне к этому делу {fmt_amount(have)} — на ремонт за {fmt_amount(cost)} не хватит, расход бот не запишет. Убери cost.")
        done.append((t, who))
    return list(dict.fromkeys(bad))


def build(cog, ctx, given, why):
    """Все действия вызова → план. Хоть одно не годится — Say, и карточки не будет."""
    from cogs import assistant as base
    plan, bad, seen = [], [], set()
    for n, raw in enumerate(given, 1):
        got, err = one_action(cog, ctx, raw, why)
        if err:
            bad.append(f"{n}) {err}")
        for a in got or ():
            key = json.dumps(a, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                plan.append(a)
    met = set()
    for a in plan:
        key = (a["type"], a.get("user"))
        if a["type"] in ONCE and key[1] and key in met:
            bad.append(f"«{a['type']}» для {cog.name(ctx.guild, key[1])} на карточке дважды — оставь одно.")
        met.add(key)
    bad += [] if bad else clash(cog, ctx, plan)
    if bad:
        raise Say("Карточка НЕ отправлена, ничего не сделано. Исправь и позови prepare снова:\n" + "\n".join(bad))
    single = sum(a["type"] in listed.SINGLE for a in plan)
    if single > listed.MAX or len(plan) - single > base.MANY:
        raise Say(f"Слишком много за раз: на одной карточке — до {listed.MAX} человек и до {base.MANY} прочих дел. Раздели.")
    return plan


# ---------- показать ----------
MARKUP = re.compile(r"([\\*_~|`>#\[\]<])")
STARTS = re.compile(r"^(\s*)([-+]|\d+(?=[.)]))", re.M)  # с этого Discord начинает список или мелкий текст
# пустые на вид знаки, которые юникод числит буквами и значками
HOLLOW = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, *range(0x180B, 0x1810), *range(0xE0100, 0xE01F0)}
GLUE = {0x200D, 0xFE0E, 0xFE0F}      # склейка эмодзи: сама по себе — невидимый знак


def visible(s):
    """Невидимое — видимым: направление письма, знаки нулевой ширины, управляющие, горы надстрочных значков → ⟨U+202E⟩."""
    out, marks = [], 0
    for c in str(s):
        n, kind = ord(c), unicodedata.category(c)
        marks = marks + 1 if kind in ("Mn", "Me") and n not in GLUE else 0
        if c in "\n\t" or kind == "Zs":
            out.append("\n" if c == "\n" else " ")
        elif n in GLUE:
            out.append(c if out and (unicodedata.category(out[-1][-1]) in ("So", "Sk") or out[-1][-1] in "\ufe0f#*0123456789‼⁉ℹ↔◽◾〰") else f"⟨U+{n:04X}⟩")
        elif kind in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or n in HOLLOW or marks > 2:
            out.append(f"⟨U+{n:04X}⟩")
        else:
            out.append(c)
    return "".join(out)


def plain(s):
    """Чужие слова одной строкой, невидимое — видимым."""
    return " ".join(visible(re.sub(r"[\r\n]+", " ", str(s))).split())


def quiet(s):
    """Погасить разметку Discord: жирный, спойлер, ссылка под словом, упоминание, цитата — всё видно как есть, адреса не нажать."""
    s = STARTS.sub(lambda m: m[1] + ("\\" + m[2] if m[2] in "-+" else m[2] + "\\"), MARKUP.sub(r"\\\1", s)).replace("://", ":\\/\\/")
    # письмо справа налево переставило бы и соседние слова бота — запираем его внутри
    return f"\u2068{s}\u2069" if any(unicodedata.bidirectional(c) in ("R", "AL", "AN") for c in s) else s


def safe(s):
    """Чужое значение внутри строки карточки: ник, причина, название."""
    return quiet(plain(s))


def bare(s):
    """Обратно к обычному тексту — для ответа Claude и таблицы на сайте."""
    return re.sub(r"\\([\\*_~|`>#\[\]<+\-/.()])", r"\1", str(s)).replace("\u2068", "").replace("\u2069", "")


def tame(s):
    """Итог на карточке: в нём и слова бота с разметкой, и чужие — спрятать строки под спойлером или адрес под словом нельзя."""
    return visible(s).replace("||", "\\|\\|").replace("](", "]\\(")


def people_of(cog, g, a):
    """Все, кого коснётся действие."""
    tr = cog.bot.get_cog("Treasury")
    if a.get("_ids"):
        return [m for m in map(g.get_member, a["_ids"]) if m]
    if a["type"] in PAYDAY and tr:
        return [m for m, _ in tr.pay_pairs(g, a)]
    return cog.find_members(g, a)


def show(cog, ctx, plan):
    """План для карточки, по пункту на действие: head — строка бота (чужие слова в ней погашены), more — остальные поля, text — текст целиком,
    who — все люди поимённо {id: имя}, sums — кому сколько денег, also — ещё названные люди (кому ответ, наставник)."""
    from cogs import assistant as base
    g, out, tr = ctx.guild, [], cog.bot.get_cog("Treasury")
    for a in cog.staged(g, plan, ctx.author):
        t = a["type"]
        told = set(TOLD.get(t, "").split())
        who = {str(m.id): m.display_name for m in people_of(cog, g, a)}
        if a.get("_group"):
            head = f"{base.LABEL[t]} — {safe(a['_group'])}, {len(who)} чел."
        else:
            brief = {**a, **{k: "" for k in BLANK - told if k in a and not (t in ("bl_add", "accept") and k == "nick")}}
            # \x01…\x00 — границы чужих слов: прибираем только пустые места бота, а не то, что написал человек
            head = str(cog.describe(g, brief, lambda v: f"\x01{s}\x00" if (s := safe(v)) else ""))
            head = re.sub(r"(\x01[^\x00]*\x00)|«» · | — «»", lambda m: m[1] or "", head)
            head = re.sub(r"(?:[\s:—·]|\n>|«»)+$", "", head).replace("\x01", "").replace("\x00", "")
        more = [f"{WORDS.get(k, k)}: {VALUES.get(v, v) if isinstance(v, bool) or k in ('what', 'op') else v}" for k, v in a.items()
                if k not in told | PEOPLE | {"type", *TEXTS} and not k.startswith("_") and v not in (None, "")]
        if t in ("announce", "gather") and (ping := cog.bot.role(g, "n_news" if t == "announce" else "n_gather")):
            more.append(f"позову роль: {ping.name}")
        also = [m for m in (g.get_member(int(a.get(k) or 0)) for k in ("report_to", "mentor")) if m]
        pairs = tr.pay_pairs(g, {**a, "_members": people_of(cog, g, a)}) if tr and t in ("salary_ranks", "salary_role", "salary_pay") else []
        out.append({"head": head, "text": next((s for k in TEXTS if (s := str(a.get(k) or "").strip())), ""), "more": more, "who": who,
                    "sums": {str(m.id): n for m, n in pairs}, "also": {str(m.id): m.display_name for m in also}})
    return out


def lines_of(g, items, card=True):
    """Пункты карточки: для лички (разметка в чужих словах погашена) и для ответа Claude."""
    out, word = [], safe if card else plain
    for n, x in enumerate(items, 1):
        out.append(f"**{n}.** {x['head'] if card else bare(x['head'])}")
        if x["who"]:
            names = (word(name) + (f" (@{word(m)})" if (m := g.get_member(int(i))) else "")
                     + (f" — {x['sums'][i]:,}".replace(",", " ") if i in x["sums"] else "") for i, name in x["who"].items())
            out.append(f"Люди ({len(x['who'])}): " + ", ".join(names))
        out += [word(s) for s in x["more"]]
        if x["text"]:
            text = visible(x["text"].replace("\r\n", "\n")).split("\n")
            out += ["Текст целиком:", *("> " + (quiet(s) if card else s) for s in text)]
        out.append("")
    return out


def pieces(lines):
    """Строки → части не длиннее PART: ничего не теряем. Режем не между «\\» и знаком, который он гасит; продолжение цитаты — тоже цитата."""
    out, now_ = [], ""
    for s in lines:
        mark, rest = "> " if s.startswith("> ") else "", s
        while rest is not None:
            n = PART - 1
            if len(rest) > n:
                n -= (n - len(rest[:n].rstrip("\\"))) % 2
                bit, rest = rest[:n], mark + rest[n:]
            else:
                bit, rest = rest, None
            if len(now_) + len(bit) + 1 > PART:
                out.append(now_)
                now_ = ""
            now_ += bit + "\n"
    return [x.strip("\n") for x in [*out, now_] if x.strip()]


def changed(cog, ctx, plan, shown):
    """Перед выполнением: что стало не так с тех пор, как карточку показали. → причина или None. Считаем на нынешнем состоянии, без
    закреплённых сумм (_pairs): по ним платим, а сравнить надо с тем, что вышло бы сейчас."""
    from cogs import assistant as base
    g, can = ctx.guild, steps.allowed(cog, ctx)
    live = [{k: v for k, v in a.items() if k != "_pairs"} for a in plan]
    for a, was, now_ in zip(plan, shown, show(cog, ctx, live), strict=True):
        what = base.LABEL.get(a["type"], a["type"])
        if a["type"] not in can or is_read(a["type"]) or a["type"] in NOT_HERE:
            return f"{what}: у тебя на это уже нет прав или у семьи это выключено."
        if gone := [name for i, name in {**was["who"], **was["also"]}.items() if not g.get_member(int(i))]:
            return f"{what}: уже нет на сервере — {', '.join(gone)[:300]}."
        if a.get("_at") and a["_at"] <= time.time():
            return f"{what}: названное время уже прошло."
        if why := cog.problem(ctx, a):
            return bare(why)
        same = all(now_[k].keys() == was[k].keys() for k in ("who", "also")) and all(now_[k] == was[k] for k in ("sums", "more", "text"))
        if not same or (now_["head"] != was["head"] and a["type"] != "company_rest"):
            return f"{what}: с тех пор изменилось. Было: {was['head']}. Стало: {now_['head']}."
    return None


class JobButton(discord.ui.DynamicItem[discord.ui.Button], template=r"mcpj:(?P<a>ok|no):(?P<j>\d{1,15}):(?P<n>[0-9a-f]{16})"):
    """Кнопки карточки: живут и после перезапуска бота."""

    def __init__(self, a, jid, nonce):
        super().__init__(discord.ui.Button(label="Выполнить" if a == "ok" else "Отмена", emoji="✅" if a == "ok" else "✖️",
                                           style=discord.ButtonStyle.success if a == "ok" else discord.ButtonStyle.secondary,
                                           custom_id=f"mcpj:{a}:{jid}:{nonce}"))
        self.a, self.jid, self.nonce = a, jid, nonce

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["j"]), match["n"])

    async def callback(self, inter: discord.Interaction):
        w = inter.client.get_cog("Web")  # type: ignore[attr-defined]
        if not w:
            return await inter.response.send_message("Сайт-модуль не загружен.", ephemeral=True)
        await w.mcp_press(inter, self.a, self.jid, self.nonce)


class ActPages:
    """Подмешивается в core/webmcp.McpPages (а через него — в cogs.web.Web)."""

    # ---------- инструменты ----------
    def mcp_acts_on(self):
        return READY and self.bot.db.get(ACT) != "0"

    def mcp_helper(self):
        """Помощник, через которого всё выполняется; выключено — Say."""
        if not self.mcp_acts_on():
            raise Say("Готовить действия владелец выключил: сайт бота → «Бот» → «Бот в твоём Claude». Смотреть данные можно.")
        cog = self.bot.get_cog("Assistant")
        if cog is None:
            raise Say("Помощник сейчас не загружен — действия не подготовить.")
        return cog

    async def mcp_actions(self, g, me, topic=None):
        cog = self.mcp_helper()
        have = {t for t in steps.allowed(cog, context(g, me, None, "")) if not is_read(t) and t not in NOT_HERE}
        text = catalog(have, topic)
        if not text:
            return "В этом разделе сейчас ничего не доступно: нет прав или модуль у семьи выключен."
        signs = ", ".join(field(k, s, False) for k, s in toolbox.SIGNS.items())
        return (f"Семья «{g.name}». Любое действие — только через prepare: владелец увидит карточку в личке и сам нажмёт «Выполнить».\n"
                "Звёздочка — обязательное поле. Люди: users — список Discord ID, names — список имён (где нужно names, подойдёт и users). "
                f"filter — отбор людей семьи: {signs}.\n\n{text}")

    def mcp_room(self, uid):
        """Есть ли место для новой карточки. Зовётся и перед самой записью: внутри нет await."""
        db, now_ = self.bot.db, int(time.time())
        if db.one("SELECT COUNT(*) n FROM mcp_jobs WHERE user_id=? AND status='wait' AND until>?", uid, now_)["n"] >= WAITING:
            raise Say(f"Уже ждут кнопки {WAITING} карточки — больше нельзя. Пусть владелец сначала разберёт их в личке Discord.")
        if db.one("SELECT COUNT(*) n FROM mcp_jobs WHERE user_id=? AND created>?", uid, now_ - 86400)["n"] >= PER_DAY:
            raise Say(f"За сутки уже было {PER_DAY} карточек — на сегодня хватит.")

    async def mcp_prepare(self, g, me, actions, why=""):
        from core.webmcp import HASH, human, when
        cog, db, uid = self.mcp_helper(), self.bot.db, me.id
        key = KEY.get() or db.get(HASH)
        self.mcp_room(uid)
        why = scrub(plain(why))[:500]
        closed = Say("Личка владельца закрыта для бота — карточку показать негде, ничего не сделано. Пусть откроет ЛС и попросит ещё раз.")
        try:
            dm = me.dm_channel or await me.create_dm()
        except (discord.HTTPException, OSError):
            raise closed from None
        me = await present(me)
        if me is None or uid not in self.owner_ids() or not self.can_manage(g, uid):
            raise Say("Прав на эту семью больше нет.")
        ctx = context(g, me, dm, why)
        plan = build(cog, ctx, actions, why)
        items = show(cog, ctx, plan)
        body, plan_text = lines_of(g, items), json.dumps(plan, ensure_ascii=False)
        self.mcp_room(uid)
        if db.get(HASH) != key or not self.mcp_acts_on():  # дальше до записи нет await: отозвали — карточки не будет
            raise Say("Ключ сменили или действия выключили, пока готовилась карточка. Ничего не отправлено.")
        now_ = int(time.time())
        if twin := db.one("SELECT id, until FROM mcp_jobs WHERE user_id=? AND guild_id=? AND status='wait' AND until>? AND plan=?",
                          uid, g.id, now_, plan_text):
            return f"Такая карточка уже ждёт кнопки: №{twin['id']}, до {when(twin['until'])} МСК. Вторую не отправляю, ничего ещё не сделано."
        parts = pieces([f"Семья **{safe(g.name)}**. После «Выполнить» бот сделает:", "", *body,
                        *([f"💬 Пишет Claude: {safe(why)}", ""] if why else []),
                        f"Кнопка работает до <t:{now_ + TTL}:t>. Не просил об этом — жми «Отмена»."])
        if len(parts) > PARTS:
            raise Say("На карточку столько не помещается — раздели на несколько поменьше. Ничего не отправлено.")
        nonce = secrets.token_hex(8)
        with db.tx():
            prune(db)
            jid = db.q("INSERT INTO mcp_jobs(nonce, user_id, guild_id, plan, shown, created, until) VALUES(?,?,?,?,?,?,?)", nonce, uid, g.id,
                       plan_text, json.dumps(items, ensure_ascii=False), now_, now_ + TTL).lastrowid
        try:
            for i, text in enumerate(parts, 1):
                title = f"🎩 Claude просит подтвердить · №{jid}" + (f" · часть {i} из {len(parts)}" if len(parts) > 1 else "")
                kw = {}
                if i == len(parts):
                    kw["view"] = discord.ui.View(timeout=None).add_item(JobButton("ok", jid, nonce)).add_item(JobButton("no", jid, nonce))
                await dm.send(embed=discord.Embed(title=title, description=text, color=config.COLOR),
                              allowed_mentions=discord.AllowedMentions.none(), **kw)
        except BaseException as e:  # в том числе «не уложились во время»: карточку без ответа Claude не оставляем живой
            db.q("UPDATE mcp_jobs SET status='lost' WHERE id=? AND status='wait'", jid)
            if isinstance(e, (discord.HTTPException, OSError)):
                raise closed from None
            raise
        return (f"Карточка №{jid} отправлена владельцу в личку Discord. ЕЩЁ НИЧЕГО НЕ СДЕЛАНО: ждёт кнопки «Выполнить» до "
                f"{when(now_ + TTL)} МСК ({TTL // 60} минут). Чем кончилось — action_status.\n\n" + human(g, "\n".join(lines_of(g, items, card=False))).strip())

    async def mcp_action_status(self, _g, me, id=None):  # noqa: A002 — так поле названо для Claude
        from core.webmcp import DATA, human, when
        db = self.bot.db
        rows = db.all("SELECT * FROM mcp_jobs WHERE user_id=? AND id=?", me.id, id) if id is not None else \
            db.all("SELECT * FROM mcp_jobs WHERE user_id=? ORDER BY id DESC LIMIT ?", me.id, SHOW)
        if not rows:
            return "Такой карточки нет." if id is not None else "Карточек ещё не было."
        out = [DATA]
        for r in rows:
            g, st = self.bot.get_guild(r["guild_id"]), state(r)
            s = f"№{r['id']} · {g.name if g else r['guild_id']} · {when(r['created'])} МСК — {STATE.get(st, st)}" + \
                (f" (до {when(r['until'])})" if st == "wait" else "")
            s += "".join(f"\n• {human(g, bare(x['head'])) if g else bare(x['head'])}" for x in json.loads(r["shown"]))
            out.append(s + (f"\nРезультат: {human(g, bare(r['result'])) if g else bare(r['result'])}" if r["result"] else ""))
        return "\n\n".join(out)

    # ---------- кнопки ----------
    async def mcp_press(self, inter, act, jid, nonce):
        from cogs import assistant as base
        db, uid = self.bot.db, inter.user.id
        r = db.one("SELECT * FROM mcp_jobs WHERE id=? AND nonce=?", jid, nonce)
        if r is None:
            return await base.settle(inter, inter.message, content="Этой карточки больше нет — попроси Claude подготовить заново.")
        if r["user_id"] != uid:
            return await inter.response.send_message("Это не твоя карточка.", ephemeral=True)
        # занять до первого await: второе нажатие (с телефона, из-за задержки) уже ничего не найдёт
        took = db.q("UPDATE mcp_jobs SET status=?, done=? WHERE id=? AND nonce=? AND user_id=? AND status='wait' AND until>?",
                    "run" if act == "ok" else "cancel", int(time.time()), jid, nonce, uid, int(time.time())).rowcount
        if not took:
            st = state(r)
            if st in ("run", "done", "part", "fail"):  # уже нажали — итог на карточке, его не затираем
                return await inter.response.send_message(f"Карточка №{jid}: {STATE[st]}.", ephemeral=True)
            return await base.settle(inter, inter.message, content=f"Карточка №{jid}: {STATE.get(st, st)}.")
        if act == "no":
            return await base.settle(inter, inter.message, content=f"✖️ Карточка №{jid} отменена, ничего не сделано.")
        await base.settle(inter, inter.message, content="⚙️ Выполняю…")
        try:
            st, text = await self.mcp_perform(uid, r, inter.message.channel if inter.message else None)
        except Exception as e:  # noqa: BLE001 — человек должен узнать, а слова действия в журнал не пишем
            log.error("MCP: карточка сорвалась, %s", place(e))
            st, text = "fail", "Внутренняя ошибка бота — записана в журнал. Часть могла быть сделана: проверь журнал действий."
        text = scrub(text)
        db.q("UPDATE mcp_jobs SET status=?, result=?, done=? WHERE id=?", st, text[:6000], int(time.time()), jid)
        await self.mcp_told(inter, base.clip(f"**Карточка №{jid}: {STATE[st]}**\n{text}", 1950))

    @staticmethod
    async def mcp_told(inter, text):
        """Итог — на саму карточку, не вышло — отдельным сообщением."""
        for say in (inter.edit_original_response, inter.message.edit if inter.message else None, None):
            try:
                if say is None:
                    await inter.user.send(text, allowed_mentions=ONLY_USERS)
                else:
                    await say(content=text, view=None, allowed_mentions=ONLY_USERS)
                return
            except (discord.HTTPException, OSError) as e:
                log.info("MCP: итог на карточку не лёг — %s", type(e).__name__)

    async def mcp_perform(self, uid, r, channel):
        """Проверить всё заново на свежих данных и выполнить → (состояние, что сказать)."""
        from cogs import assistant as base
        if not self.mcp_acts_on():
            return "refused", "Действия через Claude выключены на сайте. Ничего не сделано."
        g = self.bot.get_guild(r["guild_id"])
        me = await present(g.get_member(uid)) if g and g.get_member(uid) else None
        if me is None or uid not in self.owner_ids() or g not in self.api_guilds(uid):
            return "refused", "Ты больше не владелец бота или не руководишь этой семьёй. Ничего не сделано."
        cog = self.bot.get_cog("Assistant")
        if cog is None:
            return "refused", "Помощник сейчас не загружен. Ничего не сделано — попроси подготовить ещё раз."
        plan, shown = json.loads(r["plan"]), json.loads(r["shown"])
        ctx = context(g, me, channel, f"Карточка №{r['id']}")
        if why := changed(cog, ctx, plan, shown):
            return "refused", f"{why}\nНичего не сделано — попроси Claude подготовить заново."
        t0, bag, res, got = time.monotonic(), [], [], []  # bag — «отмени» вернёт всю карточку, а не последний пункт
        for i, a in enumerate(plan):
            if i and (why := await self.mcp_go_on(cog, ctx, a, shown[i])):
                left = range(i + 1, len(plan) + 1)  # номера — первыми: длинный список может не влезть
                res.append(f"⛔ Остановился. Не сделано: пункт{'ы' if len(left) > 1 else ''} {', '.join(map(str, left))}. {why}\n"
                           + "\n".join(f"{n}. {x['head']}" for n, x in enumerate(shown[i:], i + 1)))
                break
            one = await cog.run(ctx, [a], bag=bag)
            res += one
            got += one.got
        text = tame("\n".join(base.tick(x) for x in res)) or "Готово."
        last = (getattr(cog, "undo", {}).get((g.id, uid)) or [None])[-1]
        if last and last[0] >= t0 and any(fn for _, fn in last[1]):
            text += "\n↩️ Передумал — в течение 10 минут напиши «отмени»" + (" сюда." if self.bot.is_home(g) else " боту на сервере семьи.")
        bad = any(x.startswith(base.BAD) for x in res)
        return ("fail" if not any(got) else "part" if bad or len(got) < len(plan) or not all(got) else "done"), text

    async def mcp_go_on(self, cog, ctx, a, was):
        """Между пунктами карточки: можно ли делать следующий. → почему нет или None."""
        uid, g = ctx.author.id, ctx.guild
        me = await present(ctx.author)
        if me is None or uid not in self.owner_ids() or g not in self.api_guilds(uid):
            return "ты больше не владелец бота или не руководишь этой семьёй."
        if not self.mcp_acts_on():
            return "действия через Claude выключили на сайте."
        ctx.author = me
        return changed(cog, ctx, [a], [was])

    # ---------- /admin ----------
    def mcp_drop_waiting(self):
        """Ключ сменили, отозвали или действия выключили — ждущие карточки больше не выполнить."""
        self.bot.db.q("UPDATE mcp_jobs SET status='cancel', done=? WHERE status='wait'", int(time.time()))

    def mcp_acts_block(self, sess, csrf):
        from cogs.web import esc, switch
        from core.webmcp import human, when
        if not READY:
            return ""
        on = self.mcp_acts_on()
        rows = self.bot.db.all("SELECT * FROM mcp_jobs WHERE user_id=? ORDER BY id DESC LIMIT ?", sess["u"], SHOW)
        body = ""
        for r in rows:
            g = self.bot.get_guild(r["guild_id"])
            what = "; ".join(human(g, bare(x["head"])) if g else bare(x["head"]) for x in json.loads(r["shown"]))
            body += (f"<tr><td>№{r['id']}</td><td>{when(r['created'])}</td><td>{esc(g.name if g else '—')}</td><td>{esc(what[:200])}</td>"
                     f"<td>{esc(STATE.get(state(r), '?'))}</td></tr>")
        return (f'<form method="post" action="/admin/mcpkey" style="margin-top:12px">{csrf}{switch("acts", on, " disabled")} <b>'
                f'Готовить действия (каждое — через «Выполнить»)</b> '
                f'<button class="btn ghost sm" name="a" value="{"act_off" if on else "act_on"}">{"Выключить" if on else "Включить"}</button>'
                '<p class="muted small">Claude может подготовить дело — написать людям, объявить сбор, сменить ранг. Бот пришлёт карточку тебе в '
                'личку, и пока ты не нажмёшь «Выполнить», ничего не случится.</p></form>'
                + ('<h3 style="margin-top:14px">Последние карточки</h3><table><tr><th>№</th><th>Когда (МСК)</th><th>Семья</th><th>Что</th>'
                   f'<th>Итог</th></tr>{body}</table>' if body else ""))

