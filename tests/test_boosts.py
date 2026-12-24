# -*- coding: utf-8 -*-
"""Бусты: панель с картинкой, благодарность живёт, пока живёт буст, напоминание одно, личная роль — кнопкой. Без сети."""
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import family, livepanel
from tests.discord_stand import BOOSTS, CHAT, GID, ROLES, Stand, fail

ANN, BOB, LEAD, EX, GONE = 1, 2, 3, 4, 77  # Аня и Боб бустят, у EX буст закончился, GONE уже ушёл с сервера


class BoostCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for box in (livepanel._seen, livepanel._wait, livepanel._reg):
            box.clear()
        s = self.s = Stand()
        s.person(ANN, "Аня Ульянова", boost=True)
        s.person(BOB, "Боб", boost=True)
        s.person(LEAD, "Советник", ["leader"])
        s.person(EX, "Пётр")
        await s.start()
        self.addAsyncCleanup(s.stop)
        self.draw = AsyncMock(return_value=b"jpg")
        for p in (patch.object(livepanel, "picture", self.draw), patch.object(livepanel, "touch", self.touch)):
            p.start()
            self.addCleanup(p.stop)
        self.g, self.db = s.guild, s.bot.db
        self.prepare()
        await s.bot.load_extension("cogs.boosts")
        self.mod, self.cog = sys.modules["cogs.boosts"], s.bot.get_cog("Boosts")
        self.mod.COUNT_WAIT = 0
        await s.settle()  # первая сверка — сразу после запуска

    def prepare(self):
        """Что было на сервере до запуска бота."""
        self.db.gset(GID, "boost:reminded", 9e12)  # напоминание проверяем отдельно
        self.db.gset(GID, "boost:adopted", 1)

    def touch(self, bot, guild, *names, delay=0):
        for n in names:
            if n in livepanel._reg:
                bot.spawn(livepanel._reg[n](guild))

    def of(self, uid):
        """Благодарности человеку, которые сейчас висят: {канал: сколько}."""
        out = {}
        for m in self.s.messages.values():
            if m["embeds"] and m["embeds"][0].get("title") == "💎 Спасибо за буст!" and f"<@{uid}>" in m["embeds"][0]["description"]:
                out[int(m["channel_id"])] = out.get(int(m["channel_id"]), 0) + 1
        return out

    def old_thanks(self, uid, cid=CHAT, title="💎 Спасибо за буст!", **more):
        text = f"<@{uid}> поддержал(а) сервер семьи **Ульяновы**!\nСейчас бустов: **3**."
        return int(self.s.message(cid, {"embeds": [{"title": title, "description": text}]}, **more)["id"])

    def rows(self):
        return {(r["user_id"], r["message_id"]) for r in self.db.all("SELECT * FROM boost_thanks WHERE guild_id=?", GID)}

    async def boost(self, uid, on):
        self.s.boost(uid, on)
        await self.s.settle()

    async def step(self):
        """Проход цикла «раз в 6 часов»."""
        await self.cog.remind()
        await self.s.settle()


class Thanks(BoostCase):
    async def test_lives_while_boost_lives(self):
        """Забустил — спасибо в двух каналах и в личку; буст кончился — оба сообщения исчезли, чужие на месте."""
        await self.boost(EX, True)
        self.assertEqual(self.of(EX), {BOOSTS: 1, CHAT: 1})
        self.assertEqual(len(self.rows()), 2)
        self.assertIn("Личная роль", self.s.sent("POST", "/channels/1/messages")[0][0]["content"])
        await self.boost(LEAD, True)
        await self.boost(EX, False)
        self.assertEqual((self.of(EX), self.of(LEAD)), ({}, {BOOSTS: 1, CHAT: 1}))
        self.assertEqual({u for u, _ in self.rows()}, {LEAD})

    async def test_deleted_by_hand_is_not_error(self):
        await self.boost(EX, True)
        for mid in [m for u, m in self.rows()]:
            del self.s.messages[mid]
        await self.boost(EX, False)
        self.assertEqual(self.rows(), set())

    async def test_left_server(self):
        self.db.gset(GID, f"boostrole:{EX}", int(self.s.r_role(GID, None, {"name": "💎 Пётр"})["id"]))
        await self.boost(EX, True)
        self.s.leave_server(EX)
        await self.s.settle()
        self.assertEqual((self.of(EX), self.rows()), ({}, set()))
        self.assertIsNone(self.db.gget(GID, f"boostrole:{EX}"))
        self.assertNotIn("💎 Пётр", [r["name"] for r in self.s.roles])

    async def test_never_delete_while_boosting(self):
        """Буст ещё идёт (или это не удалось узнать) — благодарность не трогаем, что бы ни показывала память бота."""
        self.cog.remember(self.g, CHAT, self.old_thanks(EX), EX)
        self.s.people[EX]["premium_since"] = "2026-12-01T00:00:00+00:00"  # Discord знает о бусте, память бота — нет
        await self.step()
        self.assertEqual(self.of(EX), {CHAT: 1})
        self.s.people[EX]["premium_since"] = None
        self.s.broken[("GET", f"/members/{EX}")] = fail(500)
        await self.step()
        self.assertEqual(self.of(EX), {CHAT: 1})
        self.s.broken.clear()
        await self.step()
        self.assertEqual(self.of(EX), {})

    async def test_not_deleted_now_deleted_later(self):
        await self.boost(EX, True)
        self.s.broken[("DELETE", f"/channels/{CHAT}/messages")] = fail(500)
        await self.boost(EX, False)
        self.assertEqual(self.of(EX), {CHAT: 1})
        self.s.broken.clear()
        await self.step()
        self.assertEqual((self.of(EX), self.rows()), ({}, set()))

    async def test_one_channel_for_both(self):
        """Канал бустов и общий чат — один и тот же: благодарность одна."""
        self.db.gset(GID, "ch:boosts", CHAT)
        await self.boost(EX, True)
        self.assertEqual(self.of(EX), {CHAT: 1})


class WhileBotWasDown(BoostCase):
    """С-168 и просьба владельца: буст кончился, пока бот лежал; старые благодарности ищем в истории один раз."""

    def prepare(self):
        super().prepare()
        self.db.gdel(GID, "boost:adopted")
        s = self.s
        self.mine = {uid: self.old_thanks(uid) for uid in (ANN, EX, GONE)}
        self.mine2 = self.old_thanks(EX, BOOSTS)
        s.person(50, "Другой бот", bot=True)
        self.alien = [self.old_thanks(EX, author=50), self.old_thanks(EX, title="📢 Объявление"), int(s.message(CHAT, {"content": f"<@{EX}>"})["id"])]
        self.reminders = [int(s.message(CHAT, {"embeds": [{"title": "💎 Немного не хватает", "description": f"У семьи **1** из **{n}** бустов."}]})["id"])
                          for n in (2, 3)]
        self.role_ids = {}
        for uid in (ANN, EX, LEAD, GONE):
            self.role_ids[uid] = int(s.r_role(GID, None, {"name": f"💎 {uid}"})["id"])
            self.db.gset(GID, f"boostrole:{uid}", self.role_ids[uid])

    async def test_first_start(self):
        s = self.s
        left = set(s.messages)
        self.assertIn(self.mine[ANN], left)  # буст идёт — запомнили и не тронули
        self.assertFalse(left & {self.mine[EX], self.mine[GONE], self.mine2})
        self.assertTrue(set(self.alien) <= left)  # чужое и другое не трогаем
        self.assertEqual(self.rows(), {(ANN, self.mine[ANN])})
        have = {int(r["id"]) for r in s.roles}
        self.assertEqual({u for u, r in self.role_ids.items() if r in have}, {ANN, LEAD})  # руководству роль — и без буста
        self.assertEqual(left & set(self.reminders), {self.reminders[-1]})  # из старых напоминаний живёт последнее
        self.assertEqual(self.db.gget(GID, "boost:remind_msg"), f"{CHAT}:{self.reminders[-1]}:3")

        # только один раз: новое чужое «спасибо» в истории больше не ищем
        n = len(s.sent("GET", "/messages"))
        await self.step()
        self.assertEqual(len(s.sent("GET", "/messages")), n)

    async def test_history_failed(self):
        """Историю прочитать не вышло — попробуем при следующей сверке, а не забудем навсегда."""
        self.db.gdel(GID, "boost:adopted")
        mid = self.old_thanks(EX)
        self.s.broken[("GET", f"/channels/{CHAT}/messages")] = fail(500)
        await self.step()
        self.assertIsNone(self.db.gget(GID, "boost:adopted"))
        self.s.broken.clear()
        await self.step()
        self.assertNotIn(mid, self.s.messages)
        self.assertEqual(self.db.gget(GID, "boost:adopted"), "1")


class Reminder(BoostCase):
    def shown(self):
        return [m["embeds"][0]["description"] for m in self.s.messages.values()
                if m["embeds"] and m["embeds"][0].get("title") == "💎 Немного не хватает"]

    def count(self, n, tier=0):
        self.s.guild_update(premium_subscription_count=n, premium_tier=tier)

    async def test_only_last_one_stays(self):
        self.count(5, 1)
        self.db.gdel(GID, "boost:reminded")
        await self.step()
        self.assertEqual(len(self.shown()), 1)
        await self.step()  # неделя не прошла — второго нет
        self.assertEqual(len(self.shown()), 1)
        self.count(6, 1)
        await self.s.settle()
        self.assertIn("**5** из **7**", self.shown()[0])
        self.db.gset(GID, "boost:reminded", 0)
        await self.step()
        self.assertEqual(len(self.shown()), 1)  # прошлое удалено, новое — на месте
        self.assertIn("**6** из **7**", self.shown()[0])
        self.count(7, 2)  # цель взята
        await self.s.settle()
        self.assertEqual(self.shown(), [])
        self.assertIsNone(self.db.gget(GID, "boost:remind_msg"))

    async def test_goal_taken_while_down(self):
        self.count(5, 1)
        self.db.gdel(GID, "boost:reminded")
        await self.step()
        self.g.premium_subscription_count = 9  # событие пропустили: бот лежал
        await self.step()
        self.assertEqual(self.shown(), [])

    async def test_old_one_cannot_be_deleted(self):
        """Прошлое не удалилось — второго рядом не вешаем, подождём."""
        self.count(5, 1)
        self.db.gdel(GID, "boost:reminded")
        await self.step()
        self.db.gset(GID, "boost:reminded", 0)
        self.s.broken[("DELETE", "/messages/")] = fail(500)
        await self.step()
        self.assertEqual(len(self.shown()), 1)


class Panel(BoostCase):
    async def test_picture_and_short_text(self):
        self.s.guild_update(premium_subscription_count=5, premium_tier=1)
        await self.cog.post_panels(self.g, False)
        p = self.s.messages[int(self.db.gget(GID, "panel:boosts"))]
        self.assertEqual([a["filename"] for a in p["attachments"]], ["panel.jpg"])
        self.assertEqual([c["label"] for r in p["components"] for c in r["components"]], ["Как забустить", "Личная роль"])
        text = p["embeds"][0]["description"]
        self.assertIn("баннер сервера", text)
        for part in ("Бустов", "Зал почёта:", "▰", "`"):  # что нарисовано, словами не повторяем
            self.assertNotIn(part, text)
        d = self.draw.await_args.args[3]
        self.assertEqual((d["count"], d["level"], d["goal"], len(d["goals"])), (5, 1, (7, "2 уровень"), 4))
        self.assertEqual([n for n, _ in d["people"]], ["Аня Ульянова", "Боб"])
        n = len(self.s.sent("PATCH", "/messages/"))
        await self.cog.refresh(self.g)  # те же цифры второй раз не рисуем
        self.assertEqual(len(self.s.sent("PATCH", "/messages/")), n)
        self.s.guild_update(premium_subscription_count=6, premium_tier=1)  # второй буст того же человека: меняется только число
        await self.s.settle()
        self.assertEqual(self.draw.await_args.args[3]["count"], 6)

    async def test_text_only(self):
        family.set_action(self.db, GID, "service", "boards", False)
        self.draw.return_value = None
        self.s.guild_update(premium_subscription_count=20, premium_tier=3)
        await self.cog.post_panels(self.g, False)
        p = self.s.messages[int(self.db.gget(GID, "panel:boosts"))]
        text = p["embeds"][0]["description"]
        self.assertEqual(p["attachments"], [])
        for part in ("Бустов: **20**", "Максимальный", "запас: **6**", "<@1>, <@2>", "Личная роль"):
            self.assertIn(part, text)
        self.assertLessEqual(len(text), 4096)
        await self.boost(BOB, False)  # картинок нет — текст правится сразу
        self.assertNotIn("<@2>", self.s.messages[int(p["id"])]["embeds"][0]["description"])

    async def test_failed_edit_is_repeated(self):
        await self.cog.post_panels(self.g, False)
        self.s.broken[("PATCH", "/messages/")] = fail(500)
        self.s.guild_update(premium_subscription_count=4, premium_tier=1)
        await self.s.settle()
        self.s.broken.clear()
        n = len(self.s.sent("PATCH", "/messages/"))
        await self.cog.refresh(self.g)
        self.assertEqual(len(self.s.sent("PATCH", "/messages/")), n + 1)


class PersonalRole(BoostCase):
    """С-245: команду /буст рядовые не видят — личная роль берётся кнопкой."""

    async def panel(self):
        await self.cog.post_panels(self.g, False)
        return self.s.messages[int(self.db.gget(GID, "panel:boosts"))]

    async def test_button(self):
        await self.panel()
        self.assertIn("бонус для тех, кто бустит", await self.s.click(EX, "boost:role"))
        self.assertEqual(self.s.windows, [])
        await self.s.click(ANN, "boost:role")
        fields = [c["components"][0]["custom_id"] for c in self.s.windows[-1]["components"]]
        self.s._interaction(ANN, 5, {"custom_id": self.s.windows[-1]["custom_id"], "components": [
            {"type": 1, "components": [{"type": 4, "custom_id": f, "value": v}]} for f, v in zip(fields, ("Жёлтый", "Пчёлка"), strict=True)]})
        await self.s.settle()
        self.assertIn("✅ Готово", self.s.said())
        role = next(r for r in self.s.roles if r["name"] == "💎 Пчёлка")
        self.assertIn(role["id"], self.s.people[ANN]["roles"])
        self.assertEqual(self.db.gget(GID, f"boostrole:{ANN}"), role["id"])

    async def test_words_and_ranks(self):
        ann = self.g.get_member(ANN)
        self.assertIn("не понял", await self.cog.make_role(ann, "красивый"))
        self.assertIn("должность", await self.cog.make_role(ann, "красный", "Глава семьи"))
        self.assertIn("✅", await self.cog.make_role(self.g.get_member(LEAD), "#ff66cc", "Море"))
        pc = self.mod.parse_color
        self.assertEqual((pc("#FF66CC"), pc(" розовый "), pc("Чёрный"), pc("#000000")), (0xFF66CC, 0xFF66CC, 0x010101, 0x010101))
        self.assertEqual((pc("FFFFFFF"), pc(""), pc(None)), (None, None, None))

    async def test_command_answers_first(self):
        """С-1: сначала ответить Discord, потом создавать роль."""
        inter = MagicMock(user=self.g.get_member(ANN), guild=self.g, response=AsyncMock(), followup=AsyncMock())
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.defer.side_effect = lambda **k: self.assertEqual(self.s.sent("POST", f"/guilds/{GID}/roles"), [])
        await self.cog.role.callback(self.cog, inter, "синий", "Море")
        self.assertIn("✅", inter.followup.send.await_args.args[0])

    async def test_no_hidden_commands_in_texts(self):
        """Рядовым не советуем команды, которых они не видят."""
        await self.boost(EX, True)
        await self.panel()
        await self.s.click(EX, "boost:how")
        texts = [str(b) for _, _, b, _ in self.s.log] + [str(r) for r in self.s.replies]
        self.assertFalse([t for t in texts if "/буст" in t])


class VoiceQuality(BoostCase):
    """М-89: максимум звука — один раз и только в войсах бота."""

    def prepare(self):
        super().prepare()
        for cid, key in ((700, "lounge"), (701, "kitchen")):
            self.s.channels[cid] = self.s.channel(cid, 2, key)
            self.s.event("channel_create", self.s.channels[cid])
            self.db.gset(GID, f"ch:{key}", cid)
        self.db.gset(GID, "chmap:kitchen", 1)  # этот войс семья привязала сама

    def rates(self):
        return [self.s.channels[c]["bitrate"] for c in (700, 701)]

    async def test_once(self):
        await self.cog.on_ready()
        self.assertEqual(self.rates(), [96000, 64000])
        await self.g.get_channel(700).edit(bitrate=64000)  # руководство сделало попроще
        await self.cog.on_ready()
        self.assertEqual(self.rates(), [64000, 64000])
        self.s.guild_update(premium_tier=1, premium_subscription_count=2)  # новый уровень — новый потолок
        await self.s.settle()
        self.assertEqual(self.rates(), [128000, 64000])

    async def test_level_grew_while_down(self):
        await self.cog.on_ready()
        self.g.premium_tier = 2
        await self.cog.on_ready()
        self.assertEqual(self.rates(), [256000, 64000])


class Names(unittest.TestCase):
    def test_roles_known(self):
        self.assertTrue(ROLES)  # стенд и настоящая библиотека одной версии
        self.assertEqual(discord.version_info[:2], (2, 7))


if __name__ == "__main__":
    unittest.main()
