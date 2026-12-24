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
        # журнал — себе, а не в вывод: переполненный вывод замирал посреди теста, и «за минуту» превращалось в «за две»
        with self.assertLogs("family-bot.setup", "WARNING") as log:
            for i in range(5):
                asyncio.run(self.cog.on_guild_channel_delete(self.chan(200 + i)))
        self.assertIn("подряд", log.output[0])
        self.assertFalse(layout.chan_off(self.db, self.g, "logs"))  # 4-е и дальше — похоже на снос
        # С-142: и первые три, помеченные до того, как стало ясно, что это снос, — снова создаются
        self.assertEqual(self.db.all("SELECT key FROM guild_settings WHERE key LIKE 'choff:%'"), [])
        self.assertIn("похоже на снос", str(self.bot.log.await_args_list[-1]))

    def test_other_roles_are_not_counted(self):
        for i in range(5):  # роли, которых бот не знает: удаляют свои старые — это не снос
            asyncio.run(self.cog.on_guild_role_delete(self.role(800 + i)))
        self.db.gset(7, "role:senior", 300)
        asyncio.run(self.cog.on_guild_role_delete(self.role(300)))
        self.assertTrue(layout.role_off(self.db, self.g, "senior"))

    def role(self, rid):
        r = MagicMock()
        r.id, r.name, r.guild = rid, "Роль", self.g
        return r

    def test_role(self):
        self.db.gset(7, "role:senior", 300)
        r = MagicMock()
        r.id, r.name, r.guild = 300, "Старший", self.g
        asyncio.run(self.cog.on_guild_role_delete(r))
        self.assertIsNone(self.db.gget(7, "role:senior"))
        self.assertTrue(layout.role_off(self.db, self.g, "senior"))


if __name__ == "__main__":
    unittest.main()
