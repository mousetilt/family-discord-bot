"""Кто где работает: места, отметка кнопкой, таблица, речь, настройки."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock

from cogs import control
from cogs import jobs as jb
from cogs import server_setup
from core import config, portable
from core import family as fam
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

    # ---------- показывать ли людей не из семьи ----------
    def with_guest(self):
        """Настройка — как в жизни, из базы; Петя (семья) и Гость (не из семьи) работают в одном месте."""
        self.bot.feature.side_effect = lambda g, key: fam.feature(self.db, g.id, key)
        self.bot.spawn.side_effect = lambda coro, name=None: coro.close()
        self.people[9] = member(9, "Гость")
        self.click(1, 0)
        self.click(9, 0)

    def board(self):
        e = jb.board_embed(self.bot, self.guild)
        return e.description + "\n" + "\n".join(f"{f.name} {f.value}" for f in e.fields)

    def show(self, who, may=True):
        inter = MagicMock()
        inter.guild, inter.user = self.guild, self.people[1]
        inter.client.has.return_value = may
        inter.response.send_message = AsyncMock()

        async def go():
            if await jb.Jobs.show_cmd._check_can_run(inter):
                await jb.Jobs.show_cmd.callback(self.cog, inter, who)
        asyncio.run(go())
        return inter.response.send_message.call_args.args[0]

    def test_guests_shown_by_default(self):
        self.with_guest()
        text = self.board()
        self.assertIn("<@9> · 🤝 не из семьи", text)
        self.assertIn("Отметились: **2**", text)
        self.assertIn("может любой на сервере", text)

    def test_family_only(self):
        self.with_guest()
        fam.set_action(self.db, 10, "jobs", "guests", False)
        text = self.board()
        self.assertIn("<@1>", text)
        self.assertNotIn("<@9>", text)
        self.assertIn("Отметились: **1**", text)
        self.assertIn("только семья", text)
        self.assertNotIn("может любой", text)
        self.assertNotIn("<@9>", self.cog.speech(self.guild))  # /работа кто и речь — как в таблице
        self.assertNotIn("<@9>", self.cog.speech(self.guild, "фарм"))
        self.assertIn("не видно", self.click(9, 1))  # человек понимает, почему себя не нашёл
        self.assertNotIn("не видно", self.click(1, 1))
        self.db.q("UPDATE member_jobs SET job='Старое место' WHERE user_id=9")
        self.assertEqual(jb.roster(self.bot, self.guild)[3], [])  # и в «Другие места» не просачивается
        fam.set_action(self.db, 10, "jobs", "guests", True)
        self.assertIn("<@9>", self.board())  # отметка не удалялась — вернули показ, она на месте

    def test_show_command(self):
        self.with_guest()
        self.assertIn("Скрыл отметок: **1**", self.show("family"))
        self.assertNotIn("<@9>", self.board())
        self.cog.refresh.assert_called_with(self.guild)
        self.assertIn("все, кто отметился", self.show("all"))
        self.assertIn("<@9>", self.board())
        self.db.q("DELETE FROM member_jobs WHERE user_id=9")
        self.assertIn("некого", self.show("family"))

    def test_show_command_only_for_lead(self):
        self.with_guest()
        self.assertIn("Недостаточно прав", self.show("family", may=False))
        self.assertIn("<@9>", self.board())

    def test_settings_switch_redraws_table(self):
        self.with_guest()
        self.bot.get_cog.side_effect = {"Jobs": self.cog}.get
        self.cog.refresh.reset_mock()  # with_guest сам нажимал кнопки
        control.module_changed(self.bot, self.guild, "garage")
        self.cog.refresh.assert_not_called()
        control.module_changed(self.bot, self.guild, "jobs")
        self.cog.refresh.assert_called_once_with(self.guild)
        self.cog.refresh.reset_mock()
        fam.set_module(self.db, 10, "jobs", False)  # модуль выключен — таблицу не трогаем
        control.module_changed(self.bot, self.guild, "jobs")
        self.cog.refresh.assert_not_called()

    def test_setting_travels_with_export(self):
        self.assertIn("guests", MODULES["jobs"][1])
        self.assertTrue(portable.portable("mod:jobs:guests"))


if __name__ == "__main__":
    unittest.main()
