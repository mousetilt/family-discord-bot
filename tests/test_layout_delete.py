"""Семья сама удалила канал/роль бота — бот запоминает «не нужен» и сборка их не пересоздаёт; снос сервера — нет."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from core import layout
from core.db import DB


class Delete(unittest.TestCase):
    def setUp(self):
        import tempfile, os
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(os.path.join(self.tmp.name, "t.db"))
        from cogs.server_setup import ServerSetup
        self.bot = MagicMock()
        self.bot.db = self.db
        self.bot.is_family.return_value = True
        self.bot.log = AsyncMock()
        self.cog = ServerSetup.__new__(ServerSetup)
        self.cog.bot = self.bot
        self.g = MagicMock()
        self.g.id = 7
        self.g.get_role.side_effect = lambda x: None

    def tearDown(self):
        self.db.c.close()
        self.tmp.cleanup()

    def chan(self, cid, name="войс"):
        c = MagicMock()
        c.id, c.name, c.guild = cid, name, self.g
        return c

    def test_channel(self):
        self.db.gset(7, "ch:meeting", 100)
        asyncio.run(self.cog.on_guild_channel_delete(self.chan(100)))
        self.assertIsNone(self.db.gget(7, "ch:meeting"))
        self.assertTrue(layout.chan_off(self.db, self.g, "meeting"))
        asyncio.run(self.cog.on_guild_channel_delete(self.chan(555)))  # не наш — ничего

    def test_mass_delete_not_marked(self):
        for i, k in enumerate(("meeting", "news", "rules", "afk", "logs")):
            self.db.gset(7, f"ch:{k}", 200 + i)
        for i in range(5):
            asyncio.run(self.cog.on_guild_channel_delete(self.chan(200 + i)))
        self.assertFalse(layout.chan_off(self.db, self.g, "logs"))  # 4-е и дальше — похоже на снос

    def test_role(self):
        self.db.gset(7, "role:senior", 300)
        r = MagicMock()
        r.id, r.name, r.guild = 300, "Старший", self.g
        asyncio.run(self.cog.on_guild_role_delete(r))
        self.assertIsNone(self.db.gget(7, "role:senior"))
        self.assertTrue(layout.role_off(self.db, self.g, "senior"))


if __name__ == "__main__":
    unittest.main()
