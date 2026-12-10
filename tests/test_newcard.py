import io
import unittest

from PIL import Image

from cogs.applications import card_name
from core import images, uploads


class NewCard(unittest.TestCase):
    def test_name_with_family_surname(self):
        self.assertEqual(card_name({"name": "Легасовы"}, "Андрей_Егоров"), "Андрей Легасов")
        self.assertEqual(card_name({"name": "Ульяновы"}, "Анна Фатеева"), "Анна Ульянова")
        self.assertEqual(card_name({"name": "Ульяновы"}, "Никита_Петров"), "Никита Ульянов")
        self.assertEqual(card_name({"name": "Black Rose"}, "Ivan_Ivanov"), "Ivan Ivanov")  # фамилию не вывести
        self.assertEqual(card_name({"name": "Black Rose"}, "", "Вася Пупкин [12]"), "Вася Пупкин")

    def test_backgrounds(self):
        for src in (None, "default"):
            self.assertEqual(images.card_background(src).size, images.CARD_SIZE)
        buf = io.BytesIO()
        Image.new("RGB", (1600, 900), (200, 30, 30)).save(buf, "PNG")
        own = images.card_background(buf.getvalue())
        self.assertEqual(own.size, images.CARD_SIZE)
        png = images.welcome_card(None, "Новый член семьи", "Андрей Легасов", "Добро пожаловать!", None)
        self.assertEqual(Image.open(io.BytesIO(png.getvalue() if hasattr(png, "getvalue") else png)).size,
                         images.CARD_SIZE)

    def test_kind(self):
        self.assertIn("newcard", uploads.KINDS)
        self.assertEqual(uploads.recommended("card"), "1100×400 (11:4)")


if __name__ == "__main__":
    unittest.main()


class CardBg(unittest.TestCase):
    def test_card_bg(self):
        from core.db import DB
        db = DB(":memory:")
        db.set("home_guild", 5)
        self.assertEqual(uploads.card_bg(db, 5), "default")  # домашняя — герб Ульяновых
        self.assertIsNone(uploads.card_bg(db, 6))  # чужая семья без своей картинки — тёмный фон
        db.gset(6, "img:newcard", "none")
        self.assertIsNone(uploads.card_bg(db, 6))
