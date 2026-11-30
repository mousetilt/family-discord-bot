"""Картинка в /объявление и /распределение: проверка файла и вставка в embed."""
import asyncio
import inspect
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cogs import choices, staff
from core.botcore import attach_image, image_error


class Image(unittest.TestCase):
    def test_checks(self):
        self.assertIsNone(image_error(None))
        self.assertIsNone(image_error(SimpleNamespace(content_type="image/png", filename="a.png", size=1000)))
        self.assertIsNone(image_error(SimpleNamespace(content_type=None, filename="Фото.JPG", size=1000)))
        self.assertIn("картинку", image_error(SimpleNamespace(content_type="application/pdf", filename="a.pdf", size=1)))
        self.assertIn("10 МБ", image_error(SimpleNamespace(content_type="image/png", filename="a.png",
                                                            size=11 * 1024 * 1024)))

    def test_attach(self):
        e = discord.Embed(title="x")
        f = discord.File(__file__, filename="pic.png")
        att = SimpleNamespace(to_file=AsyncMock(return_value=f))
        self.assertIs(asyncio.run(attach_image(e, att)), f)
        self.assertEqual(e.image.url, "attachment://pic.png")
        self.assertIsNone(asyncio.run(attach_image(e, None)))

    def test_commands_take_image(self):
        self.assertIn("image", inspect.signature(staff.Staff.announce.callback).parameters)
        self.assertIn("image", inspect.signature(choices.Choices.choice_cmd.callback).parameters)
        self.assertFalse(next(p for p in staff.Staff.announce.parameters if p.name == "image").required)


if __name__ == "__main__":
    unittest.main()
