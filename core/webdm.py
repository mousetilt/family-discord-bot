# -*- coding: utf-8 -*-
"""Сайт: «✉️ Личка бота» — переписка бота с людьми в ЛС и ответ от его лица. Только владелец бота (`owner_ids`).

Текст переписки НЕ храним: читаем историю Discord в момент просмотра; в базе (`dm_peers`) — только с кем и когда была
переписка. Что не показываем даже владельцу: ответы на анонимные обращения (иначе видно, кто аноним), ключи и токены,
ссылки входа на сайт и файлы от бота (там копии баз чужих семей).
Честность: человек один раз получает предупреждение, что переписку может читать разработчик (`NOTICE`), это же — в
«Конфиденциальности». Написал владелец — ИИ в этой личке молчит HUMAN_SEC, чтобы не влезать в разговор (`dm_human`)."""
import datetime as dt
import hmac
import logging
import re
import time
import urllib.parse

import discord
from aiohttp import web
from discord.ext import commands

log = logging.getLogger("family-bot.webdm")

SCHEMA = """CREATE TABLE IF NOT EXISTS dm_peers(
    user_id INTEGER PRIMARY KEY, last_ts INTEGER DEFAULT 0, last_in INTEGER DEFAULT 0, seen_ts INTEGER DEFAULT 0,
    noticed INTEGER DEFAULT 0);"""
SHOW = 60             # сообщений в окне переписки
PEERS = 150
HUMAN_SEC = 30 * 60
MSK = dt.timezone(dt.timedelta(hours=3))
NOTICE = ("-# 🔒 Эту переписку с ботом может читать и отвечать в ней разработчик бота. Не пиши сюда пароли и личные "
          "данные. Анонимно написать руководству можно кнопкой в канале обращений.")
ANON = re.compile(r"^✉️ Ответ руководства на твоё обращение №")  # cogs/appeals.ReplyModal
LOGIN = re.compile(r"\S*/magic\?t=\S+")


def ensure(db):
    db.c.executescript(SCHEMA)


def secretly(message):
    """Ответ на анонимное обращение — не показываем и не учитываем."""
    return any(ANON.match(str(getattr(e, "title", None) or "")) for e in getattr(message, "embeds", None) or [])


def hide(text):
    """Ключи, токены и ссылки входа → пометка."""
    from cogs.errorwatch import SECRETS
    s = LOGIN.sub("[ссылка входа скрыта]", str(text or ""))
    for rx, sub in SECRETS:
        if sub != "<id>":
            s = rx.sub("[скрыто]" if "\\1" not in sub else sub, s)
    return s


class DmPages:
    # ---------- учёт: с кем и когда ----------
    @commands.Cog.listener("on_message")
    async def dm_seen(self, message):
        if message.guild is not None or not isinstance(message.channel, discord.DMChannel):
            return
        mine = message.author.id == self.bot.user.id
        user = getattr(message.channel, "recipient", None) if mine else message.author
        if user is None or (message.author.bot and not mine) or secretly(message):
            return
        ts = int(message.created_at.timestamp())
        db = self.bot.db
        db.q("INSERT INTO dm_peers(user_id, last_ts, last_in) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
             "last_ts=MAX(last_ts, excluded.last_ts), last_in=MAX(last_in, excluded.last_in)", user.id, ts,
             0 if mine else ts)
        if not mine and user.id not in self.owner_ids() and db.q(
                "UPDATE dm_peers SET noticed=1 WHERE user_id=? AND noticed=0", user.id).rowcount:
            try:
                await message.channel.send(NOTICE)
            except discord.HTTPException:
                pass

    def dm_paused(self, uid):
        """Разговор ведёт владелец бота — ИИ не отвечает."""
        return time.time() - self.dm_human.get(uid, 0) < HUMAN_SEC

    def dm_unread(self):
        return self.bot.db.one("SELECT COUNT(*) n FROM dm_peers WHERE last_in>seen_ts")["n"]

    def dm_seed(self):
        """Старые переписки (до появления раздела): кому бот писал от имени людей и кого спрашивал."""
        db = self.bot.db
        for sql in ("SELECT recipient_id u, MAX(ts) t FROM dm_relay GROUP BY recipient_id",
                    "SELECT user_id u, MAX(ts) t FROM dm_ask_answers GROUP BY user_id"):
            try:
                for r in db.all(sql):
                    db.q("INSERT OR IGNORE INTO dm_peers(user_id, last_ts) VALUES(?,?)", r["u"], r["t"] or 0)
            except Exception:  # noqa: BLE001 — модуль выключен, таблицы нет
                continue

    # ---------- кто это ----------
    def dm_member(self, uid):
        for g in self.bot.guilds:
            m = g.get_member(uid)
            if m and not getattr(m, "bot", False) is True:
                return m
        return None

    def dm_name(self, uid):
        m = self.dm_member(uid) or self.bot.get_user(uid)
        return str(getattr(m, "display_name", None) or f"…{str(uid)[-4:]}")

    def dm_where(self, uid):
        return ", ".join(str(g.name) for g in self.bot.guilds if g.get_member(uid))[:120] or "нет общих серверов"

    def dm_owner(self, request):
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        return sess

    def dm_uid(self, request):
        """Собеседник из адреса: только тот, кто есть на серверах бота или уже переписывался."""
        raw = request.match_info.get("uid", "")
        uid = int(raw) if raw.isdigit() and len(raw) < 21 else 0
        if not uid or not (self.dm_member(uid) or self.bot.db.one("SELECT 1 FROM dm_peers WHERE user_id=?", uid)):
            raise web.HTTPFound("/admin/dm")
        return uid

    # ---------- список ----------
    async def h_dm(self, request):
        from cogs.web import esc, page
        sess = self.dm_owner(request)
        self.dm_seed()
        q = " ".join(str(request.query.get("q") or "").split())[:40]
        rows = []
        if q:
            low, seen = q.lower().replace("ё", "е"), set()
            for g in self.bot.guilds:
                for m in g.members:
                    if m.bot or m.id in seen or len(rows) >= 40:
                        continue
                    if low in f"{m.display_name} {m.name}".lower().replace("ё", "е") or q == str(m.id):
                        seen.add(m.id)
                        rows.append((m.id, 0, False))
            empty = "Никого не нашёл на серверах бота."
        else:
            rows = [(r["user_id"], r["last_ts"], r["last_in"] > r["seen_ts"]) for r in self.bot.db.all(
                "SELECT * FROM dm_peers ORDER BY last_ts DESC LIMIT ?", PEERS)]
            empty = "Переписок пока нет. Найди человека выше, чтобы написать первым."
        items = "".join(
            f'<a class="item" style="display:block;color:inherit;text-decoration:none" href="/admin/dm/{uid}"><div '
            f'class="mod-h"><b>{esc(self.dm_name(uid))}</b>' + ('<span class="pill warn">новое</span>' if new else "")
            + f'</div><div class="muted small">{esc(self.dm_where(uid))}'
            + (f' · {dt.datetime.fromtimestamp(ts, MSK):%d.%m.%Y %H:%M}' if ts else "") + '</div></a>'
            for uid, ts, new in rows)
        body = (f'<h1>✉️ Личка бота</h1><p class="muted">Видно только владельцу бота. Текст не хранится: открываешь '
                f'переписку — бот читает её из Discord.</p><form class="card" method="get" action="/admin/dm"><label '
                f'class="f">Найти человека</label><input type="text" name="q" maxlength="40" value="{esc(q)}" '
                f'placeholder="Ник или ID"><div class="btns"><button class="btn" type="submit">🔎 Найти</button>'
                + ('<a class="btn ghost" href="/admin/dm">Все переписки</a>' if q else "")
                + f'</div></form><div class="card">{items or f"""<p class="muted">{empty}</p>"""}</div>'
                '<a class="btn ghost" href="/admin">↩️ К разделу «Бот»</a>')
        return self.html(page("Личка бота", body, sess, self.bot_name(), self.invite()))

    # ---------- переписка ----------
    async def dm_channel(self, uid):
        user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
        return user.dm_channel or await user.create_dm()

    async def dm_history(self, uid):
        """→ (html сообщений, ошибка или None)."""
        try:
            ch = await self.dm_channel(uid)
            msgs = [m async for m in ch.history(limit=SHOW)]
        except (discord.HTTPException, AttributeError) as e:
            log.info("Личка не открылась: %s", str(e)[:120])
            return "", "Discord не отдал переписку: человек удалил аккаунт или ЛС с ним недоступны."
        return "".join(self.dm_html(m) for m in reversed(msgs) if not secretly(m)), None

    def dm_text(self, text):
        from cogs.web import esc
        s = re.sub(r"<@!?(\d{15,21})>", lambda m: "@" + self.dm_name(int(m[1])), hide(text))
        s = re.sub(r"<t:(\d{1,12})(?::\w)?>", lambda m: f"{dt.datetime.fromtimestamp(int(m[1]), MSK):%d.%m.%Y %H:%M}", s)
        return esc(re.sub(r"<a?:(\w+):\d+>", r":\1:", s))

    def dm_html(self, m):
        from cogs.web import esc
        mine = m.author.id == self.bot.user.id
        parts = [f'<div style="white-space:pre-wrap;overflow-wrap:anywhere">{self.dm_text(m.content)}</div>'] if m.content else []
        for e in m.embeds:
            inner = "".join(f"<div><b>{self.dm_text(t)}</b></div>" for t in (e.title,) if t)
            inner += f"<div>{self.dm_text(e.description)}</div>" if e.description else ""
            inner += "".join(f"<div><b>{self.dm_text(f.name)}</b>: {self.dm_text(f.value)}</div>" for f in e.fields)
            if inner:
                parts.append('<div style="white-space:pre-wrap;overflow-wrap:anywhere;border-left:3px solid var(--gold);'
                             f'padding-left:10px;margin-top:4px">{inner}</div>')
        for a in m.attachments:
            kind, url = str(a.content_type or ""), str(a.url or "")
            host = urllib.parse.urlsplit(url).hostname
            if not mine and kind.startswith("image/") and host in ("cdn.discordapp.com", "media.discordapp.net"):
                parts.append(f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer"><img src="{esc(url)}" alt="" '
                             f'referrerpolicy="no-referrer" loading="lazy" style="max-width:100%;max-height:320px;'
                             f'border-radius:10px;margin-top:6px"></a>')
            else:
                parts.append(f'<div class="muted small">📎 {esc(a.filename)}</div>')
        names = [str(getattr(c, "label", "") or "") for row in m.components for c in getattr(row, "children", [])]
        if any(names):
            parts.append('<div class="muted small">Кнопки: ' + esc(" · ".join(n for n in names if n)) + '</div>')
        when = f"{m.created_at.astimezone(MSK):%d.%m %H:%M}"
        return (f'<div style="display:flex;justify-content:{"flex-end" if mine else "flex-start"};margin:8px 0"><div '
                f'style="max-width:min(80%,640px);padding:10px 14px;border-radius:14px;background:'
                f'{"var(--panel2)" if mine else "var(--line)"}"><div class="muted small">'
                f'{"🎩 Бот" if mine else esc(m.author.display_name)} · {when}</div>'
                f'{"".join(parts) or "<span class=muted>[без текста]</span>"}</div></div>')

    def dm_stamp(self, uid):
        r = self.bot.db.one("SELECT last_ts FROM dm_peers WHERE user_id=?", uid)
        return r["last_ts"] if r else 0

    def dm_mark(self, uid):
        self.bot.db.q("UPDATE dm_peers SET seen_ts=MAX(last_in, seen_ts) WHERE user_id=?", uid)

    async def h_dm_user(self, request):
        from cogs.web import csrf_of, esc, page
        sess = self.dm_owner(request)
        uid = self.dm_uid(request)
        stamp = self.dm_stamp(uid)
        chat, err = await self.dm_history(uid)
        self.dm_mark(uid)
        q = request.query
        flash = (f'<div class="flash">{esc(q["saved"][:200])}</div>' if q.get("saved") else "") + \
            (f'<div class="flash bad">{esc(q["err"][:200])}</div>' if q.get("err") else "")
        js = ('<script>(function(){var b=document.getElementById("chat"),v=' + str(int(stamp)) + ';b.scrollTop=b.scrollHeight;'
              'setInterval(function(){if(document.hidden)return;fetch("/admin/dm/' + str(uid) + '/new.json?v="+v,{credentials:'
              '"same-origin"}).then(function(r){return r.json()}).then(function(d){if(d.html===undefined)return;var end='
              'b.scrollHeight-b.scrollTop-b.clientHeight<80;v=d.v;b.innerHTML=d.html;if(end)b.scrollTop=b.scrollHeight})'
              '.catch(function(){})},4000)})()</script>')
        paused = ('ИИ в этой личке сейчас молчит, отвечаешь ты. Включится через 30 минут после твоего последнего сообщения.'
                  if self.dm_paused(uid) else
                  'Напишешь — ИИ в этой личке замолчит на 30 минут, чтобы не влезать в разговор.')
        body = (f'<div class="mod-h"><h1>✉️ {esc(self.dm_name(uid))}</h1><a class="btn ghost" href="/admin/dm">↩️ Все '
                f'переписки</a></div><p class="muted small">{esc(self.dm_where(uid))} · последние {SHOW} сообщений, '
                f'обновляется само. Ответы на анонимные обращения, ключи и ссылки входа не показываются.</p>{flash}'
                f'<div class="card" id="chat" style="max-height:62vh;overflow-y:auto">'
                f'{esc(err) if err else chat or "<p class=muted>Здесь пока пусто.</p>"}</div>'
                f'<form class="card" method="post" action="/admin/dm/{uid}/send"><input type="hidden" name="csrf" '
                f'value="{csrf_of(sess)}"><label class="f">Написать от лица бота</label><textarea name="text" required '
                f'maxlength="1900" style="min-height:90px" placeholder="Сообщение…"></textarea><p class="muted small">{paused}'
                f'</p><div class="btns"><button class="btn" type="submit">📨 Отправить</button></div></form>{js}')
        return self.html(page("Личка бота", body, sess, self.bot_name(), self.invite()))

    async def h_dm_new(self, request):
        """Новое в открытой переписке: Discord спрашиваем, только если в ней что-то появилось."""
        self.dm_owner(request)
        uid = self.dm_uid(request)
        stamp = self.dm_stamp(uid)
        if str(stamp) == str(request.query.get("v")):
            return web.json_response({"v": stamp})
        chat, err = await self.dm_history(uid)
        self.dm_mark(uid)
        return web.json_response({"v": stamp} if err else {"v": stamp, "html": chat})

    async def h_dm_send(self, request):
        from cogs.web import csrf_of
        sess = self.dm_owner(request)
        uid = self.dm_uid(request)
        data = await request.post()

        def back(key, text):
            return web.HTTPFound(f"/admin/dm/{uid}?{key}=" + urllib.parse.quote(text))
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise back("err", "Форма устарела — обнови страницу")
        text = str(data.get("text") or "").replace("\r\n", "\n").strip()
        if not text:
            raise back("err", "Пустое сообщение не отправляю")
        if len(text) > 1900:
            raise back("err", "Слишком длинно: до 1900 знаков")
        try:
            msg = await (await self.dm_channel(uid)).send(text)
        except discord.Forbidden:
            raise back("err", "Не дошло: у человека закрыта личка или он заблокировал бота") from None
        except (discord.HTTPException, AttributeError):
            raise back("err", "Discord не принял сообщение, попробуй ещё раз") from None
        self.dm_human[uid] = time.time()
        ts = int(msg.created_at.timestamp())
        self.bot.db.q("INSERT INTO dm_peers(user_id, last_ts) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET "
                      "last_ts=MAX(last_ts, excluded.last_ts)", uid, ts)
        log.info("Личка: владелец бота написал человеку %s с сайта", uid)  # без текста
        raise back("saved", "Отправлено")
