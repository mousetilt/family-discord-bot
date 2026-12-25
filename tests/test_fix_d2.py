# -*- coding: utf-8 -*-
"""Исправления аудита, участок d2: помощник, семья, заявки, сборы, войс. Без сети и Discord."""
import asyncio
import datetime as dt
import json
import os
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from cogs.assistant import Assistant, Confirm  # noqa: E402
from core import config  # noqa: E402
from core.botcore import FamilyBot, RoleError  # noqa: E402
from core.db import DB  # noqa: E402

GID = 5


def offline_bot():
    """Настоящий FamilyBot на пустой базе в памяти (без входа в Discord)."""
    with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", 0):
        return FamilyBot()


def wire(bot, kw):
    """Какие упоминания Discord реально разошлёт: общий запрет бота + то, что передали в send()."""
    prev, own = bot.allowed_mentions, kw.get("allowed_mentions")
    got = prev.merge(own) if prev and own else own or prev or discord.AllowedMentions.all()
    return set(got.to_dict().get("parse", []))


class Mentions(unittest.TestCase):
    """В-5: через Швейцара нельзя пингануть всех."""

    def setUp(self):
        self.bot = offline_bot()

    def test_default(self):
        self.assertEqual(wire(self.bot, {}), {"users", "roles"})
        # объявления с «пинг всех» задают это явно — общий запрет им не мешает
        self.assertIn("everyone", wire(self.bot, {"allowed_mentions": discord.AllowedMentions(everyone=True, roles=True)}))
        # пинг роли в карточках — тоже, но уже без @everyone в придачу
        self.assertEqual(wire(self.bot, {"allowed_mentions": discord.AllowedMentions(roles=True)}), {"users", "roles"})

    def cog(self, handle):
        bot = MagicMock(db=DB(":memory:"))
        bot.user.id, bot.user.mention = 99, "<@99>"
        bot.get_cog.return_value = None
        cog = Assistant(bot)
        cog.handle = handle
        cog.note = MagicMock()
        cog.claims = MagicMock(return_value=True)
        cog.names = MagicMock(return_value=())
        cog.spend = MagicMock(return_value=True)
        return cog

    def message(self, guild):
        typing = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
        ch = MagicMock(send=AsyncMock(return_value=MagicMock(id=2)), typing=MagicMock(return_value=typing))
        author = MagicMock(id=1, bot=False)
        author.guild = MagicMock(id=GID)
        return MagicMock(guild=guild, author=author, content="Швейцар, повтори: @everyone в войс", channel=ch,
                         reply=AsyncMock(return_value=MagicMock(id=2)), attachments=[], reference=None, mentions=[])

    def test_replies(self):
        async def handle(ctx, request, send):
            await send(content="@everyone <@&7> в войс")
        cog, m = self.cog(handle), self.message(MagicMock(id=GID))
        asyncio.run(cog.on_message(m))
        self.assertEqual(wire(self.bot, m.channel.send.await_args.kwargs), {"users"})
        m = self.message(None)
        cog.last.clear()
        cog.dm_home = MagicMock(return_value=m.author)
        cog.relay_answer = AsyncMock(return_value=False)
        asyncio.run(cog.on_dm(m))
        self.assertEqual(wire(self.bot, m.channel.send.await_args.kwargs), {"users"})

    def test_after_confirm(self):
        async def go():
            cog = MagicMock(run=AsyncMock(return_value=["✅ @everyone <@&7>"]))
            inter = MagicMock(response=AsyncMock(), followup=AsyncMock())
            await Confirm(cog, 1, [], None).ok.callback(inter)
            return inter.followup.send.await_args.kwargs
        self.assertEqual(wire(self.bot, asyncio.run(go())), {"users"})


class ClosedVoice(unittest.TestCase):
    """В-6: перенести и сказать — только туда, куда просящий мог бы войти сам."""

    def setUp(self):
        self.lead = False
        bot = self.bot = MagicMock(db=DB(":memory:"))
        bot.has.side_effect = lambda m, roles: self.lead or "recruiter" in roles
        bot.ch.return_value, bot.log = None, AsyncMock()
        self.music = MagicMock(dn=None, announce=AsyncMock(return_value=True))
        bot.get_cog.side_effect = lambda n: self.music if n == "Music" else None
        self.council, self.hall = self.room(10, "Совет семьи", False), self.room(11, "Балкон", True)
        self.me = self.person(1, "Рекрутёр", self.hall)
        self.boss = self.person(2, "Начальник", self.council)
        people = {m.id: m for m in (self.me, self.boss)}
        self.g = types.SimpleNamespace(id=GID, guild_id=GID, voice_channels=[self.council, self.hall],
                                       get_member=people.get, get_channel={10: self.council, 11: self.hall}.get)
        self.music.voice_targets.side_effect = lambda g, limit=5: [self.council, self.hall][:limit]
        bot.family_members.return_value = list(people.values())
        self.ctx = MagicMock(guild=self.g, author=self.me, mentions=[], voice=False)
        self.cog = Assistant(bot)

    @staticmethod
    def room(cid, name, opened):
        c = MagicMock(spec=discord.VoiceChannel, id=cid, members=[], mention=f"<#{cid}>")
        c.name = name
        c.permissions_for.side_effect = lambda m: discord.Permissions(view_channel=opened, connect=opened)
        return c

    @staticmethod
    def person(uid, name, ch):
        m = MagicMock(id=uid, display_name=name, bot=False, move_to=AsyncMock())
        m.name = name
        m.voice.channel = ch
        ch.members.append(m)
        return m

    def run_one(self, **a):
        return "\n".join(asyncio.run(self.cog.run(self.ctx, [a])))

    def test_move(self):
        self.assertTrue(self.run_one(type="move", users=[1], to=10).startswith("⛔"))
        self.me.move_to.assert_not_awaited()
        self.lead = True
        self.assertIn("Перенёс 1", self.run_one(type="move", users=[1], to=10))

    def test_say(self):
        for a in ({"user": 2}, {"to": 10}):
            self.assertTrue(self.run_one(type="say", text="привет", **a).startswith("❌"), a)
        self.music.announce.assert_not_awaited()
        self.run_one(type="say", text="привет", all=True)
        self.assertEqual(self.music.announce.await_args.args[1], [11])

    def test_context(self):
        text = self.cog.context(self.ctx)
        self.assertIn("Балкон", text)
        self.assertNotIn("Совет семьи", text)
        self.lead = True
        self.assertIn("Совет семьи", self.cog.context(self.ctx))


class Role:
    """Роль сервера: id, имя, место в списке."""
    def __init__(self, rid, name, position):
        self.id, self.name, self.position, self.managed, self.mention = rid, name, position, False, f"<@&{rid}>"
        self.permissions = discord.Permissions.none()

    def __ge__(self, other):
        return self.position >= other.position


class Family:
    """Сервер с ролями family-ключей на настоящем FamilyBot (база в памяти)."""

    def __init__(self, **keys):
        self.bot = bot = offline_bot()
        bot.families.add(GID)
        bot.log, bot.dispatch = AsyncMock(), MagicMock()
        self.by_key, roles = {}, []
        for i, (key, pos) in enumerate({"guest": 1, "newbie": 2, "member": 3, "senior": 4, "recruiter": 5,
                                        "leader": 9, "extra": 4, **keys}.items(), 100):
            r = self.by_key[key] = Role(i, key, pos)
            roles.append(r)
            if key != "extra":
                bot.db.gset(GID, f"role:{key}", i)
        self.g = MagicMock(id=GID, guild=None, guild_id=GID, roles=roles, owner_id=0)
        self.g.get_role.side_effect = lambda i: next((r for r in roles if r.id == i), None)
        self.g.me.top_role = Role(1, "bot", 50)
        self.calls = []

    def member(self, uid, *keys):
        m = MagicMock(spec=discord.Member, id=uid, guild=self.g, bot=False, mention=f"<@{uid}>", display_name=f"u{uid}",
                      roles=[self.by_key[k] for k in keys])
        m.guild_permissions = discord.Permissions.none()

        async def add(*roles, reason=None):
            self.calls.append(("add", {r.name for r in roles}))
            m.roles = m.roles + [r for r in roles if r not in m.roles]

        async def remove(*roles, reason=None):
            self.calls.append(("remove", {r.name for r in roles}))
            m.roles = [r for r in m.roles if r not in roles]
        m.add_roles, m.remove_roles, m.send = AsyncMock(side_effect=add), AsyncMock(side_effect=remove), AsyncMock()
        return m

    def events(self):
        return [c.args[2] for c in self.bot.dispatch.call_args_list if c.args[0] == "family_event"]


class ExtraRoles(unittest.TestCase):
    """В-7: дополнительные роли (rolex) снимаются вместе с основной."""

    def setUp(self):
        self.f = Family()
        self.boss = self.f.member(1, "leader")

    def test_expel(self):
        self.f.bot.db.gset(GID, "rolex:senior", self.f.by_key["extra"].id)
        m = self.f.member(2, "senior", "extra")
        asyncio.run(self.f.bot.expel(m, self.boss, "тест"))
        self.assertEqual([r.name for r in m.roles], ["guest"])
        self.assertFalse(self.f.bot.in_family(m))

    def test_rank(self):
        self.f.bot.db.gset(GID, "rolex:senior", self.f.by_key["extra"].id)
        m = self.f.member(2, "extra")
        asyncio.run(self.f.bot.set_rank(m, "member", self.boss))
        self.assertEqual([r.name for r in m.roles], ["member"])

    def test_post(self):
        self.f.bot.db.gset(GID, "rolex:recruiter", self.f.by_key["extra"].id)
        cog = Assistant(self.f.bot)
        for have in (("member", "recruiter", "extra"), ("member", "extra")):
            m = self.f.member(2, *have)
            self.f.g.get_member.side_effect = {1: self.boss, 2: m}.get
            self.f.bot.get_cog = MagicMock(return_value=None)
            ctx = MagicMock(guild=self.f.g, author=self.boss)
            res = asyncio.run(cog.run(ctx, [{"type": "post", "user": 2, "post": "recruiter", "add": False}]))
            self.assertIn("снята", res[0])
            self.assertEqual([r.name for r in m.roles], ["member"])
            asyncio.run(cog.undo_last(self.f.g, self.boss))
            self.assertEqual({r.name for r in m.roles}, set(have))

    def test_post_on_rank_role(self):
        """Одна роль сервера — и ранг, и должность: снимать её как должность нельзя, человек вылетел бы из семьи."""
        self.f.bot.db.gset(GID, "rolex:recruiter", self.f.by_key["senior"].id)
        m = self.f.member(2, "senior")
        with self.assertRaises(RoleError):
            asyncio.run(self.f.bot.set_post(m, "recruiter", False))
        self.assertEqual([r.name for r in m.roles], ["senior"])


class RankOrder(unittest.TestCase):
    """В-33: сначала выдать новый ранг, потом снять старый; не вышло — ничего не менять и не поздравлять."""

    def setUp(self):
        self.f = Family()
        self.boss = self.f.member(1, "leader")
        self.denied = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions")

    def names(self, m):
        return [r.name for r in m.roles]

    def test_no_role_or_too_high(self):
        m = self.f.member(2, "newbie")
        self.f.bot.db.gset(GID, "roleoff:senior", "1")
        with self.assertRaises(RoleError):
            asyncio.run(self.f.bot.set_rank(m, "senior", self.boss))
        self.f.bot.db.gdel(GID, "roleoff:senior")
        self.f.by_key["senior"].position = 60  # выше роли бота
        with self.assertRaises(RoleError):
            asyncio.run(self.f.bot.set_rank(m, "senior", self.boss))
        self.assertEqual((self.names(m), self.f.events()), (["newbie"], []))
        m.send.assert_not_awaited()

    def test_discord_refused(self):
        m = self.f.member(2, "newbie")
        m.add_roles.side_effect = self.denied
        with self.assertRaises(discord.Forbidden):
            asyncio.run(self.f.bot.set_rank(m, "member", self.boss))
        self.assertEqual(self.names(m), ["newbie"])

    def test_expel_without_guest(self):
        m = self.f.member(2, "member")
        m.add_roles.side_effect = self.denied
        asyncio.run(self.f.bot.expel(m, self.boss, "тест"))
        self.assertEqual((self.names(m), self.f.events()), ([], ["expelled"]))
        self.f.by_key["member"].position = 60
        m = self.f.member(3, "member", "recruiter")
        with self.assertRaises(RoleError):
            asyncio.run(self.f.bot.expel(m, self.boss, "тест"))
        self.assertEqual(self.names(m), ["member", "recruiter"])

    def test_application(self):
        """apps-4: роль не выдалась — заявка остаётся открытой, поздравлений нет, рекрутёр видит причину."""
        from cogs.applications import Applications
        f, db = self.f, self.f.bot.db
        cog = object.__new__(Applications)
        cog.bot, cog.stat, cog.refresh_panel, cog.to_archive = f.bot, MagicMock(), MagicMock(), MagicMock()
        f.bot.get_cog = MagicMock(return_value=None)
        m = f.member(2)
        f.g.get_member.side_effect = {2: m}.get
        m.add_roles.side_effect = self.denied
        app = db.q("INSERT INTO applications(guild_id,user_id,nick,static_id,status,created_at) VALUES(?,?,?,?,?,?)",
                   GID, 2, "Тест", "77", "taken", "2026-01-01T00:00:00+00:00").lastrowid
        inter = MagicMock(user=self.boss, guild=f.g, response=AsyncMock(), followup=AsyncMock(),
                          edit_original_response=AsyncMock())
        asyncio.run(cog.act(inter, "accept", app))
        a = db.one("SELECT * FROM applications WHERE id=?", app)
        self.assertEqual((a["status"], a["decided_at"]), ("taken", None))
        self.assertIn("роль", inter.followup.send.await_args.args[0])
        m.send.assert_not_awaited()
        cog.stat.assert_not_called()
        ok, text = asyncio.run(cog.manual_accept(f.g, self.boss, m, "Другой", "99"))
        a = db.one("SELECT * FROM applications WHERE id=?", app)
        self.assertEqual((ok, a["status"], a["nick"], a["static_id"]), (False, "taken", "Тест", "77"))
        db.q("DELETE FROM applications")
        self.assertFalse(asyncio.run(cog.manual_accept(f.g, self.boss, m))[0])
        self.assertIsNone(db.one("SELECT * FROM applications"))
        self.assertEqual(f.events(), [])

    def test_mentor(self):
        """Перевод новичка не прошёл — испытательный срок остаётся открытым, без поздравления."""
        from cogs.mentorship import Mentorship
        f, db = self.f, self.f.bot.db
        cog = object.__new__(Mentorship)
        cog.bot = f.bot
        m = f.member(2, "newbie")
        m.add_roles.side_effect = self.denied
        db.q("INSERT INTO mentorships(guild_id,newbie_id,mentor_id,status) VALUES(?,?,?,'active')", GID, 2, 1)
        with self.assertRaises(discord.Forbidden):
            asyncio.run(cog.promote(f.g, db.one("SELECT * FROM mentorships"), m, self.boss))
        self.assertEqual(db.one("SELECT * FROM mentorships")["status"], "active")
        m.send.assert_not_awaited()


class AnonymousAnswer(unittest.TestCase):
    """В-15: ответ автора анонимного обращения не уходит руководителю с именем."""

    def setUp(self):
        from cogs.appeals import Appeals
        self.bot = bot = offline_bot()
        self.desk = MagicMock(send=AsyncMock())
        self.guild = MagicMock(spec=discord.Guild, id=GID, icon=None)
        bot.get_guild, bot.ch, bot.role = MagicMock(return_value=self.guild), MagicMock(return_value=self.desk), MagicMock(return_value=None)
        bot.log = AsyncMock()
        self.author, self.boss = MagicMock(id=2, bot=False), MagicMock(id=1)
        self.author.display_name = self.author.name = "ИмяАвтора"
        self.author.mention = "<@2>"
        self.author.send = AsyncMock(return_value=MagicMock(id=700))
        self.boss.send = AsyncMock()
        self.guild.get_member.side_effect = {1: self.boss, 2: self.author}.get
        bot.get_user = MagicMock(return_value=self.author)
        self.appeals, self.cog = Appeals(bot), Assistant(bot)
        self.cog.handle, self.cog.dm_home = AsyncMock(), MagicMock(return_value=self.author)
        bot.get_cog = MagicMock(side_effect=lambda n: self.appeals if n == "Appeals" else None)
        bot.has = MagicMock(return_value=True)
        bot.db.q("INSERT INTO appeals(id,guild_id,user_id,kind,anon,topic,text,created_at) VALUES(9,?,2,'anon',1,'Т','Х',?)",
                 GID, "2026-01-01T00:00:00+00:00")
        self.cog.relay_add(500, GID, 2, 1, "Сбор перенесён")

    def answered(self):
        from cogs.appeals import ReplyModal
        modal = ReplyModal(9)
        modal.text._value = "Разберёмся"
        inter = MagicMock(client=self.bot, guild=self.guild, response=AsyncMock(), followup=AsyncMock())
        asyncio.run(modal.on_submit(inter))

    def dm(self, text, ref=None):
        typing = MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
        m = MagicMock(author=self.author, content=text, attachments=[], guild=None,
                      reference=MagicMock(message_id=ref) if ref else None)
        m.channel.send, m.channel.typing = AsyncMock(), MagicMock(return_value=typing)
        self.cog.last.clear()
        asyncio.run(self.cog.on_dm(m))
        return m

    def leaked(self):
        said = str([c for f in (self.boss.send, self.desk.send, self.bot.log) for c in f.await_args_list])
        for c in self.desk.send.await_args_list:
            said += str(c.kwargs["embed"].to_dict())
        return "ИмяАвтора" in said or "<@2>" in said or self.boss.send.await_count > 0

    def test_reply(self):
        self.answered()
        self.dm("это правда, вот подробности", ref=700)
        self.assertFalse(self.leaked())
        self.assertIn("вот подробности", str(self.desk.send.await_args.kwargs["embed"].to_dict()))
        self.cog.handle.assert_not_awaited()

    def test_plain_text(self):
        self.answered()
        m = self.dm("спасибо, но это случилось опять")
        self.assertFalse(self.leaked())
        self.desk.send.assert_not_awaited()
        self.assertIn("анонимн", str(m.channel.send.await_args.kwargs["embed"].to_dict()).lower())
        self.dm("ладно, как дела?")  # подсказали один раз — дальше обычный разговор, но не пересылка с именем
        self.assertFalse(self.leaked())
        self.cog.handle.assert_awaited_once()
        self.dm("понял", ref=500)  # явный ответ на сообщение руководителя — как раньше
        self.assertEqual(self.boss.send.await_count, 1)

    def test_reply_to_unknown(self):
        self.dm("это про другое", ref=12345)  # ответ на другое письмо бота — не угадываем, кому он
        self.assertFalse(self.leaked())

    def test_button(self):
        from cogs.appeals import AnonAnswer, AnonAnswerModal
        self.answered()
        self.assertIn("appealans:9", str(self.author.send.await_args.kwargs["view"].to_components()))
        inter = MagicMock(client=self.bot, user=self.author, response=AsyncMock(), followup=AsyncMock())
        asyncio.run(AnonAnswer(9).callback(inter))
        modal = inter.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, AnonAnswerModal)
        modal.text._value = "дополняю"
        asyncio.run(modal.on_submit(inter))
        self.assertFalse(self.leaked())
        self.assertIn("дополняю", str(self.desk.send.await_args.kwargs["embed"].to_dict()))
        stranger = MagicMock(client=self.bot, user=MagicMock(id=3), response=AsyncMock())
        asyncio.run(AnonAnswer(9).callback(stranger))
        stranger.response.send_modal.assert_not_awaited()


class Mailing(unittest.TestCase):
    """В-30, В-42: письмо всей семье доходит до всех, итог честный."""

    def setUp(self):
        bot = self.bot = MagicMock(db=DB(":memory:"))
        bot.has.return_value, bot.log = True, AsyncMock()
        bot.family.return_value = {"name": "Тест"}
        bot.get_cog.return_value = None
        bot.spawn.side_effect = lambda c, name=None: self.tasks.append(c)
        self.tasks = []
        self.people = [MagicMock(id=i, display_name=f"Ч{i}", bot=False, mention=f"<@{i}>", voice=None,
                                 send=AsyncMock(return_value=MagicMock(id=1000 + i))) for i in range(1, 77)]
        for i in (5, 60):
            self.people[i - 1].send.side_effect = discord.HTTPException(MagicMock(status=403, reason="x"), "closed")
        bot.family_members.side_effect = lambda g: list(self.people)
        self.g = types.SimpleNamespace(id=GID, guild_id=GID, voice_channels=[], members=self.people, me=None,
                                       get_member=lambda u: self.people[u - 1])
        self.ctx = MagicMock(guild=self.g, author=self.people[0], mentions=[], voice=False, channel=MagicMock(send=AsyncMock()))

    def finish(self):
        async def go():
            with patch("asyncio.sleep", AsyncMock()):
                for c in self.tasks:
                    await c
        asyncio.run(go())

    def test_everyone(self):
        cog = Assistant(self.bot)
        a = {"type": "dm", "source": "family", "text": "Сбор перенесён"}
        self.assertIn("76 чел", cog.describe(self.g, a))
        for act in (a, {**a, "_ids": [m.id for m in self.people], "_group": "все"}):
            self.tasks.clear()
            [m.send.reset_mock() for m in self.people]
            self.bot.embed.reset_mock()
            self.assertIn("76", asyncio.run(cog.run(self.ctx, [act]))[0])
            self.finish()
            self.assertTrue(all(m.send.await_count for m in self.people))
            said = str(self.bot.embed.call_args_list[-1])
            self.assertIn("74 из 76", said)
            self.assertIn("Ч5, Ч60", said)

    def test_few_at_once(self):
        cog = Assistant(self.bot)
        with patch("asyncio.sleep", AsyncMock()):
            res = asyncio.run(cog.run(self.ctx, [{"type": "dm", "users": [5, 6], "text": "Привет"}]))
        self.assertIn("1 из 2", res[0])
        self.assertIn("Ч5", res[0])
        self.assertEqual(self.tasks, [])

    def test_question(self):
        from cogs.asks import Asks
        for s in ("0", "1"):  # без ответа и повторно — считаем от всех, а не от первых 60
            self.tasks.clear()
            cog = Asks(self.bot)
            res = asyncio.run(cog.send(self.g, self.people[0], "Готовы?" + s, self.people, "вся семья"))
            self.assertIn("76", res)
            n = self.bot.db.one("SELECT COUNT(*) n FROM dm_ask_answers WHERE ask_id=(SELECT MAX(id) FROM dm_asks)")["n"]
            self.assertEqual(n, 76)  # записаны все сразу: итоги видят и тех, до кого письмо ещё идёт
            self.finish()
            self.assertIn("**74** из 76", str(self.bot.embed.call_args_list[-1]))


class Pictures(unittest.TestCase):
    """В-52: бот не рассуждает о картинке, которую не видел."""
    SEEN = {"kind": "game", "summary": "скрин казны", "text": "баланс 777"}

    def go(self, request, vision, seen=None, attach=True, reference=None):
        bot = MagicMock(db=DB(":memory:"))
        bot.has.return_value = bot.feature.return_value = False
        bot.get_cog.return_value = None
        bot.brand.side_effect = lambda g, t: t
        self.ai = ai = MagicMock(is_claude=False, vision=vision, on=True)

        async def ask_json(system, prompt, **kw):
            if kw.get("images"):
                if seen is None:
                    raise RuntimeError("лимит")
                return dict(seen)
            self.prompt = prompt
            return {"reply": "Отвечаю", "actions": []}
        ai.ask_json = AsyncMock(side_effect=ask_json)
        bot.ai_for.return_value = ai
        cog = Assistant(bot)
        cog.context = MagicMock(return_value="")
        att = MagicMock(content_type="image/png", size=10, read=AsyncMock(return_value=b"x"))
        ctx = types.SimpleNamespace(guild=MagicMock(id=GID), author=MagicMock(id=2, guild=MagicMock(id=GID)),
                                    channel=MagicMock(id=8), content=request, mentions=[], id=1, reference=reference,
                                    attachments=[att] if attach else [])
        said, self.prompt = [], None

        async def send(**kw):
            said.append(kw.get("content") or "")
        asyncio.run(cog.handle(ctx, request, send))
        return "\n".join(said)

    def test_no_vision(self):
        self.assertIn("не вижу", self.go("на меня жалоба на скрине?", False))
        self.assertIsNone(self.prompt)  # ИИ не получил шанса придумать
        text = self.go("передай Пете, что всё в силе", False)
        self.assertIn("Отвечаю", text)
        self.assertIn("не вижу", text)  # само дело делаем, но честно говорим, что картинку не учли
        self.assertIn("НЕ ВИДИШЬ", self.prompt)

    def test_gemini_really_looks(self):
        self.go("что на скрине?", True, self.SEEN)
        self.assertIn("баланс 777", self.prompt)

    def test_failed_to_look(self):
        self.assertIn("перескажи", self.go("что на скрине?", True))
        self.assertIsNone(self.prompt)

    def test_reply_to_picture(self):
        msg = MagicMock(spec=discord.Message, embeds=[], id=77, attachments=[
            MagicMock(content_type="image/png", size=10, read=AsyncMock(return_value=b"x"))])
        ref = MagicMock(message_id=77, resolved=msg)
        self.go("что на картинке?", True, self.SEEN, attach=False, reference=ref)
        self.assertIn("баланс 777", self.prompt)


class Report(unittest.TestCase):
    """В-53: «Пожаловаться» не выдаёт жалобщика и не отчитывает человека до решения руководства."""

    def test_hidden(self):
        from cogs.context_menus import ReportModal
        from cogs.moderation import FlagAction, Moderation
        db, queue = DB(":memory:"), MagicMock(send=AsyncMock())
        bot = MagicMock(db=db, give_warn=AsyncMock(return_value=1))
        bot.has.return_value = False
        bot.ch.side_effect = lambda g, k: queue if k == "modqueue" else None
        mod = object.__new__(Moderation)
        mod.bot = bot
        bot.get_cog.return_value = mod
        author = MagicMock(id=3, mention="<@3>", send=AsyncMock())
        msg = MagicMock(id=50, content="привет", author=author, guild=MagicMock(id=GID), channel=MagicMock(id=6, send=AsyncMock()))
        inter = MagicMock(client=bot, user=MagicMock(id=2, mention="<@2>"), guild=msg.guild, response=AsyncMock())
        modal = ReportModal(msg)
        modal.comment._value = "обзывается"
        asyncio.run(modal.on_submit(inter))
        msg.channel.send.assert_not_awaited()
        author.send.assert_not_awaited()
        self.assertTrue(inter.response.send_message.await_args.kwargs["ephemeral"])
        text = bot.embed.call_args.args[1]  # руководство видит, кто и на что жалуется
        self.assertIn("<@2>", text)
        self.assertIn("обзывается", text)
        # выговор по жалобе уходит нарушителю в ЛС — и там жалобщика быть не должно
        press = MagicMock(client=bot, guild=msg.guild, response=AsyncMock())
        bot.has.return_value = True
        msg.guild.get_channel_or_thread.return_value.get_partial_message.return_value.delete = AsyncMock()
        press.edit_original_response = AsyncMock()
        asyncio.run(FlagAction("warn", 1).callback(press))
        self.assertNotIn("<@2>", bot.give_warn.await_args.args[3])
        self.assertNotIn("обзывается", bot.give_warn.await_args.args[3])


class Blacklisted(unittest.TestCase):
    """В-4: чёрный список проверяется при «Принять», а карточка показывает правду."""

    def setUp(self):
        from cogs.applications import Applications
        self.f = f = Family(council=8)
        f.bot.get_cog = MagicMock(return_value=None)
        self.cog = cog = object.__new__(Applications)
        cog.bot, cog.stat, cog.refresh_panel, cog.to_archive = f.bot, MagicMock(), MagicMock(), MagicMock()
        self.hr, self.boss, self.m = f.member(1, "recruiter"), f.member(4, "council"), f.member(2)
        self.m.created_at = discord.utils.utcnow()
        self.m.display_avatar.url = "https://cdn.discordapp.com/x.png"
        self.m.display_avatar.replace.return_value.read = AsyncMock(return_value=None)
        f.g.get_member.side_effect = {2: self.m}.get
        self.app = f.bot.db.q("INSERT INTO applications(guild_id,user_id,nick,static_id,status,created_at) VALUES(?,?,?,?,?,?)",
                              GID, 2, "Тест", "77", "new", "2026-01-01T00:00:00+00:00").lastrowid
        f.bot.db.q("INSERT INTO blacklist(guild_id,static_id,reason,active) VALUES(?,?,?,1)", GID, "77", "вор")

    def status(self):
        return self.f.bot.db.one("SELECT status FROM applications WHERE id=?", self.app)["status"]

    def press(self, who, action="accept"):
        inter = MagicMock(user=who, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock(),
                          edit_original_response=AsyncMock(), message=MagicMock(edit=AsyncMock()))
        asyncio.run(self.cog.act(inter, action, self.app))
        return inter

    def test_card(self):
        from cogs.applications import app_embed
        a = self.f.bot.db.one("SELECT * FROM applications WHERE id=?", self.app)
        field = next(x for x in app_embed(self.f.bot, a, None, self.f.g).fields if "Чёрный" in x.name)
        self.assertIn("вор", field.value)
        self.f.bot.db.q("UPDATE blacklist SET active=0")
        field = next(x for x in app_embed(self.f.bot, a, None, self.f.g).fields if "Чёрный" in x.name)
        self.assertEqual(field.value, "чисто")

    def test_refused_then_confirmed(self):
        said = self.press(self.hr).response.send_message.await_args
        self.assertIn("вор", said.args[0])
        self.assertNotIn("view", said.kwargs)  # рекрутёру кнопки обхода нет
        self.assertEqual(self.status(), "new")
        inter = self.press(self.boss)
        view = inter.response.send_message.await_args.kwargs["view"]
        self.assertEqual((self.status(), self.m.roles), ("new", []))
        yes = MagicMock(user=self.boss, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock())
        asyncio.run(view.children[0].callback(yes))
        self.assertEqual(self.status(), "accepted")
        self.assertEqual([r.name for r in self.m.roles], ["newbie"])
        self.assertIn("чёрн", str(self.f.bot.log.await_args_list).lower())
        inter.message.edit.assert_awaited()

    def test_manual_uses_application(self):
        """/принять без Static: берём его из заявки — ЧС по нему всё равно находится."""
        ok, text = asyncio.run(self.cog.manual_accept(self.f.g, self.hr, self.m))
        self.assertFalse(ok)
        self.assertIn("чёрном списке", text)


class InterviewQueue(unittest.TestCase):
    """В-29: рекрутёр освободился — следующего из «Ожидания» бот приводит сам."""

    def setUp(self):
        from cogs.interviews import Interviews
        self.f = f = Family()
        self.wait, self.r1, self.r2 = self.room(20), self.room(21), self.room(22)
        f.bot.ch = MagicMock(side_effect=lambda g, k: {"waiting": self.wait, "interview1": self.r1, "interview2": self.r2}.get(k))
        f.bot.get_cog = MagicMock(return_value=None)
        f.bot.spawn = MagicMock(side_effect=lambda c, name=None: self.tasks.append(c))
        self.tasks = []
        self.cog = Interviews(f.bot)
        self.rec, self.a, self.b, self.c = f.member(1, "recruiter"), f.member(2), f.member(3), f.member(4)
        for m in (self.a, self.b, self.c):
            f.bot.db.q("INSERT INTO applications(guild_id,user_id,status,created_at) VALUES(?,?,'new','x')", GID, m.id)

            async def to(ch, reason=None, m=m):
                await self.put(m, ch)
            m.move_to = AsyncMock(side_effect=to)

    def room(self, cid):
        return MagicMock(spec=discord.VoiceChannel, id=cid, members=[], user_limit=0, mention=f"<#{cid}>", guild=self.f.g)

    async def put(self, m, ch):
        old = getattr(m, "at", None)
        if old:
            old.members.remove(m)
        if ch:
            ch.members.append(m)
        m.at, m.voice = ch, MagicMock(channel=ch) if ch else None
        self.later.append((m, MagicMock(channel=old), MagicMock(channel=ch)))

    def go(self, *moves):
        """Перемещения по одному; события — после них, как шлёт Discord."""
        async def run():
            with patch("asyncio.sleep", AsyncMock()):
                for m, ch in moves:
                    self.later = []
                    await self.put(m, ch)
                    while self.later or self.tasks:
                        if self.later:
                            await self.cog.on_voice_state_update(*self.later.pop(0))
                        else:
                            await self.tasks.pop(0)
        asyncio.run(run())

    def test_next(self):
        self.go((self.rec, self.r1), (self.a, self.wait))
        self.assertIs(self.a.at, self.r1)
        self.go((self.b, self.wait), (self.c, self.wait))
        self.assertIs(self.b.at, self.wait)  # идёт чужое собеседование — не дёргаем
        self.go((self.a, None))
        self.assertIs(self.b.at, self.r1)
        self.assertIs(self.c.at, self.wait)
        self.go((self.b, None))
        self.assertIs(self.c.at, self.r1)

    def test_withdrawn_on_the_way(self):
        """Заявку отозвали, пока бот переносил кандидата: закрытая не открывается, обзвон не засчитан."""
        db, rec, hr = self.f.bot.db, MagicMock(), MagicMock(send=AsyncMock())
        self.f.bot.get_cog = MagicMock(side_effect=lambda n: rec if n == "Recruit" else None)
        ch = self.f.bot.ch.side_effect
        self.f.bot.ch.side_effect = lambda g, k: hr if k == "hr_chat" else ch(g, k)

        async def to(room, reason=None):
            db.q("UPDATE applications SET status='withdrawn' WHERE user_id=2")
            await self.put(self.a, room)
        self.a.move_to = AsyncMock(side_effect=to)
        self.go((self.a, self.wait), (self.rec, self.r1))
        self.assertEqual(tuple(db.one("SELECT status, reviewer_id FROM applications WHERE user_id=2")), ("withdrawn", None))
        rec.record.assert_not_called()
        self.assertIn("уже закрыта", hr.send.await_args.args[0])

    def test_dropped_connection(self):
        """Кандидат вылетел и сразу вернулся — его место не занимаем."""
        self.go((self.rec, self.r1), (self.a, self.wait), (self.b, self.wait))

        async def run():
            self.later = []
            await self.put(self.a, None)
            await self.cog.on_voice_state_update(*self.later.pop(0))
            await self.put(self.a, self.r1)
            with patch("asyncio.sleep", AsyncMock()):
                for t in self.tasks:
                    await t
        asyncio.run(run())
        self.assertIs(self.b.at, self.wait)

    def test_after_restart_and_button(self):
        for m, ch in ((self.rec, self.r1), (self.b, self.wait)):
            self.later = []
            asyncio.run(self.put(m, ch))
        self.later = []

        async def run():
            with patch.object(type(self.f.bot), "home_guilds", [self.f.g]):
                await self.cog.on_ready()
            with patch("asyncio.sleep", AsyncMock()):
                for t in self.tasks:
                    await t
        asyncio.run(run())
        self.assertIs(self.b.at, self.r1)


class GatherBonus(unittest.TestCase):
    """В-26: премия за сбор — один раз, сколько бы ни нажимали."""

    def setUp(self):
        from cogs import treasury
        self.f = f = Family(treasurer=8)
        self.tr = tr = object.__new__(treasury.Treasury)  # без __init__: фоновые циклы не нужны
        tr.bot = f.bot
        f.bot.db.c.executescript(treasury.PENDING_SCHEMA)
        f.bot.get_cog = MagicMock(side_effect=lambda n: tr if n == "Treasury" else None)
        f.bot.ch = MagicMock(return_value=MagicMock(send=AsyncMock(return_value=MagicMock(id=900, channel=MagicMock(id=30)))))
        tr.journal = AsyncMock()
        self.boss, self.cash, self.worker = f.member(1, "leader"), f.member(2, "treasurer"), f.member(3, "member")
        f.g.get_member.side_effect = {1: self.boss, 2: self.cash, 3: self.worker}.get
        d = {"what": "МП", "yes": [2, 3], "came": [2, 3], "checked": True, "maybe": [], "no": [], "author": 2}
        f.bot.db.q("INSERT INTO events(message_id,guild_id,data,created_at) VALUES(50,?,?,'x')", GID, json.dumps(d))

    async def press(self, who):
        from cogs.gatherings import BonusModal
        modal = BonusModal(50)
        modal.amount._value = "10к"
        inter = MagicMock(user=who, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock())
        inter.response.defer.side_effect = lambda **kw: asyncio.sleep(0)  # пока ждём Discord, успевает нажать другой
        await modal.on_submit(inter)
        said = inter.followup.send.await_args or inter.response.send_message.await_args
        return said.args[0]

    async def decide(self, ok, who=None):
        pid = self.f.bot.db.one("SELECT MAX(id) m FROM treasury_pending")["m"]
        inter = MagicMock(user=who or self.boss, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock())
        await self.tr.decide_pending(inter, pid, ok)

    def paid(self):
        return self.f.bot.db.one("SELECT COUNT(*) n FROM treasury_tx WHERE kind='out'")["n"]

    def test_two_people_at_once(self):
        async def go():
            return await asyncio.gather(self.press(self.boss), self.press(self.boss))
        said = asyncio.run(go())
        self.assertEqual(self.paid(), 2)
        self.assertEqual(sum("уже" in s for s in said), 1)

    def test_second_confirm(self):
        """Казначей сам был на сборе: премия ждёт второго человека — и второй раз не создаётся."""
        async def go():
            first = await self.press(self.cash)
            self.assertTrue(first.startswith("🔐"), first)
            self.assertIn("ждёт", await self.press(self.cash))
            await self.decide(True)
            self.assertEqual(self.paid(), 2)
            self.assertIn("уже", await self.press(self.boss))
        asyncio.run(go())
        self.assertEqual((self.paid(), self.f.bot.db.one("SELECT COUNT(*) n FROM treasury_pending")["n"]), (2, 1))

    def test_released(self):
        """Отклонили или не подтвердили вовремя — премию можно выдать заново."""
        async def go():
            await self.press(self.cash)
            await self.decide(False)
            await self.press(self.cash)
            self.f.bot.db.q("UPDATE treasury_pending SET ts=1")
            await self.press(self.boss)
        asyncio.run(go())
        self.assertEqual(self.paid(), 2)
        self.assertEqual([r["status"] for r in self.f.bot.db.all("SELECT status FROM treasury_pending ORDER BY id")],
                         ["no", "expired"])


class GatherCancel(unittest.TestCase):
    """В-41: сбор можно отменить кнопкой или удалением карточки — и он больше никого не зовёт."""

    def setUp(self):
        from cogs import automation, gatherings
        self.gm, self.f = gatherings, Family(events=8)
        f, self.tasks = self.f, []
        f.bot.db.c.executescript(automation.SCHEMA)
        self.ch = MagicMock(id=40, send=AsyncMock(return_value=MagicMock(id=50)))
        f.g.get_channel_or_thread.side_effect = {40: self.ch}.get
        self.card = MagicMock(id=50, edit=AsyncMock(), reply=AsyncMock(), fetch=AsyncMock(), jump_url="x")
        self.ch.get_partial_message.return_value = self.card
        f.bot.ch = MagicMock(side_effect=lambda g, k: self.ch if k == "gather" else None)
        f.bot.get_guild = MagicMock(return_value=f.g)
        f.bot.spawn = MagicMock(side_effect=lambda c, name=None: self.tasks.append(c))
        auto = object.__new__(automation.Automation)
        auto.bot = f.bot
        music = MagicMock(voice_targets=MagicMock(return_value=[]))
        f.bot.get_cog = MagicMock(side_effect=lambda n: {"Automation": auto, "Music": music}.get(n))
        self.ds = MagicMock(id=70, delete=AsyncMock())
        f.g.create_scheduled_event, f.g.get_scheduled_event = AsyncMock(return_value=self.ds), MagicMock(return_value=self.ds)
        self.author, self.a, self.b = f.member(1, "events"), f.member(2, "member"), f.member(3, "member")
        f.g.get_member.side_effect = {1: self.author, 2: self.a, 3: self.b}.get
        self.cog = object.__new__(gatherings.Gatherings)
        self.cog.bot = f.bot
        asyncio.run(self.cog.create(f.g, self.author, "МП", "через 2 часа", "порт", remind=90))
        d = self.data()
        d.update(yes=[1, 2], maybe=[3], made=1)
        f.bot.db.q("UPDATE events SET data=?", json.dumps(d))
        [t.close() for t in self.tasks if hasattr(t, "close")]
        self.tasks.clear()

    def data(self):
        return json.loads(self.f.bot.db.one("SELECT data FROM events")["data"])

    def finish(self):
        async def go():
            with patch("asyncio.sleep", AsyncMock()):
                while self.tasks:
                    await self.tasks.pop(0)
        asyncio.run(go())

    def check_dead(self):
        self.finish()
        for m in (self.a, self.b):
            m.send.assert_awaited_once()
            self.assertIn("отмен", m.send.await_args.args[0])
        self.ds.delete.assert_awaited_once()
        self.assertEqual(self.f.bot.db.one("SELECT status FROM reminders")["status"], "cancelled")
        self.f.bot.db.q("UPDATE events SET created_at=?", "2999-01-01")
        with patch.object(self.gm, "now", lambda: discord.utils.utcnow() + dt.timedelta(hours=1.5)):
            asyncio.run(type(self.cog).tick.coro(self.cog))
        self.finish()
        self.assertEqual(self.a.send.await_count, 1)  # ни «через час», ни повторного «отменён»
        self.card.reply.assert_not_awaited()
        self.assertEqual(self.cog.upcoming(self.f.g), [])
        self.assertEqual(self.cog.attendance(self.a), (0, 0))

    def test_moved(self):
        """Опечатку во времени можно исправить: новое время на карточке, в событии и в голосовом напоминании, записавшихся переспросили."""
        self.ds.edit = AsyncMock()
        was, run = self.data()["ts"], self.f.bot.db.one("SELECT run_at FROM reminders")["run_at"]
        self.gm.Gatherings.patch(self.cog, 50, reminded=True, dm_reminded=True)
        start = self.gm.parse_when("через 5 часов")
        ts = int(start.timestamp())
        said = asyncio.run(self.cog.move(self.f.g, 50, "через 5 часов", start, self.author))
        self.assertIn("Записавшихся (2)", said)
        self.finish()
        d = self.data()
        self.assertEqual((d["ts"], d["moved"], d["reminded"], d["dm_reminded"], d["yes"]), (ts, was, False, False, [1, 2]))
        self.assertEqual(self.f.bot.db.one("SELECT run_at FROM reminders")["run_at"], run + ts - was)
        self.assertEqual(self.ds.edit.await_args.kwargs["start_time"], start)
        self.assertIn(f"было <t:{was}:f>", self.card.edit.await_args.kwargs["embed"].description)
        for m in (self.a, self.b):
            m.send.assert_awaited_once()
            self.assertIn(f"на <t:{ts}:f>", m.send.await_args.args[0])
            self.assertEqual([c.custom_id for c in m.send.await_args.kwargs["view"].children], ["gdm:50:yes", "gdm:50:no"])
        self.author.send.assert_not_awaited()
        self.assertEqual(asyncio.run(self.cog.move(self.f.g, 50, "x", start, self.author)), "Сбор и так на это время.")
        asyncio.run(self.cog.cancel(self.f.g, 50, self.author))
        self.assertIn("отменён", asyncio.run(self.cog.move(self.f.g, 50, "x", start + dt.timedelta(hours=1), self.author)))

    def mv(self, hours):
        start = discord.utils.utcnow() + dt.timedelta(hours=hours)
        return asyncio.run(self.cog.move(self.f.g, 50, "x", start, self.author)), int(start.timestamp())

    def voice(self):
        return tuple(self.f.bot.db.one("SELECT run_at, status FROM reminders"))

    def tick_at(self, ts):
        with patch.object(self.gm, "now", lambda: dt.datetime.fromtimestamp(ts, dt.timezone.utc)):
            asyncio.run(type(self.cog).tick.coro(self.cog))

    def test_move_voice(self):
        """Голос после переноса зовёт к новому началу, а не к старому: сбор раньше призыва, времени раньше не было, призыв уже прозвучал."""
        self.ds.edit = AsyncMock()
        db = self.f.bot.db
        ts = self.mv(0.25)[1]
        self.assertEqual(self.voice(), (ts, "wait"))
        ts = self.mv(6)[1]
        self.assertAlmostEqual(ts - self.voice()[0], 1800, delta=3)  # просили за полчаса — так и осталось
        db.q("UPDATE reminders SET status='done'")
        ts = self.mv(30)[1]
        self.assertEqual(self.voice(), (ts, "wait"))
        self.finish()

    def test_voice_without_time(self):
        self.ds.edit = AsyncMock()
        self.gm.Gatherings.patch(self.cog, 50, ts=None, when="как соберёмся")
        ts = self.mv(24)[1]
        self.assertEqual(self.voice(), (ts, "wait"))
        self.finish()

    def test_voice_checks_gather(self):
        """Перед озвучкой сверяемся со сбором: отменён — молчим, уехал — зовём в новое время."""
        self.ds.edit = AsyncMock()
        db, auto, music = self.f.bot.db, self.f.bot.get_cog("Automation"), self.f.bot.get_cog("Music")
        self.f.bot.is_family = MagicMock(return_value=True)
        self.f.bot.get_cog.side_effect = {"Music": music, "Gatherings": self.cog}.get
        music.announce = AsyncMock()

        def fire():
            music.announce.reset_mock()
            db.q("UPDATE reminders SET run_at=?, status='wait'", int(time.time()) - 1)
            asyncio.run(auto.sched_loop.coro(auto))
            return music.announce.await_count
        self.assertEqual(fire(), 1)
        _, ts = self.mv(24)
        self.assertEqual((fire(), self.voice()[1]), (0, "wait"))
        self.assertEqual(self.voice()[0], ts - self.data()["lead"])
        self.gm.Gatherings.patch(self.cog, 50, ts=int(time.time()) - 3600)
        self.assertEqual(fire(), 0)
        self.gm.Gatherings.patch(self.cog, 50, ts=int(time.time()))
        self.assertEqual(fire(), 1)
        self.gm.Gatherings.patch(self.cog, 50, checked="cancelled")
        self.assertEqual(fire(), 0)
        self.finish()

    def test_moved_while_other_voice(self):
        """Пока звучал призыв на другой сбор, этот перенесли — его напоминание не теряется."""
        db, auto = self.f.bot.db, self.f.bot.get_cog("Automation")
        t = int(time.time())
        db.q("UPDATE reminders SET run_at=?", t - 5)
        auto.remind_later(self.f.g, "gather", t - 5, text="второй")

        async def fire(r):
            db.q("UPDATE reminders SET run_at=? WHERE id<>?", t + 9000, r["id"])
        auto.fire_reminder = AsyncMock(side_effect=fire)
        asyncio.run(auto.sched_loop.coro(auto))
        self.assertEqual((auto.fire_reminder.await_count, db.one("SELECT COUNT(*) n FROM reminders WHERE status='wait'")["n"]), (1, 1))

    def test_moved_far(self):
        """Сбор создан давно и перенесён ещё на две недели: напоминания, явка и панель его не теряют."""
        from core import boards
        self.ds.edit = AsyncMock()
        self.f.bot.db.q("UPDATE events SET created_at=?", (discord.utils.utcnow() - dt.timedelta(days=40)).isoformat())
        _, ts = self.mv(24 * 14)
        self.assertEqual([x[0] for x in boards.gathers(self.f.bot, self.f.g)], [ts])
        self.tick_at(ts - 600)
        self.card.reply.assert_awaited_once()
        self.tick_at(ts + 700)
        self.assertIs(self.data()["checked"], True)
        self.finish()

    def test_moved_while_checking(self):
        """Перенесли в ту минуту, когда бот собирался напомнить: старое время никому не уходит — ни в канал, ни в личку."""
        self.ds.edit = AsyncMock()
        ts, d = self.data()["ts"], self.data()

        async def fetch():
            await self.cog.move(self.f.g, 50, "x", dt.datetime.fromtimestamp(ts + 86400, dt.timezone.utc), self.author)
        self.card.fetch = AsyncMock(side_effect=fetch)
        self.tick_at(ts - 600)
        self.card.reply.assert_not_awaited()
        self.assertFalse(self.data()["reminded"])
        self.finish()
        self.a.send.reset_mock()
        self.tasks.append(self.cog.dm_remind(self.f.g, 50, d, None))
        self.finish()
        self.a.send.assert_not_awaited()

    def test_event_deleted_by_hand(self):
        self.f.g.get_scheduled_event.return_value = None
        self.f.g.fetch_scheduled_event = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x"))
        self.f.g.create_scheduled_event = AsyncMock(return_value=MagicMock(id=71))
        said, _ = self.mv(5)
        self.assertEqual((self.data()["event_id"], said[0]), (71, "✅"))
        self.f.g.create_scheduled_event.side_effect = discord.HTTPException(MagicMock(status=500), "x")
        self.assertIn("событие сервера", self.mv(6)[0])
        self.finish()

    def test_move_offline(self):
        """Обрыв связи на полпути: людям написали, нажавшему сказали, что не обновилось, повтор с тем же временем доделывает."""
        import aiohttp
        self.ds.edit = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
        self.card.edit.side_effect = aiohttp.ServerDisconnectedError()
        start = discord.utils.utcnow() + dt.timedelta(hours=5)

        def go():
            return asyncio.run(self.cog.move(self.f.g, 50, "x", start, self.author))
        said = go()
        for part in ("событие сервера и карточку", "Записавшихся (2)"):
            self.assertIn(part, said)
        self.finish()
        self.assertIn("не дал обновить", go())
        self.ds.edit.side_effect = self.card.edit.side_effect = None
        self.assertIn("обновил", go())
        self.assertIn("и так", go())
        self.finish()
        self.a.send.assert_awaited_once()

    def test_move_rights_and_time(self):
        def inter(who, **kw):
            return MagicMock(user=who, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock(), message=MagicMock(id=50), **kw)
        self.f.bot.get_cog = MagicMock(side_effect=lambda n: self.cog if n == "Gatherings" else None)
        i = inter(self.a)
        asyncio.run(self.gm.MoveGather().callback(i))
        self.assertIn("организатор или руководство", i.response.send_message.await_args.args[0])
        i = inter(self.author)
        asyncio.run(self.gm.MoveGather().callback(i))
        i.response.send_modal.assert_awaited_once()
        was = self.data()
        for text, why in (("когда-нибудь", "Не понял время"), ("вчера 20:00", "")):
            modal = self.gm.MoveModal(50, was)
            modal.when._value = text
            i = inter(self.author)
            asyncio.run(modal.on_submit(i))
            self.assertIn(why, i.response.send_message.await_args.args[0])
        self.assertEqual(self.data(), was)

    def test_deleted_card(self):
        ev = MagicMock(guild_id=GID, message_id=50)
        asyncio.run(self.cog.on_raw_message_delete(ev))
        asyncio.run(self.cog.on_raw_message_delete(ev))
        self.check_dead()

    def press(self, who):
        inter = MagicMock(user=who, guild=self.f.g, client=self.f.bot, response=AsyncMock(), followup=AsyncMock(),
                          message=MagicMock(id=50))
        self.f.bot.get_cog = MagicMock(side_effect=lambda n: self.cog if n == "Gatherings" else None)
        asyncio.run(self.gm.CancelGather().callback(inter))
        return inter.response.send_message.await_args.kwargs.get("view"), inter

    def test_button(self):
        self.assertIn("gcancel", str([c.to_components() if hasattr(c, "to_components") else c
                                      for c in [self.ch.send.await_args.kwargs["view"]]]))
        self.assertIsNone(self.press(self.a)[0])
        view, _ = self.press(self.author)
        yes = MagicMock(user=self.author, guild=self.f.g, client=self.f.bot, response=AsyncMock(),
                        edit_original_response=AsyncMock())
        asyncio.run(view.children[0].callback(yes))
        self.check_dead()
        self.assertIn("ОТМЕНЁН", self.card.edit.await_args.kwargs["embed"].title)
        self.author.send.assert_not_awaited()

    def test_deleted_while_offline(self):
        self.f.bot.db.q("UPDATE events SET created_at=?", "2999-01-01")
        self.card.fetch.side_effect = discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")
        with patch.object(self.gm, "now", lambda: discord.utils.utcnow() + dt.timedelta(hours=1.2)):
            asyncio.run(type(self.cog).tick.coro(self.cog))
        self.check_dead()

    def test_past_is_quiet(self):
        """Чистят старые карточки — людям ничего не приходит, явка не портится."""
        d = self.data()
        d.update(checked=True, came=[2])
        self.f.bot.db.q("UPDATE events SET data=?", json.dumps(d))
        asyncio.run(self.cog.on_raw_message_delete(MagicMock(guild_id=GID, message_id=50)))
        self.finish()
        self.a.send.assert_not_awaited()
        self.assertEqual(self.cog.attendance(self.a), (1, 1))


class WhenWords(unittest.TestCase):
    """В-56: время словами понимается, а непонятное — повод переспросить, а не взять «сегодня»."""
    base = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone(dt.timedelta(hours=3)))  # среда, полдень по Москве

    def at(self, text, base=None, **kw):
        from core.parse import MSK, parse_when
        t = parse_when(text, base or self.base, **kw)
        return t.astimezone(MSK).strftime("%d.%m %H:%M") if t else None

    def test_understood(self):
        cases = {
            "31 декабря в 23:00": "31.12 23:00", "5 января 19:30": "05.01 19:30", "25 дек. в 20:00": "25.12 20:00",
            "1 января 2027 года в 18:00": "01.01 18:00", "в 20:00 25-го числа": "25.12 20:00", "5 числа в 19:00": "05.01 19:00",
            "в 8 вечера": "23.12 20:00", "завтра в 8 вечера": "24.12 20:00", "в 7 утра": "24.12 07:00",
            "завтра в 8:30 вечера": "24.12 20:30", "завтра вечером в 8": "24.12 20:00", "в восемь вечера": "23.12 20:00",
            "в 2 часа дня": "23.12 14:00", "в час ночи": "24.12 01:00", "в час дня": "23.12 13:00",
            "в 11 ночи": "23.12 23:00", "в полночь": "24.12 00:00", "31 декабря в полночь": "01.01 00:00",
            "завтра в полдень": "24.12 12:00", "в 20 часов": "23.12 20:00", "в 20:00 по мск": "23.12 20:00",
            "через неделю в 20:00": "30.12 20:00", "через 3 дня в 18:00": "26.12 18:00", "через два дня": "25.12 12:00",
            "через две недели в 19:00": "06.01 19:00", "через полчаса": "23.12 12:30", "через полтора часа": "23.12 13:30",
            "через 1 час 20 минут": "23.12 13:20", "через месяц в 20:00": "23.01 20:00",
            "на следующей неделе в понедельник 20:00": "28.12 20:00", "с 20:00 до 22:00": "23.12 20:00",
            "20:00-22:00": "23.12 20:00", "25/12 20:00": "25.12 20:00", "завтра, 20:00, у порта": "24.12 20:00",
            "сегодня в 20-00": "23.12 20:00", "в 23-50": "23.12 23:50", "в 20 00": "23.12 20:00", "завтра 20 30": "24.12 20:30",
            "в 20-00 до 22-00": "23.12 20:00", "25.12 в 20-00": "25.12 20:00", "на 20-00": "23.12 20:00",
            "в 20:00 часов": "23.12 20:00", "завтра в 20:00 часов": "24.12 20:00", "в 20:00ч.": "23.12 20:00",
            "в 20-00 часов": "23.12 20:00", "завтра в 20:00 на 2 часа": "24.12 20:00", "в 20:00 на 2 ч": "23.12 20:00",
            "завтра в 20:00, собираемся за 10 минут": "24.12 20:00", "сбор за полчаса, в 20:00": "23.12 20:00",
            "в понедельник 28 в 20:00": "28.12 20:00", "понедельник, 28, 20:00": "28.12 20:00",
            "в 20:00 на сервере 5": "23.12 20:00", "завтра в 20:00 на 1 базе": "24.12 20:00",
            "20:00, сбор у 2 подъезда": "23.12 20:00", "сегодня 20:00 форма 2": "23.12 20:00",
            "в 20:00, 8-10 человек": "23.12 20:00", "сегодня в 20:00 час сбора": "23.12 20:00",
            "2026-12-25 20:00": "25.12 20:00", "2026-12-25T20:00:00": "25.12 20:00", "в 20:00:00": "23.12 20:00",
        }
        for text, want in cases.items():
            self.assertEqual(self.at(text), want, text)

    def test_asks_again(self):
        for text in ("в выходные в 20:00", "вчера в 20:00", "в половине восьмого 25 числа", "завтра в 20:00 или в 21:00",
                     "на следующей неделе в 20:00", "в новый год в 20:00", "32 декабря в 20:00", "завтра вечером",
                     "через 99999999999999 дней", "через 2 часа в 20:00", "завтра или послезавтра в 20:00", "25 мартобря 20:00",
                     "завтра в пятницу в 20:00", "в 13 вечера 25", "через пять",
                     "в 20:00 или в 21", "в 20-00 или 21-00", "в 20:00 или в 9 вечера", "25 в 20:00", "завтра 25 в 20:00",
                     "в понедельник 27 в 20:00", "25.12 или 26.12 в 20:00", "за 10 минут до 20:00", "в 8-10 человек",
                     "сегодня в 20:00 через 5 часов", "в 20:00 25 числа или 26 числа",
                     "2026-12-32 20:00", "в 20:00 31 июнь"):
            self.assertIsNone(self.at(text), text)

    def test_gather_says_so(self):
        """Сбор с непонятным временем: организатор узнаёт, что напоминаний не будет."""
        from cogs.gatherings import when_note
        self.assertIn("не понял", when_note("в выходные в 20:00").lower())
        self.assertEqual(when_note("завтра 20:00"), "")


class VoiceTime(unittest.TestCase):
    """В-25: перезапуск и падение не стирают время в войсе."""

    def setUp(self):
        from core import stats, voicelog
        self.db = DB(":memory:")
        stats.ensure(self.db)
        voicelog.ensure(self.db)
        self.t = 1_800_000_000
        self.vc = MagicMock(id=30, members=[])
        self.g = MagicMock(spec=discord.Guild, id=GID, voice_channels=[self.vc])
        self.m = MagicMock(id=2, bot=False, guild=self.g)
        self.g.get_member.return_value = self.m

    def boot(self):
        """Новый процесс: свежая память, та же база."""
        from cogs.activity import Activity
        bot = MagicMock(db=self.db, voice_sessions={}, home_guilds=[self.g])
        bot.ch.return_value = None
        bot.is_family.return_value = True
        bot.get_guild.return_value = self.g
        cog = object.__new__(Activity)
        cog.bot, cog.chan, cog.backfilled, cog.recovered, cog.lost = bot, {}, set(), set(), None
        cog.weekly = cog.snapshots = cog.alive = MagicMock()
        return cog

    def at(self, sec):
        return patch("cogs.activity.now", lambda: dt.datetime.fromtimestamp(self.t + sec, dt.timezone.utc))

    def step(self, sec, fn, *a):
        from core import voicelog
        with self.at(sec), patch.object(voicelog.time, "time", lambda: self.t + sec):
            r = fn(*a)
            if asyncio.iscoroutine(r):
                asyncio.run(r)

    def join(self, cog, sec):
        self.vc.members, self.m.voice = [self.m], MagicMock(channel=self.vc)
        self.step(sec, cog.on_voice_state_update, self.m, MagicMock(channel=None), MagicMock(channel=self.vc))

    def total(self):
        a = self.db.one("SELECT voice_seconds v FROM activity WHERE user_id=2")
        s = self.db.one("SELECT COALESCE(SUM(end-start),0) v FROM voice_sess WHERE user_id=2")
        return (a["v"] if a else 0), s["v"]

    def test_restart(self):
        cog = self.boot()
        self.step(0, cog.on_ready)
        self.join(cog, 10)
        self.step(3610, cog.cog_unload)
        self.assertEqual(self.total(), (3600, 3600))
        cog = self.boot()  # через минуту бот снова в сети, человек так и сидит
        self.step(3670, cog.on_ready)
        self.step(4270, cog.cog_unload)
        self.assertEqual(self.total(), (4200, 4200))

    def test_crash(self):
        cog = self.boot()
        self.step(0, cog.on_ready)
        self.join(cog, 10)
        self.step(1810, cog.flush_all, self.g)  # /топ посреди сессии — уже записанное второй раз не считаем
        self.step(3610, cog.beat)
        cog = self.boot()  # упал: cog_unload не было; простой час
        self.step(7200, cog.on_ready)
        self.assertEqual(self.total(), (3600, 3600))
        self.step(7260, cog.on_ready)  # переподключение к Discord — без двойного счёта
        self.step(7800, cog.beat)
        cog = self.boot()  # упал ещё раз: час простоя между запусками войсом не считается
        self.step(9000, cog.on_ready)
        self.assertEqual(self.total(), (4200, 4200))

    def test_left_before_crash(self):
        cog = self.boot()
        self.step(0, cog.on_ready)
        self.join(cog, 10)
        self.vc.members = []
        self.step(110, cog.on_voice_state_update, self.m, MagicMock(channel=self.vc), MagicMock(channel=None))
        self.step(3610, cog.beat)
        self.step(7200, self.boot().on_ready)
        self.assertEqual(self.total(), (100, 100))

    def test_one_visit_is_one_row(self):
        cog = self.boot()
        self.join(cog, 10)
        for s in (100, 200, 300):
            self.step(s, cog.flush_all, self.g)
        self.assertEqual(self.db.one("SELECT COUNT(*) n, MAX(end-start) d FROM voice_sess")["n"], 1)
        self.assertEqual(self.total(), (290, 290))


class AnalystTimeout(unittest.TestCase):
    """В-35: база закрывается только после того, как поток с запросом отпустил её (иначе падает весь процесс)."""

    def test_close_after_thread(self):
        import time as t
        from core import analyst
        log, tasks = [], []
        bot = MagicMock(db=DB(":memory:"))
        bot.has.return_value = bot.feature.return_value = False
        bot.get_cog.return_value, bot.family_members.return_value = None, []
        bot.brand.side_effect = lambda g, s: s
        bot.ai_for.return_value = MagicMock(on=True, ask_json=AsyncMock(return_value={"sql": "SELECT 1"}))
        bot.spawn.side_effect = lambda c, name=None: tasks.append(asyncio.get_running_loop().create_task(c))
        real_run, real_close = analyst.Space.run, analyst.Space.close

        def run(space, sql):
            log.append("начал")
            t.sleep(0.3)
            r = real_run(space, sql)
            log.append("закончил")
            return r

        def close(space):
            log.append("закрыл")
            real_close(space)

        async def go():
            began = t.monotonic()
            res = await analyst.ask(bot, MagicMock(id=GID), MagicMock(id=1), "сколько?")
            log.append("ответил" if t.monotonic() - began < 0.25 else "ждал поток")
            await asyncio.gather(*tasks)
            return res
        with patch.object(analyst, "TOTAL_SEC", 0.05), patch.object(analyst.Space, "run", run), \
                patch.object(analyst.Space, "close", close), patch.object(analyst.Space, "roster", lambda s: ""):
            self.assertIsNone(asyncio.run(go()))
        self.assertEqual(log[-1], "закрыл")
        self.assertEqual(log[:2], ["начал", "ответил"])

    def test_heavy_query_interrupted(self):
        import time as t
        from core import analyst
        bot = MagicMock(db=DB(":memory:"))
        bot.has.return_value = bot.feature.return_value = False
        space = analyst.Space(bot, MagicMock(id=GID), MagicMock(id=1))

        async def go():
            task = asyncio.create_task(space.query("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n) SELECT COUNT(*) FROM n"))
            await asyncio.sleep(0.2)
            task.cancel()
            began = t.monotonic()
            await space.finish()
            return t.monotonic() - began
        self.assertLess(asyncio.run(go()), 2)


class LonelyVisit(unittest.TestCase):
    """В-50: нечем говорить и слышать — к ИИ не ходим; не вышло зайти — пауза, а не попытка каждые 2 минуты."""

    def setUp(self):
        from cogs.persona import Persona
        self.bot = bot = MagicMock(db=DB(":memory:"))
        self.ch = MagicMock(id=30, permissions_for=lambda m: discord.Permissions(connect=True, speak=True, view_channel=True))
        self.ch.name = "Балкон"
        self.m = MagicMock(id=2, bot=False, display_name="Тест")
        self.m.voice.channel, self.m.voice.self_deaf, self.m.voice.deaf = self.ch, False, False
        self.ch.members = [self.m]
        self.g = types.SimpleNamespace(id=GID, guild_id=GID, voice_channels=[self.ch], me=MagicMock())
        bot.home_guilds, bot.ch.return_value, bot.has.return_value = [self.g], None, True
        self.jv = MagicMock(listeners={}, asking=set(), start=AsyncMock(return_value="❌ Не могу зайти в войс"))
        self.jv.whisper_key.return_value = ""
        self.music = MagicMock()
        self.music.vc.return_value = None
        self.music.dn.is_ready.return_value = True
        bot.get_cog.side_effect = {"Jarvis": self.jv, "Music": self.music}.get
        bot.spawn.side_effect = lambda c, name=None: self.tasks.append(c)
        self.tasks = []
        self.cog = cog = object.__new__(Persona)
        cog.bot, cog.alone, cog.why, cog.visited, cog.last_visit, cog.no_go = bot, {}, {}, {}, {}, {}
        cog.novisit = MagicMock(return_value=False)
        cog.line = AsyncMock(return_value="Ты чего один?")

    def evening(self, passes=40):
        clock = {"t": 10_000.0}

        async def go():
            for _ in range(passes):  # проход раз в 2 минуты
                await type(self.cog).lonely.coro(self.cog)
                while self.tasks:
                    await self.tasks.pop(0)
                clock["t"] += 120
        with patch("cogs.persona.time.monotonic", lambda: clock["t"]), patch("cogs.persona.in_hours", lambda *a: True), \
                patch("cogs.persona.safe_num", lambda b, g, k: 20):
            asyncio.new_event_loop().run_until_complete(go())

    def test_no_groq(self):
        self.evening()
        self.cog.line.assert_not_awaited()
        self.assertIn("Groq", self.cog.why[2])

    def test_cannot_enter(self):
        self.jv.whisper_key.return_value = "k"
        self.evening()  # 80 минут
        self.assertLessEqual(self.cog.line.await_count, 1)
        self.assertIsNone(self.bot.db.gget(GID, "persona:visit_hint:2"))  # подсказку человек не слышал

    def test_works(self):
        self.jv.whisper_key.return_value = "k"

        async def start(g, m, hello=None):
            self.jv.listeners[GID] = MagicMock(channel_id=30)
            return "🎙 Слушаю"
        self.jv.start.side_effect = start
        with patch("asyncio.sleep", AsyncMock()):
            self.jv.say, self.jv.stop = AsyncMock(), AsyncMock()
            self.evening(15)
        self.jv.start.assert_awaited_once()
        self.assertIsNotNone(self.bot.db.gget(GID, "persona:visit_hint:2"))


if __name__ == "__main__":
    unittest.main()
