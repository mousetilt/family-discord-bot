# -*- coding: utf-8 -*-
"""Цены — только в каналах рынка, если так решил владелец сервера."""
import asyncio
import os
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from cogs.assistant import Assistant  # noqa: E402
from core import pricechat  # noqa: E402
from core.db import DB  # noqa: E402
from tests.test_game import Site  # noqa: E402

PRICE = {"type": "game_price", "query": "Sultan"}


class Where(unittest.TestCase):
    def setUp(self):
        bot = self.bot = MagicMock(db=DB(":memory:"))
        self.g = types.SimpleNamespace(id=5, guild_id=5, get_member=lambda u: None, voice_channels=[])
        self.chans = {k: MagicMock(id=i, mention=f"<#{i}>", parent_id=None) for i, k in ((1, "market"), (2, "market_chat"))}
        bot.ch.side_effect = lambda g, k: self.chans.get(k)
        bot.family_members.return_value = []
        bot.feature.return_value = False
        bot.log = AsyncMock()
        self.cog = Assistant(bot)
        bot.db.gset(5, pricechat.KEY, "trade")

    def go(self, plan, channel, request="почём Sultan?", **kw):
        send, self.cog.info = AsyncMock(), AsyncMock(return_value="Sultan — 500к")
        ctx = types.SimpleNamespace(guild=self.g, author=MagicMock(id=3), channel=channel, voice=False, mentions=[],
                                    content=request, **kw)
        asyncio.run(self.cog.proceed(ctx, request, send, plan, ""))
        return [c.kwargs.get("content") for c in send.await_args_list]

    def test_where(self):
        chat = MagicMock(id=9, parent_id=None)
        self.assertEqual(self.go([dict(PRICE)], chat), ["🛒 Про цены — в <#2> или <#1>, там и отвечу."])
        self.cog.info.assert_not_awaited()
        for ok in (self.chans["market"], self.chans["market_chat"], MagicMock(id=77, parent_id=1)):  # и ветка объявления
            self.assertIn("500к", self.go([dict(PRICE)], ok)[0])
        self.assertIn("500к", self.go([dict(PRICE)], chat, dm=True)[0])
        self.assertIn("500к", self.go([{"type": "game_rating"}], chat, "какое у нас место?")[0])  # не о ценах
        self.bot.db.gdel(5, pricechat.KEY)
        self.assertIn("500к", self.go([dict(PRICE)], chat)[0])

    def test_rest_of_request_is_done(self):
        out = self.go([dict(PRICE), {"type": "game_rating"}], MagicMock(id=9, parent_id=None))
        self.assertEqual(len(out), 2)
        self.assertEqual(self.cog.info.await_count, 1)

    def test_analyst_and_agent(self):
        yes = ("сколько стоит Sultan?", "какие цены на маркетплейсе", "что подорожало за неделю", "почем броник")
        no = ("кто чаще забирал капты?", "оцени активность семьи", "кто сдал взнос")
        for q in yes + no:
            self.assertEqual(pricechat.is_price({"type": "data", "question": q}), q in yes, q)
        msg = types.SimpleNamespace(guild=self.g, author=MagicMock(id=3), channel=MagicMock(id=9, parent_id=None), content="x")
        self.assertIn("Про цены", asyncio.run(self.cog.info(msg, dict(PRICE), [])))

    def test_no_market_channels(self):
        self.chans.clear()
        self.assertIsNone(pricechat.redirect(self.bot, self.g, MagicMock(id=9, parent_id=None)))


class OnSite(unittest.TestCase):
    run_site = Site.run_site

    def post(self, uid, chans=True):
        async def steps(cli, csrf, bot):
            c = MagicMock(id=1, mention="<#1>")
            c.name = "торг"
            bot.ch = lambda g, k: c if chans and k == "market" else None
            r = await cli.post("/g/5/game/where", data={"csrf": csrf, "where": "trade"}, allow_redirects=False)
            return r.headers["Location"], await (await cli.get("/g/5?tab=game")).text(), pricechat.on(bot.db, 5)
        return self.run_site(uid, steps)

    def test_owner(self):
        loc, page, on = self.post(10)
        self.assertIn("saved=", loc)
        self.assertTrue(on)
        self.assertIn('value="trade" selected', page)
        self.assertIn("#торг", page)

    def test_refused(self):
        self.assertFalse(self.post(LEADER)[2])
        loc, _, on = self.post(10, chans=False)
        self.assertIn("err=", loc)
        self.assertFalse(on)


LEADER = 11


if __name__ == "__main__":
    unittest.main()
