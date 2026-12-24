# -*- coding: utf-8 -*-
"""Личные комнаты: панель с кнопками, права закрытой и скрытой комнаты, передача, стрим, уборка. Настоящая библиотека, без сети."""
import asyncio
import json
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import livepanel, rooms
from core.db import DB
from tests.discord_stand import ALLOW, BOT, CATEGORY, CREATOR, GID, LOGS, ROLES, STREAM, Stand, fail

OWNER, FRIEND, LEAD, OTHER, GUEST = 1, 2, 3, 4, 5
PICTURE = livepanel.picture


class RoomCase(unittest.IsolatedAsyncioTestCase):
    """Сервер с четырьмя людьми семьи (LEAD — совет) и гостем; картинки не рисуем — проверяем, что они приложены."""

    async def asyncSetUp(self):
        livepanel._seen.clear()
        s = self.s = Stand()
        for uid, name, roles in ((OWNER, "Никита Ульянов", ["member"]), (FRIEND, "Мария", ["member"]), (LEAD, "Советник", ["leader"]),
                                 (OTHER, "Пётр", ["member"]), (GUEST, "Гость", [])):
            s.person(uid, name, roles)
        await s.start()
        self.addAsyncCleanup(s.stop)
        await s.bot.load_extension("cogs.voice_rooms")
        self.vr, self.cog = sys.modules["cogs.voice_rooms"], s.bot.get_cog("VoiceRooms")
        self.draw = AsyncMock(return_value=b"jpg")
        for p in (patch.object(self.vr, "PANEL_SEC", 0.01), patch.object(livepanel, "picture", self.draw)):
            p.start()
            self.addCleanup(p.stop)

    async def make(self, where=CREATOR, uid=OWNER):
        """Человек зашёл в «➕ Создать комнату» (или «🔴 Закрытый стрим») → id его новой комнаты."""
        await self.s.enter(uid, where)
        await self.s.settle()
        self.rid = self.s.voice[uid]
        return self.rid

    @property
    def ch(self):
        return self.s.bot.get_channel(self.rid)

    def row(self):
        return self.cog.row(self.rid)

    def can(self, uid, what="connect"):
        """Может ли человек сам: connect — зайти (и видит), view_channel — видеть комнату. Права считает сама библиотека."""
        p = self.ch.permissions_for(self.s.guild.get_member(uid))
        return getattr(p, what) and p.view_channel

    def panel(self):
        return self.s.messages.get(self.row()["panel_id"])

    def buttons(self):
        return [c["label"] for r in self.panel()["components"] for c in r["components"]]

    async def click(self, uid, a, values=None):
        return await self.s.click(uid, f"vr:{a}:{self.rid}", values)

    async def pick(self, uid, a, *values):
        await self.click(uid, a)
        return await self.click(uid, f"set_{a}", values)


class Panel(RoomCase):
    async def test_new_room_gets_panel(self):
        await self.make()
        p = self.panel()
        self.assertEqual(p["content"], "<@1>, это твоя комната.")
        self.assertEqual([a["filename"] for a in p["attachments"]], ["panel.jpg"])
        self.assertEqual(self.buttons(), ["Закрыть", "Скрыть", "Лимит", "Имя", "Пустить", "Выгнать", "Передать", "Удалить"])
        text = p["embeds"][0]["description"]
        self.assertNotIn("image", p["embeds"][0])  # картинка — отдельным вложением над текстом
        self.assertNotIn("Мест", text)  # что нарисовано, словами не повторяем
        self.assertEqual([(n, sub) for n, _, sub in self.draw.await_args.args[3]["people"]], [("Никита Ульянов", "хозяин")])
        ids = [c["custom_id"] for r in p["components"] for c in r["components"]]
        self.assertIn(f"vr:lock:{self.rid}", ids)
        self.assertTrue(all(len(i) <= 100 for i in ids))

    async def test_real_picture(self):
        """Настоящая картинка — из настоящих данных комнаты."""
        self.draw.side_effect = PICTURE
        await self.make()
        await self.s.settle(1)
        body, files = self.s.sent("POST", f"/channels/{self.rid}/messages")[0]
        self.assertEqual(files, ["panel.jpg"])
        self.assertIn("<@1>", body["content"])

    async def test_only_owner_and_lead(self):
        await self.make()
        for a in ("lock", "hide", "limit", "name", "allow", "kick", "give", "delete"):
            self.assertIn("не твоя комната", await self.click(OTHER, a), a)
        self.assertTrue(self.can(FRIEND))
        self.assertIn("Закрыл", await self.click(LEAD, "lock"))
        self.assertFalse(self.can(FRIEND))

    async def test_rights_checked_on_second_step(self):
        """Окно и список открыл хозяин, а комнату тем временем передали: старые кнопки больше не слушаются."""
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        await self.click(OWNER, "name")
        await self.click(OWNER, "limit")
        await self.click(OWNER, "delete")
        self.s.bot.db.q("UPDATE temp_voice SET owner_id=? WHERE channel_id=?", FRIEND, self.rid)
        for said in (await self.s.submit(OWNER, "Моя"), await self.click(OWNER, "set_limit", [2]), await self.click(OWNER, "sure")):
            self.assertIn("не твоя комната", said)
        self.assertEqual((self.ch.name, self.ch.user_limit), ("🔊 Никита Ульянов", 0))

    async def test_changes_glue(self):
        """Зашли и вышли много раз подряд — панель правится не чаще положенного и в конце показывает правду."""
        await self.make()
        n = len(self.s.sent("PATCH", "/messages/"))
        with patch.object(self.vr, "PANEL_SEC", 0.2):
            self.cog.poke(self.rid)
            for _ in range(6):
                for uid in (FRIEND, OTHER):
                    self.s.sit(uid, self.rid)
                    await asyncio.sleep(0.01)
                    self.s.sit(uid, None)
                    await asyncio.sleep(0.01)
            self.s.sit(OTHER, self.rid)
            await self.s.settle(0.5)
        self.assertLessEqual(len(self.s.sent("PATCH", "/messages/")) - n, 4)
        self.assertEqual([p[0] for p in self.draw.await_args.args[3]["people"]], ["Никита Ульянов", "Пётр"])

    async def test_same_state_is_not_sent_twice(self):
        await self.make()
        n = len(self.s.log)
        for _ in range(3):
            self.cog.poke(self.rid)
            await self.s.settle()
        self.assertEqual(len(self.s.log), n)

    async def test_text_without_pictures(self):
        """Тумблер картинок выключен — панель словами и теми же кнопками; выключили позже — картинка снимается."""
        await self.make()
        from core import family
        family.set_action(self.s.bot.db, GID, "service", "boards", False)
        await self.click(OWNER, "lock")
        await self.s.settle()
        p = self.panel()
        self.assertEqual((p["attachments"], len(self.buttons())), ([], 8))
        for part in ("**Хозяин:** <@1>", "**Вход:** закрыт", "без лимита", "**Сейчас в комнате:** <@1>", "удалится сама"):
            self.assertIn(part, p["embeds"][0]["description"])
        self.assertIn("Личная комната", p["embeds"][0]["title"])

    async def test_changed_by_hand(self):
        """Хозяин поменял лимит и имя в самом Discord — панель это покажет."""
        await self.make()
        await self.ch.edit(name="Дача", user_limit=7)
        await self.s.settle()
        d = self.draw.await_args.args[3]
        self.assertEqual((d["name"], d["limit"]), ("Дача", 7))

    async def test_deleted_by_hand_and_restart(self):
        """Панель удалили руками — сама она не возвращается; после перезапуска у живой комнаты появляется."""
        await self.make()
        del self.s.messages[self.row()["panel_id"]]
        await self.s.enter(FRIEND, self.rid)
        await self.s.settle()
        self.assertEqual(self.row()["panel_id"], 0)
        await self.s.enter(OTHER, self.rid)
        self.assertEqual(self.row()["panel_id"], 0)
        await self.cog.on_ready()
        await self.s.settle()
        self.assertEqual(len(self.buttons()), 8)
        old = self.row()["panel_id"]
        await self.cog.on_ready()
        await self.s.settle()
        self.assertEqual(self.row()["panel_id"], old)  # панель на месте — вторая не нужна
        del self.s.messages[old]  # а эту удалили, пока бот лежал
        await self.cog.on_ready()
        await self.s.settle()
        self.assertNotEqual(self.row()["panel_id"], old)
        self.assertEqual(len(self.buttons()), 8)

    async def test_room_from_before_update(self):
        """Комнаты, созданные до обновления: панель появляется, закрытый стрим узнаём по правам хозяина."""
        await self.make(STREAM)
        stream = self.rid
        await self.make(uid=FRIEND)
        self.s.bot.db.q("UPDATE temp_voice SET private=NULL, panel_id=NULL")
        self.s.messages.clear()
        await self.cog.on_ready()
        await self.s.settle()
        self.assertEqual((self.row()["private"], self.buttons()[0]), (0, "Закрыть"))
        self.rid = stream
        self.assertEqual((self.row()["private"], self.buttons()[0]), (1, "Скрыть"))

    async def test_no_rights_for_files(self):
        """Боту нельзя прикладывать файлы — панель всё равно встаёт, словами."""
        self.s.channels[CATEGORY]["permission_overwrites"].append(
            {"id": str(ROLES["bot"]), "type": 0, "allow": str(ALLOW.value), "deny": str(discord.Permissions(attach_files=True).value)})
        self.s.event("channel_update", self.s.channels[CATEGORY])
        self.s.roles[-1]["permissions"] = str(int(self.s.roles[-1]["permissions"]) & ~discord.Permissions(attach_files=True).value)
        self.s.guild_update()
        await self.make()
        self.assertEqual(self.panel()["attachments"], [])
        self.assertIn("**Вход:**", self.panel()["embeds"][0]["description"])


class Access(RoomCase):
    """Кто видит комнату и кто может зайти — считает сама discord.py по правам, которые отправил бот."""

    async def test_lock(self):
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        self.assertIn("Закрыл", await self.click(OWNER, "lock"))
        await self.s.settle()
        self.assertEqual({u: self.can(u) for u in (OWNER, FRIEND, BOT, OTHER, LEAD, GUEST)},
                         {OWNER: True, FRIEND: True, BOT: True, OTHER: False, LEAD: False, GUEST: False})
        self.assertTrue(self.can(OTHER, "view_channel"))  # закрыта — не значит скрыта
        self.assertIn("Открыть", self.buttons())
        await self.s.enter(FRIEND, None)
        self.assertTrue(self.can(FRIEND))  # был внутри — может вернуться
        # второе нажатие на ту же (старую) кнопку комнату не открывает
        await self.s.click(OWNER, f"vr:lock:{self.rid}", message={**self.panel(), "components": [
            {"type": 1, "components": [{"type": 2, "custom_id": f"vr:lock:{self.rid}", "style": 2, "label": "Закрыть"}]}]})
        self.assertFalse(self.can(OTHER))
        self.assertIn("Открыл", await self.click(OWNER, "unlock"))
        self.assertTrue(self.can(OTHER))
        self.assertFalse(self.can(GUEST))

    async def test_hide(self):
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        await self.pick(OWNER, "allow", GUEST)
        self.assertIn("Спрятал", await self.click(OWNER, "hide"))
        await self.s.settle()
        self.assertEqual({u: self.can(u) for u in (OWNER, FRIEND, BOT, GUEST, OTHER, LEAD)},
                         {OWNER: True, FRIEND: True, BOT: True, GUEST: True, OTHER: False, LEAD: True})
        self.assertFalse(self.can(OTHER, "view_channel"))
        self.assertIn("Показать", self.buttons())
        self.assertTrue(self.draw.await_args.args[3]["hidden"])
        await self.click(OWNER, "lock")
        self.assertIn("не видно в списке", await self.click(OWNER, "unlock"))
        self.assertFalse(self.can(OTHER))
        await self.click(OWNER, "lock")
        self.assertIn("Вход закрыт", await self.click(OWNER, "show"))
        self.assertTrue(self.can(OTHER, "view_channel"))
        self.assertFalse(self.can(OTHER))

    async def test_two_presses_before_event(self):
        """«Закрыть» и «Скрыть» почти разом, событие Discord опоздало: одно нажатие не должно стереть другое."""
        await self.make()
        self.s.hold = True
        await asyncio.gather(*(self.cog.act(self.s.guild, self.rid, self.s.guild.get_member(u), op)
                               for u, op in ((OWNER, "lock"), (LEAD, "hide"))))
        self.s.deliver()
        self.assertTrue(self.cog.shut(self.ch, "connect") and self.cog.shut(self.ch, "view_channel"))

    async def test_ban_survives_lock_and_unlock(self):
        """С-241: выгнали, закрыли, открыли — выгнанный так и не зайдёт, а кого пустили — зайдёт."""
        await self.make()
        await self.s.enter(OTHER, self.rid)
        self.assertIn("больше не зайдут: <@4>", await self.pick(OWNER, "kick", OTHER))
        self.assertIsNone(self.s.voice[OTHER])
        await self.pick(OWNER, "allow", GUEST)
        for a in ("lock", "unlock"):
            await self.click(OWNER, a)
            self.assertFalse(self.can(OTHER), a)
            self.assertTrue(self.can(GUEST), a)
        self.assertIn("Могут зайти", await self.pick(OWNER, "allow", OTHER))  # пустить снова — запрет снимается
        self.assertTrue(self.can(OTHER))

    async def test_inside_once_is_not_forever(self):
        """Был внутри при первом закрытии, ушёл, комнату открыли и закрыли снова — больше не свой."""
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        await self.click(OWNER, "lock")
        await self.s.enter(FRIEND, None)
        await self.click(OWNER, "unlock")
        await self.click(OWNER, "lock")
        self.assertFalse(self.can(FRIEND))
        self.assertTrue(self.can(OWNER))

    async def test_moved_guest(self):
        """Перенесли гостя в закрытую комнату — говорит, пока внутри; «Пустить» после этого держится и на выходе (М-26)."""
        await self.make()
        await self.click(OWNER, "lock")
        await self.s.enter(GUEST, self.rid)
        self.assertTrue(self.can(GUEST, "speak"))
        await self.s.enter(GUEST, None)
        self.assertFalse(self.can(GUEST))
        await self.s.enter(GUEST, self.rid)
        await self.pick(OWNER, "allow", GUEST)
        await self.s.enter(GUEST, None)
        self.assertTrue(self.can(GUEST))

    async def test_kick(self):
        await self.make()
        self.assertIn("некого", await self.click(OWNER, "kick"))
        await self.s.enter(FRIEND, self.rid)
        await self.s.enter(OTHER, self.rid)
        await self.click(OWNER, "kick")
        opts = [o["value"] for o in self.s.shown()[0]["components"][0]["components"][0]["options"]]
        self.assertEqual(opts, ["2", "4"])  # только те, кто внутри, без хозяина и бота
        self.assertIn("<@2>, <@4>", await self.click(OWNER, "set_kick", [FRIEND, OTHER]))
        self.assertEqual((self.s.voice[FRIEND], self.s.voice[OTHER]), (None, None))
        self.assertIn("хозяин", await self.cog.act(self.s.guild, self.rid, self.s.guild.get_member(LEAD), "kick", OWNER))
        self.assertTrue(self.can(OWNER))

    async def test_kick_when_move_fails(self):
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        self.s.broken[("PATCH", "/members/")] = fail(403, 50013)
        self.assertIn("Отключить не вышло: <@2>", await self.pick(OWNER, "kick", FRIEND))
        self.assertFalse(self.can(FRIEND))

    async def test_give_by_lead(self):
        """Передаёт руководство: права снимаются с прежнего хозяина, а не с нажавшего."""
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        await self.pick(OWNER, "allow", LEAD)
        await self.click(OWNER, "lock")
        self.assertIn("теперь у <@2>", await self.pick(LEAD, "give", FRIEND))
        await self.s.settle()
        self.assertEqual(self.row()["owner_id"], FRIEND)
        self.assertTrue(self.can(FRIEND, "manage_channels"))
        self.assertFalse(self.can(OWNER, "manage_channels"))
        self.assertTrue(self.can(OWNER))  # он ещё внутри закрытой комнаты — сможет вернуться
        self.assertTrue(self.can(LEAD))   # нажавшего пускали отдельно — его доступ на месте
        self.assertIn("не твоя", await self.click(OWNER, "unlock"))
        self.assertIn("<@2>, это твоя комната", self.panel()["content"])
        said = [b["content"] for b, _ in self.s.sent("POST", f"/channels/{self.rid}/messages")]
        self.assertTrue(any("<@2>, теперь это твоя комната" in x for x in said))

    async def test_give_open_room_and_wrong_people(self):
        await self.make()
        self.assertIn("некому", await self.click(OWNER, "give"))
        act = self.cog.act
        me = self.s.guild.get_member(OWNER)
        self.assertIn("кто сейчас в комнате", await act(self.s.guild, self.rid, me, "give", OTHER))
        self.assertIn("Кому передать", await act(self.s.guild, self.rid, me, "give", None))
        self.assertIn("и так хозяин", await act(self.s.guild, self.rid, me, "give", me))
        await self.s.enter(OTHER, self.rid)
        await self.pick(OWNER, "give", OTHER)
        self.assertNotIn(OWNER, [t.id for t in self.ch.overwrites])  # комната открыта — личные права прежнему не нужны
        self.assertTrue(self.can(OWNER))

    async def test_bot_without_some_right(self):
        """У бота нет права на стрим: Discord отклонил бы весь запрос — просим только то, что бот может дать."""
        self.s.roles[-1]["permissions"] = str(int(self.s.roles[-1]["permissions"]) & ~discord.Permissions(stream=True).value)
        self.s.guild_update()
        await self.make(STREAM)
        self.assertEqual(self.ch.name, "🔴 Стрим · Никита Ульянов")
        self.assertTrue(self.can(OWNER, "manage_channels"))
        self.assertIn("Спрятал", await self.click(OWNER, "hide"))


class PrivateStream(RoomCase):
    async def test_open_does_not_make_it_public(self):
        await self.make(STREAM)
        self.assertEqual(self.buttons(), ["Скрыть", "Лимит", "Имя", "Пустить", "Выгнать", "Передать", "Удалить"])
        self.assertIn("закрытый стрим", self.panel()["content"])
        self.assertIn("пусти, кого хочешь", self.panel()["embeds"][0]["description"])
        self.assertTrue(self.draw.await_args.args[3]["private"])
        me = self.s.guild.get_member(OWNER)
        self.assertIn("закрытый стрим", await self.cog.act(self.s.guild, self.rid, me, "unlock"))
        self.assertIn("и так закрыт", await self.cog.act(self.s.guild, self.rid, me, "lock"))
        for a in ("hide", "show"):
            await self.click(OWNER, a)
            self.assertFalse(self.can(OTHER), a)
        self.assertTrue(self.can(OTHER, "view_channel"))
        self.assertTrue(self.can(OWNER, "stream"))
        await self.pick(OWNER, "allow", OTHER)
        self.assertTrue(self.can(OTHER))

    async def test_name_keeps_mark_and_new_owner_can_stream(self):
        await self.make(STREAM)
        await self.click(OWNER, "name")
        self.assertIn("Кино", await self.s.submit(OWNER, "🔊 Кино"))
        self.assertEqual(self.ch.name, "🔴 Кино")
        await self.s.enter(FRIEND, self.rid)
        await self.pick(OWNER, "give", FRIEND)
        self.assertTrue(self.ch.overwrites_for(self.s.guild.get_member(FRIEND)).stream)


class Actions(RoomCase):
    async def test_one_function_for_everything(self):
        """Кнопка, команда и речь дают одно и то же."""
        got = []
        for way in ("кнопка", "команда", "речь"):
            await self.make()
            me = self.s.guild.get_member(OWNER)
            if way == "кнопка":
                said = await self.click(OWNER, "lock")
            elif way == "речь":
                said = await self.cog.room_speech(me, "lock")
            else:
                inter = MagicMock(user=me, guild=self.s.guild, response=AsyncMock(), followup=AsyncMock())
                inter.response.is_done = MagicMock(return_value=False)
                await self.cog.r_lock.callback(self.cog, inter)
                inter.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)  # С-1: сначала ответить
                said = inter.followup.send.await_args.args[0]
            got.append((said, sorted((t.id, str(dict(p))) for t, p in self.ch.overwrites.items())))
            await self.s.enter(OWNER, None)
        self.assertEqual(got[0], got[1])
        self.assertEqual(got[0], got[2])

    async def test_speech(self):
        me = self.s.guild.get_member(OWNER)
        self.assertIn("Зайди в свою", await self.cog.room_speech(me, "lock"))
        await self.make()
        say = self.cog.room_speech
        self.assertIn("3 места", await say(me, "limit", "3"))
        self.assertIn("99 мест", await say(me, "limit", 1000))
        self.assertIn("без лимита", await say(me, "limit", None))
        self.assertIn("от 0 до 99", await say(me, "limit", "много"))
        self.assertIn("Спрятал", await say(me, "hide"))
        self.assertIn("Как назвать", await say(me, "name", "  "))
        for op in ("delete", "kick", "give", "row", ""):  # опасное и непонятное — только кнопками
            self.assertIn("Что сделать", await say(me, op, OTHER))
        self.assertIn("не твоя", await self.cog.act(self.s.guild, self.rid, self.s.guild.get_member(OTHER), "lock"))

    async def test_limit(self):
        await self.make()
        await self.click(OWNER, "limit")
        opts = self.s.shown()[0]["components"][0]["components"][0]["options"]
        self.assertEqual([o["value"] for o in opts], ["0", "2", "3", "4", "5", "6", "8", "10", "15", "20"])
        self.assertEqual([o["value"] for o in opts if o.get("default")], ["0"])
        self.assertIn("8 мест", await self.click(OWNER, "set_limit", [8]))
        self.assertEqual(self.ch.user_limit, 8)

    async def test_rename_twice_in_ten_minutes(self):
        """Discord даёт две смены имени за 10 минут: третью не просим, а честно говорим, когда можно."""
        await self.make()
        me, act = self.s.guild.get_member(OWNER), self.cog.act
        for name in ("Кухня", "Дача"):
            self.assertIn(name, await act(self.s.guild, self.rid, me, "name", name))
        self.assertIn("уже так", await act(self.s.guild, self.rid, me, "name", "Дача"))
        n = len(self.s.sent("PATCH", f"/channels/{self.rid}"))
        self.assertIn("через 10 мин", await act(self.s.guild, self.rid, me, "name", "Баня"))
        self.assertEqual(len(self.s.sent("PATCH", f"/channels/{self.rid}")), n)
        self.cog.mem(self.rid).renames = [0, 0]
        with patch.object(self.vr, "NAME_WAIT", 0.01), patch.object(discord.VoiceChannel, "edit", lambda *a, **k: asyncio.sleep(5)):
            self.assertIn("попробуй позже", await act(self.s.guild, self.rid, me, "name", "Баня"))

    async def test_delete_after_confirm(self):
        await self.make()
        await self.s.enter(FRIEND, self.rid)
        self.assertIn("Удалить «Никита Ульянов»?", await self.click(OWNER, "delete"))
        self.assertIn(self.rid, self.s.channels)
        self.assertIn("Удаляю", await self.click(OWNER, "sure"))
        self.assertNotIn(self.rid, self.s.channels)
        self.assertIsNone(self.s.voice[FRIEND])
        # от комнаты ничего не осталось: ни в базе, ни в памяти
        self.assertIsNone(self.row())
        self.assertNotIn(self.rid, self.cog.mems)
        self.assertNotIn((GID, f"room:{self.rid}"), livepanel._seen)
        self.assertIn("уже нет", await self.cog.act(self.s.guild, self.rid, self.s.guild.get_member(OWNER), "lock"))

    async def test_delete_fails(self):
        await self.make()
        await self.click(OWNER, "delete")
        self.s.broken[("DELETE", f"/channels/{self.rid}")] = fail(500)
        self.assertIn("Не вышло удалить", await self.click(OWNER, "sure"))
        self.assertIsNotNone(self.row())

    async def test_discord_error_is_told(self):
        await self.make()
        self.s.broken[("PATCH", f"/channels/{self.rid}")] = fail(403, 50013)
        self.assertIn("не хватает прав", await self.click(OWNER, "lock"))
        self.s.broken[("PATCH", f"/channels/{self.rid}")] = fail(500)
        with self.assertLogs("bot.voice_rooms", "WARNING"):
            self.assertIn("попробуй ещё раз", await self.click(OWNER, "hide"))


class Cleaning(RoomCase):
    """С-160, С-37: сбои Discord не оставляют мусора и не молчат."""

    async def test_empty_room_is_deleted(self):
        await self.make()
        await self.s.enter(OWNER, None)
        self.assertNotIn(self.rid, self.s.channels)
        self.assertIsNone(self.row())
        self.assertNotIn((GID, f"room:{self.rid}"), livepanel._seen)

    async def test_failed_delete_is_repeated(self):
        await self.make()
        self.s.broken[("DELETE", f"/channels/{self.rid}")] = fail(500)
        await self.s.enter(OWNER, None)
        self.assertIsNotNone(self.row())  # запись осталась — уборка попробует ещё раз
        self.s.broken.clear()
        await self.cog.sweep()  # id стенда — «канал 2015 года»: моложе минуты он быть не может
        self.assertNotIn(self.rid, self.s.channels)
        self.assertIsNone(self.row())

    async def test_young_room_is_left_alone(self):
        await self.make()
        self.s.hold = True
        self.s.sit(OWNER, None)
        self.s.held.clear()
        with patch.object(self.vr, "YOUNG_SEC", float("inf")):
            await self.cog.sweep()
        self.assertIn(self.rid, self.s.channels)

    async def test_server_unavailable(self):
        """Сервер временно недоступен — ничего не забываем и не удаляем."""
        await self.make()
        self.s.bot.db.q("INSERT INTO voice_grants VALUES(?,?,?,0)", self.rid, GID, GUEST)
        self.s.guild.unavailable = True
        await self.cog.sweep()
        self.assertIsNotNone(self.row())
        self.assertTrue(self.s.bot.db.one("SELECT 1 FROM voice_grants"))

    async def test_not_created(self):
        """Комната не создалась — человеку в личку, руководству в журнал (не чаще раза в 10 минут)."""
        self.s.broken[("POST", f"/guilds/{GID}/channels")] = fail(403, 50013)
        for uid in (OWNER, FRIEND):
            await self.s.enter(uid, CREATOR)
        dm = [b["content"] for b, _ in self.s.sent("POST", "/channels/1/messages")]
        self.assertEqual(len(dm), 2)
        self.assertIn("не хватает прав", dm[0])
        self.assertEqual(len(self.s.sent("POST", f"/channels/{LOGS}/messages")), 1)

    async def test_category_full(self):
        full = [MagicMock()] * 50
        with patch.object(discord.CategoryChannel, "channels", full):
            await self.s.enter(OWNER, CREATOR)
        self.assertIn("50 каналов", self.s.sent("POST", "/channels/1/messages")[0][0]["content"])
        self.assertEqual(self.s.sent("POST", f"/guilds/{GID}/channels"), [])

    async def test_dm_closed(self):
        self.s.broken = {("POST", "/users/@me/channels"): fail(403, 50007), ("POST", f"/guilds/{GID}/channels"): fail(500)}
        await self.s.enter(OWNER, CREATOR)
        self.assertIn("<@1>, ❌ Не вышло", self.s.sent("POST", f"/channels/{CREATOR}/messages")[0][0]["content"])

    async def test_owner_left_while_creating(self):
        self.s.broken[("PATCH", "/members/")] = fail(400, 40032)
        await self.s.enter(OWNER, CREATOR)
        self.assertEqual([c for c in self.s.channels if c > 10_000], [])
        self.assertEqual(self.s.bot.db.all("SELECT * FROM temp_voice"), [])

    async def test_guest_left_server(self):
        """С-37: гостя перенесли в закрытый войс, он ушёл с сервера — его личные права с канала снимаются."""
        await self.make()
        await self.click(OWNER, "lock")
        await self.s.enter(GUEST, self.rid)
        self.assertIn(GUEST, [t.id for t in self.ch.overwrites])
        self.s.leave_server(GUEST)
        self.s.broken[("PATCH", f"/channels/{self.rid}")] = fail(500)
        self.s.people[GUEST] = {}
        self.s.event("voice_state_update", {"guild_id": str(GID), "channel_id": None, "user_id": str(GUEST), "session_id": "s", "deaf": False,
                                            "mute": False, "self_deaf": False, "self_mute": False, "self_video": False, "suppress": False})
        await self.cog.sweep()
        self.assertTrue(self.s.bot.db.one("SELECT 1 FROM voice_grants"))  # не вышло — помним
        self.s.broken.clear()
        await self.cog.sweep()
        self.assertNotIn(GUEST, [t.id for t in self.ch.overwrites])
        self.assertIsNone(self.s.bot.db.one("SELECT 1 FROM voice_grants"))
        self.assertTrue(self.can(OWNER) and self.can(BOT))


class Base(unittest.TestCase):
    def test_old_base_gets_columns(self):
        """У базы до обновления в temp_voice три колонки — новые добавляются сами, записи на месте."""
        import os
        import sqlite3
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE temp_voice(channel_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL DEFAULT 0, owner_id INTEGER)")
        c.execute("INSERT INTO temp_voice VALUES(1, 2, 3)")
        c.commit()
        c.close()
        db = DB(path)
        self.assertEqual(dict(db.one("SELECT * FROM temp_voice")),
                         {"channel_id": 1, "guild_id": 2, "owner_id": 3, "private": None, "panel_id": None})
        db.c.close()

    def test_names(self):
        self.assertEqual(rooms.full_name("  🔊 Кухня\n2 ", False), "🔊 Кухня 2")
        self.assertEqual(rooms.full_name("🔊 Кино", True), "🔴 Кино")
        self.assertEqual(rooms.bare_name("🔴 Стрим · Аня"), "Стрим · Аня")
        self.assertEqual(rooms.bare_name(rooms.full_name("", False)), "")
        self.assertLessEqual(len(rooms.full_name("я" * 200, True)), 100)

    def test_panel_fits_discord(self):
        from cogs import voice_rooms as vr
        for private in (False, True):
            rows = vr.room_view(2 ** 63, True, True, private).to_components()
            self.assertLessEqual(len(rows), 5)
            self.assertTrue(all(len(r["components"]) <= 5 for r in rows))
            self.assertNotIn(None, [c["emoji"]["name"] for r in rows for c in r["components"]])
        self.assertEqual(json.loads(json.dumps(rooms.LIMITS))[0], 0)


if __name__ == "__main__":
    unittest.main()
