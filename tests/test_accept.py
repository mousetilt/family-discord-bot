# -*- coding: utf-8 -*-
"""Приём в семью: фамилия семьи в нике (hr:surname), и чтобы ни ник, ни карточка, ни опоздавшее нажатие приём не ломали."""
import asyncio
import io
import os
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from cogs.applications import Applications, ExamSession  # noqa: E402
from cogs.nickcheck import NickCheck, family_nick  # noqa: E402
from tests.test_fix_d2 import GID, Family  # noqa: E402

NO = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")
LATE = discord.NotFound(MagicMock(status=404, reason="Not Found"), {"code": 10062, "message": "Unknown interaction"})


class Case(unittest.TestCase):
    def setUp(self):
        self.f = f = Family(council=8, hr_head=6)
        self.db = f.bot.db
        self.chans = {}
        f.bot.ch = MagicMock(side_effect=lambda g, k: self.chans.get(k))
        f.bot.get_cog = MagicMock(return_value=None)
        self.cog = cog = object.__new__(Applications)
        cog.bot, cog.sessions = f.bot, {}
        cog.stat, cog.refresh_panel, cog.to_archive = MagicMock(), MagicMock(), MagicMock()
        self.hr, self.boss, self.m = f.member(1, "recruiter"), f.member(4, "council"), f.member(2)
        self.m.display_avatar.url = "https://cdn.discordapp.com/x.png"
        self.m.display_avatar.replace.return_value.read = AsyncMock(return_value=None)
        self.m.created_at = discord.utils.utcnow()
        f.g.get_member.side_effect = {2: self.m}.get
        self.on(True)

    def on(self, yes):
        self.db.gset(GID, "mod:hr:surname", "1" if yes else "0")

    def app(self, nick="Ivan_Petrov", static="77", status="new"):
        return self.db.q("INSERT INTO applications(guild_id,user_id,nick,static_id,status,created_at) VALUES(?,?,?,?,?,?)",
                         GID, 2, nick, static, status, "2026-01-01T00:00:00+00:00").lastrowid

    def row(self, aid):
        return self.db.one("SELECT * FROM applications WHERE id=?", aid)

    def press(self, aid, who=None, **resp):
        inter = MagicMock(user=who or self.hr, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock(),
                          edit_original_response=AsyncMock(), message=MagicMock(edit=AsyncMock()))
        for k, v in resp.items():
            getattr(inter.response, k).side_effect = v
        asyncio.run(self.cog.act(inter, "accept", aid))
        return inter

    def manual(self, *args, by=None):
        return asyncio.run(self.cog.manual_accept(self.f.g, by or self.boss, self.m, *args))

    def nick(self):
        return self.m.edit.await_args.kwargs["nick"] if self.m.edit.await_count else None

    def logged(self):
        return " ".join(str(c.args[1]) for c in self.f.bot.log.await_args_list)


class FamilySurname(Case):
    def test_both_ways(self):
        """По карточке и вручную: имя и ID прежние, фамилия семьи; ник в заявке не меняется, проверка ников довольна."""
        check = NickCheck.__new__(NickCheck)
        check.bot = self.f.bot
        for template, want in (("Имя Фамилия [ID]", "Ivan Ulyanov [77]"), ("Имя_Фамилия | ID", "Ivan_Ulyanov | 77"), (None, "Ivan Ulyanov [77]")):
            (self.db.gset(GID, "nick:template", template) if template else self.db.gdel(GID, "nick:template"))
            for manual in (False, True):
                self.m.edit.reset_mock()
                self.m.roles = []
                self.db.q("DELETE FROM applications")
                aid = self.app()
                self.assertTrue(self.manual()[0]) if manual else self.press(aid)
                self.assertEqual((self.nick(), self.row(aid)["status"], self.row(aid)["nick"]), (want, "accepted", "Ivan_Petrov"))
                self.assertTrue(check.ok(self.f.g, self.nick()))
                self.assertEqual(check.suggest(self.m), want)  # «готовый ник» — такой же
        self.assertNotIn("вручную", self.logged().replace("вручную, минуя", ""))

    def test_woman(self):
        self.press(self.app("Мария Петрова"))
        self.assertEqual(self.nick(), "Мария Ульянова [77]")

    def test_other_family_and_own_name(self):
        self.db.gset(GID, "family:name", "Вяземские")
        self.press(self.app("Maria_Petrova"))
        self.assertEqual(self.nick(), "Maria Vyazemskaya [77]")

    def test_manual_without_nick(self):
        """/принять без ника: фамилию меняем прямо в нике с сервера, остальное как было."""
        self.m.display_name = "Иван Петров | 5"
        self.assertTrue(self.manual()[0])
        self.assertEqual(self.nick(), "Иван Ульянов | 5")

    def test_off_keeps_own_surname(self):
        self.on(False)
        for template in ("Имя Фамилия [ID]", None):
            (self.db.gset(GID, "nick:template", template) if template else self.db.gdel(GID, "nick:template"))
            self.assertEqual(family_nick(self.f.bot, self.f.g, "Ivan_Petrov", "77"), ("Ivan Petrov [77]", ""))
        long = family_nick(self.f.bot, self.f.g, "Константин_Константинопольский", "1234567")[0]
        self.assertTrue(long.endswith(" [1234567]") and len(long) <= 32, long)  # ID не обрезан

    def test_not_understood(self):
        """Не понял — фамилию не трогает, человек принят, кадрам строка."""
        self.press(aid := self.app("Kotik"))
        self.assertEqual((self.nick(), self.row(aid)["status"]), ("Kotik [77]", "accepted"))
        self.assertIn("Kotik", self.logged())
        self.assertIn("вручную", self.logged())
        self.db.gset(GID, "family:name", "Белые волки")
        self.assertIn("Белые волки", family_nick(self.f.bot, self.f.g, "Ivan_Petrov", "77")[1])

    def test_template_without_surname(self):
        self.db.gset(GID, "nick:template", "Имя [ID]")
        self.assertEqual(family_nick(self.f.bot, self.f.g, "Ivan_Petrov", "77"), ("Ivan [77]", ""))

    def test_no_rights(self):
        """Роль человека выше роли бота: приём проходит, в журнале — на какой ник поменять."""
        self.m.edit.side_effect = NO
        self.press(aid := self.app())
        self.assertEqual((self.row(aid)["status"], [r.name for r in self.m.roles]), ("accepted", ["newbie"]))
        self.assertIn("`Ivan Ulyanov [77]`", self.logged())
        self.assertEqual(self.f.events(), ["rank", "accepted"])

    def test_broken_nick_does_not_stop(self):
        with patch("cogs.nickcheck.family_nick", side_effect=RuntimeError("сбой")), self.assertLogs("family-bot.apps", "ERROR"):
            self.press(aid := self.app())
        self.assertEqual((self.row(aid)["status"], self.f.events()), ("accepted", ["rank", "accepted"]))


class Toggle(unittest.TestCase):
    """Тумблер: по умолчанию выключен, у главного сервера включается сам один раз."""

    def run_init(self, bot, gid, home):
        cog = object.__new__(Applications)
        cog.bot, bot.is_home = bot, lambda g: home
        with patch.object(type(bot), "home_id", 1):
            cog.surname_init(types.SimpleNamespace(id=gid, guild_id=gid))

    def test_init(self):
        f = Family()
        bot, db = f.bot, f.bot.db
        self.assertFalse(bot.feature(GID, "hr:surname"))
        self.run_init(bot, GID, True)
        self.assertTrue(bot.feature(GID, "hr:surname"))
        db.gset(GID, "mod:hr:surname", "0")  # выключили руками — сам больше не включается
        self.run_init(bot, GID, True)
        self.assertFalse(bot.feature(GID, "hr:surname"))

    def test_others(self):
        """Чужая семья: новая — выключено; у которой бот и раньше ставил фамилию семьи — остаётся включённым."""
        bot = Family().bot
        db = bot.db
        for gid, name, template, was, want in ((6, "Легасовы", None, True, True), (7, "Легасовы", None, False, False), (8, "Легасовы", "Имя_Фамилия", True, False),
                                               (9, "Black Rose", None, True, False), (10, "Волки", None, True, False)):
            db.gset(gid, "family:name", name)
            if template:
                db.gset(gid, "nick:template", template)
            if was:
                db.q("INSERT INTO applications(guild_id,user_id,status) VALUES(?,1,'accepted')", gid)
            self.run_init(bot, gid, False)
            self.assertIs(bot.feature(gid, "hr:surname"), want, (gid, name))

    def test_health_note(self):
        from core import health
        f = Family()
        f.bot.ch = MagicMock(return_value=None)
        f.g.me.guild_permissions, f.g.roles = discord.Permissions.all(), []
        for name, want in (("Ульяновы", False), ("Белые волки", True)):
            f.bot.db.gset(GID, "mod:hr:surname", "1")
            f.bot.db.gset(GID, "family:name", name)
            self.assertIs(any("фамилию не вывести" in i.text for i in health.check(f.bot, f.g)), want, name)


class Welcome(Case):
    """С-100: украшения — отдельно от приёма."""

    def accept(self):
        async def go():
            await self.cog.accept(self.f.g, self.boss, self.row(aid), self.m)
            self.before = self.f.events()
            await asyncio.gather(*self.f.bot.__dict__.get("_bg_tasks", ()))
        aid = self.app()
        asyncio.run(go())

    def test_card(self):
        self.chans["chat"] = chat = MagicMock(send=AsyncMock())
        with patch("cogs.applications.images.welcome_card", return_value=io.BytesIO(b"png")) as draw:
            self.accept()
        self.assertEqual(draw.call_args.args[2], "Ivan Ulyanov")  # на карточке то же имя, что в нике
        self.assertEqual(chat.send.await_args.kwargs["file"].filename, "new_member.png")
        self.assertEqual(self.before, ["rank", "accepted"])  # журнал и событие — до поздравления

    def test_chat_closed_or_card_broken(self):
        self.chans["chat"] = chat = MagicMock(send=AsyncMock(side_effect=NO))
        with self.assertLogs("family-bot.apps", "WARNING"):
            self.accept()
        self.assertIn("принят в семью", self.logged())
        self.assertEqual(self.f.events(), ["rank", "accepted"])
        chat.send.side_effect = None
        self.m.roles = []
        with patch("cogs.applications.images.welcome_card", side_effect=OSError("шрифт")), self.assertLogs("family-bot.apps", "ERROR"):
            self.accept()
        self.assertIn("Встречайте", chat.send.await_args.kwargs["content"])
        self.assertNotIn("file", chat.send.await_args.kwargs)


class Presses(Case):
    def test_late_answer(self):
        """С-102: Discord не дождался ответа — человек всё равно принят, карточка закрыта через само сообщение."""
        aid = self.app()
        inter = MagicMock(user=self.hr, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock(),
                          edit_original_response=AsyncMock(side_effect=LATE), message=MagicMock(edit=AsyncMock()))
        inter.response.defer.side_effect = LATE
        asyncio.run(self.cog.act(inter, "accept", aid))
        self.assertEqual((self.row(aid)["status"], [r.name for r in self.m.roles]), ("accepted", ["newbie"]))
        inter.message.edit.assert_awaited_once()

    def test_late_and_refused(self):
        self.m.add_roles.side_effect = NO
        aid = self.app()
        inter = MagicMock(user=self.hr, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock(), message=None)
        inter.response.defer.side_effect = inter.followup.send.side_effect = LATE
        asyncio.run(self.cog.act(inter, "accept", aid))
        self.assertEqual(self.row(aid)["status"], "new")
        self.assertIn("не принят", self.logged())  # личный ответ не дошёл — причина в журнале

    def test_double_manual(self):
        """С-104: два нажатия «Принять вручную» — одна заявка и одна оплата."""
        async def go():
            give = self.m.add_roles.side_effect

            async def slow(*a, **k):
                await asyncio.sleep(0.02)
                await give(*a, **k)
            self.m.add_roles.side_effect = slow
            return await asyncio.gather(*(self.cog.manual_accept(self.f.g, self.boss, self.m) for _ in range(2)))
        for status in (None, "exam_failed"):
            self.db.q("DELETE FROM applications")
            self.m.roles, self.m.add_roles.side_effect = [], self.f.member(2).add_roles.side_effect
            self.cog.stat.reset_mock()
            if status:
                self.app(status=status)

            async def add(*roles, reason=None):
                self.m.roles = self.m.roles + list(roles)
            self.m.add_roles.side_effect = add
            res = asyncio.run(go())
            self.assertEqual(sorted(ok for ok, _ in res), [False, True], res)
            self.assertEqual(self.db.one("SELECT COUNT(*) n FROM applications")["n"], 1)
            self.cog.stat.assert_called_once()

    def test_recruiter_cannot_skip_exam(self):
        """С-3: тест не сдан — рекрутёр в обход принять не может, а начальник кадров, старший состав и совет могут."""
        ok, text = self.manual(by=self.hr)
        self.assertFalse(ok)
        self.assertIn("не сдавал тест", text)
        self.assertIsNone(self.db.one("SELECT 1 FROM applications"))
        self.db.q("INSERT INTO exam_attempts(guild_id,user_id,passed,training) VALUES(?,2,1,0)", GID)
        self.assertTrue(self.manual(by=self.hr)[0])
        for why in ("hr_head", "senior", "council", "skipped", "no exam"):
            self.db.q("DELETE FROM applications")
            self.db.q("DELETE FROM exam_attempts")
            self.m.roles, by = [], self.hr
            if why == "skipped":  # тест ему уже разрешили пропустить
                self.db.q("UPDATE applications SET exam_skipped=1 WHERE id=?", self.app(status="exam"))
            elif why == "no exam":
                self.db.gset(GID, "mod:hr:exam", "0")
            else:
                by = self.f.member(5, why)
            self.assertTrue(self.manual(by=by)[0], why)

    def test_test_finished_after_decision(self):
        """С-54: приняли вручную, а он дощёлкал тест — принятый не становится «не сдал»."""
        aid = self.app(status="exam")
        q = [{"q": "?", "options": ["а", "б"], "correct": 0, "id": 1, "topic": "семья"}]
        s = ExamSession(2, aid, q, 1, conf={"n": 1, "pass": 1, "time": 10, "retry": 60})
        self.assertTrue(self.manual()[0])
        inter = MagicMock(user=self.m, guild=self.f.g, response=AsyncMock())
        asyncio.run(self.cog.answer(inter, s, 1))
        self.assertEqual(self.row(aid)["status"], "accepted")
        self.assertIn("решение", inter.response.edit_message.await_args.kwargs["embed"].description)
        s2 = ExamSession(2, aid, q, 1, conf={"n": 1, "pass": 1, "time": -1, "retry": 60})
        asyncio.run(self.cog.answer(inter, s2, 1))
        self.assertEqual(self.row(aid)["status"], "accepted")

    def test_deny_after_accept(self):
        """С-54: пока Discord принимал ответ, заявку принял другой — отказ её не перезапишет."""
        aid = self.app()
        inter = MagicMock(user=self.hr, guild=self.f.g, response=AsyncMock(), followup=AsyncMock(), message=MagicMock(edit=AsyncMock()))

        async def other(*a, **k):
            self.db.q("UPDATE applications SET status='accepted' WHERE id=?", aid)
        inter.response.defer.side_effect = other
        asyncio.run(self.cog.deny(inter, aid, "не подошёл"))
        self.assertEqual((self.row(aid)["status"], self.row(aid)["deny_reason"]), ("accepted", None))
        self.m.send.assert_not_awaited()
        self.assertIn("закрыта", inter.followup.send.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
