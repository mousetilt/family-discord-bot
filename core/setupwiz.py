# -*- coding: utf-8 -*-
"""Мастер «Настроить сервер» на сайте: анализ сервера (без ИИ — права, опасные роли, иерархия) и разбор бесплатным
ИИ семьи — какая роль чем является для бота, какой канал для чего, что поправить. ИИ только ПРЕДЛАГАЕТ: результат
лежит в `setup:ai` (JSON) и подставляется в формы «Роли»/«Каналы» как подсказки — сохраняет человек сам."""
import json
import time

from core import layout

OK, INFO, WARN, BAD = "ok", "info", "warn", "bad"
ICON = {OK: "✅", INFO: "💡", WARN: "⚠️", BAD: "⛔"}
# опасные права: кто их держит, тот может разнести сервер
DANGER = [("administrator", "Администратор (всё)"), ("manage_guild", "Управление сервером"),
          ("manage_roles", "Управление ролями"), ("manage_channels", "Управление каналами"),
          ("ban_members", "Бан"), ("kick_members", "Кик"), ("manage_webhooks", "Вебхуки"),
          ("mention_everyone", "@everyone")]
BOT_NEEDS = [("manage_roles", "выдавать роли"), ("manage_channels", "создавать каналы"),
             ("move_members", "переносить по войсам"), ("moderate_members", "тайм-ауты"),
             ("manage_messages", "чистить чат"), ("view_audit_log", "видеть, кто что сделал"),
             ("manage_nicknames", "править ники"), ("connect", "заходить в войс"), ("speak", "говорить в войсе")]


def _perm(p, name):
    return bool(getattr(p, name, False))


def _members(r):
    return len(getattr(r, "members", []) or [])


def analyze(bot, g):
    """[(уровень, заголовок, текст)] — что на сервере хорошо, что опасно, что поправить. Только факты сервера."""
    out = []
    me = getattr(g, "me", None)
    p = getattr(me, "guild_permissions", None)
    if p is not None:
        if _perm(p, "administrator"):
            out.append((OK, "У бота права администратора", "Сможет собрать каналы и выдавать роли."))
        else:
            miss = [t for n, t in BOT_NEEDS if not _perm(p, n)]
            if miss:
                out.append((BAD, "Боту не хватает прав", "Не может: " + ", ".join(miss) + ". Проще всего — дать роли "
                            "бота «Администратор» в настройках сервера → Роли."))
    roles = [r for r in getattr(g, "roles", []) or [] if not r.is_default()]
    top = getattr(getattr(me, "top_role", None), "position", None)
    cur = layout.current(bot.db, g)
    if isinstance(top, int):
        above = [r for r in roles if r.position > top and not r.managed]
        fam_above = [r.name for r in above if r.id in cur]
        if fam_above:
            out.append((BAD, "Роли семьи выше роли бота", "Бот не сможет выдавать и снимать: " + ", ".join(fam_above[:5])
                        + ". Перетащи роль бота выше них (Настройки сервера → Роли)."))
        elif above:
            out.append((INFO, f"Над ботом ещё {len(above)} рол.", "Это нормально, если это не роли семьи: их бот "
                        "выдавать не будет."))
    everyone = getattr(g, "default_role", None)
    ep = getattr(everyone, "permissions", None)
    if ep is not None:
        bad = [t for n, t in DANGER if _perm(ep, n)]
        if bad:
            out.append((BAD, "У @everyone опасные права", "У всех на сервере есть: " + ", ".join(bad) + ". Убери это "
                        "у роли @everyone — иначе любой гость может навредить."))
    big = []
    for r in roles:
        if r.managed:
            continue
        rp = getattr(r, "permissions", None)
        if rp is None:
            continue
        n = _members(r)
        if _perm(rp, "administrator") and n > 3:
            big.append(f"«{r.name}» — администратор у {n} человек")
        elif any(_perm(rp, k) for k in ("manage_roles", "manage_guild", "ban_members")) and n > 8:
            big.append(f"«{r.name}» — управление/баны у {n} человек")
    if big:
        out.append((WARN, "Слишком широкие права", "; ".join(big[:5]) + ". Чем меньше людей с такими правами, тем "
                    "безопаснее: если угонят аккаунт, сервер не разнесут."))
    adm = [r for r in roles if not r.managed and _perm(getattr(r, "permissions", None), "administrator")]
    if adm and not big:
        out.append((OK, "Администраторов немного", ", ".join(f"«{r.name}» ({_members(r)})" for r in adm[:4])))
    unmapped = [r for r in roles if not r.managed and r.id not in cur]
    if roles and len(unmapped) == len([r for r in roles if not r.managed]):
        out.append((INFO, "Бот пока не знает ваших ролей", "На шаге «Роли» укажи уровень каждой роли — или нажми "
                    "«Разобрать ИИ», он предложит сам."))
    chans = [c for c in getattr(g, "channels", []) or [] if hasattr(c, "type")]
    bound = layout.chan_current(bot.db, g, lambda cid: g.get_channel(cid) is not None)
    if chans and not bound:
        out.append((INFO, "Каналы не назначены", f"На сервере {len(chans)} каналов. На шаге «Каналы» скажи, какой "
                    "для чего (объявления, правила, собрание…) — бот возьмёт ваши и не будет плодить свои."))
    if not getattr(bot, "intents", None) or not getattr(bot.intents, "members", True):
        out.append((BAD, "Выключен интент участников", "Без него роли и активность не работают."))
    afk = getattr(g, "afk_channel", None)
    if afk is None:
        out.append((INFO, "Нет AFK-канала", "Бот может завести «💤 AFK» — тех, кто ушёл, Discord сам туда переносит."))
    if not any(x[0] in (BAD, WARN) for x in out):
        out.append((OK, "Опасного не нашёл", "Права и иерархия выглядят безопасно."))
    order = {BAD: 0, WARN: 1, INFO: 2, OK: 3}
    return sorted(out, key=lambda x: order[x[0]])


# ---------- разбор ИИ ----------
SYSTEM = (
    "Ты помогаешь настроить Discord-бота для семьи (клана) в RP-игре. Тебе дают роли и каналы сервера. Реши, чем "
    "каждая роль является для бота и для чего каждый канал. Отвечай ТОЛЬКО по данным, ничего не выдумывай: id бери "
    "из списка как есть. Если не уверен — не назначай (пустая строка). Роли игровых работ, цветов, уведомлений, "
    "ботов — уровень пустой.")


def prompt(bot, g):
    levels = "; ".join(f"{lv} = {name} ({about})" for lv, name, _, about in layout.LEVELS)
    access = "; ".join(f"{k} = {name} ({about})" for k, name, about in layout.ACCESS)
    purp = "; ".join(f"{key} [{t}] = {name}" for key, t, name, _ in layout.purposes())
    roles = []
    for r in sorted(getattr(g, "roles", []) or [], key=lambda r: -r.position):
        if r.managed or r.is_default():
            continue
        rp = getattr(r, "permissions", None)
        flags = [t for n, t in DANGER if rp is not None and _perm(rp, n)]
        roles.append(f'{r.id} | {r.name} | людей {_members(r)}' + (f' | права: {", ".join(flags)}' if flags else ""))
    chans = []
    for c in getattr(g, "channels", []) or []:
        t = "voice" if "voice" in str(getattr(c, "type", "")) else "text" if "text" in str(getattr(c, "type", "")) \
            or "news" in str(getattr(c, "type", "")) else None
        if not t:
            continue
        cat = getattr(getattr(c, "category", None), "name", "") or "—"
        chans.append(f"{c.id} | {t} | {cat} / {c.name}")
    return (f"УРОВНИ (lvl): {levels}\nДОСТУПЫ (acc): {access}\nНАЗНАЧЕНИЯ КАНАЛОВ (key [тип]): {purp}\n\n"
            f"РОЛИ (id | название | людей | опасные права):\n" + "\n".join(roles[:80]) +
            "\n\nКАНАЛЫ (id | тип | категория / название):\n" + "\n".join(chans[:150]) +
            '\n\nВерни JSON: {"roles":[{"id":"…","lvl":"…","acc":["…"],"why":"коротко"}],'
            '"channels":[{"id":"…","key":"…","why":"коротко"}],'
            '"advice":["3-6 советов по-русски: что убрать/поправить в ролях и каналах, что опасно"]}. '
            "Каналу — только назначение того же типа (text/voice), одно назначение — одному каналу.")


def clean(bot, g, data):
    """Ответ ИИ → только существующие id и допустимые значения."""
    out = {"roles": {}, "channels": {}, "advice": [], "ts": int(time.time())}
    if not isinstance(data, dict):
        return out
    roles = {str(r.id): r for r in getattr(g, "roles", []) or [] if not r.managed and not r.is_default()}
    for x in data.get("roles") or []:
        if not isinstance(x, dict) or str(x.get("id")) not in roles:
            continue
        lv = str(x.get("lvl") or "")
        lv = lv if lv in layout.LEVEL_KEY else ""
        acc = [a for a in (x.get("acc") or []) if isinstance(a, str) and a in layout.ACCESS_NAME]
        if lv or acc:
            out["roles"][str(x["id"])] = {"lvl": lv, "acc": acc, "why": str(x.get("why") or "")[:140]}
    types = {key: t for key, t, *_ in layout.purposes()}
    taken = set()
    for x in data.get("channels") or []:
        if not isinstance(x, dict):
            continue
        try:
            c = g.get_channel(int(x.get("id")))
        except (TypeError, ValueError):
            c = None
        key = str(x.get("key") or "")
        if c is None or key not in types or key in taken:
            continue
        t = "voice" if "voice" in str(getattr(c, "type", "")) else "text"
        if types[key] != t:
            continue
        taken.add(key)
        out["channels"][str(c.id)] = {"key": key, "why": str(x.get("why") or "")[:140]}
    out["advice"] = [str(a)[:300] for a in (data.get("advice") or []) if isinstance(a, str) and a.strip()][:8]
    return out


async def ai_analyze(bot, g):
    """Разбор ИИ семьи → сохраняется в setup:ai. None — ИИ нет/не ответил."""
    ai = bot.ai_for(g)
    if not getattr(ai, "on", False):
        return None
    try:
        data = await ai.ask_json(SYSTEM, prompt(bot, g), max_tokens=3000)
    except Exception:  # noqa: BLE001 — лимит, сеть: мастер работает и без ИИ
        return None
    res = clean(bot, g, data)
    if res["roles"] or res["channels"] or res["advice"]:
        bot.db.gset(g.id, "setup:ai", json.dumps(res, ensure_ascii=False))
        return res
    return None


def saved(bot, g):
    try:
        return json.loads(bot.db.gget(g.id, "setup:ai") or "null")
    except ValueError:
        return None
