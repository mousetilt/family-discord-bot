# -*- coding: utf-8 -*-
"""Сайт-панель бота (Фаза 6, тестовая версия). Веб-сервер — прямо в процессе бота (aiohttp), та же база, что у
команд: поменял на сайте — сразу видно в Discord, и наоборот. Команды Discord НЕ убираются — сайт дополнительный.

Хостинг: bot-hosting.net даёт порт (переменная SERVER_PORT) и бесплатный HTTPS-адрес (вкладка «Домены»,
у нас — https://shveicar.apps.bot-hosting.cloud). Вход — «Войти через Discord» (OAuth2, только scope identify:
сайт узнаёт ID и имя, паролей не видит). Client Secret приложения Discord владелец вводит сам: «Окружение» хоста
(DISCORD_CLIENT_SECRET) или модалкой `/бот сайт` (хранится зашифрованным, core/secret.py, в копии базы не уходит).

Кто что видит: владелец сервера, Глава и заместитель — свою семью (те же права, что у /настройки).
Владелец бота (владелец главного сервера + dev:user) — ещё и раздел «Бот»: все семьи, ошибки, версия.
Сессия — подписанная кука (HMAC, ключ из окружения хоста), форма — с CSRF-токеном. Ничего не выполняет, кроме
фиксированных действий над настройками (как и панель maintenance.py)."""
import asyncio
import base64
import collections
import hashlib
import hmac
import html
import inspect
import json
import logging
import os
import secrets as pysecrets
import time
import re
import urllib.parse
import zlib

import aiohttp
import discord
from aiohttp import web
from aiohttp.http_exceptions import HttpProcessingError
from discord import app_commands
from discord.ext import commands
from yarl import URL

from core import addressing, aicost, layout, livepanel, secret, sitepost, uploads, webform
from core.botcore import owner_ids, safe_dm
from core.parse import as_id
from core.webform import form as read_form
from core.webpub import PublicPages
from core.webvoice import VoicePages
from core import webstyle
from core import webfamily
from core.webfamily import FamilyPages
from core.weblayout import LayoutPages
from core.websetup import SetupPages
from core.webpeople import PeoplePages
from core.webbilling import BillingPages
from core.webapi import ApiPages, DraftButton
from core.mcpactions import JobButton
from core.webmcp import McpPages
from core.webface import FacePages
from core import webapi, webmcp
from core.webpersona import PersonaPages
from core.webhelp import HelpPages
from core.webmanage import ManagePages
from core.webrecruit import RecruitPages
from core.webverify import PREFIX as VERIFY, VerifyPages
from core.webconsole import ConsolePages
from core.webgame import GamePages
from core import webdesign
from core.webdesign import DesignPages
from core.webdm import ensure as dm_ensure
from core.family import (FIELDS, MODULES, NUMBER_GROUPS, NUMBERS, TEXTS, action_on, module_on, set_action,
                         set_module)

log = logging.getLogger("web")

API = "https://discord.com/api/v10"
SESSION_DAYS = 7   # не заходил столько — войди снова; пока пользуется сайтом, срок продлевается
SESSION_MAX = 30   # но не дольше стольких дней с самого входа
COOKIE = "shv_s"
STATE_COOKIE = "shv_st"
DEFAULT_URL = "https://shveicar.apps.bot-hosting.cloud"  # псевдоним на bot-hosting.net (вкладка «Домены»)
AUDIT_SCHEMA = """CREATE TABLE IF NOT EXISTS web_audit(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER, user_name TEXT, text TEXT,
    ts INTEGER NOT NULL);"""
MOD_NUMBERS = {  # числа, которые показываем прямо в карточке модуля (вкладка «Модули»)
    "assistant": ("follow_sec", "claude_daily", "steps_cents", "image_daily", "image_person"),
    "persona": ("visit_from", "visit_to", "alone_min", "greet_hours"),
    "hr": ("probation_days", "warn_limit", "warn_days", "exam_questions", "exam_pass", "exam_time", "exam_retry",
           "app_ping_hours", "auto_idle_days"),
    "reports": ("digest_days",),
    "events": ("choice_remind_hours", "photo_hours"),
    "journal": ("journal_days",),
}
TABS = (("overview", "🏠", "Обзор"), ("setup", "🚀", "Мастер"), ("check", "🩺", "Проверка"), ("modules", "🧩", "Модули"),
        ("numbers", "🔢", "Числа"), ("texts", "📜", "Тексты"), ("roles", "🎭", "Роли"), ("channels", "💬", "Каналы"),
        ("roster", "👥", "Состав"), ("stats", "📊", "Статистика"), ("voice", "🎙", "Войс"), ("journal", "🗒", "Журнал"),
        ("post", "📢", "Сообщения"), ("game", "🎮", "Игра"), ("more", "🧰", "Ещё"), ("profile", "🪪", "Профиль семьи"), ("design", "🎨", "Оформление"), ("persona", "🗣", "Характер"), ("ai", "🤖", "ИИ"), ("plan", "💎", "Тариф"), ("assistant", "💬", "Помощник"), ("recruit", "🎯", "Набор"), ("exam", "🧠", "Экзамен"))
MANAGE = 0x8 | 0x20  # administrator | manage_guild — где человек может добавить бота
INVITE_PERMS = 8     # бот собирает сервер (роли, каналы, права) — просим администратора, человек может снять галочки
MAGIC_MIN = 10  # ссылка входа из /семья сайт живёт столько минут и срабатывает один раз


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


def port():
    for k in ("WEB_PORT", "SERVER_PORT"):
        v = (os.getenv(k) or "").strip()
        if v.isdecimal():
            return int(v)
    return None


# ─────────────── подпись сессии ───────────────
def _key():
    return hmac.new(secret._key(), b"family-bot/web-session/v1", hashlib.sha256).digest()


def sign(data):
    raw = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_key(), raw.encode(), hashlib.sha256).hexdigest()[:40]
    return f"{raw}.{sig}"


def unsign(value, stale=False):
    """Проверить подпись и срок. stale — срок вышел, но подпись наша: вернуть и такое (узнать, куда вела старая ссылка)."""
    try:
        raw, sig = str(value).rsplit(".", 1)
        if not hmac.compare_digest(sig.encode(), hmac.new(_key(), raw.encode(), hashlib.sha256).hexdigest()[:40].encode()):
            return None
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        return data if isinstance(data, dict) and (stale or data.get("e", 0) > time.time()) else None
    except Exception:  # noqa: BLE001 — битая/чужая кука
        return None


def safe_path(to):
    """Куда вернуть после входа: только свой путь («/me/5»), не чужой сайт."""
    to = str(to or "")
    # табы и переводы строк браузер из адреса выбрасывает: «/<таб>/чужой» стало бы «//чужой»
    if not to.startswith("/") or to.startswith("//") or len(to) >= 200 or re.search(r"[\x00-\x20\x7f\\]", to):
        return "/"
    try:
        return "/" if URL(to).host else to
    except ValueError:
        return "/"


def host_of(url):
    """«https://Сайт:443/путь» или заголовок Host → «сайт» (стандартный порт не важен)."""
    h = str(url or "").split("//")[-1].split("/")[0].lower()
    return re.sub(r":(80|443)$", "", h)


def magic_link(base, member, to=None):
    """Одноразовая ссылка входа (из /семья сайт, /помощник кабинет): Discord уже знает, кто нажал.
    Помнит адрес, для которого выпущена («h»): перестал быть адресом сайта — ссылка не сработает."""
    av = getattr(getattr(member, "display_avatar", None), "url", None)
    tok = sign({"k": "m", "u": member.id, "n": str(getattr(member, "display_name", ""))[:40],
                "a": str(av) if av else None, "j": pysecrets.token_hex(8), "e": int(time.time()) + MAGIC_MIN * 60,
                "r": safe_path(to), "h": host_of(base)})
    return f"{base}/magic?t={tok}"


def manageable(guilds):
    """Серверы из /users/@me/guilds, где человек владелец или администратор/управляет сервером."""
    out = []
    for d in guilds or []:
        try:
            perms = int(d.get("permissions") or 0)
        except (TypeError, ValueError):
            perms = 0
        if d.get("owner") or perms & MANAGE:
            out.append({"id": str(d["id"]), "name": str(d.get("name") or "")[:100], "icon": d.get("icon")})
    return out


def csrf_of(sess):
    """Подпись форм: одна на весь вход — продление срока открытую форму не портит."""
    return hmac.new(_key(), f"csrf:{sess['u']}:{sess.get('c') or sess['e']}".encode(), hashlib.sha256).hexdigest()[:32]


def new_session(uid, name, avatar=None):
    now = time.time()
    return {"k": "s", "u": int(uid), "n": str(name or "")[:40], "a": avatar, "c": pysecrets.token_hex(8), "t": now,
            "e": int(now) + SESSION_DAYS * 86400}


def started(sess):
    """Когда человек вошёл (у входов до 2026.12.24 этой отметки нет — считаем по сроку)."""
    return float(sess.get("t") or sess["e"] - SESSION_DAYS * 86400)


# ─────────────── оформление ───────────────
CSS = """
:root{--bg:#0d1017;--panel:#151a24;--panel2:#1b2130;--line:#262e40;--text:#e8ebf2;--muted:#8d97ab;
--gold:#d9b25f;--gold2:#f1d18a;--ok:#3ecf8e;--bad:#f0616d;--warn:#f2b84b;--r:14px}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--gold2);text-decoration:none}a:hover{text-decoration:underline}
.top{display:flex;align-items:center;gap:14px;padding:14px 24px;border-bottom:1px solid var(--line);
background:rgba(13,16,23,.85);backdrop-filter:blur(8px);position:sticky;top:0;z-index:5}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:17px;color:var(--text)}
.brand .logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,var(--gold),#8a6a2a);
display:grid;place-items:center;font-size:18px}
.top .sp{flex:1}.me{display:flex;align-items:center;gap:10px;color:var(--muted)}
.me img,.av{width:32px;height:32px;border-radius:50%;object-fit:cover;background:var(--panel2)}
.wrap{max-width:1180px;margin:0 auto;padding:28px 20px 80px}
.layout{display:grid;grid-template-columns:240px 1fr;gap:24px}
@media(max-width:860px){.layout{grid-template-columns:1fr}.side{position:static!important}}
.side{position:sticky;top:84px;align-self:start;display:flex;flex-direction:column;gap:4px}
.side a{display:flex;gap:10px;align-items:center;padding:10px 12px;border-radius:10px;color:var(--text)}
.side a:hover{background:var(--panel);text-decoration:none}.side a.on{background:var(--panel2);
box-shadow:inset 3px 0 0 var(--gold)}
.gh{display:flex;align-items:center;gap:14px;margin-bottom:18px}
.gh img,.gh .gi{width:56px;height:56px;border-radius:16px;background:var(--panel2);display:grid;place-items:center;
font-size:24px;object-fit:cover}
h1{font-size:26px;margin:0}h2{font-size:19px;margin:0 0 4px}.muted{color:var(--muted)}.small{font-size:13px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:18px 20px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}
.srv>div:not(.gi){min-width:0;flex:1}.srv .gi,.srv>img{flex:none;width:48px;height:48px;border-radius:14px;
background:var(--panel2);display:grid;place-items:center;font-size:22px;object-fit:cover}
.srv{display:flex;gap:14px;align-items:center;color:var(--text);transition:.15s}
.srv:hover{border-color:var(--gold);text-decoration:none;transform:translateY(-2px)}
.stat{font-size:28px;font-weight:700}.stats{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:14px}
.btn{display:inline-flex;align-items:center;gap:8px;border:0;border-radius:10px;padding:11px 18px;font:inherit;
font-weight:600;cursor:pointer;background:var(--gold);color:#1a1405}.btn:hover{background:var(--gold2);text-decoration:none}
.btn.ghost{background:transparent;color:var(--text);border:1px solid var(--line)}
.btn.discord{background:#5865f2;color:#fff;font-size:16px;padding:14px 22px}
.save{position:sticky;bottom:16px;display:flex;justify-content:flex-end;gap:12px;align-items:center;padding:12px 16px;
background:rgba(21,26,36,.95);border:1px solid var(--line);border-radius:var(--r);backdrop-filter:blur(6px)}
.mod-h{display:flex;align-items:center;gap:12px;justify-content:space-between}
.acts{margin-top:12px;display:flex;flex-direction:column;gap:8px}
.act{display:flex;gap:12px;align-items:flex-start;justify-content:space-between;padding:8px 0;border-top:1px dashed var(--line)}
.sw{position:relative;flex:none;width:44px;height:24px}.sw input{opacity:0;width:0;height:0}
.sw span{position:absolute;inset:0;border-radius:24px;background:#394256;cursor:pointer;transition:.15s}
.sw span:before{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;border-radius:50%;
background:#fff;transition:.15s}.sw input:checked+span{background:var(--ok)}
.sw input:checked+span:before{transform:translateX(20px)}
.off .acts{opacity:.45}
label.f{display:block;margin:12px 0 4px;font-weight:600}
input[type=text],input[type=number],textarea,select{width:100%;padding:10px 12px;border-radius:10px;
border:1px solid var(--line);background:var(--bg);color:var(--text);font:inherit}
textarea{min-height:180px;resize:vertical;font-family:ui-monospace,Consolas,monospace;font-size:13.5px}
input:focus,textarea:focus{outline:2px solid var(--gold);border-color:transparent}
.flash{padding:12px 16px;border-radius:10px;margin-bottom:16px;background:rgba(62,207,142,.12);
border:1px solid rgba(62,207,142,.4)}.flash.err{background:rgba(240,97,109,.12);border-color:rgba(240,97,109,.4)}
.pill{display:inline-block;padding:2px 10px;border-radius:20px;font-size:12px;font-weight:600;background:var(--panel2)}
.pill.ok{color:var(--ok)}.pill.bad{color:var(--bad)}.pill.warn{color:var(--warn)}
.hero{text-align:center;padding:70px 20px}.hero h1{font-size:40px;margin-bottom:10px}
.hero .logo{width:84px;height:84px;font-size:44px;margin:0 auto 22px;border-radius:24px;
background:linear-gradient(135deg,var(--gold),#8a6a2a);display:grid;place-items:center}
.feat{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:14px;text-align:left}
.hero{position:relative}.glow{position:absolute;inset:-40px 10% auto;height:280px;z-index:-1;filter:blur(70px);
opacity:.35;background:radial-gradient(closest-side,var(--gold),transparent)}
.lead{font-size:19px;color:var(--muted);max-width:720px;margin:0 auto}.cta{margin-top:28px}
.nums{display:flex;justify-content:center;gap:34px;flex-wrap:wrap;margin-top:38px}
.nums div{display:flex;flex-direction:column}.nums b{font-size:30px}.nums span{color:var(--muted);font-size:13px}
.center{text-align:center}.feat-c .fi{font-size:28px;margin-bottom:4px}.feat-c{transition:.15s}
.feat-c:hover{border-color:var(--gold)}
.steps{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px}
.step{display:flex;gap:14px;align-items:flex-start}.sn{flex:none;width:36px;height:36px;border-radius:50%;
background:var(--gold);color:#1a1405;display:grid;place-items:center;font-weight:700}
table{width:100%;border-collapse:collapse}td,th{padding:9px 8px;border-bottom:1px solid var(--line);text-align:left;
vertical-align:top}th{color:var(--muted);font-weight:600;font-size:13px}
.foot{color:var(--muted);font-size:12px;text-align:center;margin-top:40px}
.tbl{overflow-x:auto;-webkit-overflow-scrolling:touch}
.layout>main,.layout>nav{min-width:0}td,th{overflow-wrap:anywhere}
code{background:var(--panel2);padding:1px 6px;border-radius:6px;font-size:.92em}
img{max-width:100%}
@media(max-width:860px){
 .top{padding:10px 16px;gap:10px}.me span{display:none}.brand{font-size:16px}
 .wrap{padding:18px 16px 90px}
 .side{flex-direction:row;overflow-x:auto;gap:6px;padding:0 16px 6px;margin:0 -16px;scrollbar-width:none}
 .side::-webkit-scrollbar{display:none}
 .side a{flex:none;white-space:nowrap;background:var(--panel);padding:8px 12px}
 .side a.on{box-shadow:inset 0 -2px 0 var(--gold)}
 h1{font-size:22px}.gh img,.gh .gi{width:46px;height:46px}
 .card{padding:14px}.stat{font-size:22px}
 .stats{grid-template-columns:repeat(2,1fr);gap:10px}
 .hero{padding:36px 4px}.hero h1{font-size:30px}.feat{margin-top:28px}
 .save{bottom:10px;padding:10px 12px}.save .muted{display:none}.save .btn{flex:1;justify-content:center}
 input[type=text],input[type=number],textarea,select{font-size:16px}
}
@media(max-width:380px){.stats{grid-template-columns:1fr}.btn.discord{width:100%;justify-content:center}}
@media(hover:none){.srv:hover{transform:none}}
@media(max-width:560px){.top .add{display:none}}
.srv .go{margin-left:auto;flex:none}.srv.dim{opacity:.85}
.section{margin:26px 0 10px}
.filters{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end}.filters>div{flex:1 1 150px}
.filters .btn{flex:none}
.bars{display:flex;align-items:flex-end;gap:2px;height:120px;padding-top:8px}
.bars div{flex:1;background:linear-gradient(180deg,var(--gold2),var(--gold));border-radius:3px 3px 0 0;min-height:2px}
.bars div.z{background:var(--panel2)}
.barx{display:flex;justify-content:space-between;color:var(--muted);font-size:11px;margin-top:4px}
.meter{height:8px;border-radius:6px;background:var(--panel2);overflow:hidden;margin-top:4px}
.meter i{display:block;height:100%;background:var(--gold)}
td a{color:var(--text)}td a:hover{color:var(--gold2)}
.kind{white-space:nowrap}

.item{padding:14px 0;border-top:1px dashed var(--line)}.card>.item:first-of-type{border-top:0}
.row2{display:flex;gap:12px;align-items:flex-end}.row2>div:first-child{flex:1}.colw{flex:none;width:70px}
input[type=color]{width:100%;height:42px;border-radius:10px;border:1px solid var(--line);background:var(--bg);padding:3px}
input[type=password]{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);
color:var(--text);font:inherit;margin-top:8px}
select[multiple]{min-height:84px}
img.prev{display:block;max-width:100%;max-height:260px;border-radius:10px;margin:10px 0;border:1px solid var(--line)}
input[type=file]{width:100%;padding:10px;border:1px dashed var(--line);border-radius:10px;background:var(--bg);color:var(--muted)}
.btns{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.btn.sm{padding:6px 12px;font-size:13px}
.fmini{display:flex;flex-wrap:wrap;gap:8px 14px;margin-top:12px;font-size:13px;color:var(--muted)}.fmini b{color:var(--text)}
.srvc .srv{transform:none!important;box-shadow:none!important}
.dl{font-size:12px;color:var(--muted);margin-top:4px;font-weight:600}.dl.up{color:var(--ok)}.dl.down{color:var(--bad)}
.badges{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
.badge{display:flex;align-items:center;gap:6px;padding:6px 12px 6px 8px;border-radius:999px;font-weight:600;font-size:13px;
 background:linear-gradient(135deg,rgba(217,178,95,.18),rgba(88,101,242,.14));border:1px solid rgba(217,178,95,.35);
 animation:pop .5s cubic-bezier(.3,1.6,.5,1) both;cursor:default}
.badge:nth-child(2){animation-delay:.08s}.badge:nth-child(3){animation-delay:.16s}.badge:nth-child(4){animation-delay:.24s}
.badge .be{font-size:18px}.badge:hover{box-shadow:0 0 18px rgba(217,178,95,.35)}
@keyframes pop{from{opacity:0;transform:scale(.6)}}
a.play{display:inline-grid;place-items:center;width:22px;height:22px;border-radius:50%;background:var(--gold);color:#1a1405;
 font-size:10px;margin-left:6px;vertical-align:middle;text-decoration:none;transition:transform .15s}
a.play:hover{transform:scale(1.2);text-decoration:none}
.spark{display:flex;align-items:flex-end;gap:6px;height:130px;margin-top:10px}
.spark .col{flex:1;display:flex;flex-direction:column;align-items:center;gap:4px;height:100%;justify-content:flex-end}
.spark .b{width:100%;border-radius:6px 6px 2px 2px;background:linear-gradient(180deg,#f1d18a,#d9b25f);min-height:3px;
 animation:rise .9s cubic-bezier(.2,.7,.2,1) both;transform-origin:bottom;position:relative}
.spark .b.z{background:var(--panel2)}.spark .d{font-size:10px;color:var(--muted)}
.spark .col:hover .b{filter:brightness(1.2)}
.av{border-radius:50%;object-fit:cover;flex:none}
.livedot{width:9px;height:9px;border-radius:50%;background:#3ecf8e;display:inline-block;margin-right:4px;
 box-shadow:0 0 0 0 rgba(62,207,142,.7);animation:ping 1.6s infinite}
@keyframes ping{70%{box-shadow:0 0 0 9px rgba(62,207,142,0)}100%{box-shadow:0 0 0 0 rgba(62,207,142,0)}}
.lvrow{display:flex;align-items:center;gap:12px;padding:8px 0;border-top:1px dashed var(--line);flex-wrap:wrap}
.lvrow:first-of-type{border-top:0}.lvch{min-width:160px;font-weight:600}.lvav{display:flex;gap:4px;flex-wrap:wrap}
.lv{animation:fadeUp .4s both;transition:transform .2s}.lv:hover{transform:translateY(-3px) scale(1.1)}
.podium{display:flex;justify-content:center;align-items:flex-end;gap:14px;padding-top:10px}
.pod{display:flex;flex-direction:column;align-items:center;gap:4px;width:150px;text-align:center}
.pod .pav{position:relative}.pod .medal{position:absolute;right:-8px;bottom:-4px;font-size:22px}
.pod .pn{font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}
.pod .block{width:100%;border-radius:10px 10px 0 0;display:grid;place-items:center;font-size:26px;font-weight:800;
 color:#1a1405;margin-top:6px;animation:rise .9s cubic-bezier(.2,.7,.2,1) both;transform-origin:bottom}
.p1 .block{height:110px;background:linear-gradient(180deg,#f1d18a,#d9b25f)}
.p2 .block{height:80px;background:linear-gradient(180deg,#e3e7ef,#a9b1c1);animation-delay:.15s}
.p3 .block{height:60px;background:linear-gradient(180deg,#e3a877,#b8733f);animation-delay:.3s}
.heat{display:grid;grid-template-columns:28px repeat(24,minmax(0,1fr));gap:3px;margin-top:8px}
.hc{aspect-ratio:1;border-radius:4px;background:rgba(217,178,95,calc(.06 + var(--a) * .94));transition:transform .15s}
.hc:hover{transform:scale(1.35);outline:1px solid var(--gold2)}
.hl{font-size:11px;color:var(--muted);display:flex;align-items:center}.hh{font-size:10px;color:var(--muted);text-align:center;min-width:0;overflow:visible;white-space:nowrap}
@media(max-width:560px){.heat{gap:1px}.hc{border-radius:2px}.pod{width:100px}}
textarea.plain{font-family:inherit;font-size:15px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:20px}@media(max-width:860px){.grid2{grid-template-columns:1fr}}
.dpv{display:flex;background:#2b2d31;border-radius:6px;overflow:hidden;margin-top:4px;color:#dbdee1}
.dbar{width:4px;flex:none}.dbody{padding:12px 16px;min-width:0}.dt{font-weight:700;color:#fff;margin-bottom:6px}
.dd{white-space:pre-wrap;font-size:14px;overflow-wrap:anywhere}.dbody img{max-width:100%;border-radius:4px;margin-top:10px;display:none}
input[type=datetime-local]{width:100%;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);
color:var(--text);font:inherit;color-scheme:dark}
.stat.s{font-size:19px;line-height:1.3;margin-top:6px}
input[type=time]{width:100%;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);
color:var(--text);font:inherit;color-scheme:dark}
input[type=date]{width:100%;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:var(--bg);
color:var(--text);font:inherit;color-scheme:dark}
table.nw td{white-space:nowrap}table.nw td:first-child{white-space:normal;min-width:120px}input.num{width:110px;flex:none}
.tip{display:flex;gap:12px;align-items:center;justify-content:space-between;padding:10px 0;border-top:1px dashed var(--line)}
.tip:first-of-type{border-top:0}
.nav{display:flex;gap:4px;margin-left:12px}.nav a{color:var(--muted);padding:8px 10px;border-radius:8px;font-weight:600}
.nav a:hover{color:var(--text);background:var(--panel);text-decoration:none}
.flinks{display:flex;flex-wrap:wrap;gap:6px 16px;justify-content:center;margin-bottom:10px}.flinks a{color:var(--muted)}
.faq summary{cursor:pointer;font-weight:600;font-size:16px;list-style:none}.faq summary::-webkit-details-marker{display:none}
.faq summary:before{content:"＋ ";color:var(--gold)}.faq[open] summary:before{content:"－ "}
.faq p{margin:10px 0 0}
ul{padding-left:20px}li{margin:4px 0}
@media(max-width:860px){.top{flex-wrap:wrap}.nav{order:5;width:100%;margin:0;overflow-x:auto;scrollbar-width:none}
 .nav::-webkit-scrollbar{display:none}.nav a{white-space:nowrap;padding:6px 10px}}
"""


NAV = ('<nav class="nav"><a href="/commands">Команды</a><a href="/faq">Вопросы</a><a href="/changelog">Что нового</a>'
       '<a href="/support">Поддержка</a></nav>')


OG = {}  # картинка превью ссылки (аватар бота) — ставит Web при старте сайта


def invite_url(app_id, gid=None):
    q = {"client_id": app_id, "permissions": INVITE_PERMS, "scope": "bot applications.commands"}
    if gid:
        q.update(guild_id=gid, disable_guild_select="true")
    return "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode(q)


def page(title, body, user=None, bot_name="Швейцар", invite=None):
    me = f'<a class="btn ghost add" href="{esc(invite)}" target="_blank" rel="noopener">➕ Добавить на сервер</a>' \
        if invite else ""
    if user:
        av = f'<img src="{esc(user.get("a"))}" alt="">' if user.get("a") else '<div class="av"></div>'
        me += (f'<div class="me">{av}<span>{esc(user.get("n"))}</span>'
               f'<a class="btn ghost" href="/logout">Выйти</a></div>')
    who = f' data-u="{zlib.crc32(str(user["u"]).encode()):x}"' if user and user.get("u") else ""  # чей текст помнит вкладка (webstyle)
    og_img = f'<meta property="og:image" content="{esc(OG.get("image"))}">' if OG.get("image") else ""
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0d1017"><meta name="color-scheme" content="dark">
<meta name="robots" content="noindex"><title>{esc(title)} · {esc(bot_name)}</title>
<meta property="og:type" content="website"><meta property="og:site_name" content="{esc(bot_name)}">
<meta property="og:title" content="{esc(title)} · {esc(bot_name)}">
<meta property="og:description" content="Бесплатный бот для RP-семей в Discord: ИИ-помощник, юрист, кадры, казна, статистика и запись войса — всё настраивается на сайте.">
{og_img}
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🎩</text></svg>">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
<style>{CSS}{webstyle.CSS}{webfamily.CSS}</style></head><body{who}>
<div class="top"><a class="brand" href="/"><div class="logo">🎩</div>{esc(bot_name)}</a>{NAV}<div class="sp"></div>{me}</div>
<div class="wrap">{body}<div class="foot"><div class="flinks"><a href="/commands">Команды</a><a href="/faq">Вопросы</a>
<a href="/changelog">Что нового</a><a href="/status">Статус</a><a href="/support">Поддержка</a>
<a href="/privacy">Конфиденциальность</a><a href="/terms">Условия</a></div>Все команды в Discord работают как раньше</div></div>
<script>document.querySelectorAll('input[name^="m:"]').forEach(function(x){{x.addEventListener('change',
function(){{x.closest('.card').classList.toggle('off',!x.checked)}})}})</script><script>{webstyle.JS}</script></body></html>"""


# страницы, где без списка серверов и людей ответить нечего
PRIVATE = ("/g/", "/me/", "/team/", "/voice/", "/exam/", "/setup/", "/admin", "/api/")


def switch(name, on, extra=""):
    return (f'<label class="sw"><input type="checkbox" name="{esc(name)}" value="1"{" checked" if on else ""}'
            f'{extra}><span></span></label>')


def was(name, value):
    """Скрытое поле «каким это было, когда открыли форму»."""
    return f'<input type="hidden" name="was:{esc(name)}" value="{esc(str(value))}">'


def flipped(data, name):
    """Переключатель формы: новое положение, если человек его повернул, иначе None. Прежнего положения в форме нет —
    переключателя на ней не было (бот обновился, пока страница была открыта)."""
    old, new = data.get(f"was:{name}"), data.get(name) == "1"
    return None if old is None or new == (old == "1") else new


def guild_icon(g, cls="gi"):
    if getattr(g, "icon", None):
        return f'<img src="{esc(g.icon.url)}" alt="">'
    return f'<div class="{cls}">🏛</div>'


# ─────────────── ког ───────────────
class SecretModal(discord.ui.Modal, title="Сайт: Client Secret Discord"):
    value = discord.ui.TextInput(label="Client Secret (Developer Portal → OAuth2)", max_length=100, min_length=10)

    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    async def on_submit(self, inter: discord.Interaction):
        val = str(self.value.value or "").strip()
        try:
            self.cog.bot.db.set("web:secret", secret.encrypt(val))
        except Exception:  # noqa: BLE001
            return await inter.response.send_message("❌ Не смог зашифровать — нет ключа в окружении хоста.",
                                                     ephemeral=True)
        log.warning("Сайт: Client Secret изменён (%s)", inter.user)
        await inter.response.send_message("✅ Сохранил (зашифровано). Проверь вход: " + self.cog.base_url(),
                                          ephemeral=True)


class SecretView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=600)
        self.cog = cog

    @discord.ui.button(label="Ввести Client Secret", emoji="🔑", style=discord.ButtonStyle.primary)
    async def put(self, inter: discord.Interaction, _):
        if inter.user.id not in self.cog.owner_ids():
            return await inter.response.send_message("⛔ Только владелец бота.", ephemeral=True)
        await inter.response.send_modal(SecretModal(self.cog))


class Web(commands.Cog, PublicPages, VoicePages, FamilyPages, LayoutPages, SetupPages, PeoplePages, BillingPages,
          PersonaPages, HelpPages, ManagePages, RecruitPages, VerifyPages, ConsolePages, GamePages,
          ApiPages, McpPages, DesignPages, FacePages):
    def __init__(self, bot):
        self.bot = bot
        self.runner = None
        self.started = None  # порт, если сервер поднят
        self.fail = None
        self.uguilds = {}  # uid → {"t": время, "list": [серверы, где человек админ]} — из входа через Discord
        self.inv_try = {}  # сервер → раньше этого момента приглашение публичной страницы не трогаем
        self.renames = {}  # канал → когда его переименовывали с сайта (Discord даёт 2 раза за 10 минут)
        self.memo = {}  # тяжёлые цифры страниц на минуту: ключ → (когда, что)
        self.sends = {}  # отправленные формы «Сообщения»: (сервер, кто, что) → (когда, ответ) — защита от двойного клика
        self.q = {}
        self.ticket_ts = {}
        self.dm_human = {}  # uid → когда владелец бота писал ему с сайта (ИИ в этой личке молчит)
        self.con_ver, self.con_typing = {}, {}  # пульт: канал → версия; канал → кто печатает
        self.ears, self.ear_notes = {}, {}  # кто слушает войс с пульта; предупреждения людям в войсе
        self.rec_ts = {}  # сервер → когда ИИ придумывал вопросы (вкладка «Набор»)
        self.dz_think = {}  # оформление: сервер → просьба к ИИ придумать варианты
        self.dz_jobs, self.dz_next, self.dz_style = {}, {}, asyncio.Lock()  # оформление: сервер → рисование картинки; человек → когда можно следующий просмотр
        self.mcp, self.mcp_calls, self.mcp_chat = webmcp.Shelf(bot), collections.deque(), asyncio.Lock()  # бот в Claude владельца (core/webmcp)
        self.updating = None  # задача «обновиться и перезапуститься» (кнопка на главной)
        self.scan = {"on": False, "done": 0, "total": 0, "found": 0}  # поиск старых переписок
        if getattr(bot, "db", None) is not None:
            dm_ensure(bot.db)
            webapi.ensure(bot.db)
            webmcp.ensure(bot.db)
            from core import stats
            stats.ensure(bot.db)
            webform.ensure(bot.db)
            webdesign.ensure(bot.db)
            from core import billing
            billing.ensure(bot.db)
            from core import payments
            payments.ensure(bot.db)

    # ---------- запуск ----------
    async def cog_load(self):
        p = port()
        if not p or os.getenv("WEB_DISABLE"):
            return
        self.bot.spawn(self.start(p), name="web")

    async def start(self, p):
        app = self.make_app()
        try:
            self.runner = web.AppRunner(app, access_log=None)
            await self.runner.setup()
            # на ПК — только для программ на нём же (журнал Telegram), в сеть не открываем
            await web.TCPSite(self.runner, "127.0.0.1" if os.getenv("SHVEICAR_PC") else "0.0.0.0", p).start()
            if os.getenv("SHVEICAR_PC"):  # людям ссылки не даём: снаружи сайт не открывается
                self.fail = "бот временно работает на ПК — сайт вернётся вместе с хостингом"
                log.info("Сайт: приём данных на этом ПК, порт %s", p)
                return
            self.started = p
            log.info("Сайт: слушаю порт %s", p)
        except Exception as e:  # noqa: BLE001 — порт занят и т.п.: бот работает и без сайта
            self.fail = str(e)[:200]
            log.warning("Сайт не поднялся на порту %s: %s", p, e)

    def make_app(self):
        try:
            av = self.bot.user.display_avatar.url
            if isinstance(av, str):
                OG["image"] = av
        except Exception:  # noqa: BLE001
            pass
        app = web.Application(client_max_size=webform.BODY_MAX, middlewares=[self.guard])
        r = app.router
        r.add_get("/", self.h_index)
        r.add_get("/login", self.h_login)
        r.add_get("/callback", self.h_callback)
        r.add_get("/verify/{token}", self.h_verify)
        r.add_post("/verify/{token}", self.h_verify_go)
        r.add_get("/logout", self.h_logout)
        r.add_post("/logout", self.h_logout)
        r.add_get("/magic", self.h_magic)
        r.add_get("/g/{gid}/export", self.h_export)
        r.add_get("/g/{gid}/stats.csv", self.h_stats_csv)
        r.add_get("/me/{gid}", self.h_me)
        r.add_get("/f/{gid}", self.h_family)
        r.add_get("/f/{gid}/img", self.h_family_img)
        r.add_get("/g/{gid}/voice.json", self.h_voice_json)
        r.add_get("/voice/{gid}", self.h_voice_page)
        r.add_get("/voice/{gid}/voice.json", self.h_voice_json)
        for path, h in (("/commands", self.h_commands), ("/faq", self.h_faq), ("/changelog", self.h_changelog),
                        ("/status", self.h_status), ("/support", self.h_support), ("/privacy", self.h_privacy),
                        ("/terms", self.h_terms)):
            r.add_get(path, h)
        r.add_post("/support", self.h_support_post)
        r.add_get("/support/t/{tid}", self.h_ticket)
        r.add_post("/support/t/{tid}", self.h_ticket_post)
        r.add_post("/admin/ticket/{tid}", self.h_ticket_answer)
        r.add_post("/admin/erase", self.h_erase)
        r.add_get("/health", self.h_health)
        r.add_get("/admin", self.h_admin)
        r.add_get("/admin/billing", self.h_billing)
        r.add_post("/admin/apikey", self.h_apikey)
        r.add_post("/admin/mcpkey", self.h_mcpkey)
        r.add_route("*", "/mcp", self.h_mcp)
        for pat in ("/api/v1/{what}", "/api/v1/{what}/{did:\\d+}", "/api/v1/{what}/{did:\\d+}/{act}",
                    "/api/v1/{what}/{did:\\d+}/{act}/{name}"):
            r.add_get(pat, self.h_api)
            r.add_post(pat, self.h_api)
        r.add_post("/g/{gid}/recruit/{what}", self.h_recruit)
        r.add_post("/g/{gid}/game/{what}", self.h_game)
        r.add_post("/g/{gid}/design", self.h_design)
        r.add_get("/g/{gid}/design/{what}", self.h_design_get)
        r.add_get("/g/{gid}/design/{what}/{name}", self.h_design_get)
        for act, h in (("preview", self.h_design_preview), ("say", self.h_design_say), ("take", self.h_design_take), ("close", self.h_design_close)):
            r.add_post(f"/g/{{gid}}/design/{act}", h)
        r.add_get("/admin/design", self.h_design_admin)
        r.add_post("/admin/design/{rid}", self.h_design_admin_post)
        r.add_get("/admin/design/{rid}/{what}/{name}", self.h_design_admin_get)
        r.add_get("/admin/update", self.h_update)
        r.add_post("/admin/update", self.h_update)
        r.add_get("/admin/console", self.h_console)
        r.add_get("/admin/console/listen", self.h_listen_ws)
        r.add_post("/admin/console/listen", self.h_listen_post)
        r.add_get("/admin/console/{what}", self.h_console_api)
        r.add_post("/admin/console/{what}", self.h_console_api)
        r.add_post("/admin/billing/{act}", self.h_billing_post)
        r.add_post("/g/{gid}/redeem", self.h_redeem)
        r.add_post("/g/{gid}/pay", self.h_pay)
        r.add_get("/g/{gid}/paid", self.h_paid)
        r.add_get("/g/{gid}", self.h_guild)
        r.add_get("/g/{gid}/img/{key}", self.h_img)
        r.add_post("/g/{gid}/img/{key}", self.h_img_post)
        r.add_get("/g/{gid}/face", self.h_face_pic)
        r.add_post("/g/{gid}/face", self.h_face)
        r.add_post("/g/{gid}/suggest", self.h_suggest)
        r.add_get("/setup/{gid}", self.h_setup)
        r.add_post("/me/{gid}/prefs", self.h_me_prefs)
        r.add_get("/team/{gid}", self.h_team)
        r.add_post("/team/{gid}/ai", self.h_team_ai)
        r.add_post("/setup/{gid}/connect", self.h_setup_connect)
        r.add_post("/admin/fam/{gid}", self.h_admin_fam)
        r.add_post("/admin/famauto", self.h_admin_famauto)
        r.add_post("/g/{gid}/aiscan", self.h_aiscan)
        r.add_post("/g/{gid}/build", self.h_build)
        r.add_get("/g/{gid}/build.json", self.h_build_json)
        r.add_post("/g/{gid}/rolenew", self.h_role_new)
        r.add_post("/g/{gid}/send", self.h_send)
        r.add_post("/g/{gid}/persona_ai", self.h_persona_ai)
        r.add_post("/g/{gid}/persona_hard", self.h_persona_hard)
        r.add_post("/g/{gid}/manage/{uid}", self.h_manage)
        r.add_get("/g/{gid}/exam.json", self.h_exam_json)
        r.add_get("/exam/{gid}", self.h_exam_page)
        r.add_get("/exam/{gid}/exam.json", self.h_exam_json)
        r.add_post("/exam/{gid}/skip", self.h_exam_skip)
        r.add_get("/exam/{gid}/a/{aid}", self.h_exam_attempt)
        r.add_post("/g/{gid}/ask", self.h_ask)
        r.add_post("/g/{gid}/unschedule/{sid}", self.h_unschedule)
        r.add_post("/g/{gid}/{what}", self.h_save)
        return app

    async def cog_unload(self):
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
        await self.mcp.clear()

    # ---------- настройки ----------
    def owner_ids(self):
        return owner_ids(self.bot)

    def client_secret(self):
        env = (os.getenv("DISCORD_CLIENT_SECRET") or "").strip()
        if env:
            return env
        raw = self.bot.db.get("web:secret")
        return secret.decrypt(raw) if raw else None

    def base_url(self):
        return (self.bot.db.get("web:url") or os.getenv("WEB_URL") or DEFAULT_URL).rstrip("/")

    def known_hosts(self):
        """Адреса, которые у сайта сейчас действуют: стандартный, из окружения хоста и заданный командой."""
        return {host_of(u) for u in (DEFAULT_URL, os.getenv("WEB_URL"), self.bot.db.get("web:url")) if u}

    def wrong_host(self, d):
        """Ссылка выпущена для адреса, который сайту больше не принадлежит (её могли увести на чужой домен). С заголовком
        Host не сверяем: его пишет сам открывающий, а прокси своего адреса подменяет на стандартный."""
        return bool(d.get("h")) and d["h"] not in self.known_hosts()

    def redirect_uri(self):
        return self.base_url() + "/callback"

    def invite(self, gid=None):
        return invite_url(self.bot.application_id, gid) if self.bot.application_id else None

    def bot_name(self):
        u = getattr(self.bot, "user", None)
        return getattr(u, "display_name", None) or "Швейцар"

    # ---------- доступ ----------
    def can_manage(self, g, uid):
        m = g.get_member(uid)
        if not m:
            return False
        return uid == g.owner_id or self.bot.has(m, ["leader", "deputy"])

    def my_guilds(self, uid):
        return [g for g in self.bot.home_guilds if self.can_manage(g, uid)]

    def session(self, request):
        s = unsign(request.cookies.get(COOKIE, ""))
        return s if s and s.get("k") == "s" and not webform.is_gone(self.bot.db, s, started(s)) else None

    def set_session(self, resp, sess):
        resp.set_cookie(COOKIE, sign(sess), max_age=SESSION_DAYS * 86400, httponly=True, secure=self.secure(),
                        samesite="Lax")
        return resp

    def login_resp(self, sess, to="/"):
        return self.set_session(web.HTTPFound(safe_path(to)), sess)

    def renew(self, request, resp):
        """Человек пользуется сайтом — раз в сутки двигаем срок входа, чтобы он не кончился посреди набранной формы."""
        s, now = self.session(request), time.time()
        if request.path.startswith(("/callback", "/verify/", "/api/")):
            return  # вход и проверка заявки — отдельные дела, кабинет тут ни при чём
        if resp.content_type != "text/html" or "public" in resp.headers.get("Cache-Control", ""):
            return  # картинку публичной страницы вправе запомнить любой прокси по дороге — чужой вход вместе с ней уехал бы к другим
        if s and not resp.prepared and s["e"] - now < (SESSION_DAYS - 1) * 86400 and now - started(s) < SESSION_MAX * 86400:
            resp.headers["Cache-Control"] = "private, no-store"
            self.set_session(resp, {**s, "t": started(s), "c": s.get("c") or str(s["e"]),
                                    "e": int(now) + SESSION_DAYS * 86400})

    async def h_magic(self, request):
        """Вход по ссылке из /семья сайт: одноразовая, 10 минут. Токен из адреса сразу меняем на куку."""
        d = unsign(request.query.get("t", ""), stale=True)
        if d and d.get("k") == "m" and self.wrong_host(d):
            log.warning("Сайт: ссылка входа %s выпущена для %s — такого адреса у сайта нет, не пускаю", d.get("u"), d["h"])
            d = None
        ours = bool(d) and d.get("k") == "m"
        if not ours or d.get("e", 0) <= time.time() or not webform.retire(self.bot.db, f"m:{d.get('j')}", d["e"]):
            to, sess = safe_path(d.get("r")) if ours else "/", self.session(request)
            if ours and sess and sess["u"] == d["u"]:  # открыл старую ссылку, а сам уже вошёл — просто пускаем дальше
                raise web.HTTPFound(to)
            return self.html(page("Вход", self.stale_link(to), bot_name=self.bot_name()), 400)
        log.info("Сайт: вход по ссылке %s", d["u"])
        raise self.login_resp(new_session(d["u"], d.get("n"), d.get("a")), d.get("r") or "/")

    def stale_link(self, to):
        """Ссылка входа кончилась: войти через Discord и попасть туда же; новую ссылку — той командой, что человеку доступна."""
        cmd = ("/семья сайт" if to.startswith(("/g/", "/admin")) else
               "/помощник кабинет" if to != "/" and not to.startswith("/setup/") else None)
        btn = (f'<a class="btn discord" href="/login?next={urllib.parse.quote(to)}">Войти через Discord</a> '
               if self.client_secret() else "")
        how = (f'{"Или возьми" if btn else "Возьми"} новую ссылку в Discord: <code>{cmd}</code>.' if cmd else
               "" if btn else "Возьми новую в Discord: на сервере семьи — <code>/помощник кабинет</code>.")
        return (f'<div class="card"><h2>Ссылка уже не действует</h2><p class="muted">Она одноразовая и живёт {MAGIC_MIN} '
                f'минут. {"Войди через Discord — попадёшь туда же. " if btn else ""}{how}</p><div class="btns">{btn}'
                '<a class="btn ghost" href="/">На главную</a></div></div>')

    def oops(self, request, title, text, status):
        """Страница отказа по-русски. Пульту и API — то же самое, но данными: они ждут JSON."""
        if request.path.startswith(("/api/", "/admin/console/")):
            return web.json_response({"ok": False, "error": text, "err": text}, status=status)
        return self.html(page(title, f'<div class="card" data-oops="1"><h2>{esc(title)}</h2><p class="muted">{esc(text)}</p><div class="btns">'
                              '<button class="btn" type="button" onclick="history.back()">← Вернуться</button>'
                              '<a class="btn ghost" href="/">На главную</a></div></div>', self.session(request),
                              self.bot_name()), status)

    def waking(self, request):
        """Бот ещё подключается к Discord и не знает ни серверов, ни людей: говорим об этом, а не «у тебя нет семей»."""
        if self.bot.is_ready() or not (request.path.startswith(PRIVATE) or request.path == "/" and self.session(request)):
            return None
        resp = self.oops(request, "Бот запускается", "Подключаюсь к Discord — обычно это занимает минуту-две. " + (
            "Страница откроется сама." if request.method == "GET" else "Вернись назад и нажми ещё раз: то, что ты набрал, цело."), 503)
        resp.headers["Retry-After"] = "10"
        if request.method == "GET":
            resp.headers["Refresh"] = "10"
        return resp

    @web.middleware
    async def guard(self, request, handler):
        if (wait := self.waking(request)) is not None:
            return wait
        try:
            resp = await handler(request)
        except web.HTTPNotFound:
            return self.html(page("Не найдено", '<div class="hero"><div class="logo">🎩</div><h1>404</h1><p class="lead">'
                                  'Швейцар обошёл все этажи — такой комнаты нет. Может, её снесли при последнем '
                                  'ремонте?</p><div class="cta"><a class="btn" href="/">На главную</a></div></div>',
                                  self.session(request), self.bot_name(), self.invite()), 404)
        except web.HTTPMethodNotAllowed:
            to = webform.tab_of(request.path) if request.method == "GET" else None
            if to:  # адрес отправки формы открыли как страницу (так бывало после входа) — ведём на саму форму
                raise web.HTTPFound(to)
            return self.oops(request, "Эту страницу так не открыть", "Она работает только по кнопке на сайте.", 405)
        except web.HTTPRequestEntityTooLarge:
            return self.oops(request, "Файл слишком большой", "Картинка — до 8 МБ. Вернись назад: то, что ты набрал, цело, "
                             "прикрепи файл поменьше.", 413)
        except (web.HTTPBadRequest, HttpProcessingError):
            return self.oops(request, "Запрос не разобрать", "Браузер прислал что-то непонятное. Обнови страницу и попробуй "
                             "ещё раз.", 400)
        except web.HTTPException:
            raise
        except OverflowError as e:  # номер в адресе или форме больше, чем бывает: это не ошибка бота
            log.info("Сайт: %s — %s", request.path, e)
            return self.oops(request, "Такого не бывает", "В адресе или форме неправильный номер.", 400)
        except Exception:  # noqa: BLE001
            log.exception("Сайт: ошибка страницы %s", request.path)
            return self.html(page("Ошибка", '<div class="card" data-oops="1"><h2>Что-то сломалось</h2><p class="muted">Ошибка '
                                  'записана, разработчик увидит её. Попробуй ещё раз позже.</p>'
                                  '<a class="btn" href="/">На главную</a></div>', bot_name=self.bot_name()), 500)
        self.renew(request, resp)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    def html(self, text, status=200):
        return web.Response(text=text, content_type="text/html", charset="utf-8", status=status)

    def secure(self):
        return self.base_url().startswith("https://")

    # ---------- страницы ----------
    async def h_health(self, request):
        return web.json_response({"ok": True, "ready": self.bot.is_ready()})

    async def h_index(self, request):
        sess = self.session(request)
        if not sess:
            return self.html(self.landing(request.query.get("next")))
        uid = sess["u"]
        gs = self.my_guilds(uid)
        cards = []
        for g in gs:
            fam = self.bot.family(g)
            cards.append(f'<a class="card srv" href="/g/{g.id}">{guild_icon(g)}<div><b>{esc(g.name)}</b>'
                         f'<div class="muted small">Семья {esc(fam["gen"])} · {g.member_count or 0} участников</div>'
                         f'</div><span class="btn go">Управлять</span></a>')
        home_g = next((x for x in self.bot.home_guilds if x.get_member(uid)), None)
        body = [self.hello_card(home_g, sess) if home_g else
                f'<h1>Привет, {esc(sess.get("n") or "друг")} 👋</h1><p class="muted">Выбери сервер.</p>']
        if request.query.get("no") == "family":
            body.insert(0, '<div class="flash err">❌ Та страница не открылась: такой семьи у бота нет или у тебя нет прав ей '
                           'управлять. Права — у владельца сервера, Главы и заместителя.</div>')
        if uid in self.owner_ids():
            body.append(self.update_card(sess))
        if cards:
            body.append('<h2 class="section">Твои семьи</h2><div class="grid">' + "".join(cards) + "</div>")
        connect, add = [], []
        known = self.uguilds.get(uid)
        if known and time.time() - known["t"] > 86400:  # вчерашний список уже врёт: серверы появляются и пропадают
            known = self.uguilds.pop(uid, None) and None
        if known and self.client_secret():
            body.append(f'<p class="muted small">Список твоих серверов — на {time.strftime("%H:%M", time.gmtime(known["t"] + 10800))} '
                        'МСК. Создал новый сервер или стал админом? <a href="/login">Обновить список</a></p>')
        for d in (known or {}).get("list", []):
            g = self.bot.get_guild(int(d["id"]))
            if g and (g in gs or (g in self.bot.home_guilds and self.bot.is_family(g))):
                continue  # своя семья — выше; чужая подключённая семья — не «не подключена»
            icon = (f'<img src="https://cdn.discordapp.com/icons/{esc(d["id"])}/{esc(d["icon"])}.png?size=128" alt="">'
                    if d.get("icon") else '<div class="gi">🏛</div>')
            name = f'<div><b>{esc(d["name"])}</b>'
            if g and g.owner_id == uid:  # бот уже там, семья не подключена — владелец настраивает с сайта
                connect.append(f'<a class="card srv" href="/setup/{g.id}">{icon}{name}<div class="muted small">Бот уже '
                               'здесь — осталось настроить</div></div><span class="btn go">🚀 Настроить</span></a>')
            elif g:
                connect.append(f'<div class="card srv dim">{icon}{name}<div class="muted small">Бот уже здесь. '
                               'Настроить может владелец сервера — на этом сайте.</div></div></div>')
            else:
                add.append(f'<a class="card srv" href="{esc(self.invite(d["id"]))}" target="_blank" rel="noopener">'
                           f'{icon}{name}<div class="muted small">Ты здесь администратор</div></div>'
                           '<span class="btn ghost go">➕ Добавить</span></a>')
        member_of = [g for g in self.bot.home_guilds if g.get_member(uid)]
        if member_of:
            body.append('<h2 class="section">Мой профиль</h2><div class="grid">' + "".join(
                f'<a class="card srv" href="/me/{g.id}">{guild_icon(g)}<div><b>{esc(g.name)}</b><div class="muted small">'
                'Статистика, мои настройки, рекомендации</div></div></a>' for g in member_of) + "</div>")
        if connect:
            body.append('<h2 class="section">Бот есть, семья не подключена</h2><div class="grid">' + "".join(connect)
                        + "</div>")
        if add:
            body.append('<h2 class="section">Добавить бота на сервер</h2><p class="muted small">Серверы, где ты '
                        'владелец или администратор. После добавления обнови страницу — появится «🚀 Настроить».</p><div class="grid">'
                        + "".join(add) + "</div>")
        if known is None and self.client_secret():
            body.append('<div class="card" style="margin-top:18px"><h2>Твои серверы</h2><p class="muted">Чтобы '
                        'показать, куда можно добавить бота, войди через Discord ещё раз.</p>'
                        '<a class="btn discord" href="/login">Войти через Discord</a></div>')
        if not cards and not connect and not add and known is not None:
            body.append('<div class="card"><h2>Пока пусто</h2><p class="muted">Ты не администратор ни на одном '
                        'сервере. Добавить бота может владелец или администратор сервера.</p></div>')
        if uid in self.owner_ids():
            body.append('<div class="card" style="margin-top:18px"><h2>🛠 Владелец бота</h2><p class="muted">Все '
                        'семьи, ошибки, версия.</p><a class="btn" href="/admin">Открыть раздел «Бот»</a></div>')
        body.append(f'<form method="post" action="/logout" style="margin-top:22px" onsubmit="return confirm(\'Выйти на всех '
                    f'устройствах, включая это?\')"><input type="hidden" name="csrf" value="{csrf_of(sess)}"><button '
                    'class="btn ghost sm" name="all" value="1">🔒 Выйти на всех устройствах</button></form>')
        return self.html(page("Мои семьи", "".join(body), sess, self.bot_name(), self.invite()))

    def landing(self, nxt=None):
        ok = bool(self.client_secret())
        add = self.invite()
        nq = ("?next=" + urllib.parse.quote(safe_path(nxt))) if nxt and safe_path(nxt) != "/" else ""
        btn = f'<a class="btn discord" href="/login{nq}">Войти через Discord</a>'
        if add:
            btn += (f' <a class="btn ghost" style="padding:14px 22px" href="{esc(add)}" target="_blank" '
                    'rel="noopener">➕ Добавить на сервер</a>')
        if not ok:
            btn += ('<p class="muted" style="margin-top:16px">Пока вход через Discord настраивается — напиши на '
                    'сервере семьи <code>/семья сайт</code>, бот пришлёт личную ссылку.</p>')
        feats = [("🎩", "ИИ-помощник", "«Швейцар, …» — понимает обычную речь в чате и в войсе: музыка, напоминания, "
                                       "выговоры, сборы, ЛС людям"),
                 ("⚖️", "ИИ-юрист", "Отвечает по законам и правилам вашего проекта, пишет жалобы и иски, следит за "
                                    "форумом"),
                 ("📊", "Статистика", "Кто сколько в войсе и с кем, сообщения, активные дни — за любой период, с "
                                      "выгрузкой в Excel"),
                 ("🗂", "Кадры", "Заявки, экзамен, наставники, испытательный срок, выговоры и журнал"),
                 ("💰", "Казна", "Взносы, зарплаты по рангам, штрафы, выплаты рекрутёрам"),
                 ("🛡", "Модерация", "Анти-спам, анти-рейд, скам-ссылки, ИИ замечает ссоры"),
                 ("🎙", "Войс", "Личные комнаты, протокол собраний, голосовой Швейцар, музыка"),
                 ("🧩", "Всё настраивается", "Модули, роли, каналы, тексты, картинки, имена — под вашу семью и игру")]
        f = "".join(f'<div class="card feat-c"><div class="fi">{i}</div><h2>{esc(t)}</h2>'
                    f'<div class="muted">{esc(d)}</div></div>' for i, t, d in feats)
        try:
            servers = sum(1 for _ in self.bot.home_guilds)
            people = sum(int(getattr(g, "member_count", 0) or 0) for g in self.bot.home_guilds)
        except Exception:  # noqa: BLE001
            servers, people = 0, 0
        nums = "".join(f'<div><b>{v}</b><span>{esc(k)}</span></div>' for k, v in (
            ("семей", servers), ("людей", people), ("команд", len(self.command_list()) or "100+"), ("₽", "0")))
        steps = "".join(f'<div class="card step"><div class="sn">{n}</div><div><b>{esc(t)}</b><div class="muted small">'
                        f'{d}</div></div></div>' for n, t, d in (
                            (1, "Добавь бота", "Кнопка «Добавить на сервер» — на сервер, где ты админ"),
                            (2, "Подключи семью", "В Discord: <code>/семья подключить</code> — бот ничего не меняет сам"),
                            (3, "Настрой здесь", "Войди через Discord — роли, каналы, модули, ИИ в пару кликов")))
        body = (f'<div class="hero"><div class="glow"></div><div class="logo">🎩</div><h1>{esc(self.bot_name())}</h1>'
                '<p class="lead">Бесплатный бот-помощник для RP-семей в Discord: ИИ, юрист, кадры, казна, статистика '
                f'— и сайт, где всё это настраивается.</p><div class="cta">{btn}</div><div class="nums">{nums}</div>'
                f'</div><h2 class="section center">Что умеет</h2><div class="feat">{f}</div>'
                f'<h2 class="section center">Как начать</h2><div class="steps">{steps}</div>{self.families_block()}'
                '<div class="card center" style="margin-top:24px"><h2>Остались вопросы?</h2><p class="muted">Ответы на '
                'частые — в разделе вопросов, остальное — в поддержку.</p><div class="btns" style="justify-content:'
                'center"><a class="btn ghost" href="/faq">❓ Вопросы</a><a class="btn ghost" href="/commands">📖 '
                'Команды</a><a class="btn" href="/support">✉️ Поддержка</a></div></div>')
        return page("Вход", body, None, self.bot_name(), self.invite())

    async def h_login(self, request):
        cs = self.client_secret()
        if not cs or not self.bot.application_id:
            return self.html(page("Вход", '<div class="card"><h2>Вход через Discord скоро заработает</h2><p class="muted">'
                                  'Владелец бота ещё настраивает его. А пока: на сервере семьи напиши '
                                  '<code>/семья сайт</code> — бот пришлёт личную ссылку для входа.</p>'
                                  '<a class="btn" href="/">На главную</a></div>', bot_name=self.bot_name(),
                                  invite=self.invite()))
        state = pysecrets.token_urlsafe(24)
        q = urllib.parse.urlencode({"client_id": self.bot.application_id, "response_type": "code",
                                    "scope": "identify guilds", "redirect_uri": self.redirect_uri(), "state": state,
                                    "prompt": "none"})
        resp = web.HTTPFound(f"https://discord.com/oauth2/authorize?{q}")
        resp.set_cookie(STATE_COOKIE, state, max_age=600, httponly=True, secure=self.secure(), samesite="Lax")
        resp.set_cookie("shv_next", safe_path(request.query.get("next")), max_age=600, httponly=True,
                        secure=self.secure(), samesite="Lax")
        raise resp

    async def h_callback(self, request):
        state, code = request.query.get("state", ""), request.query.get("code", "")
        if state.startswith(VERIFY):  # кандидат подтверждает Discord для заявки — это не вход на сайт
            return await self.verify_callback(request)
        mine = request.cookies.get(STATE_COOKIE, "")
        same = bool(state) and hmac.compare_digest(state.encode("utf-8", "replace"), mine.encode("utf-8", "replace"))
        if same and request.query.get("error") == "access_denied":
            return self.html(page("Вход", '<div class="card"><h2>Ты отменил вход</h2><p class="muted">Сайт ничего не узнал. '
                                  'Передумаешь — войди снова.</p><a class="btn" href="/login">Войти через Discord</a> '
                                  '<a class="btn ghost" href="/">На главную</a></div>', bot_name=self.bot_name()))
        if not code or not same:
            return self.html(page("Вход", '<div class="card"><h2>Вход не удался</h2><p class="muted">Ссылка '
                                  'устарела или открыта в другом браузере. Попробуй ещё раз.</p>'
                                  '<a class="btn" href="/login">Войти снова</a></div>', bot_name=self.bot_name()), 400)
        try:
            user = await self.exchange(code)
        except Exception as e:  # noqa: BLE001
            log.warning("Сайт: вход через Discord не удался — %s", str(e)[:200])
            return self.html(page("Вход", '<div class="card"><h2>Discord не пустил</h2><p class="muted">Скорее всего '
                                  'адрес возврата не добавлен в Developer Portal или Client Secret неверный — '
                                  'владелец бота увидит подсказку в <code>/бот сайт</code>.</p>'
                                  '<a class="btn" href="/">На главную</a></div>', bot_name=self.bot_name()), 502)
        av = (f"https://cdn.discordapp.com/avatars/{user['id']}/{user['avatar']}.png?size=64"
              if user.get("avatar") else None)
        sess = new_session(user["id"], user.get("global_name") or user.get("username"), av)
        resp = self.login_resp(sess, request.cookies.get("shv_next") or "/")
        resp.del_cookie(STATE_COOKIE)
        resp.del_cookie("shv_next")
        log.info("Сайт: вошёл %s", sess["u"])
        raise resp

    async def exchange(self, code):
        user, guilds = await self.oauth_user(code)
        if isinstance(guilds, list):
            self.uguilds[int(user["id"])] = {"t": time.time(), "list": manageable(guilds)}
        return user

    async def oauth_user(self, code):
        """Код Discord → (пользователь, его серверы или None). Токен нигде не храним."""
        data = {"client_id": str(self.bot.application_id), "client_secret": self.client_secret(),
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri()}
        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.post(f"{API}/oauth2/token", data=data) as r:
                if r.status != 200:
                    raise RuntimeError(f"token {r.status}")
                tok = (await r.json())["access_token"]
            hdr = {"Authorization": f"Bearer {tok}"}
            async with s.get(f"{API}/users/@me", headers=hdr) as r:
                if r.status != 200:
                    raise RuntimeError(f"me {r.status}")
                user = await r.json()
            try:
                async with s.get(f"{API}/users/@me/guilds", headers=hdr) as r:
                    guilds = await r.json() if r.status == 200 else None
            except Exception:  # noqa: BLE001 — без списка серверов вход всё равно работает
                guilds = None
        return user, guilds

    async def h_logout(self, request):
        """«Выйти» гасит этот вход на сервере (кука, оставшаяся у кого-то, больше не пустит); POST с all — все входы."""
        sess = self.session(request)
        if sess:
            self.uguilds.pop(sess["u"], None)
            db, till = self.bot.db, time.time() + (SESSION_MAX + SESSION_DAYS) * 86400
            if request.method == "POST":
                data = await read_form(request)
                if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
                    raise web.HTTPFound("/")
                webform.retire_all(db, sess["u"], till)
                log.warning("Сайт: %s вышел на всех устройствах", sess["u"])
            webform.retire(db, webform.sess_key(sess), till)
        resp = web.HTTPFound("/")
        resp.del_cookie(COOKIE)
        raise resp

    def need(self, request):
        sess = self.session(request)
        if not sess:  # после входа — обратно сюда (от отправки формы — на страницу с формой, а не на адрес отправки)
            raise web.HTTPFound("/?next=" + urllib.parse.quote(safe_path(webform.page_of(request))))
        return sess

    def guild_for(self, request, sess):
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (ValueError, KeyError):
            g = None
        if not g or g not in self.bot.home_guilds or not self.can_manage(g, sess["u"]):
            raise web.HTTPFound("/?no=family")
        return g

    async def h_guild(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        tab = request.query.get("tab", "overview")
        if tab not in {t for t, _, _ in TABS}:
            tab = "overview"
        side = "".join(f'<a class="{"on" if t == tab else ""}" href="/g/{g.id}?tab={t}">{i} {esc(n)}</a>'
                       for t, i, n in TABS)
        side += f'<a href="/team/{g.id}">👥 Люди семьи</a><a href="/">↩️ Все семьи</a>'
        flash = ""
        if request.query.get("saved"):
            flash = f'<div class="flash">✅ {esc(request.query.get("saved"))}</div>'
        if request.query.get("err"):  # часть сохранили, часть нельзя — показываем оба
            flash += f'<div class="flash err">❌ {esc(request.query.get("err"))}</div>'
        self.q = request.query  # фильтры вкладок статистики и журнала
        self.wiz_next = None
        content = getattr(self, f"t_{tab}")(g, sess)
        body = (f'<div class="gh">{guild_icon(g)}<div><h1>{esc(g.name)}</h1><div class="muted">Семья '
                f'{esc(self.bot.family(g)["gen"])}</div></div></div><div class="layout"><nav class="side">{side}</nav>'
                f'<main>{flash}{content}</main></div>')
        return self.html(page(g.name, body, sess, self.bot_name(), self.invite()))

    def form(self, g, sess, what, inner, note=""):
        nxt = getattr(self, "wiz_next", None)  # мастер: после «Сохранить» — на следующий шаг
        hid = f'<input type="hidden" name="next" value="{esc(nxt)}">' if nxt else ""
        return (f'<form method="post" action="/g/{g.id}/{what}"><input type="hidden" name="csrf" '
                f'value="{csrf_of(sess)}">{hid}{inner}<div class="save"><span class="muted small">{esc(note)}</span>'
                f'<button class="btn" type="submit">💾 Сохранить</button></div></form>')

    # ---------- вкладки ----------
    def t_overview(self, g, sess):
        db = self.bot.db
        fam = len(self.bot.family_members(g))
        total = len(MODULES)
        on = sum(module_on(db, g.id, m) for m in MODULES)
        ai = self.bot.ai_for(g)
        stats = [("Участников сервера", g.member_count or 0), ("В семье (по рангам)", fam),
                 ("Модулей включено", f"{on}/{total}"), ("ИИ", ai.name if ai.on else "выключен")]
        st = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat{' s' if len(str(v)) > 9 else ''}">{esc(v)}</div></div>'
                     for k, v in stats)
        offs = [MODULES[m][0] for m in MODULES if not module_on(db, g.id, m)]
        tail = (f'<div class="card"><h2>Выключено</h2><div class="muted">{esc(", ".join(offs))}</div></div>'
                if offs else "")
        return (self.hello_card(g, sess) + f'<div class="stats">{st}</div>' + self.live_voice(g) + self.spark(g) +
                f'{self.tips(g, sess)}{self.audit_block(g)}{tail}<div class="card"><h2>Как это работает</h2><p class="muted">'
                'Сайт меняет те же настройки, что <code>/настройки</code> в Discord, — изменения применяются сразу, '
                'бота перезапускать не нужно. О каждом сохранении бот пишет в канал бот-команд семьи.</p></div>')

    def audit_block(self, g):
        try:
            self.bot.db.c.executescript(AUDIT_SCHEMA)
            rows = self.bot.db.all("SELECT * FROM web_audit WHERE guild_id=? ORDER BY id DESC LIMIT 12", g.id)
        except Exception:  # noqa: BLE001
            return ""
        if not rows:
            return ""
        trs = "".join(f'<tr><td class="kind">{time.strftime("%d.%m %H:%M", time.gmtime(r["ts"] + 10800))}</td>'
                      f'<td class="kind">{esc(r["user_name"] or r["user_id"])}</td><td>{esc(r["text"])}</td></tr>'
                      for r in rows)
        return (f'<div class="card"><h2>🕘 Изменения на сайте</h2><div class="tbl"><table>{trs}</table></div></div>')

    def recall(self, key, sec, fn):
        """Тяжёлые цифры страницы — не чаще раза в sec секунд: несколько человек обновляют «Обзор», считаем один раз."""
        now = time.monotonic()
        hit = self.memo.get(key)
        if hit is None or now - hit[0] > sec:
            for k in [k for k, v in self.memo.items() if now - v[0] > 600]:
                self.memo.pop(k)
            hit = self.memo[key] = (now, fn())
        return hit[1]

    def spark(self, g):
        return self.recall(("spark", g.id), 60, lambda: self.spark_html(g))

    def spark_html(self, g):
        from core import stats
        now = time.time()
        frm = now - 14 * 86400
        try:
            days = stats.family_daily(self.bot.db, g.id, frm, now, extra=stats.live_sessions(self.bot, g, frm, now))
        except Exception:  # noqa: BLE001
            return ""
        days = days[-14:]
        if not any(v for _, v, _, _ in days):
            return ""
        mx = max(v for _, v, _, _ in days) or 1
        wd = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
        import datetime as dt
        cols = "".join(
            f'<div class="col" title="{k[8:10]}.{k[5:7]}: войс {stats.hours(v)}, сообщений {n}, людей {p}">'
            f'<div class="b{"" if v else " z"}" style="height:{max(3, int(100 * v / mx))}%;animation-delay:{i * 0.04:.2f}s">'
            f'</div><div class="d">{wd[dt.date.fromisoformat(k).weekday()]}</div></div>'
            for i, (k, v, n, p) in enumerate(days))
        total = sum(v for _, v, _, _ in days)
        return (f'<div class="card"><div class="mod-h"><h2>📈 Семья в войсе — 14 дней</h2><span class="muted small">'
                f'всего {stats.hours(total)}</span></div><div class="spark">{cols}</div></div>')

    def live_voice(self, g):
        rows = []
        for vc in sorted(getattr(g, "voice_channels", []) or [], key=lambda c: c.position):
            people = [m for m in getattr(vc, "members", []) or [] if getattr(m, "bot", False) is not True]
            if not people:
                continue
            avs = "".join(f'<span class="lv" title="{esc(m.display_name)}">{self.avatar(g, m.id, 30)}</span>'
                          for m in people[:12])
            rows.append(f'<div class="lvrow"><div class="lvch">🔊 {esc(vc.name)}</div><div class="lvav">{avs}'
                        f'{"<span class=muted>+" + str(len(people) - 12) + "</span>" if len(people) > 12 else ""}</div></div>')
        n = sum(len([m for m in getattr(vc, "members", []) or [] if getattr(m, "bot", False) is not True])
                for vc in getattr(g, "voice_channels", []) or [])
        body = "".join(rows) or '<p class="muted">Сейчас в войсе никого. Тишина… подозрительная.</p>'
        return (f'<div class="card"><div class="mod-h"><h2><span class="livedot"></span> Сейчас в войсе: {n}</h2>'
                f'<a class="btn ghost sm" href="/g/{g.id}?tab=voice">🎙 Запись войса</a></div>{body}</div>')

    def hello_card(self, g, sess):
        """Шапка: «Добрый вечер, Даша 👋», подкол Швейцара по её цифрам и сводка недели."""
        from core.webfun import greeting
        f = None
        m = g.get_member(sess["u"]) if g else None
        name = getattr(m, "display_name", None) or sess.get("n") or "друг"
        try:
            f = self.week_facts(g, sess["u"])
            gr = greeting(self.bot, g, sess["u"], str(name), owner=sess["u"] in self.owner_ids(), f=f)
        except Exception:  # noqa: BLE001
            log.exception("Сайт: приветствие")
            return f'<h1>Привет, {esc(name)} 👋</h1>'
        chips = "".join(f'<div class="chip"><span>{esc(k)}</span><b>{esc(v)}</b></div>' for k, v in gr["chips"])
        return (f'<div class="hello"><div class="hello-in"><div class="hi">{esc(gr["hello"])} <span class="wave">👋'
                f'</span></div><div class="jab"><span class="hat">🎩</span><span class="typed" data-text="'
                f'{esc(gr["jab"])}">{esc(gr["jab"])}</span></div><div class="chips">{chips}</div>'
                f'{self.badges_html(g, sess["u"])}</div></div>')

    def tips(self, g, sess):
        """Советы бота: что стоит донастроить (и кнопка, если бот может сделать сам)."""
        db, out = self.bot.db, []
        ai = self.bot.ai_for(g)
        if not ai.on:
            out.append(("🤖 ИИ выключен — Швейцар и юрист молчат. Вставь бесплатный ключ Gemini или Groq.",
                        f'<a class="btn sm" href="/g/{g.id}?tab=ai">Открыть «ИИ»</a>'))
        sug = self.role_suggestions(g, sess["u"])
        if sug:
            names = ", ".join(f"{r.name} → {self.role_label(k)}" for k, r in sug.items())  # все: кнопка привяжет все
            out.append((f"🎭 Похоже, у вас уже есть подходящие роли: {names}. Привязать их?",
                        f'<form method="post" action="/g/{g.id}/suggest"><input type="hidden" name="csrf" '
                        f'value="{csrf_of(sess)}"><button class="btn sm" type="submit">✨ Привязать</button></form>'))
        if not self.bot.family_members(g):
            out.append(("👥 В семье по ролям — никого. Проверь вкладку «Роли»: какая роль у вас «Член семьи».",
                        f'<a class="btn sm" href="/g/{g.id}?tab=roles">Роли</a>'))
        if not db.gget(g.id, "text:rules"):
            out.append(("📜 Правила семьи — стандартные. Впиши свои: бот покажет их в канале правил и юрист будет "
                         "на них опираться.", f'<a class="btn sm" href="/g/{g.id}?tab=texts">Тексты</a>'))
        if not self.bot.ch(g, "botcmd"):
            out.append(("🔧 Нет канала бот-команд — туда бот пишет отчёты и что поменяли на сайте.",
                        f'<a class="btn sm" href="/g/{g.id}?tab=channels">Каналы</a>'))
        if not out:
            return ""
        rows = "".join(f'<div class="tip"><div>{esc(t)}</div><div>{b}</div></div>' for t, b in out)
        return f'<div class="card"><h2>💡 Советы</h2>{rows}</div>'

    def role_suggestions(self, g, uid=None):
        """Подсказки ролей по названиям — кроме ролей, которые бот уже и так использует (созданные им самим).
        uid — кому показываем: роль «Глава» предлагаем только владельцу сервера, привязать её может лишь он."""
        try:
            from cogs.families import suggestions
            sug = suggestions(self.bot, g)
        except Exception:  # noqa: BLE001
            return {}
        return {k: r for k, r in sug.items() if str(self.bot.db.gget(g.id, f"role:{k}") or "") != str(r.id)
                and not (k == "leader" and uid is not None and uid != g.owner_id)
                and not layout.role_off(self.bot.db, g, k)}  # семья отметила «не нужна» — не навязываем

    def role_label(self, key):
        from core import config
        return config.ROLE_NAMES.get(key, key)

    async def h_suggest(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(f"/g/{g.id}")
        done, by = [], g.get_member(sess["u"])
        for k, role in self.role_suggestions(g, sess["u"]).items():
            if layout.bind_refusal(self.bot.db, g, by, role, k):
                continue
            layout.bind_role(self.bot.db, g, k, role.id)
            done.append(f"{self.role_label(k)} → {role.name}")
        if done:
            self.bot.spawn(self.announce(g, sess, done), name="web-announce")
        raise web.HTTPFound(f"/g/{g.id}?tab=roles&saved=" + urllib.parse.quote(f"Привязано ролей: {len(done)}"))

    def t_check(self, g, sess):
        from core import health
        try:
            items = health.check(self.bot, g)
        except Exception:  # noqa: BLE001
            log.exception("Сайт: проверка семьи")
            return ('<div class="card"><h2>Проверка не удалась</h2><p class="muted">Попробуй в Discord: '
                    '<code>/семья проверка</code>.</p></div>')
        order = {health.BAD: 0, health.WARN: 1, health.OK: 2}
        rows = "".join(f'<div class="act"><div>{health.ICON[i.level]} {esc(i.text)}</div></div>'
                       for i in sorted(items, key=lambda i: order[i.level]))
        return (f'<div class="card"><h2>{esc(health.summary(items))}</h2><p class="muted small">Исправлять — кнопками '
                f'в Discord: <code>/семья проверка</code>.</p><div class="acts">{rows}</div></div>')

    def role_rows(self, g):
        from core import config
        out = []
        for k, *_ in config.ROLES:
            if k.startswith("n_"):
                continue
            rid = self.bot.db.gget(g.id, f"role:{k}")
            r = g.get_role(int(rid)) if rid and str(rid).isdecimal() else None
            out.append((k, config.ROLE_NAMES.get(k, k), r, bool(self.bot.db.gget(g.id, f"rolemap:{k}"))))
        return out

    def extra_ids(self, g, k):
        return [int(x) for x in str(self.bot.db.gget(g.id, f"rolex:{k}") or "").split(",") if x.strip().isdecimal()]

    def can_edit_role(self, g, r):
        me = getattr(g, "me", None)
        try:
            return bool(r and me and not r.managed and not r.is_default() and r < me.top_role)
        except TypeError:
            return False

    def roles_advanced(self, g, sess):
        from core.webmeta import ROLE_GROUPS, ROLE_INFO
        roles = [r for r in sorted(g.roles, key=lambda r: -r.position) if not r.managed and not r.is_default()]
        groups = {name: [] for name in ROLE_GROUPS}
        for k, name, cur, own in self.role_rows(g):
            grp, about = ROLE_INFO.get(k, ("Служебные", ""))
            extra = set(self.extra_ids(g, k))
            opts = '<option value="">— бот создаст свою при сборке —</option>' + "".join(
                f'<option value="{r.id}"{" selected" if cur and cur.id == r.id else ""}>{esc(r.name)}</option>'
                for r in roles)
            xopts = "".join(f'<option value="{r.id}"{" selected" if r.id in extra else ""}>{esc(r.name)}</option>'
                            for r in roles if not (cur and r.id == cur.id))
            tag = ('<span class="pill ok">ваша роль</span>' if own and cur else
                   '<span class="pill">создана ботом</span>' if cur else '<span class="pill warn">нет</span>')
            edit = ""
            if cur and self.can_edit_role(g, cur):
                color = f"#{cur.colour.value:06x}" if getattr(cur.colour, "value", 0) else "#99aab5"
                edit = (f'<div class="row2"><div><label class="f small">Название на сервере (можно с эмодзи)</label>'
                        f'<input type="text" name="rn:{k}" maxlength="100" value="{esc(cur.name)}"></div>'
                        f'<div class="colw"><label class="f small">Цвет</label><input type="color" name="rc:{k}" '
                        f'value="{color}"></div></div>')
            groups.setdefault(grp, []).append(
                f'<div class="item"><div class="mod-h"><b>{esc(name)}</b>{tag}</div><div class="muted small">'
                f'{esc(about)}</div><label class="f small">Роль на сервере</label><select name="r:{k}">{opts}</select>'
                f'<label class="f small">Ещё роли с тем же значением <span class="muted">(Ctrl/⌘ — несколько)</span>'
                f'</label><select name="rx:{k}" multiple size="3">{xopts}</select>{edit}</div>')
        cards = "".join(f'<div class="card"><h2>{esc(grp)}</h2>{"".join(items)}</div>'
                        for grp, items in groups.items() if items)
        # все роли сервера: к чему бот их относит
        ref = {}
        for k, name, cur, own in self.role_rows(g):
            for rid in ([cur.id] if cur else []) + self.extra_ids(g, k):
                ref.setdefault(rid, []).append(name)
        rows = "".join(f'<tr><td>{esc(r.name)}</td><td>{len(getattr(r, "members", []) or [])}</td><td>'
                       f'{esc(", ".join(ref.get(r.id, [])) or "—")}</td></tr>' for r in roles)
        overview = (f'<div class="card"><h2>Все роли сервера</h2><p class="muted small">Как бот понимает каждую роль. '
                    f'«—» — бот её не учитывает (например, игровые роли).</p><div class="tbl"><table><tr><th>Роль</th>'
                    f'<th>Людей</th><th>Для бота это</th></tr>{rows}</table></div></div>')
        intro = ('<div class="card"><h2>🎭 Роли</h2><p class="muted">У каждой семьи своя иерархия. Укажи, какая роль '
                 'вашего сервера — это «Глава», «Старший состав» и т.д. Если у вас несколько ролей одного уровня '
                 '(например, «Капитан» и «Лейтенант» — оба старший состав), добавь их в «Ещё роли». Ваши роли бот не '
                 'переименовывает и права не меняет — только то, что ты поменяешь здесь сам.</p></div>')
        return intro + self.form(g, sess, "roles", cards, "Права бота сразу считаются по новым ролям") + overview

    def channels_advanced(self, g, sess):
        from core import config
        from core.webmeta import CHANNEL_PURPOSE
        texts = sorted((c for c in getattr(g, "text_channels", []) or []), key=lambda c: c.position)
        voices = sorted((c for c in getattr(g, "voice_channels", []) or []), key=lambda c: c.position)
        cards = []
        for cat in config.STRUCTURE:
            items = []
            for spec in cat.get("channels", []):
                ctype, key, name = spec[0], spec[1], spec[2]
                cid = self.bot.db.gget(g.id, f"ch:{key}")
                c = g.get_channel(int(cid)) if cid and str(cid).isdecimal() else None
                own = bool(self.bot.db.gget(g.id, f"chmap:{key}"))
                pool = texts if ctype == "text" else voices
                opts = '<option value="">— не привязан (создаст «Собрать сервер») —</option>' + "".join(
                    f'<option value="{x.id}"{" selected" if c and c.id == x.id else ""}>'
                    f'{"#" if ctype == "text" else "🔊 "}{esc(x.name)}</option>' for x in pool)
                tag = ('<span class="pill ok">ваш канал</span>' if own and c else
                       '<span class="pill">создан ботом</span>' if c else '<span class="pill warn">нет</span>')
                ren = (f'<label class="f small">Название (можно с эмодзи)</label><input type="text" name="cn:{key}" '
                       f'maxlength="100" value="{esc(c.name)}">') if c else ""
                items.append(f'<div class="item"><div class="mod-h"><b>{esc(CHANNEL_PURPOSE.get(key, name))}</b>{tag}'
                             f'</div><div class="muted small">у бота по умолчанию: {esc(name)}</div>'
                             f'<label class="f small">Канал на сервере</label><select name="c:{key}">{opts}</select>'
                             f'{ren}</div>')
            if items:
                cards.append(f'<div class="card"><h2>{esc(cat["name"])}</h2>{"".join(items)}</div>')
        intro = ('<div class="card"><h2>💬 Каналы</h2><p class="muted">Здесь — зачем каждый канал нужен боту. Можно '
                 'привязать свой канал (любой игры и с любым названием) вместо созданного ботом и переименовать '
                 'канал прямо отсюда. Привязанные каналы бот не пересоздаёт и права в них не меняет.</p></div>')
        return intro + self.form(g, sess, "channels", "".join(cards), "Переименование — сразу на сервере")

    def t_roster(self, g, sess):
        from core import config
        db = self.bot.db
        warns = {r["user_id"]: r["n"] for r in db.all(
            "SELECT user_id, COUNT(*) n FROM warns WHERE guild_id=? AND active=1 GROUP BY user_id", g.id)}
        act = {r["user_id"]: r for r in db.all("SELECT user_id, week_voice, week_messages, last_seen FROM activity "
                                               "WHERE guild_id=?", g.id)}
        people = sorted(self.bot.family_members(g), key=lambda m: (self.bot.rank_index(m), m.display_name.lower()))
        order = list(config.ROSTER_ORDER)
        rows = []
        for m in people:
            i = self.bot.rank_index(m)
            rank = "Владелец" if i < 0 else config.ROLE_NAMES.get(order[i], "?") if i < len(order) else "—"
            a = act.get(m.id)
            voice = f"{(a['week_voice'] or 0) // 3600} ч" if a else "—"
            msgs = (a["week_messages"] or 0) if a else 0
            seen = (a["last_seen"] or "")[:10] if a else ""
            w = warns.get(m.id, 0)
            wcell = f'<span class="pill bad">{w}</span>' if w else "0"
            rows.append(f'<tr><td><a href="/g/{g.id}?tab=stats&u={m.id}">{esc(m.display_name)}</a></td>'
                        f"<td>{esc(rank)}</td><td>{voice}</td><td>{msgs}</td>"
                        f"<td>{wcell}</td><td>{esc(seen)}</td></tr>")
        body = "".join(rows) or '<tr><td colspan="6" class="muted">В семье пока никого (роли семьи не выданы)</td></tr>'
        return (f'<div class="card"><h2>Состав: {len(people)}</h2><p class="muted small">Войс и сообщения — за эту '
                f'неделю. Нажми на ник — карточка человека: ранг, должности, роли, отпуск, работа, выговоры.</p><div class="tbl"><table><tr><th>Ник</th><th>Ранг</th><th>Войс</th><th>Сообщ.</th>'
                f'<th>Выговоры</th><th>Был</th></tr>{body}</table></div></div>')

    # ---------- статистика и журнал ----------
    def period(self):
        from core import stats
        q = self.q
        kind = q.get("p", "week")
        return (kind,) + stats.period(kind, q.get("from"), q.get("to"))

    def name_of(self, g, uid):
        m = g.get_member(int(uid)) if uid else None
        return m.display_name if m else (f"ушёл с сервера ({uid})" if uid else "—")

    def rank_of(self, g, uid):
        from core import config
        m = g.get_member(int(uid))
        if not m:
            return "—"
        i = self.bot.rank_index(m)
        order = list(config.ROSTER_ORDER)
        return "Владелец" if i < 0 else config.ROLE_NAMES.get(order[i], "—") if i < len(order) else "не в семье"

    def filter_form(self, g, tab, extra="", action=None):
        q = self.q
        kind = q.get("p", "week")
        opts = "".join(f'<option value="{k}"{" selected" if k == kind else ""}>{n}</option>' for k, n in (
            ("day", "Сегодня"), ("week", "7 дней"), ("month", "30 дней"), ("all", "Всё время"),
            ("custom", "Свой период")))
        return (f'<form class="card filters" method="get" action="{action or f"/g/{g.id}"}"><input type="hidden" name="tab" '
                f'value="{tab}"><div><label class="f small">Период</label><select name="p">{opts}</select></div>'
                f'<div><label class="f small">С (для своего)</label><input type="date" name="from" '
                f'value="{esc(q.get("from", ""))}"></div><div><label class="f small">По</label><input type="date" '
                f'name="to" value="{esc(q.get("to", ""))}"></div>{extra}'
                f'<button class="btn" type="submit">Показать</button></form>')

    def stats_rows(self, g):
        from core import stats
        kind, frm, to, label = self.period()
        live = stats.live_sessions(self.bot, g, frm, to)
        tot = stats.totals(self.bot.db, g.id, frm, to, extra=live)
        if kind == "all":  # за всё время — ещё и общий счётчик (он ведётся дольше подробной статистики)
            for r in self.bot.db.all("SELECT user_id, voice_seconds, messages FROM activity WHERE guild_id=?", g.id):
                d = tot.setdefault(r["user_id"], {"voice": 0, "msgs": 0, "days": 0, "last": 0})
                d["voice"] = max(d["voice"], r["voice_seconds"] or 0)
                d["msgs"] = max(d["msgs"], r["messages"] or 0)
        who = self.q.get("who", "family")
        fam = {m.id for m in self.bot.family_members(g)}
        if who == "family":
            for uid in fam:
                tot.setdefault(uid, {"voice": 0, "msgs": 0, "days": 0, "last": 0})
            tot = {u: d for u, d in tot.items() if u in fam}
        find = (self.q.get("q") or "").strip().lower()
        rows = []
        for uid, d in tot.items():
            name = self.name_of(g, uid)
            if find and find not in name.lower():
                continue
            rows.append((uid, name, d))
        sort = self.q.get("sort", "voice")
        key = {"voice": lambda x: -x[2]["voice"], "msgs": lambda x: -x[2]["msgs"], "days": lambda x: -x[2]["days"],
               "name": lambda x: x[1].lower()}.get(sort, lambda x: -x[2]["voice"])
        rows.sort(key=key)
        return rows, label

    def t_stats(self, g, sess):
        from core import stats
        if self.q.get("u"):
            return self.person(g, sess, as_id(self.q.get("u")) or 0)
        q = self.q
        who = q.get("who", "family")
        sort = q.get("sort", "voice")
        extra = (f'<div><label class="f small">Кого</label><select name="who"><option value="family"'
                 f'{" selected" if who == "family" else ""}>Семья</option><option value="all"'
                 f'{" selected" if who == "all" else ""}>Все на сервере</option></select></div>'
                 f'<div><label class="f small">Сортировка</label><select name="sort">' + "".join(
                     f'<option value="{k}"{" selected" if k == sort else ""}>{n}</option>' for k, n in (
                         ("voice", "Войс"), ("msgs", "Сообщения"), ("days", "Активные дни"), ("name", "Имя"))) +
                 f'</select></div><div><label class="f small">Поиск</label><input type="text" name="q" '
                 f'value="{esc(q.get("q", ""))}" placeholder="ник"></div>')
        rows, label = self.stats_rows(g)
        tv = sum(d["voice"] for _, _, d in rows)
        tm = sum(d["msgs"] for _, _, d in rows)
        active = sum(1 for _, _, d in rows if d["voice"] or d["msgs"])
        top = max((d["voice"] for _, _, d in rows), default=0) or 1
        none = (0, None)
        prev = self.prev_period(g, rows)
        cards = [("Войс всего", stats.hours(tv), self.delta(*prev.get("voice", none))),
                 ("Сообщений", tm, self.delta(*prev.get("msgs", none))),
                 ("Активных", f"{active} из {len(rows)}", self.delta(*prev.get("active", none))),
                 ("Период", label, "")]
        st = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat{" s" if len(str(v)) > 9 else ""}">'
                     f'{esc(v)}</div>{d}</div>' for k, v, d in cards)
        trs = []
        for uid, name, d in rows[:500]:
            last = time.strftime("%d.%m %H:%M", time.gmtime(d["last"] + 3 * 3600)) if d.get("last") else "—"
            pct = int(100 * d["voice"] / top)
            trs.append(f'<tr><td><a href="/g/{g.id}?tab=stats&u={uid}&p={esc(q.get("p", "week"))}'
                       f'&from={esc(q.get("from", ""))}&to={esc(q.get("to", ""))}">{esc(name)}</a></td>'
                       f'<td>{esc(self.rank_of(g, uid))}</td><td>{stats.hours(d["voice"])}<div class="meter">'
                       f'<i style="width:{pct}%"></i></div></td><td>{d["msgs"]}</td><td>{d["days"]}</td><td>{last}</td></tr>')
        body = "".join(trs) or '<tr><td colspan="6" class="muted">За этот период данных нет</td></tr>'
        csv_q = urllib.parse.urlencode({k: q.get(k, "") for k in ("p", "from", "to", "who", "q", "sort")})
        note = ('<p class="muted small">Подробная статистика (сессии, «с кем», по дням) пишется с версии 2026.12.02 — '
                'за прошлое есть только общие счётчики («Всё время»).</p>')
        return (self.filter_form(g, "stats", extra) + f'<div class="stats">{st}</div>' + self.podium(g, rows) +
                self.heat_block(g) +
                f'<div class="card"><div class="mod-h"><h2>Люди</h2><a class="btn ghost" href="/g/{g.id}/stats.csv?'
                f'{csv_q}">⬇️ CSV</a></div>{note}<div class="tbl"><table class="nw"><tr><th>Ник</th><th>Ранг</th><th>Войс</th>'
                f'<th>Сообщ.</th><th>Дней</th><th>Последний войс</th></tr>{body}</table></div></div>')

    def week_facts(self, g, uid):
        from core.webfun import facts
        return self.recall(("facts", g.id, uid), 45, lambda: facts(self.bot, g, uid))

    def badges_html(self, g, uid):
        from core.webfun import badges
        try:
            bs = badges(self.week_facts(g, uid))
        except Exception:  # noqa: BLE001
            return ""
        if not bs:
            return ""
        items = "".join(f'<div class="badge" title="{esc(d)}"><span class="be">{e}</span><span>{esc(t)}</span></div>'
                        for e, t, d in bs)
        return f'<div class="badges">{items}</div>'

    def avatar(self, g, uid, size=40):
        m = g.get_member(int(uid)) if uid else None
        av = getattr(getattr(m, "display_avatar", None), "url", None) if m else None
        name = m.display_name if m else "?"
        if isinstance(av, str) and av.startswith("http"):
            return f'<img class="av" style="width:{size}px;height:{size}px" src="{esc(av)}" alt="">'
        h = sum(map(ord, str(uid))) % 360
        return (f'<div class="av" style="width:{size}px;height:{size}px;background:hsl({h},55%,45%);display:grid;'
                f'place-items:center;font-weight:700;color:#fff">{esc(name[:1].upper())}</div>')

    def prev_period(self, g, rows):
        """{цифра: (сейчас, в прошлом таком же отрезке)} для ▲/▼. «Всё время» — не сравниваем."""
        from core import stats
        kind, frm, to, _ = self.period()
        if kind == "all" or frm <= 0:
            return {}
        return stats.before(self.bot.db, g.id, frm, to, {uid for uid, _, _ in rows},
                            stats.live_sessions(self.bot, g, frm, to))

    @staticmethod
    def delta(now, before):
        if before is None:
            return ""
        if not before:
            return '<div class="dl up">▲ новое</div>' if now else ""
        p = round((now - before) * 100 / before)
        if p == 0:
            return '<div class="dl">= как раньше</div>'
        return (f'<div class="dl {"up" if p > 0 else "down"}">{"▲" if p > 0 else "▼"} {abs(p)}% к прошлому '
                f'периоду</div>')

    def podium(self, g, rows):
        from core import stats
        top = [r for r in rows if r[2]["voice"] > 0]
        top.sort(key=lambda r: -r[2]["voice"])
        top = top[:3]
        if len(top) < 2:
            return ""
        order = [1, 0, 2][:len(top)]
        medals = ["🥇", "🥈", "🥉"]
        cols = "".join(
            f'<div class="pod p{i + 1}"><div class="pav">{self.avatar(g, top[i][0], 56)}<span class="medal">{medals[i]}'
            f'</span></div><div class="pn">{esc(top[i][1])}</div><div class="muted small">{stats.hours(top[i][2]["voice"])}'
            f'</div><div class="block">{i + 1}</div></div>' for i in order)
        return f'<div class="card"><h2>🏆 Короли войса</h2><div class="podium">{cols}</div></div>'

    def heat_block(self, g):
        from core import stats
        kind, frm, to, label = self.period()
        frm = max(frm, to - 60 * 86400)
        grid = stats.heatmap(self.bot.db, g.id, frm, to, extra=stats.live_sessions(self.bot, g, frm, to))
        mx = max(max(r) for r in grid) or 1
        days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        cells = "".join(f'<div class="hl">{d}</div>' + "".join(
            f'<div class="hc" style="--a:{grid[i][h] / mx:.3f}" title="{d} {h:02d}:00 — {stats.hours(grid[i][h])} '
            f'человеко-времени"></div>' for h in range(24)) for i, d in enumerate(days))
        hours = '<div></div>' + "".join(f'<div class="hh">{h if h % 3 == 0 else ""}</div>' for h in range(24))
        best = max(((grid[i][h], i, h) for i in range(7) for h in range(24)), default=(0, 0, 0))
        tip = (f'Пик — {days[best[1]].lower()} около {best[2]:02d}:00. Лучшее время для сбора 😉' if best[0] else
               'Пока мало данных — карта заполнится сама.')
        return (f'<div class="card"><h2>🔥 Когда семья в войсе</h2><p class="muted small">{esc(label)}, по Москве. '
                f'{esc(tip)}</p><div class="heat">{hours}{cells}</div></div>')

    def person(self, g, sess, uid, me=False):
        from core import stats
        kind, frm, to, label = self.period()
        db = self.bot.db
        live = stats.live_sessions(self.bot, g, frm, to)
        tot = stats.totals(db, g.id, frm, to, extra=live, uid=uid).get(uid, {"voice": 0, "msgs": 0, "days": 0, "last": 0})
        name = self.name_of(g, uid)
        back = "" if me else \
            f'<a class="btn ghost" href="/g/{g.id}?tab=stats&p={esc(self.q.get("p", "week"))}">↩️ Ко всем</a>'
        extra = f'<input type="hidden" name="u" value="{uid}">'
        cards = [("Войс", stats.hours(tot["voice"])), ("Сообщений", tot["msgs"]), ("Активных дней", tot["days"]),
                 ("Ранг", self.rank_of(g, uid))]
        st = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat{' s' if len(str(v)) > 9 else ''}">{esc(v)}</div></div>'
                     for k, v in cards)
        days = stats.daily(db, g.id, uid, frm, to, extra=live)
        mx = max((v for _, v, _ in days), default=0) or 1
        bars = "".join(f'<div class="{"" if v else "z"}" style="height:{max(2, int(100 * v / mx))}%" '
                       f'title="{k}: {stats.hours(v)}, сообщений {n}"></div>' for k, v, n in days)
        chart = (f'<div class="card"><h2>Войс по дням</h2><div class="bars">{bars}</div><div class="barx"><span>'
                 f'{days[0][0] if days else ""}</span><span>{days[-1][0] if days else ""}</span></div></div>'
                 if days else "")
        tog = stats.together(db, g.id, uid, frm, to, extra=live)[:20]
        tmax = tog[0][1] if tog else 1
        trs = "".join((f'<tr><td>{esc(self.name_of(g, o))}</td>' if me else
                       f'<tr><td><a href="/g/{g.id}?tab=stats&u={o}&p={esc(self.q.get("p", "week"))}">'
                       f'{esc(self.name_of(g, o))}</a></td>') +
                      f'<td>{stats.hours(sec)}<div class="meter"><i style="width:'
                      f'{int(100 * sec / tmax)}%"></i></div></td></tr>' for o, sec in tog) or \
            '<tr><td colspan="2" class="muted">Ни с кем не пересекался в войсе</td></tr>'
        chans = sorted(stats.by_channel(db, g.id, uid, frm, to, extra=live).items(),
                       key=lambda x: -(x[1]["voice"] * 10 + x[1]["msgs"]))[:20]
        crs = "".join(f'<tr><td>{esc(getattr(g.get_channel(int(c or 0)), "name", "удалённый канал"))}</td>'
                      f'<td>{stats.hours(v["voice"]) if v["voice"] else "—"}</td><td>{v["msgs"] or "—"}</td></tr>'
                      for c, v in chans) or '<tr><td colspan="3" class="muted">Нет данных</td></tr>'
        log_rows = db.all("SELECT * FROM member_log WHERE guild_id=? AND (user_id=? OR actor_id=?) AND ts>=? AND ts<? "
                          "ORDER BY ts DESC LIMIT 60", g.id, uid, uid, frm, to) \
            if db.one("SELECT name FROM sqlite_master WHERE name='member_log'") else []
        lrs = "".join(self.log_tr(g, r) for r in log_rows) or \
            '<tr><td colspan="3" class="muted">Нет записей (журнал: модуль «Журнал действий»)</td></tr>'
        warns = db.all("SELECT * FROM warns WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 20", g.id, uid)
        wrs = "".join(f'<tr><td>{esc((w["created_at"] or "")[:10])}</td><td>{esc(w["reason"] or "")}</td><td>'
                      f'{"активен" if w["active"] else "снят"}</td></tr>' for w in warns) or \
            '<tr><td colspan="3" class="muted">Выговоров нет</td></tr>'
        fines = ""
        try:
            fr = db.all("SELECT * FROM fines WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 20", g.id, uid)
        except Exception:  # noqa: BLE001
            fr = []
        if fr:
            from core.parse import fmt_amount
            frs = "".join(f'<tr><td>{time.strftime("%d.%m.%Y", time.gmtime(r["ts"] + 10800))}</td><td>'
                          f'{esc(fmt_amount(r["amount"]))}</td><td>{esc(r["reason"] or "")}</td><td>'
                          f'{"оплачен" if r["paid"] == 1 else "отменён" if r["paid"] == -1 else "<b>должен</b>"}</td></tr>'
                          for r in fr)
            fines = f'<div class="card"><h2>Штрафы</h2><div class="tbl"><table>{frs}</table></div></div>'
        job = ""
        try:
            j = db.one("SELECT job, post FROM member_jobs WHERE guild_id=? AND user_id=?", g.id, uid)
            if j and j["job"]:
                job = f'<p class="muted">💼 Работа в игре: <b>{esc(j["job"])}</b>{(" — " + esc(j["post"])) if j["post"] else ""}</p>'
        except Exception:  # noqa: BLE001
            pass
        action = f"/me/{g.id}" if me else None
        manage = "" if me or not self.can_manage(g, sess["u"]) else self.manage_block(g, sess, uid)
        return (f'<div class="mod-h" style="margin-bottom:12px"><h2>👤 {esc(name)}</h2>{back}</div>{job}{manage}'
                + self.badges_html(g, uid)
                + self.filter_form(g, "stats", "" if me else extra, action) + f'<div class="stats">{st}</div>{chart}'
                f'<div class="grid"><div class="card"><h2>С кем был в войсе</h2><div class="tbl"><table>{trs}</table>'
                f'</div></div><div class="card"><h2>Где</h2><div class="tbl"><table><tr><th>Канал</th><th>Войс</th>'
                f'<th>Сообщ.</th></tr>{crs}</table></div></div></div>'
                f'<div class="card"><h2>Что делал ({esc(label)})</h2><div class="tbl"><table>{lrs}</table></div></div>'
                f'<div class="card"><h2>Выговоры</h2><div class="tbl"><table>{wrs}</table></div></div>{fines}')

    async def h_me(self, request):
        """Мой профиль — любой участник семьи: своя статистика, с кем сидел, выговоры, штрафы."""
        sess = self.need(request)
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        if not g or g not in self.bot.home_guilds or not g.get_member(sess["u"]):
            raise web.HTTPFound("/")
        self.q = request.query
        flash = f'<div class="flash">✅ {esc(request.query.get("saved"))}</div>' if request.query.get("saved") else ""
        body = (f'<div class="gh">{guild_icon(g)}<div><h1>{esc(g.name)}</h1><div class="muted">Мой профиль</div>'
                f'</div></div>' + flash + self.me_extra(g, sess, "top") + self.person(g, sess, sess["u"], me=True)
                + self.me_extra(g, sess, "bottom"))
        return self.html(page("Мой профиль", body, sess, self.bot_name(), self.invite()))

    def log_text(self, g, text):
        def clock(m):
            try:
                return time.strftime("%H:%M", time.gmtime(int(m.group(1)) + 10800))
            except (ValueError, OverflowError, OSError):
                return m.group(0)  # такого времени не бывает (метку мог написать кто угодно) — показываем как есть
        t = esc(text)
        t = re.sub(r"(&lt;@!?\d+&gt;)\s*`[^`]*`", lambda m: m.group(1), t)
        t = re.sub(r"&lt;@!?(\d+)&gt;", lambda m: "<b>" + esc(self.name_of(g, int(m.group(1)))) + "</b>", t)
        t = re.sub(r"&lt;#(\d+)&gt;", lambda m: "#" + esc(getattr(g.get_channel(int(m.group(1))), "name", "канал")), t)
        t = re.sub(r"&lt;t:(\d+)(:\w)?&gt;", clock, t)
        t = re.sub(r"`([^`]*)`", r"<span class='muted'>(\1)</span>", t)
        return t.replace("**", "")

    def log_tr(self, g, r):
        from cogs.journal import KINDS
        when = time.strftime("%d.%m %H:%M", time.gmtime(r["ts"] + 3 * 3600))
        play = (f' <a class="play" href="/g/{g.id}?tab=voice&at={int(r["ts"])}" title="Открыть в записи войса">▶</a>'
                if r["kind"] in ("voice", "mic") else "")
        return (f'<tr><td class="kind">{when}</td><td class="kind">{esc(KINDS.get(r["kind"], r["kind"]))}</td>'
                f'<td>{self.log_text(g, r["text"] or "")}{play}</td></tr>')

    def t_journal(self, g, sess):
        from cogs.journal import KINDS
        db = self.bot.db
        if not db.one("SELECT name FROM sqlite_master WHERE name='member_log'"):
            return '<div class="card"><h2>Журнал пуст</h2></div>'
        q = self.q
        kind, frm, to, label = self.period()
        k = q.get("k", "")
        uid = as_id(q.get("who"))
        sql, args = "SELECT * FROM member_log WHERE guild_id=? AND ts>=? AND ts<?", [g.id, frm, to]
        if k in KINDS:
            sql += " AND kind=?"
            args.append(k)
        if uid:
            sql += " AND (user_id=? OR actor_id=?)"
            args += [uid, uid]
        find = (q.get("q") or "").strip()
        if find:
            sql += " AND text LIKE ?"
            args.append(f"%{find[:50]}%")
        rows = db.all(sql + " ORDER BY ts DESC LIMIT 400", *args)
        people = sorted({m for m in self.bot.family_members(g)}, key=lambda m: m.display_name.lower())
        extra = ('<div><label class="f small">Что</label><select name="k"><option value="">Всё</option>' + "".join(
            f'<option value="{x}"{" selected" if x == k else ""}>{esc(n)}</option>' for x, n in KINDS.items()) +
            '</select></div><div><label class="f small">Кто</label><select name="who"><option value="">Все</option>'
            + "".join(f'<option value="{m.id}"{" selected" if uid == m.id else ""}>{esc(m.display_name)}</option>'
                      for m in people) +
            f'</select></div><div><label class="f small">Текст</label><input type="text" name="q" '
            f'value="{esc(find)}" placeholder="слово"></div>')
        trs = "".join(self.log_tr(g, r) for r in rows) or '<tr><td colspan="3" class="muted">Ничего не найдено</td></tr>'
        return (self.filter_form(g, "journal", extra) + f'<div class="card"><h2>Журнал: {len(rows)}'
                f'{"+" if len(rows) == 400 else ""} записей ({esc(label)})</h2><p class="muted small">Кто куда '
                'заходил, кто что менял, кого переносили и мьютили. Хранится столько дней, сколько стоит в «Числа» → '
                f'«Журнал действий».</p><div class="tbl"><table><tr><th>Когда</th><th>Что</th><th>Событие</th></tr>'
                f'{trs}</table></div></div>')

    async def h_stats_csv(self, request):
        from core.plots import to_csv
        sess = self.need(request)
        g = self.guild_for(request, sess)
        self.q = request.query
        rows, label = self.stats_rows(g)
        body = to_csv(["ID", "Ник", "Ранг", "Войс (часы)", "Сообщения", "Активных дней", "Период"],
                      [[uid, name, self.rank_of(g, uid), round(d["voice"] / 3600, 2), d["msgs"], d["days"], label]
                       for uid, name, d in rows])
        return web.Response(body=body, content_type="text/csv", headers={
            "Content-Disposition": "attachment; filename=stats.csv"})

    # ---------- сообщения: конструктор и отложенные ----------
    def t_post(self, g, sess):
        chans = [c for c in sorted(getattr(g, "text_channels", []) or [], key=lambda c: c.position)]
        news = self.bot.ch(g, "news")
        copts = "".join(f'<option value="{c.id}"{" selected" if news and c.id == news.id else ""}>#{esc(c.name)}</option>'
                        for c in chans)
        roles = [r for r in sorted(g.roles, key=lambda r: -r.position) if not r.managed and not r.is_default()]
        popts = ('<option value="">Без пинга</option><option value="here">@here — кто в сети</option>'
                 '<option value="everyone">@everyone — все</option>' +
                 "".join(f'<option value="{r.id}">@{esc(r.name)}</option>' for r in roles))
        form = (f'<form class="card" id="postf" method="post" action="/g/{g.id}/send" enctype="multipart/form-data"><input type="hidden" name="csrf" '
                f'value="{csrf_of(sess)}"><input type="hidden" name="once" value="{pysecrets.token_hex(8)}">'
                f'<h2>✍️ Новое сообщение</h2><div class="grid2"><div>'
                f'<label class="f">Канал</label><select name="channel">{copts}</select>'
                f'<label class="f">Заголовок</label><input type="text" name="title" maxlength="250" id="pt" '
                f'placeholder="📢 Сбор в 20:00" oninput="pv()">'
                f'<label class="f">Текст (можно **жирный**, *курсив*, эмодзи)</label><textarea name="text" class="plain" '
                f'maxlength="4000" id="px" oninput="pv()" placeholder="Всем быть в войсе «Общий сбор»…"></textarea>'
                f'<div class="row2"><div><label class="f">Картинка — файл с компьютера или телефона</label>'
                f'<input type="file" name="imagefile" accept="image/png,image/jpeg,image/gif,image/webp" id="pf" '
                f'onchange="pv()"><input type="text" name="image" maxlength="500" id="pi" oninput="pv()" '
                f'placeholder="…или ссылка https://" style="margin-top:6px"><div class="muted small">PNG, JPG, GIF, '
                f'WEBP до 8 МБ</div><label class="f">…или обложка от бота</label><select name="cover">'
                f'<option value="">— нет (своя картинка или без неё)</option><option value="ai">🎨 Обложка от ИИ: '
                f'картинка + заголовок</option><option value="plain">🟨 Обложка без рисунка: фон семьи + заголовок'
                f'</option></select><div class="muted small">Обложку бот нарисует при отправке (ИИ — до минуты). '
                f'Своя картинка главнее.</div></div>'
                f'<div class="colw"><label class="f">Цвет</label><input type="color" name="color" value="#d9b25f" '
                f'id="pc" oninput="pv()"></div></div><label class="f">Пинг</label><select name="ping">{popts}</select>'
                f'<label class="f">Когда</label><select name="when_kind" onchange="document.getElementById(\'pw\')'
                f'.style.display=this.value==\'later\'?\'block\':\'none\'"><option value="now">Сейчас</option>'
                f'<option value="later">Запланировать</option></select><div id="pw" '
                f'style="display:none"><label class="f small">Дата и время (МСК)</label><input type="datetime-local" '
                f'name="at"></div><div class="btns"><button class="btn" type="submit">📨 Отправить</button></div>'
                f'</div><div><label class="f">Как будет выглядеть</label><div class="dpv" id="pvbox"><div class="dbar" '
                f'id="pvbar"></div><div class="dbody"><div class="dt" id="pvt">Заголовок</div><div class="dd" id="pvd">'
                f'Текст сообщения</div><img id="pvi" alt=""></div></div></div></div></form>'
                '<script>function md(s){var e=document.createElement("div");e.innerText=s;s=e.innerHTML;'
                's=s.replace(/\\*\\*(.+?)\\*\\*/g,"<b>$1</b>").replace(/\\*(.+?)\\*/g,"<i>$1</i>");return s}'
                'function pv(){var t=document.getElementById("pt").value,x=document.getElementById("px").value,'
                'i=document.getElementById("pi").value,c=document.getElementById("pc").value,'
                'f=document.getElementById("pf").files;'
                'document.getElementById("pvt").innerHTML=md(t)||"Заголовок";document.getElementById("pvd").innerHTML='
                'md(x)||"Текст сообщения";document.getElementById("pvbar").style.background=c;var im=document.'
                'getElementById("pvi");if(f&&f.length){if(im.dataset.u)URL.revokeObjectURL(im.dataset.u);im.dataset.u='
                'URL.createObjectURL(f[0]);im.src=im.dataset.u;im.style.display="block"}else if(/^https:\\/\\//.test(i)){im.src=i;im.style.display="block"}else{'
                'im.style.display="none"}}pv();'
                # второй клик, пока ИИ рисует обложку, отправил бы то же самое ещё раз
                '(function(){var f=document.getElementById("postf"),b=f.querySelector("button[type=submit]"),t=b.textContent;'
                'f.addEventListener("submit",function(){setTimeout(function(){b.disabled=true;b.textContent='
                '"⏳ Отправляю…"},0)});window.addEventListener("pageshow",function(){b.disabled=false;b.textContent=t})})()'
                '</script>')
        try:
            rows = self.bot.db.all("SELECT * FROM scheduled WHERE guild_id=? AND status='wait' ORDER BY run_at", g.id)
        except Exception:  # noqa: BLE001 — модуль автоматизации не загружен
            rows = []
        sch = "".join(f'<tr><td class="kind">{time.strftime("%d.%m %H:%M", time.gmtime(r["run_at"] + 10800))}</td>'
                      f'<td>{esc(sitepost.head(r, 200))}</td><td><form method="post" action="/g/{g.id}/unschedule/{r["id"]}">'
                      f'<input type="hidden" name="csrf" value="{csrf_of(sess)}"><button class="btn ghost sm" '
                      f'type="submit">Отменить</button></form></td></tr>' for r in rows) or \
            '<tr><td class="muted">Ничего не запланировано</td></tr>'
        return form + (f'<div class="card"><h2>⏰ Запланированные объявления</h2><div class="tbl"><table>{sch}</table>'
                       '</div></div>')

    async def h_send(self, request):
        """Отправка формы «Сообщения» — ровно один раз: тот же номер формы (once) с теми же полями — это повторный
        клик. Он ждёт первую отправку и получает её ответ. Ошибка номер освобождает — можно попробовать снова."""
        sess = self.need(request)
        g = self.guild_for(request, sess)
        back = f"/g/{g.id}?tab=post"
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        now = time.time()
        for k in [k for k, (t, fut) in self.sends.items() if fut.done() and now - t > 86400]:
            self.sends.pop(k)
        fields = sorted((k, v if isinstance(v, str) else getattr(v, "filename", "")) for k, v in data.items())
        key = (g.id, sess["u"], hashlib.sha256(json.dumps(fields).encode()).hexdigest())
        if key in self.sends and data.get("once"):
            raise web.HTTPFound(await asyncio.shield(self.sends[key][1]))
        done = asyncio.get_running_loop().create_future()
        self.sends[key] = (now, done)
        place = back + "&err=" + urllib.parse.quote("Не получилось отправить — попробуй ещё раз")
        try:
            place = await self.send_form(g, sess, data, back)
        except web.HTTPFound as e:
            place = e.location
            raise
        finally:
            if "&err=" in place:
                self.sends.pop(key, None)
            done.set_result(place)
        raise web.HTTPFound(place)

    async def send_form(self, g, sess, data, back):
        """Публикует или планирует сообщение из формы → адрес страницы с итогом (ошибка — HTTPFound с err)."""
        def fail(why):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote(why))
        title = str(data.get("title") or "").strip()[:sitepost.TITLE_MAX]
        text = str(data.get("text") or "").replace("\r\n", "\n").strip()[:sitepost.TEXT_MAX]
        if not title and not text:
            fail("Пустое сообщение")
        ping, color = str(data.get("ping") or ""), str(data.get("color") or "#d9b25f")
        img = str(data.get("image") or "").strip()
        cid = str(data.get("channel") or "")
        ch = g.get_channel(as_id(cid) or 0)
        later, ts = str(data.get("when_kind")) == "later", 0
        if later:  # всё, что помешает в назначенный час, — сказать сейчас
            import datetime as dt
            try:
                at = dt.datetime.strptime(str(data.get("at") or ""), "%Y-%m-%dT%H:%M")
                ts = int(at.replace(tzinfo=dt.timezone(dt.timedelta(hours=3))).timestamp())
            except ValueError:
                fail("Укажи дату и время")
            if ts < time.time() + 30 or ts > time.time() + 60 * 86400:
                fail("Время — в будущем и не дальше 60 дней")
            if not self.bot.feature(g, "auto:schedule"):
                fail("Отложенные объявления у семьи выключены — вкладка «Модули» → «Автоматизация»")
            if ch is None and not cid:
                ch = self.bot.ch(g, "news")
        if not ch:
            fail("Канал не найден")
        f = data.get("imagefile")
        raw = f.file.read(uploads.MAX_BYTES + 1) if getattr(f, "file", None) else b""
        drawn = not raw and str(data.get("cover")) in ("ai", "plain") and not img  # обложку рисует бот
        if later and (why := sitepost.cannot_write(g, ch, picture=bool(raw) or drawn)):
            fail(why)
        ext = None
        if raw:
            ext, err = uploads.check(raw)
            if err:
                fail(f"Картинка: {err}")
        elif drawn:
            from core import newsart
            png = await newsart.cover(self.bot, g, title or text[:120], text, str(data.get("cover")), kind="ОБЪЯВЛЕНИЕ")
            if png:
                raw, ext = png, ".png"
        if later:
            pic = uploads.save_post(g.id, raw)[0] if raw else None
            sitepost.plan(self.bot.db, g, sess["u"], ts, title, text, color, ping, int(cid) if cid else None, pic, img)
            self.bot.spawn(self.announce(g, sess, [f"Запланировано сообщение в #{ch.name}: «{(title or text)[:60]}»"]),
                           name="web-announce")
            return back + "&saved=" + urllib.parse.quote(f"Запланировано в #{ch.name}")
        try:
            await sitepost.publish(g, ch, title, text, color, ping, (f"image{ext}", raw) if raw else None, img)
        except discord.HTTPException as ex:
            fail(f"Discord не дал отправить ({ex.status}) — проверь права бота в канале")
        self.bot.spawn(self.announce(g, sess, [f"Сообщение в #{ch.name}: «{(title or text)[:60]}»"]),
                       name="web-announce")
        return back + "&saved=" + urllib.parse.quote(f"Отправлено в #{ch.name}")

    async def h_unschedule(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        back = f"/g/{g.id}?tab=post"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — нажми «Отменить» ещё раз"))
        r = self.bot.db.one("SELECT * FROM scheduled WHERE id=? AND guild_id=? AND status='wait'",
                            as_id(request.match_info.get("sid")) or 0, g.id)
        if not r:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Отменять нечего: объявление уже вышло или его отменили раньше"))
        self.bot.db.q("UPDATE scheduled SET status='cancel' WHERE id=?", r["id"])
        uploads.drop_post(g.id, r["image"] if "image" in r.keys() else None)
        raise web.HTTPFound(back + "&saved=" + urllib.parse.quote("Отменено"))

    # ---------- «Ещё»: работы, ник, взносы, зарплаты, рекрутёры ----------
    def t_more(self, g, sess):
        from core import config
        from core.parse import fmt_amount
        db = self.bot.db
        try:
            from cogs.jobs import jobs_of
            jobs = "\n".join(jobs_of(self.bot, g))
        except Exception:  # noqa: BLE001
            jobs = ""
        tpl = db.gget(g.id, "nick:template") or "Имя Фамилия [ID]"
        amount = int(db.gget(g.id, "dues:amount") or 0)
        period = db.gget(g.id, "dues:period") or "week"
        sal = "".join(
            f'<div class="act"><div>{esc(config.ROLE_NAMES.get(k, k))}</div><input class="num" type="text" '
            f'name="sal:{k}" value="{esc(fmt_amount(int(db.gget(g.id, f"salary:{k}") or 0)) if int(db.gget(g.id, f"salary:{k}") or 0) else "")}" '
            f'placeholder="0"></div>' for k in config.ROSTER_ORDER)
        rec = "".join(
            f'<div class="act"><div>{esc(label)}</div><input class="num" type="text" name="rec:{k}" '
            f'value="{esc(fmt_amount(int(db.gget(g.id, f"recruit:rate:{k}") or 0)) if int(db.gget(g.id, f"recruit:rate:{k}") or 0) else "")}" '
            f'placeholder="0"></div>' for k, label in (("interview", "За проведённое собеседование"),
                                                        ("accepted", "За принятого в семью")))
        inner = (
            f'<div class="card"><h2>💼 Места работы в игре</h2><p class="muted small">Для канала «кто где работает» — '
            f'по одному в строке, можно с эмодзи (до 20).</p><textarea name="jobs" style="min-height:160px">'
            f'{esc(jobs)}</textarea><p class="muted small">Показывать в таблице всех или только семью — '
            f'<a href="/g/{g.id}?tab=modules#mod-jobs">«Модули» → «Кто где работает»</a>.</p></div>'
            f'<div class="card"><h2>🏷 Шаблон ника</h2><p class="muted small">Слова <b>Имя</b>, <b>Фамилия</b>, <b>ID</b> '
            f'+ любые знаки: «Имя Фамилия [ID]», «Имя_Фамилия | ID». Проверка ника — модуль «Кадры».</p>'
            f'<input type="text" name="nick" maxlength="40" value="{esc(tpl)}"></div>'
            f'<div class="card"><h2>💰 Членский взнос</h2><div class="row2"><div><label class="f small">Сумма '
            f'(«50к», «1.5кк», 0 — нет взноса)</label><input type="text" name="dues" value="'
            f'{esc(fmt_amount(amount)) if amount else ""}" placeholder="0"></div><div style="flex:none;width:140px">'
            f'<label class="f small">За</label><select name="dues_period"><option value="week"'
            f'{" selected" if period == "week" else ""}>неделю</option><option value="month"'
            f'{" selected" if period == "month" else ""}>месяц</option></select></div></div></div>'
            f'<div class="card"><h2>💸 Зарплаты по рангам</h2><p class="muted small">Каждому — наибольшая ставка из его '
            f'ролей; выплачивает казначей (<code>/казна</code>). Пусто — без зарплаты.</p>{sal}</div>'
            f'<div class="card"><h2>📨 Ставки рекрутёрам</h2>{rec}</div>')
        return self.form(g, sess, "more", inner, "Суммы: 50к, 1.5кк, 1 200 000")

    def save_more(self, g, data):
        from core import config
        from core.parse import fmt_amount, parse_amount
        db, out = self.bot.db, []
        if "jobs" in data:
            from cogs.jobs import jobs_of, parse_jobs
            new = parse_jobs(str(data.get("jobs") or ""))
            if len(new) < 2:
                return out, "Нужно хотя бы 2 места работы"
            if new != jobs_of(self.bot, g):
                db.gset(g.id, "jobs:list", ", ".join(new))
                out.append(f"Места работы: {len(new)}")
                jb = self.bot.get_cog("Jobs")
                if jb and hasattr(jb, "post_panels"):
                    self.bot.spawn(jb.post_panels(g, True), name="web-jobs")  # кнопки поменялись — панель заново
        if "nick" in data:
            from cogs.nickcheck import BAD_TEMPLATE, compile_template
            t = " ".join(str(data.get("nick") or "").split())[:40]
            if t and t != (db.gget(g.id, "nick:template") or "Имя Фамилия [ID]"):
                if not compile_template(t):
                    return out, BAD_TEMPLATE
                db.gset(g.id, "nick:template", t)
                out.append(f"Шаблон ника: {t}")

        def amount(field):
            raw = str(data.get(field) or "").strip()
            if not raw or re.fullmatch(r"(?i)[-—–]|нет|0+([.,]0+)?\s*(₽|р|руб\w*|вирт\w*|к|кк)?\.?", raw):
                return 0  # «0 — нет взноса»: так и подсказано у поля
            n = parse_amount(raw)
            if n is None or n < 0:
                raise ValueError(raw)
            return int(n)
        try:
            if "dues" in data:
                a, per = amount("dues"), str(data.get("dues_period") or "week")
                per = per if per in ("week", "month") else "week"
                if a != int(db.gget(g.id, "dues:amount") or 0) or (a and per != (db.gget(g.id, "dues:period") or "week")):
                    db.gset(g.id, "dues:amount", a)
                    db.gset(g.id, "dues:period", per)
                    db.gset(g.id, "dues:since", int(time.time()))
                    out.append(f"Взнос: {fmt_amount(a)} в {'неделю' if per == 'week' else 'месяц'}" if a else "Взнос: нет")
            for k in config.ROSTER_ORDER:
                if f"sal:{k}" not in data:
                    continue
                a = amount(f"sal:{k}")
                if a != int(db.gget(g.id, f"salary:{k}") or 0):
                    if a:
                        db.gset(g.id, f"salary:{k}", a)
                    else:
                        db.gdel(g.id, f"salary:{k}")
                    out.append(f"Зарплата «{config.ROLE_NAMES.get(k, k)}»: {fmt_amount(a) if a else 'нет'}")
            for k in ("interview", "accepted"):
                if f"rec:{k}" not in data:
                    continue
                a = amount(f"rec:{k}")
                if a != int(db.gget(g.id, f"recruit:rate:{k}") or 0):
                    db.gset(g.id, f"recruit:rate:{k}", a)
                    out.append(f"Рекрутёрам {'за собеседование' if k == 'interview' else 'за принятого'}: {fmt_amount(a)}")
        except ValueError as e:
            return out, f"Не понял сумму «{str(e)[:20]}» — пример: 50к, 1.5кк, 200000"
        return out, None

    def t_modules(self, g, sess):
        db = self.bot.db
        cards = []
        for m, (title, acts) in MODULES.items():
            on = module_on(db, g.id, m)
            state = {a: action_on(db, g.id, m, a) for a in acts}
            rows = "".join(f'<div class="act"><div>{esc(label)}</div>{switch(f"a:{m}:{a}", state[a])}</div>'
                           for a, label in acts.items())
            old = was(f"m:{m}", int(on)) + "".join(was(f"a:{m}:{a}", int(v)) for a, v in state.items())
            nums = "".join(
                f'<div class="act"><div>{esc(NUMBERS[k][0])}<div class="muted small">{NUMBERS[k][2]}–{NUMBERS[k][3]}, '
                f'по умолчанию {NUMBERS[k][1]}</div></div><input class="num" type="number" name="n:{k}" '
                f'min="{NUMBERS[k][2]}" max="{NUMBERS[k][3]}" value="{self.bot.num(g, k)}">{was(f"n:{k}", self.bot.num(g, k))}</div>'
                for k in MOD_NUMBERS.get(m, ()) if k in NUMBERS)
            cards.append(f'<div class="card mod{"" if on else " off"}" id="mod-{m}" '
                         f'data-q="{esc((title + " " + " ".join(acts.values())).lower())}">'
                         f'<div class="mod-h"><h2>{esc(title)}</h2>{switch(f"m:{m}", on)}</div>{old}<div class="acts">'
                         f'{rows}{nums}<div class="btns"><button type="button" class="btn ghost sm" '
                         f'onclick="allm(this,1)">Все действия вкл</button><button type="button" class="btn ghost sm" '
                         f'onclick="allm(this,0)">Все выкл</button></div></div></div>')
        tools = ('<div class="card filters"><div><input type="text" placeholder="🔎 Найти функцию: музыка, выговор, '
                 'форум…" oninput="modq(this.value)"></div></div><script>function modq(q){q=q.toLowerCase();'
                 'document.querySelectorAll(".card.mod").forEach(function(c){c.style.display=c.dataset.q.indexOf(q)<0&&'
                 'c.innerText.toLowerCase().indexOf(q)<0?"none":""})}function allm(b,v){b.closest(".card").querySelectorAll('
                 '\'input[name^="a:"]\').forEach(function(x){x.checked=!!v})}</script>')
        return tools + self.form(g, sess, "modules", "".join(cards),
                                 "Верхний переключатель — модуль целиком, ниже — действия и числа")

    def t_numbers(self, g, sess):
        parts = []
        for _, (title, keys) in NUMBER_GROUPS.items():
            f = "".join(f'<label class="f">{esc(NUMBERS[k][0])}</label><input type="number" name="n:{k}" '
                        f'min="{NUMBERS[k][2]}" max="{NUMBERS[k][3]}" value="{self.bot.num(g, k)}">{was(f"n:{k}", self.bot.num(g, k))}'
                        f'<div class="muted small">{NUMBERS[k][2]}–{NUMBERS[k][3]}, по умолчанию {NUMBERS[k][1]}</div>'
                        for k in keys)
            parts.append(f'<div class="card"><h2>{esc(title)}</h2>{f}</div>')
        return self.form(g, sess, "numbers", "".join(parts), "Значения вне диапазона поправятся сами")

    def t_texts(self, g, sess):
        from cogs.control import text_default
        fc = self.bot.family_color(g) if hasattr(self.bot, "family_color") else None
        color = f"#{fc:06x}" if isinstance(fc, int) else "#7a1022"
        parts = []
        for k, (title, hint) in TEXTS.items():
            own = bool(self.bot.db.gget(g.id, f"text:{k}"))
            prev = ""
            if k in ("rules", "welcome"):
                head = "📜 Правила семьи" if k == "rules" else f"🏛 Семья {self.bot.family(g)['name']}"
                prev = (f'<label class="f small">Как будет выглядеть в Discord</label><div class="dpv"><div class="dbar" '
                        f'style="background:{color}"></div><div class="dbody"><div class="dt">{esc(head)}</div>'
                        f'<div class="dd" data-src="t:{k}"></div></div></div>')
            parts.append(f'<div class="card"><div class="mod-h"><h2>{esc(title)}</h2><span class="pill '
                         f'{"ok" if own else ""}">{"свой" if own else "стандартный"}</span></div>'
                         f'<div class="muted small">{esc(hint)}</div><textarea name="t:{k}" maxlength="4000">'
                         f'{esc(text_default(self.bot, g, k)[:4000])}</textarea>{prev}</div>')
        js = ('<script>(function(){function md(s){var e=document.createElement("div");e.innerText=s;s=e.innerHTML;'
              'return s.replace(/\\*\\*(.+?)\\*\\*/g,"<b>$1</b>").replace(/__(.+?)__/g,"<u>$1</u>")'
              '.replace(/\\*(.+?)\\*/g,"<i>$1</i>")}document.querySelectorAll(".dd[data-src]").forEach(function(d){'
              'var t=document.querySelector(\'textarea[name="\'+d.dataset.src+\'"]\');if(!t)return;'
              'function up(){d.innerHTML=md(t.value.slice(0,4000))}t.addEventListener("input",up);up()})})()</script>')
        return self.form(g, sess, "texts", "".join(parts), "Очисти поле — вернётся стандартный текст") + js + \
            self.images_block(g, sess)

    def images_block(self, g, sess):
        from core import uploads
        cards = []
        home = uploads.has_default(self.bot.db, g.id)
        for key, (title, default, _) in uploads.KINDS.items():
            own = uploads.path(self.bot.db, g.id, key)
            live = key == "apply" and livepanel.on(self.bot, g)  # своей нет — на панели живая картинка (core/panelart.apply)
            state = ("своя" if own and own != "none" else "без картинки" if own == "none" or not (home or live) else
                     "живая" if live else "стандартная")
            mode = uploads.mode(self.bot.db, g.id, key)
            prev = ("" if state in ("без картинки", "живая") else
                    f'<img class="prev" src="/g/{g.id}/img/{key}?v={int(time.time())}" alt="">')
            std = (f'<button class="btn ghost" name="do" value="default" type="submit">↩️ {"Живая" if live else "Стандартная"}</button>'
                   if home or live else "")
            mopts = "".join(f'<option value="{m}"{" selected" if m == mode else ""}>{n}</option>'
                            for m, n in (("image", "Большая картинка под текстом"), ("thumb", "Значок справа")))
            card = uploads.KINDS[key][2] == "card"
            if card:
                state = "своя" if own and own != "none" else ("стандартная" if home and own != "none" else "тёмный фон")
                prev = f'<img class="prev" src="/g/{g.id}/img/{key}?v={int(time.time())}" alt="">' if state != "тёмный фон" else ""
            size_note = (f'Рекомендуемый размер: <b>{uploads.recommended("card")}</b> — слева аватар новичка, справа '
                         f'текст (правую часть бот затемнит, чтобы читалось). Без своей картинки — тёмный фон.'
                         if card else f'Рекомендуемый размер: <b>{uploads.recommended("image")}</b> — для большой, '
                         f'<b>{uploads.recommended("thumb")}</b> — для значка')
            how = ("" if card else f'<label class="f small">Как показывать</label><select name="mode">{mopts}</select>')
            cards.append(
                f'<div class="card"><div class="mod-h"><h2>🖼 {esc(title)}</h2><span class="pill">{state}</span></div>'
                f'{prev}<form method="post" action="/g/{g.id}/img/{key}" enctype="multipart/form-data">'
                f'<input type="hidden" name="csrf" value="{csrf_of(sess)}"><label class="f small">Новая картинка '
                f'(PNG, JPG, GIF, WEBP, до 8 МБ)</label><input type="file" name="file" accept="image/*">'
                f'<div class="muted small">{size_note}</div>{how}'
                f'<div class="btns"><button class="btn" name="do" value="upload" type="submit">⬆️ Сохранить</button>'
                f'{std}<button class="btn ghost" name="do" value="none" type="submit">🚫 Без картинки</button></div>'
                f'</form></div>')
        mw, mh = uploads.SIZES["image"][3]
        tw, th = uploads.SIZES["thumb"][3]
        return ('<h2 class="section">Картинки</h2><p class="muted small">По умолчанию картинок нет (в заявке — живая: шаги, '
                'сколько вас, как быстро отвечаете) — добавь свою, если хочешь. Бот сразу перевыложит сообщение в канале с новой картинкой. Проверяю размер: большая — не '
                f'меньше {mw}×{mh}, значок — не меньше {tw}×{th}, по стороне не больше {uploads.MAX_SIDE}; если '
                'пропорции далеки от рекомендуемых — подскажу.</p>' + "".join(cards))

    async def h_img(self, request):
        from core import uploads
        sess = self.need(request)
        g = self.guild_for(request, sess)
        key = request.match_info.get("key")
        if key not in uploads.KINDS:
            raise web.HTTPNotFound()
        pic = uploads.resolve(self.bot.db, g.id, key)
        if not pic:
            raise web.HTTPNotFound()
        return web.FileResponse(pic[0], headers={"Cache-Control": "no-store"})

    async def h_img_post(self, request):
        from core import uploads
        sess = self.need(request)
        g = self.guild_for(request, sess)
        key = request.match_info.get("key")
        back = f"/g/{g.id}?tab=texts"
        if key not in uploads.KINDS:
            raise web.HTTPFound(back)
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        do = str(data.get("do") or "upload")
        mode = str(data.get("mode") or "")
        title = uploads.KINDS[key][0]
        changes, was = [], self.bot.db.gget(g.id, f"img:{key}:mode")
        if mode in ("image", "thumb") and mode != uploads.mode(self.bot.db, g.id, key):
            self.bot.db.gset(g.id, f"img:{key}:mode", mode)
            changes.append(f"{title}: {'большая' if mode == 'image' else 'значок'}")
        if do == "default":
            uploads.reset(self.bot.db, g.id, key)
            changes.append(f"{title}: {'обычная' if key == 'apply' else 'стандартная'}")
        elif do == "none":
            uploads.reset(self.bot.db, g.id, key, none=True)
            changes.append(f"{title}: без картинки")
        note = None
        if do == "upload":
            f = data.get("file")
            raw = f.file.read(uploads.MAX_BYTES + 1) if getattr(f, "file", None) else b""
            if raw:
                err = uploads.save(self.bot.db, g.id, key, raw)
                if err:  # картинка не подошла — и вид не меняем (размер проверяли уже для нового)
                    if was is None:
                        self.bot.db.gdel(g.id, f"img:{key}:mode")
                    else:
                        self.bot.db.gset(g.id, f"img:{key}:mode", was)
                    raise web.HTTPFound(back + "&err=" + urllib.parse.quote(f"{title}: {err}"))
                changes.append(f"{title}: новая")
                note = uploads.advice(raw, uploads.mode(self.bot.db, g.id, key))
        if changes:
            self.bot.spawn(self.repost_image(g, key), name="web-img")
            self.bot.spawn(self.announce(g, sess, changes), name="web-announce")
        msg = ", ".join(changes) or "Ничего не поменялось"
        if note:
            msg += f". ⚠️ Сохранил, но {note}"
        raise web.HTTPFound(back + "&saved=" + urllib.parse.quote(msg))

    async def repost_image(self, g, key):
        """Новая картинка → перевыложить сообщение, где она стоит (летопись берёт её сама при следующей главе)."""
        if key == "apply":
            apps = self.bot.get_cog("Applications")
            if apps:
                await apps.post_panels(g, True)
        elif key in ("rules", "welcome"):
            ss = self.bot.get_cog("ServerSetup")
            if ss:
                await ss.repost_text(g, key)

    def t_profile(self, g, sess):
        p = self.bot.family(g)
        f = "".join(f'<label class="f">{esc(label)}</label><input type="text" name="p:{k}" maxlength="40" '
                    f'value="{esc(p[k])}">' for k, (label, _) in FIELDS.items())
        me = getattr(g, "me", None)
        nick = getattr(me, "nick", None) or ""
        names, called = self.bot.db.gget(g.id, "bot:names") or "", addressing.own(self.bot, g)
        botc = (f'<div class="card"><h2>🎩 Бот на вашем сервере</h2><label class="f">Ник бота на сервере (пусто — '
                f'обычное имя)</label><input type="text" name="nick" maxlength="32" value="{esc(nick)}" '
                f'placeholder="{esc(self.bot_name())}"><label class="f">Как ещё его звать (через запятую)</label>'
                f'<input type="text" name="names" maxlength="120" value="{esc(names)}" placeholder="Барон, Кеша">'
                f'<div class="muted small">Понимает и в чате, и голосом в войсе, в падежах и с '
                f'одной опечаткой. Сейчас отзывается на: <b>{esc(", ".join([*(w.capitalize() for w in called[:8]), "Швейцар"]))}</b>. На ник отзывается, когда к нему '
                'обращаются: «Валерий Алексеевич, включи музыку». Фамилию семьи отдельно именем не считает: она у вас у всех.</div></div>')
        fc = self.bot.db.gget(g.id, "family:color") or ""
        cval = f"#{fc}" if len(fc) == 6 else "#7a1022"
        foot = self.bot.db.gget(g.id, "family:footer") or ""
        botc += (f'<div class="card"><h2>🎨 Оформление сообщений бота</h2><div class="row2"><div><label class="f">Подпись '
                 f'внизу сообщений (пусто — стандартная)</label><input type="text" name="footer" maxlength="80" '
                 f'value="{esc(foot)}" placeholder="Семья {esc(self.bot.family(g)["gen"])} · с любовью от Швейцара">'
                 f'</div><div class="colw"><label class="f">Цвет</label><input type="color" name="fcolor" value="{cval}">'
                 '</div></div><div class="muted small">Цвет полоски слева у сообщений бота (объявления, панели, отчёты) '
                 'на вашем сервере.</div></div>')
        pub = self.bot.db.gget(g.id, "site:public") == "1"
        botc += (f'<div class="card"><div class="mod-h"><h2>🌍 Публичная страница семьи</h2>{switch("public", pub)}</div>'
                 '<p class="muted small">Страница для набора: название, «О семье», картинка, общие цифры (без ников и '
                 'личной статистики) и кнопка «Вступить» — бот сам сделает приглашение. Попадёт в список «Семьи с '
                 'нашим ботом» на главной.' + (f' Ссылка: <a href="/f/{g.id}" target="_blank">{esc(self.base_url())}'
                                               f'/f/{g.id}</a>' if pub else "") + '</p></div>')
        return (self.form(g, sess, "profile", f'<div class="card"><h2>Профиль семьи</h2>{f}</div>{botc}',
                          "Подставляется во все тексты бота") +
                '<div class="card" style="margin-top:16px"><h2>📤 Настройки семьи файлом</h2><p class="muted">Модули, '
                'числа, тексты, ставки — без ключей и паролей. Загрузить на другом сервере: <code>/семья импорт</code>.'
                f'</p><a class="btn ghost" href="/g/{g.id}/export">Скачать файл</a></div>')

    async def h_export(self, request):
        from core import portable
        sess = self.need(request)
        g = self.guild_for(request, sess)
        payload = portable.export(self.bot.db, g.id, self.bot.family(g)["name"], people=False)
        return web.Response(body=portable.dumps(payload), content_type="application/json", headers={
            "Content-Disposition": "attachment; filename=family-settings.json"})

    def cf_block(self, g):
        """Ключ для картинок (Cloudflare Workers AI, бесплатно) — вкладка «ИИ»."""
        from core import imagine
        own = imagine.creds(self.bot.db, g.id)
        return (f'<div class="card"><div class="mod-h"><h2>🎨 Картинки: рисовать и править фото</h2><span class="pill '
                f'{"ok" if own else ""}">{"Cloudflare подключён" if own else "без ключа"}</span></div>'
                f'<p class="muted small">«Швейцар, нарисуй…» работает и без ключа, но медленнее: одна картинка в 45 секунд на '
                f'всех и маленький логотип в углу. <b>Править готовые фото</b> (ответить на фото: «Швейцар, сделай кроссовки '
                f'розовыми») можно только с бесплатным ключом Cloudflare. С ним и рисунки быстрее, без логотипа. Карта не '
                f'нужна; кончится дневной лимит — бот перейдёт на запасной сервис.</p><ol class="small"><li>Открой '
                f'<a href="https://dash.cloudflare.com/?to=/:account/ai/workers-ai" target="_blank" rel="noopener">'
                f'Cloudflare → Workers AI</a> и нажми «Use REST API».</li><li>Создай токен: «Create a Workers AI API '
                f'Token» → «Create API Token» → скопируй.</li><li>Там же скопируй Account ID и вставь оба сюда.</li></ol>'
                f'<label class="f">Account ID</label><input type="text" name="cf:account" autocomplete="off" '
                f'placeholder="32 знака · пусто — не менять · «-» — удалить"><label class="f">Токен</label><input '
                f'type="password" name="cf:token" autocomplete="off" placeholder="вставь токен"></div>')

    async def save_cf(self, g, data):
        """Ключ картинок → (строка для журнала или None, ошибка или None). Проверяем одной картинкой."""
        from core import imagine
        acc, tok = ("".join(str(data.get(f"cf:{k}") or "").split())[:300] for k in ("account", "token"))
        if acc == "-" or tok == "-":
            self.bot.db.gdel(g.id, imagine.KEY)
            return "Картинки: ключ Cloudflare удалён", None
        if not acc and not tok:
            return None, None
        err = imagine.check_creds(acc, tok)
        if err:
            return None, f"Картинки: {err}"
        try:
            await imagine.cloudflare(acc, tok, "a calm sea at sunset", steps=1)
        except imagine.ImageError as e:
            if acc not in imagine._cool:  # лимит на сегодня — ключ рабочий
                return None, f"Картинки: {e}"
        except Exception as e:  # noqa: BLE001 — сеть
            return None, f"Картинки: Cloudflare не ответил ({type(e).__name__}), попробуй ещё раз"
        try:
            self.bot.db.gset(g.id, imagine.KEY, imagine.pack(acc, tok))
        except RuntimeError:
            return None, "Картинки: на хосте нет ключа шифрования — сохранить нельзя"
        return "Картинки: ключ Cloudflare проверен и сохранён", None

    def t_ai(self, g, sess):
        from cogs.control import mask
        from core.ai import KEYED, NAMES
        ai = self.bot.ai_for(g)
        prim = self.bot.db.gget(g.id, "ai:primary") or ""
        links = {"groq": "https://console.groq.com/keys", "gemini": "https://aistudio.google.com/app/apikey",
                 "claude": "https://console.anthropic.com/settings/keys"}
        free = {"groq": "бесплатно", "gemini": "бесплатно", "claude": "платно"}
        rows = []
        for prov in KEYED:
            key = secret.read(self.bot.db, f"ai:{prov}", g.id)
            none = "не читается — вставь заново" if secret.lost(self.bot.db, f"ai:{prov}", g.id) else "нет ключа"
            rows.append(f'<div class="item"><div class="mod-h"><b>{esc(NAMES.get(prov, prov))}</b><span class="pill '
                        f'{"ok" if key else ""}">{esc(mask(key)) if key else none}</span></div>'
                        f'<div class="muted small">{free.get(prov, "")} · взять ключ: <a href="{links.get(prov, "#")}" '
                        f'target="_blank" rel="noopener">{esc(links.get(prov, ""))}</a></div>'
                        f'<input type="password" name="k:{prov}" autocomplete="off" placeholder="Новый ключ — вставь '
                        f'сюда · пусто — не менять · «-» — удалить"></div>')
        popts = '<option value="">По умолчанию (бесплатный)</option>' + "".join(
            f'<option value="{p}"{" selected" if prim == p else ""}>{esc(NAMES.get(p, p))}</option>' for p in KEYED)
        inner = (f'<div class="card"><h2>Сейчас работает: {esc(ai.name if ai.on else "ИИ выключен")}</h2>'
                 f'<label class="f">Основной ИИ</label><select name="primary">{popts}</select>'
                 f'<p class="muted small">Лимит Claude в день — вкладка «Числа». Кончится лимит или деньги — бот сам '
                 f'перейдёт на бесплатный.</p><p class="small">💵 {esc(aicost.line(self.bot.db, g.id))}</p></div><div class="card"><h2>🔑 Ключи семьи</h2><p class="muted small">'
                 'Ключ проверяется перед сохранением. Хранится только у бота, на сайте показывается замаскированным.'
                 f'</p>{"".join(rows)}</div>' + self.cf_block(g))
        return self.form(g, sess, "ai", inner, "Ключи проверяются — это займёт пару секунд")

    # ---------- сохранение ----------
    async def h_save(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        what = request.match_info.get("what")
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(f"/g/{g.id}?tab={webform.SAVE_TABS.get(what, what)}&err=" + urllib.parse.quote(
                "Форма устарела — нажми «Сохранить» ещё раз"))
        fn = {"modules": self.save_modules, "numbers": self.save_numbers, "texts": self.save_texts,
              "profile": self.save_profile, "roles": self.save_roles, "channels": self.save_channels,
              "ai": self.save_ai, "more": self.save_more, "rolemap": self.save_rolemap,
              "chanmap": self.save_chanmap, "persona": self.save_persona}.get(what)
        if not fn:
            raise web.HTTPFound(f"/g/{g.id}")
        data, refused = self.role_guard(g, sess["u"], what, data)
        if inspect.iscoroutinefunction(fn):  # ключи, роли и каналы ждут чужих ответов: сделанное до ошибки остаётся
            changes, err = await fn(g, data)
        else:
            changes, err = self.all_or_nothing(fn, g, data)
        tab = {"rolemap": "roles", "chanmap": "channels"}.get(what, what)
        if changes:
            log.warning("Сайт «%s»: %s → %s", g.name, sess["u"], "; ".join(changes)[:300])
            self.bot.spawn(self.announce(g, sess, changes), name="web-announce")
            if what in ("numbers", "texts"):
                from cogs.control import refresh_after_settings
                self.bot.spawn(refresh_after_settings(self.bot, g), name="web-refresh")
            elif what == "profile":
                from cogs.control import refresh_brand
                self.bot.spawn(refresh_brand(self.bot, g), name="web-refresh")
            elif what in ("roles", "rolemap"):  # другая роль стала рангом или подпиской — состав и кнопки уже не те
                livepanel.touch(self.bot, g, "roster", "selfroles")
        if err:
            done = "&saved=" + urllib.parse.quote(f"Сохранено: {'; '.join(changes)[:300]}") if changes else ""
            raise web.HTTPFound(f"/g/{g.id}?tab={tab}{done}&err=" + urllib.parse.quote(
                ("Остальное не сохранено. " if changes else "Ничего не сохранено. ") + err))
        msg = f"Сохранено: {len(changes)} изм." if changes else "Ничего не поменялось"
        tail = ("" if refused and not changes else "&saved=" + urllib.parse.quote(msg)) + (
            "&err=" + urllib.parse.quote("Не изменено: " + "; ".join(refused)) if refused else "")
        nxt = str(data.get("next") or "")
        if nxt.startswith(f"/g/{g.id}?tab=setup&step="):
            raise web.HTTPFound(safe_path(nxt) + tail)
        raise web.HTTPFound(f"/g/{g.id}?tab={tab}{tail}")

    def all_or_nothing(self, fn, g, data):
        """Ошибка в одном поле — не записано ни одно: иначе часть настроек поменялась бы молча. → (изменения, ошибка)."""
        class Undo(Exception):
            pass
        err = None
        try:
            with self.bot.db.tx():
                changes, err = fn(g, data)
                if err:
                    raise Undo
        except Undo:
            return [], err
        return changes, None

    def save_modules(self, g, data):
        from cogs.control import module_changed
        db, out = self.bot.db, []
        if any(str(k).startswith("n:") for k in data):
            nums, err = self.save_numbers(g, data)
            if err:
                return [], err
            out += nums
            if nums:
                module_changed(self.bot, g, "hr")  # числа экзамена и вопросов о себе видны на панели «Подать заявку»
        for m, (title, acts) in MODULES.items():
            before = len(out)
            want = flipped(data, f"m:{m}")
            if want is not None and want != module_on(db, g.id, m):
                set_module(db, g.id, m, want)
                out.append(f"{title}: {'вкл' if want else 'выкл'}")
            for a, label in acts.items():
                w = flipped(data, f"a:{m}:{a}")
                if w is not None and w != action_on(db, g.id, m, a):
                    set_action(db, g.id, m, a, w)
                    out.append(f"{title} → {label.split(' (')[0][:60]}: {'вкл' if w else 'выкл'}")
            if len(out) > before:
                module_changed(self.bot, g, m)
        return out, None

    def save_numbers(self, g, data):
        out = []
        for k, (label, _, lo, hi) in NUMBERS.items():
            raw = str(data.get(f"n:{k}", "")).strip()
            if not raw or raw == data.get(f"was:n:{k}"):  # не трогали: пока форма была открыта, число мог поменять другой
                continue
            try:
                v = max(lo, min(hi, int(raw)))
            except ValueError:
                return out, f"«{label}» — не число"
            if v != self.bot.num(g, k):
                self.bot.db.gset(g.id, f"set:{k}", v)
                if k == "probation_days":
                    self.bot.db.gset(g.id, "probation:days", v)
                out.append(f"{label}: {v}")
        return out, None

    def save_texts(self, g, data):
        from cogs.control import text_default
        out = []
        for k, (title, _) in TEXTS.items():
            if f"t:{k}" not in data:
                continue
            val = str(data.get(f"t:{k}") or "").replace("\r\n", "\n").strip()[:4000]
            if val == text_default(self.bot, g, k).strip():
                continue  # не трогали
            if k == "situational" and val and len([ln for ln in val.splitlines() if ln.strip()]) < 2:
                return out, "В вопросах анкеты нужно хотя бы 2 вопроса — по одному в строке"
            if val:
                self.bot.db.gset(g.id, f"text:{k}", val)
            else:
                self.bot.db.gdel(g.id, f"text:{k}")
            out.append(f"{title}: {'свой' if val else 'стандартный'}")
        return out, None

    async def save_roles(self, g, data):
        db, out, errs = self.bot.db, [], []
        getall = getattr(data, "getall", None)
        for k, name, cur, own in self.role_rows(g):
            if f"r:{k}" in data:
                raw = str(data.get(f"r:{k}") or "").strip()
                if not raw:
                    if own:
                        layout.unbind_role(db, g, k)
                        out.append(f"{name}: привязка снята")
                        cur = None
                else:
                    role = g.get_role(as_id(raw) or 0)
                    if not role or role.managed or role.is_default():
                        return out, f"{name}: такую роль привязать нельзя"
                    if not (cur and cur.id == role.id):  # созданную ботом роль не превращаем в «вашу»
                        layout.bind_role(db, g, k, role.id)
                        out.append(f"{name} → {role.name}")
                        cur = role
                    else:
                        layout.bind_role(db, g, k, role.id, own=False)
            # ещё роли с тем же значением
            if getall is not None:
                vals = getall(f"rx:{k}", [])
            else:
                v = data.get(f"rx:{k}")
                vals = v if isinstance(v, list) else ([v] if v else [])
            want = []
            for raw in vals:
                r = g.get_role(as_id(raw) or 0)
                if r and not r.managed and not r.is_default() and not (cur and r.id == cur.id) and r.id not in want:
                    want.append(r.id)
            if f"r:{k}" in data and sorted(want) != sorted(self.extra_ids(g, k)):
                if want:
                    db.gset(g.id, f"rolex:{k}", ",".join(map(str, want)))
                    db.gdel(g.id, f"roleoff:{k}")
                else:
                    db.gdel(g.id, f"rolex:{k}")
                out.append(f"{name}: ещё ролей — {len(want)}")
            # название и цвет — прямо на сервере
            if cur and self.can_edit_role(g, cur):
                new = " ".join(str(data.get(f"rn:{k}") or "").split())[:100]
                col = str(data.get(f"rc:{k}") or "")
                kw = {}
                if new and new != cur.name:
                    kw["name"] = new
                if re.fullmatch(r"#[0-9a-fA-F]{6}", col):
                    cv = int(col[1:], 16)
                    if cv != getattr(cur.colour, "value", 0) and not (cv == 0x99aab5 and not cur.colour.value):
                        kw["colour"] = discord.Colour(cv)
                if kw:
                    try:
                        await cur.edit(reason="Сайт-панель", **kw)
                        out.append(f"{name}: " + ", ".join(("название «" + kw["name"] + "»") if x == "name" else "цвет"
                                                           for x in kw))
                    except discord.HTTPException as e:
                        errs.append(f"{name}: Discord не дал изменить ({e.status})")
        return out + [f"⚠️ {x}" for x in errs], None

    async def save_channels(self, g, data):
        from core import config
        db, out, errs, till = self.bot.db, [], [], time.monotonic() + 20
        for cat in config.STRUCTURE:
            for spec in cat.get("channels", []):
                ctype, key, name = spec[0], spec[1], spec[2]
                if f"c:{key}" not in data:
                    continue
                cid = db.gget(g.id, f"ch:{key}")
                cur = g.get_channel(int(cid)) if cid and str(cid).isdecimal() else None
                raw = str(data.get(f"c:{key}") or "").strip()
                if not raw:
                    if cur:
                        db.gdel(g.id, f"ch:{key}")
                        db.gdel(g.id, f"chmap:{key}")
                        out.append(f"{name}: отвязан")
                    continue
                c = g.get_channel(as_id(raw) or 0)
                if not c:
                    return out, f"{name}: канал не найден"
                is_voice = getattr(c, "type", None) in (discord.ChannelType.voice, discord.ChannelType.stage_voice)
                if (ctype == "voice") != is_voice:
                    return out, f"{name}: нужен {'голосовой' if ctype == 'voice' else 'текстовый'} канал"
                if not (cur and cur.id == c.id):
                    db.gset(g.id, f"ch:{key}", c.id)
                    db.gset(g.id, f"chmap:{key}", 1)
                    out.append(f"{name} → {c.name}")
                    continue  # переименование — уже для нового канала, в следующий раз
                new = str(data.get(f"cn:{key}") or "").strip()[:100]
                if new and new != c.name:
                    why = await self.rename_channel(c, new, till)
                    if why:
                        errs.append(f"{name}: {why}")
                    else:
                        out.append(f"{name}: переименован в «{new}»")
        return out + [f"⚠️ {x}" for x in errs], None

    async def save_ai(self, g, data):
        from core.ai import AI, KEYED, NAMES
        db, out = self.bot.db, []
        prim = str(data.get("primary") or "")
        if prim in KEYED and prim != (db.gget(g.id, "ai:primary") or ""):
            db.gset(g.id, "ai:primary", prim)
            out.append(f"Основной ИИ: {NAMES.get(prim, prim)}")
        elif prim == "" and db.gget(g.id, "ai:primary"):
            db.gdel(g.id, "ai:primary")
            out.append("Основной ИИ: по умолчанию")
        for prov in KEYED:
            val = "".join(str(data.get(f"k:{prov}") or "").split())[:300]
            if not val:
                continue
            if val == "-":
                db.gdel(g.id, f"ai:{prov}")
                out.append(f"{NAMES.get(prov, prov)}: ключ удалён")
                continue
            try:
                err = await AI(db, keys={prov: val}, scope=g.id).probe(prov)
            except Exception as e:  # noqa: BLE001
                err = str(e)[:100]
            if err:
                return out, f"{NAMES.get(prov, prov)}: ключ не подошёл — {str(err)[:150]}"
            secret.write(db, f"ai:{prov}", val, g.id)
            out.append(f"{NAMES.get(prov, prov)}: ключ проверен и сохранён")
        line, err = await self.save_cf(g, data)
        if err:
            return out, err
        if line:
            out.append(line)
        if out:
            log.warning("ИИ «%s»: изменено с сайта", g.name)
        return out, None

    async def save_profile(self, g, data):
        p, vals = self.bot.family(g), {}
        for k, (label, _) in FIELDS.items():
            v = " ".join(str(data.get(f"p:{k}", "")).split())[:40]
            if not v:
                return [], f"«{label}» — обязательное поле"
            vals[k] = v
        out = []
        for k, v in vals.items():
            if v != p[k]:
                self.bot.db.gset(g.id, f"family:{k}", v)
                out.append(f"{FIELDS[k][0]}: {v}")
        if "fcolor" in data:
            col = str(data.get("fcolor") or "").lstrip("#").lower()
            if re.fullmatch(r"[0-9a-f]{6}", col) and col != (self.bot.db.gget(g.id, "family:color") or "7a1022"):
                self.bot.db.gset(g.id, "family:color", col)
                out.append(f"Цвет сообщений: #{col}")
        if "footer" in data:
            ft = " ".join(str(data.get("footer") or "").split())[:80]
            if ft != (self.bot.db.gget(g.id, "family:footer") or ""):
                if ft:
                    self.bot.db.gset(g.id, "family:footer", ft)
                else:
                    self.bot.db.gdel(g.id, "family:footer")
                out.append(f"Подпись сообщений: {ft or 'стандартная'}")
        if "nick" in data:  # форма профиля целиком: галочка «публичная страница»
            want = data.get("public") == "1"
            if want != (self.bot.db.gget(g.id, "site:public") == "1"):
                self.bot.db.gset(g.id, "site:public", "1" if want else "0")
                self.invite_reset(g)
                out.append("Публичная страница: " + ("включена" if want else "выключена"))
        if "names" in data:
            new = ", ".join(addressing.full_names(data.get("names")))
            if new != (self.bot.db.gget(g.id, "bot:names") or ""):
                if new:
                    self.bot.db.gset(g.id, "bot:names", new)
                else:
                    self.bot.db.gdel(g.id, "bot:names")
                out.append(f"Как ещё звать бота: {new or '—'}")
        me = getattr(g, "me", None)
        if "nick" in data and me is not None:
            nick = " ".join(str(data.get("nick") or "").split())[:32]
            if nick != (getattr(me, "nick", None) or ""):
                try:
                    await me.edit(nick=nick or None)
                    out.append(f"Ник бота: {nick or 'обычный'}")
                except discord.HTTPException as e:
                    out.append(f"⚠️ Ник бота не сменился ({e.status}) — нужно право «Изменять никнейм»")
        return out, None

    async def announce(self, g, sess, changes):
        try:
            self.bot.db.c.executescript(AUDIT_SCHEMA)
            for c in changes[:30]:
                self.bot.db.q("INSERT INTO web_audit(guild_id, user_id, user_name, text, ts) VALUES(?,?,?,?,?)",
                              g.id, sess["u"], sess.get("n") or "", str(c)[:300], int(time.time()))
        except Exception:  # noqa: BLE001
            log.exception("Сайт: журнал изменений")
        ch = self.bot.ch(g, "botcmd")
        if not ch:
            return
        text = "\n".join(f"• {c}" for c in changes[:15]) + (f"\n… и ещё {len(changes) - 15}" if len(changes) > 15 else "")
        try:
            await ch.send(f"🌐 <@{sess['u']}> поменял настройки на сайте:\n{text}"[:1900],
                          allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    # ---------- раздел «Бот» (владелец) ----------
    # ---------- «Обновить бота» (только владелец бота) ----------
    def update_card(self, sess):
        js = ('<script>(function(){var b=document.getElementById("upd"),t=document.getElementById("updt"),id=0;'
              'function get(){return fetch("/admin/update",{credentials:"same-origin",cache:"no-store"}).then(function(r){'
              'if(!r.ok)throw 0;return r.json()})}'
              'get().then(function(j){id=j.start;t.textContent="Установлена версия "+j.local+". "+(j.remote?"Есть новая: "+'
              'j.remote+(j.title?" — "+j.title:""):"Новых версий не вижу.");if(j.rec)b.dataset.rec=1}).catch(function(){});'
              'b.onclick=function(){if(b.dataset.rec&&!confirm("Бот сейчас записывает собрание. Всё равно перезапустить?"))'
              'return;b.disabled=true;t.textContent="Проверяю GitHub…";var f=new FormData();f.append("csrf",b.dataset.csrf);'
              'fetch("/admin/update",{method:"POST",body:f,credentials:"same-origin"}).then(function(r){return r.json()})'
              '.then(function(j){t.textContent=j.text;if(!j.ok){b.disabled=false;return}var n=0,w=setInterval(function(){n++;'
              't.textContent="Обновляюсь… "+n*3+" с. Страница откроется сама.";get().then(function(x){if(x.start!==id){'
              'clearInterval(w);location.reload()}}).catch(function(){});if(n>=80){clearInterval(w);b.disabled=false;'
              't.textContent="Бот не вернулся за 4 минуты. Проверь его на хостинге."}},3000)})'
              '.catch(function(){b.disabled=false;t.textContent="Сайт не ответил, попробуй ещё раз."})}})()</script>')
        return (f'<div class="card" style="margin-top:18px"><h2>⬇️ Обновление бота</h2><p class="muted" id="updt" '
                f'role="status">Проверяю версию…</p><button class="btn" type="button" id="upd" '
                f'data-csrf="{csrf_of(sess)}">Обновить бота</button></div>{js}')

    async def h_update(self, request):
        """GET — версия здесь и на GitHub; POST — обновиться и перезапуститься."""
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        from cogs.maintenance import REMOTE_CHANGELOG, START_TS, load_changelog
        local = load_changelog()
        if request.method == "GET":
            remote, jv = [], self.bot.get_cog("Jarvis")
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
                    async with s.get(REMOTE_CHANGELOG) as r:
                        remote = load_changelog(await r.text()) if r.status == 200 else []
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
            new = remote[0] if remote and remote[0]["v"] not in {e["v"] for e in local} else None
            return web.json_response({
                "start": int(START_TS), "local": local[0]["v"] if local else "?", "remote": new["v"] if new else "",
                "title": str(new.get("title") or "") if new else "",
                "rec": any(li.minutes is not None for li in jv.listeners.values()) if jv else False})
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            return web.json_response({"ok": False, "text": "Страница устарела — обнови её и нажми ещё раз."})
        cog = self.bot.get_cog("Maintenance")
        if cog is None:
            return web.json_response({"ok": False, "text": "Модуль обновления не загружен."})
        if self.updating and not self.updating.done():
            return web.json_response({"ok": True, "text": "Уже обновляюсь…"})
        ok, text = await cog.fetch_update()
        if ok:
            log.warning("Обновление запущено с сайта (%s)", sess["u"])
            # не bot.spawn: его задачи закрываются вместе с ботом, а эта должна пережить bot.close()
            self.updating = asyncio.create_task(cog.restart_updated())
        return web.json_response({"ok": ok, "text": text.replace("```", "").replace("`", "").strip()})

    async def h_admin(self, request):
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        from cogs.maintenance import START_TS, load_changelog
        cl = load_changelog()
        up = int(time.time() - START_TS)
        try:
            from cogs.maintenance import mem_usage
            used, lim = mem_usage()
            mem = f"{used // 2**20} МБ" + (f" из {lim // 2**20}" if lim else "")
        except Exception:  # noqa: BLE001
            mem = "?"
        stats = [("Версия", cl[0]["v"] if cl else "?"), ("Аптайм", f"{up // 86400} д {up % 86400 // 3600} ч"),
                 ("Серверов", len(self.bot.guilds)), ("Пинг", f"{round(self.bot.latency * 1000)} мс"),
                 ("Память", mem), ("Людей всего", sum(int(g.member_count or 0) for g in self.bot.guilds))]
        st = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat{" s" if len(str(v)) > 9 else ""}">'
                     f'{esc(v)}</div></div>' for k, v in stats)
        cards = []
        for g in sorted(self.bot.guilds, key=lambda x: -(x.member_count or 0)):
            fam = self.bot.is_family(g)
            kind = ("🏠 главный" if self.bot.is_home(g) and self.bot.home_id else "👪 семья") if fam else "🚪 без семьи"
            ai = self.bot.ai_for(g) if fam else None
            line = ""
            if fam:
                try:
                    n = self.recall(("family", g.id), 60, lambda g=g: self.family_numbers(g))
                    line = (f'<div class="fmini"><span>👥 <b>{n["members"]}</b> в семье</span><span>🔥 <b>{n["active"]}</b> '
                            f'активных</span><span>🎙 <b>{n["voice"] // 3600}</b> ч за неделю</span><span>🟢 <b>'
                            f'{n["online"]}</b> в войсе</span></div>')
                except Exception:  # noqa: BLE001
                    line = ""
            pub = self.bot.db.gget(g.id, "site:public") == "1"
            off = (f'<form method="post" action="/admin/fam/{g.id}" style="display:inline" onsubmit="return confirm('
                   f'\'Отключить семью? Данные сохранятся, обратно — только по заявке.\')"><input type="hidden" '
                   f'name="csrf" value="{csrf_of(sess)}"><button class="btn ghost sm" name="a" value="off">'
                   f'🚫 Отключить</button></form>' if fam and not self.bot.is_home(g) else "")
            links = ((f'<a class="btn ghost sm" href="/g/{g.id}">🎛 Панель</a>' if self.can_manage(g, sess["u"]) else "")
                     + (f'<a class="btn ghost sm" href="/f/{g.id}" target="_blank">🌍 Страница</a>' if pub else "")
                     + off)
            cards.append(f'<div class="card srvc"><div class="mod-h"><div class="srv">{guild_icon(g)}<div><b>{esc(g.name)}'
                         f'</b><div class="muted small">{kind} · {g.member_count or 0} участников · ИИ: '
                         f'{esc(ai.name if ai and ai.on else "—")}</div></div></div></div>{line}'
                         f'<div class="btns">{links}</div></div>')
        errs = self.bot.db.all("SELECT title, count, last_ts FROM bot_errors ORDER BY last_ts DESC LIMIT 15") \
            if self.bot.db.one("SELECT name FROM sqlite_master WHERE name='bot_errors'") else []
        er = "".join(f"<tr><td>{esc(r['title'])[:160]}</td><td>{r['count']}</td><td>"
                     f"{time.strftime('%d.%m %H:%M', time.gmtime((r['last_ts'] or 0) + 3 * 3600))}</td></tr>"
                     for r in errs) or "<tr><td colspan=3 class='muted'>Ошибок нет 🎉</td></tr>"
        body = (f'<h1>🛠 Бот</h1><p class="muted">Видно только владельцу бота.</p>{self.update_card(sess)}'
                f'<div class="stats">{st}</div>'
                f'<div class="btns"><a class="btn" href="/admin/billing">💎 Подписки и промокоды</a>'
                f'<a class="btn" href="/admin/console">🎮 Пульт бота: личка, каналы, войс{f" · новых: {self.dm_unread()}" if self.dm_unread() else ""}'
                f'</a><a class="btn" href="/admin/design">🎨 Запросы на дизайн</a></div>'
                f'<h2 class="section">Серверы</h2><div class="grid">{"".join(cards)}</div>'
                f'<div class="card" style="margin-top:16px"><h2>Последние ошибки</h2><table><tr>'
                f'<th>Ошибка</th><th>Раз</th><th>Когда (МСК)</th></tr>{er}</table></div>'
                + self.mcp_block(sess) + self.api_block(sess) + self.pending_block(sess) + self.famauto_block(sess) + self.erase_block(sess)
                + self.tickets_block(sess, as_id(request.query.get("tp")) or 1)
                + '<a class="btn ghost" href="/">↩️ Назад</a>')
        return self.html(page("Бот", body, sess, self.bot_name(), self.invite()))

    # ---------- /помощник кабинет ----------
    @app_commands.command(name="кабинет", description="Твой личный кабинет на сайте: статистика, с кем сидел, выговоры")
    @app_commands.guild_only()
    async def cabinet_cmd(self, inter: discord.Interaction):
        g = inter.guild
        if not g or not self.bot.is_family(g):
            return await inter.response.send_message("Кабинет есть только на сервере семьи.", ephemeral=True)
        if not self.started:
            return await inter.response.send_message("🌐 Сайт сейчас не запущен — попробуй позже.", ephemeral=True)
        lead = self.can_manage(g, inter.user.id)
        v = discord.ui.View()
        v.add_item(discord.ui.Button(label="Мой кабинет", emoji="👤",
                                     url=magic_link(self.base_url(), inter.user, f"/me/{g.id}")))
        if lead:
            v.add_item(discord.ui.Button(label="Панель семьи", emoji="🎛",
                                         url=magic_link(self.base_url(), inter.user, f"/g/{g.id}")))
        await inter.response.send_message(
            "🎩 Личная ссылка — работает 10 минут и один раз, никому не пересылай. Дальше сайт помнит тебя неделю.\n"
            f"Сайт: {self.base_url()}", view=v, ephemeral=True)

    async def url_changed(self, was, by):
        """Сменился адрес сайта — каждому владельцу бота в ЛС: по этому адресу бот раздаёт ссылки входа."""
        now = self.base_url()
        if now == was:
            return
        log.warning("Сайт: адрес изменён %s → %s (%s)", was, now, by)
        self.bot.db.set("web:url_told", now)
        for uid in self.owner_ids():
            u = self.bot.get_user(uid)
            if u:
                await safe_dm(u, f"🌐 Адрес сайта бота изменён: {was} → **{now}**\nКто: {by} (`/бот сайт`). Если это "
                                 "не ты — верни прежний: `/бот сайт адрес:сброс`.")

    @commands.Cog.listener()
    async def on_ready(self):
        """Один раз на адрес: сайт раздаёт ссылки входа не на стандартный адрес — владелец бота должен это знать (раньше
        адрес мог сменить не только он)."""
        url = str(self.bot.db.get("web:url") or "").rstrip("/")
        if not url or host_of(url) == host_of(DEFAULT_URL) or self.bot.db.get("web:url_told") == url:
            return
        told = False
        for uid in self.owner_ids():
            u = self.bot.get_user(uid)
            told |= bool(u) and await safe_dm(u, f"🌐 Сайт бота работает на своём адресе: **{url}** — на него ведут личные "
                                              "ссылки входа. Адрес твой — ничего делать не нужно. Не твой — верни "
                                              "стандартный: `/бот сайт адрес:сброс`.")
        if told:
            self.bot.db.set("web:url_told", url)

    # ---------- /бот сайт ----------
    @app_commands.command(name="сайт", description="Сайт-панель бота: адрес, вход через Discord, настройка (владелец)")
    @app_commands.describe(адрес="Свой адрес сайта (https://…); «сброс» — стандартный")
    @app_commands.default_permissions(administrator=True)
    async def site_cmd(self, inter: discord.Interaction, адрес: str = None):
        if not (inter.guild and self.bot.is_home(inter.guild) and (
                inter.user.id in self.owner_ids() or self.bot.has(inter.user, ["leader", "deputy"]))):
            return await inter.response.send_message("⛔ Только руководство главного сервера бота.", ephemeral=True)
        note = ""
        if адрес and inter.user.id not in self.owner_ids():
            note = "⛔ Адрес сайта меняет только владелец бота — на нём держатся личные ссылки входа.\n"
        elif адрес:
            a, was = адрес.strip().rstrip("/"), self.base_url()
            if a.lower() in ("сброс", "reset"):
                self.bot.db.q("DELETE FROM settings WHERE key='web:url'")
                note = "↩️ Адрес — стандартный.\n"
                await self.url_changed(was, inter.user)
            elif a.lower().startswith("https://") and host_of(a) and not re.search(r"\s", a) and len(a) < 200:
                self.bot.db.set("web:url", a)
                note = "✅ Адрес сохранён.\n"
                await self.url_changed(was, inter.user)
            else:
                return await inter.response.send_message("❌ Адрес должен начинаться с https://", ephemeral=True)
        has = bool(self.client_secret())
        state = (f"🟢 работает (порт {self.started})" if self.started else
                 f"🔴 не поднялся: {self.fail}" if self.fail else
                 "⚫ на хосте нет порта (SERVER_PORT)")
        lines = [note + f"**🌐 Сайт-панель** — {state}", f"Адрес: {self.base_url()}",
                 f"Вход через Discord: {'🟢 настроен' if has else '🔴 нужен Client Secret'}", "",
                 "**Чтобы заработал вход (один раз):**",
                 "1. discord.com/developers/applications → этот бот → **OAuth2**.",
                 f"2. В **Redirects** нажми «Add Redirect» и вставь:\n`{self.redirect_uri()}`\n→ Save Changes.",
                 "3. Там же **Client Secret** → «Reset Secret» → скопируй → кнопка ниже (или во вкладку «Окружение» "
                 "хоста как `DISCORD_CLIENT_SECRET`).",
                 "Команды в Discord остаются все — сайт дополнительный."]
        await inter.response.send_message("\n".join(lines), view=SecretView(self), ephemeral=True)


async def setup(bot):
    await bot.add_cog(Web(bot))
    bot.add_dynamic_items(DraftButton, JobButton)
