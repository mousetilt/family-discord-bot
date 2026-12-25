import asyncio
import io
import pathlib
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from core import appemoji, design, iconart, uploads
from core.db import DB
from tests.discord_stand import fail


class AppEmoji(unittest.TestCase):
    def tearDown(self):
        appemoji._loaded.clear()

    def test_files_and_names(self):
        names = [n for n, _g, _b in appemoji.LIST]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(design.ICONS), set(names))  # у каждого значка есть русское название и картинка
        self.assertEqual(set(design.ICONS), {p.stem for p in iconart.GLYPHS.glob("*.png")})
        for n in names:
            self.assertRegex(n, r"^[a-z0-9_]{2,32}$")
            p = appemoji.DIR / f"{n}.png"
            self.assertTrue(p.exists(), n)
            self.assertLess(p.stat().st_size, 256 * 1024)  # лимит Discord

    def test_fallback_and_sync(self):
        self.assertEqual(appemoji.get("📋"), "📋")
        self.assertEqual(appemoji.text("⚙️"), "⚙️")
        self.assertEqual(appemoji.get("🦄"), "🦄")
        bot = MagicMock()
        have = MagicMock(); have.name = "apps"; have.__str__ = lambda s: "<:apps:1>"
        bot.fetch_application_emojis = AsyncMock(return_value=[have])

        def created(name, image):
            e = MagicMock(); e.name = name
            return e
        bot.create_application_emoji = AsyncMock(side_effect=created)
        added = asyncio.run(appemoji.sync(bot))
        self.assertEqual(added, len(appemoji.LIST) - 1)  # «apps» уже был — не грузим повторно
        self.assertEqual(appemoji.text("📋"), "<:apps:1>")
        self.assertIsNot(appemoji.get("⚙️"), "⚙️")  # и с вариантным селектором, и без
        self.assertIsNot(appemoji.get("⚙"), "⚙")

    def test_offline(self):
        bot = MagicMock()
        bot.fetch_application_emojis = AsyncMock(side_effect=RuntimeError("нет приложения"))
        self.assertEqual(asyncio.run(appemoji.sync(bot)), 0)
        self.assertEqual(appemoji.get("📋"), "📋")


class FamilySets(unittest.IsolatedAsyncioTestCase):
    """Значки в стиле семьи: набор на стиль, в фоне, с потолком и уборкой."""

    def setUp(self):
        self.reset()
        self.addCleanup(self.reset)
        self.db, self.made, self.there, self.tasks, self.order = DB(":memory:"), [], {}, [], []
        self.guilds = {i: NS(id=i, unavailable=False) for i in (1, 2, 3)}
        self.hub = NS(restyle=AsyncMock())
        self.bot = NS(db=self.db, home_guilds=list(self.guilds.values()), is_home=lambda g: False, is_family=lambda g: True, get_guild=self.guilds.get,
                      family=lambda g: {"name": "Т"}, get_cog={"Hub": self.hub}.get, wait_until_ready=AsyncMock(), spawn=self.spawn,
                      fetch_application_emojis=AsyncMock(side_effect=lambda: list(self.there.values())),
                      create_application_emoji=AsyncMock(side_effect=self.create))
        for name, value in (("PAUSE", 0), ("LIST", appemoji.LIST[:3])):
            p = patch.object(appemoji, name, value)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def reset():
        for x in (appemoji._loaded, appemoji._sets, appemoji._guild, appemoji._queue, appemoji._own, appemoji._mine, appemoji._need):
            x.clear()
        appemoji._state.update(known=False, syncing=False, busy=False, total=0)

    def spawn(self, coro, name=None):
        self.tasks.append(asyncio.create_task(coro))
        return self.tasks[-1]

    async def create(self, name, image):
        self.assertTrue(image.startswith(b"\x89PNG"))
        self.assertRegex(name, r"^[a-z0-9_]{2,32}$")

        async def delete():
            del self.there[name]
        self.made.append(name)
        self.there[name] = MagicMock(delete=delete, __str__=lambda s: f"<:{name}:1>")
        self.there[name].name = name
        return self.there[name]

    def theme(self, gid, preset):
        design.save(self.db, gid, design.PRESETS[preset][1])

    async def done(self):
        while self.tasks:
            await self.tasks.pop()

    async def test_set_per_style(self):
        await appemoji.sync(self.bot)
        self.made.clear()
        self.assertIsNone(appemoji.want_set(self.bot, self.guilds[1]))  # своего оформления нет — золотые, ничего не грузим
        self.theme(1, "neon"), self.theme(2, "neon"), self.theme(3, "ice")
        a, b, c = (appemoji.want_set(self.bot, g) for g in self.guilds.values())
        self.assertEqual((a == b, a == c), (True, False))
        self.assertEqual(appemoji.text("🎩", self.guilds[1]), "<:shveicar:1>")  # пока набора нет — золотой
        await self.done()
        self.assertEqual(len(self.made), 6)  # два стиля по три значка
        self.assertEqual(appemoji.text("🎩", self.guilds[1]), f"<:t{a}_shveicar:1>")
        self.assertEqual(appemoji.text("🎩", 3), f"<:t{c}_shveicar:1>")
        self.assertEqual(appemoji.text("🎩"), "<:shveicar:1>")
        self.assertTrue({g.args[0].id for g in self.hub.restyle.await_args_list} >= {1, 2, 3})  # кнопки на стоящих панелях переставили
        self.made.clear()
        self.reset()  # перезапуск: всё уже в приложении
        await appemoji.sync(self.bot)
        appemoji.want_all(self.bot)
        await self.done()
        self.assertEqual((self.made, appemoji.text("🎩", 1)), ([], f"<:t{a}_shveicar:1>"))

    async def test_tidy(self):
        self.theme(1, "neon")
        a = appemoji.want_set(self.bot, self.guilds[1])
        await self.done()
        self.theme(1, "ice")
        b = appemoji.want_set(self.bot, self.guilds[1])
        await self.done()
        self.assertEqual(set(appemoji._sets), {a, b})  # сутки прежний набор ещё лежит
        self.guilds[1].unavailable = True
        with patch.object(appemoji, "KEEP_IDLE", 0):
            await appemoji._tidy(self.bot)
            self.assertEqual(set(appemoji._sets), {a, b})  # у Discord сбой — не удаляем ничего
            self.guilds[1].unavailable = False
            appemoji.want_all(self.bot)
            await self.done()
        self.assertEqual({n.split("_")[0] for n in self.there if appemoji.SET_NAME.fullmatch(n)}, {f"t{b}"})
        self.assertIn("shveicar", self.there)  # свои значки бота уборка не трогает

    async def test_no_room_and_refusals(self):
        self.theme(1, "neon")
        with patch.object(appemoji, "LIMIT", appemoji.SPARE + 5):  # 3 золотых уже есть, ещё 3 не влезут
            appemoji.want_set(self.bot, self.guilds[1])
            await self.done()
        self.assertEqual((len(self.there), appemoji.text("🎩", 1)), (3, "<:shveicar:1>"))
        self.bot.create_application_emoji.side_effect = fail(400)
        appemoji.want_all(self.bot)
        await self.done()
        self.assertEqual(appemoji.text("🎩", 1), "<:shveicar:1>")
        self.bot.create_application_emoji.side_effect = self.create
        appemoji.want_all(self.bot)
        await self.done()
        self.assertIn("<:t", appemoji.text("🎩", 1))

    async def test_buttons_take_family_icons(self):
        import importlib
        hub = importlib.import_module("cogs.hub")
        self.theme(1, "neon")
        h = appemoji.want_set(self.bot, self.guilds[1])
        await self.done()
        seen = []
        with patch.object(hub.appemoji, "get", lambda e, guild=None: seen.append(guild) or None):
            hub.panel_buttons("hub_lead", self.guilds[1]), hub.panel_buttons("hub_member", self.guilds[1]), hub.panel_buttons("ch_review", self.guilds[1])
            hub.cando_view(self.guilds[1])
        self.assertEqual({getattr(g, "id", None) for g in seen}, {1})
        self.assertTrue(h)

    def icon(self, gid, size=(90, 90), **own):
        """Семья заменила значки: own — {значок: цвет}."""
        old = design.saved(self.db, gid)
        names = {}
        for n, color in own.items():
            b = io.BytesIO()
            Image.new("RGB", size, color).save(b, "PNG")
            names[n], err = uploads.save_design(gid, "ic", b.getvalue())
            self.assertIsNone(err)
        design.save(self.db, gid, {**old, "own": {**old.get("own", {}), **names}})

    async def test_own_icons_do_not_reload_the_set(self):
        with tempfile.TemporaryDirectory() as d, patch.object(uploads, "DIR", pathlib.Path(d)):
            self.theme(1, "neon"), self.theme(2, "neon")
            appemoji.want_all(self.bot)
            await self.done()
            self.made.clear()
            self.hub.restyle.reset_mock()
            self.icon(1, help="red")
            a = appemoji.want_set(self.bot, self.guilds[1])
            await self.done()
            self.assertEqual(len(self.made), 1)  # один значок, а не весь набор
            self.assertRegex(self.made[0], r"^o[0-9a-f]{8}_help$")
            self.assertEqual(appemoji.text("❓", self.guilds[1]), f"<:{self.made[0]}:1>")
            self.assertEqual((appemoji.text("🎩", 1), appemoji.text("❓", 2)), (f"<:t{a}_shveicar:1>", f"<:t{a}_help:1>"))  # остальные и чужая семья — прежние
            self.assertEqual({c.args[0].id for c in self.hub.restyle.await_args_list}, {1})  # кнопки переставлены
            mine = self.made[0]
            appemoji._own.clear()  # перезапуск: значок уже в приложении
            self.there["o12345678_moё"] = MagicMock()  # похоже, но не наше
            self.there["o12345678_moё"].name = "o12345678_moё"
            await appemoji.sync(self.bot)
            appemoji.want_all(self.bot)
            await self.done()
            self.assertEqual((self.made, list(appemoji._own)), ([mine], [mine]))
            self.hub.restyle.reset_mock()
            design.undo(self.db, 1)  # «Вернуть прошлый»
            appemoji.want_set(self.bot, self.guilds[1])
            await self.done()
            self.assertEqual(appemoji.text("❓", 1), f"<:t{a}_help:1>")
            self.hub.restyle.assert_awaited()
            self.assertIn(mine, self.there)  # сутки лежит: вдруг передумают
            with patch.object(appemoji, "KEEP_IDLE", 0):
                await appemoji._tidy(self.bot)
            self.assertEqual({n for n in self.there if n.startswith("o")}, {"o12345678_moё"})
            self.assertTrue(appemoji._full(a))

    async def test_own_icon_keeps_gold_buttons(self):
        """Заменили один значок, стиль не трогали — остальные кнопки остаются золотыми, новый набор не грузится."""
        with tempfile.TemporaryDirectory() as d, patch.object(uploads, "DIR", pathlib.Path(d)):
            self.icon(1, help="red")
            self.assertIsNone(appemoji.want_set(self.bot, self.guilds[1]))
            await self.done()
            self.assertEqual((appemoji.text("🎩", 1), len(self.made)), ("<:shveicar:1>", 4))  # три золотых и один свой
            self.assertIn("<:o", appemoji.text("❓", 1))

    async def test_own_icon_without_room(self):
        with tempfile.TemporaryDirectory() as d, patch.object(uploads, "DIR", pathlib.Path(d)), patch.object(appemoji, "LIMIT", appemoji.SPARE + 4):
            self.icon(1, help="red", home="blue")
            appemoji.want_set(self.bot, self.guilds[1])
            await self.done()
            self.assertEqual(sum(n.startswith("o") for n in self.there), 1)  # второму места нет — на кнопке обычный

    def test_names_fit(self):
        for n, _g, _b in appemoji.LIST:
            self.assertLessEqual(len(f"t{'0' * 8}_{n}"), 32)


if __name__ == "__main__":
    unittest.main()
