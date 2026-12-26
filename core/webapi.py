# -*- coding: utf-8 -*-
"""API объявлений для владельца бота: Claude (или любой скрипт владельца) готовит черновик → владелец утверждает →
бот публикует. Ключ — на сайте `/admin` → «🤖 Ключ для Claude» (скачивается файлом ОДИН раз, в базе только его
SHA-256 — `web:api_hash`, чей — `web:api_user`). Ключ действует от имени владельца бота и только там, где он сам
руководит (`can_manage`). Помощник на ПК — tools/announce.py (ключ берёт из .local/bot_api.txt или «Загрузок»).

  GET  /api/v1/me                      — кто я, семьи и их текстовые каналы (куда можно писать)
  POST /api/v1/drafts                  — черновик {guild_id, title, text, channel_id?, ping?, image?, image_url?, kind?}
                                         image: ai · plain · url · none (обложку рисует core/newsart)
                                         ping: "" · news · here · everyone · ранги через запятую: newbie, member, senior
  GET  /api/v1/drafts/<id>             — черновик; /image — картинка (PNG)
  POST /api/v1/drafts/<id>/edit        — {title?, text?, ping?, channel_id?}
  POST /api/v1/drafts/<id>/image       — перерисовать {image, image_url?}
  POST /api/v1/drafts/<id>/publish     — опубликовать; /cancel — отменить
  POST /api/v1/drafts/<id>/fix         — {title?, text?}: исправить уже опубликованное в том же сообщении
  GET  /api/v1/design[?all=1]          — запросы семей на дизайн; /<id> — переписка; /<id>/file/<имя> — картинка
  POST /api/v1/design/<id>/reply       — ответ {text, theme?, panels?, images?: [base64 | {data, as: image|emblem}]}
Черновик также приходит владельцу в ЛС с кнопками «Опубликовать»/«Отменить» (`apid:pub|del:<id>`)."""
import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import time

import discord
from aiohttp import web

from core import config, uploads
from core.family import quote
from core.parse import as_id
from core.webform import form as read_form

log = logging.getLogger("family-bot.webapi")
HASH, USER = "web:api_hash", "web:api_user"
SCHEMA = """
CREATE TABLE IF NOT EXISTS api_drafts(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, channel_id INTEGER,
    title TEXT, text TEXT, ping TEXT DEFAULT '', image_mode TEXT DEFAULT 'none', image_url TEXT, image_file TEXT,
    kind TEXT DEFAULT 'ОБЪЯВЛЕНИЕ', status TEXT DEFAULT 'draft', created INTEGER, message_url TEXT, dm_id INTEGER);
"""
IMAGE_MODES = ("ai", "plain", "url", "file", "none")  # file — своя картинка в image_data (base64)
PINGS = ("", "news", "here", "everyone")
RANKS = {"newbie": "Новички", "member": "Члены семьи", "senior": "Старший состав"}  # эти можно и списком: «member,newbie»
FAIL_PAUSE = 1.5
BODY_SEC = 60         # столько ждём тело запроса: картинка с медленного интернета успеет, придержанный нарочно — нет


def ensure(db):
    db.c.executescript(SCHEMA)


def new_token():
    return "shv_" + secrets.token_urlsafe(32)


def token_hash(token):
    return hashlib.sha256(str(token).encode("utf-8", "replace")).hexdigest()


DRAFT_IS = {"posted": "Черновик уже опубликован", "sending": "Черновик уже публикуется", "cancel": "Черновик уже отменён"}


def jerr(msg, status=400):
    return web.json_response({"ok": False, "error": msg}, status=status, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def jok(**data):
    return web.json_response({"ok": True, **data}, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def clean_ping(raw):
    """«Member, newbie» → «newbie,member»; слово из PINGS — как есть; непонятное или смесь с here/everyone — None."""
    words = {w for x in (raw if isinstance(raw, list) else str(raw or "").split(",")) if (w := str(x).strip().lower())}
    if not words or len(words) == 1 and words <= set(PINGS):
        return next(iter(words), "")
    return ",".join(k for k in RANKS if k in words) if words <= set(RANKS) else None


class DraftButton(discord.ui.DynamicItem[discord.ui.Button], template=r"apid:(?P<a>pub|del):(?P<d>\d+)"):
    def __init__(self, a, did):
        super().__init__(discord.ui.Button(label="Опубликовать" if a == "pub" else "Отменить",
                                           emoji="📢" if a == "pub" else "✖️",
                                           style=discord.ButtonStyle.success if a == "pub" else discord.ButtonStyle.secondary,
                                           custom_id=f"apid:{a}:{did}"))
        self.a, self.did = a, did

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["d"]))

    async def callback(self, inter: discord.Interaction):
        w = inter.client.get_cog("Web")
        if not w:
            return await inter.response.send_message("Сайт-модуль не загружен.", ephemeral=True)
        await w.api_button(inter, self.a, self.did)


class ApiPages:
    """Подмешивается в cogs.web.Web."""

    # ---------- ключ ----------
    def api_block(self, sess):
        from cogs.web import csrf_of
        on = bool(self.bot.db.get(HASH))
        state = ("✅ Ключ есть. Потерял или утёк — создай новый: старый сразу перестанет работать." if on else
                 "Ключа нет. Создай — скачается файл, положи его в «Загрузки» (так и будет) — Claude найдёт сам.")
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        off = (f'<form method="post" action="/admin/apikey" style="display:inline">{csrf}<button class="btn ghost sm" '
               f'name="a" value="off">🚫 Отключить ключ</button></form>' if on else "")
        return (f'<div class="card" style="margin-top:16px"><h2>🤖 Ключ для Claude — объявления через чат</h2>'
                f'<p class="muted small">Пишешь Claude «опубликуй объявление…» → он готовит черновик с обложкой → ты '
                f'говоришь «да» (или жмёшь кнопку в ЛС от бота) → бот публикует. Ключ работает только на серверах, '
                f'где ты руководишь, для объявлений и журнала Telegram. {state}</p><div class="btns">'
                f'<form method="post" action="/admin/apikey" style="display:inline">{csrf}<button class="btn sm" '
                f'name="a" value="new">🔑 {"Создать новый" if on else "Создать"} ключ (скачать файл)</button></form>'
                f'{off}</div></div>')

    async def h_apikey(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/admin")
        db = self.bot.db
        if data.get("a") == "off":
            db.q("DELETE FROM settings WHERE key IN (?,?)", HASH, USER)
            raise web.HTTPFound("/admin")
        token = new_token()
        db.set(HASH, token_hash(token))
        db.set(USER, sess["u"])
        body = (f"{token}\n# Ключ API бота «{self.bot_name()}» для объявлений. Сайт: {self.base_url()}\n"
                f"# Никому не показывай. Отключить или заменить — сайт → «Бот» → «Ключ для Claude».\n")
        return web.Response(body=body.encode(), content_type="text/plain", charset="utf-8",
                            headers={"Content-Disposition": 'attachment; filename="shveicar_api_key.txt"',
                                     "Cache-Control": "no-store"})

    async def api_user(self, request):
        """Владелец по ключу или None (неверный ключ — пауза, чтобы не перебирали)."""
        auth = request.headers.get("Authorization", "")
        return await self.key_owner(auth[7:].strip() if auth.startswith("Bearer ") else "", HASH, USER)

    async def key_owner(self, tok, hash_key, user_key):
        """Чей это ключ: владелец бота или None. В базе — только SHA-256 ключа (hash_key) и кто его создал (user_key)."""
        want = self.bot.db.get(hash_key)
        if tok and want and hmac.compare_digest(token_hash(tok), want):
            try:
                uid = int(self.bot.db.get(user_key) or 0)
            except ValueError:
                uid = 0
            if uid and uid in self.owner_ids():
                return uid
        await asyncio.sleep(FAIL_PAUSE)
        return None

    # ---------- данные ----------
    def api_guilds(self, uid):
        return [g for g in self.bot.home_guilds if self.can_manage(g, uid)]

    def api_draft(self, uid, did):
        r = self.bot.db.one("SELECT * FROM api_drafts WHERE id=? AND user_id=?", did, uid)
        return dict(r) if r else None

    def api_ranks(self, g, ping):
        """Роли рангов из ping → ({ранг: [роли сервера]}, чего не хватает словами или None). Роли — по привязке семьи."""
        out = {}
        for k in (x for x in (ping or "").split(",") if x in RANKS):
            found = [self.bot.role(g, k), *(g.get_role(i) for i in sorted(self.bot.role_ids(g, [k])))]
            out[k] = [r for i, r in enumerate(found) if r and not r.is_default() and r not in found[:i]]
        lost = [f"«{RANKS[k]}» ({k})" for k, roles in out.items() if not roles]
        return out, (f"На сервере нет роли для: {', '.join(lost)} — звать некого. Привяжи роль на сайте → «Роли» или убери её из ping"
                     if lost else None)

    def api_who(self, g, ping):
        """Кого позовёт объявление — словами: для превью и ответа API."""
        if ping in ("here", "everyone"):
            return "@everyone — всех на сервере" if ping == "everyone" else "@here — всех, кто сейчас в сети"
        if ping == "news":
            role = self.bot.role(g, "n_news") if g else None
            return f"роль @{role.name}" if role else "никого: роли новостей на сервере нет"
        ranks = self.api_ranks(g, ping)[0] if g else {}
        return "; ".join(f"{RANKS[k]} — " + (", ".join(f"роль @{r.name} ({len(r.members)} чел.)" for r in roles) or "роли на сервере нет")
                         for k, roles in ranks.items()) or "никого"

    def api_out(self, d):
        g = self.bot.get_guild(d["guild_id"])
        ch = g.get_channel(d["channel_id"]) if g and d["channel_id"] else None
        return {"id": d["id"], "guild": g.name if g else None, "guild_id": d["guild_id"],
                "channel": f"#{ch.name}" if ch else None, "channel_id": d["channel_id"], "title": d["title"],
                "text": d["text"], "ping": d["ping"], "who": self.api_who(g, d["ping"]), "image": d["image_mode"], "has_image": bool(d["image_file"]),
                "status": d["status"], "url": d.get("message_url"),
                **({"image_check": d["_info"]} if d.get("_info") else {})}

    async def api_make_image(self, g, d, mode, url=None, data=None):
        """Обложка/картинка черновика → имя файла или None. Прежнюю не трогаем: новая рисуется до минуты, а опубликовать
        могут и сейчас."""
        from core import newsart
        png = None
        if mode == "file":
            try:
                raw = base64.b64decode(str(data or "").encode(), validate=True)
            except ValueError:
                return None
            return uploads.save_post(g.id, raw)[0] if raw and not uploads.check(raw)[1] else None
        if mode == "url" and url:
            raw = await newsart.fetch_image(url)
            if raw and not uploads.check(raw)[1]:
                return uploads.save_post(g.id, raw)[0]
            mode = "ai"
        if mode in ("ai", "plain"):
            info = d.setdefault("_info", {})
            png = await newsart.cover(self.bot, g, d["title"] or d["text"][:120], d["text"] or "", mode,
                                      kind=(d.get("kind") or "ОБЪЯВЛЕНИЕ")[:20].upper(), style=d.get("style"),
                                      art=d.get("art"), info=info)
        return uploads.save_post(g.id, png)[0] if png else None

    def api_embed(self, g, d, author=None, preview=False):
        # текст написал сам владелец — чужое название семьи в нём подменять нельзя
        e = self.bot.embed(f"📢 {quote(d['title'])}"[:256] if d["title"] else None, quote(d["text"])[:4096], config.GOLD, g)
        if author:
            e.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        if preview:
            ch = g.get_channel(d["channel_id"]) if d["channel_id"] else None
            e.set_footer(text=f"Черновик №{d['id']} · {g.name} · {('#' + ch.name) if ch else 'канал?'}"
                              f"{' · позовёт: ' + self.api_who(g, d['ping']) if d['ping'] else ''}"[:2048])
        return e

    def api_file(self, g, d):
        pic = uploads.take_post(g.id, d["image_file"], keep=True) if d["image_file"] else None
        return discord.File(io.BytesIO(pic[1]), filename="cover" + pic[0][5:]) if pic else None

    async def api_dm(self, uid, d):
        """Превью черновика владельцу в ЛС с кнопками (старое превью — удаляем)."""
        user = self.bot.get_user(uid)
        g = self.bot.get_guild(d["guild_id"])
        if not user or not g:
            return
        try:
            dm = user.dm_channel or await user.create_dm()
            if d.get("dm_id"):
                try:
                    old = dm.get_partial_message(d["dm_id"])
                    await old.delete()
                except discord.HTTPException:
                    pass
            e = self.api_embed(g, d, preview=True)
            f = self.api_file(g, d)
            if f:
                e.set_image(url=f"attachment://{f.filename}")
            v = discord.ui.View(timeout=None)
            v.add_item(DraftButton("pub", d["id"]))
            v.add_item(DraftButton("del", d["id"]))
            m = await dm.send("📝 Черновик объявления от Claude — проверь и опубликуй (или скажи в чате):", embed=e,
                              view=v, **({"file": f} if f else {}))
            self.bot.db.q("UPDATE api_drafts SET dm_id=? WHERE id=?", m.id, d["id"])
        except discord.HTTPException as ex:
            log.info("API: превью в ЛС не ушло — %s", ex)

    def api_cancel(self, d):
        """Отменить черновик, если его ещё не публикуют. → вышло ли."""
        if not self.bot.db.q("UPDATE api_drafts SET status='cancel' WHERE id=? AND status='draft'", d["id"]).rowcount:
            return False
        uploads.drop_post(d["guild_id"], d["image_file"])
        return True

    async def api_publish(self, uid, d):
        """→ (ссылка, None) или (None, ошибка)."""
        g = self.bot.get_guild(d["guild_id"])
        if not g or not self.can_manage(g, uid):
            return None, "Нет доступа к этому серверу"
        if d["status"] != "draft":
            return None, DRAFT_IS.get(d["status"], DRAFT_IS["cancel"])
        ch = g.get_channel(d["channel_id"]) if d["channel_id"] else None
        me = g.get_member(uid)
        if not ch or not me or not ch.permissions_for(me).send_messages:
            return None, "Канал не найден или тебе туда нельзя писать"
        content, allowed = None, discord.AllowedMentions.none()
        if d["ping"] in ("here", "everyone"):
            content, allowed = f"@{d['ping']}", discord.AllowedMentions(everyone=True)
        elif d["ping"] == "news":
            role = self.bot.role(g, "n_news")
            if role:
                content, allowed = role.mention, discord.AllowedMentions(roles=True)
        elif d["ping"]:
            ranks, lost = self.api_ranks(g, d["ping"])
            if lost or not ranks:
                return None, lost or "Непонятно, кого звать, — задай ping заново"
            roles = list({r.id: r for rs in ranks.values() for r in rs}.values())
            mute = [r.name for r in roles if not r.mentionable]
            if mute and not ch.permissions_for(g.me).mention_everyone:
                return None, (f"Роль @{', @'.join(mute)} не придёт уведомлением: дай боту в #{ch.name} право «Упоминать @everyone, @here и "
                              "все роли» или разреши всем упоминать эту роль")
            content = " ".join(r.mention for r in roles)
            allowed = discord.AllowedMentions(everyone=False, users=False, roles=roles)
        e = self.api_embed(g, d, author=me)
        f = self.api_file(g, d)
        if f:
            e.set_image(url=f"attachment://{f.filename}")
        # занимаем черновик до отправки: второе нажатие (или publish через API в ту же секунду) объявление не повторит
        if not self.bot.db.q("UPDATE api_drafts SET status='sending' WHERE id=? AND status='draft'", d["id"]).rowcount:
            return None, DRAFT_IS.get((self.api_draft(uid, d["id"]) or {}).get("status"), DRAFT_IS["cancel"])
        m = None
        try:
            m = await ch.send(content=content, embed=e, allowed_mentions=allowed, **({"file": f} if f else {}))
        except discord.HTTPException as ex:
            return None, f"Discord не дал отправить ({ex.status}) — проверь права бота в канале"
        finally:
            if m is None:
                self.bot.db.q("UPDATE api_drafts SET status='draft' WHERE id=?", d["id"])
        self.bot.db.q("UPDATE api_drafts SET status='posted', message_url=? WHERE id=?", m.jump_url, d["id"])
        uploads.drop_post(g.id, d["image_file"])
        try:
            await self.announce(g, {"u": uid, "n": me.display_name}, [f"Объявление через Claude в #{ch.name}: "
                                                                       f"«{(d['title'] or d['text'])[:60]}»"])
        except Exception:  # noqa: BLE001
            pass
        return m.jump_url, None

    async def api_fix(self, g, uid, d, body):
        """Исправить уже вышедшее объявление (опечатка, номер, дата): текст меняется в том же сообщении — без нового пинга, картинка и
        реакции остаются."""
        if d["status"] != "posted" or not d.get("message_url"):
            return jerr("Это объявление не публиковали — черновик правится через edit", 409)
        me, ch = g.get_member(uid), g.get_channel(d["channel_id"]) if d["channel_id"] else None
        if not me or not ch or not ch.permissions_for(me).send_messages:
            return jerr("Канал не найден или тебе туда нельзя писать", 403)
        err = self.api_apply(g, uid, d, {k: body[k] for k in ("title", "text") if k in body})
        if err:
            return jerr(err)
        try:
            msg = await ch.fetch_message(int(str(d["message_url"]).rsplit("/", 1)[1]))
        except (discord.HTTPException, ValueError):
            return jerr("Сообщения нет: его удалили или бот его не видит", 404)
        e, kw = self.api_embed(g, d, author=me), {}
        pic = msg.embeds[0].image.url if msg.embeds and msg.embeds[0].image else None
        if pic:  # файл после публикации не храним — берём картинку из самого сообщения и прикладываем заново
            from core import newsart
            raw = await newsart.fetch_image(pic)
            if raw:
                f = discord.File(io.BytesIO(raw), filename="cover.png" if raw[:4] == b"\x89PNG" else "cover.jpg")
                kw["attachments"] = [f]
                pic = f"attachment://{f.filename}"
            e.set_image(url=pic)
        try:
            await msg.edit(embed=e, **kw)
        except discord.HTTPException as ex:
            return jerr(f"Discord не дал исправить ({ex.status})")
        self.bot.db.q("UPDATE api_drafts SET title=?, text=? WHERE id=?", d["title"], d["text"], d["id"])
        self.bot.spawn(self.announce(g, {"u": uid, "n": me.display_name}, [f"Исправлено объявление в #{ch.name}: «{(d['title'] or d['text'])[:60]}»"]),
                       name="web-announce")
        return jok(url=d["message_url"])

    async def api_button(self, inter, a, did):
        d = self.api_draft(inter.user.id, did)
        if not d or inter.user.id not in self.owner_ids():
            return await inter.response.send_message("Это не твой черновик.", ephemeral=True)
        if a == "del":
            if not self.api_cancel(d) and d["status"] in ("sending", "posted"):
                return await inter.response.send_message(DRAFT_IS[d["status"]] + ".", ephemeral=True)
            return await inter.response.edit_message(content=f"✖️ Черновик №{did} отменён.", view=None)
        await inter.response.defer()
        url, err = await self.api_publish(inter.user.id, d)
        if url:
            return await inter.edit_original_response(content=f"📢 Опубликовано: {url}", view=None)
        cur = self.api_draft(inter.user.id, did) or {}
        if cur.get("status") in ("sending", "posted"):  # опубликовало другое нажатие — его итог и останется в сообщении
            return await inter.followup.send(f"{DRAFT_IS[cur['status']]}.", ephemeral=True)
        still = cur.get("status") == "draft"
        # не вышло, но черновик цел — кнопки остаются: поправил права и нажал ещё раз
        await inter.edit_original_response(content=f"❌ {err}" + (". Черновик цел — нажми ещё раз." if still else ""),
                                           **({} if still else {"view": None}))

    # ---------- HTTP ----------
    async def h_api(self, request):
        try:
            return await self.h_api_inner(request)
        except web.HTTPException:
            raise
        except Exception:  # noqa: BLE001 — API отвечает JSON, а не HTML-страницей ошибки
            log.exception("API: ошибка %s", request.path)
            return jerr("Ошибка на стороне бота — записана в журнал", 500)

    async def h_api_inner(self, request):
        uid = await self.api_user(request)
        if not uid:
            return jerr("Неверный ключ. Создай новый: сайт → «Бот» → «Ключ для Claude».", 401)
        what, did = request.match_info.get("what", ""), request.match_info.get("did")
        act = request.match_info.get("act", "")
        try:
            async with asyncio.timeout(BODY_SEC):
                body = await request.json() if request.method == "POST" and request.can_read_body else {}
        except asyncio.TimeoutError:
            return jerr("Запрос не дослан вовремя", 408)
        except (ValueError, UnicodeDecodeError):
            return jerr("Тело запроса — не JSON")
        if await self.api_user(request) != uid:  # ключ сменили, пока чужой запрос придерживал конец тела
            return jerr("Неверный ключ. Создай новый: сайт → «Бот» → «Ключ для Claude».", 401)
        if not isinstance(body, dict):
            return jerr("Тело запроса — объект JSON")
        if what == "me":
            fams = []
            for g in self.api_guilds(uid):
                me = g.get_member(uid)
                news = self.bot.ch(g, "news")
                fams.append({"id": g.id, "name": g.name, "family": (self.bot.family(g) or {}).get("name"),
                             "news_channel_id": news.id if news else None,
                             "channels": [{"id": c.id, "name": c.name} for c in g.text_channels
                                          if me and c.permissions_for(me).send_messages][:80]})
            from cogs.maintenance import mem_usage
            from core import localears, newsart
            used, limit = mem_usage()
            health = {"mem_mb": round((used or 0) / 1e6), "limit_mb": round(limit / 1e6) if limit else None, "ears": localears.ears.state()}
            return jok(health=health, user=uid, families=fams, image_modes=list(IMAGE_MODES), pings=[*PINGS, *RANKS],
                       arts={k: v[0] for k, v in newsart.ART.items()})
        if what == "design":  # запросы семей на оформление (core/webdesign.py)
            return await self.api_design(request, uid, body)
        if what != "drafts":
            return jerr("Нет такого адреса", 404)
        if not did:
            if request.method != "POST":
                rows = self.bot.db.all("SELECT * FROM api_drafts WHERE user_id=? ORDER BY id DESC LIMIT 20", uid)
                return jok(drafts=[self.api_out(dict(r)) for r in rows])
            return await self.api_create(uid, body)
        d = self.api_draft(uid, as_id(did) or 0)
        if not d:
            return jerr("Черновик не найден", 404)
        g = self.bot.get_guild(d["guild_id"])
        if not g or not self.can_manage(g, uid):
            return jerr("Нет доступа к этому серверу", 403)
        if not act and request.method == "GET":
            return jok(draft=self.api_out(d))
        if act == "image" and request.method == "GET":
            pic = uploads.take_post(g.id, d["image_file"], keep=True) if d["image_file"] else None
            if not pic:
                return jerr("У черновика нет картинки", 404)
            return web.Response(body=pic[1], content_type="image/png" if pic[0].endswith(".png") else "image/jpeg",
                                headers={"Cache-Control": "no-store"})
        if request.method != "POST":
            return jerr("Нужен POST", 405)
        if act == "fix":
            return await self.api_fix(g, uid, d, body)
        if d["status"] != "draft":
            return jerr("Черновик уже опубликован или отменён", 409)
        if act == "edit":
            err = self.api_apply(g, uid, d, body)
            if err:
                return jerr(err)
            mode = d["image_mode"]
            if not self.api_save(d, "channel_id", "title", "text", "ping", "kind"):
                return jerr("Черновик уже опубликован или отменён", 409)
            if mode in ("ai", "plain") and ("title" in body or "text" in body) and body.get("redraw", mode == "plain"):
                err = self.api_set_image(g, d, mode, d["image_url"], await self.api_make_image(g, d, mode))
                if err:
                    return err
            d = {**self.api_draft(uid, d["id"]), "_info": d.get("_info")}
            await self.api_dm(uid, d)
            return jok(draft=self.api_out(d))
        if act == "image":
            mode = str(body.get("image") or "ai")
            if body.get("style") in ("fun", "serious"):
                d["style"] = body["style"]
            if body.get("art"):
                d["art"] = str(body["art"])
            if mode not in IMAGE_MODES:
                return jerr(f"image: одно из {', '.join(IMAGE_MODES)}")
            url = str(body.get("image_url") or "")[:500] or None
            pic = await self.api_make_image(g, d, mode, url, body.get("image_data")) if mode != "none" else None
            if mode == "file" and not pic:
                return jerr("Картинка не подошла: нужен файл PNG, JPG или WebP до 8 МБ в image_data (base64)")
            err = self.api_set_image(g, d, mode, url, pic)
            if err:
                return err
            d = {**self.api_draft(uid, d["id"]), "_info": d.get("_info")}  # пока рисовали, текст могли поправить
            await self.api_dm(uid, d)
            return jok(draft=self.api_out(d))
        if act == "publish":
            url, err = await self.api_publish(uid, d)
            if err:
                return jerr(err)
            if d.get("dm_id"):
                try:
                    user = self.bot.get_user(uid)
                    dm = user.dm_channel or await user.create_dm()
                    await dm.get_partial_message(d["dm_id"]).edit(content=f"📢 Опубликовано: {url}", view=None)
                except (discord.HTTPException, AttributeError):
                    pass
            return jok(url=url)
        if act == "cancel":
            return jok() if self.api_cancel(d) else jerr("Черновик уже опубликован или отменён", 409)
        return jerr("Нет такого действия", 404)

    def api_apply(self, g, uid, d, body):
        """Поля из запроса → d (проверка). Ошибка — текст."""
        if "title" in body:
            d["title"] = " ".join(str(body.get("title") or "").split())[:250]
        if "text" in body:
            d["text"] = str(body.get("text") or "").replace("\r\n", "\n").strip()[:4000]
        if not (d.get("title") or d.get("text")):
            return "Нужен заголовок или текст"
        if "ping" in body:
            p = clean_ping(body.get("ping"))
            if p is None:
                return f"ping: одно из {', '.join(repr(x) for x in PINGS)} или ранги через запятую: {', '.join(RANKS)}"
            if lost := self.api_ranks(g, p)[1]:
                return lost
            d["ping"] = p
        if "channel_id" in body:
            cid = str(body.get("channel_id") or "")
            ch = g.get_channel(as_id(cid) or 0)
            me = g.get_member(uid)
            if not ch or not isinstance(ch, discord.TextChannel) or not me or not ch.permissions_for(me).send_messages:
                return "Канал не найден или тебе туда нельзя писать"
            d["channel_id"] = ch.id
        if body.get("style") in ("fun", "serious"):
            d["style"] = body["style"]
        if body.get("art"):
            d["art"] = str(body["art"])
        if "kind" in body:
            d["kind"] = re.sub(r"[^\wА-Яа-яЁё ]", "", str(body.get("kind") or ""))[:20] or "ОБЪЯВЛЕНИЕ"
        return None

    def api_save(self, d, *fields):
        """Записать только эти поля: пока одно меняем, соседний запрос мог поправить другое. False — черновика уже нет."""
        return self.bot.db.q(f"UPDATE api_drafts SET {', '.join(f'{f}=?' for f in fields)} WHERE id=? AND status='draft'",  # noqa: S608
                             *(d[f] for f in fields), d["id"]).rowcount == 1

    def api_set_image(self, g, d, mode, url, pic):
        """Новая картинка готова → в черновик, прежний файл — удалить. Опубликовали, пока рисовали, — убрать новую. → отказ или None."""
        row = self.bot.db.one("SELECT image_file FROM api_drafts WHERE id=?", d["id"])
        d.update(image_mode=mode, image_url=url, image_file=pic)
        if not self.api_save(d, "image_mode", "image_url", "image_file"):
            uploads.drop_post(g.id, pic)
            return jerr("Пока рисовалась картинка, черновик опубликовали или отменили", 409)
        if row and row["image_file"] and row["image_file"] != pic:
            uploads.drop_post(g.id, row["image_file"])
        return None

    async def api_create(self, uid, body):
        gid = str(body.get("guild_id") or "")
        g = self.bot.get_guild(as_id(gid) or 0)
        if not g or not self.can_manage(g, uid):
            return jerr("Сервер не найден или ты там не руководишь")
        news = self.bot.ch(g, "news")
        d = {"id": None, "guild_id": g.id, "channel_id": news.id if news else None, "title": "", "text": "",
             "ping": "", "image_mode": "none", "image_url": None, "image_file": None, "kind": "ОБЪЯВЛЕНИЕ",
             "status": "draft", "dm_id": None}
        err = self.api_apply(g, uid, d, body)
        if err:
            return jerr(err)
        if not d["channel_id"]:
            return jerr("У семьи нет канала объявлений — укажи channel_id")
        mode = str(body.get("image") or "none")
        if mode not in IMAGE_MODES:
            return jerr(f"image: одно из {', '.join(IMAGE_MODES)}")
        d["image_mode"], d["image_url"] = mode, str(body.get("image_url") or "")[:500] or None
        cur = self.bot.db.q("INSERT INTO api_drafts(guild_id, user_id, channel_id, title, text, ping, image_mode, "
                            "image_url, kind, created) VALUES(?,?,?,?,?,?,?,?,?,?)", g.id, uid, d["channel_id"],
                            d["title"], d["text"], d["ping"], mode, d["image_url"], d["kind"], int(time.time()))
        d["id"] = cur.lastrowid
        if mode != "none":
            err = self.api_set_image(g, d, mode, d["image_url"], await self.api_make_image(g, d, mode, d["image_url"], body.get("image_data")))
            if err:
                return err
            d = {**self.api_draft(uid, d["id"]), "_info": d.get("_info")}
        await self.api_dm(uid, d)
        return jok(draft=self.api_out(d))
