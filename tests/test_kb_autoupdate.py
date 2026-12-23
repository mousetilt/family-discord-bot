"""База юриста сама проверяется раз в сутки: что появилось, пропало, изменилось → одно сообщение в канал юриста."""
import asyncio
import time
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import lawyer as lw
from core.db import DB
from core.family import MODULES
from core.legal import change_report

OLD = """Уголовный кодекс
Статья 1. Убийство карается лишением свободы на срок 10 лет.
Статья 2. Кража карается штрафом в размере 50 000 рублей.
Статья 3. Угон транспорта карается лишением свободы на срок 3 года."""
NEW = """Уголовный кодекс
Статья 1. Убийство карается лишением свободы на срок 12 лет.
Статья 2. Кража карается штрафом в размере 50 000 рублей.
Статья 4. Незаконная охота карается штрафом в размере 20 000 рублей."""


class Report(unittest.TestCase):
    def test_articles(self):
        rep = "\n".join(change_report(OLD, NEW))
        self.assertIn("➕ появилось (1): Статья 4. Незаконная охота", rep)
        self.assertIn("➖ пропало (1): Статья 3. Угон", rep)
        self.assertIn("✏️ изменено (1): Статья 1.", rep)
        self.assertNotIn("Статья 2", rep)

    def test_plain_text_and_noise(self):
        old = "Правила семьи\nНельзя оскорблять родных собеседника в любом чате\n12:00"
        new = "Правила семьи\nНельзя оскорблять родных собеседника в любом чате\nЗапрещено сливать информацию семьи посторонним\n13:05"
        rep = change_report(old, new)
        self.assertEqual(len(rep), 1)
        self.assertIn("➕ появилось", rep[0])
        self.assertIn("сливать информацию", rep[0])
        self.assertEqual(change_report(old, old.replace("12:00", "15:00")), [])  # время на странице — не изменение

    def test_module(self):
        self.assertIn("update", MODULES["lawyer"][1])


class Flow(unittest.TestCase):
    def setUp(self):
        bot = self.bot = MagicMock()
        bot.db = DB(":memory:")
        g = self.g = MagicMock()
        g.id = 5
        bot.home_guilds = [g]
        self.cog = lw.Lawyer(bot)
        bot.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) "
                 "VALUES(5, 'УК', 'https://f/threads/1/', 'law', ?, '2000-01-01')", OLD)
        self.row = bot.db.one("SELECT * FROM kb_docs")

    def test_save_and_post(self):
        self.assertTrue(self.cog.save_fetched(self.row, NEW))
        self.assertEqual(self.bot.db.one("SELECT content FROM kb_docs")["content"], NEW)
        row = self.bot.db.one("SELECT * FROM kb_docs")
        self.assertFalse(self.cog.save_fetched(row, NEW))  # не изменился — отчёта нет
        ch = MagicMock()
        ch.send = AsyncMock()
        self.bot.ch.return_value = ch
        self.bot.is_home.return_value = True
        asyncio.run(self.cog.post_changes(self.g))  # круг пройден (документ свежий) — отчёт уходит
        field = self.bot.embed.return_value.add_field.call_args.kwargs
        self.assertIn("Статья 4", field["value"])
        self.assertEqual(self.bot.db.one("SELECT COUNT(*) n FROM kb_changes WHERE posted=0")["n"], 0)
        ch.send.reset_mock()
        asyncio.run(self.cog.post_changes(self.g))
        ch.send.assert_not_awaited()  # второй раз то же не шлём

    def test_error_page_does_not_wipe(self):
        self.assertFalse(self.cog.save_fetched(self.row, "Ошибка"))
        self.assertEqual(self.bot.db.one("SELECT content FROM kb_docs")["content"], OLD)

    def test_waits_for_circle(self):
        self.cog.save_fetched(self.row, NEW)
        self.bot.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) "
                      "VALUES(5, 'КоАП', 'https://f/threads/2/', 'law', 'x', '2000-01-01')")
        self.bot.is_home.return_value = True
        ch = MagicMock()
        ch.send = AsyncMock()
        self.bot.ch.return_value = ch
        asyncio.run(self.cog.post_changes(self.g))
        ch.send.assert_not_awaited()  # круг не пройден и изменения свежие — копим, чтобы не спамить
        self.bot.db.q("UPDATE kb_changes SET ts=?", int(time.time()) - 7 * 3600)
        asyncio.run(self.cog.post_changes(self.g))
        ch.send.assert_awaited()


class Practice(unittest.TestCase):
    """«Практика» — жалоба + решение: перезаписывать её постами автора нельзя (так терялось решение)."""

    def setUp(self):
        bot = self.bot = MagicMock()
        bot.db = DB(":memory:")
        self.g = MagicMock()
        self.g.id = 5
        bot.home_guilds = [self.g]
        bot.is_home.return_value = True
        self.cog = lw.Lawyer(bot)
        ok = "Раздел: Жалобы. Итог: рассмотрено. Тема: u\nЗаявление (A):\nтекст\n\nРешение / ответ (B):\nотказано"
        for i, (cat, content, ts) in enumerate([("practice", ok, "2000-01-01"), ("practice", "только жалоба", None),
                                                ("law", OLD, "2000-01-01")], 1):
            bot.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) VALUES(5,?,?,?,?,?)",
                     f"д{i}", f"https://forum.russia.online/threads/{i}/", cat, content, ts)

    def test_due_only_broken_practice(self):
        due = [r["title"] for r in self.cog.due_docs(self.g, 10)]
        self.assertEqual(due, ["д3", "д2"])  # целая практика не перекачивается, повреждённая — после законов

    def test_practice_via_forumwatch_and_silent(self):
        fw = MagicMock()
        fw.practice_doc = AsyncMock(return_value="Раздел: X. Итог: Y. Тема: u\nЗаявление:\nт\n\nРешение / ответ:\nр")
        fw.fetch_doc = AsyncMock()
        self.bot.get_cog.return_value = fw
        r = self.bot.db.one("SELECT * FROM kb_docs WHERE title='д2'")
        text = asyncio.run(self.cog.fetch_for(self.g, r, None, True))
        fw.practice_doc.assert_awaited_once_with(self.g, 2)
        fw.fetch_doc.assert_not_awaited()
        self.assertFalse(self.cog.save_fetched(r, text))  # восстановили молча
        self.assertTrue(self.bot.db.one("SELECT content FROM kb_docs WHERE title='д2'")["content"].startswith("Раздел:"))
        self.assertEqual(self.bot.db.one("SELECT COUNT(*) n FROM kb_changes")["n"], 0)


if __name__ == "__main__":
    unittest.main()
