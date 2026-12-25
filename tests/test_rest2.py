# -*- coding: utf-8 -*-
"""Большой аудит, находки без следа исправления (часть 2): каждая проверка падает на прежнем коде."""
import asyncio
import datetime as dt
import os
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import assistant as asst
from core import names
from core.botcore import now
from tests.test_medium_e2 import GID, People, fail
from tests.test_medium_e4 import press, text_channel


def typing():
    return MagicMock(return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False)))


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = People()
        self.bot, self.g = self.p.bot, self.p.g
        self.db = self.bot.db
        self.g.voice_channels = []
        self.lead = self.p.add(2, "leader")
        self.cogs = {}
        for x in (patch.object(self.bot, "get_cog", self.cogs.get), patch.object(self.bot, "log", AsyncMock()),
                  patch.object(self.bot, "get_guild", lambda i: self.g), patch.object(self.bot, "is_family", lambda g: True)):
            x.start()
            self.addCleanup(x.stop)

    def human(self, uid, name, *roles):
        m = self.p.add(uid, *(roles or ("member",)))
        m.display_name = name
        m.name = f"user{uid}"
        return m

    def channel(self, **by_key):
        self.bot.ch = lambda g, key: by_key.get(key)


class Names(Base):
    def test_short_names(self):
        """С-52: одна буква в коротком имени — другой человек."""
        lat = asst.lat
        for a, b in (("паша", "саша"), ("оля", "коля"), ("маша", "миша"), ("марина", "карина"), ("алина", "галина"),
                     ("паша ульянов", "саша ульянов"), ("лена", "леня")):
            self.assertLess(names.alike(lat(a), lat(b)), 0.8, (a, b))
        for a, b in (("вова", "Vovan"), ("дима", "Dimas"), ("юля", "Yulia"), ("егор", "Yegor"), ("сергей", "Sergei"),
                     ("никта", "Nikita"), ("геннадий", "Gennady"), ("илья петров", "Ilia Petrov")):
            self.assertGreaterEqual(names.alike(lat(a), lat(b)), 0.8, (a, b))

    def test_nobody_instead_of_stranger(self):
        """С-52: Паши в семье нет — Саша вместо него не подставляется."""
        cog = asst.Assistant(self.bot)
        self.human(10, "Саша")
        self.assertEqual(cog.find_members(self.g, {"names": ["Пашу"]}), [])
        self.assertEqual([m.id for m in cog.find_members(self.g, {"names": ["Сашу"]})], [10])

    def found(self, nicks, said):
        """Семья из nicks → (кого нашли по слову, переспросит ли бот)."""
        cog = asst.Assistant(self.bot)
        self.uid = getattr(self, "uid", 10) + 10  # новые люди на каждый вызов: прежние остаются на сервере
        people = [self.human(self.uid + i, n) for i, n in enumerate(nicks)]
        a = {"type": "warn", "names": [said]}
        with patch.object(self.bot, "family_members", lambda g: people):
            return [m.display_name for m in cog.find_members(self.g, a)], bool(cog.ambiguous(self.g, a))

    def test_dative_of_short_names(self):
        """«Выпиши выговор Толе» — Толя находится: разбираем все формы слова, а не первые три."""
        for name, said in (("Толя", "Толе"), ("Коля", "Коле"), ("Юля", "Юле"), ("Витя", "Вите"), ("Саня", "Сане"),
                           ("Боря", "Боре"), ("Лёня", "Лёне"), ("Сеня", "Сене")):
            self.assertEqual(self.found([f"{name} Ульянов", "Паша Ульянов"], said), ([f"{name} Ульянов"], False), said)

    def test_same_name_said_differently(self):
        for a, b in (("лёха", "лёша"), ("димон", "дима"), ("димка", "димон"), ("санёк", "саня"), ("саша", "саня"), ("ромка", "рома"),
                     ("тоха", "тоша"), ("ванёк", "ваня"), ("данька", "даня"), ("вадик", "вадим"), ("Khasan", "хасан"),
                     ("витёк", "витя"), ("саня ульянов", "санек ульянов")):
            for x, y in ((a, b), (b, a)):
                self.assertGreaterEqual(names.alike(asst.lat(x), asst.lat(y)), 0.8, (x, y))
        for a, b in (("паша", "саша"), ("паша", "саня"), ("оля", "коля"), ("маша", "миша"), ("марина", "карина"),
                     ("паша ульянов", "саша ульянов")):
            for x, y in ((a, b), (b, a)):
                self.assertLess(names.alike(asst.lat(x), asst.lat(y)), 0.8, (x, y))
        for nick, said in (("Лёша", "Лёхе"), ("Лёха", "Лёше"), ("Дима", "Димону"), ("Димон", "Диме"), ("Рома", "Ромке"),
                           ("Даня", "Даньке"), ("Khasan", "Хасану"), ("Хасан", "Khasan")):
            self.assertEqual(self.found([nick], said)[0], [nick], said)

    def test_two_of_one_name_are_asked(self):
        """В семье и Витя, и Витёк: назвали точно — берём его, иначе переспросить, а не молча взять одного."""
        for nicks, said, who in ((["Витёк Ульянов", "Витя Ульянов"], "Вите", "Витя Ульянов"),
                                 (["Санёк Ульянов", "Саня Ульянов"], "Сане", "Саня Ульянов")):
            got, asks = self.found(nicks, said)
            self.assertTrue(asks or got == [who], (said, got))
        for nicks, said in ((["Витя Ульянов", "Витёк Ульянов"], "Витьку"), (["Саша Ульянов", "Саня Ульянов"], "Санёк"),
                            (["Саша Ульянов", "Саша Петров"], "Саше")):
            self.assertTrue(self.found(nicks, said)[1], said)

    PAIRS = (("Саша", "Саня", "Саня"), ("Дима", "Димон", "Димона"), ("Витя", "Витёк", "Витёк"), ("Вадим", "Вадик", "Вадика"),
             ("Ваня", "Ванёк", "Ванёк"), ("Саша", "Саня", "Саню Ульянова"), ("Саша", "Саня", "Саня Ульянов"))

    def test_exact_nick_wins(self):
        """Ник назван точно — похожее имя другого человека не мешает и вопроса нет."""
        for other, one, said in self.PAIRS:
            for nicks in ([f"{other} Ульянов", f"{one} Ульянов"], [f"{one} Ульянов", f"{other} Ульянов"]):
                self.assertEqual(self.found(nicks, said), ([f"{one} Ульянов"], False), (nicks, said))

    def test_stranger_word_does_not_choose(self):
        """Два тёзки и слово, которое не подошло никому: спросить, а не взять того, чей логин чуть похож на это слово."""
        for nicks, said in ((["Саша Орлов", "Саша Кузнецов"], "Саша Петров"), (["Саша Орлов", "Саша Кузнецов"], "Саша новичок"),
                            (["Саша Орлов", "Саша Кузнецов"], "Саше Иванову"), (["Саша Ульянов [111111]", "Саша Ульянов [222222]"], "Саша Ульянов")):
            self.assertTrue(self.found(nicks, said)[1], said)

    def test_static_without_brackets(self):
        nicks = ["Саша Ульянов [222222]", "Саша Ульянов [111111]"]
        for said in ("Саша 111111", "Саша Ульянов 111111", "Саше [111111]", "111111"):
            self.assertEqual(self.found(nicks, said), (["Саша Ульянов [111111]"], False), said)
        self.assertTrue(self.found(nicks, "Саша 333333")[1])  # такого статика нет — не угадываем

    def test_sum_or_date_is_not_a_static(self):
        """«Саше 30000» — сумма штрафа, а не человек со статиком 30000."""
        nicks = ["Саша Орлов [111111]", "Саша Кузнецов [222222]", "Петя Ульянов [30000]", "Коля Ульянов [2026]"]
        for said in ("Саше 30000", "Саше штраф 30000", "Саша 2026", "Саша 25.12.2026"):
            got, asks = self.found(nicks, said)
            self.assertTrue(asks, (said, got))
            self.assertFalse(set(got) & {"Петя Ульянов [30000]", "Коля Ульянов [2026]"}, (said, got))
        self.assertEqual(self.found(nicks, "30000"), (["Петя Ульянов [30000]"], False))

    def test_voice(self):
        """Голосом: точно названный — он и есть; подошли двое — вопрос вслух, и ничего не сделано."""
        for nicks, said, want in (*(([f"{o} Ульянов", f"{n} Ульянов"], s, f"{n} Ульянов") for o, n, s in self.PAIRS),
                                  (["Саша Ульянов", "Саня Ульянов"], "Санька", None), (["Витя Ульянов", "Витёк Ульянов"], "Витьку", None)):
            for kind in ("voice_mute", "disconnect", "warn"):
                cog, done = asst.Assistant(self.bot), []
                self.uid = getattr(self, "uid", 10) + 10
                people = [self.human(self.uid + i, n) for i, n in enumerate(nicks)]

                async def proceed(ctx, request, send, plan, reply, cog=cog, done=done):
                    done += [m.display_name for a in plan for m in cog.find_members(self.g, a)]
                    return "Сделано"
                cog.proceed, send = proceed, AsyncMock()
                ctx = types.SimpleNamespace(guild=self.g, author=self.lead, channel=MagicMock(id=7), voice=True, pending=None)
                with patch.object(self.bot, "family_members", lambda g, people=people: people):
                    out = asyncio.run(cog.resume(ctx, said, send, [{"type": kind, "names": [said], "reason": "x"}], "ок"))
                if want:
                    self.assertEqual((done, out), ([want], "Сделано"), said)
                else:
                    self.assertEqual((done, out), ([], " или ".join(n.split()[0] for n in nicks) + "?"), said)
                    self.assertTrue(cog.awaiting(7, self.lead.id))
        for one, other in (("Паша", "Саше"), ("Оля", "Коле"), ("Маша", "Мише"), ("Марина", "Карине")):
            self.assertEqual(self.found([one], other)[0], [], other)


class Helper(Base):
    def setUp(self):
        super().setUp()
        self.cog = asst.Assistant(self.bot)
        self.ctx = types.SimpleNamespace(guild=self.g, author=self.lead, channel=MagicMock(id=7), content="x", id=1, mentions=[],
                                         attachments=[], reference=None)

    async def run_plan(self, *plan, **kw):
        with patch.object(asst, "present", AsyncMock(return_value=self.lead)):
            return await self.cog.run(self.ctx, list(plan), **kw)

    async def test_unknown_person(self):
        """С-56: названного не нашли — ни отпуска себе, ни машины в общий гараж."""
        staff = self.cogs["Staff"] = MagicMock(start_vacation=AsyncMock(return_value="🌴 ок"))
        gar = self.cogs["Garage"] = MagicMock(speech=AsyncMock(return_value="🔁 ок"))
        for a in ({"type": "vacation", "users": [999], "days": 30}, {"type": "vacation", "names": ["Геннадий"]},
                  {"type": "car_give", "model": "Elegy", "names": ["Геннадию"]}, {"type": "car_add", "model": "Elegy", "users": [999]}):
            res = await self.run_plan(a)
            self.assertIn("не нашёл", res[0], a)
            self.assertEqual(res.got, [False])
            self.assertIn("не нашёл", self.cog.problem(self.ctx, a))
        staff.start_vacation.assert_not_awaited()
        gar.speech.assert_not_awaited()
        await self.run_plan({"type": "vacation", "days": 5})
        self.assertIs(staff.start_vacation.await_args.args[1], self.lead)  # никого не назвали — это автор
        await self.run_plan({"type": "car_give", "model": "Elegy"})
        self.assertIsNone(gar.speech.await_args.args[3])

    async def test_extras_after_confirm(self):
        """С-114: график цены и длинный поиск — и без списка вложений, и после «Выполнить»."""
        self.cogs["Automation"] = MagicMock(search_answer=AsyncMock(return_value="слово " * 600))
        res = await self.run_plan({"type": "web_search", "query": "x"})
        self.assertGreater(len(res[0]), 3000)
        self.cogs["Game"] = MagicMock(answer_later=AsyncMock(return_value=("Sultan — 500к", ["файл"])))
        self.ctx.channel.send = AsyncMock()
        v = asst.Confirm(self.cog, 2, [{"type": "game_price", "query": "Sultan"}], self.ctx)
        with patch.object(asst, "present", AsyncMock(return_value=self.lead)):
            await v.ok.callback(press(self.lead))
        self.assertIn(["файл"], [c.kwargs.get("files") for c in self.ctx.channel.send.await_args_list])

    async def test_profile_keeps_voice(self):
        """С-86: спросили профиль — время в войсе считается дальше."""
        from cogs.activity import Activity
        from core import stats
        stats.ensure(self.db)
        act = self.cogs["Activity"] = Activity.__new__(Activity)
        act.bot, act.chan, act.lost = self.bot, {}, None
        act.counted = lambda g, c: True
        self.lead.voice = MagicMock(channel=MagicMock(id=30))
        act.begin(self.lead, self.lead.voice.channel)
        self.bot.voice_sessions[GID, 2] = now() - dt.timedelta(seconds=100)
        await self.cog.info(self.ctx, {"type": "profile"}, None)
        self.assertIn((GID, 2), self.bot.voice_sessions)
        self.assertGreaterEqual(self.db.one("SELECT voice_seconds v FROM activity WHERE user_id=2")["v"], 100)

    async def test_voice_limits_first(self):
        """М-62: голосовые в чате — сначала пауза и суточный лимит, потом распознавание."""
        friend = self.human(3, "Друг")
        att = MagicMock(is_voice_message=lambda: True)
        m = MagicMock(guild=self.g, author=friend, content="", attachments=[att], reference=None, reply=AsyncMock())
        m.channel.typing = typing()
        self.cog.claims, self.cog.heard, self.cog.handle = lambda m: True, AsyncMock(return_value="привет"), AsyncMock()
        self.cog.my_turn = AsyncMock(return_value=True)
        self.bot._connection.user = MagicMock(id=99, mention="<@99>")
        for _ in range(asst.DAILY_CHAT + 5):
            await self.cog.on_message(m)
        self.assertEqual(self.cog.heard.await_count, asst.DAILY_CHAT)
        self.assertEqual(self.cog.handle.await_args.args[1], "привет")
        self.cog.chat_used.clear()
        self.cog.my_turn.return_value = False
        await self.cog.on_message(m)
        self.assertEqual(self.cog.heard.await_count, asst.DAILY_CHAT)


class Letters(Base):
    """Ответы на письма руководства в личке."""

    def setUp(self):
        super().setUp()
        self.cog = asst.Assistant(self.bot)
        self.man = self.human(3, "Петя")
        self.cog.relay_add(500, GID, 3, 2, "Скинь скрин оплаты")
        self.cog.dm_talk = AsyncMock()

    def dm(self, text="", *files, ref=None):
        m = MagicMock(guild=None, author=self.man, content=text, attachments=list(files),
                      reference=MagicMock(message_id=ref) if ref else None)
        m.channel.send = AsyncMock()
        return m

    @staticmethod
    def file(size=1000, voice=False, name="a.png"):
        return MagicMock(size=size, filename=name, url=f"https://cdn/{name}", to_file=AsyncMock(return_value=name),
                         is_voice_message=lambda: voice)

    def got(self):
        return self.lead.send.await_args.kwargs

    async def test_photo(self):
        """С-112: фото без подписи доходит, и с подписью — тоже; большое — ссылкой."""
        await self.cog.on_dm(self.dm("", self.file()))
        self.assertEqual(self.got()["files"], ["a.png"])
        await self.cog.on_dm(self.dm("вот", self.file(name="b.png"), self.file(99 * 1024 * 1024, name="c.mp4"), ref=500))
        self.assertEqual(self.got()["files"], ["b.png"])
        self.assertIn("вот", self.got()["embed"].description)
        self.assertIn("https://cdn/c.mp4", self.got()["embed"].description)
        self.cog.dm_talk.assert_not_awaited()

    async def test_voice(self):
        """С-112: голосовое — расшифровка и сам файл; кому оно, бот не угадывает, а спрашивает."""
        self.cog.voice_text = AsyncMock(return_value="буду в восемь")
        m = self.dm("", self.file(voice=True, name="v.ogg"))
        await self.cog.on_dm(m)
        self.lead.send.assert_not_awaited()
        self.cog.voice_text.assert_not_awaited()  # пока не решили, кому, лимит не тратим
        view = m.channel.send.await_args.kwargs["view"]
        await view.give.callback(press(self.man))
        self.assertIn("буду в восемь", self.got()["embed"].description)
        self.assertEqual(self.got()["files"], ["v.ogg"])
        m = self.dm("", self.file(voice=True))
        view = asst.RelayAsk(self.cog, m, "", self.db.one("SELECT * FROM dm_relay"), "Глава")
        await view.mine.callback(press(self.man))
        self.assertIs(self.cog.dm_talk.await_args.args[2], True)  # «это тебе» — идёт Швейцару как голосовое

    async def test_owner_talks(self):
        """С-125: переписку ведёт владелец бота, но письмо руководства пришло позже — ответ доходит."""
        self.cogs["Web"] = page = MagicMock(dm_human={3: time.time() - 60})
        page.dm_paused.return_value = True
        await self.cog.on_dm(self.dm("приду"))
        self.assertIn("приду", self.got()["embed"].description)
        self.lead.send.reset_mock()
        await self.cog.on_dm(self.dm("и ещё"))  # вопроса больше нет — ИИ в разговор не влезает
        self.cog.relay_add(501, GID, 3, 2, "Точно?")
        page.dm_human[3] = time.time() + 5  # владелец написал после письма
        await self.cog.on_dm(self.dm("да"))
        self.lead.send.assert_not_awaited()
        self.cog.dm_talk.assert_not_awaited()


class Guard(Base):
    def setUp(self):
        super().setUp()
        from cogs.security import Security
        self.cog = Security(self.bot)
        self.cog.alarm = AsyncMock()
        self.bot.feature = lambda *a: True

    async def raid(self, *steps, level):
        self.g.verification_level = level

        async def edit(verification_level, reason=None):
            self.g.verification_level = verification_level
        self.g.edit = AsyncMock(side_effect=edit)
        for on in steps:
            await self.cog.set_raid(self.g, on)
        for t in self.cog._raid_tasks.values():
            t.cancel()
        return self.g.verification_level

    async def test_raid_level(self):
        """С-21: высокую проверку входа рейд не понижает, а выключение без рейда ничего не меняет."""
        L = discord.VerificationLevel
        self.assertEqual(await self.raid(True, level=L.highest), L.highest)
        self.assertEqual(await self.raid(False, level=L.highest), L.highest)
        self.assertEqual(await self.raid(False, level=L.high), L.high)
        self.assertEqual(await self.raid(True, True, False, level=L.low), L.low)
        self.assertEqual(await self.raid(True, False, level=L.high), L.high)

    async def test_same_text_over_days(self):
        """С-230: «+» раз в день — не спам; четыре подряд за минуту — спам."""
        self.cog.punish = AsyncMock()
        man = self.human(5, "Новичок", "newbie")
        m = MagicMock(guild=self.g, author=man, content="+", mentions=[], role_mentions=[])
        m.channel.purge = AsyncMock()
        clock = [1000.0]
        with patch("cogs.security.time.monotonic", lambda: clock[0]):
            for step, muted in ((86400, 0), (10, 1)):
                for _ in range(4):
                    clock[0] += step
                    await self.cog.on_message(m)
                self.assertEqual(self.cog.punish.await_count, muted)

    async def test_webhooks(self):
        """С-182: два вебхука и их правки — это два создания, а четыре вебхука — снос."""
        entries = []

        async def logs(limit=0, action=None):
            for e in entries[:limit]:
                yield e
        self.g.audit_logs = logs
        self.cog.strike = AsyncMock()
        ch = MagicMock(guild=self.g)
        with patch("cogs.security.asyncio.sleep", AsyncMock()):
            for i in range(2):
                entries.insert(0, MagicMock(id=i, user=self.lead, created_at=now()))
                await self.cog.on_webhooks_update(ch)  # создал
                await self.cog.on_webhooks_update(ch)  # переименовал
            self.assertEqual(self.cog.strike.await_count, 2)
            entries[:0] = [MagicMock(id=i, user=self.lead, created_at=now()) for i in range(10, 13)]
            await self.cog.on_webhooks_update(ch)  # события слились, а записей три — засчитаны все
            self.assertEqual(self.cog.strike.await_count, 5)

    async def test_welcome(self):
        """М-41: в рейд карточек нет; карточка не ушла — запись в журнале всё равно есть."""
        from cogs.server_setup import ServerSetup
        cog = ServerSetup.__new__(ServerSetup)
        cog.bot, c = self.bot, text_channel()
        self.channel(guest_q=c)
        self.bot.role = lambda *a: None
        new = self.human(8, "Гость")
        new.created_at = now()
        new.display_avatar.replace.return_value.read = AsyncMock(return_value=b"")
        self.cogs["Security"] = guard = MagicMock()
        with patch("cogs.server_setup.images.welcome_card", return_value=__file__):
            guard.raid_active.return_value = True
            await cog.on_member_join(new)
            c.send.assert_not_awaited()
            guard.raid_active.return_value = False
            c.send.side_effect = fail(403)
            await cog.on_member_join(new)
        c.send.assert_awaited_once()
        self.assertEqual(self.bot.log.await_count, 2)


class Twice(Base):
    async def test_market_bump(self):
        """М-47: «Поднять» нажали двое — карточка одна; не вышло — поднять можно снова."""
        from cogs.market import Market
        cog = Market.__new__(Market)
        cog.bot, cog.contacts = self.bot, set()
        old = (now() - dt.timedelta(days=3)).isoformat()
        lid = self.db.q("INSERT INTO market(guild_id,user_id,kind,category,title,price,status,created_at,bumped_at) "
                        "VALUES(?,2,'sell','car','т','1','active',?,?)", GID, old, old).lastrowid

        async def slow(*_a):
            await asyncio.sleep(0.02)
            return MagicMock(jump_url="https://d")
        cog.send_listing = AsyncMock(side_effect=fail(500))

        def tap():
            i = press(self.lead, guild=self.g, client=self.bot)
            i.message = MagicMock(attachments=[], delete=AsyncMock())
            return i
        a = tap()
        with self.assertRaises(discord.HTTPException):
            await cog.button(a, "bump", lid)
        a.message.delete.assert_not_awaited()
        cog.send_listing = AsyncMock(side_effect=slow)
        await asyncio.gather(cog.button(tap(), "bump", lid), cog.button(tap(), "bump", lid))
        self.assertEqual(cog.send_listing.await_count, 1)

    async def test_publish(self):
        """С-123: «Опубликовать» нажали дважды — объявление одно, и сообщение не затирается ошибкой."""
        from cogs import web as w
        cog = w.Web(self.bot)
        cog.owner_ids, cog.can_manage, cog.announce = lambda: {2}, lambda *a: True, AsyncMock()
        c = text_channel()
        self.g.get_channel.return_value = c
        did = self.db.q("INSERT INTO api_drafts(guild_id,user_id,channel_id,title,text,ping,created) VALUES(?,2,70,'т','т','everyone',0)",
                        GID).lastrowid

        async def slow(**_k):
            await asyncio.sleep(0.02)
            return MagicMock(jump_url="https://d/1")
        c.send.side_effect = fail(500)
        i = press(self.lead)
        await cog.api_button(i, "pub", did)
        self.assertIn("Черновик цел", i.said[-1])
        c.send = AsyncMock(side_effect=slow)
        a, b, x = press(self.lead), press(self.lead), press(self.lead)
        await asyncio.gather(cog.api_button(a, "pub", did), cog.api_button(b, "pub", did), cog.api_button(x, "del", did))
        self.assertEqual(c.send.await_count, 1)
        self.assertIn("https://d/1", a.said[-1])
        b.edit_original_response.assert_not_awaited()
        self.assertIn("уже публикуется", x.said[-1])
        self.assertEqual(self.db.one("SELECT status FROM api_drafts")["status"], "posted")


class Rooms(Base):
    async def test_stream(self):
        """С-244: анонс не вышел — так и говорим, и час ждать не надо."""
        from cogs.streams import Streams
        cog = Streams.__new__(Streams)
        cog.bot, c = self.bot, text_channel()
        self.lead.display_avatar.url = "https://cdn/x.png"

        async def go(url="https://twitch.tv/x"):
            i = press(self.lead, guild=self.g)
            await Streams.manual.callback(cog, i, url)
            return i.said[-1]
        self.channel()
        self.assertIn("нет канала", await go())
        self.channel(streams=c)
        c.send.side_effect = fail(403)
        self.assertIn("не вышел", await go())
        self.assertIsNone(self.db.one("SELECT 1 FROM streams"))
        self.assertIn("Нужна только ссылка", await go("https://a.b заходите"))
        c.send = AsyncMock(return_value=MagicMock(id=9))
        self.assertIn("опубликован", await go())

    async def test_protocol(self):
        """С-83: архива нет — протокол уходит закрывшему; сохранить некуда — канал не удаляется. Переписка — целиком."""
        from cogs.diplomacy import Diplomacy
        cog = Diplomacy.__new__(Diplomacy)
        cog.bot, asked = self.bot, []
        self.bot.ai_for = lambda g: MagicMock(on=False)
        room = text_channel(80)
        room.guild, room.delete, room.set_permissions = self.g, AsyncMock(), AsyncMock()
        who = MagicMock()
        room.overwrites = {who: discord.PermissionOverwrite(send_messages=True)}
        self.g.me = MagicMock()

        async def history(limit=None, oldest_first=False):
            asked.append(limit)
            for n in range(900)[:limit]:
                yield MagicMock(created_at=now(), content=f"слово{n}", attachments=[])
        room.history = history
        self.g.get_channel.return_value = room
        self.db.q("INSERT INTO negotiations(channel_id,guild_id,family,requester_id,purpose,created_at) VALUES(80,?,'Петровы',5,'мир','')", GID)
        self.channel()
        with patch("cogs.diplomacy.asyncio.sleep", AsyncMock()), patch("cogs.diplomacy.livepanel.touch"):
            self.lead.send.side_effect = fail(403)
            with self.assertLogs("family-bot.diplo", "WARNING"):
                await cog.close_room(press(self.lead, guild=self.g), 80, "договорились")
            room.delete.assert_not_awaited()
            self.assertIs(room.set_permissions.await_args.kwargs["overwrite"].send_messages, False)
            self.lead.send = AsyncMock()
            await cog.close_room(press(self.lead, guild=self.g), 80, "договорились")
        room.delete.assert_awaited_once()
        kw = self.lead.send.await_args.kwargs
        self.assertIn("договорились", kw["embed"].description)
        self.assertIn("слово899", kw["file"].fp.read().decode())


class Libs(unittest.TestCase):
    def test_pc(self):
        """С-204: на ПК библиотеки ставятся под новый код, а сорвавшаяся установка повторяется."""
        from tools import run_pc
        with tempfile.TemporaryDirectory() as d, patch.object(run_pc, "ROOT", d), patch.object(run_pc, "LOG", os.path.join(d, "log")), \
                patch.object(run_pc, "LIBS", os.path.join(d, ".local", "sha")), patch("builtins.print"), \
                patch.object(run_pc.subprocess, "run") as pip:
            req = os.path.join(d, "requirements.txt")

            def start(code, text="a==1"):
                with open(req, "w", encoding="utf-8") as f:
                    f.write(text)
                pip.return_value.returncode = code
                run_pc.libs()
                return pip.call_count
            self.assertEqual([start(1), start(0), start(0), start(0, "a==2")], [1, 2, 2, 3])


if __name__ == "__main__":
    unittest.main()
