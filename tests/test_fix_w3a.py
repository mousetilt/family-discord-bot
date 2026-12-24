# -*- coding: utf-8 -*-
"""Исправления после ревью (волна 3a): роли с властью, время сбора, премия, приём заявок, проект семьи. Без сети."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

import discord  # noqa: E402

from core import layout  # noqa: E402
from tests.test_fix_d1 import LEAD, OWNER, DeputyCase, discord_inter, said  # noqa: E402

AUTO = ("vacation", "guest", "newbie", "live")  # эти роли бот выдаёт сам


class NoPowerByBinding(DeputyCase):
    """Р-1: через привязку «В отпуске», «Гость», «Новичок», «В эфире» нельзя получить от бота роль с властью."""

    def bound(self, *keys):
        return {k: self.db.gget(5, f"role:{k}") for k in keys}

    async def test_site_refuses(self):
        for key in AUTO:
            for bad in (self.boss, self.adm):  # роль самого Главы и чужая роль с правами администратора
                loc = await self.post("/g/5/roles", **{"r:leader": "700", f"r:{key}": str(bad.id), "r:member": "703"})
                self.assertIn("err=", loc, (key, bad.name))
                self.assertIsNone(self.db.gget(5, f"role:{key}"), (key, bad.name))
                self.assertEqual(self.db.gget(5, "role:member"), "703")  # остальное сохранено
                await self.post("/g/5/roles", **{"r:leader": "700", f"r:{key}": "", f"rx:{key}": str(bad.id)})
                self.assertIsNone(self.db.gget(5, f"rolex:{key}"), (key, bad.name))
        for lv in ("vacation", "guest", "newbie"):
            loc = await self.post("/g/5/rolemap", **{"rids": "700,701,702,703", "lv:700": "leader", "lv:702": lv,
                                                     "lv:703": "senior", "ac:702": "mentor"})
            self.assertIn("больше прав", loc)
            self.assertEqual(self.bound(lv, "mentor", "senior"), {lv: None, "mentor": None, "senior": "703"})

    async def test_discord_refuses(self):
        from cogs import families as F
        it = discord_inter(LEAD, self.g)
        it.user = self.member
        for key in AUTO:
            for bad in (self.boss, self.adm):
                with patch.object(F.RoleMapSelect, "values", [bad]):
                    await F.RoleMapSelect(self.bot, self.g, key).callback(it)
                self.assertIsNone(self.db.gget(5, f"role:{key}"), (key, bad.name))
        self.assertIn("⛔", said(it))
        self.adm.name = "Гость"
        await F.RoleMapView(self.bot, self.g)._auto(it)
        await self.post("/g/5/suggest")
        self.assertIsNone(self.db.gget(5, "role:guest"))
        with patch.object(F.RoleMapSelect, "values", [self.fun]):
            await F.RoleMapSelect(self.bot, self.g, "vacation").callback(it)  # обычная роль — как раньше
        self.assertEqual(self.db.gget(5, "role:vacation"), "703")

    async def test_old_binding_kept(self):
        """Привязку, которую сделал владелец, форма заместителя не отклоняет и не снимает."""
        layout.bind_role(self.db, 5, "mentor", 702)
        loc = await self.post("/g/5/rolemap", **{"rids": "700,702,703", "lv:700": "leader", "ac:702": "mentor",
                                                 "lv:703": "senior"})
        self.assertNotIn("err=", loc)
        self.assertNotIn("err=", await self.post("/g/5/roles", **{"r:leader": "700", "r:mentor": "702"}))
        self.assertEqual(self.db.gget(5, "role:mentor"), "702")

    async def test_owner_and_admin_can(self):
        from cogs import families as F
        self.member.guild_permissions = discord.Permissions(administrator=True)
        self.assertNotIn("err=", await self.post("/g/5/roles", **{"r:leader": "700", "r:vacation": "702"}))
        self.assertEqual(self.db.gget(5, "role:vacation"), "702")
        self.csrf = self.login(OWNER)
        self.assertNotIn("err=", await self.post("/g/5/rolemap", **{"rids": "700,702", "lv:700": "leader",
                                                                    "lv:702": "guest"}))
        self.assertEqual(self.db.gget(5, "role:guest"), "702")
        it = discord_inter(OWNER, self.g)
        it.user = self.owner
        with patch.object(F.RoleMapSelect, "values", [self.adm]):
            await F.RoleMapSelect(self.bot, self.g, "live").callback(it)
        self.assertEqual(self.db.gget(5, "role:live"), "702")


class NoPowerFromBot(unittest.TestCase):
    """Р-1, второй рубеж: роль с властью бот сам не выдаёт, даже если она уже привязана."""

    def setUp(self):
        from tests.test_fix_d2 import GID, Family
        self.f = Family(vacation=2, live=6)
        self.gid, self.db = GID, self.f.bot.db
        self.f.bot.ch = MagicMock(return_value=None)

    def give(self, m):
        """Все места, где бот выдаёт роли сам."""
        from cogs.applications import Applications
        from cogs.server_setup import ServerSetup, SelfRoleButton
        from cogs.staff import Staff
        from cogs.streams import Streams
        f, cogs = self.f, []
        for cls in (Staff, ServerSetup, Streams, Applications):
            c = object.__new__(cls)
            c.bot = f.bot
            cogs.append(c)
        boss = f.member(1, "senior")
        app = {"id": 1, "nick": None, "static_id": None, "manual": 0}
        inter = MagicMock(user=m, client=f.bot, guild=f.g, response=AsyncMock())

        async def go():
            out = await cogs[0].start_vacation(f.g, m, 5, "отдых")
            await cogs[1].on_member_join(m)
            await cogs[2].set_live_role(m, True)
            await SelfRoleButton("n_gather").callback(inter)
            cogs[3].refresh_panel = MagicMock()
            return out, await cogs[3].accept(f.g, boss, app, m)
        return asyncio.run(go())

    def test_power_role(self):
        keys = (*AUTO, "n_gather")
        for bad in ("extra", "leader"):  # роль с правами администратора и роль Главы без прав Discord
            self.f.by_key["extra"].permissions = discord.Permissions(administrator=True)
            for k in keys:
                self.db.gset(self.gid, f"role:{k}", self.f.by_key[bad].id)
            m = self.f.member(2, "member")
            m.created_at = discord.utils.utcnow()
            vac, acc = self.give(m)
            self.assertEqual([r.name for r in m.roles], ["member"], bad)
            self.assertIn("власть", vac)
            self.assertIn("не принят", acc)
            asyncio.run(self.f.bot.expel(m, None, "тест"))
            self.assertEqual(m.roles, [], bad)

    def test_plain_roles(self):
        self.db.gset(self.gid, "role:n_gather", self.f.by_key["extra"].id)
        m = self.f.member(2, "member")
        m.created_at = discord.utils.utcnow()
        vac, acc = self.give(m)
        self.assertNotIn("⚠️", vac)
        self.assertIsNone(acc)
        self.assertEqual({r.name for r in m.roles}, {"vacation", "live", "extra", "newbie"})


if __name__ == "__main__":
    unittest.main()
