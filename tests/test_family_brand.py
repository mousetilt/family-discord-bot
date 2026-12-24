"""Оформление домашней семьи: картинки из герба, карточка на узоре, одноразовая установка на сервер."""
import asyncio
import io
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))

import discord
from PIL import Image

from cogs import hub, server_setup
from core import config, images
from core.db import DB

HOME, OTHER = 10, 20


class Pictures(unittest.TestCase):
    def test_sizes(self):
        for name, size in (("emblem.png", (1024, 1024)), ("family/icon.png", (1024, 1024)), ("banner.png", (960, 540)),
                           ("splash.png", (1920, 1080)), ("family/arch.png", (512, 512)), ("welcome_bg.png", images.CARD_SIZE)):
            with Image.open(config.ASSETS / name) as im:
                self.assertEqual(im.size, size, name)

    def test_card_is_readable(self):
        """На бордовом текст светлый, девушка справа не задета даже длинным именем."""
        png = images.welcome_card(None, "Новый член семьи", "Константин Константинопольский-Заречный", "Принят в семью " * 9)
        im = Image.open(io.BytesIO(png.getvalue() if hasattr(png, "getvalue") else png)).convert("RGB")
        self.assertEqual(im.size, images.CARD_SIZE)
        bg = images.card_background("default").convert("RGB")
        name = im.crop((296, 138, 736, 215)).convert("L")
        self.assertGreater(max(name.getdata()), 215)
        self.assertLess(sorted(bg.crop((296, 138, 736, 215)).convert("L").getdata())[-1], 90)  # узор под текстом приглушён
        box = (760, 30, 1080, 370)
        self.assertEqual(list(im.crop(box).getdata()), list(bg.crop(box).getdata()))

    def test_emoji_fits_discord_limit(self):
        self.assertLess(len(hub.emoji_png(config.ASSETS / "family" / "icon.png")), 256 * 1024)


class Install(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.db.set("home_guild", HOME)
        self.bot = MagicMock()
        self.bot.db = self.db
        self.bot.is_home.side_effect = lambda g: g.id == HOME
        self.bot.user.edit = AsyncMock()
        self.bot.embed.side_effect = lambda title, body, color, guild: discord.Embed(title=title, description=body)
        self.bot.rules_text.return_value, self.bot.welcome_text.return_value = "правила", "о семье"
        self.msg = MagicMock(edit=AsyncMock())
        self.channel = MagicMock()
        self.channel.get_partial_message.return_value = self.msg
        self.bot.ch.return_value = self.channel
        self.apps = MagicMock(post_panels=AsyncMock())
        self.bot.get_cog.side_effect = {"Applications": self.apps}.get
        self.cog = server_setup.ServerSetup.__new__(server_setup.ServerSetup)
        self.cog.bot = self.bot

    def guild(self, gid):
        g = MagicMock(spec=discord.Guild)
        g.id, g.features, g.edit, g.name = gid, ["BANNER"], AsyncMock(), "Семья"
        self.db.gset(gid, "panel:rules", 1)
        self.db.gset(gid, "panel:welcome", 2)
        return g

    def test_once_on_home(self):
        g = self.guild(HOME)
        self.assertTrue(asyncio.run(self.cog.refresh_brand(g)))
        sent = {k: v for c in g.edit.await_args_list for k, v in c.kwargs.items()}
        self.assertEqual(sent["icon"], (config.ASSETS / "family" / "icon.png").read_bytes())
        self.assertEqual(sent["banner"], (config.ASSETS / "banner.png").read_bytes())
        self.assertNotIn("splash", sent)  # заставка — только если у сервера есть такая возможность
        self.assertEqual(self.db.gget(HOME, "family:color"), server_setup.BRAND_COLOR)
        self.assertEqual(self.msg.edit.await_count, 2)
        self.assertTrue(all(c.kwargs["attachments"] for c in self.msg.edit.await_args_list))
        self.apps.post_panels.assert_awaited_once_with(g, True)
        g.edit.reset_mock()
        self.assertFalse(asyncio.run(self.cog.refresh_brand(g)))  # второй раз — ничего
        g.edit.assert_not_awaited()

    def test_own_color_stays(self):
        g = self.guild(HOME)
        self.db.gset(HOME, "family:color", "112233")
        asyncio.run(self.cog.refresh_brand(g))
        self.assertEqual(self.db.gget(HOME, "family:color"), "112233")

    def test_other_family_untouched(self):
        g = self.guild(OTHER)
        self.assertFalse(asyncio.run(self.cog.refresh_brand(g)))
        g.edit.assert_not_awaited()
        self.assertIsNone(self.db.gget(OTHER, "family:color"))


if __name__ == "__main__":
    unittest.main()
