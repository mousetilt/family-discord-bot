# -*- coding: utf-8 -*-
"""Исправления после ревью (волна 3a): роли с властью, время сбора, премия, приём заявок, проект семьи. Без сети."""
import asyncio
import datetime as dt
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

import discord  # noqa: E402

from core import layout  # noqa: E402
from cogs import web as w  # noqa: E402
from tests.test_fix_d1 import LEAD, OWNER, DeputyCase, SiteCase, discord_inter, make_role, said  # noqa: E402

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

    async def test_no_leader_hint(self):
        """Р-11: подсказка не ставит заместителю уровень «Глава», а чужой «Глава» в форме не губит остальное."""
        self.fun.name = "Глава отдела кадров"
        self.login(OWNER)
        self.assertIn('data-sug="leader"', await (await self.c.get("/g/5?tab=roles")).text())  # владельцу — как раньше
        self.csrf = self.login(LEAD)
        page = await (await self.c.get("/g/5?tab=roles")).text()
        self.assertNotIn('data-sug="leader"', page)
        self.assertEqual(page.count('<option value="leader"'), 1)  # только у роли, которая уже Глава
        self.assertIn('value="hr_head" data-sugacc', page)  # подсказка про кадры осталась
        nxt = "/g/5?tab=setup&step=channels"
        loc = await self.post("/g/5/rolemap", **{"rids": "700,701,703", "lv:700": "leader", "lv:703": "leader",
                                                 "ac:703": "hr_head", "lv:701": "senior", "next": nxt})
        self.assertTrue(loc.startswith(nxt), loc)  # из мастера не выбрасывает
        self.assertIn("Глава", loc.split("err=")[1])
        self.assertEqual(self.bound("leader", "hr_head", "senior"), {"leader": "700", "hr_head": "703", "senior": "701"})


class TakeWideRole(DeputyCase):
    """Р-16: роль с правами шире своих заместитель с сайта не выдаёт, но забрать может."""

    async def save(self, **data):
        self.member.add_roles.reset_mock()
        self.member.remove_roles.reset_mock()
        await self.post(f"/g/5/manage/{LEAD}", do="roles", **data)
        return ([r.name for c in self.member.add_roles.await_args_list for r in c.args],
                [r.name for c in self.member.remove_roles.await_args_list for r in c.args])

    async def card(self):
        return await (await self.c.get(f"/g/5?tab=stats&u={LEAD}")).text()

    async def test_take_not_give(self):
        self.bot.log = AsyncMock()
        self.assertNotIn("Модер", await self.card())
        self.assertEqual(await self.save(role="704", shown="703"), ([], []))
        self.member.roles = [self.dep, self.mod, self.fun]
        page = await self.card()
        self.assertIn('value="704" checked', page)
        self.assertIn("только снять", page)
        self.assertIn('name="shown" value="704,703"', page)
        self.assertEqual(await self.save(role="703", shown="704,703"), ([], ["Модер"]))
        self.assertEqual(await self.save(role="703", shown="703"), ([], []))  # выдали, пока форма была открыта
        self.assertEqual(await self.save(role="703"), ([], []))  # форма, открытая до обновления бота


class SiteUrlNotice(SiteCase):
    """Р-15: сайт на своём адресе — владельцу бота об этом один раз пишут."""

    async def test_told_once(self):
        users = {OWNER: MagicMock(send=AsyncMock())}
        self.bot.get_user.side_effect = users.get
        await self.cog.on_ready()
        self.db.set("web:url", w.DEFAULT_URL)
        await self.cog.on_ready()
        users[OWNER].send.assert_not_awaited()  # адрес стандартный — молчим
        self.db.set("web:url", "https://old.example")
        users[OWNER].send.side_effect = discord.Forbidden(MagicMock(status=403, reason="x"), "личка закрыта")
        await self.cog.on_ready()
        users[OWNER].send.side_effect = None
        for _ in range(2):
            await self.cog.on_ready()
        self.assertEqual(users[OWNER].send.await_count, 2)  # не дошло — повторили, дошло — больше не пишем
        self.assertIn("https://old.example", users[OWNER].send.await_args.args[0])
        await w.Web.site_cmd.callback(self.cog, discord_inter(OWNER, self.g), "https://mine.example")
        users[OWNER].send.reset_mock()
        await self.cog.on_ready()
        users[OWNER].send.assert_not_awaited()  # сменил сам — уже знает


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
        inter = MagicMock(user=m, client=f.bot, guild=f.g, followup=AsyncMock(),
                          response=AsyncMock(is_done=MagicMock(return_value=False)))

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


class GatherCard(unittest.TestCase):
    """Карточка сбора: Р-3 — канал сборов сменили, Р-13 — чистка прошедшего сбора «сейчас»."""

    def setUp(self):
        from tests.test_fix_d2 import GatherCancel
        self.c = GatherCancel()
        self.c.setUp()
        self.db = self.c.f.bot.db

    def patch_data(self, hours_ago=0, drop=(), **kw):
        d = self.c.data()
        d.update(kw)
        for k in drop:
            d.pop(k, None)
        self.db.q("UPDATE events SET data=?, created_at=?", json.dumps(d),
                  (discord.utils.utcnow() - dt.timedelta(hours=hours_ago)).isoformat())

    def tick(self, hours):
        with patch.object(self.c.gm, "now", lambda: discord.utils.utcnow() + dt.timedelta(hours=hours)):
            asyncio.run(type(self.c.cog).tick.coro(self.c.cog))
        self.c.finish()

    def move_channel(self):
        """Каналом сборов назначили другой: карточки там нет."""
        gone = discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")
        new = MagicMock(id=41)
        new.get_partial_message.return_value = MagicMock(id=50, fetch=AsyncMock(side_effect=gone), edit=AsyncMock(),
                                                         reply=AsyncMock(side_effect=gone))
        self.c.f.bot.ch = MagicMock(side_effect=lambda g, k: new if k == "gather" else None)

    def test_channel_changed(self):
        self.move_channel()
        self.tick(1.2)
        self.assertIsNone(self.c.data().get("checked"))
        self.c.ds.delete.assert_not_awaited()
        self.assertIn("Через час", self.c.a.send.await_args.args[0])
        self.tick(1.9)
        self.c.card.reply.assert_awaited_once()  # напоминание — под настоящей карточкой, в прежнем канале
        asyncio.run(self.c.cog.cancel(self.c.f.g, 50, self.c.author))
        self.assertIn("ОТМЕНЁН", self.c.card.edit.await_args.kwargs["embed"].title)

    def test_old_row_without_channel(self):
        self.move_channel()
        self.patch_data(drop=["ch"])
        self.tick(1.2)
        self.assertIsNone(self.c.data().get("checked"))
        self.c.ds.delete.assert_not_awaited()
        self.assertNotIn("отмен", self.c.a.send.await_args.args[0])

    def told(self, by=None, **kw):
        """Карточку удалили (или отменили кнопкой) → ушло ли записавшемуся ЛС."""
        self.setUp()
        self.patch_data(drop=["event_id"], ts=None, **kw)
        asyncio.run(self.c.cog.cancel(self.c.f.g, 50, by, deleted=by is None))
        self.c.finish()
        return self.c.a.send.await_count > 0

    def test_no_time(self):
        self.assertFalse(self.told(when="сейчас", hours_ago=10))
        self.assertTrue(self.told(when="прямо сейчас", hours_ago=0.5))
        self.assertFalse(self.told(when="как соберёмся", hours_ago=3))
        self.assertTrue(self.told(self.c.author, when="как соберёмся", hours_ago=3))
        self.assertFalse(self.told(self.c.author, when="сейчас", hours_ago=10))


class BonusAfterFailure(unittest.TestCase):
    """Р-7: окно премии сорвалось до выплаты — премию можно выдать заново; деньги уже ушли — нельзя."""

    def setUp(self):
        from tests.test_fix_d2 import GatherBonus
        self.b = GatherBonus()
        self.b.setUp()

    async def broken(self, **where):
        from cogs.gatherings import BonusModal
        modal = BonusModal(50)
        modal.amount._value = "10к"
        inter = MagicMock(user=self.b.boss, guild=self.b.f.g, client=self.b.f.bot, response=AsyncMock(),
                          followup=AsyncMock())
        for name, err in where.items():
            getattr(inter.response, name).side_effect = err
        with self.assertRaises(discord.HTTPException):
            await modal.on_submit(inter)

    def test_defer_failed(self):
        async def go():
            await self.broken(defer=discord.NotFound(MagicMock(status=404, reason="x"), "Unknown interaction"))
            return await self.b.press(self.b.boss)
        self.assertIn("Выплачено", asyncio.run(go()))
        self.assertEqual(self.b.paid(), 2)

    def test_failed_after_payment(self):
        self.b.tr.journal.side_effect = discord.HTTPException(MagicMock(status=500, reason="x"), "журнал")

        async def go():
            await self.broken()
            return await self.b.press(self.b.boss)
        self.assertIn("уже", asyncio.run(go()))
        self.assertEqual(self.b.paid(), 2)


class ReplyToPicture(unittest.TestCase):
    """Р-8: ответ на сообщение с картинкой, ИИ без зрения — дело делаем, а содержимое картинки не выдумываем."""

    def ask(self, text, vision=False):
        from tests.test_fix_d2 import Pictures
        p = Pictures()
        msg = MagicMock(spec=discord.Message, embeds=[], id=77, attachments=[
            MagicMock(content_type="image/png", size=10, read=AsyncMock(return_value=b"x"))])
        return p.go(text, vision, attach=False, reference=MagicMock(message_id=77, resolved=msg)), p.prompt

    def test_requests_done(self):
        for text in ("нарисуй ещё одну картинку, только с котом", "классная картинка, спасибо", "есть что здесь поесть?",
                     "найди в чате, кто скидывал фото машины вчера", "напомни через 10 минут скинуть скрин",
                     "нарисуй то же, что на картинке, но ночью"):
            for vision in (False, True):  # нет зрения · зрение есть, но картинка не разобралась
                said, prompt = self.ask(text, vision)
                self.assertIn("Отвечаю", said, text)
                self.assertIn("НЕ ВИДИШЬ", prompt or "", text)

    def test_content_not_invented(self):
        for text in ("что на скрине?", "Швейцар, что на картинке", "кто на этом фото?", "разбери", "разбери скрин и скажи, кто прав",
                     "прочитай, пожалуйста", "что здесь написано?", "сколько денег на скрине?", "опиши картинку"):
            said, prompt = self.ask(text)
            self.assertIn("перескажи", said, text)
            self.assertIsNone(prompt, text)


class AcceptWithoutNewbie(unittest.TestCase):
    """Р-9: у семьи нет ранга «Новичок» — заявки принимаются сразу в члены семьи."""

    def accept(self, **off):
        from cogs.applications import Applications
        from tests.test_fix_d2 import GID, Family
        f = Family()
        f.bot.ch = MagicMock(return_value=None)
        f.bot.get_cog = MagicMock(return_value=None)
        for k in off:
            f.bot.db.gset(GID, f"roleoff:{k}", 1)
        cog = object.__new__(Applications)
        cog.bot, cog.stat, cog.refresh_panel, cog.to_archive = f.bot, MagicMock(), MagicMock(), MagicMock()
        m = f.member(2, "guest")
        ok, text = asyncio.run(cog.manual_accept(f.g, f.member(1, "leader"), m, "Тест", "77"))
        return ok, text, [r.name for r in m.roles]

    def test_ranks(self):
        self.assertEqual(self.accept()[2], ["newbie"])
        ok, _, roles = self.accept(newbie=1)
        self.assertEqual((ok, roles), (True, ["member"]))
        ok, text, roles = self.accept(newbie=1, member=1)
        self.assertEqual((ok, roles), (False, ["guest"]))
        self.assertIn("члена семьи не выдалась", text)


class BuildAndOffRoles(unittest.TestCase):
    """Р-10: сборка не берёт роль, отмеченную «не нужна», а взятую — действительно видит."""

    def build(self, db, own):
        from tests.test_layout import Build, ss  # тот же модуль, что у сборки: другие тесты могли его перезагрузить
        said, real = [], ss.build_server

        async def spy(bot, guild, progress):
            guild.roles = list(own.values())

            async def tell(text):
                said.append(text)
            return await real(bot, guild, tell)
        with patch.object(ss, "build_server", spy):
            made = Build().run_build(db, own=own)[0]
        return made, "\n".join(said)

    def test_off_role_not_taken_by_name(self):
        from core import config
        from core.db import DB
        db, name = DB(":memory:"), config.ROLE_NAMES["newbie"]
        db.gset(5, "roleoff:newbie", 1)  # роль удалили на сервере, потом создали руками с тем же названием
        own = {7777: make_role(7777, name, 1)}
        made, said = self.build(db, own)
        self.assertNotIn(name, made)
        self.assertEqual((db.gget(5, "role:newbie"), db.gget(5, "roleoff:newbie")), (None, "1"))
        own[7777].edit.assert_not_called()
        self.assertIn("не использую: " + name, said)
        self.assertIn("Роли (20)", said)

    def test_taken_role_is_seen(self):
        from core import config
        from core.db import DB
        db = DB(":memory:")
        db.gset(5, "role:newbie", 7777)  # след прежней сборки: привязана, но «не нужна»
        db.gset(5, "roleoff:newbie", 1)
        own = {7777: make_role(7777, config.ROLE_NAMES["newbie"], 1)}
        self.build(db, own)
        self.assertEqual((db.gget(5, "role:newbie"), db.gget(5, "roleoff:newbie")), ("7777", None))
        self.assertIsNone(db.gget(5, "rolemap:newbie"))


class ProjectAsked(unittest.TestCase):
    """Р-12, Р-17: проект перестал считаться «Россией Онлайн» — семье один раз говорим, что проверить."""

    def test_once(self):
        from cogs.families import Families
        from core.db import DB
        db, ch = DB(":memory:"), MagicMock(send=AsyncMock())
        bot = MagicMock(db=db)
        bot.is_family.return_value = True
        bot.guilds = [MagicMock(id=i, guild=None, guild_id=i) for i in (5, 6, 7, 8)]
        for g, p in zip(bot.guilds, ("Россия", "GTA Россия Онлайн", "Radmir", "Black Russia"), strict=True):
            db.gset(g.id, "family:project", p)
        where = {5: None, 8: ch}
        bot.ch.side_effect = lambda g, k: where.get(g.id) if k == "botcmd" else None
        cog = object.__new__(Families)
        cog.bot = bot
        asyncio.run(cog.on_ready())
        self.assertEqual(ch.send.await_count, 1)
        self.assertIn("Black Russia", ch.send.await_args.args[0])
        where[5] = ch  # канала бот-команд не было — спросили при следующем запуске
        for _ in range(2):
            asyncio.run(cog.on_ready())
        self.assertEqual(ch.send.await_count, 2)
        self.assertIn("/семья профиль", ch.send.await_args.args[0])


class PanelRoleError(unittest.TestCase):
    """Р-14: роль выше бота — настройка сервера: человеку причина, разработчику — ничего."""

    def press(self, err):
        from cogs import hub
        cmd = MagicMock(qualified_name="ранг", callback=AsyncMock(side_effect=err))
        inter = MagicMock(response=AsyncMock(), followup=AsyncMock())
        inter.response.is_done = MagicMock(return_value=True)
        with patch.object(hub, "can_run", AsyncMock(return_value=True)), self.assertLogs("family-bot.hub") as logs:
            asyncio.run(hub.execute(MagicMock(), inter, cmd, {}))
        return inter.followup.send.await_args.args[0], [r.levelname for r in logs.records]

    def test_levels(self):
        from core.botcore import RoleError
        text, levels = self.press(RoleError("роль «Совет» боту не подчиняется"))
        self.assertEqual((text, set(levels)), ("❌ роль «Совет» боту не подчиняется", {"INFO"}))
        self.assertIn("ERROR", self.press(ValueError("сбой"))[1])


if __name__ == "__main__":
    unittest.main()
