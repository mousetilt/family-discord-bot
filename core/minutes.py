# -*- coding: utf-8 -*-
"""Протокол собрания: запись расшифровки в базу (переживает перезапуск бота) и черновой отчёт ИИ.

Расшифровку пишет голосовой Швейцар (cogs/jarvis.py) — каждая распознанная фраза сразу строкой в meeting_lines.
Отчёт: короткое собрание — один запрос к ИИ; длинное — сначала конспект по частям, потом отчёт из конспектов
(иначе ИИ увидел бы только конец)."""
import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER, started_at INTEGER,
    ended_at INTEGER, started_by INTEGER, auto INTEGER DEFAULT 0, status TEXT DEFAULT 'open',
    skipped INTEGER DEFAULT 0, people TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS meeting_lines(
    guild_id INTEGER NOT NULL, meeting_id INTEGER NOT NULL, ts INTEGER, user_id INTEGER, text TEXT);
CREATE INDEX IF NOT EXISTS meeting_lines_m ON meeting_lines(meeting_id);
"""
KEEP_DAYS = 90
MSK = 3 * 3600

REPORT = (
    "Ты секретарь собрания RP-семьи «{family}». Ниже — расшифровка голосового собрания (автоматическое распознавание "
    "речи: возможны ошибки в словах и именах). Составь ЧЕРНОВОЙ отчёт по-русски, Markdown, с такими разделами:\n"
    "**📌 Коротко** — 2–3 предложения: о чём было собрание.\n"
    "**👥 Кто говорил** — имена как в расшифровке.\n"
    "**🗣 Обсуждали** — темы по порядку; по каждой — кто что предлагал, 1–3 пункта.\n"
    "**✅ Решения** — что решили. Если явно ничего не решили — так и напиши.\n"
    "**📋 Поручения** — кто · что · к какому сроку.\n"
    "**❓ Открытые вопросы** — что не решили или отложили.\n"
    "Пиши ТОЛЬКО то, что реально прозвучало, ничего не додумывай. Неразборчивое помечай (?). До 3500 знаков.")
PART = ("Это часть {n} из {m} расшифровки собрания RP-семьи (распознавание речи, возможны ошибки). Законспектируй её "
        "подробно по пунктам: кто что сказал и предлагал, решения, поручения со сроками, спорные моменты. Ничего не "
        "выдумывай. До 2500 знаков.")


def open_meeting(db, guild_id, channel_id, by, auto, people=()):
    db.q("INSERT INTO meetings(guild_id, channel_id, started_at, started_by, auto, people) VALUES(?,?,?,?,?,?)",
         guild_id, channel_id, int(time.time()), by, 1 if auto else 0, json.dumps(sorted(set(people))))
    return db.one("SELECT MAX(id) m FROM meetings WHERE guild_id=?", guild_id)["m"]


def add_line(db, mid, guild_id, uid, text, ts=None):
    """ts — когда фразу НАЧАЛИ говорить, с долями секунды: по нему стоит порядок в протоколе (распознают вразнобой)."""
    db.q("INSERT INTO meeting_lines(guild_id, meeting_id, ts, user_id, text) VALUES(?,?,?,?,?)",
         guild_id, mid, round(ts or time.time(), 3), uid, (text or "")[:1000])


def add_skipped(db, mid, n):
    """Ещё n фраз собрания не распознано — для честной строки в отчёте."""
    db.q("UPDATE meetings SET skipped=skipped+? WHERE id=?", n, mid)


def add_people(db, mid, ids):
    row = db.one("SELECT people FROM meetings WHERE id=?", mid)
    if not row:
        return
    try:
        have = set(json.loads(row["people"] or "[]"))
    except ValueError:
        have = set()
    new = have | {int(i) for i in ids}
    if new != have:
        db.q("UPDATE meetings SET people=? WHERE id=?", json.dumps(sorted(new)), mid)


def people(row):
    try:
        return [int(x) for x in json.loads(row["people"] or "[]")]
    except (ValueError, TypeError):
        return []


def lines(db, mid):
    return [(r["ts"], r["user_id"], r["text"]) for r in
            db.all("SELECT ts, user_id, text FROM meeting_lines WHERE meeting_id=? ORDER BY ts, rowid", mid)]


def hhmm(ts):
    return time.strftime("%H:%M", time.gmtime(int(ts) + MSK))


def transcript(rows, name):
    """[(ts, uid, текст)] → «[20:05] Петя: …». Подряд идущие фразы одного человека склеиваем в одну строку."""
    out = []
    for ts, uid, text in rows:
        text = (text or "").strip()
        if not text:
            continue
        if out and out[-1][1] == uid and ts - out[-1][3] < 60:
            out[-1][2] += " " + text
            out[-1][3] = ts
        else:
            out.append([ts, uid, text, ts])
    return "\n".join(f"[{hhmm(ts)}] {name(uid)}: {text}" for ts, uid, text, _ in out)


def header(row, name, ended=None):
    start, end = int(row["started_at"] or 0), int(ended or row["ended_at"] or time.time())
    mins = max(1, (end - start) // 60)
    day = time.strftime("%d.%m.%Y", time.gmtime(start + MSK))
    who = ", ".join(name(u) for u in people(row)) or "—"
    return f"Собрание {day}, {hhmm(start)}–{hhmm(end)} МСК ({mins} мин)\nБыли в войсе: {who}"


def chunks(text, size):
    """Режем по строкам на куски не длиннее size (строку длиннее size — по size)."""
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > size:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:size])
            line = line[size:]
        if cur and len(cur) + 1 + len(line) > size:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


async def report(ai, family, raw, budget=14000, max_parts=10):
    """Черновой отчёт ИИ по расшифровке (или None, если ИИ нет/не ответил)."""
    if not ai or not getattr(ai, "on", False) or not raw.strip():
        return None
    system = REPORT.format(family=family)
    if len(raw) <= budget:
        return await ai.ask(system, raw, max_tokens=2000, smart=True)
    size = max(budget, len(raw) // max_parts + 1)
    parts = chunks(raw, size)
    notes = []
    for i, p in enumerate(parts, 1):
        try:
            n = await ai.ask(PART.format(n=i, m=len(parts)), p, max_tokens=1500, smart=True)
        except Exception:  # noqa: BLE001 — одна часть не далась — остальные всё равно в отчёт
            n = None
        notes.append(f"— Часть {i} ({p[1:6] if p.startswith('[') else ''}) —\n{n or '(ИИ не ответил по этой части)'}")
    return await ai.ask(system + "\nНиже не сама расшифровка, а конспекты её частей по порядку.", "\n\n".join(notes),
                        max_tokens=2000, smart=True)


def cleanup(db, live=()):
    """Убрать расшифровки старше срока. live — собрания, которые пишутся прямо сейчас: остальные «открытые» дольше суток
    никто не ведёт (бота убрали с сервера) — закрываем."""
    now = int(time.time())
    for r in db.all("SELECT id FROM meetings WHERE status='open' AND started_at<?", now - 86400):
        if r["id"] not in live:
            db.q("UPDATE meetings SET status='done', ended_at=COALESCE(ended_at, started_at) WHERE id=?", r["id"])
    ids = [r["id"] for r in db.all("SELECT id FROM meetings WHERE started_at<? AND status<>'open'", now - KEEP_DAYS * 86400)]
    for i in ids:
        db.q("DELETE FROM meeting_lines WHERE meeting_id=?", i)
        db.q("DELETE FROM meetings WHERE id=?", i)
