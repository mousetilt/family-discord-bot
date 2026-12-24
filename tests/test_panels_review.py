"""Находки враждебной проверки живых панелей (2026.12.24): каждая — отдельным тестом."""
import asyncio
import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))

import aiohttp
import discord

from cogs import applications, hub, staff
from core import livepanel, surname
from core.botcore import now
from tests import test_boosts, test_hub_panels, test_quest, test_rooms
from tests.discord_stand import CREATOR, GID, STREAM
from tests.test_rooms import FRIEND, GUEST, LEAD, OTHER, OWNER

BROKEN = aiohttp.ServerDisconnectedError()  # не наследует ни DiscordException, ни OSError


class Rooms(test_rooms.RoomCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        door = self.s.bot.get_channel(CREATOR)  # гостям «Создать комнату» закрыт, как на настоящем сервере
        await door.set_permissions(self.s.guild.default_role, connect=False)
        await door.set_permissions(self.s.guild.get_role(501), connect=True)
        await self.s.settle()

    async def strip(self, uid):
        """С человека сняли все роли."""
        self.s.people[uid]["roles"] = []
        self.s.event("guild_member_update", {**self.s.people[uid], "guild_id": str(GID)})
        await self.s.settle()
        return self.s.guild.get_member(uid)

    async def expel(self, uid):
        m = await self.strip(uid)
        await self.cog.on_family_event(self.s.guild, "expelled", {"member": m})
        await self.s.settle()
        return m

    async def test_expelled_owner_loses_room(self):
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        m = await self.expel(OWNER)
        self.assertEqual(self.row()["owner_id"], FRIEND)
        self.assertIn("не твоя комната", await self.click(OWNER, "kick"))
        self.assertIsNot(self.ch.overwrites_for(m).manage_channels, True)
        self.assertIn("Закрыл", await self.click(FRIEND, "lock"))

    async def test_expelled_owner_alone(self):
        await self.make()
        await self.expel(OWNER)
        self.assertIsNone(self.row())
        self.assertIsNone(self.s.bot.get_channel(self.rid))

    async def test_without_event_he_still_cannot(self):
        """Роли сняли руками, события «исключили» не было — кнопки всё равно не слушаются."""
        await self.make()
        await self.strip(OWNER)
        self.assertIn("не твоя комната", await self.click(OWNER, "hide"))

    async def test_not_given_to_guest(self):
        await self.make()
        await self.pick(OWNER, "allow", GUEST)
        await self.s.enter(GUEST, self.rid)
        self.assertIn("только тому, кто в семье", await self.pick(OWNER, "give", GUEST))
        self.assertEqual(self.row()["owner_id"], OWNER)

    async def test_lead_sees_hidden_room(self):
        await self.make()
        self.assertIn("руководство", await self.click(OWNER, "hide"))
        await self.s.settle()
        self.assertTrue(self.can(LEAD, "view_channel") and self.can(LEAD))
        self.assertFalse(self.can(OTHER, "view_channel"))
        self.assertIn("Показать", self.buttons())
        await self.click(LEAD, "show")
        await self.s.settle()
        self.assertTrue(self.can(OTHER, "view_channel"))
        self.assertIn("Скрыть", self.buttons())

    async def test_lost_connection_is_not_final(self):
        await self.make()
        with patch.object(discord.PartialMessage, "edit", AsyncMock(side_effect=BROKEN)), self.assertLogs("bot.voice_rooms", "WARNING"):
            await self.click(OWNER, "lock")
            await self.s.settle(0.1)
        self.assertIn("Закрыть", self.buttons())
        self.cog.poke(self.rid)
        await self.s.settle(0.1)
        self.assertIn("Открыть", self.buttons())

    async def test_stream_from_before_update(self):
        await self.make(STREAM)
        self.s.bot.db.q("UPDATE temp_voice SET private=NULL WHERE channel_id=?", self.rid)
        said = await self.cog.act(self.s.guild, self.rid, self.s.guild.get_member(OWNER), "unlock")
        self.assertIn("закрытый стрим", said)
        self.assertEqual(self.row()["private"], 1)
        self.assertFalse(self.can(OTHER))


class Boosts(test_boosts.BoostCase):
    async def test_everyone_in_hall(self):
        hall = [MagicMock(mention=f"<@{100 + i}>", premium_since=None) for i in range(12)]
        with patch.object(self.cog, "boosters", lambda g: hall):
            text = self.cog.panel_embed(self.g, True).description
        self.assertIn("Ещё в Зале почёта", text)
        self.assertNotIn("<@106>", text)  # эти семеро уже на картинке
        self.assertTrue(all(f"<@{100 + i}>" in text for i in range(7, 12)))
        self.assertNotIn("Ещё в Зале", self.cog.panel_embed(self.g, True).description)

    async def test_no_right_for_files(self):
        with patch.object(discord.TextChannel, "permissions_for", lambda *_: discord.Permissions(send_messages=True)):
            kw = await self.cog._kw(self.g)
        self.assertNotIn("file", kw)
        self.assertIn("Бустов", kw["embed"].description)

    async def test_lost_connection(self):
        await self.cog.post_panels(self.g, False)
        self.s.guild_update(premium_subscription_count=9)
        with patch.object(discord.PartialMessage, "edit", AsyncMock(side_effect=BROKEN)), self.assertLogs("family-bot.boosts", "WARNING"):
            await self.cog.refresh(self.g)
        n = len(self.s.sent("PATCH", "/messages/"))
        await self.cog.refresh(self.g)
        self.assertEqual(len(self.s.sent("PATCH", "/messages/")), n + 1)

    async def test_old_thanks_deep_in_chat(self):
        """Бустит полгода: благодарность давно не среди последних сообщений — ищем вокруг дня буста."""
        asked, since = [], now() - dt.timedelta(days=180)

        async def history(**kw):
            asked.append(kw)
            yield len(asked)
        with patch.object(self.cog, "boosters", lambda g: [MagicMock(premium_since=since), MagicMock(premium_since=now())]):
            got = [m async for m in self.cog.old_messages(self.g, MagicMock(history=history))]
        self.assertEqual(got, [1, 2])
        self.assertIs(asked[0]["oldest_first"], False)
        self.assertEqual(asked[1]["around"], since)


class Database(test_quest.Base):
    async def fill(self, uid, bank, target=None):
        await self.cog.save(self.inter(uid), 5, 0, {"t:bank": bank, "t:phone": "555"}, target)
        await self.drain()

    async def test_changed_answer_is_always_told(self):
        await self.fill(50, "777", 7)
        await self.fill(7, "111")  # человек проверил и поправил
        await self.fill(50, "999", 7)
        self.assertEqual(self.m.send.await_count, 2)
        said = str(self.bot.log.await_args_list[-1].args[1:])
        self.assertIn("Заменил ответы: Игровой банковский счёт", said)
        self.assertNotIn("999", said)
        await self.fill(50, "1000", 7)  # и третий раз подряд — тоже
        self.assertEqual(self.m.send.await_count, 3)

    async def test_no_right_for_files(self):
        self.boards = True
        with patch.object(livepanel, "picture", AsyncMock(return_value=b"jpg")):
            for allowed in (True, False):
                self.ch.permissions_for.return_value.attach_files = allowed
                parts = self.cog.split(self.g)
                kw = await self.cog.face(self.g, parts, self.cog.board(self.g, parts))
                self.assertEqual("file" in kw, allowed)


class Exam(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        q = {"question": "?", "options": ["а", "б"], "correct": 0}
        self.s = applications.ExamSession(7, 1, [q] * 3, 1, conf={"n": 3, "pass": 2, "time": 10, "retry": 5})
        self.cog = MagicMock(time_up=AsyncMock())
        self.first, self.second = (applications.StartExamView(self.cog, self.s) for _ in range(2))

    async def start(self, view):
        i = MagicMock()
        i.response.edit_message = AsyncMock()
        await view.go.callback(i)
        return i.response.edit_message

    async def test_second_window_keeps_time(self):
        await self.start(self.first)
        self.s.started -= dt.timedelta(minutes=5)
        was = self.s.started
        (await self.start(self.second)).assert_awaited_once()
        self.assertEqual(self.s.started, was)
        self.s.started -= dt.timedelta(minutes=6)
        (await self.start(self.second)).assert_not_awaited()
        self.cog.time_up.assert_awaited_once()

    async def test_finished(self):
        await self.start(self.first)
        self.s.idx = 3
        self.assertIn("закончен", (await self.start(self.second)).await_args.kwargs["content"])


class Helper(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for box in (livepanel._reg, livepanel._wait, livepanel._seen, livepanel._ava):
            box.clear()

    async def test_avatar_errors_and_size(self):
        for answer in (BROKEN, aiohttp.ClientPayloadError("обрыв"), asyncio.TimeoutError(), b"x" * (livepanel.AVA_MAX + 1)):
            m = MagicMock(id=1)
            m.display_avatar.replace.return_value.read = AsyncMock(side_effect=[answer] if isinstance(answer, bytes) else answer)
            self.assertEqual(await livepanel.avatars([m]), {1: None})
        m.display_avatar.replace.assert_called_with(size=128, format="webp")  # у анимированной — неподвижный кадр, а не весь GIF
        self.assertFalse(livepanel._ava)

    async def test_text_panels_update_too(self):
        bot, fn = MagicMock(), AsyncMock()
        bot.feature.return_value = False
        bot.spawn = lambda c, name=None: asyncio.get_running_loop().create_task(c)
        livepanel.register("selfroles", fn)
        livepanel.touch(bot, MagicMock(id=3), "selfroles", delay=0)
        await asyncio.sleep(0.02)
        fn.assert_awaited_once()


class Roster(unittest.IsolatedAsyncioTestCase):
    async def test_change_while_drawing(self):
        bot, g = MagicMock(), MagicMock(id=5)
        bot.spawn = lambda c, name=None: asyncio.get_running_loop().create_task(c)
        with patch.object(staff.Staff, "vacation_loop", MagicMock()):
            cog = staff.Staff(bot)
        going, go, real = asyncio.Event(), asyncio.Event(), asyncio.sleep

        async def update(*_):
            going.set()
            await go.wait()
        with patch.object(livepanel, "update", AsyncMock(side_effect=update)) as up, patch.object(staff.asyncio, "sleep", lambda _s: real(0)):
            cog.schedule_roster(g)
            await going.wait()
            cog.schedule_roster(g)  # роль сменили, пока первая картинка рисуется
            go.set()
            for _ in range(20):
                await real(0)
            self.assertEqual(up.await_count, 2)


class Hub(test_hub_panels.Base):
    async def test_old_duplicates_leave_together(self):
        db, gid = self.w.db, test_hub_panels.GID
        for uid, static in ((777, None), (777, "55"), (None, "55"), (888, None)):
            db.q("INSERT INTO blacklist(guild_id, discord_id, static_id, nick, reason, added_by, created_at) VALUES(?,?,?,?,?,?,?)",
                 gid, uid, static, "x", "слив", 1, now().isoformat())
        ids = [r["id"] for r in db.all("SELECT id FROM blacklist ORDER BY id")]
        self.assertTrue(await self.bl.take_out(self.w.g, self.boss, ids[1]))
        self.assertEqual([r["discord_id"] for r in db.all("SELECT * FROM blacklist WHERE active=1")], [888])
        db.q("UPDATE blacklist SET active=1, discord_id=NULL, static_id=NULL")  # записи только по нику друг друга не снимают
        await self.bl.take_out(self.w.g, self.boss, ids[0])
        self.assertEqual(db.one("SELECT COUNT(*) n FROM blacklist WHERE active=1")["n"], 3)

    async def test_garage_numbers_under_picture(self):
        gar = self.w.cogs["Garage"] = MagicMock()
        gar.cars.return_value = list(range(1, 400))
        gar.line.side_effect = lambda g, v: f"`№{v}` **Elegy** — <@{v}>"
        text = hub.channel_embed(self.bot, self.w.g, "garage", short=True).description
        self.assertIn("`№1` **Elegy** — <@1>", text)
        self.assertIn("и ещё", text)
        self.assertLess(len(text), 4096)
        gar.cars.return_value = []
        self.assertNotIn("№", hub.channel_embed(self.bot, self.w.g, "garage", short=True).description)


class Surname(unittest.TestCase):
    def test_order_and_unknown(self):
        for nick, want in {
            "Цой Виктор": "Виктор Ульянов [77]", "Маркарян Арсен": "Арсен Ульянов [77]", "Шевчук Мария": "Мария Ульянова [77]",
            "Мельник Анна": "Анна Ульянова [77]", "Koval Ivan": "Ivan Ulyanov [77]", "Ким Алексей": None, "Смит Джон": None,
            "Violet_Black": "Violet Ulyanova [77]", "Akira_Sato": "Akira Ulyanov [77]", "Harper_Lee": "Harper Ulyanova [77]",
            "Zorblax_Kane": None, "Jordan_Belfort": None, "Роман Петров": "Роман Ульянов [77]", "Лев Толстой": "Лев Ульянов [77]",
        }.items():
            with self.subTest(nick):
                self.assertEqual(surname.change(nick, "Ульяновы", "Имя Фамилия [ID]", "77"), want)


if __name__ == "__main__":
    unittest.main()
