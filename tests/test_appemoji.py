import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from core import appemoji


class AppEmoji(unittest.TestCase):
    def tearDown(self):
        appemoji._loaded.clear()

    def test_files_and_names(self):
        names = [n for n, _g, _b in appemoji.LIST]
        self.assertEqual(len(names), len(set(names)))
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


if __name__ == "__main__":
    unittest.main()
