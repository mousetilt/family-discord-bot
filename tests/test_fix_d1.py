"""Исправления аудита: сайт, роли, сборка сервера, панели, настройки, ники."""
import asyncio
import os
import random
import re
import time
import types
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

import discord  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402


def discord_inter(uid, g):
    """Нажатие/команда в Discord от человека uid."""
    it = MagicMock()
    it.user.id, it.guild = uid, g
    it.response.send_message = AsyncMock()
    it.response.edit_message = AsyncMock()
    it.response.defer = AsyncMock()
    it.followup.send = AsyncMock()
    it.edit_original_response = AsyncMock()
    return it


def said(it):
    return " ".join(str(c.args[0] if c.args else c.kwargs.get("content", "")) for c in
                    it.response.send_message.call_args_list)


class SiteCase(unittest.IsolatedAsyncioTestCase):
    """Сайт на настоящем приложении aiohttp."""

    async def asyncSetUp(self):
        self.bot, self.g = make_bot()
        self.cog = w.Web(self.bot)
        self.db = self.bot.db
        self.c = TestClient(TestServer(self.cog.make_app()))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    def login(self, uid):
        self.sess = {"k": "s", "u": uid, "n": "Кто-то", "a": None, "e": int(time.time()) + 600}
        self.c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(self.sess)})
        return w.csrf_of(self.sess)


class SiteUrl(SiteCase):
    """К-1: адрес сайта — только владелец бота, ссылка входа привязана к адресу."""

    async def test_only_bot_owner_changes_url(self):
        it = discord_inter(LEAD, self.g)
        await w.Web.site_cmd.callback(self.cog, it, "https://evil.example")
        self.assertIsNone(self.db.get("web:url"))
        self.assertIn(w.DEFAULT_URL, said(it))  # состояние по-прежнему видно
        self.db.set("web:url", "https://mine.example")
        await w.Web.site_cmd.callback(self.cog, discord_inter(LEAD, self.g), "сброс")
        self.assertEqual(self.db.get("web:url"), "https://mine.example")

    async def test_owner_https_and_notice(self):
        self.db.set("dev:user", "77")
        users = {i: MagicMock(send=AsyncMock()) for i in (OWNER, 77)}
        self.bot.get_user.side_effect = users.get
        it = discord_inter(OWNER, self.g)
        await w.Web.site_cmd.callback(self.cog, it, "http://plain.example")
        self.assertIsNone(self.db.get("web:url"))
        await w.Web.site_cmd.callback(self.cog, it, "https://mine.example/")
        self.assertEqual(self.db.get("web:url"), "https://mine.example")
        for u in users.values():
            self.assertIn("mine.example", u.send.await_args.args[0])

    async def test_link_only_for_its_host(self):
        self.db.set("web:url", "https://new.example")
        m = types.SimpleNamespace(id=OWNER, display_name="В", display_avatar=None)

        async def go(base, host):
            path = w.magic_link(base, m).split("example", 1)[-1].replace(w.DEFAULT_URL, "")
            r = await self.c.get(path, headers={"Host": host}, allow_redirects=False)
            return r.status
        real = w.DEFAULT_URL.split("//")[1]
        self.assertEqual(await go("https://evil.example", real), 400)
        self.assertEqual(await go("https://evil.example", "new.example"), 400)
        self.assertEqual(await go(w.DEFAULT_URL, real), 302)
        self.assertEqual(await go("https://new.example", "new.example"), 302)
        self.assertEqual(await go("https://new.example", "10.0.0.5:26076"), 302)  # прокси скрыл адрес — не мешаем
        self.assertEqual(await go("https://new.example", real), 302)  # прокси подставил стандартный (Р-15)
        self.assertEqual(await go("https://evil.example", "10.0.0.5:26076"), 400)  # незнакомый Host не обходит проверку


def make_role(rid, name, position=2, **perms):
    r = MagicMock()
    r.id, r.name, r.position, r.managed, r.members = rid, name, position, False, []
    r.permissions = discord.Permissions(**perms)
    r.colour.value = 0
    r.mention = f"<@&{rid}>"
    r.is_default.return_value = False
    return r


def set_roles(g, *roles):
    g.guild.id = 5  # db.gget(guild, …)
    g.roles = list(roles)
    g.get_role.side_effect = lambda rid: {r.id: r for r in roles}.get(rid)
    g.me.top_role.position = 50


class DeputyCase(SiteCase):
    """Сервер, на сайт которого вошёл заместитель без прав администратора."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.boss, self.dep = make_role(700, "Дон", 40, administrator=True), make_role(701, "Консильери", 30)
        self.adm, self.fun = make_role(702, "Админка", 3, administrator=True), make_role(703, "Музыкант", 2)
        self.mod = make_role(704, "Модер", 4, ban_members=True)
        set_roles(self.g, self.boss, self.dep, self.adm, self.fun, self.mod)
        self.cog.announce = AsyncMock()
        m = self.member = MagicMock()
        m.id, m.display_name, m.bot, m.voice, m.roles = LEAD, "Зам", False, None, [self.dep]
        m.top_role.position = 30
        m.guild_permissions = discord.Permissions(manage_roles=True)
        m.add_roles, m.remove_roles = AsyncMock(), AsyncMock()
        self.owner = MagicMock(id=OWNER, display_name="Владелец", bot=False, voice=None, roles=[])
        self.owner.guild_permissions = discord.Permissions.all()
        self.g.get_member.side_effect = {LEAD: m, OWNER: self.owner}.get
        self.bot.role.side_effect = lambda guild, k: guild.get_role(int(self.db.gget(5, f"role:{k}") or 0))
        self.bot.key_roles.side_effect = lambda who, keys: [r for k in keys if (r := self.bot.role(self.g, k)) in who.roles]
        self.db.gset(5, "role:leader", 700)
        self.db.gset(5, "rolemap:leader", 1)
        self.csrf = self.login(LEAD)

    async def post(self, path, **data):
        r = await self.c.post(path, data={"csrf": self.csrf, **data}, allow_redirects=False)
        return urllib.parse.unquote(r.headers.get("Location", ""))


class Deputy(DeputyCase):
    """К-2: заместитель без прав администратора не становится администратором и не трогает «Главу»."""

    async def test_build_needs_admin(self):
        self.assertIn("err=", await self.post("/g/5/build"))
        self.assertFalse(getattr(self.cog, "builds", {}))
        self.member.guild_permissions = discord.Permissions(administrator=True)
        self.assertNotIn("err=", await self.post("/g/5/build"))
        self.assertEqual(self.cog.builds[5]["state"], "run")

    async def test_no_role_wider_than_own(self):
        page = await (await self.c.get(f"/g/5?tab=stats&u={LEAD}")).text()
        self.assertIn("Музыкант", page)
        await self.post(f"/g/5/manage/{LEAD}", do="roles", role="702")
        await self.post(f"/g/5/manage/{LEAD}", do="roles", role="704")
        self.member.add_roles.assert_not_awaited()
        await self.post(f"/g/5/manage/{LEAD}", do="roles", role="703")
        self.assertEqual(self.member.add_roles.await_args.args, (self.fun,))
        self.assertIn(self.adm, self.cog.editable_roles(self.g, self.owner))  # владельцу — любые ниже бота

    async def test_no_post_with_wider_role(self):
        self.db.gset(5, "role:mentor", 702)
        self.bot.can_post.return_value = (True, "")
        self.bot.log = AsyncMock()
        self.bot.set_post = AsyncMock()
        self.assertIn("⛔", await self.post(f"/g/5/manage/{LEAD}", do="posts", post="mentor"))
        self.bot.set_post.assert_not_awaited()
        self.member.add_roles.assert_not_awaited()

    def leader(self):
        return self.db.gget(5, "role:leader"), self.db.gget(5, "rolex:leader")

    async def test_leader_only_by_server_owner_forms(self):
        same = {"rids": "700,701,703", "lv:700": "leader", "lv:701": "deputy", "lv:703": "senior"}
        self.assertIn("saved=", await self.post("/g/5/rolemap", **same))
        self.assertEqual(self.db.gget(5, "role:senior"), "703")
        for bad in ({"lv:700": ""}, {"lv:701": "leader"}, {"rids": "701,703"}):
            self.assertIn("err=", await self.post("/g/5/rolemap", **{**same, **bad}))
        self.assertIn("saved=", await self.post("/g/5/roles", **{"r:leader": "700", "r:member": "703"}))
        self.assertEqual(self.db.gget(5, "role:member"), "703")
        for bad in ({"r:leader": ""}, {"r:leader": "701"}, {"r:leader": "700", "rx:leader": "701"}):
            self.assertIn("err=", await self.post("/g/5/roles", **bad))
        self.g.create_role = AsyncMock()
        self.assertIn("err=", await self.post("/g/5/rolenew", name="Ещё глава", lv="leader"))
        self.g.create_role.assert_not_awaited()
        self.assertEqual(self.leader(), ("700", None))
        self.csrf = self.login(OWNER)
        self.assertIn("saved=", await self.post("/g/5/rolemap", **{**same, "lv:701": "leader"}))
        self.assertEqual(self.leader(), ("700", "701"))

    async def test_leader_suggestion_and_discord_menu(self):
        from cogs import families as F
        self.db.gdel(5, "role:leader")
        self.db.gdel(5, "rolemap:leader")
        self.boss.name = "Глава"
        await self.post("/g/5/suggest")
        self.assertIsNone(self.leader()[0])
        it = discord_inter(LEAD, self.g)
        view = F.RoleMapView(self.bot, self.g)
        await view._auto(it)
        self.assertIsNone(self.leader()[0])
        sel = F.RoleMapSelect(self.bot, self.g, "leader")
        with patch.object(F.RoleMapSelect, "values", [self.boss]):
            await sel.callback(it)
            self.assertIsNone(self.leader()[0])
            self.assertIn("владелец сервера", said(it))
            await sel.callback(discord_inter(OWNER, self.g))
        self.assertEqual(self.leader()[0], "700")
        with patch.object(F.RoleMapSelect, "values", []):
            await sel.callback(it)
        self.assertEqual(self.leader()[0], "700")


class NickTemplate(unittest.IsolatedAsyncioTestCase):
    """К-3: шаблон ника не может подвесить бота."""

    def cog(self):
        from cogs.nickcheck import NickCheck
        self.bot, self.g = make_bot()
        self.g.guild.id = 5
        self.g.me.guild = self.g
        c = NickCheck.__new__(NickCheck)
        c.bot = self.bot
        return c

    def test_each_part_once_and_separated(self):
        from cogs.nickcheck import build_nick, compile_template
        for bad in ("Имя" * 7, "Имя Имя", "ID ID", "ИмяФамилия", "Имя Фамилия Имя", "ИмяID", "привет", "", None):
            self.assertIsNone(compile_template(bad), bad)
        self.assertIsNone(build_nick("ИмяИмяИмя", "Ivan Ivanov", 1))  # из плохого шаблона ник не собираем
        for t in ("Имя Фамилия [ID]", "Имя_Фамилия [ID]", "Имя Фамилия | ID", "Имя_Фамилия", "[ID] Имя", "Имя", "ID"):
            self.assertIsNotNone(compile_template(t), t)

    def test_hard_nick_is_fast(self):
        from cogs.nickcheck import compile_template
        t = time.perf_counter()
        for tpl, nick in (("Имя" * 9, "а" * 31 + "1"), ("Имя|" + "_" * 15 + "|", "а|" + "_" * 28 + "x"),
                          ("Имя|" + "| " * 15, "а" + "| " * 15 + "x"), ("Имя-Фамилия ID", "а-" * 15 + "1")):
            rx = compile_template(tpl)
            if rx:
                rx.match(nick)
        self.assertLess(time.perf_counter() - t, 0.3)

    async def test_bad_template_in_base(self):
        c = self.cog()
        self.bot.db.gset(5, "nick:template", "Имя" * 13)
        m = types.SimpleNamespace(id=9, bot=False, guild=self.g, display_name="а" * 31 + "1",
                                  guild_permissions=discord.Permissions.none())
        self.bot.family_members.return_value = [m]
        self.assertEqual(c.wrong(self.g), [])
        self.assertIsNone(c.suggest(m))

    async def test_import_skips_bad_template(self):
        from core import portable
        bot, _ = make_bot()
        self.assertEqual(portable.apply(bot.db, 5, {"nick:template": "ИмяИмя", "dues:amount": "5"}), 1)
        self.assertIsNone(bot.db.gget(5, "nick:template"))
        self.assertEqual(portable.apply(bot.db, 5, {"nick:template": "Имя ID"}), 1)


class BindRole(unittest.IsolatedAsyncioTestCase):
    """В-28: привязали роль — бот её видит, метка «не нужна» снята во всех местах."""

    async def asyncSetUp(self):
        from core.botcore import FamilyBot
        self.bot, self.g = make_bot()
        self.db = self.bot.db
        self.cog = w.Web(self.bot)
        self.cog.announce = AsyncMock()
        self.own = make_role(800, "Новичок")
        set_roles(self.g, self.own)
        self.see = lambda k: FamilyBot.role(self.bot, self.g, k)
        self.db.gset(5, "roleoff:newbie", 1)

    async def test_site_form(self):
        await self.cog.save_roles(self.g, {"r:newbie": "800"})
        self.assertIs(self.see("newbie"), self.own)
        self.db.gset(5, "roleoff:member", 1)
        await self.cog.save_roles(self.g, {"r:member": "", "rx:member": ["800"]})  # только «ещё роли»
        self.assertIsNone(self.db.gget(5, "roleoff:member"))
        await self.cog.save_roles(self.g, {"r:newbie": ""})
        self.assertEqual((self.db.gget(5, "role:newbie"), self.db.gget(5, "rolemap:newbie")), (None, None))

    async def test_same_role_saved_again(self):
        self.db.gset(5, "role:newbie", 800)  # старая база: роль записана, метка осталась
        await self.cog.save_roles(self.g, {"r:newbie": "800"})
        self.assertIs(self.see("newbie"), self.own)

    async def test_discord_menu(self):
        from cogs import families as F
        sel = F.RoleMapSelect(self.bot, self.g, "newbie")
        with patch.object(F.RoleMapSelect, "values", [self.own]):
            await sel.callback(discord_inter(OWNER, self.g))
        self.assertIs(self.see("newbie"), self.own)

    async def test_unbind_lets_build_create(self):
        from cogs import families as F
        self.db.gset(5, "role:newbie", 800)
        self.db.gset(5, "rolemap:newbie", 1)
        sel = F.RoleMapSelect(self.bot, self.g, "newbie")
        with patch.object(F.RoleMapSelect, "values", []):
            await sel.callback(discord_inter(OWNER, self.g))
        self.assertIsNone(self.db.gget(5, "roleoff:newbie"))  # обещано: «/настройка создаст свою роль»
        self.assertIsNone(self.db.gget(5, "role:newbie"))

    async def test_suggestions(self):
        from cogs import families as F
        self.assertNotIn("newbie", self.cog.role_suggestions(self.g))  # семья отметила «не нужна» — не навязываем
        await F.RoleMapView(self.bot, self.g)._auto(discord_inter(OWNER, self.g))  # а сам нажал — привязываем
        self.assertIs(self.see("newbie"), self.own)

    async def test_build_and_deleted_role(self):
        from core import layout
        layout.bind_role(self.db, self.g, "newbie", 800, own=False)  # сборка нашла роль на сервере
        self.assertIs(self.see("newbie"), self.own)
        self.assertIsNone(self.db.gget(5, "rolemap:newbie"))

    async def test_service_role_can_be_returned(self):
        self.db.gset(5, "roleoff:n_gather", 1)  # «🔔 Сборы» удалили на сервере
        self.assertTrue('value="n_gather"' in self.cog.t_roles(self.g, {"k": "s", "u": OWNER, "e": 9e9}))
        form = {"rids": "800", "lv:800": "newbie", "mks": "n_gather,n_news", "mk": ["n_gather"]}
        await self.cog.save_rolemap(self.g, form)
        self.assertEqual((self.db.gget(5, "roleoff:n_gather"), self.db.gget(5, "roleoff:n_news")), (None, "1"))
        self.assertIsNone(self.db.gget(5, "roleoff:live"))  # чего в форме не было — не трогаем


class HealBound(unittest.TestCase):
    def test_old_rows(self):
        from core import layout
        bot, g = make_bot()
        set_roles(g, make_role(800, "Новичок"))
        for k, v in (("role:newbie", 800), ("rolemap:newbie", 1), ("roleoff:newbie", 1), ("roleoff:member", 1),
                     ("role:guest", 800), ("roleoff:guest", 1),  # привязала сборка (Р-10): rolemap нет, роль живая
                     ("role:live", 801), ("roleoff:live", 1)):  # роли на сервере уже нет
            bot.db.gset(5, k, v)
        self.assertEqual(layout.heal_bound(bot.db, g), ["newbie", "guest"])
        self.assertEqual([bot.db.gget(5, f"roleoff:{k}") for k in ("newbie", "member", "guest", "live")],
                         [None, "1", None, "1"])


class BuildLock(SiteCase):
    """В-36: две сборки одного сервера одновременно не идут — ни из Discord, ни с сайта."""

    async def asyncSetUp(self):
        from cogs import server_setup as S
        await super().asyncSetUp()
        self.S, self.setup, self.runs, self.fail = S, S.ServerSetup(self.bot), 0, None
        self.bot.cogs = {}
        self.gate = asyncio.Event()

        async def slow(bot, guild, progress):
            self.runs += 1
            await self.gate.wait()
            if self.fail:
                raise self.fail
        for name, new in (("build_server", slow), ("apply_branding", AsyncMock())):
            p = patch.object(S, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.setup.post_panels = AsyncMock()
        self.bot.get_cog.side_effect = lambda n: self.setup if n == "ServerSetup" else None

    async def test_second_discord_build_refused(self):
        first = asyncio.create_task(self.setup.build(discord_inter(OWNER, self.g)))
        await asyncio.sleep(0)
        it = discord_inter(OWNER, self.g)
        await asyncio.wait_for(self.setup.build(it), 3)
        self.assertEqual(self.runs, 1)
        self.assertIn("уже идёт", said(it))
        self.gate.set()
        await first
        await self.setup.build(discord_inter(OWNER, self.g))  # закончилась — можно снова
        self.assertEqual(self.runs, 2)

    async def test_error_releases(self):
        self.gate.set()
        self.fail = RuntimeError("сеть")
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                await self.setup.run_build(self.g, AsyncMock())
        self.assertEqual(self.runs, 2)

    async def test_failure_is_told(self):
        """С-141: сборка упала не из-за прав — человек видит причину; сломанная панель не мешает остальным."""
        self.gate.set()
        self.fail = self.S.discord.HTTPException(MagicMock(status=400, reason="Bad Request"), "Maximum number of channels reached")
        it = discord_inter(OWNER, self.g)
        it.edit_original_response = AsyncMock()
        with self.assertLogs("family-bot.setup", "ERROR"):
            await self.setup.build(it)
        self.assertIn("Maximum number of channels", it.edit_original_response.await_args.kwargs["content"])
        self.fail, other = None, MagicMock(post_panels=AsyncMock())
        self.setup.post_panels.side_effect = RuntimeError("панель")
        self.bot.cogs = {"ServerSetup": self.setup, "Other": other}
        with self.assertLogs("family-bot.setup", "ERROR"):
            await self.setup.run_build(self.g, AsyncMock())
        self.setup.post_panels.assert_awaited_once()
        other.post_panels.assert_awaited_once()

    async def test_site_and_discord(self):
        csrf = self.login(OWNER)
        first = asyncio.create_task(self.setup.build(discord_inter(OWNER, self.g)))
        await asyncio.sleep(0)
        r = await self.c.post("/g/5/build", data={"csrf": csrf}, allow_redirects=False)
        self.assertIn("уже идёт", urllib.parse.unquote(r.headers["Location"]))
        self.assertFalse(getattr(self.cog, "builds", {}).get(5))
        self.gate.set()
        await first

    async def test_other_guild_not_blocked(self):
        first = asyncio.create_task(self.setup.run_build(self.g, AsyncMock()))
        await asyncio.sleep(0)
        second = asyncio.create_task(self.setup.run_build(MagicMock(id=6), AsyncMock()))
        await asyncio.sleep(0)
        self.assertEqual(self.runs, 2)
        self.gate.set()
        await asyncio.gather(first, second)


class RoleWithTwoKeys(unittest.IsolatedAsyncioTestCase):
    """В-47: роль с уровнем и доступом получает в каналах всё, что даёт хотя бы один её ключ."""
    FLAGS = ("view_channel", "send_messages", "connect", "speak", "stream", "attach_files")

    def rights(self, R, role):
        from cogs import server_setup as S
        from core import config
        guild, out = MagicMock(), {}
        for cat in config.STRUCTURE:
            for kind, key, _, ex in cat["channels"]:
                po = S.build_overwrites(guild, R, ex.get("view", cat["view"]), ex.get("send", cat["send"]), kind=kind,
                                        connect=ex.get("connect"), speak=ex.get("speak")).get(role)
                out[key] = None if po is None else tuple(getattr(po, f) for f in self.FLAGS)
        return out

    def test_union_of_keys(self):
        from core import config, layout
        role = object()
        for lv in ("council", "senior", "member", "newbie", "friend"):
            for acc in layout.ACCESS_NAME:
                one, two = self.rights({lv: [role]}, role), self.rights({acc: [role]}, role)
                for keys in ((lv, acc), (acc, lv)):
                    both = self.rights({k: [role] for k in keys}, role)
                    for ch, got in both.items():
                        have = [x for x in (one[ch], two[ch]) if x]
                        want = tuple(True if any(x[i] for x in have) else have[0][i] for i in range(len(self.FLAGS))) \
                            if have else None
                        self.assertEqual(got, want, (keys, ch))
        self.assertTrue(config.STRUCTURE)

    async def test_friend_with_post_not_hidden(self):
        from cogs import server_setup as S
        bot, g = make_bot()
        friend, helper = make_role(900, "Друг"), make_role(901, "Друг-дипломат")
        set_roles(g, friend, helper)
        bot.role.side_effect = lambda guild, k: guild.get_role(int(bot.db.gget(5, f"role:{k}") or 0))
        ch = MagicMock(spec=discord.VoiceChannel, set_permissions=AsyncMock())
        ch.overwrites_for.return_value = discord.PermissionOverwrite()
        bot.ch.side_effect = lambda guild, k: ch if k == "training" else None
        bot.db.gset(5, "role:friend", 900)
        self.assertEqual(await S.hide_voices_from_friends(bot, g), 1)
        bot.db.gset(5, "role:friend", 901)
        bot.db.gset(5, "role:diplomat", 901)
        self.assertEqual(await S.hide_voices_from_friends(bot, g), 0)


class PanelChannel(unittest.IsolatedAsyncioTestCase):
    """В-20: в канале семьи, привязанном как «панель», чужие сообщения не трогаем."""

    async def asyncSetUp(self):
        from cogs import hub as H
        self.bot, self.g = make_bot()
        self.g.guild.id = 5
        self.hub = H.Hub(self.bot)
        self.msgs = [MagicMock(id=i, delete=AsyncMock()) for i in (1, 2, 3)]
        self.ch = MagicMock(id=50)

        def history(limit=None):
            async def gen():
                for m in self.msgs:
                    yield m
            return gen()
        self.ch.history.side_effect = history
        self.bot.ch.side_effect = lambda g, k: self.ch if k == "panel" else None
        self.bot.db.gset(5, "panel:hub_member", 2)
        self.new = MagicMock(id=9, guild=self.g, channel=self.ch, delete=AsyncMock())
        p = patch.object(H.asyncio, "sleep", AsyncMock())
        p.start()
        self.addCleanup(p.stop)

    async def run_both(self):
        await self.hub.sweep(self.g)
        await self.hub.on_message(self.new)
        return [m.id for m in self.msgs + [self.new] if m.delete.await_count]

    async def test_own_channel_untouched(self):
        self.bot.db.gset(5, "chmap:panel", 1)
        self.assertEqual(await self.run_both(), [])

    async def test_bot_channel_cleaned(self):
        self.assertEqual(await self.run_both(), [1, 3, 9])


class PanelButtons(unittest.IsolatedAsyncioTestCase):
    """В-54: ни одна кнопка панели участника не отказывает рядовому из-за прав Discord."""

    async def test_member_buttons(self):
        import logging

        from cogs import hub as H
        from core import config
        from core.botcore import FamilyBot
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        bot = FamilyBot(presences=False)
        self.addAsyncCleanup(bot.close)
        for ext in config.EXTENSIONS:
            await bot.load_extension(ext)
        member = MagicMock(guild_permissions=discord.Permissions(send_messages=True, view_channel=True))
        denied = []
        for _, title, _, acts in H.MEMBER_SECTIONS.values():
            for a in acts:
                cmd = H.find_command(bot, H.ACTIONS[a][2])
                self.assertIsNotNone(cmd, a)
                it = MagicMock(user=member)
                it.response.is_done.return_value = False
                it.response.send_message = AsyncMock()
                with patch.object(bot, "is_family", return_value=True), \
                        patch.object(type(cmd), "_check_can_run", AsyncMock(return_value=True)):
                    if not await H.can_run(bot, it, cmd):
                        denied.append(f"{title}: {cmd.qualified_name}")
        self.assertEqual(denied, [])
        admin_only = H.find_command(bot, "бот статус")  # служебная группа — по-прежнему только админам
        with patch.object(bot, "is_family", return_value=True), \
                patch.object(admin_only, "checks", []):
            it = MagicMock(user=member)
            it.response.send_message = AsyncMock()
            it.response.is_done.return_value = False
            self.assertFalse(await H.can_run(bot, it, admin_only))


class SettingsFit(unittest.TestCase):
    """В-45: /настройки влезает в сообщение Discord (2000 знаков) при любых настройках."""

    def test_lengths(self):
        from cogs import control as C
        from core import family as F
        bot, g = make_bot()
        for state in (None, True, False):
            if state is not None:
                for m, (_, acts) in F.MODULES.items():
                    F.set_module(bot.db, 5, m, state)
                    for a in acts:
                        F.set_action(bot.db, 5, m, a, state)
            text = C.render(bot, g)
            self.assertLessEqual(len(text), 1900, state)
            for m, (title, acts) in F.MODULES.items():
                self.assertIn(title, text)
                card = C.render(bot, g, m)
                self.assertLessEqual(len(card), 1900, m)
                self.assertEqual(sum(ln[:1] in "🟢⚫" for ln in card.splitlines() if ln), len(acts), m)
        self.assertLessEqual(len(C.numbers_text(bot, g)), 1950)

    def test_many_modules_and_long_names(self):
        from cogs import control as C
        bot, g = make_bot()
        big = {f"m{i}": ("Очень длинное название модуля " * 4, {f"a{j}": "Длинное действие " + "и ещё " * 40 for j in range(25)})
               for i in range(25)}
        with patch.object(C, "MODULES", big):
            self.assertLessEqual(len(C.render(bot, g)), 1900)
            card = C.render(bot, g, "m1")
        self.assertLessEqual(len(card), 1900)
        self.assertEqual(card.count("Длинное действие"), 25)  # короче, но все на месте


class ProjectNames(unittest.TestCase):
    """В-17: чужой проект со словом «Россия» — это не «Россия Онлайн»."""

    def test_detect(self):
        from core import projects
        for key, names in {
            "ro": ("Россия Онлайн", "россия  онлайн", "Россия-Онлайн", "РоссияОнлайн", "Russia Online", "russia-online",
                   "RUS online", "РО", "ро", "RO", "Р.О.", "«Россия Онлайн»", "Россия Онлайн, Арбатский",
                   "игра Россия Онлайн", "Проект «Россия Онлайн»", "Россия Online", "GTA Россия Онлайн", "РП Россия Онлайн",
                   "RP Россия Онлайн", "CRMP «Россия Онлайн»", "Сервер Россия Онлайн", "Семья на Россия Онлайн",
                   "РО Арбатский", "сервер RO", "RP RO", "игра «РО»"),
            "majestic": ("Majestic RP", "majestic", "Маджестик", "мажестик рп", "Меджестик", "Мадж", "GTA 5 Majestic"),
            "other": ("Black Russia", "Amazing Russia", "Amazing Russia Online", "Radmir Россия", "CRMP Россия", "Россия RP",
                      "Россия", "GTA5RP", "Мажор РП", "Major RP", "Россия 90-х", "Проспект РО-ДИНА", "Матрёшка РП", "Black Russia Online", "Блэк Россия онлайн", "Родина", "Про РП", "Roblox"),
        }.items():
            for n in names:
                self.assertEqual(projects.detect(n), key, n)

    def test_name_kept(self):
        from core import projects
        bot, _ = make_bot()
        bot.db.gset(5, "family:project", "Black Russia")
        self.assertEqual(projects.info(bot.db, 5)["name"], "Black Russia")
        self.assertFalse(projects.forum_ok(bot.db, 5))


def old_together(db, gid, uid, frm, to, extra=()):
    """Прежняя формула «с кем сидел» — перебор всех пар: по ней сверяем быструю."""
    from core import stats
    acc = {}
    rows = stats.sessions(db, gid, frm, to, extra=extra)
    for a in (s for s in rows if s["user_id"] == uid and s["channel_id"] is not None):
        lo, hi = max(a["start"], frm), min(a["end"], to)
        for b in rows:
            if b["user_id"] != uid and b["channel_id"] == a["channel_id"]:
                sec = max(0, min(b["end"], hi) - max(b["start"], lo))
                if sec:
                    acc[b["user_id"]] = acc.get(b["user_id"], 0) + sec
    return acc


def old_totals(db, gid, frm, to, extra=()):
    """Прежний подсчёт войса — по одной сессии."""
    from core import stats
    out = {}
    for s in stats.sessions(db, gid, frm, to, extra=extra):
        sec = max(0, min(s["end"], to) - max(s["start"], frm))
        if sec:
            d = out.setdefault(s["user_id"], {"voice": 0, "msgs": 0, "days": set(), "last": 0})
            d["voice"] += sec
            d["days"].add(stats.day_of(max(s["start"], frm)))
            d["last"] = max(d["last"], min(s["end"], to))
    return {u: {**d, "days": len(d["days"])} for u, d in out.items()}


class Together(unittest.TestCase):
    """В-51: «с кем сидел» считается быстро и так же, как раньше."""

    def setUp(self):
        from core import stats
        from core.db import DB
        self.stats, self.db = stats, DB(":memory:")
        stats.ensure(self.db)

    def fill(self, rnd, people, n, span, channels):
        rows = []
        for _ in range(n):
            s = rnd.randrange(1_000_000, 1_000_000 + span)
            rows.append((rnd.choice((5, 5, 5, 6)), rnd.randrange(1, people + 1), rnd.choice(channels), s, s + rnd.randrange(5, 6000)))
        self.db.c.executemany("INSERT INTO voice_sess(guild_id,user_id,channel_id,start,end) VALUES(?,?,?,?,?)", rows)

    def test_same_as_before(self):
        for seed in range(40):
            rnd = random.Random(seed)
            self.db.q("DELETE FROM voice_sess")
            self.fill(rnd, 6, 120, 40_000, (1, 2, 3, None))
            frm = rnd.choice((0, 1_005_000, 1_010_000))
            to = rnd.choice((1_020_000, 1_030_000, 2_000_000))
            live = [{"user_id": u, "channel_id": rnd.choice((1, 2, None)), "start": 1_015_000, "end": 1_045_000}
                    for u in (1, 2, 3)]
            for uid in range(1, 7):
                got = self.stats.together(self.db, 5, uid, frm, to, extra=live)
                self.assertEqual(dict(got), old_together(self.db, 5, uid, frm, to, live), (seed, uid))
                self.assertEqual([s for _, s in got], sorted((s for _, s in got), reverse=True))
                one = self.stats.totals(self.db, 5, frm, to, extra=live, uid=uid)
                self.assertEqual(one.get(uid), self.stats.totals(self.db, 5, frm, to, extra=live).get(uid))
                self.assertLessEqual(set(one), {uid})
            self.assertEqual(self.stats.totals(self.db, 5, frm, to, extra=live), old_totals(self.db, 5, frm, to, live))

    def test_day_of(self):
        import datetime as dt
        rnd = random.Random(1)
        for _ in range(500):
            ts = rnd.uniform(0, 2_500_000_000)
            self.assertEqual(self.stats.day_of(ts),
                             dt.datetime.fromtimestamp(ts, self.stats.MSK).strftime("%Y-%m-%d"))

    def test_big_history_is_fast(self):
        self.fill(random.Random(2), 60, 50_000, 300 * 86400, (1, 2, 3, 4))
        t = time.process_time()
        self.stats.together(self.db, 5, 7, 0, 2_000_000_000)
        self.assertLess(time.process_time() - t, 1.5)  # было — десятки секунд


class DoubleSend(SiteCase):
    """В-44: второй клик по «Отправить» не публикует второе объявление."""

    async def asyncSetUp(self):
        from core import newsart
        await super().asyncSetUp()
        self.ch = MagicMock(send=AsyncMock())
        self.ch.name = "новости"
        self.g.get_channel.side_effect = lambda cid: self.ch if cid == 60 else None
        self.gate, self.csrf = asyncio.Event(), self.login(OWNER)

        async def cover(*a, **k):
            await self.gate.wait()
        p = patch.object(newsart, "cover", cover)
        p.start()
        self.addCleanup(p.stop)
        page = self.cog.t_post(self.g, self.sess)
        found = re.search(r'name="once" value="(\w+)"', page)
        self.once = found.group(1) if found else ""

    def post(self, **data):
        form = {"csrf": self.csrf, "once": self.once, "title": "Сбор", "text": "в 20:00", "channel": "60",
                "cover": "ai", **data}
        return asyncio.create_task(self.c.post("/g/5/send", data=form, allow_redirects=False))

    async def test_two_clicks_one_message(self):
        a, b = self.post(), self.post()
        await asyncio.sleep(0.2)
        self.gate.set()
        places = [(await x).headers["Location"] for x in (a, b)]
        self.assertEqual(self.ch.send.await_count, 1)
        self.assertEqual(places[0], places[1])  # второму — тот же ответ «отправлено»
        self.assertIn("saved=", places[0])
        await self.post()  # «назад» и ещё раз то же самое
        self.assertEqual(self.ch.send.await_count, 1)
        await self.post(text="в 21:00")  # поправил текст — это уже новое сообщение
        self.assertEqual(self.ch.send.await_count, 2)

    async def test_failed_can_be_repeated(self):
        self.gate.set()
        bad = discord.HTTPException(MagicMock(status=403, reason="нет"), "нет")
        self.ch.send.side_effect = [bad, None]
        self.assertIn("err=", (await self.post()).headers["Location"])
        self.assertIn("saved=", (await self.post()).headers["Location"])

    async def test_button_locks(self):
        self.assertIn("Отправляю", self.cog.t_post(self.g, self.sess))


class NickFromDM(unittest.IsolatedAsyncioTestCase):
    """В-55: в личке ником считается только ник, а не любая короткая фраза."""

    def setUp(self):
        from cogs.nickcheck import NickCheck
        self.bot, self.g = make_bot()
        self.g.guild.id = 5
        self.db = self.bot.db
        self.bot.feature.return_value = True
        self.bot.log = AsyncMock()
        self.bot.get_guild.side_effect = lambda gid: self.g
        self.relay = None
        self.bot.get_cog.side_effect = lambda n: types.SimpleNamespace(relay_for=lambda m: self.relay) \
            if n == "Assistant" else None
        self.cog = NickCheck.__new__(NickCheck)
        self.cog.bot, self.cog.taken = self.bot, []
        self.m = MagicMock(id=9, bot=False, guild=self.g, display_name="вася", edit=AsyncMock())
        self.g.get_member.side_effect = lambda uid: self.m if uid == 9 else None
        self.db.gset(5, "nick:template", "Имя_Фамилия")
        self.db.gset(5, "nick:asked:9", int(time.time()) - 60)

    async def say(self, text, reply_to=None):
        msg = MagicMock(content=text, guild=None, reference=None, reply=AsyncMock())
        msg.author.id, msg.author.bot = 9, False
        if reply_to:
            button = types.SimpleNamespace(custom_id=reply_to)
            msg.reference = MagicMock(resolved=MagicMock(components=[types.SimpleNamespace(children=[button])]))
        claimed = self.cog.waiting(9, msg)
        await self.cog.on_message(msg)
        self.assertEqual(claimed, msg.reply.await_count == 1, text)  # помощник молчит, только когда ответили мы
        return msg

    def nick(self):
        return self.m.edit.await_args.kwargs["nick"] if self.m.edit.await_count else None

    async def test_phrases_pass_to_assistant(self):
        for tpl in ("Имя_Фамилия", "Имя Фамилия [ID]", "Имя", "Имя ID"):
            self.db.gset(5, "nick:template", tpl)
            for t in ("Спасибо большое", "Добрый вечер", "Да конечно", "Швейцар, где Петя?", "Буду 20", "Привет"):
                self.assertFalse((await self.say(t)).reply.await_count, (tpl, t))
        self.assertIsNone(self.nick())

    async def test_real_nick(self):
        await self.say("Иван_Иванов")
        self.assertEqual(self.nick(), "Иван_Иванов")
        self.assertIsNone(self.db.gget(5, "nick:asked:9"))

    async def test_two_plain_words_need_button(self):
        msg = await self.say("Иван Иванов")
        self.assertIsNone(self.nick())
        view = msg.reply.await_args.kwargs["view"]
        await view.children[0].callback(discord_inter(9, None))
        self.assertEqual(self.nick(), "Иван Иванов")

    async def test_answer_to_boss_goes_to_boss(self):
        self.relay = {"msg_id": 1}
        self.assertFalse((await self.say("Иван Иванов")).reply.await_count)
        self.assertFalse((await self.say("Иван_Иванов", reply_to="relay")).reply.await_count)

    async def test_reply_to_request(self):
        msg = await self.say("ой", reply_to="nick:fix:5")
        self.assertIn("не по форме", msg.reply.await_args.args[0])
        await self.say("иван иванов", reply_to="nick:fix:5")
        self.assertEqual(self.nick(), "иван иванов")

    async def test_old_or_done_request(self):
        self.db.gset(5, "nick:asked:9", int(time.time()) - 10 * 86400)
        self.assertFalse((await self.say("Иван_Иванов")).reply.await_count)
        self.db.gset(5, "nick:asked:9", int(time.time()))
        self.m.display_name = "Пётр_Петров"  # ник уже правильный
        self.assertFalse((await self.say("Иван_Иванов")).reply.await_count)
        self.cog.forget_done(self.g)
        self.assertIsNone(self.db.gget(5, "nick:asked:9"))


if __name__ == "__main__":
    unittest.main()
