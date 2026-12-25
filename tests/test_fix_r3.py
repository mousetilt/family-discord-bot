# -*- coding: utf-8 -*-
"""Остатки большого аудита: озвучка и плеер, база юриста, ретранслятор, вопросы в ЛС, вход на форум, рассылка по списку."""
import asyncio
import http.server
import importlib
import json
import socket
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import lawyer as lw
from core import people, uploads
from core.db import DB
from core.forum import ForumClient, LoginError, NotNow
from core.kb import FetchBlocked, LoginRequired
from tests.test_asks import Flow as AskFlow
from tests.test_fix_d3 import FakeForum, ForumBase
from tests.test_fix_d4 import JarvisCase, music_cog
from tests.test_music_panel import MusicStand
from tests.test_relay import Relay as RelayBase

NS = types.SimpleNamespace


def refused(status=403):
    return discord.HTTPException(MagicMock(status=status, reason="x"), "нет")


class Voice(unittest.IsolatedAsyncioTestCase):
    """С-159: длинная фраза не отключает хороший голос всем."""

    def setUp(self):
        self.M, self.m = music_cog()
        self.m.voice_chain = lambda g=None: ["dmitry"]
        self.google, d = [], tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)

        def gtts(text, **k):
            self.google.append(text)
            return NS(save=lambda path: Path(path).write_bytes(b"google"))
        self.stream = None
        test = self

        class Edge:
            def __init__(self, *a, **k):
                pass

            def stream(self):
                return test.stream()
        for p in (patch.dict("sys.modules", edge_tts=NS(Communicate=Edge), gtts=NS(gTTS=gtts)),
                  patch.object(self.M.tempfile, "gettempdir", return_value=d.name), patch.object(self.M, "VOICE_SEC", 0.1)):
            p.start()
            self.addCleanup(p.stop)

    async def test_long_phrase(self):
        async def slow():
            for _ in range(6):
                await asyncio.sleep(0.04)  # всего дольше VOICE_SEC, но звук идёт
                yield {"type": "audio", "data": b"x"}
        self.stream = slow
        self.assertEqual((await self.m.tts("Длинный текст " * 3)).read_bytes(), b"x" * 6)
        self.assertEqual((self.m.voice_down, self.google), ({}, []))

    async def test_stuck_phrase_is_not_everybodys_problem(self):
        async def stuck():
            yield {"type": "audio", "data": b"x"}
            await asyncio.sleep(30)
        self.stream = stuck
        await self.m.tts("Раз")
        self.assertEqual((self.m.voice_down, self.google), ({}, ["Раз"]))

    async def test_silent_service_and_cache(self):
        async def silent():
            await asyncio.sleep(30)
            yield
        self.stream = silent
        await self.m.tts("Раз")
        self.assertIn("*", self.m.voice_down)
        await self.m.tts("Раз")
        self.assertEqual(self.google, ["Раз"])  # второй раз — из кэша

        async def fine():
            yield {"type": "audio", "data": b"good"}
        self.stream = fine
        self.m.voice_down.clear()  # сервис ожил — говорит выбранный голос, а не сохранённый Google
        self.m.said.clear()  # и прошли те пару минут, что помним, чем сказали фразу
        self.assertEqual((await self.m.tts("Раз")).read_bytes(), b"good")


class Alarm(JarvisCase):
    async def alarm(self):
        self.music.voice_targets = lambda g, limit=3: [self.a, self.b]
        self.bot_log = self.music.bot.log = AsyncMock()
        inter = MagicMock(guild=self.g, user=self.boss, response=MagicMock(send_message=AsyncMock()),
                          followup=MagicMock(send=AsyncMock()))
        await self.M.Music.alarm_cmd.callback(self.music, inter, "налёт")
        return " ".join(c.args[0] for c in inter.followup.send.await_args_list)

    async def test_everything_worked(self):
        self.assertEqual(await self.alarm(), "")

    async def test_siren_without_words(self):
        """С-162: озвучка не ответила — «только сирена», а не молчаливый успех."""
        self.music.tts.side_effect = OSError("нет")
        self.assertIn("только сирена", await self.alarm())

    async def test_one_room_failed(self):
        """С-162: в один войс не попали — называем его."""
        real = self.music.go

        async def go(guild, ch):
            if ch.id == 20:
                raise OSError("нет связи")
            return await real(guild, ch)
        self.music.go = go
        said = await self.alarm()
        self.assertIn("<#20>", said)
        self.assertNotIn("<#10>", said)


class Duds(MusicStand):
    """С-163: сайт дал ссылку, но звука нет — повтор и автоплей не крутятся без конца."""

    def broken(self, frames=0):
        self.m.source = AsyncMock(side_effect=lambda g, t, v: NS(volume=v, frames=frames, ended=True, still=False, cleanup=lambda: None))
        real = self.vc.play

        def play(src, after=None):
            real(src, after=after)
            asyncio.get_running_loop().call_soon(self.vc.stop)  # поток тут же кончился
        self.vc.play = play
        self.m.player(self.g).text = self.g.get_channel(ROOM)

    def said(self):
        return json.dumps(list(self.s.messages.values()), ensure_ascii=False)

    async def test_repeat_stops(self):
        self.broken()
        p = self.m.player(self.g)
        p.loop = "track"
        p.queue.append(self.track())
        await self.m.play_next(self.g)
        self.assertTrue(await self.wait(lambda: p.current is None and not p.starting))
        await asyncio.sleep(0.2)
        self.assertEqual(self.m.source.await_count, 1)
        self.assertIn("не отдал звук", self.said())

    async def test_autoplay_stops(self):
        self.broken()
        p = self.m.player(self.g)

        async def related(guild, track):
            p.queue.append(self.track(f"Похожая {self.m.source.await_count}", auto=True))
        self.m.add_related = related
        p.queue.append(self.track("Первая", auto=True))
        await self.m.play_next(self.g)
        self.assertTrue(await self.wait(lambda: "Музыку остановил" in self.said()))
        self.assertEqual((self.m.source.await_count, p.current, p.duds), (3, None, 0))

    async def test_played_song_repeats(self):
        self.broken(frames=50 * 200)
        p = self.m.player(self.g)
        p.loop = "track"
        p.queue.append(self.track())
        await self.m.play_next(self.g)
        self.assertTrue(await self.wait(lambda: self.m.source.await_count > 3))
        p.reset()


ROOM = MusicStand.room


class Links(unittest.TestCase):
    def test_redirect_inside(self):
        """С-36: «своя ссылка» снаружи, а перенаправляет на внутренний адрес — не открываем."""
        yt = importlib.import_module("core.ytworker")
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(302 if self.path == "/go" else 200)
                self.send_header("Location", f"http://127.0.0.1:{srv.server_port}/secret")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        real = socket.getaddrinfo
        inner = yt.guarded(real)
        with patch.object(socket, "getaddrinfo", lambda host, *a, **k: real("127.0.0.1", *a, **k) if host == "radio.example"
                          else inner(host, *a, **k)), patch.dict("os.environ", {"no_proxy": "*"}):
            self.assertEqual(yt.handle({"op": "host", "q": f"http://radio.example:{srv.server_port}/ok"}), {})
            with self.assertRaisesRegex(yt.YtError, "внутренний"):
                yt.handle({"op": "host", "q": f"http://radio.example:{srv.server_port}/go"})
        self.assertEqual(hits, ["/ok", "/go"])


class LawReport(unittest.TestCase):
    """С-186: отчёт об изменениях базы влезает в предел Discord, а не вышло — уходит файлом."""

    def setUp(self):
        self.bot = MagicMock(db=DB(":memory:"))
        self.bot.embed = lambda t, d, c, g: discord.Embed(title=t, description=d)
        self.bot.is_home.return_value = False
        self.ch = self.bot.ch.return_value = MagicMock(send=AsyncMock())
        self.cog, self.g = lw.Lawyer(self.bot), MagicMock(id=5)
        for i in range(19):
            self.bot.db.q("INSERT INTO kb_changes(guild_id, doc_id, title, url, report, ts) VALUES(5,?,?,?,?,1)", i, "Закон " * 50,
                          f"https://f/threads/{i}/", "изменено " * 20)

    def left(self):
        return self.bot.db.one("SELECT COUNT(*) n FROM kb_changes WHERE posted=0")["n"]

    def test_fits(self):
        asyncio.run(self.cog.post_changes(self.g, force=True))
        kw = self.ch.send.await_args.kwargs
        self.assertLessEqual(len(kw["embed"]), 6000)
        self.assertIn("file", kw)
        self.assertEqual(self.left(), 0)

    def test_refused_goes_as_file(self):
        self.ch.send.side_effect = [refused(400), None]
        asyncio.run(self.cog.post_changes(self.g, force=True))
        self.assertIn("file", self.ch.send.await_args.kwargs)
        self.assertNotIn("embed", self.ch.send.await_args.kwargs)
        self.assertEqual(self.left(), 0)

    def test_no_rights_waits(self):
        self.ch.send.side_effect = refused(403)
        asyncio.run(self.cog.post_changes(self.g, force=True))
        self.assertEqual(self.left(), 19)


class LawRound(unittest.TestCase):
    def test_refused_document(self):
        """С-151, С-198: закрытый документ не держит остальные и не считается проверенным."""
        bot = MagicMock(db=DB(":memory:"))
        bot.is_home.return_value, bot.home_guilds = False, []
        cog, g = lw.Lawyer(bot), MagicMock(id=5)
        for n in ("закрыт", "гость", "целый"):
            bot.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) VALUES(5,?,?,'laws','Статья 1. Текст',?)",
                     n, "https://e.x/threads/1/", "2000-01-01")

        async def fetch(g, r, s, acct):
            if r["title"] == "целый":
                return "Статья 1. Текст"
            raise FetchBlocked(403) if r["title"] == "закрыт" else LoginRequired("вход")
        cog.fetch_for = fetch
        with patch.object(lw.asyncio, "sleep", AsyncMock()):
            asyncio.run(cog.auto_check(g))
        old = {r["title"] for r in bot.db.all("SELECT * FROM kb_docs WHERE updated_at='2000-01-01' AND next_try>0")}
        self.assertEqual(old, {"закрыт", "гость"})
        self.assertEqual(cog.due_docs(g, 10), [])


class RelayLost(RelayBase):
    def test_undelivered_draft_comes_again(self):
        """С-117: бот-команды закрыты — черновик не теряется, владелец узнаёт, потом приходит сам."""
        self.g.owner = MagicMock(spec=["send"], send=AsyncMock())
        self.g.name = "Семья"
        self.cmd.send.side_effect = refused()
        self.assertEqual([self.go() for _ in range(5)], ["lost"] * 5)
        self.assertEqual(self.g.owner.send.await_count, 1)
        self.assertEqual(self.ai.ask_json.await_count, 1)  # ИИ второй раз не зовём
        self.cmd.send.side_effect = None
        self.assertEqual([self.go(), self.go()], ["draft", "done"])

    def press(self):
        i = MagicMock(guild=self.g)
        i.response.defer, i.response.send_message, i.followup.send = AsyncMock(), AsyncMock(), AsyncMock()
        i.edit_original_response = AsyncMock()
        return i

    def test_no_news_channel_keeps_buttons(self):
        """С-117: публиковать некуда — кнопки и обложка остаются, вторая попытка удаётся."""
        self.go()
        self.db.q("UPDATE relay_posts SET cover='a.png'")
        with patch.object(uploads, "take_post", return_value=None) as take, patch.object(uploads, "drop_post") as drop:
            self.news.send.side_effect = refused()
            i = self.press()
            asyncio.run(self.cog.relay_decide(i, "pub", 77))
            i.edit_original_response.assert_not_awaited()
            self.assertIn("Не вышло", i.followup.send.await_args.args[0])
            self.assertTrue(take.call_args.kwargs["keep"])
            drop.assert_not_called()
            self.news.send.side_effect = None
            i = self.press()
            asyncio.run(self.cog.relay_decide(i, "pub", 77))
            i.edit_original_response.assert_awaited_once()
            drop.assert_called_once()
        self.assertEqual(self.row()["status"], "posted")

    def test_two_presses_one_news(self):
        """С-118: двое нажали «Опубликовать» почти одновременно — новость одна."""
        self.go()

        async def slow(**k):
            await asyncio.sleep(0.05)
        self.news.send.side_effect = slow
        a, b = self.press(), self.press()

        async def both():
            await asyncio.gather(self.cog.relay_decide(a, "pub", 77), self.cog.relay_decide(b, "pub", 77))
        asyncio.run(both())
        self.assertEqual(self.news.send.await_count, 1)
        self.assertIn("уже публикую", b.response.send_message.await_args.args[0])
        self.assertEqual(self.cog._relay_busy, set())


class Again(AskFlow):
    def test_same_answer_once(self):
        """М-46: то же «Да» ещё раз — автору второе письмо не идёт, а «Нет» после «Да» — идёт."""
        with patch("asyncio.sleep", AsyncMock()):
            asyncio.run(self.cog.send(self.guild, self.people[1], "Готовы?", [self.people[2]]))
        self.people[1].send.reset_mock()
        for ans, why in (("yes", None), ("yes", None), ("yes", None), ("no", "занят"), ("no", "занят")):
            asyncio.run(self.cog.answer(self.inter(2), 1, ans, why))
        self.assertEqual(self.people[1].send.await_count, 2)


class Reply:
    def __init__(self, status, text):
        self.status, self.body, self.url = status, text, "https://forum.russia.online/login/login"

    async def text(self, errors=None):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class SignIn(ForumBase):
    """С-136: форум лежит — это не «неверный пароль»."""

    def login(self, status, body, page='<input name="_xfToken" value="t">'):
        cl = ForumClient("a", "b")
        cl._pause, cl._open = AsyncMock(), lambda: None
        cl.session = MagicMock(post=lambda *a, **k: Reply(status, body))
        with patch("core.forum._get", AsyncMock(return_value=page)):
            asyncio.run(cl.sign_in())

    def test_reasons(self):
        for status, body, err in ((502, "<h1>Bad gateway</h1>", NotNow), (429, "", FetchBlocked), (200, "Технические работы", NotNow),
                                  (200, '<div class="blockMessage--error">Неверный пароль</div>', LoginError)):
            with self.subTest(status=status, body=body), self.assertRaises(err):
                self.login(status, body)
        with self.assertRaises(NotNow):
            self.login(200, "", page="техработы")
        self.assertFalse(issubclass(NotNow, LoginError))

    def check(self, client):
        self.fw.client, self.fw.creds, self.fw.alert = lambda g, c: client, lambda g: ("a", "b"), AsyncMock()
        return asyncio.run(self.fw.check(self.g, manual=True))

    def test_monitor_goes_on(self):
        down = FakeForum()
        down.forum_page = AsyncMock(side_effect=NotNow("техработы"))
        self.check(down)
        self.assertIsNone(self.db.gget(5, "forum:auth_fail"))
        self.fw.alert.assert_not_awaited()

    def test_good_manual_check_turns_it_on(self):
        self.db.gset(5, "forum:auth_fail", "неверный пароль")
        self.check(FakeForum())
        self.assertIsNone(self.db.gget(5, "forum:auth_fail"))


class Everyone(unittest.TestCase):
    """С-218: «Написать им в ЛС» и «Упомянуть» — всем найденным, а не первым сорока."""

    def setUp(self):
        self.men = {i: MagicMock(id=i, bot=False, send=AsyncMock()) for i in range(1, 71)}
        self.jobs = []
        self.inter = MagicMock()
        self.inter.guild.get_member = self.men.get
        self.inter.client.brand = lambda g, t: t
        self.inter.client.spawn = lambda c, name=None: self.jobs.append(c)
        self.inter.user = MagicMock(send=AsyncMock(), display_name="Глава")
        self.inter.response.send_message = AsyncMock()
        self.inter.followup.send = AsyncMock()

    def test_mail(self):
        self.men[70].send.side_effect = refused()
        self.men[70].display_name = "Коля"

        async def go():
            w = people.MassDM(people.PeopleView(1, list(self.men)))
            w.text._value = "Сдайте взнос"
            await w.on_submit(self.inter)
            self.assertIn("70 чел.", self.inter.response.send_message.await_args.args[0])
            with patch("asyncio.sleep", AsyncMock()):
                await self.jobs[0]
        asyncio.run(go())
        self.assertTrue(all(m.send.await_count == 1 for m in self.men.values()))
        said = self.inter.user.send.await_args.args[0]
        self.assertIn("69 из 70", said)
        self.assertIn("Коля", said)

    def test_ping(self):
        async def go():
            v = people.PeopleView(1, list(self.men))
            await v.ping.callback(self.inter)
        asyncio.run(go())
        text = self.inter.response.send_message.await_args.args[0] + self.inter.followup.send.await_args.args[0]
        self.assertEqual(text.count("<@"), 70)


# у заготовок есть свои тесты — здесь они второй раз не нужны
for _cls, _base in ((RelayLost, RelayBase), (Again, AskFlow)):
    for _name in [n for n in vars(_base) if n.startswith("test_")]:
        setattr(_cls, _name, None)
del RelayBase, AskFlow, JarvisCase, MusicStand, ForumBase, _cls, _base

if __name__ == "__main__":
    unittest.main()
