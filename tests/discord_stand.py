# -*- coding: utf-8 -*-
"""Подставной Discord для тестов: настоящая библиотека поверх сервера в памяти, без сети.

Запросы ловим в HTTPClient.request: меняем свой «сервер» и шлём событие через те же разборщики, что и в жизни. Поэтому тесты
видят настоящие права, кнопки, окна и панели, а не заглушки. Чего стенд не умеет — падает понятной ошибкой."""
import asyncio
import json
import re
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.webhook.async_ import AsyncWebhookAdapter

from core import botcore, config
from core.botcore import FamilyBot

GID, BOT, BOSS = 500, 99, 98  # сервер, бот, владелец сервера (его самого на стенде нет: ему можно всё)
DATE = "2026-01-01T00:00:00+00:00"
ALLOW = discord.Permissions(view_channel=True, connect=True, speak=True, stream=True, send_messages=True,
                            use_voice_activation=True, read_message_history=True)
ROLES = {"member": 501, "leader": 502, "bot": 503}  # роль бота → роль сервера; bot — роль самого бота
CATEGORY, CREATOR, STREAM, CHAT, BOOSTS, LOGS = 600, 601, 602, 603, 604, 605


def ow(target, allow=None, deny=None, member=False):
    pair = [str(discord.Permissions(**{k: True for k in (names or ())}).value) for names in (allow, deny)]
    return {"id": str(target), "type": int(member), "allow": pair[0], "deny": pair[1]}


def fail(status, code=0, text="подставная ошибка"):
    """Ответ Discord с ошибкой."""
    kind = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return kind(MagicMock(status=status, reason="стенд"), {"code": code, "message": text})


class Stand:
    """Сервер семьи: категория комнат, «➕ Создать комнату», общий чат. Бот — без прав администратора, как у осторожной семьи."""

    def __init__(self, bot_perms=None):
        perms = bot_perms or discord.Permissions(ALLOW.value | discord.Permissions(
            manage_channels=True, manage_roles=True, move_members=True, mute_members=True, manage_messages=True,
            embed_links=True, attach_files=True).value)
        self.brand = botcore._BRAND  # бот запоминает себя для подписи писем — вернём, как было: база стенда закроется
        with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", GID):
            self.bot = FamilyBot(presences=False)
        self.last, self.log, self.replies, self.windows = 10_000, [], [], []
        self.channels, self.messages, self.people, self.voice = {}, {}, {}, {}
        self.late = None
        self.broken, self.held, self.hold = {}, [], False  # (метод, часть пути) → ошибка; события, придержанные «сетью»
        roles = [(GID, "@everyone", discord.Permissions(send_messages=True)), (ROLES["member"], "👥 Член семьи", discord.Permissions.none()),
                 (ROLES["leader"], "🏛 Совет", discord.Permissions(move_members=True)), (ROLES["bot"], "Швейцар", perms)]
        self.roles = [{"id": str(i), "name": n, "permissions": str(p.value), "position": k} for k, (i, n, p) in enumerate(roles)]
        for cid, kind, name in ((CATEGORY, 4, "🔊 ЛИЧНЫЕ КОМНАТЫ"), (CREATOR, 2, "➕ Создать комнату"), (STREAM, 2, "🔴 Закрытый стрим"),
                                (CHAT, 0, "💬・общий-чат"), (BOOSTS, 0, "💎・бусты"), (LOGS, 0, "🤖・логи")):
            self.channels[cid] = self.channel(cid, kind, name)
        see = ("view_channel", "connect", "speak", "stream", "send_messages", "read_message_history", "use_voice_activation")
        self.channels[CATEGORY]["permission_overwrites"] = [
            ow(GID, deny=("view_channel", "connect")), ow(ROLES["member"], see), ow(ROLES["leader"], see)]
        self.person(BOT, "Швейцар", ["bot"], bot=True)

    # ---------- кто и что на сервере ----------
    def new_id(self):
        self.last += 1
        return self.last

    def channel(self, cid, kind, name, **more):
        return {"id": str(cid), "type": kind, "name": name, "position": 0, "guild_id": str(GID), "permission_overwrites": [],
                "parent_id": None, "bitrate": 64000, "user_limit": 0, **more}

    def person(self, uid, name, roles=("member",), bot=False, boost=False):
        """Участник сервера; до start() — просто в списке, после — ещё и заходит на сервер."""
        self.people[uid] = {"user": {"id": str(uid), "username": name, "discriminator": "0", "avatar": None, "bot": bot},
                            "roles": [str(ROLES[r]) for r in roles], "joined_at": DATE, "flags": 0,
                            "premium_since": DATE if boost else None}
        if self.bot.guilds:
            self.event("guild_member_add", {**self.people[uid], "guild_id": str(GID)})

    async def start(self):
        """Бот «вошёл»: сервер в памяти, запросы — к стенду. Модули грузит сам тест."""
        bot, st = self.bot, self.bot._connection
        await bot._async_setup_hook()
        bot.loop.set_debug(False)  # в отладке asyncio на каждый шаг разбирает стек с диска — тесты втрое дольше
        bot._ready.set()
        st.user = discord.ClientUser(state=st, data={**self.people[BOT]["user"], "verified": True})
        bot._application = MagicMock(id=1)
        st.application_id = 1
        self.patches = [patch.object(bot.http, "request", self.request), patch.object(bot.http, "get_from_cdn", AsyncMock(return_value=b"")),
                        patch.object(AsyncWebhookAdapter, "request", lambda _, route, session=None, **kw: self.reply(route, **kw)),
                        patch.object(bot, "is_owner", AsyncMock(return_value=False))]
        for p in self.patches:
            p.start()
        st.parse_guild_create({"id": str(GID), "name": "Стенд", "owner_id": str(BOSS), "roles": self.roles, "emojis": [], "features": [],
                               "channels": list(self.channels.values()), "members": list(self.people.values()), "voice_states": [],
                               "member_count": len(self.people), "premium_tier": 0, "premium_subscription_count": 0})
        self.guild = bot.get_guild(GID)
        for key, cid in (("temp_cat", CATEGORY), ("creator", CREATOR), ("stream_creator", STREAM), ("chat", CHAT), ("boosts", BOOSTS),
                         ("logs", LOGS)):
            bot.db.gset(GID, f"ch:{key}", cid)
        for key in ("member", "leader"):
            bot.db.gset(GID, f"role:{key}", ROLES[key])
        return self

    async def stop(self):
        for ext in list(self.bot.extensions):
            await self.bot.unload_extension(ext)
        for t in list(self.bot.__dict__.get("_bg_tasks", ())):
            t.cancel()
        for p in self.patches:
            p.stop()
        botcore._BRAND = self.brand
        self.bot.db.c.close()

    async def settle(self, sec=0.02):
        """Дать боту доделать начатое: ждём, пока он не перестанет слать запросы. sec — чтобы сработали его короткие таймеры."""
        n = -1
        while n != len(self.log) + len(self.replies):
            n = len(self.log) + len(self.replies)
            await asyncio.sleep(sec)
            for _ in range(60):  # не по часам: на медленной машине шагов столько же
                await asyncio.sleep(0)

    # ---------- события ----------
    def event(self, name, data):
        if self.hold:
            return self.held.append((name, data))
        getattr(self.bot._connection, f"parse_{name}")(json.loads(json.dumps(data)))

    def deliver(self):
        """Дошли события, которые «сеть» придержала."""
        self.hold, held, self.held = False, self.held, []
        for name, data in held:
            self.event(name, data)

    async def enter(self, uid, cid):
        """Человек зашёл в войс (cid=None — вышел)."""
        self.sit(uid, cid)
        await self.settle()

    def sit(self, uid, cid):
        self.voice[uid] = cid
        self.event("voice_state_update", {"guild_id": str(GID), "channel_id": cid and str(cid), "user_id": str(uid), "session_id": "s",
                                          "member": self.people.get(uid) or {}, "deaf": False, "mute": False, "self_deaf": False,
                                          "self_mute": False, "self_video": False, "suppress": False})

    def leave_server(self, uid):
        data = self.people.pop(uid)
        self.event("guild_member_remove", {"guild_id": str(GID), "user": data["user"]})

    def boost(self, uid, on):
        self.people[uid]["premium_since"] = DATE if on else None
        self.event("guild_member_update", {**self.people[uid], "guild_id": str(GID)})

    def guild_update(self, **changes):
        self.event("guild_update", {"id": str(GID), "name": "Стенд", "owner_id": str(BOSS), "roles": self.roles, "features": [], **changes})

    # ---------- запросы бота ----------
    async def request(self, route, *, files=None, form=None, json=None, reason=None, params=None, **_):
        self.query = params or {}
        path = route.url.removeprefix(discord.http.Route.BASE)
        body = json if json is not None else _json(form)
        self.log.append((route.method, path, body, [f.filename for f in files or []]))
        await asyncio.sleep(0)
        for (method, part), error in self.broken.items():
            if route.method == method and part in path:
                raise error
        for method, pattern, fn in ROUTES:
            m = re.fullmatch(pattern, path) if method == route.method else None
            if m:
                return fn(self, *[int(x) for x in m.groups()], body or {})
        raise AssertionError(f"Стенд не знает запрос {route.method} {path}")

    def sent(self, method, part):
        """Запросы бота такого вида: [(тело, файлы)]."""
        return [(body, files) for m, path, body, files in self.log if m == method and part in path]

    def _channel(self, cid):
        if cid not in self.channels:
            raise fail(404, 10003, "Unknown Channel")
        return self.channels[cid]

    def r_get(self, cid, _):
        return dict(self._channel(cid))

    def r_edit(self, cid, body):
        ch = self._channel(cid)
        if "permission_overwrites" in body:
            body = {**body, "permission_overwrites": self.check_rights(body["permission_overwrites"], ch["permission_overwrites"])}
        ch.update(body)
        self.event("channel_update", ch)
        return dict(ch)

    def check_rights(self, new, old):
        """Поменять в правах то, чего нет у самого бота, Discord не даст (50013) — отклоняется весь запрос. → права, как их хранит Discord."""
        mine = int(self.roles[-1]["permissions"])
        was = {o["id"]: (int(o["allow"]), int(o["deny"])) for o in old}
        for o in new:
            allow, deny = was.get(str(o["id"]), (0, 0))
            if ((int(o["allow"]) ^ allow) | (int(o["deny"]) ^ deny)) & ~mine:
                raise fail(403, 50013, "Missing Permissions")
        return [{"id": str(o["id"]), "type": int(o["type"]), "allow": str(o["allow"]), "deny": str(o["deny"])} for o in new]

    def r_create(self, _gid, body):
        cid = self.new_id()
        base = self.channels[int(body["parent_id"])]["permission_overwrites"] if body.get("parent_id") else []
        rights = self.check_rights(body.get("permission_overwrites") or [], base)
        self.channels[cid] = self.channel(cid, body["type"], body["name"], bitrate=body.get("bitrate", 64000),
                                          parent_id=body.get("parent_id") and str(body["parent_id"]), permission_overwrites=rights)
        self.event("channel_create", self.channels[cid])
        return dict(self.channels[cid])

    def r_delete(self, cid, _):
        ch = self._channel(cid)
        del self.channels[cid]
        for uid in [u for u, c in self.voice.items() if c == cid]:
            self.sit(uid, None)
        self.event("channel_delete", ch)

    def r_right(self, cid, target, body):
        ch = self._channel(cid)
        rest = [o for o in ch["permission_overwrites"] if int(o["id"]) != target]
        if body:
            rest += self.check_rights([{**body, "id": target}], ch["permission_overwrites"])
        ch["permission_overwrites"] = rest
        self.event("channel_update", ch)

    def r_member(self, _gid, uid, body):
        if "channel_id" in body:
            if self.voice.get(uid) is None:
                raise fail(400, 40032, "Target user is not connected to voice.")
            self.sit(uid, body["channel_id"] and int(body["channel_id"]))
        if "nick" in body:
            self.people[uid]["nick"] = body["nick"]
            self.event("guild_member_update", {**self.people[uid], "guild_id": str(GID)})
        return self.people[uid]

    def r_fetch_member(self, _gid, uid, _):
        if uid not in self.people:
            raise fail(404, 10007, "Unknown Member")
        return self.people[uid]

    def r_role(self, _gid, rid, body):
        """Создать (rid=None), изменить или удалить (body=None) роль."""
        role = next((r for r in self.roles if int(r["id"]) == rid), None)
        if body is None:
            self.roles.remove(role)
            return self.event("guild_role_delete", {"guild_id": str(GID), "role_id": str(rid)})
        if role is None:
            role = {"id": str(self.new_id()), "name": "", "permissions": "0", "position": 1}
            self.roles.insert(1, role)
        role.update(body)
        self.event("guild_role_create" if rid is None else "guild_role_update", {"guild_id": str(GID), "role": role})
        return dict(role)

    def r_give_role(self, _gid, uid, rid, _):
        self.people[uid]["roles"].append(str(rid))
        self.event("guild_member_update", {**self.people[uid], "guild_id": str(GID)})

    def r_take_role(self, _gid, uid, rid, _):
        self.people[uid]["roles"].remove(str(rid))
        self.event("guild_member_update", {**self.people[uid], "guild_id": str(GID)})

    def message(self, cid, body, mid=None, author=BOT):
        mid = mid or self.new_id()
        self.messages[mid] = {"id": str(mid), "channel_id": str(cid), "author": self.people.get(author, {}).get("user", {}), "type": 0,
                              "content": "", "timestamp": DATE, "edited_timestamp": None, "mentions": [], "mention_roles": [],
                              "attachments": [], "embeds": [], "components": [], **_clean(body)}
        return dict(self.messages[mid])

    def r_send(self, cid, body):
        if cid != 1:  # 1 — личка: каналом сервера не числится
            self._channel(cid)
        return self.message(cid, body)

    def r_edit_message(self, cid, mid, body):
        self._message(cid, mid)
        self.messages[mid].update(_clean(body))
        return dict(self.messages[mid])

    def _message(self, cid, mid):
        self._channel(cid)
        if mid not in self.messages:
            raise fail(404, 10008, "Unknown Message")
        return self.messages[mid]

    def r_get_message(self, cid, mid, _):
        return dict(self._message(cid, mid))

    def r_delete_message(self, cid, mid, _):
        self._message(cid, mid)
        del self.messages[mid]

    def r_react(self, cid, mid, _):
        self._message(cid, mid)

    def r_history(self, cid, _):
        self._channel(cid)
        after, before, limit = (int(self.query.get(k) or 0) for k in ("after", "before", "limit"))
        have = [(mid, m) for mid, m in sorted(self.messages.items()) if int(m["channel_id"]) == cid and mid > after and (not before or mid < before)]
        return [dict(m) for _, m in reversed(have[:limit or 50] if after else have[-(limit or 50):])]

    # ---------- нажатия ----------
    async def reply(self, route, *, payload=None, multipart=None, **_):
        """Ответ бота на нажатие: сразу (callback) или потом (@original, followup)."""
        body = payload if payload is not None else _json(multipart)
        if self.late:  # нажатие дошло, а ответ на него Discord не принял (10062, 5xx)
            raise self.late
        self.replies.append({"how": "callback" if "callback" in route.path else route.method, "type": (body or {}).get("type"),
                             **((body.get("data") or {}) if "callback" in route.path else body or {})})
        if body and body.get("type") == 9:
            self.windows.append(body["data"])
        if "callback" in route.path:
            return {"interaction": {"id": "1", "type": 3}}
        return self.message(1, body or {})

    def _interaction(self, uid, kind, data, message=None):
        me = {**self.people[uid], "permissions": "0"}
        ch = message and self.channels.get(int(message["channel_id"]))
        self.event("interaction_create", {
            "id": str(self.new_id()), "type": kind, "token": f"t{self.last}", "version": 1, "application_id": "1", "guild_id": str(GID),
            "attachment_size_limit": 1, "member": me, "data": data, **({"channel": ch} if ch else {}), **({"message": message} if message else {})})

    async def click(self, uid, custom_id, values=None, message=None):
        """Нажать кнопку (или выбрать в списке values) → что человеку ответили (текст последнего ответа)."""
        message = message or next((m for m in self.shown() if custom_id in json.dumps(m["components"])), None)
        assert message, f"Нет сообщения с {custom_id}"
        item = next(c for row in message["components"] for c in row["components"] if c.get("custom_id") == custom_id)
        data = {"custom_id": custom_id, "component_type": item["type"]}
        if values is not None:
            data["values"] = [str(v) for v in values]
            if item["type"] == 5:
                data["resolved"] = {"users": {str(v): self.people[v]["user"] for v in values},
                                    "members": {str(v): {**self.people[v], "permissions": "0"} for v in values}}
        n = len(self.replies)
        self._interaction(uid, 3, data, message)
        await self.settle()
        return self.said(n)

    def shown(self):
        """Все сообщения с кнопками, новые первыми: и в каналах, и личные ответы."""
        private = [{**self.message(CHAT, {}), "flags": 64, **r} for r in reversed(self.replies) if r.get("components")]
        return private + [m for _, m in sorted(self.messages.items(), reverse=True) if m["components"]]

    async def submit(self, uid, text):
        """Отправить последнее открытое окно с одним полем."""
        field = self.windows[-1]["components"][0]
        field = field.get("component") or field["components"][0]
        n = len(self.replies)
        self._interaction(uid, 5, {"custom_id": self.windows[-1]["custom_id"], "components": [
            {"type": 1, "components": [{"type": 4, "custom_id": field["custom_id"], "value": text}]}]})
        await self.settle()
        return self.said(n)

    def said(self, since=0):
        return " | ".join(r["content"] for r in self.replies[since:] if r.get("content"))


def _json(form):
    """Тело запроса с файлами лежит в поле payload_json."""
    return next((json.loads(p["value"]) for p in form or [] if p["name"] == "payload_json"), None)


def _clean(body):
    """Поля сообщения, какими их вернёт Discord: у вложений появляются размер и ссылка."""
    out = {k: v for k, v in body.items() if v is not None and k in ("content", "embeds", "components", "attachments", "flags")}
    if "attachments" in out:
        out["attachments"] = [{"size": 1, "url": "https://cdn", "proxy_url": "https://cdn", **a, "id": str(a.get("id", 0))} for a in out["attachments"]]
    return out


C, M = r"/channels/(\d+)", r"/channels/(\d+)/messages/(\d+)"
ROUTES = [("GET", C, Stand.r_get), ("PATCH", C, Stand.r_edit), ("DELETE", C, Stand.r_delete),
          ("POST", r"/guilds/(\d+)/channels", Stand.r_create), ("PUT", C + r"/permissions/(\d+)", Stand.r_right),
          ("DELETE", C + r"/permissions/(\d+)", lambda s, c, t, _: s.r_right(c, t, None)),
          ("PATCH", r"/guilds/(\d+)/members/(\d+)", Stand.r_member), ("GET", r"/guilds/(\d+)/members/(\d+)", Stand.r_fetch_member),
          ("POST", r"/guilds/(\d+)/roles", lambda s, g, body: s.r_role(g, None, body)),
          ("PATCH", r"/guilds/(\d+)/roles", lambda s, g, _: s.roles), ("PATCH", r"/guilds/(\d+)/roles/(\d+)", Stand.r_role),
          ("DELETE", r"/guilds/(\d+)/roles/(\d+)", lambda s, g, r, _: s.r_role(g, r, None)),
          ("DELETE", r"/guilds/(\d+)/members/(\d+)", lambda s, g, u, _: s.leave_server(u)),
          ("PUT", r"/guilds/(\d+)/bans/(\d+)", lambda s, g, u, _: s.leave_server(u)),
          ("PUT", r"/guilds/(\d+)/members/(\d+)/roles/(\d+)", Stand.r_give_role),
          ("DELETE", r"/guilds/(\d+)/members/(\d+)/roles/(\d+)", Stand.r_take_role),
          ("POST", C + "/typing", lambda s, c, _: None),
          ("POST", C + "/messages", Stand.r_send), ("PATCH", M, Stand.r_edit_message), ("GET", M, Stand.r_get_message),
          ("DELETE", M, Stand.r_delete_message), ("GET", C + "/messages", Stand.r_history),
          ("PUT", M + r"/reactions/[^/]+/@me", Stand.r_react),
          ("POST", "/users/@me/channels", lambda s, _: {"id": "1", "type": 1, "recipients": [s.people[BOT]["user"]]})]
