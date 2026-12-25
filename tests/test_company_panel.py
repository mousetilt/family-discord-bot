# -*- coding: utf-8 -*-
"""Панель контрактов компании (cogs/company): кнопки для всей семьи, одна сдача на перерыв, поправки руководства. Без сети."""
import io
import json
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from cogs import control
from core import company as co
from core import config, family, livepanel, panelart, privacy
from tests.discord_stand import BOT, GID, LOGS, ROLES, Stand, fail

ANN, BOB, LEAD, GUEST, GAME = 1, 2, 3, 4, 700  # GAME — категория «В ИГРЕ»
T = 1_798_200_000


class Case(unittest.IsolatedAsyncioTestCase):
    HOME = True

    async def asyncSetUp(self):
        for box in (livepanel._seen, livepanel._wait, livepanel._reg):
            box.clear()
        s = self.s = Stand()
        self.before()
        s.person(ANN, "Аня Ульянова")
        s.person(BOB, "Боб")
        s.person(LEAD, "Советник", ["leader"])
        s.person(GUEST, "Прохожий", [])
        await s.start()
        self.addAsyncCleanup(s.stop)
        self.draw = AsyncMock(return_value=b"jpg")
        p = patch.object(livepanel, "picture", self.draw)
        p.start()
        self.addCleanup(p.stop)
        self.g, self.db = s.guild, s.bot.db
        if not self.HOME:
            self.db.set("home_guild", 12345)
            s.bot.families.add(GID)
        await s.bot.load_extension("cogs.company")
        self.mod, self.cog = sys.modules["cogs.company"], s.bot.get_cog("Company")
        self.mod.SOON = 0
        if self.db.gget(GID, "company:xp_ts"):  # рейтинг записали «раньше»: отметки той же секунды в нём уже учтены
            self.db.gset(GID, "company:xp_ts", 1)
        await self.after()
        await s.settle()

    def before(self):
        self.s.channels[GAME] = self.s.channel(GAME, 4, "🚗 В ИГРЕ")

    async def after(self):
        await self.cog.loop.coro(self.cog)

    def channel(self):
        return self.s.bot.ch(self.g, "company")

    def panel(self):
        """Сообщение панели, как его видят в канале."""
        return self.s.messages[int(self.db.gget(GID, "panel:company"))]

    def n(self, table="company_done"):
        return self.db.one(f"SELECT COUNT(*) n FROM {table} WHERE guild_id=?", GID)["n"]

    def last_buttons(self):
        return [c["custom_id"] for row in self.s.replies[-1].get("components") or [] for c in row["components"]]

    async def press(self, uid, cid, **kw):
        out = await self.s.click(uid, cid, **kw)
        await self.s.settle()
        return out


class Setup(Case):
    async def test_home_gets_everything(self):
        """Главный сервер: модуль включился сам, канал в «В ИГРЕ» видит только семья, рейтинг начат с 48."""
        self.assertTrue(family.feature(self.db, GID, "company:board"))
        self.assertEqual(co.xp(self.db, GID), 48)
        ch = self.s.channels[self.channel().id]
        self.assertEqual((ch["name"], ch["parent_id"]), ("🏢・компания", str(GAME)))
        can = {o["id"]: (int(o["allow"]), int(o["deny"])) for o in ch["permission_overwrites"]}
        self.assertTrue(can[str(GID)][1] & 1024)
        self.assertTrue(can[str(ROLES["member"])][0] & 1024)
        self.assertTrue(can[str(ROLES["member"])][1] & 2048)  # писать рядовым нельзя
        self.assertTrue(can[str(ROLES["leader"])][0] & 2048)
        text = self.panel()["embeds"][0]["description"]
        self.assertIn("🟢 🎣 **Дары реки** — можно брать", text)
        self.assertIn(self.mod.TOGETHER, text)
        rows = self.panel()["components"]
        self.assertEqual([c["custom_id"] for c in rows[0]["components"]], ["cmp:done:fish", "cmp:done:herbs", "cmp:done:city", "cmp:done:build"])
        self.assertEqual([c["custom_id"] for c in rows[1]["components"]], ["cmp:who", "cmp:info", "cmp:fix"])

    async def test_first_run_only_once(self):
        family.set_module(self.db, GID, "company", False)
        self.db.gset(GID, "company:xp", 7)
        self.cog.first_run()
        self.assertFalse(family.module_on(self.db, GID, "company"))
        self.assertEqual(self.db.gget(GID, "company:xp"), "7")

    async def test_passes_do_not_repeat(self):
        n = len(self.s.log)
        await self.cog.loop.coro(self.cog)
        await self.s.settle()
        self.assertEqual([x[:2] for x in self.s.log[n:]], [])  # ничего не изменилось — к Discord не ходим

    async def test_deleted_panel_comes_back(self):
        mid = int(self.db.gget(GID, "panel:company"))
        shown = dict(self.panel())
        del self.s.messages[mid]
        await self.press(ANN, "cmp:done:fish", message=shown)
        self.assertNotEqual(int(self.db.gget(GID, "panel:company")), mid)
        self.assertIn("⏳", self.panel()["embeds"][0]["description"])

    async def test_deleted_panel_is_noticed_at_once(self):
        mid = int(self.db.gget(GID, "panel:company"))
        del self.s.messages[mid]
        await self.cog.on_raw_message_delete(types.SimpleNamespace(guild_id=GID, message_id=mid))
        await self.s.settle(0.05)
        self.assertNotEqual(int(self.db.gget(GID, "panel:company")), mid)

    async def test_edit_lost_at_the_end_of_a_break(self):
        """Перерыв кончился, а Discord не принял правку: через пару минут пробуем ещё раз."""
        self.cog.changed(self.g)
        with patch.object(livepanel, "touch") as touch:
            self.cog.seen[GID] = None
            await self.cog.loop.coro(self.cog)
            await self.cog.loop.coro(self.cog)
            self.assertEqual(touch.call_count, 1)
            self.cog.twice[GID] = 0
            await self.cog.loop.coro(self.cog)
            await self.cog.loop.coro(self.cog)
            self.assertEqual(touch.call_count, 2)

    async def test_deleted_channel_is_not_forced(self):
        await self.channel().delete()
        await self.s.settle()
        n = len(self.s.sent("POST", "/guilds/"))
        self.cog.later.clear()
        await self.cog.loop.coro(self.cog)
        self.assertEqual(len(self.s.sent("POST", "/guilds/")), n)

    async def test_refused_panel_waits(self):
        """Discord не дал поставить панель — ошибка одна, а не каждую минуту."""
        self.db.gdel(GID, "panel:company")
        self.cog.later.clear()
        self.s.broken[("POST", f"/channels/{self.channel().id}/messages")] = fail(403, 50013)
        with self.assertLogs("family-bot.company", "ERROR"):
            await self.cog.loop.coro(self.cog)
        n = len(self.s.log)
        await self.cog.loop.coro(self.cog)
        self.assertEqual(len(self.s.log), n)

    async def test_no_pictures_full_text(self):
        """Нет права на файлы или картинки выключены — в тексте всё: класс, люди, цены."""
        co.done(self.db, GID, "herbs", ANN)
        family.set_action(self.db, GID, "service", "boards", False)
        await self.cog.refresh(self.g)
        e = self.panel()["embeds"][0]
        text = json.dumps(e, ensure_ascii=False)
        for part in ("Класс **C−**: **56** из 500 XP", "до класса C — 56 контрактов", "Сегодня сдали: **1**", f"<@{ANN}> — 1", "до 1 096 ₽", "до 1 500 ₽ за кг"):
            self.assertIn(part, text)
        self.assertRegex(e["description"], r"⏳ 🌿 \*\*Травы и ягоды\*\* — снова <t:\d+:R>")


class Press(Case):
    async def test_one_press(self):
        said = await self.press(ANN, "cmp:done:fish")
        self.assertIn("«Дары реки» сдан: +8 XP, теперь **56** из 500", said)
        self.assertTrue(self.s.replies[-1]["flags"] & 64)  # видно только нажавшему
        self.assertEqual(self.last_buttons(), ["cmp:undo:1"])
        styles = {c["custom_id"]: c["style"] for c in self.panel()["components"][0]["components"]}
        self.assertEqual((styles["cmp:done:fish"], styles["cmp:done:herbs"]), (2, 3))  # перерыв — серая, можно брать — зелёная

    async def test_double_press_and_mates(self):
        shown = self.panel()
        for uid in (ANN, ANN, BOB):  # нажали почти разом
            self.s._interaction(uid, 3, {"custom_id": "cmp:done:fish", "component_type": 2}, shown)
        await self.s.settle()
        self.assertEqual((self.n(), self.n("company_who"), co.xp(self.db, GID)), (1, 2, 56))
        said = self.s.said()
        self.assertIn("Ты уже отмечен", said)
        self.assertIn("добавил тебя в участники", said)
        self.assertEqual(self.last_buttons(), ["cmp:undo:1", "cmp:againm:fish:1"])

    async def test_again(self):
        """«Сдали ещё раз» — вторая сдача; то же окно нажали снова — третьей нет."""
        await self.press(ANN, "cmp:done:fish")
        await self.press(BOB, "cmp:done:fish")
        shown = next(m for m in self.s.shown() if "cmp:againm:fish:1" in json.dumps(m["components"]))
        await self.press(BOB, "cmp:againm:fish:1", message=shown)
        self.assertEqual((self.n(), co.xp(self.db, GID)), (2, 64))
        self.assertIn("Ты уже отмечен", await self.press(BOB, "cmp:againm:fish:1", message=shown))
        self.assertEqual(self.n(), 2)
        # в прошлой сдаче Боба не было: его дописали туда этим же окном — убираем
        self.assertEqual((co.mates(self.db, 1), co.mates(self.db, 2), dict(co.top(self.db, GID, 0))), ([ANN], [BOB], {ANN: 1, BOB: 1}))

    async def test_again_by_the_same_person(self):
        """Был в прошлой сдаче по-настоящему — остаётся и в ней."""
        await self.press(ANN, "cmp:done:fish")
        await self.press(ANN, "cmp:done:fish")
        await self.press(ANN, "cmp:again:fish:1")
        self.assertEqual((co.mates(self.db, 1), co.mates(self.db, 2)), ([ANN], [ANN]))
        said = await self.press(ANN, "cmp:undo:2")
        self.assertIn("Прошлая сдача осталась", said)
        self.assertIn("XP: 64 → 56", said)

    async def test_undo_after_the_number_from_the_game(self):
        await self.press(ANN, "cmp:done:fish")
        co.set_xp(self.db, GID, 200)
        said = await self.press(ANN, "cmp:undo:1")
        self.assertIn("XP не изменился", said)
        self.assertEqual(co.xp(self.db, GID), 200)

    async def test_undo(self):
        await self.press(ANN, "cmp:done:fish")
        await self.press(BOB, "cmp:done:fish")
        self.assertIn("отметили и другие", await self.press(BOB, "cmp:undo:1"))
        self.assertEqual((self.n(), self.n("company_who")), (1, 1))
        self.assertIn("Контракт снова можно брать. XP: 56 → 48.", await self.press(ANN, "cmp:undo:1"))
        self.assertEqual((self.n(), co.xp(self.db, GID)), (0, 48))
        self.assertIn("🟢 🎣", self.panel()["embeds"][0]["description"])

    async def test_undo_only_own(self):
        await self.press(ANN, "cmp:done:fish")
        shown = next(m for m in self.s.shown() if "cmp:undo:1" in json.dumps(m["components"]))
        self.assertIn("уже нет", await self.press(BOB, "cmp:undo:1", message=shown))
        self.assertEqual(self.n(), 1)

    async def test_strangers_and_switched_off(self):
        for cid in ("cmp:done:fish", "cmp:who", "cmp:info"):
            self.assertIn("только семья", await self.press(GUEST, cid))
        self.assertIn("руководство", await self.press(ANN, "cmp:fix"))
        family.set_module(self.db, GID, "company", False)
        for cid in ("cmp:done:fish", "cmp:who", "cmp:fix"):
            self.assertIn("выключена", await self.press(LEAD, cid))
        self.assertEqual(self.n(), 0)

    async def test_closed_contract(self):
        shown = dict(self.panel())
        co.set_opened(self.db, GID, ["herbs"])
        self.assertIn("не открыт", await self.press(ANN, "cmp:done:fish", message=shown))
        self.assertEqual(self.n(), 0)
        self.assertNotIn("fish", json.dumps(self.panel()["components"]))

    async def test_break_ends(self):
        now = int(time.time())
        co.done(self.db, GID, "fish", ANN, now=now - co.REST + 30)
        self.assertTrue(self.cog.changed(self.g, now))
        self.assertFalse(self.cog.changed(self.g, now))
        self.cog.seen[GID] = ((now + 31) // 3600, self.cog.seen[GID][1])  # смена часа — отдельный повод, здесь не о нём
        self.assertTrue(self.cog.changed(self.g, now + 31))  # перерыв кончился — на панели снова «можно брать»
        self.assertFalse(self.cog.changed(self.g, now + 31))

    async def test_history_and_prices(self):
        for i in range(12):
            for uid in (ANN, BOB):
                co.done(self.db, GID, "herbs", uid, now=int(time.time()) - co.REST * (11 - i) * 3)
        await self.press(ANN, "cmp:who")
        e = self.s.replies[-1]["embeds"][0]
        self.assertEqual(e["description"].count("Травы и ягоды"), 10)
        self.assertRegex(e["fields"][0]["value"], rf"<@{ANN}> — за неделю [78], всего 12")
        self.db.c.execute("CREATE TABLE IF NOT EXISTS game_prices(guild_id INTEGER, day TEXT, kind TEXT, name TEXT, avg INTEGER, sold INTEGER)")
        self.db.q("INSERT INTO game_prices(guild_id, day, kind, name, avg, sold) VALUES(?,?,?,?,?,?)", GID, "2026-12-25", "items", "Травы", 699, 5000)
        await self.press(ANN, "cmp:info")
        text = self.s.replies[-1]["embeds"][0]["description"]
        for part in ("### Класс B−", "Травы и ягоды** — сдать 65 трав или ягод. Участникам **71 250 ₽**. Покупать до 1 096 ₽ за штуку; дешевле всего травы: 699 ₽, "
                     "останется 25 815 ₽. ✅ Открыт.", "Лицензия 1 220 000 ₽", "Данные получены с"):
            self.assertIn(part, text)
        self.assertLess(len(text), 4096)


class Fix(Case):
    def journal(self):
        return " ".join(m["embeds"][0].get("description") or "" for m in self.s.messages.values() if int(m["channel_id"]) == LOGS and m["embeds"])

    async def test_rating(self):
        await self.press(LEAD, "cmp:fix")
        row = next(c for r in self.s.replies[-1]["components"] for c in r["components"] if c.get("label") == "Рейтинг из игры")
        await self.s.click(LEAD, row["custom_id"])
        self.assertIn("целое число", await self.s.submit(LEAD, "много"))
        await self.s.click(LEAD, row["custom_id"])
        self.assertIn("520 XP", await self.s.submit(LEAD, "520"))
        self.assertEqual(co.xp(self.db, GID), 520)
        self.assertIn("Вторсырьё (675 000 ₽), Урожай (725 000 ₽)", self.s.said())  # что уже можно купить
        self.assertIn(f"рейтинг 48 → 520 XP — <@{LEAD}>", self.journal())

    async def test_window_checks_rights(self):
        """Окно открыто, а человека сняли с должности: ничего не меняем."""
        await self.press(LEAD, "cmp:fix")
        row = next(c for r in self.s.replies[-1]["components"] for c in r["components"] if c.get("label") == "Рейтинг из игры")
        await self.s.click(LEAD, row["custom_id"])
        self.s.people[LEAD]["roles"] = [str(ROLES["member"])]
        self.assertIn("руководство", await self.s.submit(LEAD, "999"))
        self.assertEqual(co.xp(self.db, GID), 48)

    async def test_open_and_drop(self):
        await self.press(ANN, "cmp:done:fish")
        await self.press(LEAD, "cmp:fix")
        selects = [c for r in self.s.replies[-1]["components"] for c in r["components"] if c["type"] == 3]
        self.assertEqual([o["value"] for o in selects[0]["options"] if o.get("default")], list(co.START))
        self.assertEqual(selects[1]["options"][0]["description"], "Аня")
        shown = self.s.shown()[0]
        await self.press(LEAD, selects[1]["custom_id"], values=["1"], message=shown)
        self.assertEqual((self.n(), co.xp(self.db, GID)), (0, 48))
        selects = [c for r in self.s.replies[-1]["components"] for c in r["components"] if c["type"] == 3]
        await self.press(LEAD, selects[0]["custom_id"], values=["fish", "crop"], message={**shown, "components": self.s.replies[-1]["components"]})
        self.assertEqual(co.opened(self.db, GID), ["fish", "crop"])
        self.assertIn("cmp:done:crop", json.dumps(self.panel()["components"]))
        for part in ("убрана сдача «Дары реки»", f"<@{ANN}>", "открытые контракты: Дары реки, Урожай"):
            self.assertIn(part, self.journal())


class Other(Case):
    """Подключённая семья: сама панель не появляется, включили — появилась сразу, и без категории «В ИГРЕ»."""
    HOME = False

    def before(self):
        pass

    async def test_only_when_asked(self):
        self.assertIsNone(self.channel())
        self.assertIsNone(self.db.gget(GID, "company:init"))
        self.assertEqual(co.xp(self.db, GID), 0)
        family.set_module(self.db, GID, "company", True)
        control.module_changed(self.s.bot, self.g, "company")
        await self.s.settle()
        self.assertEqual(self.channel().name, "🏢・компания")
        self.assertTrue(self.panel()["components"])
        self.assertFalse(self.channel().permissions_for(self.g.get_member(GUEST)).view_channel)
        self.assertTrue(self.channel().permissions_for(self.g.get_member(BOT)).attach_files)


class Data(unittest.TestCase):
    def test_wiring(self):
        from cogs import server_setup
        self.assertIn("cogs.company", config.EXTENSIONS)
        self.assertEqual((server_setup.AUTO_CHANNELS["company"], server_setup.OPTIONAL_CHANNELS["company"]), ("company:board",) * 2)

    def test_picture(self):
        """4, 7 и 11 контрактов, длинные имена и большие числа: не выше 760 точек."""
        from cogs import company
        from core.db import DB
        names = {i: "Константин Константинопольский-Заречный" for i in range(9)}
        for n in range(1, 12):
            for xp in (0, 1749, 999_999):
                db = DB(":memory:")
                co.ensure(db)
                co.set_xp(db, 1, xp, T - 9 * 86400)
                co.set_opened(db, 1, list(co.CONTRACTS)[:n])
                for i in range(9 if xp else 0):
                    co.done(db, 1, "fish", i, again=True, now=T - i)
                offer = lambda d, g, k: [(co.CONTRACTS[k].goods[0], 123_456, -5)] if co.CONTRACTS[k].goods else []  # noqa: E731
                with patch.object(co, "offers", offer):
                    d = company.picture_data(co.state(db, 1, T), names)
                im = Image.open(io.BytesIO(panelart.company({"home": False}, d)))
                self.assertEqual(im.width, panelart.W)
                self.assertLessEqual(im.height, 760, (n, xp))
                db.c.close()

    def test_forget_me(self):
        from core.db import DB
        db = DB(":memory:")
        co.ensure(db)
        co.done(db, 1, "fish", 5, now=T)
        privacy.erase(db, 5)
        self.assertEqual((co.top(db, 1, 0), co.recent(db, 1)[0][0]["by_id"], co.xp(db, 1)), ([], None, 8))


if __name__ == "__main__":
    unittest.main()
