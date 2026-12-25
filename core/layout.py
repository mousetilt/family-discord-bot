# -*- coding: utf-8 -*-
"""Своя иерархия семьи и свои каналы — без кода.

Роли: у бота есть «значения» (ключи config.ROLES: leader, senior, member…). Любую роль сервера можно отнести к
уровню иерархии (LEVELS) и дать ей доступы к функциям бота (ACCESS) — это пишется в те же ключи, что и раньше:
`role:<ключ>` (основная роль — её бот выдаёт сам) и `rolex:<ключ>` (ещё роли с тем же значением). «Младший состав» —
для прав бота это «Член семьи», отличается только подписью (`rolelvl:<id роли>`).
Ключ, к которому не отнесена ни одна роль, помечается `roleoff:<ключ>` — «Собрать сервер» такую роль НЕ создаёт.
`build:roles` = bind — сборка вообще не создаёт недостающих ролей (только привязанные).

Каналы: каждый канал сервера (любой игры, с любым названием) можно назначить «для бота это…» (ключ STRUCTURE).
Назначение, которое не нужно, — `choff:<ключ>`: «Собрать сервер» и автосоздание новых каналов его не создают."""
from core import config

# уровень → (подпись, ключ бота, пояснение)
LEVELS = [
    ("leader", "👑 Глава", "leader", "всё: настройки бота, казна, кадры, модерация"),
    ("deputy", "⭐ Заместитель", "deputy", "почти всё, как у Главы"),
    ("council", "🏛 Руководство / совет", "council", "управление семьёй: выговоры, ранги, сборы, объявления"),
    ("senior", "🛡 Старший состав", "senior", "сборы, казна (просмотр), автопарк, без автонаказаний модерации"),
    ("member", "👥 Основной состав", "member", "полноправный член семьи"),
    ("junior", "🔰 Младший состав", "member", "член семьи (для бота — как основной, подпись своя)"),
    ("newbie", "🆕 Новичок / испытательный", "newbie", "испытательный срок, наставник"),
    ("vacation", "🌙 В отпуске", "vacation", "бот не считает неактивным"),
    ("friend", "🤝 Друг семьи", "friend", "видит общие каналы, не семья"),
    ("guest", "👤 Гость", "guest", "только вступление и вопросы"),
]
LEVEL_KEY = {lv: key for lv, _, key, _ in LEVELS}
LEVEL_NAME = {lv: name for lv, name, _, _ in LEVELS}
# доступы к функциям бота (должности) — можно сколько угодно на одну роль
ACCESS = [
    ("hr_head", "📋 Кадры", "приём, увольнения, выговоры, журнал"),
    ("recruiter", "📨 Рекрутинг", "заявки, собеседования"),
    ("treasurer", "💰 Казна", "взносы, зарплаты, штрафы"),
    ("mentor", "🎓 Наставничество", "ведёт новичков"),
    ("diplomat", "🕊 Дипломатия", "переговоры, отношения, договоры"),
    ("events", "🎉 Мероприятия", "сборы, мероприятия, пинг всех"),
]
ACCESS_NAME = {k: n for k, n, _ in ACCESS}
# роли без уровня и доступа: их бот раздаёт сам или по кнопке (отметка «не нужна» — как у остальных)
SERVICE = [("live", "🔴 В эфире", "бот выдаёт на время эфира")] + [
    (k, n, "пинг по кнопке в «выбор уведомлений»") for k, n, *_ in config.ROLES if k.startswith("n_")]
SERVICE_NAME = {k: n for k, n, _ in SERVICE}
KEYS = list(dict.fromkeys([key for _, _, key, _ in LEVELS] + [k for k, _, _ in ACCESS]))
# права Discord для новой роли
PERM_PRESETS = {
    "none": ("Без особых прав", {}),
    "voice": ("Переносить по войсам", {"move_members": True}),
    "mod": ("Модерация (мут, тайм-аут, сообщения, ники)", {"manage_messages": True, "moderate_members": True,
                                                         "move_members": True, "mute_members": True,
                                                         "manage_nicknames": True}),
    "events": ("Мероприятия (@everyone, события)", {"mention_everyone": True, "create_events": True,
                                                    "move_members": True}),
}


def _ids(raw):
    return [int(x) for x in str(raw or "").split(",") if x.strip().isdigit()]


def gid(g):
    return getattr(g, "id", g)


def role_off(db, g, key):
    return bool(db.gget(gid(g), f"roleoff:{key}"))


def chan_off(db, g, key):
    return bool(db.gget(gid(g), f"choff:{key}"))


def role_idle(bot, g, key):
    """Роль нужна только включённому модулю, а он выключен: не создаём, не предлагаем и пропажей не считаем."""
    return key in config.ROLE_MODULE and not bot.feature(g, config.ROLE_MODULE[key])


def bind_only(db, g):
    return (db.gget(gid(g), "build:roles") or "create") == "bind"


def bind_role(db, g, key, role_id, own=True):
    """Единственный способ привязать роль сервера к значению бота: заодно снимает «не нужна» (roleoff), иначе bot.role
    роль не увидит и ранг молча не выдастся. own — своя роль семьи: права и порядок бот не трогает."""
    db.gset(gid(g), f"role:{key}", role_id)
    if own:
        db.gset(gid(g), f"rolemap:{key}", 1)
    db.gdel(gid(g), f"roleoff:{key}")


def unbind_role(db, g, key):
    """Снять привязку: сборка сервера снова может создать свою роль."""
    for k in ("role", "rolemap", "roleoff"):
        db.gdel(gid(g), f"{k}:{key}")


def heal_bound(db, g):
    """Старые записи: роль привязана (семьёй или сборкой сервера) и есть на сервере, а «не нужна» осталась — бот её не
    видел. Когда роль и правда снимают, привязки уже нет. → исправленные ключи."""
    bad = [k for k, *_ in config.ROLES if role_off(db, g, k) and any(
        g.get_role(x) for x in _ids(db.gget(gid(g), f"role:{k}")))]
    for k in bad:
        db.gdel(gid(g), f"roleoff:{k}")
    return bad


# ---------- власть через роль ----------
# права, с которыми роль даёт власть над сервером: такую роль не выдаёт и не привязывает тот, у кого этих прав нет
POWER = ("administrator", "manage_guild", "manage_roles")


def is_admin(g, m):
    """Владелец сервера или администратор Discord — тот же порог, что у «Собрать сервер» в Discord."""
    return m is not None and (m.id == g.owner_id or m.guild_permissions.administrator)


def no_new_power(g, by, role):
    """Мягче, чем webmanage.role_fits, — для ранга и должностей: их роли выбрала семья, и кадры вправе их раздавать, но
    роль с властью над сервером через них не получить."""
    return is_admin(g, by) or (by is not None and all(
        getattr(by.guild_permissions, p) or not getattr(role.permissions, p) for p in POWER))


def gives_power(db, g, role):
    """Роль даёт власть над сервером или над ботом (Глава, заместитель) — сам по себе бот такую никому не выдаёт."""
    return any(getattr(role.permissions, p) for p in POWER) or role.id in key_ids(db, g, "leader") + key_ids(db, g, "deputy")


def may_give(db, g, by, role):
    """Может ли by (None — сам бот, по событию или сроку) выдать роль, не раздав власть, которой у него нет."""
    if by is None:
        return not gives_power(db, g, role)
    return is_admin(g, by) or (no_new_power(g, by, role) and role.id not in key_ids(db, g, "leader"))


def bind_refusal(db, g, by, role, key):
    """Почему by не может привязать роль к значению бота key: роли «Гость», «В отпуске», «Новичок»… бот выдаёт сам, и
    через привязку можно было стать администратором. Прежняя привязка — не новая, её пропускаем. → причина или None."""
    if is_admin(g, by) or role.id in key_ids(db, g, key):
        return None
    if role.id in key_ids(db, g, "leader"):
        return f"роль «{role.name}» — это роль Главы, к другому значению её привяжет владелец сервера или администратор"
    if not no_new_power(g, by, role):
        return f"у роли «{role.name}» больше прав на сервере, чем у тебя, — привязать её может владелец или администратор"
    return None


def key_ids(db, g, key):
    """[основная, ещё…] — ID ролей сервера с этим значением."""
    out = []
    for x in _ids(db.gget(gid(g), f"role:{key}")) + _ids(db.gget(gid(g), f"rolex:{key}")):
        if x not in out:
            out.append(x)
    return out


def current(db, g):
    """{id роли: (уровень, [доступы])} — как бот сейчас понимает роли сервера."""
    out = {}
    for lv, _, key, _ in LEVELS:
        if lv == "junior":
            continue
        for rid in key_ids(db, g, key):
            if rid in out:
                continue
            if key == "member" and db.gget(gid(g), f"rolelvl:{rid}") == "junior":
                out[rid] = ("junior", [])
            else:
                out[rid] = (lv, [])
    for k, _, _ in ACCESS:
        for rid in key_ids(db, g, k):
            out.setdefault(rid, ("", []))[1].append(k)
    return out


def describe(lv, acc):
    parts = [LEVEL_NAME.get(lv, "")] if lv else []
    parts += [ACCESS_NAME.get(a, a) for a in acc]
    return " · ".join(p for p in parts if p) or "бот не учитывает"


def apply_roles(db, g, mapping, roles, names=None, mark_off=True):
    """mapping {id роли: (уровень|"", [доступы])} — ПОЛНАЯ картина: roles — все роли сервера, которые можно назначать.
    roles — {id: позиция} (чем больше, тем выше: основная роль ключа — самая высокая из отнесённых).
    Возвращает список изменений (по-русски)."""
    G = gid(g)
    names = names or {}
    before = current(db, g)
    shown = set(roles)
    changes = []
    for key in KEYS:
        want = [rid for rid, (lv, acc) in mapping.items()
                if rid in shown and (LEVEL_KEY.get(lv) == key or key in (acc or []))]
        allids = list(dict.fromkeys(want))  # в форме — все роли сервера; удалённые роли выпадают сами
        cur = _ids(db.gget(G, f"role:{key}"))
        cur = cur[0] if cur else None
        if not allids:
            if cur is not None or db.gget(G, f"rolex:{key}"):
                db.gdel(G, f"role:{key}")
                db.gdel(G, f"rolex:{key}")
                db.gdel(G, f"rolemap:{key}")
            if mark_off and not db.gget(G, f"roleoff:{key}"):
                db.gset(G, f"roleoff:{key}", 1)  # ни одной роли этого значения — сборка её не создаёт
            continue
        main = cur if cur in allids else max(allids, key=lambda r: roles.get(r, -1))
        bind_role(db, G, key, main, own=main != cur)
        rest = [r for r in allids if r != main]
        if rest:
            db.gset(G, f"rolex:{key}", ",".join(map(str, rest)))
        else:
            db.gdel(G, f"rolex:{key}")
    for rid, (lv, _) in mapping.items():
        if rid not in shown:
            continue
        if lv == "junior":
            db.gset(G, f"rolelvl:{rid}", "junior")
        else:
            db.gdel(G, f"rolelvl:{rid}")
    after = current(db, g)
    for rid in shown:
        a, b = before.get(rid, ("", [])), after.get(rid, ("", []))
        if a[0] != b[0] or sorted(a[1]) != sorted(b[1]):
            changes.append(f"роль «{names.get(rid, rid)}»: {describe(*b)}")
    return changes


# ---------- каналы ----------
def purposes():
    """[(ключ, тип text|voice, название по умолчанию, категория)] — назначения каналов бота."""
    return [(key, ctype, name, cat["name"]) for cat in config.STRUCTURE for ctype, key, name, _ in cat["channels"]]


def chan_current(db, g, exists):
    """{id канала: ключ} — назначения, у которых канал реально есть (exists(cid) → bool)."""
    out = {}
    for key, *_ in purposes():
        raw = db.gget(gid(g), f"ch:{key}")
        if raw and str(raw).isdigit() and exists(int(raw)):
            out.setdefault(int(raw), key)
    return out


def apply_channels(db, g, assign, shown, need, kinds, names=None):
    """assign {id канала: ключ|""} для каналов shown; need {ключ: нужен ли (для незанятых)}; kinds {id: text|voice}.
    Один ключ — один канал (первый выбранный). Возвращает (изменения, предупреждения)."""
    G = gid(g)
    names = names or {}
    types = {key: ctype for key, ctype, *_ in purposes()}
    labels = {key: name for key, _, name, _ in purposes()}
    changes, warns, taken = [], [], {}
    for cid in shown:
        key = assign.get(cid) or ""
        if not key or key not in types:
            continue
        if types[key] != kinds.get(cid):
            warns.append(f"«{names.get(cid, cid)}»: для «{labels[key]}» нужен "
                         f"{'голосовой' if types[key] == 'voice' else 'текстовый'} канал")
            continue
        if key in taken:
            warns.append(f"«{labels[key]}» уже назначен каналу «{names.get(taken[key], taken[key])}»")
            continue
        taken[key] = cid
    for key, *_ in purposes():
        raw = db.gget(G, f"ch:{key}")
        cur = int(raw) if raw and str(raw).isdigit() else None
        if key in taken:
            cid = taken[key]
            if cid != cur:
                db.gset(G, f"ch:{key}", cid)
                db.gset(G, f"chmap:{key}", 1)  # свой канал — сборка не трогает его права
                changes.append(f"«{names.get(cid, cid)}» → {labels[key]}")
            if db.gget(G, f"choff:{key}"):
                db.gdel(G, f"choff:{key}")
            continue
        if cur is not None and cur in shown:  # был назначен каналу из списка — сняли
            db.gdel(G, f"ch:{key}")
            db.gdel(G, f"chmap:{key}")
            changes.append(f"«{names.get(cur, cur)}» больше не «{labels[key]}»")
            cur = None
        if cur is None and key in need:
            off = not need[key]
            if off != bool(db.gget(G, f"choff:{key}")):
                if off:
                    db.gset(G, f"choff:{key}", 1)
                    changes.append(f"{labels[key]}: не нужен, сборка не создаёт")
                else:
                    db.gdel(G, f"choff:{key}")
                    changes.append(f"{labels[key]}: сборка создаст")
    return changes, warns


# ---------- подсказки по названиям ----------
LEVEL_HINTS = [
    ("leader", ["глава", "лидер", "босс", "основател", "leader", "owner", "дон"]),
    ("deputy", ["зам", "deputy", "правая рука"]),
    ("council", ["совет", "council", "руковод", "консильер"]),
    ("senior", ["старш", "senior", "капитан", "лейтенант", "офицер", "капо", "элит"]),
    ("junior", ["младш", "рядов", "боец", "юнга", "курсант", "стажёр", "стажер", "junior"]),
    ("newbie", ["нович", "новен", "испыт", "newbie"]),
    ("member", ["член семьи", "основ", "участник", "состав", "member", "семья"]),
    ("vacation", ["отпуск"]),
    ("friend", ["друг", "друз", "friend", "союз"]),
    ("guest", ["гост", "guest"]),
]
ACCESS_HINTS = [("hr_head", ["кадр"]), ("treasurer", ["казн", "финанс", "бухгалт"]), ("diplomat", ["диплом"]),
                ("recruiter", ["рекрут", "набор", "recruit"]), ("events", ["организ", "мероприят", "ивент", "event"]),
                ("mentor", ["настав", "mentor"])]


def _norm(s):
    return " ".join("".join(ch if ch.isalnum() else " " for ch in str(s or "").lower().replace("ё", "е")).split())


def role_hint(name):
    """Название роли → (уровень, [доступы]) по словам; ничего не похоже — ("", [])."""
    n = _norm(name)
    acc = [k for k, words in ACCESS_HINTS if any(_norm(w) in n for w in words)]
    lv = next((lv for lv, words in LEVEL_HINTS if any(_norm(w) in n for w in words)), "")
    return lv, acc


def chan_hint(name, ctype, taken=()):
    """Название канала → назначение бота того же типа, если похоже (совпадает название без эмодзи)."""
    n = _norm(name)
    if len(n) < 3:
        return ""
    best = ""
    for key, t, default, _ in purposes():
        if t != ctype or key in taken:
            continue
        d = _norm(default)
        if n == d:
            return key
        if not best and len(n) >= 4 and len(d) >= 4 and (n in d or d in n):
            best = key
    return best
