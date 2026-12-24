# -*- coding: utf-8 -*-
"""Исправления аудита, вторая волна (участок w2a). Без сети и Discord."""
import asyncio
import datetime as dt
import inspect
import io
import logging
import os
import pathlib
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))  # не трогать боевую базу

import discord  # noqa: E402

from cogs import hub as H  # noqa: E402
from cogs.assistant import Assistant  # noqa: E402
from cogs.lawyer import GUEST_NO  # noqa: E402
from core import config, health, secret, webdm, webmanage  # noqa: E402
from core.botcore import ONLY_USERS, FamilyBot  # noqa: E402
from core.db import DB  # noqa: E402
from tests.test_fix_d2 import Family  # noqa: E402

GID = 5


def offline_bot():
    """Настоящий FamilyBot на пустой базе в памяти (без входа в Discord)."""
    with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", 0):
        return FamilyBot()


def server(**kw):
    """Сервер семьи для мест, где он лишь ключ к настройкам."""
    return MagicMock(id=GID, guild=None, guild_id=GID, **kw)


class Inter:
    """Интеракция, как её видит код: ответ подменяется через _cs_response, правила окон — как у Discord."""

    def __init__(self, bot, kind, user=None):
        self.client, self.type = bot, kind
        self.guild = MagicMock(id=GID)
        self.user = user or MagicMock(id=1, guild_permissions=discord.Permissions.all())
        self._cs_response = discord.InteractionResponse(self)
        self.followup = MagicMock(send=AsyncMock())
        self.sent, self.modal = [], None

    @property
    def response(self):
        return self._cs_response


async def fake_send(self, content=None, **kw):
    self._response_type = discord.InteractionResponseType.channel_message
    self._parent.sent.append((content, kw))


async def fake_modal(self, modal, /):
    if self._parent.type is discord.InteractionType.modal_submit:
        raise discord.HTTPException(MagicMock(status=400, reason="Bad Request"),
                                    {"code": 50035, "message": "Value must be one of {4, 5, 6, 7, 10, 12}."})
    self._response_type = discord.InteractionResponseType.modal
    self._parent.modal = modal


class PanelWindows(unittest.IsolatedAsyncioTestCase):
    """В-57: кнопка панели → окно → команда со своим окном. Второе окно открывается кнопкой, а не ошибкой 400."""

    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.bot = offline_bot()
        self.addAsyncCleanup(self.bot.close)
        self.bot.wait_until_ready = AsyncMock(side_effect=asyncio.Event().wait)  # фоновые циклы не стартуют
        for ext in config.EXTENSIONS:
            await self.bot.load_extension(ext)
        for p in (patch.object(self.bot, "is_family", return_value=True),
                  patch.object(self.bot, "has", return_value=True),
                  patch.object(self.bot, "feature", return_value=True),
                  patch.object(self.bot, "ch", return_value=MagicMock()),
                  patch.object(discord.app_commands.Command, "_check_can_run", AsyncMock(return_value=True)),
                  patch.object(discord.InteractionResponse, "send_message", fake_send),
                  patch.object(discord.InteractionResponse, "send_modal", fake_modal)):
            p.start()
            self.addCleanup(p.stop)

    def inter(self, kind):
        return Inter(self.bot, kind)

    @staticmethod
    def fill(modal):
        for k, (p, ti) in getattr(modal, "inputs", {}).items():
            ti._value = "завтра 18:30" if k == "when" else "1" if p.type is not discord.AppCommandOptionType.string else "Слово"
        for kind, _p, c in getattr(modal, "fields", {}).values():
            if kind == "choice":
                c._values = [c.options[0].value]
            elif kind == "text":
                c._value = "Слово"

    async def press(self, key):
        it = self.inter(discord.InteractionType.component)
        await H.start_action(self.bot, it, key)
        return it

    async def test_every_two_window_action(self):
        double = set()
        for key, (_, _, qname, fixed) in H.ACTIONS.items():
            cmd = H.find_command(self.bot, qname) if qname else None
            if cmd and "send_modal(" in inspect.getsource(cmd.callback):
                plan = H.Plan(cmd, fixed)
                if plan.users or plan.choices or plan.texts:
                    double.add(key)
        self.assertEqual(double, {"mk_sell", "sched", "treaty_add", "kb_text"})
        for key in sorted(double - {"mk_sell"}):
            with self.subTest(key):
                first = (await self.press(key)).modal
                self.assertIsNotNone(first)
                self.fill(first)
                sub = self.inter(discord.InteractionType.modal_submit)
                await first.on_submit(sub)
                text, kw = sub.sent[-1]
                self.assertIn("Остался один шаг", text)
                self.assertTrue(kw["ephemeral"])
                button = kw["view"].children[0]
                self.assertEqual(button.label, "Продолжить")
                for _ in range(2):  # закрыл окно случайно — можно открыть ещё раз
                    click = self.inter(discord.InteractionType.component)
                    await button.callback(click)
                    self.assertNotIsInstance(click.modal, (H.OneModal, H.ArgModal, type(None)))
                click.modal.stop()  # отправлено
                again = self.inter(discord.InteractionType.component)
                await button.callback(again)
                self.assertIsNone(again.modal)
                self.assertIn("уже отправлено", again.sent[-1][0])

    async def test_sell_is_one_window(self):
        market = self.bot.get_cog("Market")
        with patch.object(market, "create", AsyncMock()) as create:
            modal = (await self.press("mk_sell")).modal
            data = modal.to_dict()
            self.assertEqual([c["type"] for c in data["components"]], [18] * 5)
            modal.category._values, modal.kind._values = ["realty"], ["buy"]
            modal.name._value, modal.price._value, modal.desc._value = "Дом", "1кк", ""
            sub = self.inter(discord.InteractionType.modal_submit)
            await modal.on_submit(sub)
            create.assert_awaited_once_with(sub, "buy", "realty", "Дом", "1кк", "", None)
        for i in range(10):
            self.bot.db.q("INSERT INTO market(guild_id, user_id, kind, category, title, price, created_at, bumped_at, status) "
                          "VALUES(?,1,'sell','auto',?,'1','2026-12-01','2026-12-01','active')", GID, str(i))
        it = await self.press("mk_sell")
        self.assertIsNone(it.modal)
        self.assertIn("10 активных", it.sent[-1][0])


def no_roles(am):
    """Через это упоминание нельзя позвать роль или @everyone."""
    return not {"roles", "everyone"} & set(am.to_dict().get("parse", []))


class SayDuringMinutes(unittest.TestCase):
    """стык-1: бот пишет протокол в другом войсе — говорим об этом, а не «модуль не готов»."""

    def test_say(self):
        bot = offline_bot()
        me = MagicMock(id=1, display_name="Аня")
        music = MagicMock(dn=True, announce=AsyncMock(return_value=False))
        music.vc.return_value = None
        music.recording.return_value = 77
        bot.get_cog = MagicMock(side_effect={"Music": music}.get)
        bot.has = MagicMock(return_value=True)
        cog = Assistant(bot)
        cog.say_channel = MagicMock(return_value=([10], "в Балконе"))
        bot.log = AsyncMock()
        ctx = MagicMock(guild=server(), author=me, mentions=[], voice=False)
        said = "\n".join(asyncio.run(cog.run(ctx, [{"type": "say", "text": "привет"}])))
        self.assertIn("идёт запись собрания в <#77>", said)
        self.assertNotIn("не готов", said)
        music.recording.return_value = None
        said = "\n".join(asyncio.run(cog.run(ctx, [{"type": "say", "text": "привет"}])))
        self.assertIn("не готов", said)


class NickInDm(unittest.TestCase):
    """стык-4: на ник в личке отвечает только контроль ника, помощник молчит."""

    def test_on_dm(self):
        for mine in (True, False):
            nick, site = MagicMock(), MagicMock()
            nick.waiting.side_effect = lambda uid, message=None, mine=mine: message is not None and mine
            site.dm_paused.return_value = True  # остановит разбор сразу после ника
            bot = MagicMock()
            bot.get_cog.side_effect = {"NickCheck": nick, "Web": site}.get
            cog = Assistant.__new__(Assistant)
            cog.bot = bot
            msg = MagicMock(content="Ivan Ivanov", reference=None)
            asyncio.run(cog.on_dm(msg))
            nick.waiting.assert_called_once_with(msg.author.id, msg)
            self.assertEqual(site.dm_paused.called, not mine)


class NoNewPower(unittest.TestCase):
    """стык-6, стык-7: роль с властью над сервером через ранг и должность не выдаёт тот, у кого её нет (К-2)."""

    def setUp(self):
        self.f = Family()
        for r in self.f.by_key.values():
            r.permissions = discord.Permissions(send_messages=True)
        self.boss = self.f.member(1, "leader")
        self.target = self.f.member(2, "member")
        self.f.g.get_member.side_effect = {1: self.boss, 2: self.target}.get
        self.f.bot.get_cog = MagicMock(return_value=None)
        self.f.bot.can_post = MagicMock(return_value=(True, ""))
        for k in ("recruiter", "senior"):
            self.f.by_key[k].permissions = discord.Permissions(administrator=True)

    def inter(self):
        return MagicMock(client=self.f.bot, user=self.boss, guild=self.f.g, response=AsyncMock(), followup=AsyncMock())

    def ways(self):
        """Все пути: команды, «👤 Карточка», речь."""
        from cogs.context_menus import ContextMenus
        from cogs.staff import Staff
        st, menu = Staff.__new__(Staff), ContextMenus.__new__(ContextMenus)
        st.bot = menu.bot = self.f.bot
        cog = Assistant(self.f.bot)
        ch = MagicMock

        async def slash(cmd, value):
            it = self.inter()
            await cmd.callback(st, it, self.target, ch(value=value))
            return it.response.send_message.await_args

        async def card(kind):
            it = self.inter()
            await menu.do_action(it, self.target, kind)
            return it.response.send_message.await_args

        async def speech(**a):
            return await cog.run(MagicMock(guild=self.f.g, author=self.boss), [{"user": 2, **a}])
        return {"/ранг": lambda: slash(Staff.rank, "senior"), "/должность": lambda: slash(Staff.post, "recruiter"),
                "карточка: ранг": lambda: card("rank:senior"), "карточка: должность": lambda: card("post:recruiter"),
                "речь: ранг": lambda: speech(type="rank", rank="senior"),
                "речь: должность": lambda: speech(type="post", post="recruiter")}

    def test_refused(self):
        for name, go in self.ways().items():
            with self.subTest(name):
                self.assertIn("больше прав на сервере, чем у тебя", str(asyncio.run(go())))
                self.target.add_roles.assert_not_awaited()

    def test_admin_may(self):
        self.boss.guild_permissions = discord.Permissions.all()
        for name, go in self.ways().items():
            with self.subTest(name):
                self.target.roles = [self.f.by_key["member"]]
                self.target.add_roles.reset_mock()
                asyncio.run(go())
                self.target.add_roles.assert_awaited_once()

    def test_taking_away_is_fine(self):
        self.target.roles.append(self.f.by_key["recruiter"])
        asyncio.run(self.ways()["/должность"]())
        self.assertNotIn(self.f.by_key["recruiter"], self.target.roles)


class SitePosts(unittest.TestCase):
    """стык-15: сайт снимает должность вместе с дополнительными ролями; одна неудача не обрывает остальные."""

    def save(self, f, target, posts):
        from aiohttp import web
        boss = f.member(1, "leader")
        boss.guild_permissions = discord.Permissions.all()
        boss.top_role.position = f.g.me.top_role.position = 50
        f.g.get_member.side_effect = {1: boss, 2: target}.get
        f.bot.can_post = MagicMock(return_value=(True, ""))
        page = webmanage.ManagePages()
        page.bot, page.need, page.guild_for = f.bot, MagicMock(return_value={"u": 1, "e": 1}), MagicMock(return_value=f.g)
        page.can_manage = MagicMock(return_value=True)
        data = MagicMock()
        data.get.side_effect = {"csrf": "x", "do": "posts"}.get
        data.getall.side_effect = lambda k, d=(): posts
        req = MagicMock(match_info={"uid": "2"}, post=AsyncMock(return_value=data))
        with patch("cogs.web.csrf_of", return_value="x"), self.assertRaises(web.HTTPFound) as e:
            asyncio.run(page.h_manage(req))
        block = page.manage_block(f.g, {"u": 1, "e": 1}, 2)
        return urllib.parse.unquote(e.exception.location), block

    def test_extra_role(self):
        f = Family(diplomat=6)
        for r in f.by_key.values():
            r.permissions, r.is_default = discord.Permissions.none(), lambda: False
        f.bot.db.gset(GID, "rolex:recruiter", f.by_key["extra"].id)
        t = f.member(2, "member", "extra")
        loc, block = self.save(f, t, ["recruiter"])  # галочка стояла и осталась
        self.assertIn("без изменений", loc)
        self.assertIn('value="recruiter" checked', block)
        loc, block = self.save(f, t, [])
        self.assertEqual([r.name for r in t.roles], ["member"])
        self.assertNotIn('value="recruiter" checked', block)

    def test_one_failure(self):
        f = Family(diplomat=60)  # роль дипломата выше бота
        for r in f.by_key.values():
            r.permissions, r.is_default = discord.Permissions.none(), lambda: False
        for order in (["recruiter", "diplomat"], ["diplomat", "recruiter"]):
            t = f.member(2, "member")
            loc, _ = self.save(f, t, order)
            self.assertIn("подними роль бота", loc)
            self.assertEqual([r.name for r in t.roles], ["member", "recruiter"])


class SmallJoints(unittest.TestCase):
    def test_lawyer_menu_guest(self):
        """стык-8: гость не получает ответ юриста по базе семьи через правый клик."""
        from cogs.context_menus import ContextMenus
        law = MagicMock(answer=AsyncMock(), may_ask=MagicMock(return_value=False))
        cog = ContextMenus.__new__(ContextMenus)
        cog.bot = MagicMock()
        cog.bot.get_cog.return_value = law
        it = MagicMock(response=AsyncMock())
        asyncio.run(cog.m_lawyer(it, MagicMock(content="какой штраф")))
        it.response.send_message.assert_awaited_once_with(GUEST_NO, ephemeral=True)
        law.answer.assert_not_awaited()

    def test_health_empty_base(self):
        """стык-10: семье другого проекта общие правила «России Онлайн» базой не считаются."""
        bot = offline_bot()
        bot.db.gset(GID, "role:leader", 1)
        bot.db.q("INSERT INTO kb_docs(guild_id, title, category, content) VALUES(0,'Общие','rules','текст')")
        g = server(roles=[], channels=[])

        def empty():
            return any("База юриста пустая" in i.text for i in health.check(bot, g))
        self.assertFalse(empty())
        bot.db.gset(GID, "family:project", "majestic")
        self.assertTrue(empty())

    def test_blacklist_when_role_too_high(self):
        """стык-16: роль выше бота — в ЧС внесён, карточка есть, причина названа."""
        from cogs.blacklist import Blacklist
        f = Family()
        f.by_key["member"].position = 60
        boss, m, room = f.member(1, "leader"), f.member(2, "member"), MagicMock(send=AsyncMock())
        f.bot.ch, f.bot.outranks = MagicMock(return_value=room), MagicMock(return_value=True)
        cog = Blacklist.__new__(Blacklist)
        cog.bot = f.bot
        it = MagicMock(user=boss, guild=f.g, response=AsyncMock(), followup=AsyncMock())
        asyncio.run(Blacklist.add.callback(cog, it, "кидок", m))
        self.assertEqual(f.bot.db.one("SELECT COUNT(*) n FROM blacklist")["n"], 1)
        room.send.assert_awaited_once()
        f.bot.log.assert_awaited_once()
        self.assertIn("не исключён", it.followup.send.await_args.args[0])

    def test_anon_author_reply_hidden(self):
        """стык-17: Reply автора анонимного обращения не виден владельцу бота на пульте."""
        db = offline_bot().db
        webdm.ensure(db)
        db.q("INSERT INTO appeal_replies(msg_id, guild_id, appeal_id, ts) VALUES(50,5,1,1)")

        def msg(ref=None, resolved=None, title=None):
            return MagicMock(spec=discord.Message, embeds=[MagicMock(title=title)] if title else [],
                             reference=MagicMock(message_id=ref, resolved=resolved) if ref else None)
        self.assertTrue(webdm.secretly(msg(50), db))
        old = msg(title="✉️ Ответ руководства на твоё обращение №1")  # письмо до появления таблицы
        self.assertTrue(webdm.secretly(msg(51, old), db))
        self.assertFalse(webdm.secretly(msg(52, msg()), db))
        self.assertFalse(webdm.secretly(msg(), db))

    def test_pings(self):
        """стыки 18–20: причина от ИИ, текст напоминания и список людей не зовут роли."""
        from cogs.automation import SCHEMA, Automation
        from cogs.moderation import Moderation
        from core.people import PeopleView
        bot = offline_bot()
        bot.is_family = MagicMock(return_value=True)  # без GUILD_ID и на пустой базе «своим» больше не считается любой сервер
        bot.has, bot.feature = MagicMock(return_value=False), MagicMock(return_value=False)
        bot.ch, bot.log = MagicMock(return_value=None), AsyncMock()
        mod = Moderation.__new__(Moderation)
        mod.bot = bot
        m = MagicMock(content="текст", channel=MagicMock(send=AsyncMock()))
        m.guild, m.author.id, m.channel.id, m.id = server(), 2, 3, 4
        m.author.send = AsyncMock()
        asyncio.run(mod.flag(m, "мат", "medium", "<@&7> смотри", True))
        self.assertTrue(no_roles(m.channel.send.await_args.kwargs["allowed_mentions"]))
        au = Automation.__new__(Automation)
        au.bot = bot
        bot.db.c.executescript(SCHEMA)
        ch, who = MagicMock(send=AsyncMock()), MagicMock(id=2, voice=None)
        g = server()
        g.get_channel.return_value = g.get_channel_or_thread.return_value = ch
        g.get_member.return_value = who
        bot.get_guild, bot.get_cog = MagicMock(return_value=g), MagicMock(return_value=None)
        bot.get_channel = MagicMock(return_value=ch)
        au.remind_later(g, "remind", 1, 3, 2, "<@&7> сбор")
        asyncio.run(au.fire_reminder(bot.db.one("SELECT * FROM reminders")))
        self.assertTrue(no_roles(ch.send.await_args.kwargs["allowed_mentions"]))
        view = MagicMock(ids=[1, 2])
        it = MagicMock(response=AsyncMock())
        asyncio.run(PeopleView.ping(view, it, None))
        self.assertIs(it.response.send_message.await_args.kwargs["allowed_mentions"], ONLY_USERS)


FAM_KEY, GH_KEY = "gsk_" + "a1B2" * 12, "github_pat_" + "Zz9" * 20


class KeysAtRest(unittest.TestCase):
    """В-13: ключи ИИ семей и токен GitHub в базе только зашифрованы; старые открытые шифрует seal_all (когда — П-1, test_fix_w4b)."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "family.db")
        db = DB(self.path)  # база прежней версии: всё открыто
        db.gset(GID, "ai:groq", FAM_KEY)
        db.set("dev:gh_token", GH_KEY)
        db.set("home_guild", "1")
        db.c.close()

    def start(self):
        with patch.object(config, "DB_PATH", self.path), patch.object(config, "GUILD_ID", 0):
            bot = FamilyBot()
        self.addCleanup(bot.db.c.close)
        secret.seal_all(bot.db)
        return bot

    def on_disk(self):
        blob = b""
        for tail in ("", "-wal"):
            if os.path.exists(self.path + tail):
                with open(self.path + tail, "rb") as f:
                    blob += f.read()
        return [k for k in (FAM_KEY, GH_KEY) if k.encode() in blob]

    def test_sealed(self):
        self.assertEqual(self.on_disk(), [FAM_KEY, GH_KEY])
        for _ in range(2):  # второй старт ничего не портит
            bot = self.start()
            self.assertTrue(bot.db.gget(GID, "ai:groq").startswith(secret.PREFIX))
            self.assertTrue(bot.db.get("dev:gh_token").startswith(secret.PREFIX))
            self.assertEqual(self.on_disk(), [])
            self.assertEqual(bot.ai_for(GID).keys["groq"], FAM_KEY)
            jv = MagicMock(bot=bot)
            from cogs.jarvis import Jarvis
            self.assertEqual(Jarvis.whisper_key(jv, GID), FAM_KEY)
            from cogs.devrequests import DevRequests
            dr = DevRequests.__new__(DevRequests)
            dr.bot = bot
            self.assertEqual(dr.gh_conf()[1], GH_KEY)

    def test_no_cipher_key(self):
        with patch.dict(os.environ):
            os.environ.pop("DISCORD_TOKEN", None)
            os.environ.pop("FORUM_SECRET", None)
            with self.assertLogs("family-bot.secret", "WARNING") as log_:
                bot = self.start()
            self.assertNotIn(FAM_KEY, "".join(log_.output))
            self.assertEqual(bot.db.gget(GID, "ai:groq"), FAM_KEY)  # не потеряли
            self.assertEqual(bot.ai_for(GID).keys["groq"], FAM_KEY)
            bot.db.set(secret.SEALED, "1")  # шифрование уже было, а ключ из окружения пропал
            with self.assertLogs("family-bot.secret", "WARNING"):
                secret.write(bot.db, "ai:gemini", "AIza-new", GID)
            self.assertEqual(secret.read(bot.db, "ai:gemini", GID), "AIza-new")

    def test_token_changed(self):
        """Сменили токен бота: ключ не читается — об этом сказано, а шифр не выдаётся за ключ."""
        self.start().db.c.close()
        with patch.dict(os.environ, DISCORD_TOKEN="другой", FORUM_SECRET=""):
            bot = self.start()
            self.assertNotIn("groq", bot.ai_for(GID).keys)
            self.assertTrue(secret.lost(bot.db, "ai:groq", GID))
            bot.db.gset(GID, "role:leader", 1)
            self.assertTrue(any("не читается" in i.text for i in health.check(bot, server(roles=[], channels=[]))))
            said = self.status(bot)
            self.assertIn("введи заново", said)
            self.assertNotIn(secret.PREFIX, said)

    @staticmethod
    def status(bot):
        from cogs.control import Control
        cog = Control.__new__(Control)
        cog.bot = bot
        it = MagicMock(guild=server(), response=AsyncMock())
        it.user.id = it.guild.owner_id = 1
        asyncio.run(Control.ai_status.callback(cog, it))
        return it.response.send_message.await_args.args[0]

    def test_entered_in_discord(self):
        from cogs.control import KeyModal
        from cogs.errorwatch import TokenModal
        from core.ai import AI
        bot = self.start()
        key = "gsk_" + "n3W9" * 12

        async def go():
            modal = KeyModal(bot)
            modal.groq._value, modal.gemini._value, modal.claude._value = key, "", ""
            it = MagicMock(guild=server(), response=AsyncMock(), followup=AsyncMock())
            with patch.object(AI, "probe", AsyncMock(return_value=None)):
                await modal.on_submit(it)
            self.assertNotIn(key, str(it.followup.send.await_args))
            tok = TokenModal(MagicMock(bot=bot, gh_check=AsyncMock(return_value=(True, "public"))))
            tok.token._value, tok.repo._value = GH_KEY + "2", "o/r"
            await tok.on_submit(it)
        asyncio.run(go())
        self.assertTrue(bot.db.gget(GID, "ai:groq").startswith(secret.PREFIX))
        self.assertEqual(bot.ai_for(GID).keys["groq"], key)
        self.assertEqual(secret.read(bot.db, "dev:gh_token"), GH_KEY + "2")
        self.assertTrue(bot.db.get("dev:gh_token").startswith(secret.PREFIX))
        said = self.status(bot)
        self.assertIn("(свой)", said)
        self.assertNotIn(key, said)


OLD_SCHEDULED = """CREATE TABLE scheduled(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, author_id INTEGER,
    title TEXT, text TEXT, ping_all INTEGER DEFAULT 0, voice INTEGER DEFAULT 0, run_at INTEGER NOT NULL,
    status TEXT DEFAULT 'wait', created INTEGER, image TEXT);
    INSERT INTO scheduled(guild_id, author_id, title, text, ping_all, run_at) VALUES(5, 1, 'Старое', 'текст', 0, 1)"""


class SiteSchedule(unittest.TestCase):
    """В-43: запланированное с сайта выходит точно таким же, как «Сейчас»."""

    def setUp(self):
        from cogs.automation import Automation
        from cogs.web import Web
        self.bot = bot = offline_bot()
        bot.db.c.executescript(OLD_SCHEDULED)  # таблица прежней версии с ждущим объявлением
        self.role = MagicMock(id=7, mention="<@&7>")
        self.news, self.other = (self.channel(i, n) for i, n in ((70, "новости"), (71, "сборы")))
        self.g = server(roles=[self.role])
        self.g.get_role.side_effect = {7: self.role}.get
        self.g.get_channel.side_effect = {70: self.news, 71: self.other}.get
        self.g.get_member.return_value = None
        bot.ch = MagicMock(side_effect=lambda g, k: self.news if k == "news" else None)
        bot.role = MagicMock(side_effect=lambda g, k: self.role if k == "n_news" else None)
        bot.get_guild, bot.is_family = MagicMock(return_value=self.g), MagicMock(return_value=True)
        bot.log, bot.get_cog = AsyncMock(), MagicMock(return_value=None)
        bot.spawn = lambda coro, name=None: coro.close()
        self.web = Web.__new__(Web)
        self.web.bot, self.web.announce = bot, AsyncMock()
        self.au = Automation.__new__(Automation)
        self.au.bot = bot

    @staticmethod
    def channel(cid, name):
        c = MagicMock(id=cid, send=AsyncMock())
        c.name = name
        c.permissions_for.return_value = discord.Permissions.all()
        return c

    def form(self, **kw):
        from aiohttp import web
        at = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))) + dt.timedelta(hours=1)
        data = {"title": "Сбор", "text": "Ж" * 3990 + "КОНЕЦ", "channel": "71", "color": "#ff0000", "ping": "7",
                "image": "https://x.example/y.png", "when_kind": "later", "at": at.strftime("%Y-%m-%dT%H:%M"), **kw}
        try:
            return urllib.parse.unquote(asyncio.run(self.web.send_form(self.g, {"u": 1}, data, "/x?")))
        except web.HTTPFound as e:
            return urllib.parse.unquote(e.location)

    def fire(self):
        self.bot.db.q("UPDATE scheduled SET run_at=? WHERE status='wait'", int(time.time()) - 1)
        from cogs.automation import SCHEMA
        self.bot.db.c.executescript(SCHEMA)
        asyncio.run(self.au.sched_loop.coro(self.au))

    @staticmethod
    def seen(ch):
        """Что увидит Discord: текст, карточка, упоминания."""
        kw = ch.send.await_args.kwargs
        return kw["content"], kw["embed"].to_dict(), kw["allowed_mentions"].to_dict()

    def test_same_as_now(self):
        self.bot.db.q("DELETE FROM scheduled")
        for ping in ("7", "here", "everyone", ""):
            with self.subTest(ping):
                self.assertIn("Отправлено", self.form(when_kind="now", ping=ping))
                now = self.seen(self.other)
                self.other.send.reset_mock()
                self.assertIn("Запланировано в #сборы", self.form(ping=ping))
                self.other.send.assert_not_awaited()
                self.fire()
                self.assertEqual(self.seen(self.other), now)
                self.assertTrue(now[1]["description"].endswith("КОНЕЦ"))
                self.assertEqual((now[1]["color"], now[1]["image"]["url"]), (0xff0000, "https://x.example/y.png"))
        self.assertEqual((now[0], now[2].get("parse")), (None, []))  # «Без пинга» — никого
        self.news.send.assert_not_awaited()

    def test_uploaded_picture(self):
        from core import uploads
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
        with tempfile.TemporaryDirectory() as d, patch.object(uploads, "DIR", pathlib.Path(d)):
            self.assertIn("Запланировано", self.form(imagefile=MagicMock(file=io.BytesIO(png))))
            self.bot.db.q("DELETE FROM scheduled WHERE title='Старое'")
            self.fire()
        kw = self.other.send.await_args.kwargs
        self.assertEqual(kw["file"].fp.read(), png)
        self.assertEqual(kw["embed"].image.url, "attachment://" + kw["file"].filename)

    def test_old_row_as_before(self):
        self.form()  # колонки добавились, старая строка на месте
        self.bot.db.q("DELETE FROM scheduled WHERE title<>'Старое'")
        self.fire()
        text, embed, _ = self.seen(self.news)
        self.assertEqual((text, embed["title"]), ("<@&7>", "📢 Старое"))

    def test_refused_at_once(self):
        """О том, что помешает в назначенный час, говорим сразу — и в очередь не ставим."""
        self.other.permissions_for.return_value = discord.Permissions(view_channel=True)
        self.assertIn("err=Бот не может писать в #сборы", self.form())
        self.assertIn("err=Канал не найден", self.form(channel="999"))
        self.bot.ch.side_effect = lambda g, k: None
        self.assertIn("err=Канал не найден", self.form(channel=""))
        self.bot.feature = MagicMock(side_effect=lambda g, k: k != "auto:schedule")
        self.assertIn("err=Отложенные объявления у семьи выключены", self.form(channel="70"))
        self.assertEqual(self.bot.db.one("SELECT COUNT(*) n FROM scheduled")["n"], 1)

    def test_channel_gone(self):
        self.form()
        self.bot.db.q("DELETE FROM scheduled WHERE title='Старое'")
        self.g.get_channel.side_effect = lambda i: None
        self.fire()
        self.assertEqual(self.bot.db.one("SELECT status FROM scheduled")["status"], "fail")
        self.bot.log.assert_awaited_once()


class ErrorIssues(unittest.IsolatedAsyncioTestCase):
    """В-58: ошибка с живого бота доходит до задачи GitHub — и в первый раз, и после закрытия, и после отказа."""

    async def asyncSetUp(self):
        import importlib
        self.E = importlib.import_module("cogs.errorwatch")
        self.db = DB(":memory:")
        self.db.set("dev:user", 1)
        self.db.set("dev:gh_token", "t")
        self.dev = MagicMock(send=AsyncMock())
        self.issues, self.calls, self.refuse = {}, [], None
        self.cog = self.make()
        self.ver = "1"

    def make(self):
        bot = MagicMock(db=self.db, wait_until_ready=asyncio.Event().wait)
        bot.get_user.return_value = self.dev
        cog = self.E.ErrorWatch(bot)
        self.addCleanup(cog.cog_unload)
        cog.gh, cog.version = self.gh, lambda: self.ver
        return cog

    async def gh(self, method, path, token, payload=None):
        """Маленький GitHub: задачи в памяти."""
        self.calls.append((method, path))
        if self.refuse:
            return self.refuse, {}
        num = int(path.split("/issues/")[1].split("/")[0]) if "/issues/" in path else None
        if method == "POST" and num is None:
            self.issues[len(self.issues) + 5] = {"state": "open", "closed_at": None}
            return 201, {"number": len(self.issues) + 4}
        if num not in self.issues:
            return 404, {}
        if method == "PATCH":
            self.issues[num].update(payload)
        return 201 if method == "POST" else 200, self.issues[num]

    async def boom(self, ago=0):
        """Та самая ошибка ночи: кнопка панели → /продать → 400 (50035)."""
        try:
            raise discord.HTTPException(MagicMock(status=400, reason="Bad Request"), {"code": 50035, "message": "type"})
        except discord.HTTPException:
            import sys
            r = logging.LogRecord("family-bot.hub", logging.ERROR, H.__file__, 5, "Панель: /%s упала", ("продать",),
                                  sys.exc_info())
        r.created -= ago
        self.cog.collector.emit(r)
        await self.cog.report()

    def later(self, sec=7200):
        """Прошло время: сдвигаем в прошлое всё, что записано."""
        self.db.q("UPDATE bot_errors SET last_ts=last_ts-?, checked=checked-?", sec, sec)

    def close(self, num, ago):
        at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=ago)
        self.issues[num] = {"state": "closed", "closed_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")}

    async def test_first_time(self):
        await self.boom()
        self.assertEqual(list(self.issues), [5])

    async def test_back_after_close(self):
        await self.boom()
        self.later()
        self.close(5, 3600)
        self.ver = "2"  # бот обновили — а ошибка вернулась
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "open")
        self.assertIn(("POST", "/repos/mousetilt/family-discord-bot/issues/5/comments"), self.calls)
        self.assertIn("повторилась после закрытия", self.dev.send.await_args.kwargs["embed"].description)
        n = len(self.calls)
        await self.boom()  # тут же ещё раз — задача открыта, GitHub не дёргаем
        self.assertEqual(len(self.calls), n)

    async def test_fix_not_delivered_yet(self):
        """Задачу закрыл коммит, а бот ещё на старой версии — это не возврат ошибки."""
        await self.boom()
        self.later()
        self.close(5, 3600)
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "closed")
        self.later()
        self.close(5, 2 * 86400)
        await self.boom()
        self.assertEqual(self.issues[5]["state"], "open")

    async def test_deleted_issue(self):
        await self.boom()
        self.later()
        self.issues = {9: {}}
        await self.boom()
        self.assertEqual(self.db.one("SELECT issue FROM bot_errors")["issue"], 6)

    async def test_refused_token(self):
        self.refuse = 401
        await self.boom()
        await self.boom()
        await self.cog.report()
        told = [c.args[0] for c in self.dev.send.await_args_list if c.args]
        self.assertEqual(len(told), 1)  # один раз
        self.assertIn("токен просрочен", told[0])
        self.refuse = None  # токен обновили — ошибка не потерялась
        await self.cog.report()
        self.assertEqual(self.db.one("SELECT issue FROM bot_errors")["issue"], 5)
        self.assertFalse(self.db.get("dev:gh_fail"))

    async def test_no_github(self):
        """Без GitHub задачи не копятся: подключили позже — старое не сыплется, повтор — заводится."""
        self.db.set("dev:gh_token", "")
        await self.boom()
        self.db.set("dev:gh_token", "t")
        await self.cog.report()
        self.assertEqual(self.issues, {})
        self.later()
        await self.boom()
        self.assertEqual(list(self.issues), [5])

    async def test_old_base_is_quiet(self):
        """База прежней версии: давно исправленные ошибки после обновления не открываются заново."""
        self.cog.cog_unload()
        self.db.c.executescript("DROP TABLE bot_errors; CREATE TABLE bot_errors(sig TEXT PRIMARY KEY, title TEXT, sample "
                                "TEXT, count INTEGER DEFAULT 1, first_ts INTEGER, last_ts INTEGER, reported INTEGER "
                                "DEFAULT 0, issue INTEGER, version TEXT, pub TEXT);"
                                "INSERT INTO bot_errors VALUES('a','A','',1,1,500,1,7,'0','A');"
                                "INSERT INTO bot_errors VALUES('b','B','',1,1,500,1,NULL,'0','B');")
        self.cog = self.make()
        await self.cog.report()
        self.assertEqual(self.calls, [])

    async def test_restart_keeps_error(self):
        """Перезапуск раньше отчёта: ошибка уже в базе."""
        self.cog.collector.queue.append((("s", "Заголовок", "текст"), 100, "Заголовок"))
        await self.cog.flush_loop.coro(self.cog)
        self.assertEqual(self.db.one("SELECT title FROM bot_errors")["title"], "Заголовок")


if __name__ == "__main__":
    unittest.main()
