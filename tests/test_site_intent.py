"""«Швейцар, дай ссылку на сайт» — без ИИ, личная ссылка в ЛС."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from cogs.assistant import Assistant, site_intent  # noqa: E402


class Intent(unittest.TestCase):
    def test_phrases(self):
        for t in ("дай ссылку на сайт", "скинь мой кабинет", "где сайт бота?", "открой панель на сайте",
                  "мой кабинет"):
            self.assertTrue(site_intent(t), t)
        for t in ("найди на сайте форума жалобу", "включи музыку", "сайт форума упал", "дай денег"):
            self.assertFalse(site_intent(t), t)

    def test_dm_link(self):
        cog = Assistant.__new__(Assistant)
        bot = cog.bot = MagicMock()
        web = MagicMock()
        web.started = 1
        web.base_url.return_value = "https://site"
        web.can_manage.return_value = False
        bot.get_cog.return_value = web
        ctx = MagicMock()
        ctx.author.id, ctx.author.guild.id, ctx.author.display_name = 7, 5, "Даша"
        ctx.author.send = AsyncMock()
        send = AsyncMock()
        out = asyncio.run(cog.site_link(ctx, send))
        self.assertIn("личные", out)
        view = ctx.author.send.call_args.kwargs["view"]
        self.assertEqual(len(view.children), 1)  # рядовому — только кабинет
        self.assertIn("/magic?t=", view.children[0].url)
        self.assertIn("ЛС", send.call_args.kwargs["content"])


if __name__ == "__main__":
    unittest.main()
