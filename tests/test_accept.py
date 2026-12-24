# -*- coding: utf-8 -*-
"""Приём в семью: ни карточка, ни опоздавшее нажатие, ни второй рекрутёр приём не ломают."""
import asyncio
import io
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from cogs.applications import Applications, ExamSession  # noqa: E402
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
        self.assertEqual(draw.call_args.args[2], "Ivan Ульянов")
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
