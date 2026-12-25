"""Своя иерархия ролей и свои каналы: уровни/доступы → role:/rolex:, «не нужна» роль и канал, сборка их не создаёт."""
import asyncio
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import discord

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import server_setup as ss  # noqa: E402
from cogs import web as w  # noqa: E402
from core import config, layout  # noqa: E402
from core.db import DB  # noqa: E402
from tests.test_web import make_bot  # noqa: E402


def role(rid, name, pos):
    r = MagicMock()
    r.id, r.name, r.position, r.managed = rid, name, pos, False
    r.is_default.return_value = False
    r.colour.value = 0
    r.members = []
    return r


class Roles(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.roles = {1: 50, 2: 40, 3: 30, 4: 20, 5: 10}  # 1 — Босс, 2 — Капитан, 3 — Лейтенант, 4 — Боец, 5 — Юнга

    def test_levels_and_access(self):
        m = {1: ("leader", []), 2: ("senior", ["treasurer"]), 3: ("senior", ["hr_head", "recruiter"]),
             4: ("member", []), 5: ("junior", [])}
        ch = layout.apply_roles(self.db, 5, m, self.roles, {1: "Босс", 2: "Капитан"})
        self.assertEqual(self.db.gget(5, "role:leader"), "1")
        self.assertEqual(self.db.gget(5, "role:senior"), "2")  # основная — самая высокая
        self.assertEqual(self.db.gget(5, "rolex:senior"), "3")
        self.assertEqual(self.db.gget(5, "role:treasurer"), "2")
        self.assertEqual(sorted(layout.key_ids(self.db, 5, "member")), [4, 5])
        self.assertEqual(self.db.gget(5, "rolelvl:5"), "junior")
        self.assertEqual(self.db.gget(5, "rolemap:senior"), "1")  # своя роль — права не трогаем
        self.assertTrue(layout.role_off(self.db, 5, "guest"))     # ни одной роли — сборка не создаёт
        self.assertTrue(layout.role_off(self.db, 5, "diplomat"))
        self.assertFalse(layout.role_off(self.db, 5, "senior"))
        self.assertTrue(any("Капитан" in c for c in ch))
        cur = layout.current(self.db, 5)
        self.assertEqual(cur[5], ("junior", []))
        self.assertEqual(cur[3], ("senior", ["hr_head", "recruiter"]))
        # снять уровень и доступы у Лейтенанта; основную роль старшего состава не дёргаем
        m[3] = ("", [])
        layout.apply_roles(self.db, 5, m, self.roles)
        self.assertIsNone(self.db.gget(5, "rolex:senior"))
        self.assertTrue(layout.role_off(self.db, 5, "hr_head"))
        self.assertNotIn(3, layout.current(self.db, 5))
        # роль-основу заменили — основная меняется на оставшуюся
        m[2] = ("member", ["treasurer"])
        m[3] = ("senior", [])
        layout.apply_roles(self.db, 5, m, self.roles)
        self.assertEqual(self.db.gget(5, "role:senior"), "3")
        self.assertEqual(self.db.gget(5, "role:member"), "4")  # прежняя основная осталась на месте
        self.assertEqual(sorted(layout.key_ids(self.db, 5, "member")), [2, 4, 5])

    def test_bot_role_respects_off(self):
        from core.botcore import FamilyBot
        fb = MagicMock()
        fb.db = self.db
        g = MagicMock(spec=discord.Guild)
        g.id = 5
        g.roles = [NS(name=config.ROLE_NAMES["guest"], id=9)]
        g.get_role.return_value = None
        self.assertIsNotNone(FamilyBot.role(fb, g, "guest"))  # по названию — как раньше
        self.db.gset(5, "roleoff:guest", 1)
        self.assertIsNone(FamilyBot.role(fb, g, "guest"))


class Channels(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")

    def test_assign_and_need(self):
        ch, warn = layout.apply_channels(
            self.db, 5, {10: "news", 11: "meeting", 12: "news", 13: "chat"}, {10, 11, 12, 13},
            {"chronicle": False, "achievements": True}, {10: "text", 11: "voice", 12: "text", 13: "voice"},
            {10: "анонсы", 11: "Сходка", 12: "второй", 13: "войс"})
        self.assertEqual(self.db.gget(5, "ch:news"), "10")
        self.assertEqual(self.db.gget(5, "chmap:news"), "1")
        self.assertEqual(self.db.gget(5, "ch:meeting"), "11")
        self.assertIsNone(self.db.gget(5, "ch:chat"))             # войс не может быть текстовым чатом
        self.assertEqual(len(warn), 2)                            # дубль «объявлений» и неверный тип
        self.assertTrue(layout.chan_off(self.db, 5, "chronicle"))
        self.assertFalse(layout.chan_off(self.db, 5, "achievements"))
        # сняли назначение — канал отвязан; снова нужен — флаг снимается
        layout.apply_channels(self.db, 5, {10: "", 11: "meeting"}, {10, 11}, {"chronicle": True}, {10: "text",
                                                                                                    11: "voice"})
        self.assertIsNone(self.db.gget(5, "ch:news"))
        self.assertFalse(layout.chan_off(self.db, 5, "chronicle"))


class Hints(unittest.TestCase):
    def test_names(self):
        self.assertEqual(layout.role_hint("🦅 Капитан"), ("senior", []))
        self.assertEqual(layout.role_hint("Младший состав"), ("junior", []))
        self.assertEqual(layout.role_hint("💰 Казначей"), ("", ["treasurer"]))
        self.assertEqual(layout.role_hint("VIP"), ("", []))
        self.assertEqual(layout.chan_hint("📢・объявления", "text"), "news")
        self.assertEqual(layout.chan_hint("Кухня", "voice"), "kitchen")
        self.assertEqual(layout.chan_hint("Кухня", "text"), "")           # другой тип
        self.assertEqual(layout.chan_hint("правила", "text", {"rules"}), "")  # уже занято


class Build(unittest.TestCase):
    """«Собрать сервер» не создаёт ненужные роли и каналы, свои роли семьи получают права в каналах."""

    def run_build(self, db, off_keys=(), bind=False, own=None, feature=lambda g, k: True):
        bot = MagicMock()
        bot.db = db
        g = MagicMock(spec=discord.Guild)
        g.id = 5
        g.roles, g.categories, g.channels = [], [], []
        made_roles, made_ch, made_cat = [], [], []
        own = own or {}
        g.get_role.side_effect = lambda rid: own.get(rid)
        g.get_channel.return_value = None

        async def create_role(name, **kw):
            r = role(1000 + len(made_roles), name, 1)
            made_roles.append(name)
            own[r.id] = r
            return r

        async def create_cat(name, overwrites=None):
            c = MagicMock()
            c.id, c.name, c.channels = 2000 + len(made_cat), name, []
            made_cat.append(name)
            return c

        async def create_ch(name, **kw):
            c = MagicMock(spec=discord.TextChannel)
            c.id = 3000 + len(made_ch)
            made_ch.append((name, kw.get("overwrites")))
            return c

        g.create_role = create_role
        g.create_category = create_cat
        g.create_text_channel = create_ch
        g.create_voice_channel = create_ch
        g.me.top_role.__le__ = lambda s, o: False
        bot.is_home.return_value = False
        bot.feature.side_effect = feature
        bot.role.side_effect = lambda guild, k: None if db.gget(5, f"roleoff:{k}") else (
            own.get(int(db.gget(5, f"role:{k}"))) if db.gget(5, f"role:{k}") else None)
        bot.ch.side_effect = lambda guild, k: None
        for k in off_keys:
            db.gset(5, f"choff:{k}", 1)
        if bind:
            db.gset(5, "build:roles", "bind")

        async def progress(_):
            pass

        ss_hide = ss.hide_voices_from_friends
        ss.hide_voices_from_friends = AsyncMock(return_value=0)
        try:
            asyncio.run(ss.build_server(bot, g, progress))
        finally:
            ss.hide_voices_from_friends = ss_hide
        return made_roles, made_ch, made_cat

    def test_skip_off(self):
        db = DB(":memory:")
        db.gset(5, "roleoff:guest", 1)
        roles, chans, cats = self.run_build(db, off_keys=["chronicle", "achievements"])
        names = [n for n, _ in chans]
        self.assertNotIn(config.ROLE_NAMES["guest"], roles)
        self.assertIn(config.ROLE_NAMES["member"], roles)
        self.assertNotIn("📖・летопись", names)
        self.assertNotIn("🏆・достижения", names)
        self.assertIn("📢・объявления", names)

    def test_role_of_switched_off_module(self):
        """«📋 Контракты» нужна, только когда компания включена: чужим семьям её не создаём."""
        for on in (False, True):
            made = self.run_build(DB(":memory:"), feature=lambda g, k, on=on: on if k.startswith("company") else True)[0]
            self.assertEqual("📋 Контракты" in made, on)
            self.assertIn("🔔 Сборы", made)

    def test_bind_only_and_own_roles_in_overwrites(self):
        db = DB(":memory:")
        cap = role(77, "Капитан", 20)
        boss = role(78, "Босс", 30)
        db.gset(5, "role:leader", 78)
        db.gset(5, "role:senior", 77)
        db.gset(5, "rolemap:leader", 1)
        db.gset(5, "rolemap:senior", 1)
        lt = role(79, "Лейтенант", 19)
        db.gset(5, "rolex:senior", 79)
        # вся категория РУКОВОДСТВО не нужна — пустой категории не будет
        lead_keys = [k for c in config.STRUCTURE if c["name"] == "🔒 РУКОВОДСТВО" for _, k, _, _ in c["channels"]]
        roles, chans, cats = self.run_build(db, off_keys=lead_keys, bind=True, own={77: cap, 78: boss, 79: lt})
        self.assertEqual(roles, [])  # ни одной новой роли
        self.assertNotIn("🔒 РУКОВОДСТВО", cats)
        garage = dict(chans)["🚗・автопарк"]  # пишут LEAD + senior — и основная, и доп. роль старшего состава
        self.assertIn(cap, garage)
        self.assertIn(lt, garage)


class Site(unittest.TestCase):
    def setUp(self):
        self.bot, self.g = make_bot()
        self.cog = w.Web(self.bot)
        self.r = {1: role(1, "Босс", 50), 2: role(2, "Капитан", 40), 3: role(3, "Боец", 30)}
        self.g.roles = list(self.r.values())
        self.g.get_role.side_effect = lambda rid: self.r.get(rid)
        self.g.me = None

    def test_rolemap_form(self):
        data = {"rids": "1,2,3", "lv:1": "leader", "lv:2": "senior", "ac:2": ["treasurer", "bogus"],
                "lv:3": "junior", "mode": "bind", "mk": ["guest"]}
        out, err = asyncio.run(self.cog.save_rolemap(self.g, data))
        self.assertIsNone(err)
        self.assertEqual(self.bot.db.gget(5, "role:treasurer"), "2")
        self.assertEqual(self.bot.db.gget(5, "build:roles"), "bind")
        self.assertFalse(layout.role_off(self.bot.db, 5, "guest"))  # отмечено «создать»
        self.assertTrue(layout.role_off(self.bot.db, 5, "friend"))
        html = self.cog.t_roles(self.g, {"u": 11, "e": 9e9})
        self.assertIn("Капитан", html)
        self.assertIn('value="senior" selected', html)
        self.assertIn('value="treasurer" checked', html)

    def test_place_for(self):
        layout.apply_roles(self.bot.db, 5, {1: ("leader", []), 2: ("senior", []), 3: ("member", [])},
                           {1: 50, 2: 40, 3: 30})
        self.g.me = MagicMock()
        self.g.me.top_role.position = 60
        self.assertEqual(self.cog.place_for(self.g, "senior"), 49)   # сразу под Главой
        self.assertEqual(self.cog.place_for(self.g, "junior"), 29)   # под основным составом
        self.assertEqual(self.cog.place_for(self.g, "council"), 49)

    def test_chanmap_form(self):
        t, v = MagicMock(), MagicMock()
        t.id, t.name, t.type, t.position, t.category = 10, "анонсы", discord.ChannelType.text, 1, None
        v.id, v.name, v.type, v.position, v.category = 11, "Сходка", discord.ChannelType.voice, 2, None
        self.g.channels = [t, v]
        self.g.get_channel.side_effect = lambda cid: {10: t, 11: v}.get(cid)
        data = {"cids": "10,11", "cc:10": "news", "cn:10": "анонсы", "cc:11": "meeting", "cn:11": "Сходка",
                "need_keys": "chronicle,achievements", "need": ["achievements"]}
        out, err = asyncio.run(self.cog.save_chanmap(self.g, data))
        self.assertIsNone(err)
        self.assertEqual(self.bot.db.gget(5, "ch:meeting"), "11")
        self.assertTrue(layout.chan_off(self.bot.db, 5, "chronicle"))
        self.assertFalse(layout.chan_off(self.bot.db, 5, "chronicle_x"))
        self.assertFalse(layout.chan_off(self.bot.db, 5, "rules"))  # не было в списке — не трогаем
        html = self.cog.t_channels(self.g, {"u": 11, "e": 9e9})
        self.assertIn('value="news" selected', html)
        self.assertNotIn('name="need" value="news"', html)


if __name__ == "__main__":
    unittest.main()
