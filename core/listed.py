# -*- coding: utf-8 -*-
"""«Выдай выговор @А @Б @В» — перечисленные подряд люди. Действия, которые делаются с одним человеком, раскладываются
на каждого; кого ИИ пропустил в перечне — добираем по самому сообщению (видно в подтверждении до «Выполнить»)."""
import re

# действия «на одного» (в плане — по одному на человека)
SINGLE = {"warn", "unwarn", "rank", "post", "fine_add", "expel", "kick", "ban", "bl_add", "accept", "mentor_assign", "treasury_due",
          "fine_paid", "vacation", "vacation_end"}
OWN = ("nick", "static", "id")  # данные одного человека: на перечень не размножаем
# где перечень из сообщения дополняем сами; исключение, ЧС и бан — только тех, кого назвал ИИ
FILL = {"warn", "unwarn", "rank", "post", "fine_add"}
MANY = {"warn", "fine_add", "treasury_due"}  # одному человеку можно и несколько за раз: «на 10к за мат и на 20к за прогул»
MAX = 40
# настоящее упоминание или ник со статиком, вставленный текстом: «@Имя Фамилия [12345]»
PERSON = re.compile(r"<@!?(\d+)>|@[^@\[\]<>\n]{2,40}\[\s*(\d+)\s*\]")
GAP = re.compile(r"(?:[\s,;•·\-–—]|\bи\b|\d+[.)])*", re.I)


def static_of(name):
    m = re.search(r"\[\s*(\d+)\s*\]", str(name or ""))
    return m.group(1) if m else None


def runs(text, guild, pool):
    """Перечни людей в сообщении: [[id, …], …] — подряд, между ними только пробелы, запятые и «и».
    «@А за то, что обидел @Б» — это два разных перечня."""
    by_static = {}
    for m in pool:
        if s := static_of(m.display_name):
            by_static.setdefault(s, []).append(m.id)
    out, end = [], None
    for x in PERSON.finditer(str(text or "")):
        if x.group(1):
            m = guild.get_member(int(x.group(1)))
            uid = m.id if m and not m.bot else None
        else:
            ids = by_static.get(x.group(2)) or []
            uid = ids[0] if len(ids) == 1 else None
        if end is None or not GAP.fullmatch(text[end:x.start()]):
            out.append([])
        end = x.end()
        if uid and uid not in out[-1]:
            out[-1].append(uid)
    return [r for r in out if r]


def missed(plan, text, guild, pool):
    """Кто ещё назван в перечнях сообщения рядом с теми, над кем действие из FILL, но в план не попал: [id, …]."""
    named = {a["user"] for a in plan if a.get("type") in FILL and a.get("user")}
    return list(dict.fromkeys(i for r in runs(text, guild, pool) if named & set(r) for i in r if i not in named))


def expand(plan, text, guild, pool, find):
    """План, где у каждого действия «на одного» ровно один человек. find(action) → [Member]."""
    lists = [r for r in runs(text, guild, pool) if len(r) > 1]
    who = [[m.id for m in find(a)] if a.get("type") in SINGLE else [] for a in plan]
    named = {}
    for a, ids in zip(plan, who):
        named.setdefault(a.get("type"), set()).update(ids)
    out, seen = [], set()
    for a, ids in zip(plan, who):
        t = a.get("type")
        if t not in SINGLE or not ids:
            out.append(a)  # никого не нашли — само действие честно об этом скажет
            continue
        # разные условия для разных людей («@А за мат, @Б за прогул») ИИ вернул отдельными действиями — не смешиваем
        if t in FILL and sum(1 for b in plan if b.get("type") == t) == 1:
            for r in lists:
                if named[t] & set(r):
                    ids = ids + [i for i in r if i not in ids]
        for uid in ids:
            # второй штраф или выговор тому же человеку — повтор, только если совпали и сумма, и причина
            key = (t, uid, a.get("post") if t == "post" else None,
                   tuple(" ".join(str(a.get(k) or "").lower().split()) for k in ("amount", "fine", "reason")) if t in MANY else None)
            if key in seen:
                continue
            seen.add(key)
            out.append({**{k: v for k, v in a.items() if k not in ("users", "names") and not (k in OWN and len(ids) > 1)}, "user": uid})
    return out
