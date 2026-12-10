"""Кто где работает: места, отметка кнопкой, таблица, речь, настройки."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import jobs as jb
from cogs import server_setup
from core import config, portable
from core.db import DB
from core.family import MODULES


def member(uid, name):
    m = MagicMock()
    m.id, m.display_name, m.bot, m.mention = uid, name, False, f"<@{uid}>"
    return m


class Parse(unittest.TestCase):
    def test_parse_and_find(self):
        self.assertEqual(jb.parse_jobs("🚓 МВД, Больница; мвд\nФСБ"), ["🚓 МВД", "Больница", "ФСБ"])
        self.assertEqual(len(jb.parse_jobs(",".join(str(i) for i in range(30)))), jb.MAX_JOBS)
        self.assertEqual(jb.find_job(jb.DEFAULT_JOBS, "мвд"), "🚓 МВД")
        self.assertEqual(jb.find_job(jb.DEFAULT_JOBS, "следственный"), "⚖️ Следственный комитет")
        self.assertEqual(jb.find_job(jb.DEFAULT_JOBS, "Вести"), "📰 Вести")
        self.assertIsNone(jb.find_job(jb.DEFAULT_JOBS, "пожарные"))
        self.assertIsNone(jb.find_job(jb.DEFAULT_JOBS, ""))

    def test_wiring(self):
        self.assertIn("cogs.jobs", config.EXTENSIONS)
        self.assertIn("jobs", MODULES)
        self.assertEqual(server_setup.AUTO_CHANNELS["jobs"], "jobs")
        keys = [k for cat in config.STRUCTURE for _, k, *_ in cat["channels"]]
        self.assertIn("jobs", keys)
        self.assertTrue(portable.portable("jobs:list") if hasattr(portable, "portable") else
                        "jobs:list" in portable.KEYS)
        self.assertLessEqual(len(jb.board_view(jb.DEFAULT_JOBS).children), 25)


class Flow(unittest.TestCase):
    def setUp(self):
        self.db = DB(":memory:")
        self.db.c.executescript(jb.SCHEMA)
        self.bot = MagicMock()
        self.bot.db = self.db
        self.bot.in_family.return_value = True
        self.bot.is_family.return_value = True
        self.bot.feature.return_value = True
        self.bot.rank_index.return_value = 5
        self.people = {1: member(1, "Петя"), 2: member(2, "Вася"), 3: member(3, "Коля")}
        self.guild = MagicMock()
        self.guild.id = 10
        self.guild.get_member.side_effect = self.people.get
        self.bot.family_members.return_value = list(self.people.values())
        self.bot.embed.side_effect = lambda title, desc, color, guild: __import__("discord").Embed(
            title=title, description=desc)
        self.db.q("INSERT INTO applications(guild_id, user_id, nick, static_id, status) VALUES(10, 1, 'Petr_Ulyanov', "
                  "'123', 'accepted')")
        self.cog = jb.Jobs.__new__(jb.Jobs)
        self.cog.bot, self.cog.locks, self.cog.dirty = self.bot, {}, set()
        self.cog.refresh = AsyncMock()

    def click(self, uid, i):
        inter = MagicMock()
        inter.guild, inter.user = self.guild, self.people[uid]
        inter.response.send_message = AsyncMock()
        asyncio.run(self.cog.pick(inter, i))
        return inter.response.send_message.call_args.args[0]

    def test_pick_change_and_table(self):
        mvd = jb.DEFAULT_JOBS.index("🚓 МВД")
        self.assertIn("МВД", self.click(1, mvd))
        self.cog.set_post_direct = None
        self.db.q("UPDATE member_jobs SET post='лейтенант' WHERE user_id=1")
        self.click(1, mvd)  # то же место — должность остаётся
        self.assertEqual(self.db.one("SELECT post FROM member_jobs WHERE user_id=1")["post"], "лейтенант")
        self.assertIn("было: 🚓 МВД", self.click(1, 0))  # сменил — должность сбросилась
        self.assertIsNone(self.db.one("SELECT post FROM member_jobs WHERE user_id=1")["post"])
        self.click(2, mvd)
        jobs, by, missing, other = jb.roster(self.bot, self.guild)
        self.assertIn("ID 123", by[jobs[0]][0][1])  # старое имя из анкеты не показываем
        self.assertNotIn("Petr_Ulyanov", by[jobs[0]][0][1])
        self.assertEqual([m.display_name for m in missing], ["Коля"])
        e = jb.board_embed(self.bot, self.guild)
        self.assertIn("<@3>", e.fields[-1].value)
        self.assertIn("МВД", self.cog.speech(self.guild, "мвд"))
        self.assertIn("<@2>", self.cog.speech(self.guild, "мвд"))
        self.assertIn("Фарм", self.cog.speech(self.guild, None, self.people[1]))
        self.assertIn("не отметил", self.cog.speech(self.guild, None, self.people[3]))

    def test_outsider_and_custom_list(self):
        guest = member(9, "Гость")
        self.people[9] = guest
        self.assertIn("Записал", self.click(9, 0))  # отмечаться может любой на сервере, не только семья
        jobs, by, missing, other = jb.roster(self.bot, self.guild)
        self.assertIn("не из семьи", by[jobs[0]][0][1])
        self.assertNotIn(guest, missing)  # «не отметились» — только семья
        self.db.q("DELETE FROM member_jobs WHERE user_id=9")
        self.db.gset(10, "jobs:list", "Такси, Шахта")
        self.assertIn("Такси", self.click(2, 0))
        self.assertIn("уже нет", self.click(2, 5))
        self.db.gset(10, "jobs:list", "Шахта, Завод")
        jobs, by, missing, other = jb.roster(self.bot, self.guild)
        self.assertEqual(len(other), 1)  # место удалили — отметка не теряется, видна в «Другие места»


if __name__ == "__main__":
    unittest.main()
