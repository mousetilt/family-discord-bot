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

SCAN_MAX = 6000      # сообщений за один вопрос
SCAN_SEC = 35        # секунд на чтение истории
HITS = 160           # строк в ИИ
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
    """Где и когда человек писал (по статистике): [(channel_id, 'YYYY-MM-DD')] — новые сначала."""
    try:
        rows = db.all("SELECT channel_id, day FROM msg_day WHERE guild_id=? AND user_id=? AND day>=? AND n>0 "
                      "ORDER BY day DESC", gid, uid, since_day)
    except Exception:  # noqa: BLE001 — таблицы может не быть
        return []
    return [(r["channel_id"], r["day"]) for r in rows if r["channel_id"] in channels_ok]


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


async def collect(guild, member, who=None, keys=None, days=365, channel=None, db=None):
    """Прочитать историю → (список сообщений dict, сколько прочитано, обрезано ли по бюджету)."""
    import discord
    days = max(1, min(DAYS_MAX, int(days or 365)))
    since = discord.utils.utcnow() - dt.timedelta(days=days)
    chans = [c for c in guild.text_channels
             if c.permissions_for(member).read_message_history and c.permissions_for(guild.me).read_message_history]
    if channel is not None:
        chans = [c for c in chans if c.id == channel]
    by_id = {c.id: c for c in chans}
    keys = keys or []
    found, scanned, cut, t0 = [], 0, False, time.monotonic()

    def want(m):
        if not (m.content or m.embeds or m.attachments):
            return False
        if who is not None and m.author.id != who.id:
            return False
        if keys and who is None:
            return matches(m.content + " " + " ".join((e.description or "") for e in m.embeds), keys)
        return True

    async def read(ch, **kw):
        nonlocal scanned, cut
        try:
            async for m in ch.history(**kw):
                scanned += 1
                if want(m):
                    found.append(_msg(m))
                if scanned >= SCAN_MAX or time.monotonic() - t0 > SCAN_SEC:
                    cut = True
                    return
        except discord.HTTPException:
            return

    days_plan = plan_days(db, guild.id, who.id, since.astimezone(MSK).strftime("%Y-%m-%d"), by_id) \
        if (who is not None and db is not None) else []
    if days_plan:
        for cid, day in days_plan:
            d0 = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=MSK)
            await read(by_id[cid], after=d0 - dt.timedelta(minutes=1), before=d0 + dt.timedelta(days=1), limit=400)
            if cut:
                break
    else:
        chans.sort(key=lambda c: c.last_message_id or 0, reverse=True)
        per = max(200, SCAN_MAX // max(1, len(chans)))
        for ch in chans:
            await read(ch, after=since, limit=per, oldest_first=False)
            if cut:
                break
    found.sort(key=lambda m: m["ts"])
    return found, scanned, cut


def pick(found, keys, limit=HITS):
    """Что отдать ИИ: совпадения по словам (если они есть) + свежие, не больше limit."""
    if keys:
        hit = [m for m in found if matches(m["text"], keys)]
        if hit:
            rest = [m for m in found if m not in hit][-max(0, limit - len(hit)) // 3:] if len(hit) < limit else []
            found = sorted(hit[-limit:] + rest, key=lambda m: m["ts"])
    return found[-limit:]


async def answer(ai, question, msgs, scanned, cut, who_name=None):
    """→ готовый текст ответа (со ссылками на найденное)."""
    from .ai import parse_json
    if not msgs:
        whom = f" от {who_name}" if who_name else ""
        return (f"🔎 Прочитал {scanned} сообщений{whom} в доступных тебе каналах — ничего подходящего не нашёл."
                + (" Читал не всё (слишком много истории) — уточни канал или период." if cut else ""))
    blob = "\n".join(fmt_line(i + 1, m) for i, m in enumerate(msgs))[-14000:]
    try:
        raw = await ai.ask(SYSTEM, f"ВОПРОС: {question[:500]}\n\nНАЙДЕННЫЕ СООБЩЕНИЯ:\n{blob}", max_tokens=600,
                           json_mode=True)
        d = parse_json(raw)
    except Exception:  # noqa: BLE001 — ИИ лёг: отдаём сами находки
        d = None
    if not isinstance(d, dict) or not str(d.get("answer") or "").strip():
        last = msgs[-3:]
        return "🔎 Нашёл вот что:\n" + "\n".join(f"• {fmt_line(i + 1, m)[:200]} — {m['url']}" for i, m in enumerate(last))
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
    if cut:
        text += "\n-# Читал не всю историю (её много) — для точности назови канал или период."
    return text
