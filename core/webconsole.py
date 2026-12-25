# -*- coding: utf-8 -*-
"""Сайт: «Пульт бота» (/admin/console) — Discord глазами бота: личка, каналы серверов, войсы. Только владелец бота
(`owner_ids`). Экран — assets/console.html (JS без библиотек), здесь — JSON-API к нему.

Доступ: личка — вся (кроме скрытого, см. core/webdm). Серверы — только те, где владелец бота сам состоит, и только каналы,
которые он и так видит в Discord своими глазами; писать — только туда, где может писать он сам. Так пульт не превращается
в подглядывание за чужими семьями.
Войс: зайти, сказать текст голосом бота (edge-tts через Music.announce), слышать людей (core/webears), выйти. Запись собрания и музыку не сбиваем.
Обновления: счётчики `con_ver` (канал → версия) растут по событиям Discord, страница спрашивает их раз в 2 с (`poll`)."""
import asyncio
import hmac
import io
import logging
import time

import discord
from aiohttp import web
from discord.ext import commands

from . import config
from .parse import as_id
from .webform import form as read_form
from .webdm import DmLog, avatar_of, hide, secretly
from .webears import EarPages

log = logging.getLogger("family-bot.console")

PAGE = 50
TEXT_MAX = 2000
SAY_MAX = 400
FILES_MAX = 5
SEND_MAX = 50 * 1024 * 1024  # все файлы одного сообщения; каждый — не больше, чем примет сам Discord (file_max)
MEMBERS_MAX = 300
PEERS = 1000


class Bad(Exception):
    """Текст — для владельца на экране."""


def _iso(d):
    return d.isoformat() if d else None


def can_see(ch, member):
    """Видит ли человек канал (или ветку) своими глазами."""
    p = ch.permissions_for(member)
    if not (p.view_channel and p.read_message_history):
        return False
    if isinstance(ch, discord.Thread) and ch.is_private():
        return p.manage_threads or any(m.id == member.id for m in ch.members)
    return True


def can_write(ch, member):
    p = ch.permissions_for(member)
    return p.send_messages_in_threads if isinstance(ch, discord.Thread) else p.send_messages


def file_max(ch=None):
    """Сколько Discord примет одним файлом: 10 МБ, на серверах с бустами больше."""
    n = getattr(getattr(ch, "guild", None), "filesize_limit", None)
    return min(SEND_MAX, max(n if isinstance(n, int) else 0, discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES))


class ConsolePages(DmLog, EarPages):
    # ---------- живые обновления ----------
    def con_bump(self, key):
        self.con_ver[key] = self.con_ver.get(key, 0) + 1
        if key.startswith("u"):
            self.con_ver["dm"] = self.con_ver.get("dm", 0) + 1

    def con_key(self, channel_id, channel=None):
        ch = channel or self.bot.get_channel(channel_id)
        user = getattr(ch, "recipient", None) if isinstance(ch, discord.DMChannel) else None
        return f"u{user.id}" if user else str(channel_id)

    @commands.Cog.listener("on_message")
    async def con_message(self, message):
        if message.guild is not None:
            self.con_bump(str(message.channel.id))
            self.con_typing.get(str(message.channel.id), {}).pop(message.author.id, None)

    @commands.Cog.listener("on_raw_message_edit")
    async def con_edit(self, payload):
        self.con_bump(self.con_key(payload.channel_id))

    @commands.Cog.listener("on_raw_message_delete")
    async def con_delete(self, payload):
        self.con_bump(self.con_key(payload.channel_id))

    @commands.Cog.listener("on_raw_bulk_message_delete")
    async def con_bulk(self, payload):
        self.con_bump(self.con_key(payload.channel_id))

    @commands.Cog.listener("on_raw_reaction_add")
    async def con_react_add(self, payload):
        self.con_bump(self.con_key(payload.channel_id))

    @commands.Cog.listener("on_raw_reaction_remove")
    async def con_react_del(self, payload):
        self.con_bump(self.con_key(payload.channel_id))

    @commands.Cog.listener("on_typing")
    async def con_on_typing(self, channel, user, when):
        if not user.bot:
            self.con_typing.setdefault(self.con_key(channel.id, channel), {})[user.id] = (time.time(), user.display_name)

    # ---------- доступ ----------
    def con_user(self, request):
        sess = self.session(request)
        if not sess or sess["u"] not in self.owner_ids():
            raise web.HTTPForbidden(text="Только для владельца бота")
        if request.method == "POST":
            from cogs.web import csrf_of
            if not hmac.compare_digest(request.headers.get("X-CSRF", "").encode(), csrf_of(sess).encode()):
                raise Bad("Страница устарела — обнови её")
        return sess["u"]

    def con_guilds(self, uid):
        return [g for g in self.bot.home_guilds if g.get_member(uid)]

    def con_guild(self, raw, uid):
        g = next((g for g in self.con_guilds(uid) if str(g.id) == str(raw)), None)
        if g is None:
            raise Bad("Этот сервер недоступен: ты должен сам на нём состоять")
        return g, g.get_member(uid)

    def con_channel(self, raw, uid, write=False):
        """Канал/ветка сервера по id — если владелец видит её сам (write — может и писать)."""
        ch = self.bot.get_channel(as_id(raw) or 0)
        g = getattr(ch, "guild", None)
        me = g.get_member(uid) if g is not None and g in self.bot.home_guilds else None
        if me is None or isinstance(ch, (discord.CategoryChannel, discord.ForumChannel)) or not can_see(ch, me):
            raise Bad("Канал недоступен: его нет или ты сам его не видишь")
        if write and not can_write(ch, me):
            raise Bad("Ты сам не можешь писать в этот канал — и от лица бота нельзя")
        return ch

    async def con_target(self, key, uid, write=False):
        key = str(key or "")
        if not key.startswith("u"):
            return self.con_channel(key, uid, write)
        raw = key[1:]
        peer = as_id(raw) or 0
        if not peer or not (self.dm_member(peer) or self.bot.db.one("SELECT 1 FROM dm_peers WHERE user_id=?", peer)):
            raise Bad("Такого собеседника нет")
        try:
            return await self.dm_channel(peer)
        except (discord.HTTPException, AttributeError):
            raise Bad("Discord не открыл переписку: человек удалил аккаунт или ЛС недоступны") from None

    # ---------- страница и обёртка API ----------
    async def h_console(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        html = await asyncio.to_thread((config.ASSETS / "console.html").read_text, "utf-8")
        return self.html(html.replace("__CSRF__", csrf_of(sess)).replace("__FILES__", f"{FILES_MAX},{SEND_MAX}"))

    async def h_console_api(self, request):
        what = request.match_info["what"]
        fn = getattr(self, f"api_{request.method.lower()}_{what}", None) if what.isalpha() else None
        if fn is None:
            raise web.HTTPNotFound()
        try:
            return web.json_response(await fn(request, self.con_user(request)), headers={"Cache-Control": "no-store"})
        except Bad as e:
            return web.json_response({"err": str(e)}, status=400)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"err": f"Слишком много за раз: до {SEND_MAX // 2 ** 20} МБ на сообщение"}, status=413)
        except discord.Forbidden as e:
            text = ("Не дошло: у человека закрыта личка или он заблокировал бота" if e.code == 50007 else
                    "Discord не пустил: у бота нет на это прав")
            return web.json_response({"err": text}, status=400)
        except discord.HTTPException as e:
            log.info("Пульт: Discord отказал (%s)", str(e)[:150])
            return web.json_response({"err": "Discord не принял действие, попробуй ещё раз"}, status=400)

    # ---------- чтение ----------
    def con_dms(self):
        out = []
        for r in self.bot.db.all("SELECT * FROM dm_peers ORDER BY last_ts DESC LIMIT ?", PEERS):
            m = self.dm_member(r["user_id"]) or self.bot.get_user(r["user_id"])
            out.append({"id": f"u{r['user_id']}", "name": self.dm_name(r["user_id"]),
                        "avatar": (avatar_of(m) if m else "") or r["avatar"] or "", "ts": r["last_ts"],
                        "new": r["last_in"] > r["seen_ts"]})
        return out

    async def api_get_boot(self, request, uid):
        u = self.bot.user
        return {"me": {"id": str(u.id), "name": u.display_name, "avatar": avatar_of(u)}, "dms": self.con_dms(),
                "fmax": file_max(), "scan": self.dm_scan_state(), "guilds": [{"id": str(g.id), "name": g.name,
                                               "icon": str(g.icon.with_size(64).url) if g.icon else ""}
                                              for g in self.con_guilds(uid)]}

    async def api_get_dms(self, request, uid):
        return {"dms": self.con_dms(), "scan": self.dm_scan_state()}

    async def api_post_scan(self, request, uid):
        self.dm_scan_start()
        return {"scan": self.dm_scan_state()}

    async def api_get_find(self, request, uid):
        """Написать первым: люди с серверов бота по нику или ID."""
        q = " ".join(str(request.query.get("q") or "").split()).lower().replace("ё", "е")[:40]
        out, seen = [], set()
        for g in self.bot.guilds if q else []:
            for m in g.members:
                if m.bot or m.id in seen or len(out) >= 30:
                    continue
                if q in f"{m.display_name} {m.name}".lower().replace("ё", "е") or q == str(m.id):
                    seen.add(m.id)
                    out.append({"id": f"u{m.id}", "name": m.display_name, "avatar": avatar_of(m), "where": g.name})
        return {"people": out}

    def con_voice(self, g, me):
        """Кто в каких войсах (только видимые владельцу)."""
        return {str(c.id): [{"id": str(m.id), "name": m.display_name, "avatar": avatar_of(m), "bot": m.bot,
                             "mute": bool(m.voice and (m.voice.self_mute or m.voice.mute)),
                             "deaf": bool(m.voice and (m.voice.self_deaf or m.voice.deaf)),
                             "live": bool(m.voice and m.voice.self_stream)} for m in c.members]
                for c in [*g.voice_channels, *g.stage_channels] if c.permissions_for(me).view_channel}

    def con_bot_voice(self, g):
        music = self.bot.get_cog("Music")
        vc = music.vc(g) if music else None
        if not vc or not vc.channel:
            return None
        return {"id": str(vc.channel.id), "name": str(vc.channel.name), "busy": self.con_busy(g, music, vc)}

    def con_busy(self, g, music, vc):
        """Чем занят бот в войсе, чего нельзя прерывать, или пусто."""
        jv = self.bot.get_cog("Jarvis")
        li = jv.listeners.get(g.id) if jv else None
        if li is not None:
            return "записывает собрание" if li.minutes is not None else "слушает голосовые команды"
        p = music.player(g)
        return "играет музыку" if p.current or p.queue or p.starting else ""

    async def api_get_guild(self, request, uid):
        g, me = self.con_guild(request.query.get("id"), uid)
        threads = {}
        for t in g.threads:
            if can_see(t, me):
                threads.setdefault(t.parent_id, []).append({"id": str(t.id), "name": t.name, "type": "thread",
                                                            "w": can_write(t, me) and can_write(t, g.me)})
        cats = []
        for cat, chans in g.by_category():
            rows = []
            for c in chans:
                if not c.permissions_for(me).view_channel:
                    continue
                kind = {discord.ChannelType.voice: "voice", discord.ChannelType.stage_voice: "voice",
                        discord.ChannelType.forum: "forum", discord.ChannelType.news: "news"}.get(c.type, "text")
                bp = c.permissions_for(g.me)
                rows.append({"id": str(c.id), "name": c.name, "type": kind, "topic": getattr(c, "topic", None) or "",
                             "lock": not c.permissions_for(g.default_role).view_channel,
                             "r": can_see(c, me), "w": can_write(c, me) and bp.send_messages and bp.view_channel,
                             "s": kind == "voice" and c.permissions_for(me).connect and bp.connect and bp.speak,
                             "threads": threads.get(c.id, [])})
            if rows:
                cats.append({"id": str(cat.id) if cat else "", "name": cat.name if cat else "", "channels": rows})
        return {"id": str(g.id), "name": g.name, "cats": cats, "voice": self.con_voice(g, me), "bot": self.con_bot_voice(g),
                "ver": self.con_vers(g), "fmax": file_max(g.me)}

    async def api_get_members(self, request, uid):
        ch = self.con_channel(request.query.get("c"), uid)
        top = ch.parent if isinstance(ch, discord.Thread) else ch
        groups, n = {}, 0
        for m in sorted(ch.guild.members, key=lambda m: m.display_name.lower()):
            if n >= MEMBERS_MAX or not top.permissions_for(m).view_channel:
                continue
            n += 1
            r = next((r for r in reversed(m.roles) if r.hoist), None)
            item = self.con_who(m)
            item["on"] = str(m.status) if getattr(self.bot, "presences_on", False) else ""
            groups.setdefault((-(r.position if r else -1), r.name if r else "Участники"), []).append(item)
        return {"groups": [{"name": k[1], "people": v} for k, v in sorted(groups.items(), key=lambda x: x[0])]}

    def con_vers(self, g):
        return {str(c.id): self.con_ver[str(c.id)] for c in [*g.channels, *g.threads] if str(c.id) in self.con_ver}

    async def api_get_poll(self, request, uid):
        q = request.query
        out = {"v": self.con_ver.get(q.get("c", ""), 0), "d": self.con_ver.get("dm", 0), "scan": self.scan}
        now = time.time()
        out["typing"] = [n for t, n in self.con_typing.get(q.get("c", ""), {}).values() if now - t < 9][:4]
        if q.get("g"):
            g, me = self.con_guild(q.get("g"), uid)
            out.update(voice=self.con_voice(g, me), bot=self.con_bot_voice(g), ver=self.con_vers(g))
        return out

    # ---------- сообщения ----------
    def con_who(self, u):
        c = getattr(getattr(u, "color", None), "value", 0)
        return {"id": str(u.id), "name": str(u.display_name), "avatar": avatar_of(u), "bot": bool(u.bot),
                "color": f"#{c:06x}" if c else ""}

    def con_names(self, texts, uid):
        """Имена для упоминаний внутри текста."""
        import re
        out = {"u": {}, "r": {}, "c": {}}
        text = "\n".join(t for t in texts if t)
        for raw in set(re.findall(r"<@!?(\d{15,21})>", text)):
            out["u"][raw] = self.dm_name(int(raw))
        for raw in set(re.findall(r"<@&(\d{15,21})>", text)):
            r = next((r for g in self.bot.guilds if (r := g.get_role(int(raw)))), None)
            out["r"][raw] = r.name if r else "роль"
        for raw in set(re.findall(r"<#(\d{15,21})>", text)):
            c = self.bot.get_channel(int(raw))
            me = c.guild.get_member(uid) if getattr(c, "guild", None) else None
            out["c"][raw] = c.name if me and c.permissions_for(me).view_channel else "нет доступа"
        return out

    def con_json(self, m, dm, texts):
        mine = m.author.id == self.bot.user.id

        def t(x):
            s = hide(x)
            texts.append(s)
            return s
        embeds = [{"title": t(e.title), "url": e.url or "", "desc": t(e.description),
                   "color": f"#{e.color.value:06x}" if e.color else "", "author": t(e.author.name), "footer": t(e.footer.text),
                   "image": e.image.proxy_url or e.image.url or "", "thumb": e.thumbnail.proxy_url or e.thumbnail.url or "",
                   "fields": [{"n": t(f.name), "v": t(f.value), "i": bool(f.inline)} for f in e.fields]} for e in m.embeds]
        files = []
        for a in m.attachments:
            kind = str(a.content_type or "").split("/")[0]
            closed = dm and mine and kind != "image"  # копии базы и отчёты, которые бот слал людям
            files.append({"name": a.filename, "kind": kind if kind in ("image", "video", "audio") else "file",
                          "size": a.size, "url": "" if closed else a.url, "w": a.width or 0, "h": a.height or 0})
        rows = []
        for row in m.components:
            items = []
            for c in getattr(row, "children", []):
                style = getattr(getattr(c, "style", None), "name", "secondary")
                items.append({"label": str(getattr(c, "label", None) or getattr(c, "placeholder", None) or ""),
                              "emoji": str(getattr(c, "emoji", None) or ""), "url": hide(getattr(c, "url", None) or ""),
                              "style": style if style in ("primary", "success", "danger", "link") else "secondary"})
            if items:
                rows.append(items)
        ref, reply = getattr(m.reference, "resolved", None) if m.reference else None, None
        if m.type == discord.MessageType.reply:
            ok = isinstance(ref, discord.Message) and not secretly(ref, self.bot.db)
            reply = {"id": str(ref.id), "who": self.con_who(ref.author), "text": t(ref.content or "вложение")[:120]} if ok \
                else {"id": "", "who": None, "text": "Сообщение удалено"}
        system = m.type not in (discord.MessageType.default, discord.MessageType.reply,
                                discord.MessageType.chat_input_command, discord.MessageType.context_menu_command)
        return {"id": str(m.id), "ts": _iso(m.created_at), "edited": _iso(m.edited_at), "who": self.con_who(m.author),
                "mine": mine, "sys": system, "text": t(m.system_content if system else m.content), "embeds": embeds,
                "files": files, "rows": rows, "reply": reply, "pin": bool(m.pinned),
                "stickers": [s.name for s in m.stickers],
                "reacts": [{"e": str(r.emoji), "n": r.count, "me": r.me} for r in m.reactions]}

    async def api_get_messages(self, request, uid):
        q, key = request.query, str(request.query.get("c") or "")
        ver = self.con_ver.get(key, 0)
        ch = await self.con_target(key, uid)
        before = discord.Object(int(q["before"])) if str(q.get("before") or "").isdecimal() else None
        raw = [m async for m in ch.history(limit=PAGE, before=before)]
        texts, dm = [], key.startswith("u")
        msgs = [self.con_json(m, dm, texts) for m in reversed(raw) if not (dm and secretly(m, self.bot.db))]
        if dm and not before:
            self.dm_mark(int(key[1:]))
        return {"v": ver, "msgs": msgs, "more": len(raw) == PAGE, "names": self.con_names(texts, uid),
                "paused": dm and self.dm_paused(int(key[1:]))}

    # ---------- действия ----------
    async def api_post_send(self, request, uid):
        data = await read_form(request.clone(client_max_size=SEND_MAX + 2 ** 20))
        key = str(data.get("c") or "")
        ch = await self.con_target(key, uid, write=True)
        text = str(data.get("text") or "").replace("\r\n", "\n").strip()
        if len(text) > TEXT_MAX:
            raise Bad(f"Слишком длинно: до {TEXT_MAX} знаков")
        files, top = [], file_max(ch)
        for f in [f for f in data.getall("file", []) if hasattr(f, "file")][:FILES_MAX]:
            raw = f.file.read(top + 1)
            if len(raw) > top:
                raise Bad(f"«{f.filename[:60]}» не отправить: Discord примет здесь файл до {top // 2 ** 20} МБ")
            files.append(discord.File(io.BytesIO(raw), f.filename[:100] or "file"))
        if not text and not files:
            raise Bad("Пустое сообщение не отправляю")
        kw, dm = {}, key.startswith("u")
        if str(data.get("reply") or "").isdecimal():
            kw["reference"] = discord.MessageReference(message_id=int(data["reply"]), channel_id=ch.id,
                                                       fail_if_not_exists=False)
        if not dm:  # @everyone — только если владелец сам вправе
            kw["allowed_mentions"] = discord.AllowedMentions(
                everyone=ch.permissions_for(ch.guild.get_member(uid)).mention_everyone, users=True, roles=True)
        msg = await ch.send(text or None, files=files, **kw)
        if dm:
            peer = int(key[1:])
            self.dm_human[peer] = time.time()
            self.dm_note(getattr(ch, "recipient", None) or discord.Object(peer), int(msg.created_at.timestamp()), False)
        self.con_bump(key)
        log.info("Пульт: владелец бота %s написал в %s", uid, key)  # без текста
        return {"ok": True}

    async def con_own(self, data, uid):
        """Своё (бота) сообщение для правки/удаления — там же, где владельцу можно и писать от лица бота."""
        ch = await self.con_target(data.get("c"), uid, write=True)
        if not str(data.get("id") or "").isdecimal():
            raise Bad("Не понял, какое сообщение")
        m = await ch.fetch_message(int(data["id"]))
        if m.author.id != self.bot.user.id or secretly(m, self.bot.db):
            raise Bad("Можно менять только сообщения бота")
        return m

    async def api_post_edit(self, request, uid):
        data = await read_form(request)
        text = str(data.get("text") or "").strip()
        if not text or len(text) > TEXT_MAX:
            raise Bad(f"Нужен текст до {TEXT_MAX} знаков")
        await (await self.con_own(data, uid)).edit(content=text)
        return {"ok": True}

    async def api_post_delete(self, request, uid):
        await (await self.con_own(await read_form(request), uid)).delete()
        return {"ok": True}

    async def api_post_react(self, request, uid):
        data = await read_form(request)
        ch = await self.con_target(data.get("c"), uid, write=True)
        emoji = str(data.get("e") or "")[:60]
        if not str(data.get("id") or "").isdecimal() or not emoji:
            raise Bad("Не понял, на что реагировать")
        m = ch.get_partial_message(int(data["id"]))
        await (m.remove_reaction(emoji, self.bot.user) if data.get("off") else m.add_reaction(emoji))
        return {"ok": True}

    async def api_post_typing(self, request, uid):
        ch = await self.con_target((await read_form(request)).get("c"), uid, write=True)
        await ch.typing()
        return {"ok": True}

    # ---------- войс ----------
    def con_music(self):
        music = self.bot.get_cog("Music")
        if not music or not music.dn or not music.dn.is_ready():
            raise Bad("Голосовой модуль ещё запускается — попробуй через 10 секунд")
        return music

    def con_voice_channel(self, g, me, raw):
        """Войс, куда владелец вправе зайти сам, а бот — зайти и говорить."""
        ch = g.get_channel(int(raw)) if str(raw or "").isdecimal() else None
        if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)) or not ch.permissions_for(me).view_channel \
                or not ch.permissions_for(me).connect:
            raise Bad("Этот войс тебе недоступен")
        bp = ch.permissions_for(g.me)
        if not (bp.view_channel and bp.connect and bp.speak):
            raise Bad("У бота нет прав зайти или говорить в этом войсе")
        return ch

    def con_here(self, g, ch, music):
        """Бот уже в этом войсе? Занят в другом — не уводим."""
        vc = music.vc(g)
        if vc and vc.channel and vc.channel.id == ch.id:
            return True
        busy = vc and vc.channel and self.con_busy(g, music, vc)
        if busy:
            raise Bad(f"Бот в «{vc.channel.name}» и {busy} — не увожу")
        return False

    async def con_join(self, g, ch, music):
        here = self.con_here(g, ch, music)
        if here and music.vc(g).is_connected():
            return
        try:
            async with music.locks.setdefault(g.id, asyncio.Lock()):  # не дёргаем соединение посреди фразы
                await music.go(g, music.dn.get_channel(ch.id))
        except Exception as e:  # noqa: BLE001 — голосовой сервер Discord
            log.warning("Пульт: не зашёл в войс — %s", str(e)[:150])
            raise Bad("Не получилось зайти в войс, попробуй ещё раз") from None
        if not here:
            music.hold[g.id] = ch.id  # сидим, пока не выгонят с пульта (или все не выйдут)

    async def api_post_voice(self, request, uid):
        data = await read_form(request)
        do, music = str(data.get("do") or ""), self.con_music()
        g, me = self.con_guild(data.get("g"), uid)
        if do == "leave":
            vc = music.vc(g)
            if vc and vc.channel:
                busy = self.con_busy(g, music, vc)
                if busy:
                    raise Bad(f"Бот сейчас {busy} — сначала выключи это")
                music.hold.pop(g.id, None)
                await vc.disconnect()
            return {"bot": None}
        ch = self.con_voice_channel(g, me, data.get("c"))
        if do == "join":
            await self.con_join(g, ch, music)
            return {"bot": self.con_bot_voice(g)}
        if do == "say":
            self.con_here(g, ch, music)
            text = " ".join(str(data.get("text") or "").split())
            if not text or len(text) > SAY_MAX:
                raise Bad(f"Нужна фраза до {SAY_MAX} знаков")
            if not await music.announce(g, [ch.id], text=text):
                raise Bad("Не прозвучало: бот занят музыкой, не смог зайти или голос сейчас недоступен. Попробуй ещё раз")
            log.info("Пульт: владелец бота %s сказал голосом в %s", uid, ch.id)
            return {"bot": self.con_bot_voice(g)}
        raise Bad("Не понял действие")
