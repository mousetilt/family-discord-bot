"""Решённая заявка уходит из канала заявок в архив; открытые остаются."""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from core.db import DB


class Archive(unittest.TestCase):
    def test_archive(self):
        from cogs.applications import Applications
        tmp = tempfile.TemporaryDirectory()
        db = DB(os.path.join(tmp.name, "t.db"))
        try:
            bot = MagicMock()
            bot.db = db
            review, arch = MagicMock(), MagicMock()
            review.id, arch.id = 1, 2
            part = MagicMock()
            part.delete = AsyncMock()
            review.get_partial_message.return_value = part
            sent = MagicMock()
            sent.id = 999
            arch.send = AsyncMock(return_value=sent)
            bot.ch.side_effect = lambda g, k: {"review": review, "app_archive": arch}.get(k)
            bot.embed.return_value = MagicMock()
            cog = Applications.__new__(Applications)
            cog.bot = bot
            g = MagicMock()
            g.id = 5
            g.get_member.return_value = None
            ok = db.q("INSERT INTO applications(guild_id,user_id,status,message_id) VALUES(5,10,'accepted',111)").lastrowid
            op = db.q("INSERT INTO applications(guild_id,user_id,status,message_id) VALUES(5,11,'new',112)").lastrowid
            import cogs.applications as A
            old_embed, A.app_embed = A.app_embed, MagicMock(return_value=MagicMock())
            self.addCleanup(setattr, A, "app_embed", old_embed)
            self.assertTrue(asyncio.run(cog.archive(g, ok)))
            self.assertFalse(asyncio.run(cog.archive(g, op)))  # открытая — остаётся
            r = db.one("SELECT * FROM applications WHERE id=?", ok)
            self.assertEqual((r["archived"], r["message_id"]), (1, 999))
            part.delete.assert_awaited_once()
            self.assertFalse(asyncio.run(cog.archive(g, ok)))  # второй раз — нет
        finally:
            db.c.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
