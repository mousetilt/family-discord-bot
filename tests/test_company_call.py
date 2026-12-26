# -*- coding: utf-8 -*-
"""Роль «📋 Контракты» и оповещение «контракты снова можно брать» (cogs/companycall). Без сети."""
import json
import sys
import unittest
from unittest.mock import AsyncMock, patch

import discord

from cogs import control
from core import company as co
from core import config, family, health, layout, livepanel, privacy
from tests import discord_stand
from tests.test_company import extra
from tests.discord_stand import CHAT, GID, LOGS, ROLES, Stand, fail, ow

ANN, BOB, LEAD, GUEST, BOARD, BELL = 1, 2, 3, 4, 700, 701  # BOARD — канал компании, BELL — «уведомления»
T = 1_798_200_000  # 25.12.2026, 15:00 по Москве
H = 3600


class Case(unittest.IsolatedAsyncioTestCase):
    HOME = ON = True
    CROWD = 0       # сколько ещё людей в семье
    PERMS = None

    async def asyncSetUp(self):
        for box in (livepanel._seen, livepanel._wait, livepanel._reg):
            box.clear()
        s = self.s = Stand(self.PERMS)
        s.channels[BOARD] = s.channel(BOARD, 0, "🏢・компания")
        s.channels[BELL] = s.channel(BELL, 0, "🎭・уведомления")
        s.person(ANN, "Аня")
        s.person(BOB, "Боб")
        s.person(LEAD, "Советник", ["leader"])
        s.person(GUEST, "Прохожий", [])
        for i in range(self.CROWD):
            s.person(1000 + i, f"Боец {i}")
        await s.start()
        self.addAsyncCleanup(s.stop)
        self.bot, self.g, self.db = s.bot, s.guild, s.bot.db
        self.at = T
        co.ensure(self.db)
        self.db.gset(GID, "ch:company", BOARD)
        self.db.gset(GID, "ch:selfroles", BELL)
        if not self.HOME:
            self.db.set("home_guild", 12345)
            self.bot.families.add(GID)
        if self.ON:
            family.set_module(self.db, GID, "company", True)
        await self.load()

    async def load(self):
        await self.bot.load_extension("cogs.companycall")
        self.mod, self.cog = sys.modules["cogs.companycall"], self.bot.get_cog("CompanyCall")
        self.mod.PAUSE = 0
        self.mod.now = lambda: int(self.at)

    async def reload(self):
        """Бота перезапустили."""
        await self.bot.unload_extension("cogs.companycall")
        await self.load()

    async def tick(self, at=None):
        self.at = self.at if at is None else at
        await self.cog.loop.coro(self.cog)
        await self.s.settle()

    def done(self, key="fish", at=None, uid=ANN, again=False):
        at = self.at if at is None else at
        return extra(self.db, GID, key, uid, at) if again else co.done(self.db, GID, key, uid, now=at)["id"]

    def said(self):
        return [b for b, _ in self.s.sent("POST", f"/channels/{CHAT}/messages")]

    def shown(self):
        return [m for m in self.s.messages.values() if m["channel_id"] == str(CHAT)]

    def logged(self, word):
        return [b for b, _ in self.s.sent("POST", f"/channels/{LOGS}/messages") if word in json.dumps(b, ensure_ascii=False)]

    def role(self):
        return self.bot.role(self.g, "n_contracts")

    def wear(self):
        """Кто носит роль."""
        return {m.id for m in self.role().members}

    def switch(self, uid, on):
        """Роль человека поменяли помимо бота."""
        (self.s.r_give_role if on else self.s.r_take_role)(GID, uid, self.role().id, None)


class Role(Case):
    async def test_created_and_given_to_family(self):
        await self.tick()
        r = self.role()
        self.assertEqual((r.name, r.permissions.value, r.mentionable), ("📋 Контракты", 0, True))
        self.assertLess(r, self.g.me.top_role)
        self.assertEqual(self.wear(), {ANN, BOB, LEAD})
        n = len(self.s.log)
        await self.tick()
        self.assertEqual(self.s.log[n:], [])  # второй раз — тишина
        self.assertEqual(len(self.logged("Создал роль")), 1)

    async def test_taken_off_is_not_given_again(self):
        await self.tick()
        self.switch(ANN, False)
        await self.tick()
        await self.reload()
        await self.tick()
        self.assertEqual(self.wear(), {BOB, LEAD})
        self.s.leave_server(ANN)  # ушёл и вернулся — всё равно не навязываем
        await self.tick()
        self.s.person(ANN, "Аня")
        await self.tick()
        self.assertNotIn(ANN, self.wear())
        self.switch(ANN, True)  # вернула сама — снова как все
        await self.tick()
        self.assertEqual(self.db.one("SELECT role_id FROM company_role WHERE user_id=?", ANN)["role_id"], self.role().id)

    async def test_newcomer_and_leaver(self):
        await self.tick()
        self.s.r_give_role(GID, GUEST, ROLES["member"], None)
        await self.tick()
        self.assertIn(GUEST, self.wear())
        self.s.r_take_role(GID, GUEST, ROLES["member"], None)  # исключили
        await self.tick()
        self.assertNotIn(GUEST, self.wear())
        self.s.r_give_role(GID, GUEST, ROLES["member"], None)  # приняли снова: сам он её не снимал
        await self.tick()
        self.assertIn(GUEST, self.wear())
        self.s.leave_server(BOB)
        await self.tick()
        self.assertIsNone(self.db.one("SELECT 1 FROM company_role WHERE user_id=?", BOB))
        self.s.person(BOB, "Боб")
        await self.tick()
        self.assertIn(BOB, self.wear())

    async def test_guest_subscribed_himself(self):
        await self.tick()
        self.switch(GUEST, True)
        await self.tick()
        self.assertIn(GUEST, self.wear())  # подписался кнопкой сам — его дело

    async def test_deleted_by_hand_is_not_forced(self):
        await self.bot.load_extension("cogs.server_setup")
        await self.tick()
        self.s.r_role(GID, self.role().id, None)
        await self.s.settle()
        self.assertTrue(layout.role_off(self.db, GID, "n_contracts"))
        await self.tick()
        self.assertIsNone(self.role())
        self.assertEqual(len(self.s.sent("POST", "/roles")), 1)
        self.db.gdel(GID, "roleoff:n_contracts")  # удалили, пока бот лежал: пометки нет, но создавали мы её уже раз
        await self.tick()
        self.assertEqual(len(self.s.sent("POST", "/roles")), 1)
        self.done()
        await self.tick()
        await self.tick(T + 8 * H)
        self.assertNotIn("<@&", self.said()[-1]["content"])  # роли нет — говорим без неё

    async def test_new_role_goes_to_those_who_kept_the_old_one(self):
        await self.tick()
        self.switch(ANN, False)
        await self.tick()
        self.s.r_role(GID, self.role().id, None)
        self.db.gdel(GID, "auto:role:n_contracts")  # «Собрать сервер» вернул роль
        await self.tick()
        self.assertEqual(self.wear(), {BOB, LEAD})

    async def test_own_roles_only(self):
        self.db.gset(GID, "build:roles", "bind")
        await self.tick()
        self.assertIsNone(self.role())

    async def test_role_with_power_is_not_given(self):
        self.s.r_role(GID, None, {"name": "📋 Контракты", "permissions": str(discord.Permissions(administrator=True).value)})
        await self.tick()
        await self.tick()
        self.assertEqual(self.wear(), set())
        self.assertEqual(len(self.logged("власть")), 1)

    async def test_role_above_bot(self):
        self.s.roles.append({"id": "900", "name": "📋 Контракты", "permissions": "0", "position": 9})
        self.s.event("guild_role_create", {"guild_id": str(GID), "role": self.s.roles[-1]})
        await self.tick()
        self.assertEqual(self.s.sent("PUT", "/roles/900"), [])
        self.assertEqual(len(self.logged("подними роль бота")), 1)

    async def test_refused_by_discord(self):
        self.s.broken[("POST", "/roles")] = fail(403, 50013)
        await self.tick()
        await self.tick()
        self.assertEqual(len(self.s.sent("POST", "/roles")), 1)  # не стучимся каждую минуту
        self.assertEqual(len(self.logged("Управлять ролями")), 1)
        await self.reload()
        await self.tick()
        self.assertEqual(len(self.logged("Управлять ролями")), 1)  # и после перезапуска не повторяемся
        self.s.broken.clear()
        self.cog.later.clear()
        await self.tick()
        self.assertEqual(self.wear(), {ANN, BOB, LEAD})

    async def test_giving_refused(self):
        self.s.broken[("PUT", "/members/")] = fail(403, 50013)
        await self.tick()
        await self.tick()
        self.assertEqual((len(self.s.sent("PUT", "/members/")), len(self.logged("не выдать"))), (1, 1))
        self.s.broken.clear()
        self.cog.later.clear()
        await self.tick()
        self.assertEqual(self.wear(), {ANN, BOB, LEAD})

    async def test_erase(self):
        await self.tick()
        privacy.erase(self.db, ANN)
        self.assertIsNone(self.db.one("SELECT 1 FROM company_role WHERE user_id=?", ANN))

    async def test_button_on_the_board(self):
        """Кнопка появляется на готовой панели сама; снял кнопкой — больше не выдаём; выключили — кнопки нет."""
        await self.bot.load_extension("cogs.server_setup")
        setup = self.bot.get_cog("ServerSetup")
        with patch.object(livepanel, "picture", AsyncMock(return_value=None)):
            await self.bot.panel_once(self.g, "selfroles", "selfroles", False, lambda: setup.notify_panel(self.g))
            panel = self.s.messages[int(self.db.gget(GID, "panel:selfroles"))]
            self.assertNotIn("selfrole:", json.dumps(panel["components"]))
            await self.tick()
            await setup.refresh_notify(self.g)
            self.assertIn("selfrole:n_contracts", json.dumps(panel["components"]))
            self.assertIn("контракт компании снова", panel["embeds"][0]["description"])
            await self.s.click(ANN, "selfrole:n_contracts")
            await self.tick()
            self.assertEqual(self.wear(), {BOB, LEAD})
            await self.s.click(ANN, "selfrole:n_contracts")
            self.assertIn(ANN, self.wear())
            family.set_action(self.db, GID, "company", "call", False)
            await setup.refresh_notify(self.g)
            self.assertNotIn("selfrole:", json.dumps(panel["components"]))

    async def test_touches_board(self):
        fn = AsyncMock()
        livepanel.register("selfroles", fn)
        with patch.object(livepanel, "touch", wraps=lambda b, g, *k, delay=15: b.spawn(fn(k))):
            await self.tick()
        fn.assert_called_with(("selfroles",))


class Crowd(Case):
    CROWD = 57

    async def test_sixty_people_with_restart_in_the_middle(self):
        real, stop = self.s.r_give_role, 25

        def give(*a):
            real(*a)
            if len(self.wear()) == stop:
                self.cog.closed = True  # бота перезапускают посреди раздачи
        routes = [(m, p, (lambda _, *a: give(*a)) if fn is Stand.r_give_role else fn) for m, p, fn in discord_stand.ROUTES]
        with patch.object(discord_stand, "ROUTES", routes):
            await self.tick()
            self.assertEqual(len(self.wear()), stop)
            await self.reload()
            await self.tick()
        self.assertEqual(len(self.wear()), 60)
        self.assertNotIn(GUEST, self.wear())
        self.assertEqual(len(self.s.sent("PUT", "/members/")), 60)  # никому не выдавали дважды

    async def test_breath_between_people(self):
        self.mod.PAUSE = 1.0
        with patch.object(self.mod.asyncio, "sleep", AsyncMock()) as nap:
            role = await self.cog.ensure_role(self.g)
            await self.cog.hand_out(self.g, role)
        self.assertEqual(sum(c.args == (1.0,) for c in nap.await_args_list), 60)

    async def test_one_person_gone(self):
        """Человек вышел с сервера прямо во время раздачи — остальные роль получают."""
        self.s.broken[("PUT", "/members/1003/")] = fail(404, 10007)
        await self.tick()
        self.assertEqual(len(self.wear()), 59)


class Call(Case):
    async def rest(self, *keys, at=T):
        for k in keys or ("fish",):
            self.done(k, at)
        await self.tick(at)

    async def test_text_mention_and_place(self):
        await self.rest()
        await self.tick(T + 8 * H - 1)
        self.assertEqual(self.said(), [])
        await self.tick(T + 8 * H)
        body = self.said()[0]
        self.assertEqual(body["content"], f"<@&{self.role().id}>\n📋 **Контракты снова можно брать:**\n"
                                          f"🎣 Дары реки: сдать 35 кг рыбы, участникам 52 500 ₽\n"
                                          "Ещё свободны: 🌿 Травы и ягоды, 🚕 Городские перевозки, ⛏ Стройка и шахта\n"
                                          f"Взяли — отметьте в <#{BOARD}>, сдали — нажмите ту же кнопку")
        self.assertEqual(body["allowed_mentions"], {"parse": [], "roles": [self.role().id]})
        self.assertFalse(body.get("flags"))
        await self.tick(T + 9 * H)
        await self.reload()
        await self.tick(T + 9 * H)
        self.assertEqual(len(self.said()), 1)

    async def test_nothing_taken_nothing_said(self):
        await self.tick()
        await self.tick(T + 30 * H)
        self.assertEqual(self.said(), [])

    async def test_together(self):
        self.done("herbs", T + 500)
        self.done("city", T + 1000)  # за пределами 10 минут от первого — отдельно
        await self.rest()
        await self.tick(T + 8 * H)
        await self.tick(T + 8 * H + 499)
        self.assertEqual(self.said(), [])
        await self.tick(T + 8 * H + 500)
        text = self.said()[0]["content"]
        self.assertIn("Дары реки", text)
        self.assertIn("Травы и ягоды", text)
        self.assertNotIn("Городские", text)
        await self.tick(T + 8 * H + 1001)
        self.assertIn("Городские", self.said()[1]["content"])
        self.assertEqual([m["content"] for m in self.shown()], [self.said()[1]["content"]])  # висит только последнее

    async def test_awaited_one_was_taken_again(self):
        self.done("herbs", T + 500)
        await self.rest()
        await self.tick(T + 8 * H)
        self.done("herbs", T + 8 * H + 60, again=True)
        await self.tick(T + 8 * H + 61)
        self.assertNotIn("Травы", self.said()[0]["content"])

    async def test_five_minutes_apart(self):
        self.done("herbs", T + 700)
        await self.rest()
        await self.tick(T + 8 * H + 650)  # заметили поздно: первый уже ждал
        self.assertEqual(self.said(), [])
        await self.tick(T + 8 * H + 700)
        self.assertEqual(len(self.said()), 1)
        self.done("city", T + 8 * H + 701 - co.REST)
        self.db.q("INSERT INTO company_wait VALUES(?,?,?,?)", GID, "city", co.last(self.db, GID, "city")["id"], T + 8 * H + 701)
        await self.tick(T + 8 * H + 760)
        self.assertEqual(len(self.said()), 1)
        await self.tick(T + 8 * H + 1000)
        self.assertEqual(len(self.said()), 2)

    async def test_night(self):
        """Ночью зовём так же, со звуком: решение владельца, в семье есть ночники."""
        for start in (T + 11 * H, T + 16 * H + 3599, T + 17 * H):
            self.done(at=start - co.REST, again=True)
            await self.tick(start - co.REST)
            await self.tick(start)
            self.assertFalse((self.said()[-1].get("flags") or 0) & 1 << 12, start)
            self.assertIn("<@&", self.said()[-1]["content"])
            self.db.gdel(GID, "company:call_ts")
            self.db.q("DELETE FROM company_done")
            self.db.q("DELETE FROM company_wait")

    async def test_bot_was_down(self):
        for late, n in ((3 * H - 1, 1), (3 * H, 0)):
            self.done(again=True)
            await self.tick(T)
            await self.reload()
            before = len(self.said())
            await self.tick(T + 8 * H + late)
            self.assertEqual(len(self.said()) - before, n)
            await self.tick(T + 8 * H + late + 400)
            self.assertEqual(len(self.said()) - before, n)
            self.db.q("DELETE FROM company_done")

    async def test_cancelled(self):
        num = self.done()
        await self.tick()
        co.undo(self.db, GID, num, ANN)
        await self.tick(T + 60)
        num = self.done("herbs", T + 60)
        await self.tick(T + 60)
        co.drop(self.db, GID, num)
        await self.tick(T + 120)
        await self.tick(T + 9 * H)
        self.assertEqual(self.said(), [])

    async def test_cancelled_while_waiting_for_others(self):
        num = self.done()
        await self.rest("herbs", at=T + 300)
        await self.tick(T + 8 * H)
        co.drop(self.db, GID, num)
        await self.tick(T + 8 * H + 300)
        self.assertNotIn("Дары реки: сдать", self.said()[0]["content"])  # сдачи не было — не зовём, только «ещё свободны»

    async def test_others_still_free_are_named(self):
        """Прошлое сообщение удаляется, поэтому в новом видно и то, о чём звали раньше и что ещё не взяли."""
        self.done("herbs", T + H)
        await self.rest()
        await self.tick(T + 8 * H)
        await self.tick(T + 9 * H)
        text = self.said()[-1]["content"]
        self.assertIn("🌿 Травы и ягоды: сдать", text)
        self.assertIn("Ещё свободны: 🎣 Дары реки", text)

    async def test_taken_is_not_free(self):
        """Взятое в работу в «Ещё свободны» не пишем, и звать на него уже не надо."""
        self.done("herbs", T + H)
        await self.rest()
        co.take(self.db, GID, "city", BOB, now=T + 60)
        await self.tick(T + 8 * H)
        self.assertIn("Ещё свободны: ⛏ Стройка и шахта\n", self.said()[0]["content"])
        num = co.take(self.db, GID, "herbs", BOB, now=T + 9 * H)["id"]  # освободился — и взяли раньше, чем бот позвал
        await self.tick(T + 9 * H + 10)
        self.assertEqual(len(self.said()), 1)
        co.untake(self.db, GID, "herbs", num, BOB, now=T + 9 * H + 60)  # по ошибке — тогда зовём
        await self.tick(T + 9 * H + 70)
        self.assertIn("Травы и ягоды: сдать", self.said()[1]["content"])

    async def test_taken_and_sold_waits_for_the_new_rest(self):
        await self.rest()
        co.take(self.db, GID, "fish", BOB, now=T + 8 * H)
        await self.tick(T + 8 * H + 5)
        self.done(at=T + 10 * H)
        await self.tick(T + 10 * H)
        await self.tick(T + 18 * H - 1)
        self.assertEqual(self.said(), [])
        await self.tick(T + 18 * H)
        self.assertEqual(len(self.said()), 1)

    async def test_second_mark_cancelled_first_still_rests(self):
        self.done()
        num = self.done(at=T + H, again=True)
        await self.tick(T + H)
        co.drop(self.db, GID, num)
        await self.tick(T + H + 60)
        self.assertEqual(self.said(), [])
        await self.tick(T + 8 * H)
        self.assertEqual(len(self.said()), 1)

    async def test_marked_again_moves_the_call(self):
        await self.rest()
        self.done(at=T + 2 * H, again=True)
        await self.tick(T + 8 * H)
        self.assertEqual(self.said(), [])
        await self.tick(T + 10 * H)
        self.assertEqual(len(self.said()), 1)

    async def test_lead_sets_the_time(self):
        """Руководство правит перерыв (company:rest, правит core/company.ready_at): «сейчас» — зовём сразу, другое время — ждём его."""
        end = {"fish": T + 8 * H}
        await self.rest()
        with patch.object(co, "ready_at", lambda db, gid, key, at=None: end.get(key, 0) if end.get(key, 0) > at else 0):
            end["fish"] = T + 3 * H
            await self.tick(T + 60)
            await self.tick(T + 3 * H - 1)
            self.assertEqual(self.said(), [])
            end["fish"] = T + 2 * H  # «можно брать сейчас»
            await self.tick(T + 3 * H - 1)
            self.assertEqual(len(self.said()), 1)
            end["herbs"] = T + 5 * H  # сдачи в счёте нет: про неё забыли, руководство просто вписало время
            await self.tick(T + 4 * H)
            await self.tick(T + 5 * H)
        self.assertIn("Травы", self.said()[1]["content"])

    async def test_switched_off(self):
        for act in (None, "call"):
            turn = (lambda on, a=act: family.set_action(self.db, GID, "company", a, on) if a else family.set_module(self.db, GID, "company", on))
            self.done(again=True)
            await self.tick(T)
            turn(False)
            await self.tick(T + 8 * H)
            turn(True)
            await self.tick(T + 8 * H + 60)
            self.assertEqual(self.said(), [])
            self.db.q("DELETE FROM company_done")

    async def test_closed_contract(self):
        await self.rest()
        co.set_opened(self.db, GID, ["herbs"])
        await self.tick(T + 8 * H)
        self.assertEqual(self.said(), [])

    async def test_no_right_to_write(self):
        self.s.channels[CHAT]["permission_overwrites"] = [ow(GID, deny=("send_messages",)), ow(ROLES["bot"], deny=("send_messages",))]
        self.s.event("channel_update", self.s.channels[CHAT])
        await self.rest()
        for i in range(3):
            await self.tick(T + 8 * H + i * 60)
        await self.reload()
        await self.tick(T + 8 * H + 200)
        self.assertEqual((self.said(), len(self.logged("нет права писать"))), ([], 1))
        self.s.channels[CHAT]["permission_overwrites"] = []
        self.s.event("channel_update", self.s.channels[CHAT])
        await self.tick(T + 8 * H + 260)
        self.assertEqual(len(self.said()), 1)  # право вернули — сказали
        self.assertIsNone(self.db.gget(GID, "company:call_why:chat"))

    async def test_no_chat(self):
        self.db.gdel(GID, "ch:chat")
        await self.rest()
        await self.tick(T + 8 * H)
        await self.tick(T + 8 * H + 60)
        self.assertEqual((self.said(), len(self.logged("не знаю, какой канал"))), ([], 1))

    async def test_role_cannot_be_called(self):
        await self.rest()
        self.s.r_role(GID, self.role().id, {"mentionable": False})
        await self.tick(T + 8 * H)
        self.assertEqual((len(self.said()), len(self.logged("не могу позвать"))), (1, 1))

    async def test_discord_failed(self):
        await self.rest()
        self.s.broken[("POST", f"/channels/{CHAT}/messages")] = fail(500)
        await self.tick(T + 8 * H)
        await self.tick(T + 8 * H + 60)
        self.assertEqual(len(self.said()), 1)  # не долбим каждую минуту
        self.s.broken.clear()
        self.cog.later.clear()
        await self.tick(T + 8 * H + 400)
        self.assertEqual((len(self.said()), len(self.shown())), (2, 1))

    async def test_old_message_removed_later_if_discord_failed(self):
        await self.rest()
        await self.tick(T + 8 * H)
        self.s.broken[("DELETE", "/messages/")] = fail(500)
        for i, n in ((9, 2), (18, 1)):
            self.done(at=T + i * H, again=True)
            await self.tick(T + i * H)
            await self.tick(T + (i + 8) * H)
            self.assertEqual(len(self.shown()), n)
            self.s.broken.clear()


class Foreign(Case):
    HOME = ON = False

    async def test_nothing_until_switched_on(self):
        self.done()
        await self.tick()
        await self.tick(T + 8 * H)
        self.assertEqual([x for x in self.s.log if x[0] != "GET"], [])
        self.assertTrue(layout.role_idle(self.bot, self.g, "n_contracts"))
        self.assertNotIn("Контракты", " ".join(i.text for i in health.check(self.bot, self.g)))
        family.set_module(self.db, GID, "company", True)
        control.module_changed(self.bot, self.g, "company")
        await self.s.settle()
        self.assertEqual(self.wear(), {ANN, BOB, LEAD})
        self.assertEqual(self.said(), [])  # старое не вываливаем

    async def test_server_without_family(self):
        self.bot.families.discard(GID)
        family.set_module(self.db, GID, "company", True)
        await self.tick()
        self.assertEqual(self.s.log, [])


class Facts(unittest.TestCase):
    def test_listed(self):
        self.assertIn("cogs.companycall", config.EXTENSIONS)
        self.assertIn("call", family.MODULES["company"][1])
        self.assertEqual(config.ROLES[-1][3], {})
        self.assertIn("n_contracts", layout.SERVICE_NAME)


if __name__ == "__main__":
    unittest.main()
