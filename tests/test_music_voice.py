# -*- coding: utf-8 -*-
"""Музыка голосом: «Швейцар, пауза», «другую песню», «включи Кино» — сразу, без ИИ, а со слухом на месте (Vosk) — и без Whisper."""
import array
import asyncio
import hashlib
import io
import pathlib
import platform
import re
import sys
import tempfile
import unittest
import zipfile
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from core import earsworker, family, localears, musicwords
from core.musicwords import parse
from tests.test_fix_d4 import NS, JarvisCase, Man


class Words(unittest.TestCase):
    def test_commands(self):
        for want, phrases in {
            ("pause", ""): ("Пауза.", "ну поставь на паузу, пожалуйста", "поставь музыку на паузу"),
            ("resume", ""): ("продолжай", "Продолжай играть", "играй дальше", "сними с паузы", "включи музыку"),
            ("skip", ""): ("следующая", "другую песню", "включи другую песню", "включи другую", "переключи", "дальше", "скип", "смени трек"),
            ("louder", ""): ("громче", "сделай чуть погромче"), ("quieter", ""): ("тише", "сделай музыку тише"),
            ("volume", "40"): ("громкость 40", "громкость на сорок процентов"), ("volume", "150"): ("громкость 900",),
            ("loop", "track"): ("повтори эту песню", "на повтор", "поставь эту песню на повтор"), ("loop", "off"): ("убери повтор",),
            ("shuffle", ""): ("перемешай", "перемешай очередь"), ("now", ""): ("что играет?", "что за песня", "как называется эта песня"),
            ("stop", ""): ("выключи музыку", "стоп музыка", "стоп", "хватит"),
            ("play", "Кино"): ("включи Кино", "поставь песню группы Кино", "Вруби нам, пожалуйста, Кино", "включи там Кино"),
            ("play", "Свет"): ("включи песню Свет",), ("play", "https://soundcloud.com/a/b"): ("включи https://soundcloud.com/a/b",),
            ("queue", "Макс Корж"): ("добавь Макс Корж в очередь", "поставь в очередь Макс Корж", "поставь следующей Макс Корж"),
            ("radio", "рекорд"): ("радио рекорд", "включи радио рекорд"), ("radio", "русское"): ("включи русское радио",), ("radio", ""): ("включи радио",),
        }.items():
            for p in phrases:
                self.assertEqual(parse(p), want, p)

    def test_not_music(self):
        for p in ("включи свет", "выключи Вову", "поставь на паузу сбор", "поставь выговор", "поставь выговор Пете", "дальше что по казне", "включи запись собрания",
                  "включи меня в список", "поставь Васю рекрутёром", "поставь сбор на 8", "повтори", "тише едешь", "следующий сбор когда", "кто играет в рп",
                  "что играет роль в деле", "включи что-нибудь", "включи Кино и перенеси всех в балкон", "поставь 500к в казну", "как дела", ""):
            self.assertIsNone(parse(p), p)

    def test_bot_features_are_not_songs(self):
        """«Включи модерацию» искало песню «Модерация». Дела семьи и бота решает ИИ — и когда играет музыка, и в тишине."""
        for p in ("включи модерацию", "включи квиз", "включи ретранслятор", "включи экзамен", "включи проверку ников", "включи защиту от рейда",
                  "включи обновление", "включи Диму в распределение", "поставь пароль", "поставь цвет красный", "поставь Диме майора",
                  "поставь Ивану зарплату 50к", "поставь ставку 30к", "поставь щит", "радио молчит", "радио не работает"):
            for live in (True, False):
                self.assertIsNone(parse(p, live), (p, live))
        for p in ("включи антиспам", "включи приветствие новичков", "включи список должников", "включи дело Петрова", "включи юриста", "включи набор",
                  "включи рассылку", "включи правила", "поставь Васе условку", "поставь неактив Петрову", "поставь Диме неуд", "добавь музыку"):
            self.assertIsNone(parse(p, True), p)
        for title in (re.sub(r"[^\w\s]", " ", v[0]).strip().lower() for k, v in family.MODULES.items() if k != "music"):
            self.assertIsNone(parse(f"включи {title}", True), f"новый модуль — допиши его название в musicwords._OTHER: {title}")
        self.assertIsNone(parse("включи Сплин", False, strict=True))  # в чате и в тишине решает ИИ
        self.assertEqual(parse("включи песню Сплин", False, strict=True), ("play", "Сплин"))
        self.assertEqual(parse("поставь Сплин", True), ("play", "Сплин"))
        self.assertIsNone(parse("поставь Сплин", False))  # в тишине «поставь …» слишком многозначно
        self.assertEqual(parse("поставь песню Сплин", False), ("play", "Сплин"))
        self.assertEqual(parse("радио рекорд", False), ("radio", "рекорд"))

    def test_short_words_need_music(self):
        """В тишине «дальше», «тише», «стоп» — не о музыке; а «выключи музыку» и «включи Кино» понятны всегда."""
        for p in ("пауза", "дальше", "тише", "стоп", "хватит", "следующая", "громкость 40", "продолжай", "включи музыку"):
            self.assertIsNotNone(parse(p, True), p)
            self.assertIsNone(parse(p, False), p)
        for p in ("выключи музыку", "что играет", "следующий трек", "включи Кино"):
            self.assertIsNotNone(parse(p, False), p)

    def test_rights_exist(self):
        from cogs.assistant import LABEL, PERMS
        for action, right in musicwords.RIGHTS.items():
            self.assertIn(right, PERMS, action)
            self.assertIn(right, LABEL, action)

    def test_station(self):
        from core import config
        for said, want in (("рекорд", "Радио Рекорд"), ("европу плюс", "Европа Плюс"), ("ретро", "Ретро FM"), ("рекорд фонк", "Record Phonk"), ("тапок", None)):
            self.assertEqual(musicwords.station(said, config.RADIO), want, said)


class Base(JarvisCase):
    """Слушатель стоит в войсе, музыка играет; выполнение подменено — смотрим, что поняли и что сказали."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.men[2] = Man(2, self.a)
        self.feature = {"voice:music": True}
        self.bot.feature = lambda g, k: self.feature.get(k, True)
        self.asst.may, self.asst.is_person = (lambda *a: True), (lambda *a: False)
        self.asst.handle = AsyncMock(return_value="ответ ИИ")
        self.state, self.paused = "play", False
        self.vc.is_playing, self.vc.is_paused = (lambda: self.state == "play"), (lambda: self.state == "pause")
        self.p = self.music.player(self.g)
        self.p.current = NS(title="Группа крови", artist="Кино", radio=False)
        self.music.perform = AsyncMock(return_value=(True, "Готово"))
        self.music.update_panel = AsyncMock()
        self.whisper = []
        self.jv.say = AsyncMock(return_value=True)

    def hears(self, text, delay=0):
        async def tr(guild, pcm, low=False, wait=False):
            self.whisper.append(text)
            return text
        self.jv.transcribe = tr

    async def say(self, li, text, uid=1, pcm=b"\0" * 1000):
        self.hears(text)
        await li.phrase(uid, pcm)

    def did(self):
        return [c.args[2:] for c in self.music.perform.await_args_list]


class Voice(Base):
    async def test_without_ai_and_silent(self):
        li = self.listen()
        for text, want in (("Швейцар, пауза.", ("pause", "")), ("Швейцар, продолжай играть", ("resume", "")), ("Швейцар, включи другую песню", ("skip", "")),
                           ("Швейцар, включи там Кино", ("play", "Кино")), ("Швейцар, стоп", ("stop", "")), ("Включи Сплин, швейцар", ("play", "Сплин"))):
            await self.say(li, text)
            self.assertEqual(self.did()[-1], want, text)
        self.asst.handle.assert_not_awaited()
        self.jv.say.assert_not_awaited()  # удачу видно (и слышно) и так

    async def test_speaks_only_when_needed(self):
        li = self.listen()
        for res, text, want in (((False, "Не нашёл: ыыы"), "Швейцар, включи ыыы", "Не нашёл: ыыы"), ((True, "Играет: **Группа крови** — Кино"), "Швейцар, что играет?",
                                                                                                  "Играет: Группа крови — Кино"),
                                ((False, "🔴 Я сейчас записываю собрание в <#20> — позже."), "Швейцар, включи Кино", "Я сейчас записываю собрание в 20 — позже.")):
            self.music.perform.return_value = res
            await self.say(li, text)
            self.assertEqual(self.jv.say.await_args.args[1], want)

    async def test_executes_without_a_word(self):
        """Музыка играет: сделал — молчит, спросили — отвечает, не вышло — говорит почему. Без музыки — как раньше."""
        li = self.listen()

        def handle(said, ran):
            async def go(ctx, cmd, send):
                ctx.ran = ran
                return said
            self.asst.handle = go
        for said, ran, want in (("Перенёс всех, шеф!", True, None), ("", True, None), ("", False, None), ("❌ Нет такого войса.", True, "Нет такого войса."),
                                ("Сейчас плюс пять.", False, "Сейчас плюс пять.")):
            handle(said, ran)
            self.jv.say.reset_mock()
            await self.say(li, "Швейцар, сделай что-то по делу")
            self.assertEqual([c.args[1] for c in self.jv.say.await_args_list], [want] if want else [], said)
        self.p.current, self.p.starting = None, object()  # песня ещё грузится — «включаю…» тоже не говорим
        handle("Включаю Кино, шеф!", True)
        self.jv.say.reset_mock()
        await self.say(li, "Швейцар, сделай что-то по делу")
        self.jv.say.assert_not_awaited()
        self.p.starting = None  # тишина
        handle("Перенёс всех, шеф!", True)
        await self.say(li, "Швейцар, сделай что-то по делу")
        self.assertEqual(self.jv.say.await_args.args[1], "Перенёс всех, шеф!")

    async def test_confirmed_action(self):
        """«Швейцар, да»: сделано — поверх музыки молчим; не вышло — говорим почему, а не «готово»."""
        li, ctx = self.listen(), NS(author=self.boss)
        for res, want in ((["✅ Мут выдан"], None), (["❌ Нет прав на мут"], "Нет прав на мут")):
            self.asst.run = AsyncMock(return_value=res)
            li.pending = ([{"type": "mute"}], ctx, self.J.time.monotonic())
            self.jv.say.reset_mock()
            await self.say(li, "Швейцар, да")
            self.assertEqual([c.args[1] for c in self.jv.say.await_args_list], [want] if want else [])

    async def test_the_rest_goes_to_ai(self):
        li = self.listen()
        self.asst.is_person = lambda g, what: what == "Вову"
        for n, text in enumerate(("Швейцар, поставь выговор Пете", "Швейцар, дальше что по казне", "Швейцар, включи Вову"), 1):
            await self.say(li, text)
            self.assertEqual(self.asst.handle.await_count, n, text)
        self.state = ""  # музыки нет: «дальше» — не о ней
        await self.say(li, "Швейцар, дальше")
        self.assertEqual(self.asst.handle.await_count, 4)
        self.state, self.feature["voice:music"] = "play", False  # семья выключила команды музыки голосом
        await self.say(li, "Швейцар, пауза")
        self.assertEqual((self.asst.handle.await_count, self.did()), (5, []))

    async def test_no_name_no_command(self):
        li = self.listen()
        await self.say(li, "пауза", uid=2)
        self.assertEqual(self.did(), [])

    async def test_stop_hushes_speech_first(self):
        """«Швейцар, стоп»: бот говорит — замолчать, а музыка играет дальше; молчит — остановить музыку."""
        li = self.listen()
        li.talk = self.J.Talk(1)
        self.music.hush = MagicMock(return_value=True)
        await self.say(li, "Швейцар, стоп")
        self.music.hush.assert_called()
        self.assertEqual(self.did(), [])
        li.talk = None
        await self.say(li, "Швейцар, стоп")
        self.assertEqual(self.did(), [("stop", "")])

    async def test_cancel_while_searching(self):
        """«не надо», пока ищем песню, — не включаем."""
        li, seen = self.listen(), []

        async def perform(g, m, action, arg, channel, tell, cancelled):
            await li.reply(1, "не надо")
            seen.append(cancelled())
            return False, ""
        self.music.perform = perform
        await self.say(li, "Швейцар, включи Кино")
        self.assertEqual(seen, [True])
        self.jv.say.assert_not_awaited()


class FakeEars:
    """Слух на месте: «слышит» то, что положили в text."""
    installed = True

    def __init__(self):
        self.text, self.words, self.heard, self.size, self.ready, self.missing, self.free = "", (), 0, 0, True, (), None

    def hear(self, pcm, words=None):
        if words is None:  # свободная речь
            return self.free
        self.heard, self.size, self.words = self.heard + 1, len(pcm), words
        return self.text

    def close(self):
        self.ready = False


# помощник без Vosk: отвечает по тому же протоколу, а что именно — решает первое слово словаря
FAKE_WORKER = """
import json, os, struct, sys, time
src = sys.stdin.buffer
while True:
    head = src.read(8)
    if len(head) < 8:
        break
    n, m = struct.unpack("<II", head)
    words, pcm = json.loads(src.read(n)), src.read(m)
    if words is None:
        print(json.dumps({"text": "швейцер включи макса коржа", "miss": None}), flush=True)
        continue
    if "умри" in words:
        os._exit(3)
    if "спи" in words:
        time.sleep(30)
    print(json.dumps({"text": "швейцар пауза", "rest": 0.5 if "ещё" in words else 0, "miss": [w for w in words if w == "легасов"], "pid": os.getpid(),
                      "token": os.environ.get("DISCORD_TOKEN")}), flush=True)
"""


class Ears(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.home = pathlib.Path(d.name) / "ears"
        p = patch.object(localears, "_memory", return_value=None)
        self.memory = p.start()
        self.addCleanup(p.stop)

    def ears(self):
        (self.home / "model" / "am").mkdir(parents=True)
        (self.home / "lib").mkdir()
        (self.home / "lib" / "libvosk.so").write_bytes(b"x")
        fake = self.home / "fake.py"
        fake.write_text(FAKE_WORKER, encoding="utf-8")
        e = localears.Ears(self.home)
        e.command = lambda: [sys.executable, "-I", "-u", str(fake)]
        self.answers, ask = [], e._ask
        e._ask = lambda w, s: self.answers.append(ask(w, s)) or self.answers[-1]
        self.addCleanup(e.close)
        return e

    def test_not_installed(self):
        """Библиотеки или модели нет — слух на месте не включается, слушаем как раньше."""
        e = localears.Ears(self.home)
        self.assertFalse(e.ready)
        self.assertIsNone(e.hear(b"\0" * 1200, ["пауза"]))

    def test_one_worker(self):
        e = self.ears()
        self.assertEqual(e.hear(b"\1\0" * 60000, ["швейцар", "пауза"]), "швейцар пауза")
        self.assertEqual(e.hear(b"\1\0" * 60000, ["швейцар", "ещё"]), "швейцар пауза [unk]")  # в фразе было что-то ещё
        e.hear(b"\1\0" * 600, ["легасов"])
        self.assertEqual((len({a[1]["pid"] for a in self.answers}), e.missing, e.state()["phrases"]), (1, ("легасов",), 3))
        self.assertEqual({a[1]["token"] for a in self.answers}, {None})  # ключей бота помощник не видит
        self.assertEqual((e.hear(b"\1\0" * 60000), e.missing), ("швейцер включи макса коржа", ("легасов",)))  # свободная речь тем же помощником

    def test_crash_is_not_ours(self):
        """Помощник упал — бот жив: следующая фраза запускает нового. Три раза подряд — больше не пробуем."""
        e = self.ears()
        with self.assertLogs("family-bot.ears", "WARNING"):
            self.assertIsNone(e.hear(b"\0" * 1200, ["умри"]))
        self.assertEqual(e.hear(b"\0" * 1200, ["пауза"]), "швейцар пауза")
        with self.assertLogs("family-bot.ears", "ERROR"):
            for _ in range(localears.FAILS):
                self.assertIsNone(e.hear(b"\0" * 1200, ["умри"]))
        self.assertFalse(e.ready)

    def test_hung(self):
        e = self.ears()
        e.hear(b"\0" * 1200, ["пауза"])
        with patch.object(localears, "PHRASE_SEC", 0.2), self.assertLogs("family-bot.ears", "WARNING"):
            self.assertIsNone(e.hear(b"\0" * 1200, ["спи"]))
        self.assertEqual(e.hear(b"\0" * 1200, ["пауза"]), "швейцар пауза")

    def test_no_memory_or_slow(self):
        """Хостинг не тянет — выключаемся сами и слушаем как раньше."""
        e = self.ears()
        self.memory.return_value = 100
        with self.assertLogs("family-bot.ears", "WARNING"):
            self.assertIsNone(e.hear(b"\0" * 1200, ["пауза"]))
        self.assertIn("памяти", e.off)
        self.memory.return_value, e.off = None, ""
        with patch.object(localears, "SLOW", -1), self.assertLogs("family-bot.ears", "WARNING"):
            for _ in range(localears.SLOW_AFTER + 1):
                e.hear(b"\0" * 192000, ["пауза"])
        self.assertIn("не успевает", e.off)

    def test_sound(self):
        self.assertEqual(localears.mono16k(b"\x0a\x00" * 12), b"\x0a\x00" * 2)

    def test_unexplained_speech(self):
        """«Включи песню» и ещё 0,6 с речи — это не «включи песню». Тишина и ровный шум — не речь."""
        def tone(sec, level):
            return array.array("h", (level if i // 40 % 2 else -level for i in range(int(16000 * sec)))).tobytes()
        pcm = tone(0.5, 6000) + tone(0.6, 40) + tone(0.6, 6000) + tone(0.4, 40)
        first, second = {"word": "включи", "start": 0.0, "end": 0.5}, {"word": "песню", "start": 1.1, "end": 1.7}
        self.assertGreater(earsworker.unexplained(pcm, [first]), 0.4)
        self.assertGreater(earsworker.unexplained(pcm, [first, {**second, "word": "[unk]"}]), 0.4)
        self.assertEqual(earsworker.unexplained(pcm, [first, second]), 0)
        self.assertEqual(earsworker.unexplained(pcm, [{**w, "start": w["start"] + 7, "end": w["end"] + 7} for w in (first, second)], 7), 0)
        self.assertEqual(earsworker.unexplained(tone(0.02, 40), []), 0)


class Install(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = pathlib.Path(d.name) / "ears"
        self.files = {"https://a.example/lib.whl": self.pack({"vosk/libvosk.so": b"lib", "vosk/__init__.py": b"import os", "vosk/libgcc.dll": b"dll"}),
                      "https://b.example/m.zip": self.pack({"m-0.22/am/final.mdl": b"model", "m-0.22/README": b"r"})}

    @staticmethod
    def pack(files):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        return b.getvalue()

    async def install(self, spoil=None, memory=None):
        what = [(u, hashlib.sha256(b).hexdigest(), len(b)) for u, b in self.files.items()]
        if spoil:
            self.files[spoil] = self.files[spoil][:-1] + b"!"

        @asynccontextmanager
        async def session(**_):
            yield None

        @asynccontextmanager
        async def get(_s, url):
            async def parts(_n):
                yield self.files[url]
            yield NS(status=200, content=NS(iter_chunked=parts))
        e = localears.Ears(self.home)
        with patch.object(localears.net, "public_session", session), patch.object(localears.net, "open_public", get), \
                patch.object(localears, "LIBS", {(sys.platform, platform.machine()): what[0]}), patch.object(localears, "MODEL", what[1]), \
                patch.object(localears, "_memory", return_value=memory):
            return e, await e.install()

    async def test_puts_only_what_is_needed(self):
        e, ok = await self.install()
        have = sorted(p.relative_to(self.home).as_posix() for p in self.home.rglob("*") if p.is_file())
        self.assertEqual((ok, e.ready, have), (True, True, ["lib/libgcc.dll", "lib/libvosk.so", "model/README", "model/am/final.mdl"]))
        self.assertFalse(self.home.with_name("ears.tmp").exists())

    async def test_changed_file_is_refused(self):
        """Файл на сайте подменили или он скачался битым — не берём, следов не оставляем."""
        for spoil in list(self.files):
            with self.assertLogs("family-bot.ears", "WARNING") as log:
                e, ok = await self.install(spoil=spoil)
            self.assertEqual((ok, self.home.exists(), self.home.with_name("ears.tmp").exists()), (False, False, False))
            self.assertIn("не тот", log.output[0])

    async def test_archive_cannot_escape(self):
        self.files["https://b.example/m.zip"] = self.pack({"m-0.22/am/x": b"1", "m-0.22/../../../evil.txt": b"!"})
        with self.assertLogs("family-bot.ears", "WARNING"):
            _, ok = await self.install()
        self.assertEqual((ok, (self.home.parent / "evil.txt").exists()), (False, False))

    async def test_little_memory(self):
        with self.assertLogs("family-bot.ears", "WARNING"):
            self.assertFalse((await self.install(memory=200))[1])


class Local(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.v = self.jv.ears = FakeEars()
        self.a.edit = AsyncMock()

    async def local(self, li, text, whisper="—", uid=1):
        """Что услышал слух на месте; whisper — что ответил бы Groq. → сколько раз его спросили."""
        self.v.text, n = text, len(self.whisper)
        await self.say(li, whisper, uid)
        return len(self.whisper) - n

    async def test_whisper_only_when_called(self):
        li = self.listen()
        self.assertEqual(await self.local(li, "[unk]"), 0)  # люди говорят между собой
        self.assertEqual(await self.local(li, "[unk] пауза [unk]", uid=2), 0)
        self.assertEqual(self.did(), [])
        self.assertEqual(await self.local(li, "швейцар пауза"), 0)  # поняли сами
        self.assertEqual(self.did(), [("pause", "")])
        self.assertEqual(await self.local(li, "швейцар включи [unk]", "Швейцар, включи Кино"), 1)
        self.assertEqual(self.did()[-1], ("play", "Кино"))
        self.assertEqual(await self.local(li, "швейцар [unk]", "Швейцар, который час"), 1)
        self.asst.handle.assert_awaited_once()

    async def test_name_then_command(self):
        """Позвали одним именем — следующая фраза этого человека без имени тоже наша."""
        li = self.listen()
        self.assertEqual(await self.local(li, "швейцар"), 0)
        self.jv.say.assert_not_awaited()  # играет музыка — никаких «чего тебе»
        self.assertEqual(await self.local(li, "дальше"), 0)
        self.assertEqual(self.did(), [("skip", "")])

    async def test_own_name(self):
        self.g.me = NS(nick="Валерий")
        self.bot.family = lambda g: {}
        li = self.listen()
        self.assertEqual(await self.local(li, "валера громче"), 0)
        self.assertEqual(self.did(), [("louder", "")])
        self.assertIn("валера", self.v.words)

    async def test_ears_broke_while_listening_by_itself(self):
        """Включился сам вместе с музыкой, а свой слух отказал: разговоры в Groq не уходят, слушать перестаём. Позвали нарочно — слушает Whisper."""
        self.bot.loop = asyncio.get_running_loop()
        li = self.listen()
        li.auto, self.v.text = True, None
        self.hears("просто разговор")
        await li.phrase(2, b"\0" * 1000)  # помощник споткнулся на одной фразе
        self.assertEqual((self.whisper, self.jv.listeners.get(5)), ([], li))
        self.v.ready = False
        await li.phrase(2, b"\0" * 1000)
        self.assertTrue(await self.until(lambda: 5 not in self.jv.listeners))
        self.assertEqual(self.whisper, [])
        li = self.listen()
        await li.phrase(1, b"\0" * 1000)
        self.assertEqual(self.whisper, ["просто разговор"])

    async def test_groq_ran_out(self):
        """Лимит Groq на сегодня кончился (25.12 бот писал об этом в чат и глох): просьбу дослушиваем сами, в чат ни слова."""
        self.a.send = AsyncMock()
        self.jv._whisper, self.jv.whisper_key = AsyncMock(return_value=None), lambda g: "k"
        li, loud = self.listen(), array.array("h", (6000 if i // 80 % 2 else -6000 for i in range(96000))).tobytes()
        self.v.text, self.v.free = "швейцар включи [unk]", "швейцер включи макса коржа"
        with patch.object(self.J, "MIN_VOICED", 0):
            await li.phrase(1, loud)
            self.assertEqual(self.did(), [("play", "макса коржа")])
            self.jv.whisper_key = lambda g: None  # ключа нет вовсе — тоже слышим
            await li.phrase(1, loud)
        self.assertEqual((len(self.did()), self.jv._whisper.await_count), (2, 1))
        await self.jv.limit_say(self.g, "full")
        self.a.send.assert_not_awaited()
        self.assertEqual(self.jv.enough_for(self.g), "")
        self.v.ready = False  # своего слуха нет — предупреждаем, как раньше
        self.jv.whisper_key = lambda g: "k"
        await self.jv.limit_say(self.g, "full")
        self.a.send.assert_awaited_once()

    async def test_meeting_and_question_need_every_word(self):
        """Собрание и ответ на вопрос распознаём целиком — через Whisper."""
        li = self.listen(meeting=True)
        self.assertEqual(await self.local(li, "[unk]", "обсудим капт"), 1)
        self.assertEqual(self.v.heard, 0)
        li.minutes = li.meeting_id = None
        li.capture = (1, asyncio.get_running_loop().create_future())
        self.assertEqual(await self.local(li, "[unk]", "приду завтра"), 1)

    async def test_stop_while_speaking(self):
        li = self.listen()
        li.talk = self.J.Talk(1)
        self.music.hush = MagicMock(return_value=True)
        self.assertEqual(await self.local(li, "стоп"), 0)
        self.music.hush.assert_called()

    async def test_listens_with_music(self):
        """Музыка заиграла — слушаем молча, но с надписью под войсом; бот уходит — перестаём и надпись снимаем. Выключили руками — до конца музыки не включаемся."""
        self.music.go, self.bot.has = AsyncMock(return_value=self.vc), lambda m, roles: m.id in (1, 2)
        self.jv.with_music(self.g, self.boss)
        self.assertTrue(await self.until(lambda: 5 in self.jv.listeners))
        await asyncio.sleep(0.02)
        li = self.jv.listeners[5]
        self.assertEqual((li.auto, li.owner), (True, 1))
        self.jv.say.assert_not_awaited()
        self.assertEqual(self.a.edit.await_args.kwargs, {"status": "🎙 Слушаю команды: «Швейцар, пауза»"})  # втихую не слушаем
        self.a.members.remove(self.boss)  # ушёл тот, кто включил, — слушаем остальных
        self.boss.guild = self.g
        await self.jv.on_voice_state_update(self.boss, NS(channel=self.a), NS(channel=None))
        self.assertEqual((self.jv.listeners.get(5), li.owner), (li, 2))
        self.p.current = None
        self.jv.without_music(self.g)
        self.assertEqual((self.jv.listeners, li.running, self.music.hold), ({}, False, {}))
        self.assertTrue(await self.until(lambda: self.a.edit.await_args.kwargs == {"status": None}))
        self.assertFalse(self.vc.left)  # из войса уйдёт сама музыка, как обычно
        self.p.current = NS(title="x")
        self.listen()
        await self.jv.stop(self.g, "x", by_hand=True)
        self.jv.with_music(self.g, self.men[2])
        await asyncio.sleep(0.05)
        self.assertEqual(self.jv.listeners, {})
        self.jv.without_music(self.g)
        self.jv.with_music(self.g, self.men[2])
        self.assertTrue(await self.until(lambda: 5 in self.jv.listeners))

    async def test_no_right_for_the_sign(self):
        """Надпись не поставить (нет права) — предупреждаем голосом, двумя словами и не чаще раза в полчаса на войс."""
        self.music.go, self.bot.has = AsyncMock(return_value=self.vc), lambda m, roles: True
        self.a.edit.side_effect = TypeError("сцена")
        for _ in range(2):
            self.jv.with_music(self.g, self.boss)
            self.assertTrue(await self.until(lambda: 5 in self.jv.listeners and self.jv.listeners[5].auto))
            await asyncio.sleep(0.02)
            self.jv.without_music(self.g)
        self.jv.say.assert_awaited_once()
        self.assertEqual(self.jv.say.await_args.args[1], "Слушаю команды.")

    async def test_called_for_real_keeps_the_sign(self):
        """Слушал вместе с музыкой, позвали через /швейцар в том же войсе — надпись не мигает и не пропадает."""
        self.music.go, self.bot.has = AsyncMock(return_value=self.vc), lambda m, roles: True
        self.jv.with_music(self.g, self.boss)
        self.assertTrue(await self.until(lambda: 5 in self.jv.listeners and self.jv.listeners[5].auto))
        await self.jv.start(self.g, self.boss)
        await asyncio.sleep(0.02)
        self.assertEqual((self.jv.listeners[5].signed, self.a.edit.await_count), (self.a.id, 1))

    async def test_sign_left_after_restart(self):
        self.db.gset(5, "ears:sign", self.a.id)
        self.bot.home_guilds, self.jv.ears_asked = [self.g], True
        await self.jv.on_ready()
        self.assertTrue(await self.until(lambda: self.a.edit.await_count))
        self.assertEqual((self.a.edit.await_args.kwargs, self.db.gget(5, "ears:sign")), ({"status": None}, ""))

    async def test_long_talk_costs_little(self):
        """Длинный разговор: имя ищем только в начале. Нашли — дослушивает Whisper, целиком."""
        li, sec = self.listen(), self.J.BYTES_PER_SEC
        self.v.text = "[unk]"
        self.hears("—")
        await li.phrase(1, b"\0" * (sec * 9))
        self.assertEqual((self.v.size, len(self.whisper)), (int(sec * self.J.HEAD_SEC) // 12 * 12, 0))
        self.v.text = "швейцар громче"
        self.hears("Швейцар, громче, а то ничего не слышно, когда едем")
        await li.phrase(1, b"\0" * (sec * 9))
        self.assertEqual(len(self.whisper), 1)

    async def test_name_the_model_does_not_know(self):
        """«Легасов» модели незнаком: «[unk] пауза» перепроверяет Whisper, а просто разговор — нет."""
        self.g.me = NS(nick="Легасов")
        self.bot.family = lambda g: {}
        self.v.missing = ("легасов",)
        li = self.listen()
        self.assertEqual(await self.local(li, "[unk] пауза", "Легасов, пауза"), 1)
        self.assertEqual(self.did(), [("pause", "")])
        self.assertEqual(await self.local(li, "[unk] поехали [unk]"), 0)
        self.assertEqual(await self.local(li, "пауза"), 0)

    async def test_anyone_listening_can_send_it_away(self):
        """Включился вместе с музыкой: «выйди» от того, кто её слушает, — музыку выключить и уйти. «Стоп» — замолчать, но слушать дальше."""
        self.music.steer, self.music.may_steer = AsyncMock(return_value=(True, "")), lambda g, m: True
        li = self.listen()
        li.auto = True
        await self.local(li, "швейцар выйди", uid=2)
        self.assertTrue(await self.until(lambda: self.music.steer.await_count))
        self.assertEqual(self.music.steer.await_args.args[2], "stop")
        await self.local(li, "швейцар стоп", uid=2)
        self.assertEqual(self.did()[-1], ("stop", ""))
        self.assertIn("tell", self.music.perform.await_args.kwargs)

    async def test_notice_is_heard_to_the_end(self):
        """Предупреждение, что слушаем, не обрывается ни словом, ни голосом — как и предупреждение о записи."""
        del self.jv.say
        self.listen()
        self.music.announce = AsyncMock(return_value=True)
        await self.jv.say(self.g, self.jv.MUSIC_HELLO)
        self.assertTrue(self.music.announce.await_args.kwargs["firm"])
        await self.jv.say(self.g, "Ответ на вопрос.", reply=True)
        self.assertNotIn("firm", self.music.announce.await_args.kwargs)

    async def test_no_chatter_over_music(self):
        """Поверх музыки бот не встречает вошедших и не шутит; кончилась — может. Предупреждение о записи звучит всегда."""
        del self.jv.say
        self.listen()
        self.music.announce = AsyncMock(return_value=True)
        self.assertFalse(await self.jv.say(self.g, "О, Вася пожаловал!"))
        self.music.announce.assert_not_awaited()
        await self.jv.say(self.g, self.jv.REC_HELLO)
        self.assertEqual(self.music.announce.await_count, 1)
        self.p.current = None
        await self.jv.say(self.g, "О, Вася пожаловал!")
        self.assertEqual(self.music.announce.await_count, 2)

    async def test_explicit_listener_stays(self):
        """Позвали сами (/швейцар) — конец музыки его не выключает."""
        li = self.listen()
        self.jv.without_music(self.g)
        self.assertIs(self.jv.listeners.get(5), li)

    async def test_no_ears_no_auto(self):
        self.jv.ears = localears.Ears(pathlib.Path("нет такой"))
        self.jv.with_music(self.g, self.boss)
        await asyncio.sleep(0.03)
        self.assertEqual(self.jv.listeners, {})

    async def test_button(self):
        """🎙: включает без слов, с надписью под войсом; занятого другим — не отберёт, а включённого вместе с музыкой выключит любой слушающий."""
        self.music.go, self.music.may_steer = AsyncMock(return_value=self.vc), lambda g, m: True
        self.bot.has = lambda m, roles: m.id == 1 or "friend" in roles
        i = MagicMock(guild=self.g, user=self.men[2], response=AsyncMock(), followup=AsyncMock())
        await self.jv.switch(i, button=True)
        self.assertEqual(self.jv.listeners[5].owner, 2)
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        await asyncio.sleep(0.02)
        self.jv.say.assert_not_awaited()
        self.assertIn("Слушаю команды", self.a.edit.await_args.kwargs["status"])
        self.jv.meet_starting[5] = 1  # как раз включается запись собрания — кнопка её не сорвёт
        await self.jv.switch(i, button=True)
        self.assertIn("запись собрания", i.response.send_message.await_args.args[0])
        self.assertIn(5, self.jv.listeners)
        self.jv.meet_starting.clear()
        self.jv.listeners[5].owner = 1
        await self.jv.switch(i, button=True)
        self.assertIn("занят", i.response.send_message.await_args.args[0])
        self.jv.listeners[5].auto = True
        await self.jv.switch(i, button=True)
        self.assertEqual(self.jv.listeners, {})


if __name__ == "__main__":
    unittest.main()
