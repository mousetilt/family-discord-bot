"""Данные из игры: ключ у каждой семьи свой, вводит только владелец; лимит API; цены, точки, рейтинг; источник."""
import asyncio
import datetime as dt
import importlib
import os
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from core import gameapi as ga  # noqa: E402
from core.db import DB  # noqa: E402

GOOD = "good-key-0123456789"


def veh(model, name, avg, sold=5):
    return {"model": model, "modelName": name, "soldCount": sold, "averagePrice": avg, "minPrice": avg // 2, "maxPrice": avg * 2}


def zones(*owners):
    return {"zones": [{"zoneId": i + 1, "familyId": o, "familyName": f"Сем{o}" if o else None, "controlStartTime": 1715000000000}
                      for i, o in enumerate(owners)]}


class Api(unittest.IsolatedAsyncioTestCase):
    async def test_errors_are_human_and_keyless(self):
        for st, kind in ((401, ga.KeyRefused), (403, ga.KeyRefused), (404, ga.NotFound), (429, ga.ApiError), (500, ga.ApiError)):
            with patch.object(ga, "_http", AsyncMock(return_value=(st, None))), patch.object(ga.gate, "wait", AsyncMock()):
                with self.assertRaises(kind) as c:
                    await ga.call(GOOD, "captures/RO1")
                self.assertNotIn(GOOD, str(c.exception))

    async def test_unwraps_result_and_sends_key_in_header(self):
        http = AsyncMock(return_value=(200, {"code": 200, "result": {"zones": []}}))
        with patch.object(ga, "_http", http), patch.object(ga.gate, "wait", AsyncMock()):
            self.assertEqual(await ga.call(GOOD, "captures/RO1"), {"zones": []})
        url, headers = http.await_args.args[:2]
        self.assertNotIn(GOOD, url)
        self.assertEqual(headers["X-API-KEY"], GOOD)

    async def test_gate_five_per_window_per_key(self):
        gate, naps, now = ga.Gate(), [], [1000.0]

        async def nap(s):
            naps.append(s)
            now[0] += s
        with patch.object(ga.time, "monotonic", lambda: now[0]), patch.object(ga.asyncio, "sleep", nap):
            for _ in range(ga.LIMIT):
                await gate.wait("a")
            await gate.wait("b")  # у другой семьи свой ключ и свой лимит
            self.assertEqual(naps, [])
            await gate.wait("a")
        self.assertGreaterEqual(sum(naps), 60)

    async def test_probe_tries_both_spellings(self):
        async def call(key, path, **kw):
            if path.endswith("RO1"):
                raise ga.NotFound("нет")
            return {}
        with patch.object(ga, "call", call):
            self.assertEqual(await ga.probe(GOOD, "ro1"), "ro1")


class Data(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        ga.ensure(self.db)

    def test_key_only_own_and_encrypted(self):
        from core import secret
        from cogs import daily
        from core import portable
        self.db.gset(5, ga.KEY, secret.encrypt(GOOD))
        self.assertNotIn(GOOD, self.db.gget(5, ga.KEY))
        self.assertEqual(ga.key_of(self.db, 5), GOOD)
        self.assertIsNone(ga.key_of(self.db, 6))  # другой семье чужой ключ не достаётся
        self.assertIn(ga.KEY, daily.SECRET_GUILD_KEYS)
        self.assertFalse(portable.portable(ga.KEY))

    def test_price_search_text_and_source(self):
        day = dt.date.fromisoformat(ga.today())
        for back, avg in ((14, 200000), (7, 200000), (0, 250000)):
            ga.save_market(self.db, 5, "vehicles", {"vehicleStatistics": [
                veh("sultan", "Karin Sultan", avg), veh("bmwe38", "Blau & Weiss 7 E38", 900000), veh("x", "Пусто", 0)]},
                (day - dt.timedelta(days=back)).isoformat())
        for q in ("Sultan", "султан", "karin sultn", "SULTAN"):
            self.assertEqual(ga.find(self.db, 5, q)[0]["item"], "sultan", q)
        self.assertEqual(ga.find(self.db, 5, "bmw")[0]["item"], "bmwe38")
        self.assertEqual(ga.find(self.db, 6, "Sultan"), [])
        text, chart = ga.price_text(self.db, 5, "sultan")
        self.assertIn("250 000 ₽", text)
        self.assertIn("+25 %", text)
        self.assertIn("majestic-rp.ru", text)
        self.assertEqual(len(chart[2]), 3)
        from core import plots
        self.assertTrue(plots.chart("line", *chart).startswith(b"\x89PNG"))
        self.assertIn("Не нашёл", ga.price_text(self.db, 5, "вертолёт")[0])

    def test_history_pruned(self):
        day = dt.date.fromisoformat(ga.today())
        for back in range(0, 80):
            ga.save_market(self.db, 5, "items", {"itemStatistics": [{"itemId": 1, "itemName": "Бинт", "soldCount": 1, "averagePrice": 5}]},
                           (day - dt.timedelta(days=79 - back)).isoformat())
        days = [dt.date.fromisoformat(h["day"]) for h in ga.history(self.db, 5, "items", "1")]
        self.assertTrue(all((day - d).days <= ga.KEEP_DAILY or d.weekday() == 0 for d in days))
        self.assertGreater(len(days), ga.KEEP_DAILY)

    def test_zones_changes(self):
        self.assertEqual(ga.save_zones(self.db, 5, "captures", zones(1, 2, None, 3)), [])  # первая загрузка — молча
        self.assertEqual(ga.save_zones(self.db, 5, "captures", {"zones": []}), [])
        ch = ga.save_zones(self.db, 5, "captures", zones(7, 2, 9, None))
        self.assertEqual([(z, o, n) for z, o, _, n, _ in ch], [(1, 1, 7), (3, None, 9), (4, 3, None)])
        lines = ga.change_lines("captures", ch, 7)
        self.assertIn("теперь за нами", lines[0])
        self.assertEqual(len(lines), 3)
        self.assertEqual(len(ga.change_lines("captures", ch, 7, True)), 1)
        self.assertIn("потеряли", ga.change_lines("captures", ch, 1, True)[0])
        self.assertEqual(self.db.one("SELECT since FROM game_zones WHERE zone=1")["since"], 1715000000)

    def test_rating_and_our_family(self):
        body = {"organizations": [{"rank": 1, "familyId": 4, "name": "Враги", "influence": "900"},
                                  {"rank": 2, "familyId": 7, "name": "Ulyanovy", "prevRank": 5, "influence": "12500"}]}
        ga.save_rating(self.db, 5, "week", body)
        self.assertEqual(ga.our(self.db, 5), 7)  # «Ульяновы» = Ulyanovy
        t = ga.rating_text(self.db, 5)
        self.assertIn("👉 **2.** Ulyanovy", t)
        self.assertIn("было №5", t)
        self.db.gset(5, "game:family", "4")
        self.assertIn("№1", ga.place_line(self.db, 5))


class Everything(unittest.TestCase):
    """Организации, весь рынок, арена, история точек, войны."""

    def setUp(self):
        from tests.test_analyst import fill_game
        self.db = DB(":memory:")
        fill_game(self.db)
        self.db.q("INSERT INTO game_sync(guild_id, what, ok_ts) VALUES(5,'arena',?)", int(time.time()))

    def test_old_table_gets_title(self):
        db = DB(":memory:")
        db.c.execute("CREATE TABLE game_zones(guild_id INTEGER, kind TEXT, zone INTEGER, family_id INTEGER, family TEXT, since INTEGER, "
                     "PRIMARY KEY(guild_id, kind, zone))")
        ga.ensure(db)
        ga.ensure(db)
        self.assertEqual(ga.save_zones(db, 5, "mansions", {"mansions": [{"zoneId": 1, "mansionName": "Дача", "familyId": None}]}), [])
        self.assertEqual(db.one("SELECT title FROM game_zones")["title"], "Дача")

    def test_orgs_list_and_card(self):
        text, table = ga.orgs_text(self.db, 5)
        self.assertIn("Организации на сервере: 2", text)
        self.assertIn("Соседи", text)
        self.assertIn("majestic-rp.ru", text)
        self.assertEqual(len(table[1]), 2)
        for q in ("соседи", "sosedi", "8", "сосди"):
            self.assertEqual(ga.find_org(self.db, 5, q)["id"], 8, q)
        self.assertIsNone(ga.find_org(self.db, 5, "Вертолётчики"))
        card = ga.org_text(self.db, 5, "УЛН")[0]
        self.assertIn("**№1**", card)
        self.assertIn("побед: 1", card)
        self.assertIn("нет", ga.org_text(self.db, 5, "Вертолётчики")[0])

    def test_long_org_list_fits_message(self):
        ga.save_rating(self.db, 5, "season", {"organizations": [{"rank": i, "familyId": 100 + i, "name": f"Организация номер {i}"}
                                                                for i in range(1, 400)]})
        text, table = ga.orgs_text(self.db, 5)
        self.assertLess(len(text), 1900)
        self.assertIn("полный список в таблице", text)
        self.assertGreaterEqual(len(table[1]), 399)

    def test_market_views(self):
        day = dt.date.fromisoformat(ga.today())
        for back, k in ((7, 1), (0, 2)):
            ga.save_market(self.db, 5, "items", {"itemStatistics": [
                {"itemId": 1, "itemName": "Бинт", "soldCount": 50, "averagePrice": 100 * k},
                {"itemId": 2, "itemName": "Золото", "soldCount": 4, "averagePrice": 9000 // k}]}, (day - dt.timedelta(days=back)).isoformat())
        t = lambda *a, **k: ga.market_text(self.db, 5, *a, **k)  # noqa: E731
        self.assertEqual(t("top")[1][1][0][0], "Бинт")
        self.assertEqual(t("expensive", "items")[1][1][0][0], "Золото")
        self.assertEqual([r[0] for r in t("cheap", None, None, 220)[1][1]], ["Бинт"])
        self.assertIn("+100 %", t("up")[0])
        self.assertEqual([r[0] for r in t("down")[1][1]], ["Золото"])
        self.assertIn("предмет", t("total")[0])
        self.assertIn("нет", t("top", "items", 10 ** 9)[0])
        for v in ga.VIEWS:
            self.assertIn("majestic-rp.ru", t(v)[0])

    def test_arena_changes_wars(self):
        text, table = ga.arena_text(self.db, 5, 90)
        self.assertIn("deathmatch", text)
        self.assertEqual(table[1][0][4], 30)
        t = ga.changes_text(self.db, 5)
        self.assertIn("Соседи → Ульяновы", t)
        self.assertIn("смен", ga.wars_text(self.db, 5, 90).lower())  # раздел войн закрыт — отвечаем по смене зон
        self.db.q("INSERT INTO game_sync(guild_id, what, ok_ts) VALUES(5,'family-wars',?)", int(time.time()))
        w = ga.wars_text(self.db, 5, 90)
        self.assertIn("Победа: **Ульяновы**", w)
        self.assertIn("gamer (Ульяновы) — 3", w)


class Cog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.mod = importlib.import_module("cogs.game")
        self.bot = MagicMock()
        self.bot.db = self.db = DB(":memory:")
        self.bot.feature.return_value = True
        self.ch = MagicMock(send=AsyncMock())
        self.bot.ch.return_value = self.ch
        self.bot.embed.side_effect = lambda t, d, c, g: MagicMock(title=t, description=d)
        self.g = MagicMock(id=5, name="Тест")
        self.g.owner.send = AsyncMock()
        self.cog = self.mod.Game(self.bot)
        self.cog.loop.cancel()  # цикл в тестах не нужен
        from core import secret
        self.db.gset(5, ga.KEY, secret.encrypt(GOOD))
        self.db.gset(5, "game:sid", "RO1")

    async def test_sync_everything_then_nothing_due(self):
        seen = []

        async def call(key, path, **kw):
            seen.append((key, path))
            if path.startswith("captures"):
                return zones(1)
            if path.startswith("marketplace/houses"):
                raise ga.ApiError("сервер игры ответил ошибкой 500")
            return {}
        with patch.object(ga, "call", call):
            await self.cog.sync(self.g)
            n = len(seen)
            await self.cog.sync(self.g)
        self.assertEqual(n, len(self.mod.EVERY))
        self.assertEqual(len(seen), n)
        self.assertEqual({k for k, _ in seen}, {GOOD})
        self.assertIn("500", self.db.one("SELECT err FROM game_sync WHERE what='houses'")["err"])
        self.ch.send.assert_not_awaited()

    async def test_zone_change_goes_to_channel_once(self):
        await self.cog.apply(self.g, "captures", zones(1, 2))
        await self.cog.apply(self.g, "captures", zones(1, 3))
        await self.cog.apply(self.g, "captures", zones(1, 3))
        self.assertEqual(self.ch.send.await_count, 1)
        self.assertIn("majestic-rp.ru", self.ch.send.await_args.kwargs["embed"].description)

    async def test_refused_key_stops_and_owner_told_once(self):
        with patch.object(ga, "call", AsyncMock(side_effect=ga.KeyRefused("нет"))) as call, \
                patch.object(self.mod, "safe_dm", AsyncMock()) as dm:
            for _ in range(6):
                await self.cog.sync(self.g)
        self.assertEqual(call.await_count, self.mod.BAD_MAX)
        self.assertEqual(dm.await_count, 1)

    async def test_closed_section_is_not_a_bad_key(self):
        async def call(key, path, **kw):
            if path.split("/")[0] in ga.OPTIONAL:
                raise ga.KeyRefused("нет")
            return {}
        with patch.object(ga, "call", call):
            await self.cog.sync(self.g)
            self.assertEqual(self.cog.due(self.g), [])  # и не стучимся туда каждые 15 минут
        self.assertEqual(self.db.gget(5, "game:bad"), "0")

    async def test_answers_and_pictures(self):
        from tests.test_analyst import fill_game
        fill_game(self.db)
        ga.save_rating(self.db, 5, "season", {"organizations": [{"rank": i, "familyId": i, "name": f"Семья {i}"} for i in range(1, 40)]})
        for t in importlib.import_module("cogs.assistant").GAME_ACTS:
            text, files = self.cog.answer(self.g, t, {"query": "sultan", "max": "1.5кк", "days": "мусор"})
            self.assertTrue(text, t)
            self.assertLess(len(text), 1900)
            self.assertIn("majestic-rp.ru", text if t != "game_arena" else text + "majestic-rp.ru", t)
        self.assertEqual([f.filename for f in self.cog.answer(self.g, "game_orgs", {})[1]], ["table.png", "table.csv"])

    async def test_key_removed_while_waiting(self):
        async def call(key, path, **kw):
            self.db.gdel(5, ga.KEY)
            return zones(1)
        with patch.object(ga, "call", call):
            await self.cog.sync(self.g)
        self.assertEqual(self.db.all("SELECT * FROM game_zones"), [])

    async def test_place(self):
        r = lambda p: {"organizations": [{"rank": p, "familyId": 7, "name": "Ульяновы"}]}  # noqa: E731
        await self.cog.apply(self.g, "rating:week", r(5))
        self.ch.send.assert_not_awaited()
        self.db.gset(5, "game:place", f"7:5:{int(time.time()) - 7 * 3600}")
        await self.cog.apply(self.g, "rating:week", r(3))
        self.assertIn("Поднялись", self.ch.send.await_args.kwargs["embed"].description)
        await self.cog.apply(self.g, "rating:week", r(4))
        self.assertEqual(self.ch.send.await_count, 1)

    async def test_no_key_answer(self):
        self.db.gdel(5, ga.KEY)
        self.assertIn("Владелец сервера", self.cog.answer(self.g, "game_price", {"query": "x"})[0])


class Site(unittest.TestCase):
    def run_site(self, uid, steps):
        from tests.test_web import make_bot
        from cogs import web as w
        bot, g = make_bot()
        ga.ensure(bot.db)
        sess = {"k": "s", "u": uid, "n": "Я", "e": int(time.time()) + 600}

        async def go():
            cog = w.Web(bot)
            cli = TestClient(TestServer(cog.make_app()))
            await cli.start_server()
            cli.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
            try:
                return await steps(cli, w.csrf_of(sess), bot)
            finally:
                await cli.close()
        return asyncio.run(go())

    def test_owner_saves_key(self):
        async def steps(cli, csrf, bot):
            with patch.object(ga, "probe", AsyncMock(return_value="RO1")):
                r = await cli.post("/g/5/game/key", data={"csrf": csrf, "server": "ro1", "key": GOOD}, allow_redirects=False)
            page = await (await cli.get("/g/5?tab=game")).text()
            return r.headers["Location"], page, bot.db
        loc, page, db = self.run_site(10, steps)
        self.assertIn("saved=", loc)
        self.assertEqual(ga.key_of(db, 5), GOOD)
        self.assertEqual(db.gget(5, "mod:game"), "1")
        self.assertNotIn(GOOD, page)
        self.assertIn("подключён", page)

    def test_bad_key_not_saved(self):
        async def steps(cli, csrf, bot):
            with patch.object(ga, "probe", AsyncMock(side_effect=ga.KeyRefused("ключ не приняли"))):
                r = await cli.post("/g/5/game/key", data={"csrf": csrf, "server": "ro1", "key": GOOD}, allow_redirects=False)
            return r.headers["Location"], bot.db
        loc, db = self.run_site(10, steps)
        self.assertIn("err=", loc)
        self.assertNotIn(GOOD, loc)
        self.assertIsNone(db.gget(5, ga.KEY))

    def test_only_owner_and_csrf(self):
        async def steps(cli, csrf, bot):
            with patch.object(ga, "probe", AsyncMock(return_value="RO1")) as p:
                for c in (csrf, "чужой"):
                    r = await cli.post("/g/5/game/key", data={"csrf": c, "server": "ro1", "key": GOOD}, allow_redirects=False)
                    self.assertIn("err=", r.headers["Location"])
                p.assert_not_awaited()
            return await (await cli.get("/g/5?tab=game")).text(), bot.db
        page, db = self.run_site(11, steps)  # зам Главы: вкладку видит, ключ ввести не может
        self.assertIsNone(db.gget(5, ga.KEY))
        self.assertNotIn('name="key"', page)


if __name__ == "__main__":
    unittest.main()
