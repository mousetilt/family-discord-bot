# -*- coding: utf-8 -*-
"""Пульт бота: слышать войс на сайте (кнопка «🎧 Слушать»). Только владелец бота и только в войсе, куда он сам вправе зайти.

Тайно слушать нельзя: люди не обязаны догадываться, что за ботом сидит человек. Поэтому до начала бот предупреждает
голосом и сообщением в чате войса, а пока слушают — висит статус канала (нет прав на статус — повторяет вслух, когда
заходит новый человек). Не удалось предупредить — не включаем. Ничего не записывается и не сохраняется.

Звук: приём и расшифровка — cogs/jarvis (Listener; свой `Radio`, если голосовой Швейцар не слушает) → `tap` → моно 24 кГц →
браузер. Кадр: 8 байт ID говорящего + PCM16. Транспорт — WebSocket, а если прокси хостинга его не пускает — длинный ответ
на POST (кадры с длиной впереди)."""
import asyncio
import hmac
import logging
import struct
import time
import warnings

import discord
from aiohttp import WSMsgType, web
from discord.ext import commands
from core.webform import form as read_form

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    import audioop  # тот же модуль, на котором держится звук discord.py

log = logging.getLogger("family-bot.ears")

RATE = 24000
QUEUE = 300           # кадров (~6 с одного голоса): не успевает — лишнее выкидываем, а не копим задержку
SAY = "Внимание. Сейчас вас слушают через пульт бота."
NOTE = "🎧 **Этот войс сейчас слушают через пульт бота** (разработчик бота). Разговор не записывается."
DONE = "🎧 Прослушивание через пульт закончено."
STATUS = "🎧 Слушают через пульт бота"
KEEP_SEC = 20         # столько держим предупреждение после обрыва: вернулся — продолжаем без повтора
JOIN_GAP = 60


class Ear:
    """Одно прослушивание: очередь кадров от голосового модуля к браузеру."""

    def __init__(self, channel_id):
        self.channel_id = channel_id
        self.q = asyncio.Queue(maxsize=QUEUE)
        self.state = {}
        self.on = True
        self.speak = False  # статуса канала нет: вошедших предупреждаем голосом
        self.said = time.time()

    def put(self, uid, pcm):
        mono = audioop.tomono(pcm, 2, 0.5, 0.5)
        out, self.state[uid] = audioop.ratecv(mono, 2, 1, 48000, RATE, self.state.get(uid))
        try:
            self.q.put_nowait(struct.pack("<Q", uid) + out)
        except asyncio.QueueFull:
            pass


class EarPages:
    # ---------- предупреждение ----------
    async def ear_warn(self, g, ch, music):
        """Предупредить людей в войсе. → (сообщение или None, стоит ли статус, предупредили ли вообще)."""
        note, status = None, False
        try:
            note = await ch.send(NOTE)
        except (discord.HTTPException, AttributeError):
            pass
        if isinstance(ch, discord.VoiceChannel):
            try:
                await ch.edit(status=STATUS)
                status = True
            except (discord.HTTPException, TypeError):
                pass
        said = await music.announce(g, [ch.id], text=SAY)
        v = getattr(g.me, "voice", None)
        if v is not None and (v.mute is True or v.suppress is True):
            said = False  # бота заглушили на сервере: фраза «сыграла», но её никто не слышал
        if not note and not said and status:
            try:  # предупредить не вышло — слушать не будем, значит, и статус не должен об этом говорить
                await ch.edit(status=None)
            except (discord.HTTPException, TypeError):
                pass
        return note, status, bool(note or said)

    async def ear_done(self, g, ch):
        """Прослушивание кончилось: снять предупреждение (обрыв связи — подождём, вдруг вернётся)."""
        await asyncio.sleep(KEEP_SEC)
        ear = self.ears.get(g.id)
        if (ear and ear.channel_id == ch.id) or ch.id not in self.ear_notes:
            return
        note, status = self.ear_notes.pop(ch.id)
        try:
            if note:
                await note.edit(content=DONE)
            if status:
                await ch.edit(status=None)
        except (discord.HTTPException, TypeError):
            pass

    @commands.Cog.listener("on_voice_state_update")
    async def ear_newcomer(self, member, before, after):
        """Статус канала поставить нельзя — предупреждаем вошедших голосом."""
        ear = self.ears.get(member.guild.id)
        if not ear or member.bot or not ear.speak or before.channel == after.channel \
                or getattr(after.channel, "id", 0) != ear.channel_id or time.time() - ear.said < JOIN_GAP:
            return
        ear.said = time.time()
        music = self.bot.get_cog("Music")
        if music:
            await music.announce(member.guild, [ear.channel_id], text=SAY)

    # ---------- поток ----------
    async def ear_stream(self, uid, gid, cid, emit):
        """Слушать войс и отдавать кадры в emit(bytes), пока он не упадёт или бот не уйдёт из войса.
        Ошибка для человека — Bad."""
        from .webconsole import Bad
        music, jv = self.con_music(), self.bot.get_cog("Jarvis")
        if jv is None or not jv.can_hear():
            raise Bad("На хостинге нет модулей для приёма звука")
        g, me = self.con_guild(gid, uid)
        ch = self.con_voice_channel(g, me, cid)
        await self.con_join(g, ch, music)
        old = self.ears.get(g.id)
        if old:
            old.on = False  # слушаем в одном окне: новое заменяет прежнее
        ear = self.ears[g.id] = Ear(ch.id)
        try:
            if ch.id not in self.ear_notes:
                note, status, ok = await self.ear_warn(g, ch, music)
                if not ok:
                    raise Bad("Не смог предупредить людей в войсе — без этого слушать не включаю")
                self.ear_notes[ch.id] = (note, status)
            ear.speak, ear.said = not self.ear_notes[ch.id][1], time.time()
            log.info("Пульт: владелец бота %s слушает войс %s", uid, ch.id)
            check, lost = 0.0, 0
            while ear.on and not self.bot.is_closed():
                if time.monotonic() - check >= 0.9:
                    check = time.monotonic()
                    vc = music.vc(g)
                    if not vc or not vc.channel or vc.channel.id != ch.id:
                        raise Bad("Бот вышел из войса")
                    lost = 0 if vc.is_connected() else lost + 1
                    if lost >= 3:  # связь с войсом оборвалась и сама не вернулась — поднимаем
                        lost = 0
                        await self.con_join(g, ch, music)
                    jv.tap(g, ch.id, ear.put)
                try:
                    await emit(await asyncio.wait_for(ear.q.get(), 1))
                except asyncio.TimeoutError:
                    await emit(b"")  # тишина: заодно узнаём, что окно закрыли
            if not ear.on:
                raise Bad("Прослушивание открыто в другом окне")
        finally:
            if self.ears.get(g.id) is ear:
                self.ears.pop(g.id)
                jv.untap(g)
            if ch.id in self.ear_notes:
                self.bot.spawn(self.ear_done(g, ch))

    async def h_listen_ws(self, request):
        """WebSocket: первое сообщение — CSRF-ключ страницы, дальше сервер шлёт кадры."""
        from cogs.web import csrf_of

        from .webconsole import Bad
        uid = self.con_user(request)
        host = request.headers.get("Origin", "").split("//")[-1]
        if host and host != request.host and host != self.base_url().split("//")[-1]:
            raise web.HTTPForbidden(text="Чужая страница")
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        try:
            first = await ws.receive(timeout=10)
        except asyncio.TimeoutError:
            first = None
        if first is None or first.type != WSMsgType.TEXT or \
                not hmac.compare_digest(first.data.encode(), csrf_of(self.session(request)).encode()):
            await ws.close(code=4003)
            return ws

        async def emit(data):
            if ws.closed:
                raise ConnectionResetError
            if data:
                await ws.send_bytes(data)
        closer = asyncio.create_task(ws.receive())  # закрытие окна замечаем сразу
        closer.add_done_callback(lambda t: t.cancelled() or t.exception())
        try:
            await ws.send_str("ok")
            await self.ear_stream(uid, request.query.get("g"), request.query.get("c"), emit)
        except Bad as e:
            if not ws.closed:
                await ws.send_str(str(e))
        except (ConnectionResetError, RuntimeError):
            pass
        finally:
            closer.cancel()
            await ws.close()
        return ws

    async def h_listen_post(self, request):
        """Запасной путь без WebSocket: длинный ответ, каждый кадр — 4 байта длины + данные; текст — длина с битом 31."""
        from .webconsole import Bad
        try:
            uid = self.con_user(request)
        except Bad as e:
            return web.json_response({"err": str(e)}, status=400)
        data = await read_form(request)
        resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream", "Cache-Control": "no-store, no-transform",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(request)

        async def emit(chunk):
            await resp.write(struct.pack("<I", len(chunk)) + chunk)
        try:
            await emit(b"")
            await self.ear_stream(uid, data.get("g"), data.get("c"), emit)
        except Bad as e:
            raw = str(e).encode("utf-8")
            await resp.write(struct.pack("<I", len(raw) | 1 << 31) + raw)
        except (ConnectionResetError, RuntimeError):
            pass
        return resp
