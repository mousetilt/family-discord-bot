# -*- coding: utf-8 -*-
"""Сайт: чтение форм и входы людей.

`form(request)` — единственный способ прочитать форму: битое тело запроса — это ответ 400, а не «ошибка бота» с отчётом.
Входы: сервер помнит только погашенные (`web_gone`) — вышел, нажал «Выйти на всех устройствах», ссылка входа уже использована."""
import time
import urllib.parse

from aiohttp import http_exceptions, web

SCHEMA = "CREATE TABLE IF NOT EXISTS web_gone(key TEXT PRIMARY KEY, ts REAL NOT NULL, e INTEGER NOT NULL)"
BODY_MAX = 9 * 1024 * 1024  # весь запрос: картинка до 8 МБ и поля формы
SAVE_TABS = {"rolemap": "roles", "face": "design", "chanmap": "channels", "send": "post", "redeem": "plan", "pay": "plan", "rolenew": "roles",
             "persona_ai": "persona", "persona_hard": "persona", "ask": "assistant", "build": "setup", "aiscan": "setup"}


async def form(request):
    try:
        return await request.post()
    except web.HTTPException:
        raise
    except (ValueError, LookupError, http_exceptions.HttpProcessingError) as e:
        raise web.HTTPBadRequest() from e


def ensure(db):
    db.c.execute(SCHEMA)


def retire(db, key, until):
    """Погасить вход или одноразовую ссылку. True — погасили мы, False — уже была погашена. Переживает перезапуск бота."""
    now = time.time()
    db.q("DELETE FROM web_gone WHERE e<?", int(now))
    return db.q("INSERT OR IGNORE INTO web_gone(key, ts, e) VALUES(?,?,?)", key, now, int(until)).rowcount == 1


def sess_key(s):
    return f"s:{s['u']}:{s.get('c') or s['e']}"


def retire_all(db, uid, until):
    db.q("INSERT INTO web_gone(key, ts, e) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET ts=excluded.ts, e=excluded.e",
         f"all:{uid}", time.time(), int(until))


def is_gone(db, s, started):
    r = db.one("SELECT 1 FROM web_gone WHERE key=? OR (key=? AND ts>=?)", sess_key(s), f"all:{s['u']}", started)
    return r is not None


def page_of(request):
    """Страница, на которую вернуть после входа. Адрес отправки формы и данных (.json) сам по себе не страница — берём ту,
    с которой пришли; её нет — вкладку этой формы."""
    if request.method in ("GET", "HEAD") and not request.path.endswith(".json"):
        return request.path_qs
    try:
        ref = urllib.parse.urlsplit(request.headers.get("Referer", ""))
        q = [(k, v) for k, v in urllib.parse.parse_qsl(ref.query) if k not in ("saved", "err")]
    except ValueError:
        return "/"
    if ref.path and ref.path != "/":
        return ref.path + ("?" + urllib.parse.urlencode(q) if q else "")
    return tab_of(request.path) or "/"


def tab_of(path):
    """/g/5/texts → /g/5?tab=texts (адрес отправки формы → её вкладка) или None."""
    p = path.strip("/").split("/")
    return f"/g/{p[1]}?tab={SAVE_TABS.get(p[2], p[2])}" if len(p) >= 3 and p[0] == "g" and p[1].isdecimal() else None
