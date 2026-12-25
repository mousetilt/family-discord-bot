# -*- coding: utf-8 -*-
"""Жалоба семьи (24.12): бот отзывается только на «Швейцар», хотя назван иначе; не замолкает, когда перебивают («всё, выйди»); долго отвечает."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from cogs import jarvis as j
from core import addressing as ad
from tests.test_fix_d4 import NS, JarvisCase, Man

FAM = ("Легасовы", "Легасовых")
LONG = "Первое предложение ответа, вполне обычное по длине. " + "Второе идёт следом и рассказывает подробности про казну семьи, штрафы и взносы. " * 3 + "Конец."


def loud(sec):
    return b"\1" * int(j.BYTES_PER_SEC * sec)


class Names(unittest.TestCase):
    def test_full_name(self):
        """Имя из нескольких слов раньше молча выбрасывалось: ни в чате, ни голосом бот на него не отзывался."""
        for n in (ad.names_of("Валерий Алексеевич Легасов", FAM), ad.names_of("", FAM, "Валерий Алексеевич Легасов")):
            self.assertTrue(ad.called("Ну что, Валерий Алексеич, как жизнь?", n))
            for t in ("Валерий Алексеевич Легасов, включи музыку", "Валера, включи музыку", "Алексеич, включи музыку", "валерий алексеевич включи музыку"):
                self.assertTrue(ad.called(t, n), t)
                self.assertEqual(ad.strip_call(t, n), "включи музыку", t)
            for t in ("Легасов, иди сюда", "Легасовы победили", "валить надо", "галерея открыта"):
                self.assertFalse(ad.called(t, n), t)  # фамилия у всей семьи одна — это не обращение к боту
            self.assertEqual((n.full, n.title), ("Валерий Алексеевич Легасов", "Валерий"))

    def test_nick_without_name(self):
        for nick in ("Швейцар", "Бот семьи Легасовых", "Швейцар | Легасовы", "Легасов", "", "🎩"):
            self.assertEqual(list(ad.names_of("", FAM, nick)), [], nick)

    def test_nick_is_not_a_trap(self):
        """Ник никто не вводил как имя: бот не должен влезать в чужой разговор из-за слов, которые в нём оказались."""
        for nick, text in (("Ульяновский Швейцар", "у кого ульяновский номер?"), ("Легасовский Швейцар", "легасовские опять победили"), ("Legasov Bot", "Legasov топ"),
                           ("Хранитель Порядка", "всё в порядке"), ("Личный Секретарь", "пиши в личные"), ("Умный Помощник", "ну ты умный"), ("Вячеслав", "слава богу"),
                           ("Дворецкий дома Легасовых", "я дома"), ("Барон", "барон приехал вчера"), ("Администратор", "администратор забанил меня"),
                           ("Валерий Алексеевич Легасов", "видел сегодня Валерия?")):
            self.assertFalse(ad.called(text, ad.names_of("", FAM, nick)), (nick, text))
        for nick, text in (("Барон", "Барон, привет"), ("Хранитель Порядка", "Хранитель, кто в войсе?"), ("Дима", "Дима включи музыку"), ("Дима", "слушай Дима, где все")):
            self.assertTrue(ad.called(text, ad.names_of("", FAM, nick)), (nick, text))
        self.assertTrue(ad.called("ну что скажет Барон", ad.names_of("Барон", FAM)))  # введено в поле — ловим где угодно, как раньше
        self.assertEqual(list(ad.names_of("Личный Секретарь", FAM)), ["секретарь"])

    def test_saved_as_typed(self):
        self.assertEqual(ad.full_names("барон, Валерий Алексеевич Легасов; Барон"), ["Барон", "Валерий Алексеевич Легасов"])
        from core import portable
        self.assertEqual(portable._names("Валерий Алексеевич Легасов"), "Валерий Алексеевич Легасов")

    def test_surname_typed_as_name(self):
        """Семья Легасовы ввела «Легасов, Валерий, Валера»: фамилия у всех одна — она имя бота только на месте обращения."""
        n = ad.names_of("Легасов, Валерий, Валера", FAM)
        for t in ("Легасов, включи музыку", "Легасов включи музыку", "Слушай, Легасов, кто в войсе?", "эй Легасов, ты где", "видел сегодня Валеру", "ну что скажет Валерий"):
            self.assertTrue(ad.called(t, n), t)
        for t in ("видел сегодня Легасова", "у Легасовых новый гараж", "Петя Легасов приехал", "это к Легасову идите", "Легасовы, все в войс", "Легасовы победили", "а где сейчас Легасов"):
            self.assertFalse(ad.called(t, n), t)
            self.assertEqual(ad.spans(t, n), [], t)  # голос — по тем же правилам
        self.assertEqual(ad.spans("Легасов, включи музыку", n), [(0, 7)])
        self.assertTrue(ad.called("а где сейчас Легасов", ad.names_of("Легасов", ("Ульяновы",))))  # чужая фамилия — обычное имя
        self.assertTrue(ad.called("видел Легасова", ad.names_of("Легасов", ())))

    def test_words(self):
        for t in ("Стоп", "всё, хватит", "ладно, хватит уже", "замолчи пожалуйста", "Тихо, тихо", "всё, понял, спасибо", "Не надо"):
            self.assertTrue(j.hush_cmd(t), t)
        for t in ("хватит ли денег на машину", "стоп слово какое", "тихо в чате сегодня", "включи музыку", "всё сделал"):
            self.assertFalse(j.hush_cmd(t), t)
        self.assertTrue(j.hush_cmd("всё, хватит", "hard"))
        for t in ("понял", "всё, ясно", "подожди"):  # это люди говорят и друг другу
            self.assertFalse(j.hush_cmd(t, "hard"), t)
            self.assertFalse(j.hush_cmd(t, "cancel"), t)
        for t in ("не надо", "отбой", "всё, забей", "отмена"):
            self.assertTrue(j.hush_cmd(t, "cancel"), t)
        for t in ("Всё, выйди", "всё выйди давай", "Выйди, да", "свали отсюда", "иди отсюда", "хватит, выйди из войса"):
            self.assertTrue(j.leave_cmd(t), t)
        for t in ("выйди на связь с Петей", "свободен ли гараж", "иди сюда"):
            self.assertFalse(j.leave_cmd(t), t)

    def test_aloud(self):
        self.assertEqual(j.aloud("**Да**, `сделано` https://a.b/c"), "Да, сделано")
        text = j.aloud(LONG * 3)
        self.assertLessEqual(len(text), 320)
        self.assertTrue(text.endswith("."), text)  # обрываем на конце предложения, а не на полуслове


class Talk(JarvisCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot.family = lambda g: {"name": FAM[0], "gen": FAM[1]}
        self.men[2], self.men[3] = Man(2, self.a), Man(3, self.a)
        self.spoken, self.on, self.stopped = [], None, asyncio.Event()
        self.vc.is_playing = lambda: self.on is not None
        self.vc.pause, self.vc.resume = MagicMock(), MagicMock()
        self.vc.stop = lambda: self.on and self.on.set()
        self.music.player = lambda g: NS(current=None, queue=[], starting=False, reset=lambda: None)
        self.music.tts = AsyncMock(side_effect=lambda text, g=None: text)
        self.length = 0.02

        async def play(vc, text):  # фраза звучит length секунд, пока её не оборвали
            self.spoken.append(text)
            self.on = asyncio.Event()
            try:
                await asyncio.wait_for(self.on.wait(), self.length)
            except asyncio.TimeoutError:
                pass
            finally:
                self.on = None
        self.music._play_file = play
        self.asst.handle = AsyncMock(return_value=LONG)
        self.li = self.listen()
        p = patch.object(self.J, "pcm_to_wav16k", lambda pcm: (b"", len(pcm) / j.BYTES_PER_SEC))  # весь звук — речь
        p.start()
        self.addCleanup(p.stop)

    async def say(self, text, uid=1):
        self.hears(text)
        n = self.li.stats["phrases"]
        self.li.enqueue(uid, b"\0" * 1000)
        await self.until(lambda: self.li.stats["phrases"] > n)
        await asyncio.sleep(0.05)

    async def talking(self, uid=1):
        """Бот отвечает долго: первая часть ответа звучит прямо сейчас."""
        self.length = 5
        await self.say("Швейцар, расскажи про казну", uid)
        self.assertTrue(await self.until(lambda: self.on is not None), "не заговорил")
        self.assertEqual(len(self.spoken), 1)

    async def test_own_name(self):
        self.g.me = NS(nick="Валерий Алексеевич Легасов")
        for n, t in enumerate(("Валерий Алексеевич, который час?", "Валера, который час", "Швейцар, который час"), 1):
            await self.say(t)
            await self.until(lambda n=n: self.asst.handle.await_count == n)
            self.assertEqual((self.asst.handle.await_count, self.asst.handle.await_args.args[1]), (n, "который час"), t)
        await self.say("Легасов, иди сюда")
        self.assertEqual(self.asst.handle.await_count, 3)
        self.assertIn("Валерий, да", self.jv.named(self.g, j.AGAIN))

    async def test_recogniser_knows_name(self):
        self.g.me, self.jv._whisper_call = NS(nick="Валерий Алексеевич Легасов"), AsyncMock(return_value="да")
        await self.jv._whisper(self.g, "k", b"x", "a.wav", "audio/wav", False)
        self.assertEqual(self.jv._whisper_call.await_args.kwargs, {"name": "Валерий Алексеевич Легасов"})

    async def test_starts_with_first_sentence(self):
        await self.talking()
        self.assertLess(len(self.spoken[0]), 80)  # заговорил с первого предложения, не дожидаясь всего ответа
        self.assertNotIn(self.spoken[0], LONG[60:])

    async def test_stop_without_name(self):
        await self.talking()
        t = time.monotonic()
        await self.say("Всё, хватит.")
        self.assertTrue(await self.until(lambda: self.on is None and not self.li.live()), "не замолчал")
        self.assertLess(time.monotonic() - t, 1)
        self.assertEqual((len(self.spoken), self.asst.handle.await_count, self.vc.left), (1, 1, False))

    async def test_leave_without_name(self):
        """«Всё, выйди» — раньше ждало, пока бот договорит, а без «Швейцар» не понималось вовсе."""
        await self.talking()
        t = time.monotonic()
        await self.say("Всё, выйди.")
        self.assertTrue(await self.until(lambda: self.vc.left), "не вышел")
        self.assertLess(time.monotonic() - t, 1)
        self.assertEqual(len(self.spoken), 1)

    async def test_guest_cannot_kick_but_can_silence_own_answer(self):
        await self.talking(uid=2)
        await self.say("Всё, выйди", uid=2)
        self.assertTrue(await self.until(lambda: not self.li.live()))
        self.assertFalse(self.vc.left)

    async def test_other_people_do_not_interrupt(self):
        await self.talking(uid=2)
        for t in ("хватит", "всё, выйди", "да я тебе говорю, поехали"):
            await self.say(t, uid=3)
        self.assertTrue(self.li.live())
        self.assertIsNotNone(self.on)

    async def test_pause_when_interrupted(self):
        await self.talking()
        self.li.buf[1] = bytearray(loud(0.9))
        self.assertTrue(await self.until(lambda: self.vc.pause.called), "не замолчал, пока ему говорят")
        self.li.buf.clear()
        await self.say("Олег, ты где вообще?")  # это не боту — договаривает
        self.assertTrue(await self.until(lambda: self.vc.resume.called))
        self.assertTrue(self.li.live())
        self.li.buf[1] = bytearray(loud(0.9))
        await asyncio.sleep(0.3)
        self.assertEqual(self.vc.pause.call_count, 1)  # второй раз за один ответ болтовня его не собьёт

    async def test_long_interruption(self):
        await self.talking()
        self.li.buf[1] = bytearray(loud(0.9))
        await self.until(lambda: self.vc.pause.called)
        self.li.talk.paused -= j.PAUSE_MAX + 1
        self.assertTrue(await self.until(lambda: not self.li.live()), "говорит поверх человека")

    async def test_new_question_replaces_answer(self):
        await self.talking()
        self.length, self.asst.handle.return_value = 0.02, "Плюс пять."
        await self.say("Швейцар, а погода какая?")
        self.assertTrue(await self.until(lambda: self.spoken[-1] == "Плюс пять."))
        self.assertEqual(len(self.spoken), 2)
        self.assertEqual(self.asst.handle.await_args.args[1], "а погода какая")

    async def test_stop_and_ask_other(self):
        await self.talking()
        self.length, self.asst.handle.return_value = 0.02, "Плюс пять."
        await self.say("Стоп, я не то спросил, какая погода?")
        self.assertTrue(await self.until(lambda: self.spoken[-1] == "Плюс пять."))

    async def test_name_then_request(self):
        await self.say("Швейцар")
        self.assertTrue(await self.until(lambda: self.spoken and self.spoken[0] in j.WHAT))
        await self.say("включи музыку")
        self.assertTrue(await self.until(lambda: self.asst.handle.await_count))
        self.assertEqual(self.asst.handle.await_args.args[1], "включи музыку")

    async def test_leader_talks_to_friend(self):
        """Глава говорит приятелю «понял», пока бот отвечает другому, — бот не замолкает; на «хватит» — замолкает."""
        await self.talking(uid=2)
        await self.say("понял", uid=1)
        self.assertIsNotNone(self.on)
        await self.say("хватит", uid=1)
        self.assertTrue(await self.until(lambda: self.on is None))

    async def test_word_to_friend_does_not_cancel(self):
        gate = asyncio.Event()

        async def think(*a):
            await gate.wait()
            return "Ответ."
        self.asst.handle = AsyncMock(side_effect=think)
        await self.say("Швейцар, посчитай казну")
        await self.until(lambda: self.li.job)
        await self.say("всё, понял")
        gate.set()
        self.assertTrue(await self.until(lambda: "Ответ." in self.spoken))

    async def test_changed_mind_while_thinking(self):
        gate = asyncio.Event()

        async def think(*a):
            await gate.wait()
            return "Ответ."
        self.asst.handle = AsyncMock(side_effect=think)
        await self.say("Швейцар, посчитай казну")
        await self.until(lambda: self.li.job)
        await self.say("не надо")
        gate.set()
        await self.until(lambda: self.li.job is None)
        await asyncio.sleep(0.05)
        self.assertNotIn("Ответ.", self.spoken)

    async def test_answers_in_turn(self):
        """Двое спросили подряд — ответы звучат по одному и оба до конца."""
        self.asst.handle = AsyncMock(side_effect=lambda ctx, cmd, send: f"Ответ {cmd}.")
        self.length = 0.1
        await self.say("Швейцар, раз", uid=2)
        await self.say("Швейцар, два", uid=1)
        self.assertTrue(await self.until(lambda: len(self.spoken) == 2))
        self.assertEqual(self.spoken, ["Ответ раз.", "Ответ два."])

    async def test_announcement_is_not_cut(self):
        """Чужое объявление (сбор, напоминание) вопрос постороннего не обрывает."""
        self.length = 0.4
        task = asyncio.create_task(self.music.announce(self.g, [10], text="Сбор в восемь."))
        await self.until(lambda: self.on is not None)
        self.asst.handle.return_value = "Час."
        await self.say("Швейцар, который час", uid=2)
        self.assertTrue(await task)
        self.assertTrue(await self.until(lambda: self.spoken == ["Сбор в восемь.", "Час."]))

    async def test_record_warning_is_said_to_the_end(self):
        self.length = 0.5
        task = asyncio.create_task(self.jv.say(self.g, self.jv.REC_HELLO))
        await self.until(lambda: self.on is not None)
        await self.say("хватит")
        self.assertTrue(self.li.live())
        self.assertTrue(await task)


    async def test_warning_survives_filler(self):
        """«Веди протокол»: пока звучит предупреждение о записи, бот не вставляет «секунду», а заговоривший поверх его не обрывает."""
        self.length = 0.8
        task = asyncio.create_task(self.jv.say(self.g, self.jv.REC_HELLO))
        await self.until(lambda: self.on is not None)
        queued = asyncio.create_task(self.li.say("Секунду.", 1))
        await asyncio.sleep(0.05)
        self.li.buf[1] = bytearray(loud(0.9))
        await asyncio.sleep(0.3)
        await self.say("хватит")
        self.assertFalse(self.vc.pause.called)
        self.assertIsNotNone(self.on, "предупреждение о записи оборвано")
        self.assertTrue(await task)
        await queued

    async def test_stopped_while_paused(self):
        """Перебили и тут же вышли из войса — музыка не остаётся на паузе."""
        self.length = 5
        task = asyncio.create_task(self.music.announce(self.g, [10], text="Ответ."))
        await self.until(lambda: self.on is not None)
        self.assertTrue(self.music.hold_on(self.g))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(self.vc.resume.called)
        self.assertEqual(dict(self.music.speech), {})

    async def test_cancel_reaches_action(self):
        """«Отмена», пока ИИ думал: действие не выполняется; уже выполнено — бот так и говорит."""
        gate, seen = asyncio.Event(), []

        async def think(ctx, cmd, send):
            await gate.wait()
            seen.append(ctx.cancelled())
            ctx.ran = not ctx.cancelled() or late
            return "Отключил."
        self.asst.handle = AsyncMock(side_effect=think)
        for late, words in ((False, None), (True, "Поздно")):
            gate.clear()
            await self.say("Швейцар, отключи Вову от войса")
            await self.until(lambda: self.li.job)
            await self.say("Отмена, не надо")
            gate.set()
            await self.until(lambda: self.li.job is None)
            await asyncio.sleep(0.05)
            self.assertTrue(seen[-1])
            self.assertEqual(any("Поздно" in x for x in self.spoken), bool(words))
        self.assertNotIn("Отключил.", self.spoken)


class Limits(JarvisCase):
    """Боевой журнал 24.12: «requests per minute: Limit 10, Used 10» — бот считал, что 18, и после десятой фразы глох на минуту."""
    BODY = '{"error":{"message":"Rate limit reached for model `whisper-large-v3` on requests per minute (RPM): Limit 10, Used 10. Please try again in 5.9s."}}'

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.asked, self.busy = [], set()

        async def call(key, payload, filename, ctype, model, counter, name=""):
            self.asked.append(model)
            if model in self.busy:
                self.jv.whisper_limited(key, model, self.BODY)
                return False
            return "привет"
        self.jv._whisper_call = call
        p = patch.object(self.J.asyncio, "sleep", AsyncMock(side_effect=self.nap))
        p.start()
        self.addCleanup(p.stop)
        self.naps = []

    async def nap(self, sec):
        self.naps.append(sec)
        self.busy.clear()
        self.jv.whisper_rest.clear()
        self.jv._whisper_by_key.clear()

    def ask(self, low=False, wait=False):
        return self.jv._whisper(self.g, "k", b"", "a", "b", low, wait)

    async def test_second_model_takes_over(self):
        big, small = self.J.WHISPER_MODELS
        for _ in range(20):
            self.assertEqual(await self.ask(), "привет")
        self.assertEqual((self.asked.count(big), self.asked.count(small)), (10, 10))  # у каждой модели свой лимит
        self.assertEqual(self.naps, [])

    async def test_refusal_teaches(self):
        big, small = self.J.WHISPER_MODELS
        self.jv.whisper_rpm[("k", big)] = 99
        self.busy.add(big)
        self.assertEqual(await self.ask(), "привет")  # отказ одной модели человек не замечает
        self.assertEqual(self.asked, [big, small])
        self.assertEqual(self.jv.whisper_rpm[("k", big)], 10)
        await self.ask()
        self.assertEqual(self.asked[2:], [small])  # пока Groq просит подождать, к ней не ходим

    async def test_crowd_leaves_room_for_owner(self):
        got = [await self.ask(low=True) for _ in range(20)]
        self.assertEqual(got.count("привет"), 20 - self.J.OWNER_RESERVE)
        self.assertEqual(await self.ask(), "привет")

    async def test_owner_waits_a_little(self):
        self.busy.update(self.J.WHISPER_MODELS)
        self.assertEqual(await self.ask(), "привет")  # «try again in 5.9s» — подождали и распознали, а не потеряли просьбу
        self.assertLessEqual(self.naps[0], 6)
        self.busy.update(self.J.WHISPER_MODELS)
        self.assertIsNone(await self.ask(low=True))
        self.assertEqual(len(self.naps), 1)

    async def test_no_long_wait(self):
        self.BODY = self.BODY.replace("5.9s", "2m10s")
        self.busy.update(self.J.WHISPER_MODELS)
        self.assertIsNone(await self.ask())
        self.assertEqual(self.naps, [])
        self.assertEqual(await self.ask(wait=True), "привет")  # протокол ждёт: в нём важна каждая фраза

    DAY = '{"error":{"message":"Rate limit reached for model `m` on requests per day (RPD): Limit 40, Used 40. Please try again in 14m24s."}}'

    def used(self, *n):
        for m, k in zip(self.J.WHISPER_MODELS, n):
            self.db.set(f"{self.jv.whisper_counter(self.g)}:{m}", k)

    async def test_day_limit_is_per_model(self):
        """Groq даёт 100 распознаваний в сутки каждой модели, а не 1800 на всё."""
        big, small = self.J.WHISPER_MODELS
        self.assertEqual(self.jv.left_today(self.g), 200)
        self.used(100, 99)
        self.assertEqual((await self.ask(), self.asked, self.jv.left_today(self.g)), ("привет", [small], 1))
        self.used(100, 100)
        self.assertIsNone(await self.ask(wait=True))
        self.assertEqual((len(self.asked), self.naps), (1, []))  # протокол не ждёт того, чего сегодня уже не будет
        self.assertIn("кончилось бесплатное распознавание", self.jv.diagnose(self.g))
        self.jv.whisper_dead.add(("k", big))
        self.used(0, 0)
        self.assertEqual(self.jv.left_today(self.g), 100)

    async def test_day_refusal_teaches(self):
        """Настоящий предел суток узнаём из отказа; место появится, когда велел Groq, а не через минуту."""
        self.BODY = self.DAY
        self.busy.update(self.J.WHISPER_MODELS)
        self.assertIsNone(await self.ask())
        self.assertEqual((len(self.asked), self.naps, self.jv.left_today(self.g), self.jv.daily_cap("k")), (2, [], 0, 80))
        self.assertIn("14 мин", self.jv.back_text("k"))
        self.jv.whisper_out.clear()
        self.assertEqual(self.jv.left_today(self.g), 80)

    async def test_chatter_stops_early(self):
        self.used(50, 50)
        self.assertIsNone(await self.ask(low=True))
        self.assertEqual(self.asked, [])
        self.assertEqual(await self.ask(), "привет")

    async def test_real_counter(self):
        """Удачное распознавание считается у своей модели, предел суток — из заголовка ответа."""
        del self.jv._whisper_call
        big = self.J.WHISPER_MODELS[0]

        class Answer:
            status, headers = 200, {"x-ratelimit-limit-requests": "2000"}
            __aenter__ = AsyncMock(side_effect=lambda: Answer())
            __aexit__ = AsyncMock(return_value=False)
            json = AsyncMock(return_value={"text": "привет"})

            def post(self, *a, **k):
                return Answer()
        with patch.object(self.J.aiohttp, "ClientSession", lambda **k: Answer()):
            self.assertEqual(await self.ask(), "привет")
        self.assertEqual((self.jv.used_today(self.g), self.jv.whisper_rpd[("k", big)], self.jv.left_today(self.g)), (1, 2000, 2099))

    def test_pause(self):
        self.assertEqual([self.J.limit_pause(x) for x in ("try again in 5.9s", "try again in 1m12s", "try again in 750ms", "")], [5.9, 72, 20, 20])


class Enough(JarvisCase):
    async def test_meeting_warned_in_advance(self):
        self.jv.say, self.a.send = AsyncMock(return_value=True), AsyncMock()
        res = await self.jv.minutes_start(self.g, self.boss)
        self.assertIn("примерно на 26 мин", res)
        self.assertIn("примерно на 26 мин", self.a.send.await_args_list[0].args[0])  # видят все, и когда бот включил запись сам
        self.jv.whisper_rpd.update({("k", m): 2000 for m in self.J.WHISPER_MODELS})
        self.assertEqual(self.jv.enough_for(self.g), "")
        self.assertIn("из 4000", self.jv.left_text(self.g))


class Cache(unittest.IsolatedAsyncioTestCase):
    async def test_broken_file_is_not_cached(self):
        """Оборвали на середине озвучки — в кэше не остаётся обрывка: следующий раз фраза прозвучит целиком."""
        from cogs import music as m
        cog = m.Music.__new__(m.Music)
        cog.bot, cog.voice_down, cog.voice_fails = MagicMock(), {}, {}
        cog.voice_chain = lambda g: [m.DEFAULT_VOICE]

        class Slow:
            def __init__(self, *a, **k):
                pass

            async def stream(self):
                yield {"type": "audio", "data": b"half"}
                await asyncio.sleep(5)
        with tempfile.TemporaryDirectory() as d, patch.object(m.tempfile, "gettempdir", return_value=d), \
                patch.dict("sys.modules", edge_tts=NS(Communicate=Slow)):
            t = asyncio.create_task(cog.tts("Привет, семья"))
            await asyncio.sleep(0.1)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            self.assertEqual(list(Path(d).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
