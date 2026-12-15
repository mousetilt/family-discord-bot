# -*- coding: utf-8 -*-
"""«🔎 Пробить» (ТЕСТ, `hr:sensor`, по умолчанию выкл): публичные серверы и роли человека по данным discord-sensor.com и сверка с
чёрным списком серверов семьи (`sensor:bad`) и вражескими семьями из «Дипломатии».

API неофициальный. Ходим ЧЕСТНО: своим именем, редко, только по нажатию руководства. Сайт прикрыт проверкой Cloudflare — если он
отказывает, так и говорим (`Closed`) и какое-то время не стучимся. Защиту НЕ обходим: ни чужого User-Agent, ни куки, ни прокси.
Берём только серверы и роли (не фото, не войсы, не друзей), в базе ничего о человеке не храним — лишь память на час."""
import asyncio
import json
import re
import time

import aiohttp
import discord

BASE = "https://discord-sensor.com/api"
HOME = "https://discord-sensor.com"
UA = {"User-Agent": "ShveicarBot/1.0", "Accept": "application/json"}
BAD_KEY = "sensor:bad"
FEATURE = "hr:sensor"
MUST_KEY = "sensor:must"  # 1 — заявка уходит рекрутёрам только после «Подтвердить Discord»
CACHE_SEC, CLOSED_SEC, GAP = 3600, 600, 5
MAX_BAD = 200
ROLE_KEYS = (("owner", "👑 владелец"), ("admin_roles", "админ"), ("staff_roles", "стафф"), ("ban_roles", "наказание"), ("roles", "роли"))

_cache, _state = {}, {"closed": 0.0, "why": "", "last": 0.0}


class SensorError(Exception):
    """Данных нет; текст — для человека."""


class Closed(SensorError):
    """Сайт не пускает бота."""


def reset():
    _cache.clear()
    _state.update(closed=0.0, why="", last=0.0)


async def get(session, path):
    try:
        async with session.get(BASE + path, allow_redirects=False) as r:
            body = await r.content.read(2_000_000)
            if r.headers.get("cf-mitigated") or r.status in (401, 403, 429):
                raise Closed("discord-sensor не пускает бота" + (" — слишком много запросов" if r.status == 429 else
                                                                  f" (проверка «вы не бот», код {r.status})"))
            if r.status == 404:
                return None
            if r.status != 200:
                raise SensorError(f"discord-sensor ответил ошибкой {r.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise SensorError("discord-sensor не отвечает") from e
    try:
        return json.loads(body)
    except ValueError as e:
        raise SensorError("discord-sensor ответил непонятно: формат поменялся") from e


def _text(v):
    return " ".join(str(v or "").split())[:80]


def _roles(v):
    out = []
    for r in v if isinstance(v, list) else []:
        t = _text((r.get("name") or r.get("role_name")) if isinstance(r, dict) else r)
        if t and t not in out:
            out.append(t)
    return out


def guilds_of(data):
    """Все серверы из ответа любой вложенности → [{id, name, marks: {вид: [роли]}}]. Формат сайта не описан, поэтому берём гибко."""
    out = []

    def add(d, owner=False):
        name = _text(d.get("guild_name") or d.get("server_name") or d.get("name"))
        gid = str(d.get("guild_id") or d.get("server_id") or d.get("id") or "")
        if not name and not gid.isdigit():
            return
        marks = {k: r for k, _ in ROLE_KEYS if k != "owner" and (r := _roles(d.get(k)))}
        if owner:
            marks["owner"] = []
        out.append({"id": gid if gid.isdigit() else "", "name": name or gid, "marks": marks})

    def walk(v, key="", depth=0):
        if depth > 6:
            return
        if isinstance(v, list):
            for x in v:
                if isinstance(x, dict) and ("guild_name" in x or "server_name" in x or
                                            (re.search("guild|server", key) and ("name" in x or "id" in x))):
                    add(x, key.startswith("owner"))
                elif isinstance(x, (dict, list)):
                    walk(x, key, depth + 1)
        elif isinstance(v, dict):
            for k, x in v.items():
                if isinstance(x, (dict, list)) and not k.endswith("roles"):
                    walk(x, str(k) if not str(k) in ("data", "items", "results") else key, depth + 1)
    walk(data, "guilds" if isinstance(data, list) else "")
    return out


def merge(*lists):
    """Один сервер из разных ответов — одной строкой. Без id склеиваем по названию."""
    out = []
    for g in (x for lst in lists for x in lst):
        old = next((o for o in out if (g["id"] and g["id"] == o["id"]) or
                    (o["name"].lower() == g["name"].lower() and not (g["id"] and o["id"]))), None)
        if old is None:
            out.append({**g, "marks": dict(g["marks"])})
            continue
        old["id"] = old["id"] or g["id"]
        for k, r in g["marks"].items():
            old["marks"][k] = list(dict.fromkeys(old["marks"].get(k, []) + r))
    return out


async def lookup(uid, session=None, force=False):
    """→ {"now": [серверы], "past": [серверы из истории, которых нет среди нынешних]}; SensorError — данных нет."""
    uid, t = int(uid), time.time()
    hit = _cache.get(uid)
    if hit and t - hit[0] < CACHE_SEC and not force:
        return hit[1]
    if not force and t < _state["closed"]:
        raise Closed(_state["why"])
    if t - _state["last"] < GAP:
        raise SensorError("Подожди несколько секунд — сайт не любит частые запросы")
    _state["last"] = t
    own = session is None
    s = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12), headers=UA)
    try:
        info = await get(s, f"/tracker/get-user-info/?content={uid}")
        mutual = await get(s, f"/tracker/get-mutual-guilds/{uid}")
        try:  # история — дополнение: без неё обойдёмся
            hist = await get(s, f"/users/get-latest-events/{uid}?subTab=server_history&limit=20&page=1&sortBy=timestamp&sortOrder=desc")
        except Closed:
            raise
        except SensorError:
            hist = None
    except Closed as e:
        _state.update(closed=t + CLOSED_SEC, why=str(e))
        raise
    finally:
        if own:
            await s.close()
    if info is None and mutual is None:
        raise SensorError("discord-sensor не знает этого человека")
    cur = merge(guilds_of(mutual), guilds_of({k: v for k, v in info.items() if "guild" in k} if isinstance(info, dict) else None))
    ids, names = {g["id"] for g in cur if g["id"]}, {g["name"].lower() for g in cur}
    past = [g for g in merge(guilds_of({"server_events": hist} if isinstance(hist, list) else hist))
            if g["id"] not in ids and g["name"].lower() not in names]
    res = {"now": cur, "past": past}
    _cache[uid] = (t, res)
    for k in [k for k, v in _cache.items() if t - v[0] > CACHE_SEC]:
        del _cache[k]
    _state["closed"] = 0.0
    return res


# ---------- чёрный список серверов ----------
def parse_bad(text):
    """«название или ID | пометка» по строке → [(что, пометка)]."""
    out = []
    for line in str(text or "").replace("\r", "").split("\n"):
        what, _, note = line.partition("|")
        what = _text(what)
        if len(what) >= 3 and what.lower() not in {w.lower() for w, _ in out}:
            out.append((what, _text(note)))
    return out[:MAX_BAD]


def bad_list(db, gid):
    out = parse_bad(db.gget(gid, BAD_KEY))
    for r in db.all("SELECT family FROM relations WHERE guild_id=? AND status='war'", gid):
        if len(_text(r["family"])) >= 3:
            out.append((_text(r["family"]), "война — «Дипломатия»"))
    return out


def match(server, bad):
    """Пометка, если сервер в списке: ID — точно, название — целыми словами («чит» не находит «Читальня»)."""
    for what, note in bad:
        if what.isdigit() and len(what) >= 15:
            if what == server["id"]:
                return note or "в списке"
        elif re.search(rf"(?<!\w){re.escape(what.lower())}(?!\w)", server["name"].lower()):
            return note or f"«{what}»"
    return None


def _line(g, why=None):
    esc = discord.utils.escape_markdown
    bits = [label + (": " + ", ".join(esc(r) for r in g["marks"][k][:4]) if g["marks"][k] else "") for k, label in ROLE_KEYS if k in g["marks"]]
    return f"{'⚠️ ' if why else '• '}**{esc(g['name'])}**" + (f" — {esc(why)}" if why else "") + (f"\n  ↳ {'; '.join(bits)}" if bits else "")


def _cut(lines, limit=1000):
    out, size = [], 0
    for i, x in enumerate(lines):
        if size + len(x) > limit - 30:
            return "\n".join(out) + f"\n…и ещё {len(lines) - i}"
        out.append(x)
        size += len(x) + 1
    return "\n".join(out)


def report(res, bad):
    """→ (есть совпадения, вступление, [(заголовок, текст)])."""
    hits = [(g, w, p) for p, lst in (("", res["now"]), (" (раньше)", res["past"])) for g in lst if (w := match(g, bad))]
    if hits:
        head = f"⚠️ **Совпадений со списком: {len(hits)}.** Это повод спросить, а не приговор."
    elif not bad:
        head = "Список плохих серверов пуст — сверять не с чем. Заполни его на сайте: «Набор» → «🔎 Пробить»."
    elif res["now"] or res["past"]:
        head = "✅ Совпадений со списком плохих серверов нет."
    else:
        head = "Сайт не показал ни одного сервера. Это не значит «чисто» — он видит не всё."
    f = []
    if hits:
        f.append(("⚠️ Совпадения", _cut([_line(g, w + p) for g, w, p in hits])))
    marked = sorted(res["now"], key=lambda g: not g["marks"])
    if marked:
        f.append((f"Серверы сейчас ({len(marked)})", _cut([_line(g) for g in marked])))
    if res["past"]:
        f.append(("Встречались в истории", _cut([_line(g) for g in res["past"]])))
    return bool(hits), head, f


def check_text(text, bad):
    """Текст, который человек сам скопировал со страницы → (строк, [(строка, пометка)])."""
    lines = list(dict.fromkeys(t for x in str(text or "").splitlines() if (t := " ".join(x.split())[:120])))
    return len(lines), [(x, w) for x in lines if (w := match({"id": x if x.isdigit() else "", "name": x}, bad))]


class PasteModal(discord.ui.Modal, title="Сверить со списком"):
    text = discord.ui.TextInput(label="Текст со страницы человека", style=discord.TextStyle.paragraph, max_length=4000,
                                placeholder="Открой серверы человека на discord-sensor, выдели, Ctrl+C — и вставь сюда")

    def __init__(self, name):
        super().__init__()
        self.name = name

    async def on_submit(self, inter: discord.Interaction):
        bad = bad_list(inter.client.db, inter.guild.id)
        n, hits = check_text(self.text.value, bad)
        if not bad:
            msg = "Список плохих серверов пуст — сверять не с чем. Заполни его на сайте: «Набор» → «🔎 Пробить»."
        elif hits:
            msg = f"⚠️ **Совпадений: {len(hits)}.** Это повод спросить, а не приговор.\n" + _cut(
                [f"• **{discord.utils.escape_markdown(x)}** — {discord.utils.escape_markdown(w)}" for x, w in hits], 1500)
        else:
            msg = f"✅ В этом тексте совпадений нет (строк: {n}). Не всё влезло — вставь остальное ещё раз."
        await inter.response.send_message(f"🔎 {discord.utils.escape_markdown(self.name)[:100]}\n{msg}", ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())


class PasteView(discord.ui.View):
    def __init__(self, name):
        super().__init__(timeout=840)
        self.name = name
        self.add_item(discord.ui.Button(label="Открыть discord-sensor", url=HOME))

    @discord.ui.button(label="Вставить текст со страницы", emoji="📋", style=discord.ButtonStyle.primary)
    async def paste(self, inter: discord.Interaction, _):
        await inter.response.send_modal(PasteModal(self.name))


def verdict(raw):
    """Итог «Подтвердить Discord» (applications.sensor) → строка для карточки; None — человек ещё не подтверждал."""
    try:
        d = json.loads(raw or "{}")
    except ValueError:
        return None
    if d.get("skip"):
        return f"⏭ без проверки — пропустил <@{d['skip']}>"
    if "n" not in d:
        return None
    if d["hits"]:
        esc = discord.utils.escape_markdown
        return _cut([f"⚠️ **Совпадений со списком: {len(d['hits'])}** (серверов проверено: {d['n']})"] +
                    [f"• **{esc(n)}** — {esc(w)}" for n, w in d["hits"]])
    if not d.get("bad"):
        return f"Подтвердил (серверов: {d['n']}), но список плохих серверов пуст — сверять не с чем"
    return f"✅ Подтвердил: совпадений нет (серверов проверено: {d['n']})"


async def show(inter, uid, name, app=None):
    """Ответ на кнопку «Пробить» — видит только нажавший."""
    bot, g = inter.client, inter.guild
    if not bot.feature(g, FEATURE):
        return await inter.response.send_message("🔎 Пробив выключен. Включить: сайт → «Набор» → «🔎 Пробить».", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    v, note = PasteView(name), ""
    if app is not None:
        done = verdict(app["sensor"])
        note = f"🛡 **Discord:** {done or 'ещё не подтвердил'}\n"
        if not done:
            ask = discord.ui.Button(label="Попросить подтвердить Discord", emoji="🛡", style=discord.ButtonStyle.success)

            async def asked(i):
                await i.response.defer(ephemeral=True)
                await i.followup.send(await bot.get_cog("Applications").ask_verify(g, app["id"]), ephemeral=True)
            ask.callback = asked
            v.add_item(ask)
    try:
        res = await lookup(uid)
    except SensorError as e:
        return await inter.followup.send(f"{note}🔎 Роли и прошлые серверы: {e}.\n**Если нужны они:**\n1. Открой discord-sensor и найди "
                                         f"человека по ID: `{uid}`\n2. Скопируй со страницы его серверы и роли\n3. Нажми «📋 Вставить текст» — "
                                         "сверю со списком плохих серверов", view=v, ephemeral=True)
    hit, head, fields = report(res, bad_list(bot.db, g.id))
    head = note + head
    e = bot.embed(f"🔎 {name}"[:250], head, 0xC62828 if hit else 0x2E7D32, g)
    for t, x in fields:
        e.add_field(name=t, value=x[:1024], inline=False)
    e.set_footer(text="Данные discord-sensor.com: только публичные серверы, могут быть неполными")
    await inter.followup.send(embed=e, view=v, ephemeral=True)
