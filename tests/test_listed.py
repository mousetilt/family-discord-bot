# -*- coding: utf-8 -*-
"""«Выдай им варны: @А @Б … @Л» — каждому из перечня, а не только первому."""
import asyncio
import os
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from cogs.assistant import Assistant, WhoView  # noqa: E402
from core import listed  # noqa: E402
from core.db import DB  # noqa: E402

PEOPLE = ["Cеня Ульянов [127092]", "Максим Ульянов [140841]", "Евгений Ульянов [23620]", "Александр Ульянов[45814]",
          "Илья Ульянов [34594]", "Диана Ульянова[140946]", "Кристина Ульянова[46117]", "Дмитрий Ульянов [76302]",
          "Альфред Ульянов [17659]", "Владимир Ульянов [128120]", "Анатолий Ульянов [991]"]
HEAD = "выдай им варны за то что незаполнили базу данных"


class Listed(unittest.TestCase):
    def setUp(self):
        bot = self.bot = MagicMock(db=DB(":memory:"))
        bot.has.side_effect = lambda m, roles: m.id == 1
        bot.outranks.side_effect = lambda a, b: a.id == 1
        bot.num.return_value = 3
        bot.log, bot.give_warn = AsyncMock(), AsyncMock(return_value=1)
        bot.get_cog.return_value = None
        self.all = [MagicMock(id=i, display_name=n, bot=False, voice=None) for i, n in
                    enumerate(["Юлиан Ульянов [1]"] + PEOPLE, 1)]
        for m in self.all:
            m.name = f"user{m.id}"
        bot.family_members.side_effect = lambda g: self.all
        g = self.g = types.SimpleNamespace(id=5, guild_id=5, members=self.all, voice_channels=[], get_member=lambda u: next(
            (m for m in self.all if m.id == u), None))
        self.ctx = types.SimpleNamespace(guild=g, author=self.all[0], channel=MagicMock(id=8), voice=False, mentions=[],
                                         content="x")
        self.cog = Assistant(bot)
        self.ids = list(range(2, 13))

    def go(self, request, *plan):
        send = AsyncMock()
        asyncio.run(self.cog.proceed(self.ctx, request, send, list(plan), ""))
        kw = send.await_args.kwargs
        res = asyncio.run(self.cog.run(self.ctx, kw["view"].plan))
        return [c.args[1].id for c in self.bot.give_warn.await_args_list], kw["embed"].description, res

    def test_owner_case(self):
        """ИИ назвал только первого — остальных добираем из самого сообщения (упоминания и вставленный текст)."""
        for req in (HEAD + "".join(f"<@{i}>" for i in self.ids), HEAD + "".join("@" + p for p in PEOPLE),
                    HEAD + " " + ", ".join(f"<@{i}>" for i in self.ids[:-1]) + " и <@12>"):
            self.bot.give_warn.reset_mock()
            got, text, res = self.go(req, {"type": "warn", "user": 2, "reason": "не заполнил базу"})
            self.assertEqual(got, self.ids)
            self.assertEqual(text.count("Выговор"), 11)  # все видны до «Выполнить»
            self.assertEqual(len(res), 11)

    def test_users_list_and_separate_actions(self):
        got, _, _ = self.go(HEAD, {"type": "warn", "users": self.ids, "reason": "r"})
        self.assertEqual(got, self.ids)
        self.bot.give_warn.reset_mock()
        got, _, _ = self.go(HEAD, *[{"type": "warn", "user": i, "reason": "r"} for i in self.ids + [2]])
        self.assertEqual(got, self.ids)  # больше восьми — не обрезается, дважды одному — нет

    def test_names(self):
        """Фамилия у всех одна — «Максим Ульянов» это Максим, а не первый попавшийся."""
        for names in (PEOPLE, [p.split("[")[0].strip() for p in PEOPLE[1:]]):
            got = [m.id for m in self.cog.find_members(self.g, {"names": names})]
            self.assertEqual(got, self.ids[-len(names):])
            self.assertEqual(self.cog.ambiguous(self.g, {"names": names}), [])
        self.assertEqual([m.id for m in self.cog.find_members(self.g, {"users": [2], "names": PEOPLE})], self.ids)

    def test_victim_is_not_punished(self):
        got, _, _ = self.go("выговор <@2> за то, что обидел <@3>", {"type": "warn", "user": 2, "reason": "r"})
        self.assertEqual(got, [2])
        self.bot.give_warn.reset_mock()
        got, _, _ = self.go("выговор <@2> <@3>, первому за мат", {"type": "warn", "user": 2, "reason": "мат"},
                            {"type": "warn", "user": 3, "reason": "прогул"})
        self.assertEqual(got, [2, 3])
        self.assertEqual([c.args[3] for c in self.bot.give_warn.await_args_list], ["мат", "прогул"])

    def test_expel_only_named(self):
        plan = listed.expand([{"type": "expel", "user": 2}], "исключи <@2> <@3>", self.g, self.all,
                             lambda a: self.cog.find_members(self.g, a))
        self.assertEqual([a["user"] for a in plan], [2])

    def test_pick_keeps_others(self):
        async def go():
            a = {"type": "warn", "names": ["Дима", "Максим", "Илья"], "reason": "r"}
            self.cog.proceed = AsyncMock()
            v = WhoView(self.cog, self.ctx, "x", None, [a], "", a, [self.all[8]], "Дима")
            await v.make(self.all[8])(MagicMock(user=self.ctx.author, response=AsyncMock()))
            return a["users"]
        self.assertEqual(asyncio.run(go()), [9, 3, 6])


class WarnWindow(unittest.TestCase):
    """«Все выговоры»: список → человек → снять, номера не нужны."""

    def setUp(self):
        from core.warnlist import WarnsView
        bot = self.bot = MagicMock(db=DB(":memory:"))
        self.lead = True
        bot.has.side_effect = lambda m, roles: m.id == 1 and (self.lead or "hr_head" in roles)
        bot.num.return_value, bot.log, bot.can_unwarn.return_value = 3, AsyncMock(), (True, "")
        bot.embed.side_effect = lambda t, d, *a: discord.Embed(title=t, description=d)
        self.g = types.SimpleNamespace(id=5, get_member=lambda u: None if u == 99 else MagicMock(display_name=f"Имя{u}"))
        for gid, uid, act in ((5, 2, 1), (5, 2, 1), (5, 3, 1), (5, 4, 0), (6, 8, 1), (5, 99, 1)):
            bot.db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at, active) VALUES(?,?,1,?,?,?)",
                     gid, uid, f"причина {uid}", "2026-12-15T10:00:00", act)
        self.me = MagicMock(id=1)
        self.make = lambda uid=None: WarnsView(bot, self.g, self.me, uid)

    def test_flow(self):
        async def go():
            v = self.make()
            self.assertIn("3 чел.", v.embed.title)  # чужая семья и снятые — нет
            self.assertIn("<@2> — **2**", v.embed.description)
            sel = v.children[0]
            self.assertEqual({o.value for o in sel.options}, {"2", "3", "99"})
            inter = MagicMock(user=self.me, response=AsyncMock(), edit_original_response=AsyncMock())
            sel._values = ["2"]
            await sel.callback(inter)
            self.assertIn("Имя2", v.embed.title)
            self.assertEqual(len(v.children[0].options), 2)
            v.children[0]._values = ["1"]
            await v.children[0].callback(inter)
            self.assertIn("Снято: 1", v.embed.description)
            self.assertEqual([r["active"] for r in self.bot.db.all("SELECT active FROM warns ORDER BY id")], [0, 1, 1, 0, 1, 1])
            await v.children[-1].callback(inter)
            self.assertIn("3 чел.", v.embed.title)
        asyncio.run(go())

    def test_hr_only_looks_and_foreign_warn_is_safe(self):
        async def go():
            self.lead = False
            self.assertEqual(len(self.make(2).children), 1)  # только «К списку»
            from core.warnlist import remove
            self.assertEqual(await remove(self.bot, self.g, [5], self.me), 0)  # выговор другой семьи
        asyncio.run(go())

    def test_many(self):
        async def go():
            for u in range(100, 140):
                self.bot.db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at) VALUES(5,?,1,'x','2026')", u)
            v = self.make()
            self.assertEqual(len(v.children[0].options), 25)
            await v.children[2].callback(MagicMock(response=AsyncMock()))
            self.assertEqual(len(v.children[0].options), 18)
        asyncio.run(go())


class LawyerThreadGone(unittest.TestCase):
    def test_deleted_thread_is_not_an_error(self):
        """Ветку удалили, пока юрист думал (ошибка №14)."""
        from cogs.lawyer import Lawyer
        gone = discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 10003, "message": "Unknown Channel"})
        bot = MagicMock(db=DB(":memory:"))
        bot.user = MagicMock(id=77, mention="<@77>")
        bot.get_cog.return_value = None
        bot.ai_for.return_value.vision = False
        cog = Lawyer.__new__(Lawyer)
        cog.bot = bot
        cog.cooldown_left = lambda uid: 0
        cog.safe_full = AsyncMock(return_value={"text": "ответ", "sources": [], "mode": "q", "questions": []})

        async def answer(send, *a, **k):
            self.assertIsNone(await send(content="x"))
        cog.send_answer = answer
        msg = MagicMock(content="<@77> что за статья?", attachments=[], mention_everyone=False)
        msg.author.bot = False
        msg.reply = AsyncMock(side_effect=gone)
        asyncio.run(cog.on_message(msg))
        msg.reply.assert_awaited()


if __name__ == "__main__":
    unittest.main()
