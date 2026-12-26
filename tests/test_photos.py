# -*- coding: utf-8 -*-
"""Общее фото семьи (cogs/photos): кто скинул, кто нет, кого и когда отмечаем. Без сети."""
import asyncio
import datetime as dt
import re
import sys
import unittest
from unittest.mock import patch

import discord

from cogs import control, server_setup
from core import config, family, livepanel, privacy
from tests.discord_stand import BOT, GID, LOGS, Stand, fail

ANN, BOB, VAC, LEAD, GUEST, ROOM = 1, 2, 3, 4, 5, 710
DAY = 1_798_279_200  # 26.12.2026, 13:00 по Москве
H = 3600
PNG = {"id": "1", "filename": "hero.png", "content_type": "image/png", "size": 1, "url": "https://cdn", "proxy_url": "https://cdn"}


class Case(unittest.IsolatedAsyncioTestCase):
    HOME = ON = True
    CROWD = 0

    async def asyncSetUp(self):
        for box in (livepanel._seen, livepanel._wait, livepanel._reg):
            box.clear()
        s = self.s = Stand()
        s.channels[ROOM] = s.channel(ROOM, 0, "📸・общее-фото")
        s.person(ANN, "Аня")
        s.person(BOB, "Боб")
        s.person(VAC, "Отпускник")
        s.person(LEAD, "Советник", ["leader"])
        s.person(GUEST, "Прохожий", [])
        for i in range(self.CROWD):
            s.person(10 ** 18 + i, f"Боец {i:03}")
        await s.start()
        self.addAsyncCleanup(s.stop)
        self.bot, self.g, self.db, self.at = s.bot, s.guild, s.bot.db, DAY
        self.db.gset(GID, "ch:photo", ROOM)
        until = (discord.utils.utcnow() + dt.timedelta(days=5)).isoformat()
        self.db.q("INSERT INTO vacations(guild_id, user_id, until, reason) VALUES(?,?,?,?)", GID, VAC, until, "море")
        if not self.HOME:
            self.db.set("home_guild", 12345)
            self.bot.families.add(GID)
            if self.ON:
                family.set_action(self.db, GID, "events", "photo", True)
        await self.load()

    async def load(self):
        await self.bot.load_extension("cogs.photos")
        self.mod, self.cog = sys.modules["cogs.photos"], self.bot.get_cog("Photos")
        self.mod.now = lambda: int(self.at)

    async def reload(self):
        """Бота перезапустили."""
        await self.bot.unload_extension("cogs.photos")
        await self.load()

    async def tick(self, at=None):
        self.at = self.at if at is None else at
        await self.cog.loop.coro(self.cog)
        await self.s.settle()

    async def write(self, uid, text="", files=(PNG,), **more):
        """Человек написал в канал."""
        m = self.s.message(ROOM, {"content": text, "attachments": list(files), **more}, author=uid)
        await self.happen("message_create", {**m, **more, "attachments": list(files), "guild_id": str(GID), "member": self.s.people[uid]})
        return int(m["id"])

    async def happen(self, name, data):
        with patch.object(self.mod.livepanel, "touch", self.soon):
            self.s.event(name, data)
            await self.s.settle()

    def soon(self, bot, guild, key, delay=0):
        """Правка списка — сразу, а не через две секунды."""
        bot.spawn(livepanel._reg[key](guild))

    async def erase(self, *mids):
        for mid in mids:
            del self.s.messages[mid]
            await self.happen("message_delete", {"id": str(mid), "channel_id": str(ROOM), "guild_id": str(GID)})

    def lists(self):
        return [m["content"] for _, m in sorted(self.s.messages.items()) if m["channel_id"] == str(ROOM) and m["author"].get("id") == str(BOT)]

    def text(self):
        return "\n".join(self.lists())

    def named(self):
        """Кого сейчас отмечает список."""
        return [int(x) for x in re.findall(r"<@(\d+)>", self.text())]

    def calls(self):
        """Кого и сколько раз позвали: сообщения, упоминания в которых доходят."""
        return [[int(x) for x in re.findall(r"<@(\d+)>", b["content"])] for b, _ in self.s.sent("POST", f"/channels/{ROOM}/messages")
                if "users" in b["allowed_mentions"]["parse"]]


class List(Case):
    async def test_first_call_names_everyone_but_vacation_and_guests(self):
        await self.tick()
        self.assertEqual(self.calls(), [[ANN, BOB, LEAD]])  # отпускника, гостя и самого бота не трогаем
        self.assertIn("Скинули: **0 из 3**", self.text())
        self.assertIn("в отпуске 1", self.text())
        self.assertNotIn(str(VAC), re.findall(r"<@(\d+)>", self.text()))

    async def test_photo_removes_from_the_list_quietly(self):
        await self.tick()
        await self.write(ANN)
        self.assertEqual(self.named(), [BOB, LEAD])
        self.assertIn("Скинули: **1 из 3**", self.text())
        self.assertEqual(len(self.calls()), 1)  # правка никого не зовёт
        edit = self.s.sent("PATCH", f"/channels/{ROOM}/messages")[-1][0]
        self.assertEqual(edit["allowed_mentions"], {"parse": []})
        self.assertEqual(len(self.s.sent("PUT", "/reactions/")), 1)  # ✅ под фото

    async def test_only_pictures_count(self):
        await self.tick()
        await self.write(ANN, "а какое фото нужно?", files=())
        await self.write(ANN, files=({**PNG, "filename": "song.mp3", "content_type": "audio/mpeg"},))
        self.assertEqual(self.named(), [ANN, BOB, LEAD])
        await self.write(ANN, files=({**PNG, "filename": "IMG_1.HEIC", "content_type": None},))  # айфон
        self.assertEqual(self.named(), [BOB, LEAD])

    async def test_link_drawn_later_counts(self):
        await self.tick()
        mid = await self.write(BOB, "https://i.example/hero.png", files=())
        self.assertIn(BOB, self.named())
        data = {**self.s.messages[mid], "guild_id": str(GID), "embeds": [{"type": "image", "url": "https://i.example/hero.png"}]}
        await self.happen("message_update", data)
        self.assertEqual(self.named(), [ANN, LEAD])

    async def test_forwarded_photo_counts(self):
        await self.tick()
        await self.write(BOB, files=(), message_reference={"type": 1, "channel_id": "1", "message_id": "2"}, message_snapshots=[
            {"message": {"type": 0, "content": "", "embeds": [], "attachments": [PNG], "timestamp": "2026-01-01T00:00:00+00:00",
                         "edited_timestamp": None, "flags": 0, "mentions": [], "mention_roles": []}}])
        self.assertEqual(self.named(), [ANN, LEAD])

    async def test_strangers_and_other_channels_do_not_count(self):
        await self.tick()
        await self.write(GUEST)
        self.assertEqual(self.db.all("SELECT * FROM family_photos"), [])
        m = self.s.message(603, {"attachments": [PNG]}, author=ANN)
        await self.happen("message_create", {**m, "attachments": [PNG], "guild_id": str(GID), "member": self.s.people[ANN]})
        self.assertEqual(self.named(), [ANN, BOB, LEAD])

    async def test_vacation_photo_counts_and_return_from_vacation(self):
        await self.tick()
        mid = await self.write(VAC)
        self.assertIn("Скинули: **1 из 4**", self.text())
        await self.erase(mid)
        self.assertIn("Скинули: **0 из 3**", self.text())
        self.db.q("DELETE FROM vacations")
        await self.tick(self.at + 60)
        self.assertEqual(self.named(), [ANN, BOB, VAC, LEAD])  # вернулся — ждём и его
        self.assertEqual(len(self.calls()), 1)

    async def test_deleted_photo_brings_back_unless_there_is_another(self):
        await self.tick()
        one, two = await self.write(ANN), await self.write(ANN)
        await self.erase(two)
        self.assertEqual(self.named(), [BOB, LEAD])  # первое фото осталось
        await self.erase(one)
        self.assertEqual(self.named(), [ANN, BOB, LEAD])

    async def test_list_deleted_by_hand_comes_back_without_a_call(self):
        await self.tick()
        self.s.messages.clear()
        await self.write(ANN)
        self.assertEqual((self.named(), len(self.calls())), ([BOB, LEAD], 1))

    async def test_cleaned_channel_gets_its_list_back_at_once(self):
        await self.tick()
        for stop in ("", "stop"):
            self.db.gset(GID, "photo:done", stop)
            await self.tick()
            gone = list(self.s.messages)
            self.s.messages.clear()
            await self.happen("message_delete_bulk", {"ids": [str(i) for i in gone], "channel_id": str(ROOM), "guild_id": str(GID)})
            self.assertEqual((len(self.lists()), len(self.calls())), (1, 1), stop)

    async def test_forwarded_link_counts(self):
        await self.tick()
        await self.write(BOB, files=(), message_reference={"type": 1, "channel_id": "1", "message_id": "2"}, message_snapshots=[
            {"message": {"type": 0, "content": "https://i.example/a.png", "embeds": [{"type": "image", "url": "https://i.example/a.png"}],
                         "attachments": [], "timestamp": "2026-01-01T00:00:00+00:00", "edited_timestamp": None, "flags": 0, "mentions": [],
                         "mention_roles": []}}])
        self.assertEqual(self.named(), [ANN, LEAD])

    async def test_other_channel_chosen_for_the_photo(self):
        await self.tick()
        await self.write(ANN)
        self.db.gset(GID, "ch:photo", 603)
        with patch.object(self.mod.livepanel, "touch", self.soon):
            await self.tick(DAY + 60)
        here = [m for m in self.s.messages.values() if m["channel_id"] == "603" and "Общее фото" in m["content"]]
        self.assertEqual((len(here), self.lists(), len(self.calls())), (1, [], 1))
        self.assertIn("Скинули: **1 из 3**", here[0]["content"])  # фото из прежнего канала не пропало

    async def test_buried_list_moves_down_quietly(self):
        await self.tick()
        first = self.db.gget(GID, "photo:msg")
        for _ in range(self.mod.BURIED - 1):
            await self.write(ANN, "болтаем", files=())
        self.assertEqual(self.db.gget(GID, "photo:msg"), first)
        await self.write(ANN)
        self.assertNotEqual(self.db.gget(GID, "photo:msg"), first)
        self.assertEqual((len(self.lists()), len(self.calls()), self.named()), (1, 1, [BOB, LEAD]))


class Reminders(Case):
    async def test_again_every_few_hours_and_only_the_rest(self):
        await self.tick()
        await self.write(ANN)
        await self.tick(DAY + 4 * H - 60)
        self.assertEqual(len(self.calls()), 1)
        await self.tick(DAY + 4 * H)
        self.assertEqual(self.calls()[1:], [[BOB, LEAD]])
        self.assertEqual(len(self.lists()), 1)  # прежний список убрали
        await self.tick(DAY + 4 * H + 60)
        self.assertEqual(len(self.calls()), 2)

    async def test_number_of_hours_is_a_setting(self):
        self.db.gset(GID, "set:photo_hours", 1)
        await self.tick()
        self.assertIn("раз в 1 ч", self.text())
        await self.tick(DAY + H)
        self.assertEqual(len(self.calls()), 2)

    async def test_quiet_at_night_but_first_call_is_at_once(self):
        await self.tick(DAY + 14 * H)  # 03:00, канал только появился
        self.assertEqual(len(self.calls()), 1)
        await self.tick(DAY + 19 * H + 59 * 60)  # 08:59
        self.assertEqual(len(self.calls()), 1)
        await self.tick(DAY + 20 * H)  # 09:00
        self.assertEqual(len(self.calls()), 2)

    async def test_restart_neither_repeats_nor_loses(self):
        await self.tick()
        self.s.message(ROOM, {"attachments": [PNG]}, author=BOB)  # скинул, пока бот лежал
        await self.reload()
        await self.tick(DAY + 60)
        await self.tick(DAY + 120)
        self.assertEqual((len(self.calls()), len(self.lists())), (1, 1))
        await self.s.settle(2.1)
        self.assertEqual(self.named(), [ANN, LEAD])

    async def test_all_done_is_the_end(self):
        await self.tick()
        for uid in (ANN, BOB, LEAD):
            await self.write(uid)
        self.assertIn("Скинули все!", self.text())
        self.s.person(77, "Новенький")
        await self.tick(DAY + 50 * H)
        self.assertEqual((len(self.calls()), self.named()), (1, []))
        await self.erase(*[m for m, x in list(self.s.messages.items()) if x["author"].get("id") == str(ANN)])  # канал почистили
        self.assertIn("Фото собрано: **3**", self.text())

    async def test_half_loaded_server_is_not_everybody_done(self):
        await self.tick()
        for uid in (ANN, BOB):
            await self.write(uid)
        self.g._member_count += 1  # один человек сервера ещё не загружен
        await self.write(LEAD)
        self.assertFalse(self.db.gget(GID, "photo:done"))
        self.g._member_count -= 1
        await self.tick(DAY + 60)
        self.assertEqual(self.db.gget(GID, "photo:done"), "all")

    async def test_back_from_vacation_after_all_done(self):
        await self.tick()
        for uid in (ANN, BOB, LEAD):
            await self.write(uid)
        self.assertIn("В отпуске и без фото: 1", self.text())
        self.s.person(77, "Новенький")
        await self.tick(DAY + 5 * H)
        self.assertEqual(len(self.calls()), 1)
        self.db.q("DELETE FROM vacations")  # вернулся
        await self.tick(DAY + 6 * H)
        await self.tick(DAY + 6 * H + 60)
        self.assertEqual(self.calls()[1:], [[77, VAC]])  # раз сбор снова идёт, зовём и новичка

    async def test_deleted_while_the_bot_was_down(self):
        await self.tick()
        mid = await self.write(ANN)
        del self.s.messages[mid]
        await self.reload()
        await self.tick(DAY + 60)
        await self.tick(DAY + 120)
        self.assertEqual((self.named(), len(self.calls())), ([ANN, BOB, LEAD], 1))

    async def test_no_history_right_forgets_nobody(self):
        await self.tick()
        await self.write(ANN)
        with patch.object(discord.TextChannel, "permissions_for", return_value=discord.Permissions(send_messages=True)):
            self.s.messages.clear()  # без права на историю Discord отдаёт пустой канал
            await self.cog.scan(self.g, self.bot.ch(self.g, "photo"))
        self.assertEqual(len(self.db.all("SELECT * FROM family_photos")), 1)

    async def test_photo_that_came_while_reading_is_not_lost(self):
        await self.tick()
        real = discord.TextChannel.history

        async def slow(ch, **kw):
            async for m in real(ch, **kw):
                yield m
            await self.write(ANN)  # фото пришло, пока читали канал
        with patch.object(discord.TextChannel, "history", slow):
            await self.cog.scan(self.g, self.bot.ch(self.g, "photo"))
        self.assertEqual([r["user_id"] for r in self.db.all("SELECT user_id FROM family_photos")], [ANN])

    async def test_nobody_loaded_is_not_everybody_done(self):
        with patch.object(self.bot, "family_members", return_value=[]):
            await self.tick()
        self.assertFalse(self.db.gget(GID, "photo:done"))
        self.assertEqual(self.lists(), [])

    async def test_failed_cleaning_does_not_call_twice(self):
        await self.tick()
        self.s.broken[("DELETE", f"/channels/{ROOM}/messages")] = fail(503)
        await self.tick(DAY + 4 * H)
        self.assertEqual(len(self.calls()), 2)
        self.s.broken.clear()
        self.cog.later.clear()
        await self.tick(DAY + 4 * H + 660)
        self.assertEqual((len(self.calls()), len(self.lists())), (2, 1))  # лишний список убрали, никого не отметив

    async def test_discord_refused_and_later_works(self):
        self.s.broken[("POST", f"/channels/{ROOM}/messages")] = fail(403, 50013, "Missing Permissions")
        await self.tick()
        self.s.broken.clear()
        self.assertFalse(self.db.gget(GID, "photo:last"))  # никого не позвали — так и считаем
        await self.tick(DAY + 60)
        self.assertEqual(self.lists(), [])  # не долбимся каждую минуту
        self.cog.later.clear()
        await self.tick(DAY + 600)
        self.assertEqual((self.named(), self.db.gget(GID, "photo:last")), ([ANN, BOB, LEAD], str(DAY + 600)))


class Crowd(Case):
    CROWD = 150

    async def test_long_list_is_cut_and_nobody_is_lost(self):
        await self.tick()
        texts = self.lists()
        self.assertGreater(len(texts), 1)
        self.assertTrue(all(len(t) <= 2000 for t in texts))
        everyone = sorted([ANN, BOB, LEAD, *(10 ** 18 + i for i in range(150))])
        self.assertEqual(sorted(self.named()), everyone)
        self.assertEqual(sorted(x for c in self.calls() for x in c), everyone)
        for i in range(140):
            self.db.q("INSERT INTO family_photos(guild_id, user_id, message_id, ts) VALUES(?,?,1,1)", GID, 10 ** 18 + i)
        await self.tick(DAY + 60)
        self.assertEqual((len(self.lists()), len(self.named())), (1, 13))  # лишние сообщения убрали
        self.db.q("DELETE FROM family_photos")
        await self.tick(DAY + 120)
        self.assertEqual((sorted(self.named()), len(self.db.gget(GID, "photo:msg").split(","))), (everyone, len(self.lists())))


class Buttons(Case):
    async def test_not_for_everyone(self):
        await self.tick()
        for b in ("photo:call", "photo:mark", "photo:stop"):
            self.assertIn("для руководства", await self.s.click(ANN, b))
        self.assertEqual(len(self.calls()), 1)

    async def test_call_now_but_not_too_often(self):
        await self.tick()
        self.assertIn("Только что звал", await self.s.click(LEAD, "photo:call"))
        self.at += 700
        await self.write(ANN)
        self.assertIn("**2**", await self.s.click(LEAD, "photo:call"))
        self.assertEqual(self.calls()[1:], [[BOB, LEAD]])

    async def test_buttons_live_after_restart(self):
        await self.tick()
        await self.reload()
        self.at += 700
        self.assertIn("Отметил всех", await self.s.click(LEAD, "photo:call"))

    async def test_mark_without_photo_and_back(self):
        await self.tick()
        await self.write(ANN)
        await self.s.click(LEAD, "photo:mark")
        pick = next(c["custom_id"] for m in self.s.shown() for r in m["components"] for c in r["components"] if c["type"] == 5)
        said = await self.s.click(LEAD, pick, [ANN, BOB, GUEST])
        self.assertIn(f"Засчитал без фото: <@{BOB}>", said)
        self.assertIn(f"Фото уже есть: <@{ANN}>", said)
        self.assertIn(f"Не в семье: <@{GUEST}>", said)
        await self.tick()
        self.assertEqual(self.named(), [LEAD])
        self.assertEqual(self.db.one("SELECT by_id FROM family_photos WHERE user_id=?", BOB)["by_id"], LEAD)
        self.assertIn("Вернул в список", await self.s.click(LEAD, pick, [BOB]))
        await self.tick()
        self.assertEqual(self.named(), [BOB, LEAD])

    async def test_wrong_photo_of_the_last_one(self):
        await self.tick()
        for uid in (ANN, BOB):
            await self.write(uid)
        meme = await self.write(LEAD)
        self.assertIn("Скинули все!", self.text())
        await self.erase(meme)
        self.assertIn("**1**", await self.s.click(LEAD, "photo:go"))
        self.assertEqual(self.named(), [LEAD])

    async def test_mark_undone_after_all_and_counts(self):
        await self.tick()
        for uid in (ANN, LEAD):
            await self.write(uid)
        await self.s.click(LEAD, "photo:mark")
        pick = next(c["custom_id"] for m in self.s.shown() for r in m["components"] for c in r["components"] if c["type"] == 5)
        with patch.object(self.mod.livepanel, "touch", self.soon):
            await self.s.click(LEAD, pick, [BOB])
            self.assertIn("Фото собрано: **2** · ✋ без фото засчитано 1", self.text())
            await self.s.click(LEAD, pick, [BOB])
        self.assertIn("Скинули: **2 из 3**", self.text())
        self.assertEqual(self.named(), [BOB])

    async def test_refusal_is_said_to_the_one_who_pressed(self):
        await self.tick()
        self.at += 700
        self.s.broken[("POST", f"/channels/{ROOM}/messages")] = fail(403, 50013, "Missing Permissions")
        self.assertIn("Discord не дал", await self.s.click(LEAD, "photo:call"))
        self.db.gset(GID, "photo:msg", "")
        with self.assertLogs("family-bot.photos", "WARNING"):  # и правка по таймеру — не «сбой кода»
            await self.cog.redraw(self.g)

    async def test_stop_and_go(self):
        await self.tick()
        self.assertIn("закончен", await self.s.click(LEAD, "photo:stop"))
        self.assertIn("Сбор закончен", self.text())
        await self.tick(DAY + 50 * H)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("**3**", await self.s.click(LEAD, "photo:go"))
        await self.tick()
        self.assertEqual(len(self.calls()), 2)


class Other(Case):
    HOME, ON = False, False

    async def test_off_by_default_for_other_families(self):
        await self.tick()
        self.assertEqual(self.lists(), [])
        family.set_action(self.db, GID, "events", "photo", True)
        with patch.object(self.bot, "spawn", wraps=self.bot.spawn) as run:
            control.module_changed(self.bot, self.g, "events")
        self.assertEqual(run.call_count, 1)
        await self.s.settle()
        self.assertEqual(len(self.calls()), 1)


class Wiring(unittest.IsolatedAsyncioTestCase):
    def test_places(self):
        self.assertIn("cogs.photos", config.EXTENSIONS)
        self.assertEqual((server_setup.AUTO_CHANNELS["photo"], server_setup.OPTIONAL_CHANNELS["photo"]), ("events:photo",) * 2)
        self.assertIn("events:photo", family.DEFAULT_OFF)
        self.assertIn("photo", family.MODULES["events"][1])
        self.assertEqual(privacy.ERASE["family_photos"], ("user_id",))
        cat, extra = next((c, e) for c in config.STRUCTURE for _, k, _, e in c["channels"] if k == "photo")
        self.assertEqual((extra.get("view", cat["view"]), extra.get("send", cat["send"])), (config.FAMILY_RANKS, "all"))

    async def test_home_starts_once_and_channel_is_made_once(self):
        s = Stand(discord.Permissions.all())
        s.channels[650] = s.channel(650, 4, "💬 СЕМЬЯ")
        s.person(ANN, "Аня")
        await s.start()
        self.addAsyncCleanup(s.stop)
        await s.bot.load_extension("cogs.photos")
        cog = s.bot.get_cog("Photos")
        self.assertTrue(cog.on(s.guild))
        await cog.tick(s.guild)
        await s.settle()
        ch = s.bot.ch(s.guild, "photo")
        self.assertEqual((ch.name, ch.category_id), ("📸・общее-фото", 650))
        can = ch.permissions_for(s.guild.get_member(ANN))
        self.assertTrue(can.send_messages and can.attach_files and can.view_channel)
        await ch.delete()
        await s.settle()
        cog.later.clear()
        await cog.tick(s.guild)
        made = [b["name"] for b, _ in s.sent("POST", f"/guilds/{GID}/channels")]
        self.assertEqual(made.count("📸・общее-фото"), 1)  # удалили руками — не навязываем
        family.set_action(s.bot.db, GID, "events", "photo", False)
        await s.bot.reload_extension("cogs.photos")
        self.assertFalse(s.bot.get_cog("Photos").on(s.guild))  # выключили — сам больше не включает

    async def test_no_right_to_make_the_channel_is_said_once(self):
        s = Stand()
        s.channels[650] = s.channel(650, 4, "💬 СЕМЬЯ")
        await s.start()
        self.addAsyncCleanup(s.stop)
        await s.bot.load_extension("cogs.photos")
        for _ in range(2):
            await s.bot.get_cog("Photos").tick(s.guild)
            await s.settle()
        said = [b for b, _ in s.sent("POST", f"/channels/{LOGS}/messages") if "общее-фото" in str(b)]
        self.assertEqual(len(said), 1)
        tried = [b for b, _ in s.sent("POST", f"/guilds/{GID}/channels") if b["name"] == "📸・общее-фото"]
        self.assertEqual(len(tried), 1)  # не пробуем каждую минуту

    async def test_two_modules_at_once_make_one_channel(self):
        s = Stand(discord.Permissions.all())
        s.channels[650] = s.channel(650, 4, "💬 СЕМЬЯ")
        await s.start()
        self.addAsyncCleanup(s.stop)
        await s.bot.load_extension("cogs.photos")
        await asyncio.gather(*(server_setup.ensure_new_channels(s.bot, s.guild) for _ in range(3)))
        self.assertEqual([b["name"] for b, _ in s.sent("POST", f"/guilds/{GID}/channels")].count("📸・общее-фото"), 1)

    def test_number_label_fits_the_window(self):
        self.assertLessEqual(len(family.NUMBERS["photo_hours"][0]), 45)


if __name__ == "__main__":
    unittest.main()
