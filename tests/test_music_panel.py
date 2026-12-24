# -*- coding: utf-8 -*-
"""Музыка без лишних сообщений: в канале одна панель с картинкой и кнопками, ответы видит только тот, кто просил."""
import asyncio
import importlib
import io
import json
import time
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from core import livepanel, net
from tests.discord_stand import CHAT, CREATOR, GID, STREAM, Stand

ROOM, HERE, AWAY = 606, 1, 2
BUTTONS = ["toggle", "skip", "stop", "loop", "shuffle", "add", "radio", "quieter", "louder", "queue", "auto", "mic"]


class Vc:
    """Голосовое соединение disnake: играет, стоит, меняет трек."""

    def __init__(self, cid):
        self.channel, self.source, self.state, self.after, self.left = NS(id=cid), None, "", None, False

    def is_connected(self):
        return not self.left

    def is_playing(self):
        return self.state == "play"

    def is_paused(self):
        return self.state == "pause"

    def play(self, src, after=None):
        self.source, self.after, self.state = src, after, "play"

    def pause(self):
        self.state = "pause"

    def resume(self):
        self.state = "play"

    def stop(self):
        was, self.state, self.after = self.after, "", None
        if was:
            was(None)

    async def disconnect(self, force=False):
        self.left, self.state = True, ""


class MusicStand(unittest.IsolatedAsyncioTestCase):
    room = ROOM

    async def asyncSetUp(self):
        for box in (livepanel._reg, livepanel._wait, livepanel._seen):
            box.clear()
        s = self.s = Stand()
        s.channels[ROOM] = s.channel(ROOM, 0, "🎶・музыка")
        s.person(HERE, "Никита")
        s.person(AWAY, "Мария")
        await s.start()
        self.addAsyncCleanup(s.stop)
        self.g, self.db = s.bot.get_guild(GID), s.bot.db
        if self.room:
            self.db.gset(GID, "ch:music_text", self.room)
        s.sit(HERE, CREATOR)
        self.vc = Vc(CREATOR)
        self.mod, self.m = await self.cog()

    async def cog(self):
        mod = importlib.import_module("cogs.music")
        with patch.object(mod, "disnake", None):
            m = mod.Music(self.s.bot)
        await self.s.bot.add_cog(m)
        self.s.bot.add_view(mod.MusicControls())
        m.vc = lambda g: None if self.vc.left else self.vc
        m.dn = NS(is_ready=lambda: True, get_channel=lambda cid: NS(id=cid, connect=AsyncMock(return_value=self.vc)), close=AsyncMock())
        m.source = AsyncMock(side_effect=lambda g, t, v: NS(volume=v, frames=0, still=False, cleanup=lambda: None))
        m.search = AsyncMock(side_effect=lambda g, uid, q, pl=False: {"title": q, "webpage_url": f"https://s.example/{q}", "duration": 200})
        m.yt = MagicMock(close=AsyncMock())
        for name, value in (("PANEL_SEC", 0), ("EARS_SEC", 0.01)):
            p = patch.object(mod, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(patch.stopall)
        return mod, m

    def track(self, title="Группа крови", **kw):
        return self.mod.Track(title, "https://s.example/1", self.g.get_member(HERE), 285, **kw)

    def playing(self, *queue):
        p = self.m.player(self.g)
        p.current = self.track()
        p.queue.extend(self.track(t) for t in queue)
        self.vc.play(NS(volume=0.6, frames=0, still=False), after=lambda e: self.s.bot.spawn(self.m.play_next(self.g)))
        return p

    def panels(self, cid=ROOM):
        return [m for m in self.s.messages.values() if int(m["channel_id"]) == cid and "music:toggle" in json.dumps(m["components"])]

    async def wait(self, cond, sec=5):
        end = time.monotonic() + sec
        while not cond() and time.monotonic() < end:
            await asyncio.sleep(0.02)
        return cond()


class Panel(MusicStand):
    async def test_one_message(self):
        """Панель одна и правится на месте; прежние свои убраны, чужие и прочие сообщения целы."""
        view = [{"type": 1, "components": [{"type": 2, "style": 2, "custom_id": "music:skip", "emoji": {"name": "⏭"}}]}]
        old = [int(self.s.message(ROOM, {"components": view})["id"]) for _ in range(3)]
        keep = [int(self.s.message(ROOM, {"content": "итоги"})["id"]), int(self.s.message(ROOM, {"components": view}, author=HERE)["id"])]
        await self.m.refresh(self.g)
        one = self.db.gget(GID, "panel:music")
        self.assertFalse(set(old) & set(self.s.messages))
        self.assertTrue(set(keep) <= set(self.s.messages))
        msg = self.s.messages[int(one)]
        text = json.dumps(msg, ensure_ascii=False)
        self.assertIn("Тишина. Нажми «Включить песню»", text)
        self.assertEqual([c["custom_id"].removeprefix("music:") for r in msg["components"] for c in r["components"]], BUTTONS)
        self.assertEqual(self.s.sent("POST", f"/channels/{ROOM}/messages")[-1][1], ["music.jpg"])
        self.playing("Пачка сигарет")
        await self.m.refresh(self.g)
        await self.m.refresh(self.g)
        self.assertEqual(self.db.gget(GID, "panel:music"), one)
        self.assertEqual(len(self.s.sent("POST", f"/channels/{ROOM}/messages")), 1)
        self.assertEqual(len(self.s.sent("PATCH", f"/messages/{one}")), 1)  # второй раз то же самое не рисуем
        text = json.dumps(self.s.messages[int(one)], ensure_ascii=False)
        self.assertIn("Группа крови", text)
        self.assertRegex(text, r"Закончится <t:\d+:R>")

    async def test_not_by_timer(self):
        """Песня идёт — картинка не перерисовывается; пауза и новая громкость — перерисовывается."""
        p = self.playing()
        await self.m.refresh(self.g)
        for sec in (30, 90):
            self.vc.source.frames = int(sec / self.mod.FRAME)
            with patch.object(self.mod.time, "time", return_value=time.time() + sec):
                await self.m.refresh(self.g)
        self.assertEqual(self.s.sent("PATCH", "/messages/"), [])
        self.vc.pause()
        await self.m.refresh(self.g)
        p.volume = 0.8
        await self.m.refresh(self.g)
        self.assertEqual(len(self.s.sent("PATCH", "/messages/")), 2)

    async def test_survives_restart_and_deletion(self):
        await self.m.refresh(self.g)
        one = self.db.gget(GID, "panel:music")
        await self.s.bot.remove_cog("Music")
        livepanel._seen.clear()
        self.mod, self.m = await self.cog()
        with patch.object(self.mod.asyncio, "sleep", AsyncMock()):
            await self.m.on_ready()
        self.assertEqual((self.db.gget(GID, "panel:music"), len(self.panels())), (one, 1))
        del self.s.messages[int(one)]  # удалили руками
        self.playing()
        await self.m.refresh(self.g)
        self.assertEqual(len(self.panels()), 1)
        self.assertNotEqual(self.db.gget(GID, "panel:music"), one)

    async def test_scrolled_away(self):
        """Под панелью переписка — со следующей песней она снова внизу, тихо и по-прежнему одна. Пара сообщений — не повод."""
        await self.m.refresh(self.g)
        room, first = self.g.get_channel(ROOM), self.db.gget(GID, "panel:music")

        async def song(name, talk):
            for i in range(talk):
                room.last_message_id = int(self.s.message(ROOM, {"content": f"болтовня {i}"}, author=HERE)["id"])
            ok, said = await self.m.perform(self.g, self.g.get_member(HERE), "play", name)
            self.assertTrue(ok, said)
            self.assertTrue(await self.wait(lambda: any(name in json.dumps(m, ensure_ascii=False) for m in self.panels())))
        await song("Пачка сигарет", self.mod.BURIED - 1)
        self.assertEqual(self.db.gget(GID, "panel:music"), first)
        await song("Кукушка", 1)
        now = self.db.gget(GID, "panel:music")
        self.assertNotEqual(now, first)
        self.assertEqual([m["id"] for m in self.panels()], [str(now)])
        self.assertEqual(max(self.s.messages), int(now))
        self.assertEqual(self.s.sent("POST", f"/channels/{ROOM}/messages")[-1][0]["flags"], 1 << 12)  # без звука уведомления

    async def test_own_name_on_the_picture(self):
        """Семья назвала бота Валерием — на картинке и в тексте не «Швейцар»."""
        self.db.gset(GID, "bot:names", "Валерий Алексеевич")
        with patch.object(self.mod.panelart, "Board", side_effect=RuntimeError) as board:
            data = await self.m.panel_data(self.g)
            with self.assertRaises(RuntimeError):
                self.mod.panelart.music({}, {**data, "mic": True})
        self.assertIn("«Валерий, включи…»", board.call_args.args[6])
        self.assertIn("«Валерий, пауза»", self.m.panel_embed(self.g, data).description)

    async def test_two_at_once(self):
        await asyncio.gather(*(self.m.refresh(self.g) for _ in range(4)))
        self.assertEqual(len(self.panels()), 1)

    async def test_no_picture_keeps_text(self):
        self.db.gset(GID, "mod:service:boards", "0")
        self.playing("Пачка сигарет")
        await self.m.refresh(self.g)
        body, files = self.s.sent("POST", f"/channels/{ROOM}/messages")[-1]
        self.assertEqual(files, [])
        self.assertIn("Пачка сигарет", json.dumps(body, ensure_ascii=False))

    async def test_listeners(self):
        """Зашли в войс — панель догоняет; сидят в другом — нет."""
        self.playing()
        await self.m.refresh(self.g)
        self.s.sit(AWAY, STREAM)
        await self.s.settle(0.2)
        self.assertEqual(self.s.sent("PATCH", "/messages/"), [])
        self.s.sit(AWAY, CREATOR)
        self.assertTrue(await self.wait(lambda: self.s.sent("PATCH", "/messages/")))
        self.assertEqual((await self.m.panel_data(self.g))["ears"], 2)

    async def test_quick_press_does_not_wait_for_slow(self):
        fn = AsyncMock()
        livepanel.register("music", fn)
        for delay in (5, 0.01, 0.01, 5):
            livepanel.touch(self.s.bot, self.g, "music", delay=delay)
        await asyncio.sleep(0.1)
        fn.assert_awaited_once()


class NoRoom(MusicStand):
    room = None

    async def test_follows_the_music(self):
        """Канала музыки нет: панель там, где музыку включили, и всё равно одна."""
        await self.m.refresh(self.g)
        self.assertEqual(self.s.sent("POST", "/messages"), [])
        for cid, other in ((CHAT, ROOM), (ROOM, CHAT)):
            self.m.asked_in(self.g, self.g.get_channel(cid))
            await self.m.refresh(self.g)
            self.assertEqual((len(self.panels(cid)), len(self.panels(other))), (1, 0))
        self.m.player(self.g).room = None  # после перезапуска место помнит база
        self.assertEqual(self.m.panel_room(self.g).id, ROOM)
        self.m.asked_in(self.g, NS(id=1, guild=None))  # из лички панель не ставим
        self.assertEqual(self.m.panel_room(self.g).id, ROOM)


class Quiet(MusicStand):
    def inter(self, uid=HERE):
        i = MagicMock(guild=self.g, user=self.g.get_member(uid), channel=self.g.get_channel(CHAT), client=self.s.bot)
        i.response, i.followup, i.delete_original_response = AsyncMock(), AsyncMock(), AsyncMock()
        return i

    def told(self, i):
        return [c for m in (i.response.send_message, i.followup.send) for c in m.await_args_list]

    async def test_commands_are_private(self):
        """/играть, /радио и /музыка отвечают только нажавшему; в канал уходит одна панель."""
        i = self.inter()
        await self.mod.Music.play.callback(self.m, i, "кино")
        await self.mod.Music.play.callback(self.m, i, "сплин")
        await self.mod.Music.radio.callback(self.m, i, NS(value="DFM", name="DFM"), None)
        await self.mod.Music.m_queue.callback(self.m, i)
        await self.mod.Music.m_volume.callback(self.m, i, 40)
        self.assertEqual(len(self.told(i)), 5)
        self.assertTrue(all(c.kwargs.get("ephemeral") for c in self.told(i)), self.told(i))
        self.assertTrue(all(c.kwargs.get("ephemeral") for c in i.response.defer.await_args_list))
        self.assertTrue(await self.wait(self.panels))
        self.assertEqual([p for _, p, *_ in self.s.log if p.endswith(f"{CHAT}/messages")], [])
        self.assertEqual(len(self.s.sent("POST", f"/channels/{ROOM}/messages")), 1)

    async def test_nobody_in_voice(self):
        i = self.inter(AWAY)
        await self.mod.Music.play.callback(self.m, i, "кино")
        self.assertIn("Сначала зайди", self.told(i)[0].args[0])
        self.assertTrue(self.told(i)[0].kwargs["ephemeral"])

    async def test_failure_goes_to_the_asker(self):
        """Не включилось: просившему — скрыто; устарел скрытый ответ — строка в канал, которая исчезнет; автоплей — молча."""
        self.m.source.side_effect = RuntimeError("нет")
        i = self.inter()
        with self.assertLogs("family-bot.music", "WARNING"):
            await self.mod.Music.play.callback(self.m, i, "кино")
            self.assertIn("Не получилось включить", self.told(i)[-1].args[0])
            self.assertEqual(len(self.told(i)), 1)
            p = self.m.player(self.g)
            p.text = MagicMock(send=AsyncMock())
            for auto, stale, private, public in ((False, False, 2, 0), (False, True, 2, 1), (True, True, 2, 1)):
                t = self.track("Х", auto=auto)
                t.tell = self.m.whisper(i)
                p.queue.append(t)
                with patch.object(self.mod, "WHISPER_SEC", -1 if stale else 60), patch.object(self.m, "add_related", AsyncMock()):
                    await self.m.play_next(self.g)
                self.assertEqual((len(self.told(i)), p.text.send.await_count), (private, public))
        self.assertEqual(p.text.send.await_args.kwargs, {"delete_after": self.mod.FADE})

    async def test_buttons(self):
        """Нажали и вышло — ни слова, меняется панель; не вправе — причина только нажавшему."""
        p = self.playing("Пачка сигарет")
        await self.m.refresh(self.g)
        for button, check in (("toggle", lambda: self.vc.is_paused()), ("toggle", lambda: self.vc.is_playing()), ("louder", lambda: round(p.volume, 2) == 0.7),
                              ("quieter", lambda: round(p.volume, 2) == 0.6), ("loop", lambda: p.loop == "track"), ("auto", lambda: not self.m.autoplay_on(self.g))):
            n = len(self.s.replies)
            self.assertEqual(await self.s.click(HERE, f"music:{button}"), "", button)
            self.assertTrue(check(), button)
            self.assertEqual([r["type"] for r in self.s.replies[n:]], [6])
        n = len(self.s.replies)
        self.assertIn("Зайди в мой голосовой канал", await self.s.click(AWAY, "music:stop"))
        self.assertEqual(self.s.replies[-1]["flags"], 64)
        self.assertTrue(p.current)
        self.assertTrue(await self.wait(lambda: self.s.sent("PATCH", "/messages/")))
        self.assertEqual(len(self.panels()), 1)

    async def test_song_window(self):
        await self.m.refresh(self.g)
        await self.s.click(HERE, "music:add")
        self.assertEqual(self.s.windows[-1]["title"], "Включить песню")
        self.assertEqual(await self.s.submit(HERE, "кино"), "")  # нашлось — на панели, без слов
        self.assertTrue(await self.wait(lambda: self.vc.is_playing()))
        self.assertEqual(self.m.player(self.g).current.title, "кино")
        self.m.search.side_effect = self.mod.NotFound("пусто")
        await self.s.click(HERE, "music:add")
        self.assertIn("Не нашёл", await self.s.submit(HERE, "ывапролд"))

    async def test_radio_button(self):
        await self.m.refresh(self.g)
        await self.s.click(HERE, "music:radio")
        pick = next(c for r in self.s.replies[-1]["components"] for c in r["components"])
        await self.s.click(HERE, pick["custom_id"], ["DFM"])
        self.assertTrue(await self.wait(lambda: self.vc.is_playing()))
        self.assertEqual((self.m.player(self.g).current.title, self.m.player(self.g).current.radio), ("DFM", True))

    async def test_queue_button(self):
        p = self.playing("Первая", "Вторая", "Третья")
        await self.m.refresh(self.g)
        for title, value, left in (("следующим", 2, ["Третья", "Первая", "Вторая"]), ("Убрать", 1, ["Третья", "Вторая"])):
            await self.s.click(HERE, "music:queue")
            shown = self.s.replies[-1]
            self.assertEqual(shown["flags"], 64)
            pick = next(c for r in shown["components"] for c in r["components"] if title in c["placeholder"])
            await self.s.click(HERE, pick["custom_id"], [pick["options"][value]["value"]])
            self.assertEqual([t.title for t in p.queue], left)
        await self.s.click(AWAY, "music:queue")
        pick = self.s.replies[-1]["components"][0]["components"][0]
        self.assertIn("Зайди в мой", await self.s.click(AWAY, pick["custom_id"], [pick["options"][0]["value"]]))
        self.assertEqual(len(p.queue), 2)

    async def test_mic_button(self):
        jv = NS(listeners={}, switch=AsyncMock())
        await self.m.refresh(self.g)
        self.assertIn("не загружены", await self.s.click(HERE, "music:mic"))
        with patch.object(self.s.bot, "get_cog", {"Music": self.m, "Jarvis": jv}.get):
            await self.s.click(HERE, "music:mic")
        self.assertTrue(jv.switch.await_args.kwargs["button"])

    async def test_assistant_replies_fade_only_in_music_room(self):
        from cogs.assistant import Assistant
        a = Assistant.__new__(Assistant)
        a.bot, a.talk = self.s.bot, {}
        a.may, a.is_person = lambda *x: True, lambda *x: False
        self.playing("Пачка сигарет")
        for cid, want in ((ROOM, {"delete_after": 15}), (CHAT, {})):
            send, ctx = AsyncMock(), NS(author=self.g.get_member(HERE), channel=self.g.get_channel(cid), guild=self.g, content="")
            self.assertIn("Группа крови", await a.song(ctx, "что играет?", send))
            self.assertEqual({k: v for k, v in send.await_args.kwargs.items() if k != "content"}, want)
        self.assertEqual(self.m.panel_room(self.g).id, ROOM)
        for text in ("поставь выговор Пете", "дальше что по казне", "как дела"):
            self.assertIsNone(await a.song(ctx, text, send), text)
        ctx.author = self.g.get_member(AWAY)  # не слушает музыку: «дальше» — не о ней
        self.assertIsNone(await a.song(ctx, "дальше", send))

    async def test_called_into_voice_by_words(self):
        """«Швейцар, зайди в войс» в общем чате: одна строка, которая исчезнет, а подсказка — под кнопкой, только нажавшему."""
        from cogs.assistant import VOICE_FADE, Assistant
        from cogs.jarvis import HowToButton, Jarvis
        a = Assistant.__new__(Assistant)
        a.bot, a.talk = self.s.bot, {}
        a.lost, a.heavy, a.link_group = lambda g, x: [], lambda c, x: False, lambda c, r, p: (p, None)
        a.run = AsyncMock(return_value=["🎙 Слушаю команды в <#1>."])
        send, plan = AsyncMock(), [{"type": "listen"}]
        ctx = NS(author=self.g.get_member(HERE), channel=self.g.get_channel(CHAT), guild=self.g, content="")
        await a.proceed(ctx, "зайди в войс", a.brief(ctx, send, plan), plan, "Ладно, захожу.")
        kw = send.await_args.kwargs
        self.assertEqual((kw["content"], kw["delete_after"]), ("Ладно, захожу.\n-# 🎙 Слушаю команды в <#1>.", VOICE_FADE))
        self.assertEqual([c.custom_id for c in kw["view"].children], ["jv:howto"])
        jv = Jarvis.__new__(Jarvis)
        jv.bot = self.s.bot
        i = MagicMock(guild=self.g, response=AsyncMock(), client=MagicMock(get_cog=lambda n: jv))
        await HowToButton().callback(i)
        self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
        self.assertIn("Швейцар, выйди", i.response.send_message.await_args.args[0])
        for types, extra, want in ((["leave"], {}, VOICE_FADE), (["listen", "warn"], {}, None), (["listen"], {"dm": True}, None), (["listen"], {"voice": True}, None)):
            got = a.brief(NS(**{**vars(ctx), **extra}), send, [{"type": t} for t in types])
            self.assertEqual(got.keywords["delete_after"] if got is not send else None, want, types)

    async def test_chat_orders_go_to_ai_when_in_doubt(self):
        """«Включи антиспам» писали не о песне, а бот отвечал «сначала зайди в голосовой канал». В тишине и не из войса решает ИИ."""
        from cogs.assistant import Assistant
        a = Assistant.__new__(Assistant)
        a.bot, a.talk = self.s.bot, {}
        a.may, a.is_person = lambda *x: True, lambda *x: False
        send, ctx = AsyncMock(), NS(author=self.g.get_member(HERE), channel=self.g.get_channel(CHAT), guild=self.g, content="")
        self.assertIsNone(await a.song(ctx, "включи Кино", send))  # тишина, что это песня — не сказано
        self.assertIn("Кино", await a.song(ctx, "включи песню Кино", send))
        self.assertTrue(await self.wait(self.vc.is_playing))
        self.assertIn("Сплин", await a.song(ctx, "включи Сплин", send))  # музыка играет — понятно и так
        ctx.author = self.g.get_member(AWAY)  # не в войсе
        self.assertIsNone(await a.song(ctx, "включи песню Кино", send))

    async def test_person_or_song(self):
        """«Включи Никиту Иванова» — про человека; «включи Макса Коржа» — песня, хотя Макс в семье есть."""
        from cogs.assistant import Assistant
        a = Assistant.__new__(Assistant)
        a.bot = MagicMock()
        a.bot.db.gget.return_value = ""
        a.pool = lambda g: [NS(id=i, display_name=n, name=f"user{i}") for i, n in enumerate(("Никита Иванов [1]", "Макс Ульянов [2]", "Пётр Ульянов [3]"))]
        for what, want in (("Никиту Иванова", True), ("Макса", True), ("Макса Коржа", False), ("Кино", False), ("Группа крови на рукаве", False)):
            self.assertEqual(a.is_person(self.g, what), want, what)


class Player(MusicStand):
    async def test_play_now(self):
        """«включи X»: играет другое — X сразу, прежняя очередь остаётся за ней."""
        p = self.playing("Вторая")
        ok, said = await self.m.perform(self.g, self.g.get_member(HERE), "play", "кино")
        self.assertEqual((ok, "кино" in said), (True, True))
        self.assertTrue(await self.wait(lambda: p.current and p.current.title == "кино" and self.vc.is_playing()))
        self.assertEqual([t.title for t in p.queue], ["Вторая"])
        await self.m.perform(self.g, self.g.get_member(HERE), "queue", "сплин")
        self.assertEqual((p.current.title, [t.title for t in p.queue]), ("кино", ["Вторая", "сплин"]))
        with patch.object(self.m, "may_steer", return_value=False):  # управлять не вправе — следующей
            await self.m.perform(self.g, self.g.get_member(HERE), "play", "ария")
        self.assertEqual((p.current.title, p.queue[0].title), ("кино", "ария"))

    async def test_link_lost(self):
        """Связь пропала, пока включали, — говорим об этом один раз, а не «включаю»; трек остаётся в очереди."""
        i, p = MagicMock(guild=self.g, user=self.g.get_member(HERE), followup=AsyncMock()), self.m.player(self.g)

        async def source(g, t, v):
            self.vc.left = True
            return NS(volume=v, frames=0, still=False, cleanup=lambda: None)
        self.m.source.side_effect = source
        with patch.object(self.mod, "disnake", NS(ClientException=RuntimeError)), patch.object(self.mod.asyncio, "sleep", AsyncMock()), \
                self.assertLogs("family-bot.music", "WARNING"):
            self.assertFalse(await self.m.add(i, "кино"))
        self.assertEqual((i.followup.send.await_count, len(p.queue), p.current), (1, 1, None))
        self.assertIn("оборвалась", i.followup.send.await_args.args[0])

    async def test_play_now_while_loading(self):
        """Прежний трек ещё загружается — он не должен включиться вместо нового."""
        gate, p = asyncio.Event(), self.m.player(self.g)

        async def source(g, t, v):
            if t.title == "медленная":
                await gate.wait()
            return NS(volume=v, frames=0, still=False, cleanup=lambda: None)
        self.m.source.side_effect = source
        p.queue.append(self.track("медленная"))
        first = asyncio.create_task(self.m.play_next(self.g))
        await asyncio.sleep(0.02)
        ok, _ = await self.m.request(self.g, self.g.get_member(HERE), "кино", now=True)
        gate.set()
        await first
        self.assertEqual((ok, p.current.title, len(p.queue), self.vc.is_playing()), (True, "кино", 0, True))

    async def test_other_song(self):
        """«другую песню» при пустой очереди: подбираем похожую, прежняя играет, пока не нашли."""
        p = self.playing()

        async def found(g, t):
            self.assertTrue(self.vc.is_playing())
            p.queue.append(self.track("Похожая"))
            return True
        with patch.object(self.m, "add_related", found):
            self.assertTrue((await self.m.perform(self.g, self.g.get_member(HERE), "skip"))[0])
        self.assertTrue(await self.wait(lambda: p.current and p.current.title == "Похожая" and self.vc.is_playing()))
        with patch.object(self.m, "add_related", AsyncMock(return_value=False)):
            ok, said = await self.m.perform(self.g, self.g.get_member(HERE), "skip")
        self.assertEqual((ok, p.current.title, self.vc.is_playing()), (False, "Похожая", True))
        self.assertIn("не нашёл", said)

    async def test_ears_live_with_music(self):
        """Трек пошёл — слушатель команд включается вместе с ним; «стоп» — выключается, и бот выходит из войса."""
        jv = MagicMock(listeners={}, without_music=MagicMock(side_effect=lambda g: self.m.hold.pop(g.id, None)))
        with patch.object(self.s.bot, "get_cog", {"Music": self.m, "Jarvis": jv}.get):
            p = self.m.player(self.g)
            p.queue.append(self.track())
            await self.m.play_next(self.g)
            jv.with_music.assert_called_once_with(self.g, self.g.get_member(HERE))
            jv.without_music.assert_not_called()
            self.m.hold[GID] = CREATOR  # так держит бота в войсе слушатель
            ok, _ = await self.m.steer(self.g, self.g.get_member(HERE), "stop")
        jv.without_music.assert_called_once_with(self.g)
        self.assertEqual((ok, self.vc.left), (True, True))

    async def test_listens_until_it_leaves(self):
        """Песни кончились — команды слушаем и дальше; через пять минут тишины бот уходит, и слушатель, включённый музыкой, его не держит."""
        li = NS(auto=True, minutes=None, channel_id=CREATOR)
        jv = MagicMock(listeners={GID: li})
        jv.without_music.side_effect = lambda g: (jv.listeners.clear(), self.m.hold.pop(GID, None))
        self.m.hold[GID] = CREATOR
        with patch.object(self.s.bot, "get_cog", {"Music": self.m, "Jarvis": jv}.get), patch.object(self.m, "autoplay_on", return_value=False):
            p = self.playing()
            self.vc.stop()  # доиграла последняя
            self.assertTrue(await self.wait(lambda: p.current is None and p.leave_task))
            jv.without_music.assert_not_called()
            li.auto = False  # позвали слушать сами — остаёмся
            self.m.schedule_leave(self.g, 0.01)
            await asyncio.sleep(0.05)
            self.assertFalse(self.vc.left)
            li.auto = True
            self.m.schedule_leave(self.g, 0.01)
            self.assertTrue(await self.wait(lambda: self.vc.left))
        jv.without_music.assert_called_once()

    async def test_voice_stop_keeps_listening(self):
        """«Швейцар, стоп» голосом: музыка молчит, бот в войсе и слушает. Кнопка ⏹ — уходит, как раньше."""
        me, jv = self.g.get_member(HERE), MagicMock(listeners={GID: NS(auto=True, minutes=None)})
        jv.without_music.side_effect = lambda g: self.m.hold.pop(GID, None)
        self.m.hold[GID] = CREATOR
        with patch.object(self.s.bot, "get_cog", {"Music": self.m, "Jarvis": jv}.get):
            p = self.playing()
            await self.m.perform(self.g, me, "stop", tell=AsyncMock())
            self.assertEqual((self.vc.left, self.vc.is_playing(), p.current, p.leave_task is not None), (False, False, None, True))
            jv.without_music.assert_not_called()
            self.playing()
            await self.m.steer(self.g, me, "stop")
        self.assertTrue(self.vc.left)

    async def test_radio_by_words(self):
        for arg, title, radio in (("рекорд", "Радио Рекорд", True), ("тапок", "радио тапок", False)):
            ok, _ = await self.m.perform(self.g, self.g.get_member(HERE), "radio", arg)
            self.assertTrue(ok)
            self.assertTrue(await self.wait(lambda t=title: self.vc.is_playing() and self.m.player(self.g).current.title == t), title)
            self.assertEqual(self.m.player(self.g).current.radio, radio)

    async def test_speech_over_paused_music(self):
        """Музыка на паузе, бот ответил голосом — пауза осталась, а «продолжай» продолжает ту же песню."""
        class Src:
            volume, frames, still, over = 0.6, 7, False, None

            def say(self, path, loop):
                seen.append((path, vc.is_playing(), self.still))
                self.done = asyncio.Event()
                loop.call_later(0.02, self.done.set)
                return self.done

            def _finish(self):
                pass
        seen, vc, p = [], self.vc, self.playing()
        vc.source = src = Src()
        vc.pause()
        self.m.tts = AsyncMock(return_value="x.mp3")
        with patch.object(self.mod, "Overlay", Src):
            self.assertTrue(await self.m.announce(self.g, [CREATOR], text="Играет Кино."))
            self.assertEqual((seen, vc.is_paused(), src.still, vc.source is src), ([("x.mp3", False, True)], True, False, True))
            ok, _ = await self.m.steer(self.g, self.g.get_member(HERE), "resume")
        self.assertEqual((ok, vc.is_playing(), p.current.title), (True, True, "Группа крови"))

    async def test_new_song_goes_first_after_leftovers(self):
        """С прошлого раза в очереди осталась «Старая»: просили «Кино» — играет «Кино», а не «Старая» с ответом «включаю Кино»."""
        p, me = self.m.player(self.g), self.g.get_member(HERE)
        p.queue.extend((self.track("Старая"), self.mod.Track("Кино", "https://s.example/Кино", me)))
        ok, said = await self.m.perform(self.g, me, "play", "Кино")
        self.assertEqual((ok, "Кино" in said, p.current.title, [t.title for t in p.queue]), (True, True, "Кино", ["Старая"]))

    async def test_broken_playlist(self):
        """Четыре трека подряд не включились: остальные не копятся и следующей песне не мешают, а бот не сидит в войсе вечно."""
        p, me, good = self.m.player(self.g), self.g.get_member(HERE), self.m.source.side_effect
        self.m.source.side_effect = OSError("нет")
        p.queue.extend(self.track(f"Битый {i}", auto=False) for i in range(8))
        p.text = self.g.get_channel(ROOM)
        with self.assertLogs("family-bot.music", "WARNING"):
            await self.m.play_next(self.g)
        self.assertEqual((p.current, len(p.queue), p.leave_task is not None), (None, 0, True))
        self.assertIn("остальные (4) из очереди убрал", json.dumps(list(self.s.messages.values()), ensure_ascii=False))
        self.m.source.side_effect = good
        self.assertTrue((await self.m.perform(self.g, me, "play", "Кино"))[0])
        self.assertEqual(p.current.title, "Кино")

    async def test_radio_while_speaking(self):
        """Радио выбрали, пока бот говорит: он договаривает, и радио включается, а не остаётся молча в очереди."""
        me, talk = self.g.get_member(HERE), NS()
        self.vc.play(talk)
        self.m.speech = {GID: self.mod.Speech()}
        await self.m.tune(self.g, me, self.vc, "Радио Рекорд", "https://r.example/1")
        await asyncio.sleep(0.05)
        self.assertIs(self.vc.source, talk)
        self.assertTrue(self.vc.is_playing())
        self.m.speech = {}
        self.vc.stop()
        self.assertTrue(await self.wait(lambda: self.vc.source is not talk and self.vc.is_playing()))
        self.assertEqual(self.m.player(self.g).current.title, "Радио Рекорд")

    async def test_warning_is_not_cut_by_buttons(self):
        """Звучит «веду запись» или «слушаю команды» — ⏭ и ⏹ сработают сразу после, а не посреди предупреждения."""
        p, me = self.playing("Вторая"), self.g.get_member(HERE)
        src, self.m.speech = self.vc.source, {GID: self.mod.Speech(True)}
        self.assertTrue((await self.m.steer(self.g, me, "skip"))[0])
        await asyncio.sleep(0.25)
        self.assertIs(self.vc.source, src)
        self.assertTrue(self.vc.is_playing())
        self.m.speech = {}
        self.assertTrue(await self.wait(lambda: p.current.title == "Вторая" and self.vc.source is not src and self.vc.is_playing()))

    async def slow(self):
        """Песня «Кино», которую попросили и которая ещё грузится. → (задача просьбы, открыть)."""
        gate, good = asyncio.Event(), self.m.source.side_effect

        async def source(g, t, v):
            await gate.wait()
            return good(g, t, v)
        self.m.source.side_effect = source
        task = asyncio.create_task(self.m.perform(self.g, self.g.get_member(HERE), "play", "Кино"))
        self.assertTrue(await self.wait(lambda: self.m.player(self.g).loading))
        return task, gate.set

    async def test_cancelled_request_does_not_break_the_player(self):
        """Просили голосом, и слушателя выключили, пока песня грузилась: она всё равно включается, а не висит на панели молча."""
        task, ready = await self.slow()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        ready()
        self.assertTrue(await self.wait(self.vc.is_playing))
        self.assertEqual((self.m.player(self.g).current.title, self.m.player(self.g).starting), ("Кино", None))

    async def test_loading_song_keeps_the_bot(self):
        """Песня первого ещё грузится — второй из другого войса бота не уведёт."""
        task, ready = await self.slow()
        self.s.sit(AWAY, STREAM)
        vc, why = await self.m.enter(self.g, self.g.get_member(AWAY))
        self.assertIsNone(vc)
        self.assertIn("уже играю", why)
        ready()
        self.assertTrue((await task)[0])

    async def test_buttons_while_loading(self):
        """⏯ и ⏭, нажатые, пока песня грузится, не пропадают."""
        me, p = self.g.get_member(HERE), self.m.player(self.g)
        task, ready = await self.slow()
        self.assertEqual(await self.m.steer(self.g, me, "toggle"), (True, "⏸ Пауза"))
        self.assertEqual((await self.m.panel_data(self.g))["state"], "pause")
        ready()
        await task
        self.assertTrue(self.vc.is_paused())
        self.assertEqual(await self.m.steer(self.g, me, "toggle"), (True, "▶️ Продолжаю"))
        await self.m.steer(self.g, me, "stop")
        self.vc.left = False
        self.db.gset(GID, "music:autoplay", "0")
        task, ready = await self.slow()
        self.assertTrue((await self.m.steer(self.g, me, "skip"))[0])
        ready()
        await task
        self.assertTrue(await self.wait(lambda: p.current is None and not self.vc.is_playing()))
        self.assertEqual(await self.m.steer(self.g, me, "skip"), (False, "Сейчас ничего не играет."))

    async def test_pause_with_people_is_not_the_end(self):
        """Поставил на паузу, вышел и вернулся: бот не уходит и песню с очередью не стирает. Ушли все — уходит."""
        p, me = self.playing("Вторая"), self.g.get_member(HERE)
        await self.m.steer(self.g, me, "pause")
        for alone in (True, False):
            self.m.schedule_leave(self.g, 0.01, alone=alone)
            await asyncio.sleep(0.05)
            self.assertEqual((self.vc.left, p.current.title, len(p.queue)), (False, "Группа крови", 1), alone)
        with patch.object(self.m, "humans", return_value=[]):
            self.m.schedule_leave(self.g, 0.01, alone=True)
            self.assertTrue(await self.wait(lambda: self.vc.left))
        self.assertIsNone(p.current)

    async def test_song_changed_while_cover_loads(self):
        """Пока качали обложку, песню переключили: панель обновляется, а не падает с ошибкой в журнал."""
        p = self.playing()

        async def cover(url):
            p.began = None
        with patch.object(self.mod, "cover_of", cover):
            self.assertIsInstance((await self.m.panel_data(self.g))["started"], int)


class Cover(unittest.IsolatedAsyncioTestCase):
    async def test_through_net(self):
        """Обложку качаем только через core/net: с пределом размера и без внутренних адресов; большая — уменьшена, битая — None."""
        mod = importlib.import_module("cogs.music")
        out = io.BytesIO()
        Image.new("RGB", (1400, 1400), "red").save(out, "PNG")
        seen = []

        @asynccontextmanager
        async def page(session, url, **kw):
            seen.append(url)
            yield NS(status=200, url=url)
        with patch.object(mod, "_covers", type(mod._covers)()), patch.object(net, "open_public", page), \
                patch.object(net, "read_limited", AsyncMock(side_effect=[out.getvalue(), b"<html>", net.TooBig("велика")])) as read:
            data = await mod.cover_of("https://i.example/1.png")
            self.assertEqual(Image.open(io.BytesIO(data)).size, (500, 500))
            self.assertIs(await mod.cover_of("https://i.example/1.png"), data)  # второй раз не качаем
            self.assertIsNone(await mod.cover_of("https://i.example/2.png"))
            self.assertIsNone(await mod.cover_of("https://i.example/3.png"))
            self.assertIsNone(await mod.cover_of("file:///etc/passwd"))
        self.assertEqual((len(seen), read.await_args.args[1]), (3, 5_000_000))

    async def test_inside_is_closed(self):
        mod = importlib.import_module("cogs.music")
        with patch.object(mod, "_covers", type(mod._covers)()):
            self.assertIsNone(await mod.cover_of("http://127.0.0.1:26076/x.png"))


if __name__ == "__main__":
    unittest.main()
