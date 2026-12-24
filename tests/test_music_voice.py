# -*- coding: utf-8 -*-
"""Музыка голосом: «Швейцар, пауза», «другую песню», «включи Кино» — сразу, без ИИ, а со слухом на месте (Vosk) — и без Whisper."""
import asyncio
import json
import pathlib
import re
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from core import family, localears, musicwords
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


class FakeVosk:
    """Распознаватель Vosk: «слышит» то, что положили в text; грамматику и число запусков запоминает."""

    def __init__(self):
        self.text, self.models, self.grammar, self.heard = "", 0, [], 0

    def Model(self, path):
        self.models += 1
        return path

    def KaldiRecognizer(self, model, rate, grammar):
        self.grammar.append(json.loads(grammar))
        return NS(AcceptWaveform=lambda pcm: setattr(self, "heard", self.heard + 1),
                  FinalResult=lambda: json.dumps({"text": self.text}, ensure_ascii=False))


class Ears(unittest.TestCase):
    def test_not_installed(self):
        """Библиотеки или модели нет — слух на месте просто не включается, и ничего не скачивается."""
        self.assertFalse(localears.Ears(pathlib.Path("нет такой"), FakeVosk()).ready)
        with tempfile.TemporaryDirectory() as d, patch.object(localears, "vosk", None):
            self.assertFalse(localears.Ears(pathlib.Path(d)).ready)
            self.assertIsNone(localears.Ears(pathlib.Path(d)).hear(b"", ["пауза"]))

    def test_one_recogniser(self):
        with tempfile.TemporaryDirectory() as d:
            v = FakeVosk()
            e, v.text = localears.Ears(pathlib.Path(d), v), "швейцар пауза"
            for words in (["швейцар", "пауза"], ["пауза", "швейцар"], ["швейцар", "пауза", "валера"]):
                self.assertEqual(e.hear(b"\1\0" * 600, words), "швейцар пауза")
            self.assertEqual((v.models, len(v.grammar)), (1, 2))  # модель одна; словарь другой — распознаватель новый
            self.assertEqual(v.grammar[-1], ["валера", "пауза", "швейцар", "[unk]"])

    def test_broken_model(self):
        with tempfile.TemporaryDirectory() as d:
            e = localears.Ears(pathlib.Path(d), NS(Model=MagicMock(side_effect=RuntimeError("битая"))))
            with self.assertLogs("family-bot.ears", "ERROR"):
                self.assertIsNone(e.hear(b"", ["пауза"]))
            self.assertFalse(e.ready)

    def test_sound(self):
        self.assertEqual(localears.mono16k(b"\x0a\x00" * 12), b"\x0a\x00" * 2)


class Local(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.v = FakeVosk()
        self.jv.ears = localears.Ears(pathlib.Path(d.name), self.v)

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
        self.jv.say.assert_awaited_once()
        li.talk = None
        self.assertEqual(await self.local(li, "дальше"), 0)
        self.assertEqual(self.did(), [("skip", "")])

    async def test_own_name(self):
        self.g.me = NS(nick="Валерий")
        self.bot.family = lambda g: {}
        li = self.listen()
        self.assertEqual(await self.local(li, "валера громче"), 0)
        self.assertEqual(self.did(), [("louder", "")])
        self.assertIn("валера", self.v.grammar[-1])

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
        """Музыка заиграла — слушаем, один раз предупредив вслух; кончилась — перестаём. Выключили руками — до конца музыки не включаемся."""
        self.music.go, self.bot.has = AsyncMock(return_value=self.vc), lambda m, roles: m.id in (1, 2)
        self.jv.with_music(self.g, self.boss)
        self.assertTrue(await self.until(lambda: 5 in self.jv.listeners))
        await asyncio.sleep(0.02)
        li = self.jv.listeners[5]
        self.assertEqual((li.auto, li.owner), (True, 1))
        self.jv.say.assert_awaited_once()  # втихую не слушаем
        self.assertTrue(self.jv.say.await_args.args[1].startswith("Слушаю команды."))
        self.a.members.remove(self.boss)  # ушёл тот, кто включил, — слушаем остальных
        self.boss.guild = self.g
        await self.jv.on_voice_state_update(self.boss, NS(channel=self.a), NS(channel=None))
        self.assertEqual((self.jv.listeners.get(5), li.owner), (li, 2))
        self.p.current = None
        self.jv.without_music(self.g)
        self.assertEqual((self.jv.listeners, li.running, self.music.hold), ({}, False, {}))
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
        await asyncio.sleep(0.02)
        self.jv.say.assert_awaited_once()  # тот же войс, минуту назад уже говорили

    async def test_notice_is_heard_to_the_end(self):
        """Предупреждение, что слушаем, не обрывается ни словом, ни голосом — как и предупреждение о записи."""
        del self.jv.say
        self.listen()
        self.music.announce = AsyncMock(return_value=True)
        await self.jv.say(self.g, f"{self.jv.MUSIC_HELLO} Скажите: «Швейцар, пауза».")
        self.assertTrue(self.music.announce.await_args.kwargs["firm"])
        await self.jv.say(self.g, "Обычная фраза.")
        self.assertNotIn("firm", self.music.announce.await_args.kwargs)

    async def test_explicit_listener_stays(self):
        """Позвали сами (/швейцар) — конец музыки его не выключает."""
        li = self.listen()
        self.jv.without_music(self.g)
        self.assertIs(self.jv.listeners.get(5), li)

    async def test_no_ears_no_auto(self):
        self.jv.ears = localears.Ears(pathlib.Path("нет такой"), self.v)
        self.jv.with_music(self.g, self.boss)
        await asyncio.sleep(0.03)
        self.assertEqual(self.jv.listeners, {})

    async def test_button(self):
        """🎙: включает, коротко предупредив поверх музыки; занятого другим — не отберёт, а включённого вместе с музыкой выключит любой слушающий."""
        self.music.go, self.music.may_steer = AsyncMock(return_value=self.vc), lambda g, m: True
        self.bot.has = lambda m, roles: m.id == 1 or "friend" in roles
        i = MagicMock(guild=self.g, user=self.men[2], response=AsyncMock(), followup=AsyncMock())
        await self.jv.switch(i, button=True)
        self.assertEqual(self.jv.listeners[5].owner, 2)
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        await asyncio.sleep(0.02)
        self.jv.say.assert_awaited_once()
        self.assertIn("Слушаю команды. Скажите: «Швейцар, пауза»", self.jv.say.await_args.args[1])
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
