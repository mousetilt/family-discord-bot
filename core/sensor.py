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

from . import config
from .net import TooBig, read_limited

BASE = "https://discord-sensor.com/api"
HOME = "https://discord-sensor.com"
UA = {"User-Agent": "ShveicarBot/1.0", "Accept": "application/json"}
BAD_KEY = "sensor:bad"
FEATURE = "hr:sensor"
MUST_KEY = "sensor:must"  # 1 — заявка уходит рекрутёрам только после «Подтвердить Discord»
WHO_KEY = "sensor:who"  # кому доступен пробив: {roles, users}; нет — кадры и руководство
PROBE_DAYS = 30  # итог проверки без заявки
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
            body = await read_limited(r, 2_000_000)
            if r.headers.get("cf-mitigated") or r.status in (401, 403, 429):
                raise Closed("discord-sensor не пускает бота" + (" — слишком много запросов" if r.status == 429 else
                                                                  f" (проверка «вы не бот», код {r.status})"))
            if r.status == 404:
                return None
            if r.status != 200:
                raise SensorError(f"discord-sensor ответил ошибкой {r.status}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise SensorError("discord-sensor не отвечает") from e
    except TooBig as e:
        raise SensorError("discord-sensor прислал слишком длинный ответ") from e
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


INVITE = re.compile(r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([\w-]{2,40})/?$", re.I)


async def resolve_invites(bot, items):
    """Приглашения в списке → ID сервера (название — в пометку). Бот на сервер не заходит. → (список, [что не открылось])."""
    out, lost = [], []
    for what, note in items:
        m = INVITE.match(what)
        if m and len(lost) < 10:
            try:
                g = (await bot.fetch_invite(m[1], with_counts=False)).guild
            except (discord.HTTPException, ValueError):
                g = None
            if g is None:
                lost.append(what)
            else:
                what, note = str(g.id), " — ".join(x for x in (_text(str(g.name).replace("|", " ")), note) if x)
        if what.lower() not in {w.lower() for w, _ in out}:
            out.append((what, note))
    return out, lost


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


def with_past(raw, new, here=None):
    """Подтвердил ещё раз: прошлые совпадения не теряем — иначе вышел с сервера, открыл ссылку снова, и карточка чистая.
    here — {ID: название} серверов человека сейчас: остался на сервере, а пометку или список сменила семья — это не «вышел»."""
    try:
        old = json.loads(raw or "{}")
    except ValueError:
        old = {}
    if "n" not in old:
        return new
    here, names = here or {}, set((here or {}).values())
    now = {h[0] for h in new["hits"]} | {h[2] for h in new["hits"] if len(h) > 2}
    past = {}
    for n, w, t, i in [(*h[:3], h[3] if len(h) > 3 else "") for h in old.get("past", [])] + \
            [(h[0], h[1], old.get("t", 0), h[2] if len(h) > 2 else "") for h in old.get("hits", [])]:
        if not ((i and (i in here or i in now)) or (not i and (n in names or n in now))):
            past[i or n] = [n, w, t, i]
    return {**new, "past": list(past.values())[:20], "times": old.get("times", 1) + 1}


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
    esc = discord.utils.escape_markdown
    if d.get("past"):  # в прошлый раз совпадение было, сейчас его нет — это само по себе ответ
        gone = [f"• **{esc(h[0])}** — {esc(h[1])} (<t:{int(h[2])}:d>)" for h in d["past"]]
        left = all(len(h) > 3 and h[3] for h in d["past"])  # ID сервера знаем — вышел точно; иначе сервер мог просто сменить название
        return _cut([f"⚠️ **Проверялся {d['times']} раза, раньше было совпадений: {len(gone)}** — " +
                     ("потом вышел с сервера:" if left else "сейчас их нет:")] + gone +
                    [f"Сейчас совпадений: {len(d['hits'])} (серверов: {d['n']})"] + [f"• **{esc(h[0])}** — {esc(h[1])}" for h in d["hits"]])
    if d["hits"]:
        return _cut([f"⚠️ **Совпадений со списком: {len(d['hits'])}** (серверов проверено: {d['n']})"] +
                    [f"• **{esc(h[0])}** — {esc(h[1])}" for h in d["hits"]])
    if not d.get("bad"):
        return f"Подтвердил (серверов: {d['n']}), но список плохих серверов пуст — сверять не с чем"
    return f"✅ Подтвердил: совпадений нет (серверов проверено: {d['n']})"


# ---------- кому доступен пробив ----------
def who(db, gid):
    """None — по умолчанию (кадры и руководство), иначе {"roles": [id], "users": [id]} — выбор владельца сервера."""
    try:
        d = json.loads(db.gget(gid, WHO_KEY) or "null")
    except ValueError:
        return None
    return {k: [int(x) for x in d.get(k, [])] for k in ("roles", "users")} if isinstance(d, dict) else None


def allowed(bot, member):
    g = member.guild
    if member.id == g.owner_id:
        return True
    w = who(bot.db, g.id)
    if w is None:
        return bool(bot.has(member, config.HR))
    return member.id in w["users"] or any(r.id in w["roles"] for r in member.roles)  # права админа доступа не дают


# ---------- проверка без заявки ----------
def probe_row(db, gid, uid):
    return db.one("SELECT * FROM probes WHERE guild_id=? AND user_id=?", gid, uid)


def start_probe(db, gid, uid, by):
    """Ссылка «Подтвердить Discord» живёт, пока есть запись; прошлый итог остаётся до нового."""
    db.q("INSERT INTO probes(guild_id, user_id, asked_by, ts) VALUES(?,?,?,?) ON CONFLICT(guild_id, user_id) DO UPDATE SET "
         "asked_by=excluded.asked_by, ts=excluded.ts", gid, uid, by, int(time.time()))


def prune(db):
    db.q("DELETE FROM probes WHERE ts<?", int(time.time()) - PROBE_DAYS * 86400)


def link_view(bot, g, uid):
    """Кнопка-ссылка человеку или None, если вход через Discord у бота не настроен."""
    site = bot.get_cog("Web")
    url = site.verify_link({"id": 0, "user_id": uid, "guild_id": g.id}) if site else None
    if not url:
        return None
    v = discord.ui.View()
    v.add_item(discord.ui.Button(label="Подтвердить Discord", emoji="🛡", url=url))
    return v


async def ask_member(bot, g, member, by):
    """ЛС участнику сервера с просьбой подтвердить Discord — не чаще раза в 12 часов."""
    old, v = probe_row(bot.db, g.id, member.id), link_view(bot, g, member.id)
    if member.bot:
        return "Это бот."
    if old and time.time() - old["ts"] < 12 * 3600:
        return "Уже просили недавно — подожди ответа."
    if not v:
        return "Не настроен вход через Discord на сайте бота — это делает владелец бота: `/бот сайт`."
    start_probe(bot.db, g.id, member.id, by.id)
    try:
        await member.send(f"🛡 Руководство **{g.name}** просит подтвердить Discord — **по желанию**. Бот сверит твои серверы со списком "
                          "нежелательных (читы, враждебные семьи). Семья увидит только совпадения и число серверов.", view=v)
    except discord.HTTPException:
        bot.db.q("UPDATE probes SET ts=0 WHERE guild_id=? AND user_id=?", g.id, member.id)
        return "❌ Личка у человека закрыта."
    return "✅ Попросил в личке. Подтвердит — пришлю итог тебе в ЛС."


async def tell_result(bot, g, uid):
    """Человек подтвердил Discord без заявки → итог тому, кто просил (если доступ у него ещё есть)."""
    r = probe_row(bot.db, g.id, uid)
    by = g.get_member(r["asked_by"]) if r else None
    if not by or not allowed(bot, by):
        return False
    try:
        await by.send(f"🔎 <@{uid}> в **{g.name}**\n{verdict(r['sensor'])}", allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        return False
    return True


async def show(inter, uid, name, app=None):
    """Ответ на «Пробить» (заявка, карточка, /пробить) — видит только нажавший."""
    bot, g, db = inter.client, inter.guild, inter.client.db
    if not bot.feature(g, FEATURE):
        return await inter.response.send_message("🔎 Пробив выключен. Включить: сайт → «Набор» → «🔎 Пробить».", ephemeral=True)
    if not allowed(bot, inter.user):
        return await inter.response.send_message("⛔ Пробив тебе не открыт. Кому можно, решает владелец сервера.", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    v, me = PasteView(name), uid == inter.user.id
    row = app if app is not None else probe_row(db, g.id, uid)
    done = verdict(row["sensor"]) if row else None
    member = g.get_member(uid)
    note = f"🛡 **Discord:** {done or 'ещё не подтвердил'}\n"
    if app is None and me:
        link = link_view(bot, g, uid)
        if link:
            start_probe(db, g.id, uid, uid)
            for b in link.children:
                v.add_item(b)
            note += "Проверь себя кнопкой «🛡 Подтвердить Discord» — итог пришлю в личку.\n"
        else:
            note += "Вход через Discord у бота не настроен: `/бот сайт`.\n"
    elif (app is not None and not done) or (app is None and member):
        ask = discord.ui.Button(label="Попросить подтвердить Discord", emoji="🛡", style=discord.ButtonStyle.success)

        async def asked(i):
            await i.response.defer(ephemeral=True)
            await i.followup.send(await (bot.get_cog("Applications").ask_verify(g, app["id"]) if app is not None else
                                         ask_member(bot, g, member, i.user)), ephemeral=True)
        ask.callback = asked
        v.add_item(ask)
    try:
        res = await lookup(uid)
    except SensorError as e:
        return await inter.followup.send(f"🔎 **{discord.utils.escape_markdown(name)}**\n{note}\nРоли и прошлые серверы: {e}. Если нужны они — "
                                         f"открой discord-sensor, найди человека по ID `{uid}`, скопируй его серверы и нажми «📋 Вставить "
                                         "текст»: сверю со списком.", view=v, ephemeral=True)
    hit, head, fields = report(res, bad_list(db, g.id))
    e = bot.embed(f"🔎 {name}"[:250], note + head, 0xC62828 if hit else 0x2E7D32, g)
    for t, x in fields:
        e.add_field(name=t, value=x[:1024], inline=False)
    e.set_footer(text="Данные discord-sensor.com: только публичные серверы, могут быть неполными")
    await inter.followup.send(embed=e, view=v, ephemeral=True)
