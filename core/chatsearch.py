# -*- coding: utf-8 -*-
"""Поиск по истории чата: «когда Владимир писал, что улетел?», «сколько дней прошло с …», «кто говорил про …».

Как работает: Discord-история читается вживую (бот текст сообщений НЕ хранит), но только в каналах,
которые автор вопроса сам может читать. Если спросили про конкретного человека — статистика `msg_day` (stats.py)
подсказывает, в каких каналах и в какие дни он писал, и бот читает только эти дни; иначе — свежие каналы по
очереди. Бюджет: ≤ SCAN_MAX сообщений и ≤ SCAN_SEC секунд. Найденное (≤ HITS строк) → ИИ отвечает на вопрос,
зная сегодняшнюю дату (ai.with_date), и указывает номера сообщений — бот прикладывает ссылки на них.
Модуль `assistant:history` (по умолчанию вкл)."""
import datetime as dt
import re
import time

SCAN_MAX = 15000     # сообщений за один вопрос
SCAN_SEC = 55        # секунд на чтение истории
HITS = 160           # строк в ИИ
BLOB = 14000         # …и знаков
DAYS_MAX = 400
MSK = dt.timezone(dt.timedelta(hours=3))

SYSTEM = """Ты — Швейцар, помощник RP-семьи в Discord. Тебе дан ВОПРОС и найденные сообщения из истории чатов
сервера (номер, дата и время по МСК, канал, автор, текст). Ответь на вопрос ТОЛЬКО по этим сообщениям: когда, кто,
что сказал. Если спрашивают «сколько прошло» — посчитай дни от даты сообщения до сегодняшней даты (она указана
ниже) и назови и дату, и число дней. Если подходящего сообщения нет — честно скажи, что в доступной истории не
нашёл, и что поиск видит только каналы, которые видит спросивший. Не выдумывай сообщений. Коротко, в своём
характере. Верни JSON: {"answer": "ответ (до 900 знаков)", "refs": [номера 1–3 самых подходящих сообщений]}"""

_END = re.compile(r"(иями|ями|ами|ого|его|ому|ему|ыми|ими|ешь|ете|ишь|ите|ует|ют|ят|ла|ли|ло|ть|ся|сь|ой|ей|ий|ый|"
                  r"ая|яя|ое|ее|ые|ие|ую|юю|ом|ем|ам|ям|ах|ях|ов|ев|а|я|о|е|ы|и|у|ю|ь)$")


def stems(words):
    """Слова → корни для поиска подстрокой: «улетел», «уехал» → «улете», «уеха»; короче 3 букв — выкидываем."""
    out = []
    for w in words or []:
        for part in re.findall(r"[а-яёa-z0-9]+", str(w).lower().replace("ё", "е")):
            s = part
            if len(s) > 5:
                s = _END.sub("", s) or s
            if len(s) >= 3 and s not in out:
                out.append(s)
    return out[:12]


def matches(text, keys):
    t = str(text or "").lower().replace("ё", "е")
    return any(k in t for k in keys)


def fmt_line(i, m):
    """m: dict(ts, channel, author, text) → строка для ИИ."""
    when = dt.datetime.fromtimestamp(m["ts"], MSK).strftime("%d.%m.%Y %H:%M")
    return f"{i}. [{when}] #{m['channel']} {m['author']}: {m['text']}"


def plan_days(db, gid, uid, since_day, channels_ok):
    """Где, когда и сколько человек писал (по статистике): [(channel_id, 'YYYY-MM-DD', n)] — новые сначала."""
    try:
        rows = db.all("SELECT channel_id, day, n FROM msg_day WHERE guild_id=? AND user_id=? AND day>=? AND n>0 "
                      "ORDER BY day DESC", gid, uid, since_day)
    except Exception:  # noqa: BLE001 — таблицы может не быть
        return []
    return [(r["channel_id"], r["day"], r["n"]) for r in rows if r["channel_id"] in channels_ok]


def _msg(m):
    text = m.content or ""
    if m.embeds:
        e = m.embeds[0]
        text = f"{text} {e.title or ''} {e.description or ''}"
    if m.attachments and not text.strip():
        text = "[вложение]"
    return {"ts": int(m.created_at.timestamp()), "channel": getattr(m.channel, "name", "?"),
            "author": "бот" if m.author.bot else m.author.display_name, "aid": m.author.id,
            "text": " ".join(text.split())[:300], "url": m.jump_url}


async def collect(guild, member, who=None, keys=None, days=365, channel=None, db=None, names=None):
    """Прочитать историю → (сообщения dict, info{scanned, cut, oldest}).
    Шаг 1 (спросили про человека): его сообщения в днях и каналах, где он писал (по статистике msg_day).
    Шаг 2 (есть слова, а среди его сообщений совпадений нет, или человек не указан): все видимые каналы подряд —
    сообщения со словами или с его именем («Вова уехал» мог написать и другой)."""
    import discord
    days = max(1, min(DAYS_MAX, int(days or 365)))
    since = discord.utils.utcnow() - dt.timedelta(days=days)
    chans = [c for c in guild.text_channels
             if c.permissions_for(member).read_message_history and c.permissions_for(guild.me).read_message_history]
    if channel is not None:
        chans = [c for c in chans if c.id == channel]
    by_id = {c.id: c for c in chans}
    keys = keys or []
    name_keys = stems(list(names or []) + ([who.display_name, getattr(who, "name", "")] if who is not None else []))
    found, seen, info, t0 = [], set(), {"scanned": 0, "cut": False, "oldest": None}, time.monotonic()

    def text_of(m):
        return (m.content or "") + " " + " ".join((e.description or "") for e in m.embeds)

    async def read(ch, want, enough=None, **kw):
        """enough — столько подходящих сообщений там и должно быть: нашли все — дальше не читаем."""
        got = 0
        try:
            async for m in ch.history(**kw):
                info["scanned"] += 1
                ts = int(m.created_at.timestamp())
                info["oldest"] = ts if info["oldest"] is None else min(info["oldest"], ts)
                if m.id not in seen and (m.content or m.embeds or m.attachments) and want(m):
                    seen.add(m.id)
                    found.append(_msg(m))
                    got += 1
                    if got == enough:
                        return
                if info["scanned"] >= SCAN_MAX or time.monotonic() - t0 > SCAN_SEC:
                    info["cut"] = True
                    return
        except discord.HTTPException:
            return

    # шаг 1 — сообщения самого человека
    if who is not None:
        plan = plan_days(db, guild.id, who.id, since.astimezone(MSK).strftime("%Y-%m-%d"), by_id) if db else []
        mine = lambda m: m.author.id == who.id  # noqa: E731
        if plan:
            today = dt.datetime.now(MSK).strftime("%Y-%m-%d")
            for cid, day, n in plan:
                d0 = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=MSK)
                await read(by_id[cid], mine, after=d0 - dt.timedelta(minutes=1), before=d0 + dt.timedelta(days=1),
                           limit=None, enough=n if day != today else None)  # сутки — до конца: предел один на весь вопрос
                if info["cut"]:
                    break
        elif not keys:
            for ch in sorted(chans, key=lambda c: c.last_message_id or 0, reverse=True):
                await read(ch, mine, after=since, limit=max(300, SCAN_MAX // max(1, len(chans))), oldest_first=False)
                if info["cut"]:
                    break
    # шаг 2 — по словам и имени во всех каналах
    if keys and not info["cut"] and not any(matches(m["text"], keys) for m in found):
        allk = keys + [k for k in name_keys if k not in keys]

        def hit(m):
            t = text_of(m)
            if who is not None and m.author.id == who.id:
                return matches(t, keys)
            return matches(t, allk) if who is None else (matches(t, keys) and matches(t + " " + m.author.display_name,
                                                                                       name_keys or keys))
        per = max(500, (SCAN_MAX - info["scanned"]) // max(1, len(chans)))
        for ch in sorted(chans, key=lambda c: c.last_message_id or 0, reverse=True):
            await read(ch, hit, after=since, limit=per, oldest_first=False)
            if info["cut"]:
                break
    found.sort(key=lambda m: m["ts"])
    return found, info


def pick(found, keys, limit=HITS, chars=BLOB):
    """Что отдать ИИ: сначала совпадения по словам (свежие важнее), остаток места — прочими свежими. Не больше limit строк и
    chars знаков: ради болтовни без нужных слов совпадение не выкидываем."""
    hit = [m for m in found if matches(m["text"], keys)] if keys else []
    rest = [m for m in found if m not in hit]
    if hit:
        rest = rest[-(max(0, limit - len(hit)) // 3):] if limit - len(hit) >= 3 else []
    out = []
    for m in hit[::-1] + rest[::-1]:
        size = len(fmt_line(limit, m)) + 1
        if len(out) >= limit or size > chars:
            break
        chars -= size
        out.append(m)
    return sorted(out, key=lambda m: m["ts"])


async def answer(ai, question, msgs, info, who_name=None):
    """→ готовый текст ответа (со ссылками на найденное) + строка «сколько прочитано»."""
    from .ai import parse_json
    scanned, cut = info.get("scanned", 0), info.get("cut")
    since = (dt.datetime.fromtimestamp(info["oldest"], MSK).strftime("%d.%m.%Y") if info.get("oldest") else None)
    cover = f"-# Прочитал {scanned} сообщений" + (f" (с {since})" if since else "") + \
        (" — не всю историю, её много: для точности назови канал или период" if cut else "")
    if not msgs:
        whom = f" от {who_name} или про него" if who_name else ""
        return f"🔎 Ничего подходящего{whom} в доступных тебе каналах не нашёл.\n{cover}"
    blob = "\n".join(fmt_line(i + 1, m) for i, m in enumerate(msgs))  # сколько влезает — решил pick()
    try:
        raw = await ai.ask(SYSTEM, f"ВОПРОС: {question[:500]}\n\nНАЙДЕННЫЕ СООБЩЕНИЯ:\n{blob}", max_tokens=600,
                           json_mode=True)
        d = parse_json(raw)
    except Exception:  # noqa: BLE001 — ИИ лёг: отдаём сами находки
        d = None
    if not isinstance(d, dict) or not str(d.get("answer") or "").strip():
        last = msgs[-3:]
        return ("🔎 Нашёл вот что:\n" + "\n".join(f"• {fmt_line(i + 1, m)[:200]} — {m['url']}"
                                                for i, m in enumerate(last)) + "\n" + cover)
    text = str(d["answer"]).strip()[:900]
    refs = []
    for r in (d.get("refs") or [])[:3]:
        try:
            n = int(r)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= len(msgs) and msgs[n - 1]["url"] not in refs:
            refs.append(msgs[n - 1]["url"])
    if refs:
        text += "\n" + "\n".join(f"↪ {u}" for u in refs)
    return text + "\n" + cover
