# -*- coding: utf-8 -*-
"""Враждебная проверка исправлений e4: собрание не оживает после «выйди», короткие названия кодексов, пауза индексации по
ключу, очередь музыки при обрыве связи, двойная публикация черновика, отметка про лимит слуха."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from tests import test_medium_e4 as e4
from tests.discord_stand import GID
from tests.test_fix_d4 import NS, Man

press = e4.press


class Voices(e4.VoiceBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.music.go, self.jv.say = self.go, AsyncMock(return_value=True)
        Man(2, self.a)
        self.jv.schedule_check = lambda g, delay=0: self.bot.spawn(self.jv._meeting_check(g))
        self.jv.deliver = AsyncMock(return_value="📝 Протокол ушёл.")

    async def tick(self, n=3):
        for _ in range(n):
            await self.jv.meet_tick(self.g)
            await asyncio.sleep(0.03)

    def recording(self):
        li = self.jv.listeners.get(5)
        return bool(li and li.minutes is not None)

    def count(self):
        return self.db.one("SELECT COUNT(*) n FROM meetings")["n"]

    def warnings(self):
        return len([x for x in self.a.sent if isinstance(x, tuple) and "Идёт запись собрания" in x[0]])

    async def slow(self):
        """Включение записи, пока предупреждение ещё звучит."""
        self.gate = asyncio.Event()

        async def say(g, t):
            await asyncio.wait([asyncio.ensure_future(self.gate.wait())], timeout=1)
            return True
        self.jv.say = say

    async def ended(self, records=1):
        """Запись закончена: один отчёт, сама не возвращается."""
        await self.tick()
        self.assertFalse(self.recording())
        self.assertEqual((self.count(), self.jv.deliver.await_count), (records, records))
        self.assertIsNone(self.db.one("SELECT 1 FROM meetings WHERE status='open'"))


class AskedToLeave(Voices):
    async def test_leave_by_voice(self):
        for n, words in enumerate(("Швейцар, выйди.", "Швейцар, оставь нас.", "Швейцар, больше не заходи к нам.")):
            with self.subTest(words):
                self.jv.meet_paused.clear()
                await self.tick(1)
                self.assertTrue(self.recording())
                self.hears(words)
                self.jv.listeners[5].enqueue(1, b"\0" * 1000)
                self.assertTrue(await self.until(lambda: 5 not in self.jv.listeners), "не вышел")
                await self.until(lambda n=n: self.jv.deliver.await_count > n)
                await self.ended(n + 1)

    async def test_leave_by_command(self):
        await self.tick(1)
        i = press(self.boss, guild=self.g)
        await self.jv.jarvis_cmd.callback(self.jv, i)
        await asyncio.sleep(0.03)
        await self.ended()

    async def test_leave_in_chat(self):
        """Действия помощника leave и listen_stop — тоже «попросили выйти», даже когда бота как раз выкинули."""
        from cogs.assistant import Assistant
        asst = Assistant.__new__(Assistant)
        asst.bot, asst.may, asst.undo_push = self.bot, lambda *a: True, MagicMock()
        self.g.me = NS(voice=None)
        ctx = NS(guild=self.g, author=self.boss, channel=self.a, content="", mentions=[], attachments=[])
        n = 0
        for kind in ("leave", "listen_stop"):
            for thrown in (False, True):
                with self.subTest(kind=kind, thrown=thrown):
                    n += 1
                    self.jv.meet_paused.clear()
                    self.vc.left = False
                    await self.tick(1)
                    self.assertTrue(self.recording())
                    if thrown:
                        await self.jv.stop(self.g, "потерял связь", lost=True)
                    await asst.run(ctx, [{"type": kind}])
                    await asyncio.sleep(0.03)
                    await self.ended(n)

    async def test_moved_away(self):
        """Увели в другой войс, вернуться не вышло — запись закончена и сама не возвращается."""
        await self.tick(1)
        li = self.jv.listeners[5]
        li.returns = self.J.RETURN_MAX
        self.vc.channel = self.b
        with patch.object(self.J, "RETURN_WAIT", 0):
            await self.jv.return_back(self.g, li)
        await asyncio.sleep(0.03)
        await self.ended()

    async def test_pause_until_all_leave(self):
        """Разошлись и собрались снова — новое собрание пишется; перезапуск бота про «выйди» помнит."""
        await self.tick(1)
        await self.jv.stop(self.g, "по просьбе", by_hand=True)
        await asyncio.sleep(0.03)
        again = self.J.Jarvis(self.bot)
        self.assertIn(5, again.meet_paused)
        people, self.a.members[:] = list(self.a.members), []
        await self.tick(1)
        self.assertNotIn(5, self.J.Jarvis(self.bot).meet_paused)
        self.a.members[:] = people
        await self.tick(1)
        self.assertTrue(self.recording())

    def test_words(self):
        for t in ("оставь нас", "Оставь нас одних, пожалуйста", "выйди, пожалуйста, из войса", "хватит, выйди", "выйди из собрания"):
            self.assertTrue(self.J.leave_cmd(t), t)
        for t in ("оставь нас в списке", "хватит", "оставь трек", "выйди из семьи"):
            self.assertFalse(self.J.leave_cmd(t), t)


class ThrownOut(Voices):
    async def kick(self):
        self.g.me = NS(voice=None)
        self.vc.left = True
        with patch.object(self.J, "KICK_SEC", 0, create=True):
            await self.jv.kicked(self.g, self.jv.listeners[5])
        await asyncio.sleep(0.03)

    async def test_three_kicks(self):
        """Выкинули три раза — запись закончена: один отчёт, предупреждений не больше трёх, сама не возвращается."""
        await self.tick(1)
        for n in range(3):
            self.assertTrue(self.recording(), n)
            await self.kick()
            if n < 2:
                await self.tick(1)
        await self.ended()
        self.assertEqual(self.warnings(), 3)

    async def test_kicks_while_warning(self):
        """Выкидывают, не дав договорить предупреждение, — после третьего раза тоже не возвращаемся."""
        for _ in range(3):
            await self.slow()
            self.jv.meet_fail.clear()
            await self.jv.meet_tick(self.g)
            await self.until(lambda: 5 in self.jv.listeners)
            await self.kick()
            self.gate.set()
            await asyncio.wait(self.bg[-1:] + [t for t in self.bg if not t.done()], timeout=2)
        self.jv.meet_fail.clear()
        await self.tick()
        self.assertEqual((self.recording(), self.count(), self.warnings()), (False, 0, 3))

    async def test_lost_link(self):
        """Обрывы связи: редкие — запись продолжается сколько угодно, частые — после трёх возвратов конец, а не по кругу."""
        await self.tick(1)
        for _ in range(6):
            self.jv.listeners[5].rec_at -= self.J.RESUME_SEC + 1  # до обрыва писали спокойно
            await self.jv.stop(self.g, "потерял связь", lost=True)
            await asyncio.sleep(0.03)
            await self.tick(1)
            self.assertTrue(self.recording())
        self.assertEqual((self.count(), self.jv.deliver.await_count), (1, 0))
        for _ in range(4):
            if self.recording():
                await self.jv.stop(self.g, "потерял связь", lost=True)
                await asyncio.sleep(0.03)
                await self.tick(1)
        await self.ended()

    async def test_command_ends_while_away(self):
        """/собрание запись, пока бот вернуться не успел: выключает — и если конец ещё распознаётся, и если он уже возвращается."""
        from cogs.voice_rooms import VoiceRooms
        rooms = VoiceRooms.__new__(VoiceRooms)
        rooms.bot, rooms._lead = self.bot, AsyncMock(return_value=True)
        for n, state in enumerate(("пауза", "хвост", "возвращается"), 1):
            with self.subTest(state):
                self.jv.meet_paused.clear()
                self.jv.say = AsyncMock(return_value=True)
                await self.tick(1)
                self.assertTrue(self.recording())
                mid = self.jv.listeners[5].meeting_id
                await self.jv.stop(self.g, "потерял связь", lost=True)
                await asyncio.sleep(0.03)
                if state == "хвост":
                    self.jv.closing.add(mid)
                    asyncio.get_running_loop().call_later(0.1, self.jv.closing.discard, mid)
                if state == "возвращается":
                    await self.slow()
                    back = asyncio.create_task(self.jv.meet_tick(self.g))
                    await self.until(lambda: 5 in self.jv.listeners)
                i = press(self.boss, guild=self.g)
                await rooms.m_rec.callback(rooms, i)
                self.assertIn("Протокол ушёл", i.said[-1])
                if state == "возвращается":
                    self.gate.set()
                    await back
                await self.ended(n)


class Starting(Voices):
    async def test_check_does_not_interrupt(self):
        """Пока звучит предупреждение, автопроверка и второе включение не вмешиваются: предупредили один раз."""
        await self.slow()
        first = asyncio.create_task(self.jv.minutes_start(self.g, self.boss, auto=True))
        await asyncio.sleep(0.03)
        await self.jv._meeting_check(self.g)
        await self.jv.meet_tick(self.g)
        self.assertIn("Уже включаю", await self.jv.minutes_start(self.g, self.boss))
        self.assertIn("включаю запись", await self.jv.start(self.g, self.men[1]))
        self.gate.set()
        self.assertIn("Веду протокол", await first)
        await self.tick()
        self.assertEqual((self.recording(), self.warnings(), self.count()), (True, 1, 1))

    async def test_cancelled(self):
        """Попросили выйти, пока предупреждал, — запись не включается и сама не возвращается."""
        for how in ("stop", "minutes"):
            with self.subTest(how):
                self.jv.meet_paused.clear()
                await self.slow()
                t = asyncio.create_task(self.jv.minutes_start(self.g, self.boss, auto=True))
                await asyncio.sleep(0.03)
                await (self.jv.stop(self.g, "по просьбе", by_hand=True) if how == "stop" else self.jv.minutes_stop(self.g, self.boss))
                self.gate.set()
                self.assertIn("не включил", await t)
                self.jv.say = AsyncMock(return_value=True)
                await self.tick()
                self.assertEqual((self.recording(), self.count()), (False, 0))

    async def test_manual_start_after_leave(self):
        """После «выйди» включили сами — пишем, и обрыв связи такую запись не заканчивает."""
        await self.tick(1)
        await self.jv.stop(self.g, "по просьбе", by_hand=True)
        await asyncio.sleep(0.03)
        self.assertIn("Веду протокол", await self.jv.minutes_start(self.g, self.boss, auto=True))
        await self.jv.stop(self.g, "потерял связь", lost=True)
        await asyncio.sleep(0.03)
        await self.tick(1)
        self.assertEqual((self.recording(), self.count()), (True, 2))

    async def test_limit_said_when_heard(self):
        """Лимит кончился, пока бота в войсе не было, — скажет, когда будет кому."""
        self.jv.say = AsyncMock()
        for m in self.J.WHISPER_MODELS:
            self.db.set(f"{self.jv.whisper_counter(self.g)}:{m}", self.J.DAILY_LIMIT)
        for _ in range(3):
            await self.jv._whisper(self.g, "k", b"", "a", "b", False)
            await asyncio.sleep(0.02)
            if 5 not in self.jv.listeners:
                self.jv.say.assert_not_awaited()
                self.listen()
        self.jv.say.assert_awaited_once()


class Queue(e4.VoiceBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.music.update_panel = AsyncMock()
        self.link = MagicMock()          # соединение disnake: есть, пока библиотека не сдалась
        self.link.is_connected.return_value = False
        self.music.vc = lambda g: self.link
        self.p = self.music.player(self.g)
        self.p.current, self.p.loop, self.p.text = NS(title="t"), "queue", MagicMock(send=AsyncMock())
        self.p.queue.extend([1, 2, 3])

    async def out(self):
        await self.music.on_voice_state_update(NS(id=999, bot=True, guild=self.g), NS(channel=self.a), NS(channel=None))

    async def test_link_comes_back(self):
        """Связь поднялась с четвёртой попытки: пока библиотека пробует, очередь цела; каждая попытка отсрочку продлевает."""
        with patch.object(self.M, "KICK_WAIT", 0.3), patch.object(self.M, "KICK_STEP", 0.02):
            for _ in range(4):
                await self.out()
                await asyncio.sleep(0.15)
            self.link.is_connected.return_value = True
            await asyncio.wait_for(asyncio.gather(*self.bg), 2)
        self.assertEqual((bool(self.p.current), len(self.p.queue)), (True, 3))
        self.p.text.send.assert_not_awaited()

    async def test_gave_up(self):
        """Библиотека сдалась (выкинули) или так и не подключилась — очередь стёрта, в канал музыки одна строка."""
        for link, wait in ((None, 60), (self.link, 0.1)):
            with self.subTest(link=link), patch.object(self.M, "KICK_WAIT", wait), patch.object(self.M, "KICK_STEP", 0.02):
                self.link = link
                self.p.current = NS(title="t")
                self.p.text.send.reset_mock()
                await self.out()
                await self.out()
                await asyncio.wait_for(asyncio.gather(*self.bg), 2)
                self.assertEqual((self.p.current, len(self.p.queue), self.p.loop), (None, 0, "off"))
                self.p.text.send.assert_awaited_once()
                self.assertNotIn("\n", self.p.text.send.await_args.args[0])

    def test_waits_as_long_as_library(self):
        """Паузы disnake между пятью попытками — 1+3+5+7+9 с, ожидание голосового сервера — до 60 с."""
        self.assertGreater(self.M.KICK_WAIT, 60 + 25)


class Law(e4.LawBase):
    def test_short_titles(self):
        """Документ с коротким названием — тот самый кодекс, соседний — нет."""
        from core.legal import title_fits, verify
        text = "Статья 105. Убийство\nСтатья 12.1. Проезд"
        docs = [{"title": t, "content": text, "category": "laws"} for t in ("УК РО", "КоАП_РО", "ПДД", "УПК-2026", "ТК")]
        for said in ("ст. 105 УК РО", "ст. 12.1 КоАП", "ст. 12.1 КАП", "ст. 105 ПДД", "ст. 105 УПК", "ст. 105 Трудового кодекса"):
            self.assertEqual(verify(f"По {said} наказание", docs), (f"По {said} наказание", []), said)
        for code, title in (("ук", "УПК РО"), ("тк", "Участки"), ("гк", "УК РО"), ("ук", "Наука")):
            self.assertFalse(title_fits(code, title), title)
        only = [{"title": "УК РО", "content": "Статья 5. Кража.", "category": "laws"}]
        self.assertEqual(verify("По ст. 105 УК", only)[1], ["ст. 105 УК"])

    def test_no_document_only_if_true(self):
        """«Этого документа в базе нет» — только когда его правда нет."""
        from core.legal import NO_CODE, NO_SURE, verify
        law = lambda title, text: [{"title": title, "content": text, "category": "laws"}]  # noqa: E731
        one = law("Законы сервера", "УГОЛОВНЫЙ КОДЕКС РО\nСтатья 105. Убийство\nКоАП РО\nСтатья 12.1. Проезд")
        self.assertEqual(verify("ст. 105 УК, ст. 12.1 КоАП", one)[1], [])
        self.assertIn(NO_CODE, verify("ст. 7 ТК", one)[1][0])
        note = verify("ст. 105 УК", law("Сборник наказаний", "Статья 105. Убийство"))[1][0]
        self.assertIn(NO_SURE, note)
        self.assertNotIn(NO_CODE, note)
        self.assertIn(NO_CODE, verify("ст. 105 УК", law("Закон о суде", "Суд применяет наказания, указанные в УК РО."))[1][0])
        other = law("КоАП РО", "Статья 105. Парковка")
        self.assertIn(NO_CODE, verify("ст. 105 УК", other)[1][0])

    async def test_rest_by_key(self):
        """Отказ Gemini на ключе одной семьи не останавливает индексацию другой."""
        self.doc("Закон", "https://x.example/1", "Статья 1. Норма")
        self.bot.db.q("INSERT INTO kb_docs(guild_id,title,url,category,content,added_by,added_at,updated_at) "
                      "VALUES(777,'t','u','laws','Статья 1. Другая норма',1,'2026','2026')")
        bad = MagicMock(keys={"gemini": "a"}, embed=AsyncMock(side_effect=RuntimeError("429")))
        good = MagicMock(keys={"gemini": "b"}, embed=AsyncMock(side_effect=lambda t, query=False: [[1.0, 0.5]] * len(t)))
        self.assertEqual(await self.kb.warm(GID, bad), 0)
        self.assertGreater(await self.kb.warm(777, good), 0)
        self.assertEqual(await self.kb.warm(GID, bad), 0)
        self.assertEqual(bad.embed.await_count, 1)  # свой ключ отдыхает
        self.assertTrue(await self.kb.semantic(GID, "норма", good))


class Draft(e4.Base):
    async def test_double_publish(self):
        """Два нажатия «Опубликовать» — одно объявление; не вышло — кнопки вернулись, и попробовать можно снова."""
        from cogs import automation
        with patch.object(discord.ext.tasks.Loop, "start"):
            au = automation.Automation(self.bot)

        async def slow(*a, **k):
            await asyncio.sleep(0.03)
            return self.news
        au.post_announce = AsyncMock(side_effect=slow)
        v = automation.DraftView(au, 1, "новость", "t", "T", "X")
        pub = next(c for c in v.children if getattr(c, "label", "") == "Опубликовать")
        a, b = (press(self.lead, client=self.bot, guild=self.g) for _ in range(2))
        for error in (e4.fail(500), KeyError("сбой")):
            au.post_announce.side_effect = [error]
            if isinstance(error, KeyError):
                with self.assertRaises(KeyError):
                    await pub.callback(a)
            else:
                await pub.callback(a)
                self.assertIn("Не вышло", a.followup.send.await_args.args[0])
            self.assertIs(a.edit_original_response.await_args.kwargs["view"], v)
            a.edit_original_response.reset_mock()
        au.post_announce = AsyncMock(side_effect=slow)
        await asyncio.gather(pub.callback(a), pub.callback(b))
        self.assertEqual(au.post_announce.await_count, 1)
        self.assertIn("Уже публикую", b.said[-1])
        self.assertIsNone(a.response.edit_message.await_args.kwargs["view"])


if __name__ == "__main__":
    unittest.main()
