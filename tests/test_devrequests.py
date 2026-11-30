"""Заказы доработок: заказ → задача с меткой, ветка → PR, тесты → кнопки владельцу, «Принять» → влить."""
import asyncio
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import devrequests as dr
from core import config
from core.botcore import FamilyBot
from core.db import DB


class FakeGH:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    async def gh(self, method, path, token, payload=None):
        self.calls.append((method, path, payload))
        for (m, prefix), ans in self.answers.items():
            if m == method and path.startswith(prefix):
                return ans
        return 404, {}


def make(answers, owner=1):
    bot = MagicMock()
    bot.db = DB(":memory:")
    bot.db.c.executescript(dr.SCHEMA)
    bot.db.set("dev:gh_token", "t")
    bot.db.set("dev:gh_repo", "o/r")
    gh = FakeGH(answers)
    bot.get_cog.side_effect = lambda n: gh if n == "ErrorWatch" else None
    home = MagicMock()
    home.owner_id, home.id = owner, 100
    bot.guilds = [home]
    bot.is_home.side_effect = lambda g: g is home
    bot.has.return_value = False
    cog = dr.DevRequests.__new__(dr.DevRequests)
    cog.bot = bot
    return cog, gh, home


class Flow(unittest.TestCase):
    def test_wiring(self):
        self.assertIn("cogs.devrequests", config.EXTENSIONS)
        self.assertIn("заказ", FamilyBot.COMMAND_GROUPS["бот"][2])
        wf = open(os.path.join(os.path.dirname(__file__), "..", ".github", "workflows", "claude-request.yml"),
                  encoding="utf-8").read()
        self.assertIn("github.event.label.name == 'bot-request'", wf)
        self.assertIn("claude/req-${{ github.event.issue.number }}", wf)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", wf)

    def test_checks_verdict(self):
        self.assertIsNone(dr.checks_verdict([]))
        self.assertIsNone(dr.checks_verdict([{"status": "in_progress"}]))
        self.assertTrue(dr.checks_verdict([{"status": "completed", "conclusion": "success"},
                                           {"status": "completed", "conclusion": "skipped"}]))
        self.assertFalse(dr.checks_verdict([{"status": "completed", "conclusion": "failure"}]))

    def test_order_only_home_leadership(self):
        cog, gh, home = make({("POST", "/repos/o/r/issues"): (201, {"number": 12})})
        stranger = MagicMock(spec=dr.discord.Member)
        stranger.id = 5
        self.assertIn("⛔", asyncio.run(cog.order(home, stranger, "научись делать что-то полезное")))
        other = MagicMock()
        boss = MagicMock(spec=dr.discord.Member)
        boss.id = 1
        self.assertIn("⛔", asyncio.run(cog.order(other, boss, "научись делать что-то полезное")))
        self.assertFalse(gh.calls)

    def test_order_creates_issue_then_label(self):
        cog, gh, home = make({("POST", "/repos/o/r/issues/12/labels"): (200, []),
                              ("POST", "/repos/o/r/issues"): (201, {"number": 12})})
        boss = MagicMock(spec=dr.discord.Member)
        boss.id = 1
        res = asyncio.run(cog.order(home, boss, "научись показывать, кто выбрал армию"))
        self.assertIn("#12", res)
        self.assertEqual([c[1] for c in gh.calls], ["/repos/o/r/issues", "/repos/o/r/issues/12/labels"])
        self.assertEqual(gh.calls[1][2], {"labels": ["bot-request"]})
        self.assertEqual(cog.bot.db.one("SELECT status FROM dev_requests")["status"], "queued")

    def test_branch_opens_pr_then_ready_notifies(self):
        cog, gh, home = make({
            ("GET", "/repos/o/r/git/ref/heads/claude/req-12"): (200, {"object": {"sha": "abc"}}),
            ("GET", "/repos/o/r/commits/abc/check-runs"): (200, {"check_runs": [
                {"status": "completed", "conclusion": "success"}]}),
            ("GET", "/repos/o/r/commits/abc"): (200, {"commit": {"message": "Список армии\n\nКоманда /армия"}}),
            ("POST", "/repos/o/r/pulls"): (201, {"number": 30, "head": {"sha": "abc"}}),
            ("GET", "/repos/o/r/pulls/30"): (200, {"number": 30, "head": {"sha": "abc"}, "state": "open",
                                                    "merged": False, "html_url": "u", "changed_files": 3}),
        })
        now = int(time.time())
        cog.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, created, updated) VALUES(1,1,'x',12,?,?)",
                     now, now)
        cog.notify = AsyncMock()
        r = cog.bot.db.one("SELECT * FROM dev_requests")
        asyncio.run(cog.step_queued(gh, "t", "o/r", r))
        r = cog.bot.db.one("SELECT * FROM dev_requests")
        self.assertEqual((r["status"], r["pr"]), ("coded", 30))
        self.assertIn("Closes #12", [c for c in gh.calls if c[1] == "/repos/o/r/pulls"][0][2]["body"])
        asyncio.run(cog.step_coded(gh, "t", "o/r", r))
        self.assertEqual(cog.bot.db.one("SELECT status FROM dev_requests")["status"], "ready")
        self.assertTrue(cog.notify.call_args.kwargs["ok"])

    def test_no_branch_too_long_fails(self):
        cog, gh, home = make({})
        old = int(time.time()) - dr.WAIT_CODE - 10
        cog.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, created, updated) VALUES(1,1,'x',12,?,?)",
                     old, old)
        cog.notify = AsyncMock()
        asyncio.run(cog.step_queued(gh, "t", "o/r", cog.bot.db.one("SELECT * FROM dev_requests")))
        self.assertEqual(cog.bot.db.one("SELECT status FROM dev_requests")["status"], "failed")
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", cog.notify.call_args.args[1])

    def test_closed_issue_is_done(self):
        cog, gh, home = make({("GET", "/repos/o/r/issues/12"): (200, {"state": "closed"})})
        cog.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, created, updated) VALUES(1,1,'x',12,0,0)")
        cog.notify = AsyncMock()
        asyncio.run(cog.step_queued(gh, "t", "o/r", cog.bot.db.one("SELECT * FROM dev_requests")))
        self.assertEqual(cog.bot.db.one("SELECT status FROM dev_requests")["status"], "merged")
        self.assertFalse(cog.notify.called)

    def test_pr_forbidden_warns_once(self):
        cog, gh, home = make({
            ("GET", "/repos/o/r/git/ref/heads/claude/req-12"): (200, {"object": {"sha": "abc"}}),
            ("POST", "/repos/o/r/pulls"): (403, {}),
        })
        now = int(time.time())
        cog.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, created, updated) VALUES(1,1,'x',12,?,?)",
                     now, now)
        cog.notify = AsyncMock()
        for _ in range(2):
            asyncio.run(cog.step_queued(gh, "t", "o/r", cog.bot.db.one("SELECT * FROM dev_requests")))
        self.assertEqual(cog.notify.call_count, 1)
        self.assertIn("Pull requests", cog.notify.call_args.args[1])
        self.assertEqual(cog.bot.db.one("SELECT status FROM dev_requests")["status"], "queued")

    def test_decide_owner_only_and_merge(self):
        cog, gh, home = make({("PUT", "/repos/o/r/pulls/30/merge"): (200, {"merged": True}),
                              ("DELETE", "/repos/o/r/git/refs"): (204, {})})
        cog.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, pr, sha, status, created, updated) "
                     "VALUES(1,1,'x',12,30,'abc','ready',0,0)")

        def inter(uid):
            i = MagicMock()
            i.user.id = uid
            i.response.send_message = AsyncMock()
            i.response.defer = AsyncMock()
            i.followup.send = AsyncMock()
            i.message.edit = AsyncMock()
            return i

        stranger = inter(7)
        asyncio.run(cog.decide(stranger, 1, True))
        self.assertIn("⛔", stranger.response.send_message.call_args.args[0])
        boss = inter(1)
        asyncio.run(cog.decide(boss, 1, True))
        self.assertIn("влит", boss.followup.send.call_args.args[0])
        self.assertEqual(cog.bot.db.one("SELECT status FROM dev_requests")["status"], "merged")
        merge = [c for c in gh.calls if c[0] == "PUT"][0]
        self.assertEqual(merge[2]["sha"], "abc")  # вливаем ровно то, что проверили


if __name__ == "__main__":
    unittest.main()
