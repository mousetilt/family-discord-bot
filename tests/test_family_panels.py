"""Живые панели семьи: уведомления, работа, обращения, заявка, отношения, состав. Без сети и Discord."""
import asyncio
import datetime as dt
import io
import os
import pathlib
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402
from PIL import Image  # noqa: E402

from cogs import applications  # noqa: E402
from core import family, livepanel, panelart, uploads  # noqa: E402
from core.names import short_names  # noqa: E402
from tests.test_fix_d2 import GID, offline_bot  # noqa: E402

HOME = 99


def http_error(cls=discord.HTTPException, status=500):
    return cls(MagicMock(status=status, reason="x"), "сбой")


class Role:
    def __init__(self, g, rid, name, position=5):
        self.g, self.id, self.name, self.position, self.managed, self.mention = g, rid, name, position, False, f"<@&{rid}>"
        self.permissions = discord.Permissions.none()

    @property
    def members(self):
        return [m for m in self.g.members if self in m.roles]

    def __ge__(self, other):
        return self.position >= other.position

    def is_default(self):
        return False


class Channel:
    """Канал панели: помнит, что отправили и как поправили. gone — сообщение удалили руками."""

    def __init__(self, cid):
        self.id, self.sent, self.edits, self.files, self.gone, self.error = cid, [], [], True, False, None
        self.mention, self.name = f"<#{cid}>", f"канал-{cid}"

    def permissions_for(self, _):
        return discord.Permissions(attach_files=self.files)

    async def send(self, content=None, **kw):
        self.sent.append(kw)
        self.gone = False
        return MagicMock(id=self.id * 100 + len(self.sent))

    async def fetch_message(self, mid):
        if self.gone or not self.sent:
            raise http_error(discord.NotFound, 404)
        return MagicMock(id=mid, delete=AsyncMock())

    def get_partial_message(self, mid):
        async def edit(**kw):
            if self.gone:
                raise http_error(discord.NotFound, 404)
            if self.error:
                raise self.error
            self.edits.append(kw)
        return MagicMock(edit=edit)


def words(kw):
    """Весь текст эмбеда одной строкой."""
    e = kw["embed"]
    return "\n".join(filter(None, [e.title, e.description] + [f"{f.name}\n{f.value}" for f in e.fields]))


def picture(kw):
    """Картинка панели или None: при отправке — file, при правке — attachments."""
    f = kw.get("file") or next(iter(kw.get("attachments") or []), None)
    if f is None:
        return None
    f.fp.seek(0)
    return Image.open(io.BytesIO(f.fp.read()))


def buttons(kw):
    return [c["custom_id"] for row in kw["view"].to_components() for c in row["components"]]


class Case(unittest.IsolatedAsyncioTestCase):
    """Подключённая (не главная) семья на настоящем FamilyBot: база в памяти, роли, люди и каналы."""
    ROLES: dict = {}
    CHANNELS: tuple = ()

    def setUp(self):
        for box in (livepanel._reg, livepanel._wait, livepanel._seen, livepanel._ava):
            box.clear()
        self.bot = offline_bot()
        self.bot.families.add(GID)
        self.db = self.bot.db
        self.db.set("home_guild", HOME)
        for k, v in (("name", "Легасовы"), ("gen", "Легасовых")):
            self.db.gset(GID, f"family:{k}", v)
        self.bot.log, self.bot.emit = AsyncMock(), MagicMock()
        self.g = MagicMock(spec=discord.Guild, id=GID, icon=None, owner_id=0, members=[], me=MagicMock())
        self.g.name = "Легасовы RP"
        self.roles, self.chans = {}, {}
        for i, key in enumerate(("leader", "senior", "member", "newbie", *self.ROLES), 700):
            r = self.roles[key] = Role(self.g, i, self.ROLES.get(key, key))
            self.db.gset(GID, f"role:{key}", r.id)
        self.g.me.top_role = Role(self.g, 1, "bot", 50)
        for i, key in enumerate(self.CHANNELS, 50):
            c = self.chans[key] = Channel(i)
            self.db.gset(GID, f"ch:{key}", c.id)
        self.g.roles = list(self.roles.values())
        self.g.get_role.side_effect = lambda i: next((r for r in self.g.roles if r.id == i), None)
        self.g.get_channel.side_effect = lambda i: next((c for c in self.chans.values() if c.id == i), None)
        self.g.get_member.side_effect = lambda i: next((m for m in self.g.members if m.id == i), None)
        self.bot.get_guild = MagicMock(side_effect={GID: self.g}.get)

    def person(self, name, *keys, bot=False):
        uid = len(self.g.members) + 1
        m = MagicMock(spec=discord.Member, id=uid, guild=self.g, bot=bot, mention=f"<@{uid}>", display_name=name,
                      roles=[self.roles[k] for k in keys], display_avatar=None)
        m.name, m.guild_permissions = f"user{uid}", discord.Permissions.none()

        async def add(role, reason=None):
            m.roles = m.roles + [role]

        async def remove(role, reason=None):
            m.roles = [r for r in m.roles if r is not role]
        m.add_roles, m.remove_roles, m.send = AsyncMock(side_effect=add), AsyncMock(side_effect=remove), AsyncMock(return_value=MagicMock(id=uid))
        self.g.members.append(m)
        return m

    def click(self, m, custom_id=None):
        """Нажатие кнопки: порядок «ответил Discord → работал» виден в order."""
        done = []
        r = MagicMock(is_done=lambda: bool(done))
        for name in ("defer", "send_message", "send_modal", "edit_message"):
            setattr(r, name, AsyncMock(side_effect=lambda *a, **k: done.append(1)))
        return MagicMock(client=self.bot, guild=self.g, user=m, response=r, followup=MagicMock(send=AsyncMock()),
                         message=MagicMock(edit=AsyncMock()), channel=MagicMock())

    def said(self, inter):
        """Всё, что ответили нажавшему."""
        calls = inter.response.send_message.await_args_list + inter.followup.send.await_args_list
        for c in calls:
            self.assertTrue(c.kwargs.get("ephemeral"), "личный ответ виден всем")
        return "\n".join(str(c.args[0]) if c.args else words(c.kwargs) for c in calls)

    def boards(self, on):
        family.set_action(self.db, GID, "service", "boards", on)

    def drawn(self):
        """Подмена рисования: → список данных, которые ушли в картинку."""
        seen = []

        async def fake(bot, guild, draw, data, panel=None):
            seen.append(data)
            return b"\xff\xd8jpg"
        p = patch.object(livepanel, "picture", fake)
        p.start()
        self.addCleanup(p.stop)
        return seen

    async def settle(self, sec=0.05):
        """Дождаться отложенных правок (touch) — задержку в тестах укорачиваем."""
        await asyncio.sleep(sec)


class Engine(Case):
    CHANNELS = ("appeals",)

    def setUp(self):
        super().setUp()
        self.c, self.data = self.chans["appeals"], {"title": "Панель"}
        self.db.gset(GID, "panel:p", 1)

    async def make(self, edit=False):
        return await livepanel.build(self.bot, self.g, "p", "appeals", panelart.summary, self.data,
                                     lambda pic: self.bot.embed("Коротко" if pic else "Полный текст", self.text, guild=self.g), None, edit)
    text = "что делать"

    async def update(self):
        return await livepanel.update(self.bot, self.g, "p", "appeals", self.make)

    async def test_picture_or_full_text(self):
        kw = await self.make()
        self.assertEqual((words(kw), picture(kw).width), ("Коротко\nчто делать", panelart.W))
        self.assertIsNone(kw["embed"].timestamp)  # время уже на картинке
        self.boards(False)
        kw = await self.make()
        self.assertEqual((words(kw), picture(kw)), ("Полный текст\nчто делать", None))
        self.assertIsNotNone(kw["embed"].timestamp)

    async def test_no_right_to_attach(self):
        """Канал семьи без права прикладывать файлы: панель текстом, а не ошибка 403."""
        self.c.files = False
        self.assertTrue(await self.update())
        self.assertIn("Полный текст", words(self.c.edits[0]))
        self.assertEqual(self.c.edits[0]["attachments"], [])

    async def test_drawing_failed(self):
        self.data = {}  # нет заголовка — рисование упадёт
        with self.assertLogs("family-bot.livepanel", "ERROR"):
            await self.update()
        self.assertIn("Полный текст", words(self.c.edits[0]))

    async def test_edit_only_when_something_changed(self):
        await self.update()
        await self.update()
        self.assertEqual(len(self.c.edits), 1)
        self.text = "другой текст"  # картинка та же, а текст сменился
        await self.update()
        self.data = {"title": "Другая"}
        await self.update()
        self.boards(False)  # картинки выключили — панель сама становится текстом
        await self.update()
        self.assertEqual([bool(e["attachments"]) for e in self.c.edits], [True, True, True, False])

    async def test_failed_edit_is_repeated(self):
        self.c.error = http_error()
        with self.assertLogs("family-bot.livepanel", "WARNING"):
            self.assertTrue(await self.update())
        self.c.error = None
        await self.update()
        self.assertEqual(len(self.c.edits), 1)

    async def test_deleted_or_absent(self):
        self.c.gone = True
        self.assertFalse(await self.update())
        self.db.gdel(GID, "panel:p")
        self.assertTrue(await self.update())  # панели и не было — нечего править


class Names(unittest.TestCase):
    def short(self, *names, fam="Легасовы"):
        people = [types.SimpleNamespace(id=i, display_name=n, name=f"user{i}") for i, n in enumerate(names)]
        return list(short_names(people, fam).values())

    def test_short(self):
        self.assertEqual(self.short("Андрей Легасов [137700]", "Мария Легасова", "Ivan_Petrov | 1234", "[LGS] Пётр (врач)", "Oleg #4521"),
                         ["Андрей", "Мария", "Ivan Petrov", "Пётр", "Oleg"])
        self.assertEqual(self.short("Легасов", "Левон Петров", fam="Лев"), ["Легасов", "Левон Петров"])

    def test_same_names_stay_full(self):
        self.assertEqual(self.short("Андрей Легасов [1377]", "Андрей Легасов [5552]"), ["Андрей Легасов [1377]", "Андрей Легасов [5552]"])

    def test_nothing_to_draw(self):
        """Ник из значков, которых нет в шрифте: имя аккаунта, а не пустое место."""
        self.assertEqual(self.short("🎩🎩", "𝓝𝓲𝓴𝓲𝓽𝓪", ""), ["user0", "Nikita", "user2"])


class Notify(Case):
    """Уведомления: числа подписчиков и кнопки — только для ролей, которые у семьи есть."""
    CHANNELS = ("selfroles",)
    ROLES = {"n_gather": "🔔 Сборы", "n_news": "🔔 Новости"}

    def setUp(self):
        super().setUp()
        from cogs.server_setup import ServerSetup
        self.cog = ServerSetup(self.bot)
        self.c = self.chans["selfroles"]
        self.a = self.person("Андрей Легасов", "member", "n_gather")
        self.person("Гость", "n_gather")
        self.person("Музыка", "n_gather", bot=True)
        self.b = self.person("Мария", "member")

    async def post(self):
        await self.bot.panel_once(self.g, "selfroles", "selfroles", False, lambda: self.cog.notify_panel(self.g))

    async def test_only_existing_roles(self):
        seen = self.drawn()
        await self.post()
        self.assertEqual(seen[0]["items"], [("Сборы", 2, "events"), ("Новости", 0, "news")])  # бот не подписчик
        self.assertEqual(seen[0]["total"], 2)
        self.assertEqual(buttons(self.c.sent[0]), ["selfrole:n_gather", "selfrole:n_news"])
        text = words(self.c.sent[0])
        self.assertIn("важные объявления", text)
        self.assertNotIn("Рынок", text)

    async def test_no_roles_at_all(self):
        self.g.roles = []
        await self.post()
        self.assertEqual((buttons(self.c.sent[0]), picture(self.c.sent[0])), ([], None))
        self.assertIn("пока нет", words(self.c.sent[0]))

    async def press(self, m, key):
        from cogs.server_setup import SelfRoleButton
        inter = self.click(m)
        await SelfRoleButton(key).callback(inter)
        return inter

    async def test_press_changes_numbers(self):
        seen = self.drawn()
        await self.post()
        with patch.object(livepanel.asyncio, "sleep", AsyncMock()):  # задержка перед правкой
            inter = await self.press(self.b, "n_gather")
            await asyncio.gather(*self.bot._bg_tasks)
            self.assertIn("буду звать", self.said(inter))
            self.assertEqual(seen[-1]["items"][0], ("Сборы", 3, "events"))
            inter = await self.press(self.b, "n_gather")
            await asyncio.gather(*self.bot._bg_tasks)
        self.assertIn("больше не зову", self.said(inter))
        self.assertEqual(seen[-1]["items"][0], ("Сборы", 2, "events"))
        self.assertEqual(len(self.c.edits), 2)

    async def test_answer_before_discord_work(self):
        """С-1: выдача роли бывает дольше 3 секунд — сначала ответ на нажатие."""
        inter = self.click(self.b)
        self.b.add_roles.side_effect = lambda *a, **k: self.assertTrue(inter.response.is_done())
        from cogs.server_setup import SelfRoleButton
        await SelfRoleButton("n_news").callback(inter)
        self.b.add_roles.assert_awaited_once()

    async def test_refused(self):
        self.b.add_roles.side_effect = http_error(discord.Forbidden, 403)
        self.assertIn("роль бота ниже", self.said(await self.press(self.b, "n_news")))
        self.roles["n_news"].permissions = discord.Permissions(administrator=True)
        self.b.add_roles.reset_mock()
        self.assertIn("власть", self.said(await self.press(self.b, "n_news")))
        self.b.add_roles.assert_not_awaited()
        self.assertIn("больше нет", self.said(await self.press(self.b, "n_market")))

    async def test_role_removed_later(self):
        """Семья удалила роль — на картинке и среди кнопок её больше нет."""
        await self.post()
        gone = self.roles["n_news"]
        gone.guild = self.g
        self.g.roles.remove(gone)
        with patch.object(livepanel.asyncio, "sleep", AsyncMock()):
            await self.cog.on_guild_role_delete(gone)
            await asyncio.gather(*self.bot._bg_tasks)
        self.assertEqual(buttons(self.c.edits[0]), ["selfrole:n_gather"])


class Work(Case):
    """Кто где работает: картинка — обзор, под ней — имена, на которые можно нажать."""
    CHANNELS = ("jobs",)

    def setUp(self):
        super().setUp()
        from cogs.jobs import Jobs
        with patch.object(Jobs, "loop", MagicMock()):
            self.cog = Jobs(self.bot)
        self.c = self.chans["jobs"]
        self.a = self.person("Андрей Легасов [137700]", "member")
        self.b = self.person("Мария Легасова [55]", "newbie")
        self.guest = self.person("Чужак")
        self.cog.set_job(self.g, self.a.id, "🚓 МВД", "лейтенант")
        self.cog.set_job(self.g, self.guest.id, "🚓 МВД")

    async def show(self, edit=False):
        return await self.cog.panel(self.g, edit)

    async def test_picture_and_contacts(self):
        seen = self.drawn()
        kw = await self.show()
        places = dict(seen[0]["places"])
        self.assertEqual(places["🚓 МВД"], ["Андрей", "Чужак"])
        self.assertEqual((places["🪖 Армия"], seen[0]["left"], seen[0]["total"]), ([], ["Мария"], 2))
        text = words(kw)
        self.assertIn("**🚓 МВД:** <@1> · лейтенант, <@3> · 🤝 не из семьи", text)  # на имя можно нажать
        for extra in ("Армия", "Отметились", "<@2>"):  # это уже нарисовано
            self.assertNotIn(extra, text)
        self.assertEqual(len([b for b in buttons(kw) if b.startswith("job:")]), 9)

    async def test_family_only_setting(self):
        """Показ чужих выключен — их нет ни на картинке, ни в тексте."""
        seen = self.drawn()
        family.set_action(self.db, GID, "jobs", "guests", False)
        kw = await self.show()
        self.assertEqual((dict(seen[0]["places"])["🚓 МВД"], seen[0]["total"]), (["Андрей"], 1))
        self.assertNotIn("Чужак", repr(seen))
        self.assertNotIn("<@3>", words(kw))
        self.assertIn("только семья", words(kw))

    async def test_no_pictures_full_table(self):
        self.boards(False)
        text = words(await self.show())
        for part in ("Кто где работает", "Отметились: **2**", "<@1>", "Ещё не отметились (1)", "<@2>"):
            self.assertIn(part, text)

    async def test_removed_place_and_limits(self):
        seen = self.drawn()
        self.cog.set_job(self.g, self.b.id, "Старое место")
        self.assertIn("**📌 Другие места:** <@2> (Старое место)", words(await self.show()))
        self.assertEqual(seen[0]["places"][-1], ("Другие места", ["Мария"]))
        for i in range(300):  # большая семья: текст режем по людям, а не по знакам
            self.cog.set_job(self.g, self.person(f"Человек {i}", "member").id, "🚓 МВД", "очень длинная должность")
        kw = await self.show()
        self.assertLess(len(kw["embed"]), 6000)
        self.assertLess(len(kw["embed"].description), 4096)
        self.assertRegex(words(kw), r"должность и ещё \d+ \(`/работа кто`\)")
        self.boards(False)
        self.assertLess(len((await self.show())["embed"]), 6000)

    async def test_list_instead_of_picture(self):
        """«Картинка вместо списка» выключили: на том же сообщении — полный список, прежней картинки нет; включили — вернулась."""
        self.drawn()
        with patch("asyncio.sleep", AsyncMock()):
            await self.cog.post_panels(self.g, False)
            self.assertIn("file", self.c.sent[0])
            family.set_action(self.db, GID, "jobs", "board", False)
            await self.cog.refresh(self.g)
            kw = self.c.edits[-1]
            self.assertEqual(kw["attachments"], [])
            self.assertIsNone(kw["embed"].image.url)
            text = words(kw)
            for part in ("Отметились: **2** · ещё нет: **1**", "🚓 МВД (2)", "• <@1> · лейтенант\n• <@3> · 🤝 не из семьи", "Ещё не отметились (1)", "<@2>"):
                self.assertIn(part, text)
            self.assertEqual(buttons(kw), buttons(self.c.sent[0]))
            n = len(self.c.edits)
            await self.cog.refresh(self.g)
            self.assertEqual(len(self.c.edits), n)  # ничего не изменилось — сообщение не трогаем
            family.set_action(self.db, GID, "jobs", "board", True)
            await self.cog.refresh(self.g)
        self.assertEqual(len(self.c.edits[-1]["attachments"]), 1)
        self.assertEqual(len(self.c.sent), 1)

    async def test_big_family_list(self):
        """Список не упирается в пределы Discord: место — в нескольких полях, самые длинные укорочены, строки и маленькие места целы."""
        family.set_action(self.db, GID, "jobs", "board", False)
        for i in range(120):
            self.cog.set_job(self.g, self.person(f"Человек {i}", "member").id, "🏥 Больница", "врач-хирург")
        e = (await self.show())["embed"]
        self.assertEqual(words({"embed": e}).count("· врач"), 120)  # 120 человек в одном месте видны все
        self.assertIn("\u200b", [f.name for f in e.fields])
        for i in range(400):
            self.cog.set_job(self.g, self.person(f"Ещё {i}", "member").id, ["🌾 Фарм", "🏥 Больница", "Старое"][i % 3], "очень длинная должность")
        for i in range(200):
            self.person(f"Молчун {i}", "member")
        e = (await self.show())["embed"]
        self.assertLessEqual(len(e), 6000)
        self.assertLessEqual(len(e.fields), 25)
        self.assertTrue(all(0 < len(f.value) <= 1024 for f in e.fields))
        text = words({"embed": e})
        for part in ("• <@1> · лейтенант", "🏥 Больница (253)", "Другие места (133)", "Ещё не отметились (201)"):
            self.assertIn(part, text)
        self.assertRegex(text, r"… и ещё \d+ — `/работа кто`")
        self.assertEqual(text.count("<@"), len(__import__("re").findall(r"<@\d+>", text)))  # ни одно имя не разрезано

    async def test_home_gets_list_once(self):
        self.assertTrue(family.action_on(self.db, GID, "jobs", "board"))  # остальным семьям ничего не меняем
        self.assertIsNone(self.db.gget(GID, "jobs:text_init"))
        with patch.object(type(self.bot), "home_id", GID):
            self.cog.first_run()
            self.assertFalse(family.action_on(self.db, GID, "jobs", "board"))
            family.set_action(self.db, GID, "jobs", "board", True)
            self.cog.first_run()
        self.assertTrue(family.action_on(self.db, GID, "jobs", "board"))  # включили сами — больше не выключаем

    async def test_who_command_is_whole(self):
        """«И ещё N» ведёт в /работа кто: там все, сколько бы сообщений ни вышло."""
        from cogs.jobs import Jobs
        for i in range(90):
            self.cog.set_job(self.g, self.person(f"Человек {i}", "member").id, "🚓 МВД", "очень длинная должность")
        inter = self.click(self.a)
        inter.followup.send = AsyncMock()
        await Jobs.who_cmd.callback(self.cog, inter, "МВД")
        parts = [c.args[0] for c in (*inter.response.send_message.call_args_list, *inter.followup.send.call_args_list)]
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= 2000 for p in parts))
        self.assertEqual("".join(parts).count("· очень"), 90)

    async def test_deleted_panel_comes_back(self):
        with patch("asyncio.sleep", AsyncMock()):
            await self.cog.post_panels(self.g, False)
            self.c.gone = True
            self.cog.set_job(self.g, self.b.id, "📰 Вести")
            await self.cog.refresh(self.g)
        self.assertEqual(len(self.c.sent), 2)
        self.assertEqual(self.db.gget(GID, "panel:jobs"), str(self.chans["jobs"].id * 100 + 2))

    async def test_switched_off(self):
        """Модуль выключен: панель не трогаем, кнопки и окна отвечают, а не молчат."""
        with patch("asyncio.sleep", AsyncMock()):
            await self.cog.post_panels(self.g, False)
            family.set_module(self.db, GID, "jobs", False)
            self.cog.set_job(self.g, self.b.id, "📰 Вести")
            await self.cog.refresh(self.g)
        self.assertEqual(self.c.edits, [])
        for act in (lambda i: self.cog.pick(i, 0), self.cog.clear, self.cog.ask_post, lambda i: self.cog.set_post(i, "x")):
            inter = self.click(self.a)
            await act(inter)
            self.assertIn("выключена", self.said(inter))
        self.assertEqual(self.db.one("SELECT post FROM member_jobs WHERE user_id=1")["post"], "лейтенант")

    async def test_places_window_checks_rights(self):
        """Окно мест висит до 20 минут — права проверяем, когда его отправили."""
        from cogs.jobs import PlacesModal
        modal = PlacesModal(self.cog, ["А", "Б"])
        modal.places._value = "Такси, Шахта"
        inter = self.click(self.a)
        await modal.on_submit(inter)
        self.assertIn("руководство", self.said(inter))
        self.assertIsNone(self.db.gget(GID, "jobs:list"))


class Appeal(Case):
    """Обращения к руководству: на панели только числа; недошедшее обращение не остаётся «открытым»."""
    CHANNELS = ("appeals", "council_chat")

    def setUp(self):
        super().setUp()
        from cogs.appeals import Appeals
        self.cog = Appeals(self.bot)
        self.bot.get_cog = MagicMock(return_value=self.cog)
        self.c, self.desk = self.chans["appeals"], self.chans["council_chat"]
        self.boss, self.me = self.person("Глава", "leader"), self.person("Андрей Легасов", "member")
        self.thread = MagicMock(spec=discord.Thread, id=900, mention="<#900>")
        self.thread.send = AsyncMock(return_value=MagicMock(id=901))
        self.c.create_thread = AsyncMock(return_value=self.thread)

    def old(self, hours_ago, took=None, gid=GID, **kw):
        """Готовое обращение: открыто hours_ago часов назад, закрыто через took часов."""
        from cogs.appeals import dt, now
        start = now() - dt.timedelta(hours=hours_ago)
        row = {"guild_id": gid, "user_id": 2, "kind": "complaint", "anon": 0, "topic": "Секрет", "text": "Тайна", "message_id": 1,
               "status": "open" if took is None else "closed", "created_at": start.isoformat(),
               "closed_at": None if took is None else (start + dt.timedelta(hours=took)).isoformat(), **kw}
        return self.db.q(f"INSERT INTO appeals({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values()).lastrowid

    async def test_numbers(self):
        for took in (2, 5, 9):
            self.old(100, took)
        self.old(24 * 40, 5)          # ответили больше месяца назад
        self.old(3)
        self.old(3, message_id=None)  # до руководства не дошло
        self.old(3, gid=77)           # чужая семья
        aid = self.old(30, anon=1, kind="anon")
        self.assertEqual(self.cog.numbers(GID), (2, 3, "за 5 часов"))
        self.db.q("INSERT INTO appeal_replies(msg_id, guild_id, appeal_id, ts) VALUES(1,?,?,?)", GID, aid, int(time.time()))
        self.assertEqual(self.cog.numbers(GID)[:2], (2, 4))  # ответ анониму — тоже ответ, даже если ещё не закрыто
        self.assertEqual(self.cog.numbers(77), (1, 0, None))

    async def test_nothing_personal_on_panel(self):
        self.old(3)
        seen = self.drawn()
        shown = words(await self.cog.panel(self.g)) + repr(seen)
        for secret in ("Секрет", "Тайна", "Андрей", "<@"):
            self.assertNotIn(secret, shown)
        kw = await self.cog.panel(self.g)
        self.assertEqual(buttons(kw), [f"appeal:new:{k}" for k in ("complaint", "question", "request", "idea", "anon")])
        self.boards(False)
        self.assertIn("приватную ветку", words(await self.cog.panel(self.g)))

    async def send(self, kind="complaint"):
        inter = self.click(self.me)
        await self.cog.create(inter, kind, "Тема", "Мой длинный текст")
        return inter

    def rows(self):
        return [r["status"] for r in self.db.all("SELECT status FROM appeals WHERE guild_id=?", GID)]

    async def test_sent(self):
        with patch.object(livepanel, "touch") as touch:
            self.assertIn("создано: <#900>", self.said(await self.send()))
            self.assertEqual(self.rows(), ["open"])
            touch.assert_called_once_with(self.bot, self.g, "appeals")
        inter = self.click(self.me)  # второе окно, открытое заранее, паузу не обходит
        await self.cog.create(inter, "idea", "Ещё", "Второй текст")
        self.assertIn("через 10 минут", self.said(inter))
        self.assertIn("Второй текст", words(inter.followup.send.await_args.kwargs))
        self.assertEqual(self.rows(), ["open"])

    async def test_not_delivered(self):
        """С-166: не дошло — записи нет, пауза не включилась, текст вернули."""
        from cogs.appeals import AppealButton
        self.c.create_thread.side_effect = http_error(discord.Forbidden, 403)
        for kind in ("complaint", "anon"):
            if kind == "anon":
                self.db.gdel(GID, "ch:council_chat")
            inter = await self.send(kind)
            self.assertIn("не ушло", self.said(inter))
            self.assertIn("Мой длинный текст", words(inter.followup.send.await_args.kwargs))
            self.assertEqual(self.rows(), [])
        inter = self.click(self.me)
        await AppealButton("idea").callback(inter)
        inter.response.send_modal.assert_awaited_once()
        self.c.create_thread.side_effect, self.thread.send.side_effect = None, http_error(discord.Forbidden, 403)
        self.assertIn("не ушло", self.said(await self.send()))
        self.thread.delete.assert_awaited_once()  # пустая ветка не остаётся

    async def press(self, a, aid, m=None, channel=None):
        from cogs.appeals import AppealAction
        inter = self.click(m or self.boss)
        inter.channel, inter.edit_original_response = channel or MagicMock(), AsyncMock()
        await AppealAction(a, aid).callback(inter)
        return inter

    async def test_reopen_brings_thread_back(self):
        """С-189: закрытой ветки нет в памяти бота — берём её запросом и только потом открываем обращение."""
        aid = self.old(5, 1, thread_id=900)
        self.g.get_thread.return_value = None
        self.g.fetch_channel = AsyncMock(return_value=self.thread)
        inter = await self.press("reopen", aid)
        self.thread.edit.assert_awaited_once_with(archived=False, locked=False)
        self.assertEqual(self.rows(), ["open"])
        self.assertIn("close", str(inter.edit_original_response.await_args.kwargs["view"].to_components()))

    async def test_reopen_failed(self):
        aid = self.old(5, 1, thread_id=900)
        self.g.get_thread.return_value = None
        self.g.fetch_channel = AsyncMock(side_effect=http_error(discord.NotFound, 404))
        inter = await self.press("reopen", aid)
        self.assertIn("осталось закрытым", self.said(inter))
        self.assertEqual(self.rows(), ["closed"])
        inter = await self.press("reopen", aid, self.me)  # не руководство
        self.assertIn("Только для руководства", self.said(inter))

    async def test_close(self):
        aid = self.old(5, thread_id=900)
        with patch.object(livepanel, "touch") as touch:
            await self.press("close", aid, channel=self.thread)  # кнопка внутри самой ветки
            touch.assert_called_once()
        self.thread.edit.assert_awaited_once_with(archived=True, locked=True)
        self.assertEqual(self.rows(), ["closed"])

    async def test_answer_window_checks_rights(self):
        from cogs.appeals import ReplyModal
        aid = self.old(5, anon=1, kind="anon")
        self.bot.get_user = MagicMock(return_value=self.me)
        modal = ReplyModal(aid)
        modal.text._value = "Разберёмся"
        inter = self.click(self.me)
        await modal.on_submit(inter)
        self.me.send.assert_not_awaited()
        inter = self.click(self.boss)
        await modal.on_submit(inter)
        inter.response.defer.assert_awaited_once()  # ЛС бывает дольше 3 секунд
        self.me.send.assert_awaited_once()


class Apply(Case):
    """Подать заявку: шаги — по настройкам семьи, своя картинка семьи главнее живой, гостям — ничего внутреннего."""
    CHANNELS = ("apply",)

    def setUp(self):
        super().setUp()
        with patch.object(applications.Applications, "watch_loop", MagicMock()):
            self.cog = applications.Applications(self.bot)
        self.bot.get_cog = MagicMock(return_value=self.cog)
        self.c = self.chans["apply"]
        self.person("Глава", "leader")
        self.guest = self.person("Кандидат")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(uploads, "DIR", pathlib.Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)

    async def show(self, edit=False):
        return await self.cog.apply_panel(self.g, edit)

    def names(self):
        return [s[1] for s in self.cog.apply_data(self.g)["steps"]]

    async def test_steps_follow_settings(self):
        self.assertEqual(self.names(), ["Анкета", "Тест", "О себе", "Собеседование"])
        self.assertEqual(buttons(await self.show()), ["apply:open", "apply:train", "apply:status"])
        family.set_action(self.db, GID, "hr", "exam", False)
        self.db.gset(GID, "set:about_questions", 0)
        self.assertEqual(self.names(), ["Анкета", "Собеседование"])
        kw = await self.show()
        self.assertEqual(buttons(kw), ["apply:open", "apply:status"])
        self.assertNotIn("Потренироваться", words(kw))
        self.boards(False)
        text = words(await self.show())
        self.assertIn("**Шаг 2.** Собеседование", text)
        self.assertNotIn("Шаг 3", text)
        self.assertIn("Легасовы", text)

    def app(self, status="accepted", days_ago=1.0, hours=3, gid=GID, uid=1, **kw):
        end = discord.utils.utcnow() - dt.timedelta(days=days_ago)
        row = {"guild_id": gid, "user_id": uid, "status": status, "decided_at": end.isoformat(),
               "created_at": (end - dt.timedelta(hours=hours)).isoformat(), **kw}
        self.db.q(f"INSERT INTO applications({','.join(row)}) VALUES({','.join('?' * len(row))})", *row.values())

    async def test_numbers(self):
        self.app()
        self.app(uid=2, hours=5)
        self.app("denied", hours=9)
        self.app(uid=3, days_ago=40, hours=5)
        self.app(uid=4, hours=0, manual=1)  # приняли вручную — это не время ответа
        self.app(uid=5, gid=77)
        d = self.cog.apply_data(self.g)
        self.assertEqual((d["members"], d["month"], d["wait"]), (1, 3, "за 5 часов"))
        self.assertNotIn("Глава", repr(d) + words(await self.show()))

    async def test_live_picture_and_text(self):
        kw = await self.show()
        self.assertEqual(picture(kw).width, panelart.W)
        self.assertIsNone(kw["embed"].image.url)
        self.assertIn("не закрывай личку", words(kw))
        self.assertNotIn("Шаг", words(kw))  # шаги нарисованы
        self.db.gset(GID, "rt:apply", "Свой текст семьи")
        self.assertEqual(words(await self.show()), "Свой текст семьи")

    async def test_own_picture_stays(self):
        buf = io.BytesIO()
        Image.new("RGB", (900, 450), "red").save(buf, "PNG")
        self.assertIsNone(uploads.save(self.db, GID, "apply", buf.getvalue()))
        for edit in (False, True):
            livepanel.forget(self.g, "apply")
            kw = await self.show(edit)
            self.assertEqual((picture(kw).size, kw["embed"].image.url), ((900, 450), "attachment://apply.png"))
            self.assertIn("**Шаг 1.**", words(kw))
        self.assertIsNone(await self.show(True))  # ничего не поменялось — и не перекладываем
        uploads.reset(self.db, GID, "apply", none=True)
        kw = await self.show()
        self.assertEqual((picture(kw), kw["embed"].image.url), (None, None))  # семья выбрала «без картинки»

    async def test_home_banner_when_pictures_are_off(self):
        self.db.set("home_guild", GID)
        self.assertEqual(picture(await self.show()).size, (panelart.W, 600))
        self.boards(False)
        kw = await self.show()
        self.assertEqual((picture(kw).size, kw["embed"].image.url), ((960, 540), "attachment://banner.png"))

    async def test_new_button_reaches_old_panel(self):
        """Кнопок стало три: панель прежней версии перевыкладывается, дальше только правится."""
        self.assertIn("apply", livepanel.keys())
        self.db.gset(GID, "panel:apply", 5)
        self.db.gset(GID, "panelv:apply", 5)
        await self.cog.post_panels(self.g, False)
        await self.cog.post_panels(self.g, False)
        self.assertEqual((len(self.c.sent), self.c.edits), (1, []))
        self.app()
        await self.cog.refresh_apply(self.g)
        self.assertEqual(len(self.c.edits), 1)

    # ---------- кнопки ----------
    async def practice(self):
        inter = self.click(self.guest)
        await applications.ApplyPanel().practice.callback(inter)
        return inter

    async def test_guest_can_practice(self):
        """С-220: команда тренировки гостю не видна — есть кнопка."""
        inter = await self.practice()
        self.assertIn("Тренировка · вопрос 1", inter.response.send_message.await_args.kwargs["embed"].title)
        self.assertEqual(self.cog.sessions, {})
        self.db.q("INSERT INTO applications(guild_id, user_id, status, created_at) VALUES(?,?,'exam_failed',?)", GID, self.guest.id,
                  discord.utils.utcnow().isoformat())
        self.assertIn("«🎓 Потренироваться»", self.cog.status_text(self.g, self.guest))
        family.set_action(self.db, GID, "hr", "exam", False)
        self.assertIn("не нужен", self.said(await self.practice()))

    async def test_closed_window_opens_again(self):
        """С-221: окно с тестом закрылось — «Подать заявку» показывает тот же вопрос, а не «продолжи в открытом окне»."""
        s = applications.ExamSession(self.guest.id, 1, applications.pick_questions(self.db, GID, 5), 1, conf=self.cog.conf(self.g))
        self.cog.sessions[(GID, self.guest.id)] = s
        inter = self.click(self.guest)
        await self.cog.start_apply(inter)
        self.assertIsInstance(inter.response.send_message.await_args.kwargs["view"], applications.StartExamView)
        s.answers, s.idx = [0, 1], 2
        inter = self.click(self.guest)
        await self.cog.start_apply(inter)
        kw = inter.response.send_message.await_args.kwargs
        self.assertIn("вопрос 3 из 5", kw["embed"].title)
        self.assertEqual((kw["view"].idx, kw["ephemeral"]), (2, True))
        self.assertIn("настоящий тест", self.said(await self.practice()))  # подсмотреть ответы в тренировке нельзя


class Relations(Case):
    """Доска отношений: картинка — кто друг и враг, в тексте — заметки и договоры; одна семья — одна запись."""
    CHANNELS = ("relations", "treaties")
    ROLES = {"diplomat": "🕊 Дипломат"}

    def setUp(self):
        super().setUp()
        self.boss = self.person("Глава", "leader")
        self.c = self.chans["relations"]
        self.cog = self.make()

    def make(self):
        from cogs.diplomacy import Diplomacy
        with patch.object(Diplomacy, "expire", MagicMock()):
            return Diplomacy(self.bot)

    async def put(self, family, status, note=None):
        return await self.cog.set_relation(self.g, family, status, note, self.boss)

    def rows(self, gid=GID):
        return [(r["family"], r["status"]) for r in self.db.all("SELECT * FROM relations WHERE guild_id=? ORDER BY family", gid)]

    async def test_picture_and_text(self):
        seen = self.drawn()
        await self.put("Петровы", "ally", "помогаем на каптах")
        await self.put("Ивановы", "war")
        await self.put("Сидоровы 🐺", "neutral")
        self.db.q("INSERT INTO relations(guild_id, family, status) VALUES(77, 'Чужие', 'war')")
        self.db.q("INSERT INTO treaties(guild_id, family, title, until) VALUES(?, 'Петровы', 'О дружбе', '2027-01-01T00:00:00+00:00')", GID)
        text = words(await self.cog.board(self.g))
        d = seen[0]
        self.assertEqual([b["items"] for b in d["blocks"]], [[("Петровы", "союз", panelart.GREEN)], [("Ивановы", "война", panelart.RED)]])
        self.assertEqual(d["wide"]["items"], [("Сидоровы",)])
        self.assertEqual([t[1] for t in d["tiles"]], ["1", "1", "0", "1"])
        self.assertIn("**Петровы** — помогаем на каптах", text)
        self.assertRegex(text, r"О дружбе — \*\*Петровы\*\* до <t:\d+:d>")
        for drawn in ("Ивановы", "Сидоровы", "Чужие"):  # уже на картинке, добавить к ним нечего
            self.assertNotIn(drawn, text)
        self.boards(False)
        text = words(await self.cog.board(self.g))
        self.assertIn("Отношения семьи Легасовых", text)
        self.assertIn("**Ивановы**", text)

    async def test_full_list_when_picture_is_short(self):
        await self.put("Константинопольские-Заречные-Приморские", "ally")
        self.assertIn("Приморские", words(await self.cog.board(self.g)))  # на картинке имя обрезано
        for i in range(200):
            self.db.q("INSERT INTO relations(guild_id, family, status, note) VALUES(?,?,?,?)", GID, f"Очень длинное имя семьи {i}",
                      ("ally", "pact", "war", "tension", "neutral")[i % 5], "подробная заметка " * 5)
        for i in range(120):
            self.db.q("INSERT INTO treaties(guild_id, family, title) VALUES(?,?,?)", GID, f"Семья {i}", "Договор о совместной охране " * 2)
        for on in (True, False):
            self.boards(on)
            kw = await self.cog.board(self.g)
            self.assertLess(len(kw["embed"]), 6000)
            self.assertTrue(all(len(f.value) <= 1024 for f in kw["embed"].fields))
            self.assertIn("… и ещё", words(kw))

    async def test_empty(self):
        text = words(await self.cog.board(self.g))
        self.assertIn("/отношения установить", text)

    async def test_one_family_one_record(self):
        """С-82: «петровы» и «Петровы» — одна семья; название на доске не портим."""
        await self.put("Петровы", "ally")
        self.assertIn("Петровы: Война", await self.put("  петровы ", "war"))
        self.assertEqual(self.rows(), [("Петровы", "war")])
        self.assertEqual(self.bot.emit.call_args.kwargs["previous"], "ally")
        await self.put("Пётр и Ко", "pact")
        await self.put("ПЕТР И КО", "neutral")
        self.assertEqual(self.rows(), [("ПЕТР И КО", "neutral"), ("Петровы", "war")])

    async def test_delete(self):
        await self.put("Петровы", "ally")
        inter = self.click(self.boss)
        await self.cog.rel_del.callback(self.cog, inter, "Сидоровы")
        self.assertIn("на доске нет", self.said(inter))
        inter = self.click(self.boss)
        await self.cog.rel_del.callback(self.cog, inter, "ПЕТРОВЫ")
        self.assertIn("Убрал: Петровы", self.said(inter))
        self.assertEqual(self.rows(), [])

    async def test_old_twins_merge_on_start(self):
        for gid, name, status, at in ((GID, "Петровы", "ally", "2026-01"), (GID, "петровы", "war", "2026-02"),
                                      (GID, "Ивановы", "pact", "2026-01"), (77, "ПЕТРОВЫ", "neutral", "2025-01")):
            self.db.q("INSERT INTO relations(guild_id, family, status, updated_at) VALUES(?,?,?,?)", gid, name, status, at)
        self.make()
        self.assertEqual(self.rows(), [("Ивановы", "pact"), ("петровы", "war")])
        self.assertEqual(self.rows(77), [("ПЕТРОВЫ", "neutral")])  # у чужой семьи — своя доска

    async def test_desk_for_outsiders(self):
        """Панель «Переговоры» видят чужие: кто встретит и порядок — но не с кем мы воюем."""
        await self.put("Ивановы", "war")
        self.chans["diplo_request"] = desk = Channel(80)
        self.db.gset(GID, "ch:diplo_request", 80)
        for i in range(5):
            self.person(f"Дипломат {i} Легасов", "diplomat")
        seen = self.drawn()
        await self.cog.post_panels(self.g, False)
        kw, d = desk.sent[0], seen[0]
        self.assertEqual(d["blocks"][1]["items"], [(f"Дипломат {i}", None, "Дипломат") for i in range(3)])
        self.assertNotIn("Ивановы", repr(d) + words(kw))
        self.assertEqual(buttons(kw), ["diplo:request"])
        self.assertEqual(desk.edits, [])
        self.boards(False)
        await self.cog.update_desk(self.g)
        self.assertIn("Переговоры с семьёй Легасовы", words(desk.edits[0]))

    async def test_deleted_rooms_do_not_block(self):
        """С-169: переговорные удалили руками — место для новых гостей освободилось."""
        from cogs.diplomacy import NEGO_MAX, DiploPanel
        guest = self.person("Гость")
        for i in range(NEGO_MAX):
            self.db.q("INSERT INTO negotiations(channel_id, guild_id, requester_id, status) VALUES(?,?,?,'open')", 900 + i, GID, 70 + i)
        inter = self.click(guest)
        await DiploPanel().request.callback(inter)
        inter.response.send_modal.assert_awaited_once()
        self.chans["room"] = Channel(950)
        self.db.q("INSERT INTO negotiations(channel_id, guild_id, requester_id, status) VALUES(950,?,?,'open')", GID, guest.id)
        inter = self.click(guest)
        await DiploPanel().request.callback(inter)
        self.assertIn("<#950>", self.said(inter))

    async def test_answer_before_board(self):
        """С картинкой доска обновляется дольше: расторжение договора сначала отвечает."""
        self.db.q("INSERT INTO treaties(id, guild_id, family, title) VALUES(3, ?, 'Петровы', 'О дружбе')", GID)
        self.db.gset(GID, "panel:relations_board", 1)
        inter = self.click(self.boss)
        real, self.cog.update_board = self.cog.update_board, AsyncMock(side_effect=lambda g: self.assertTrue(inter.response.is_done()))
        await self.cog.treaty_end.callback(self.cog, inter, 3, "надоело")
        self.cog.update_board.assert_awaited_once()
        self.assertIn("Расторгнут", self.said(inter))
        await real(self.g)
        self.assertEqual(len(self.c.edits), 1)


class Roster(Case):
    """Состав: картинка — сколько нас и руководство в лицах, под ней — все по рангам."""
    CHANNELS = ("roster",)
    ROLES = {"deputy": "Капитан", "mentor": "🎓 Наставник", "vacation": "🌙 В отпуске", "extra": "Второй зам"}

    def setUp(self):
        super().setUp()
        self.db.gset(GID, "roleoff:extra", 1)
        self.cog = self.make()
        self.c = self.chans["roster"]
        self.boss = self.person("Андрей Легасов [1]", "leader", "senior")
        self.member = self.person("Мария Легасова [2]", "member", "vacation")
        self.newbie = self.person("Пётр Легасов [3]", "newbie")
        self.person("Гость")
        self.person("Музыка", "member", bot=True)

    def make(self):
        from cogs.staff import Staff
        with patch.object(Staff, "vacation_loop", MagicMock()):
            return Staff(self.bot)

    async def test_picture_and_list(self):
        seen = self.drawn()
        self.boss.display_avatar = MagicMock(key="a", replace=lambda **k: MagicMock(read=AsyncMock(return_value=b"webp")))
        text = words(await self.cog.roster(self.g))
        d = seen[0]
        self.assertEqual([t[1] for t in d["tiles"]], ["3", "1", "1"])
        self.assertEqual(d["blocks"][0]["items"], [("Руководство", 1), ("member", 1, None), ("newbie", 1, panelart.GREEN)])
        self.assertEqual(d["blocks"][1]["items"], [("Андрей", b"webp", "leader")])
        self.assertEqual((d["wide"]["title"], d["wide"]["items"]), ("Сейчас в отпуске", [("Мария",)]))
        self.assertEqual(text, "**leader:** <@1>\n**member:** <@2> 🌙\n**newbie:** <@3>\n\n🌙 — в отпуске")
        self.boards(False)
        text = words(await self.cog.roster(self.g))
        self.assertIn("Состав семьи Легасовы — 3 чел.", text)
        self.assertIn("member — 1", text)

    async def test_extra_roles_count(self):
        """К «Заму» и «В отпуске» привязаны две роли — люди со второй тоже в составе."""
        seen = self.drawn()
        self.db.gset(GID, "rolex:deputy", self.roles["extra"].id)
        self.person("Второй Зам", "extra", "member")
        text = words(await self.cog.roster(self.g))
        self.assertIn("**Капитан:** <@6>", text)
        self.assertIn(("Второй Зам", None, "Капитан"), seen[0]["blocks"][1]["items"])  # своё название роли — и на картинке

    async def test_big_family(self):
        seen = self.drawn()
        for i in range(12):
            self.person(f"Наставник {i}", "mentor")
        for i in range(400):
            self.person(f"Человек {i}", "member").mention = f"<@{10 ** 17 + i}>"  # как у настоящих ID
        for on in (True, False):
            self.boards(on)
            kw = await self.cog.roster(self.g)
            self.assertLess(len(kw["embed"]), 6000)
            self.assertTrue(all(len(f.value) <= 1024 for f in kw["embed"].fields))
            self.assertIn("… и ещё", words(kw))
            self.assertIn("<@3>", words(kw))  # новички — последние, но не пропали
        self.assertEqual(seen[0]["wide"]["kind"], "people")
        self.assertEqual(len(seen[0]["wide"]["items"]), 13)
        self.assertTrue(panelart.summary({"home": True}, seen[0]))

    async def test_edited_only_on_change(self):
        await self.cog.post_panels(self.g, False)
        self.assertEqual((len(self.c.sent), self.c.edits), (1, []))
        await self.cog.update_roster(self.g)
        self.assertEqual(self.c.edits, [])
        self.newbie.roles = [self.roles["member"]]
        await self.cog.update_roster(self.g)
        self.assertEqual(len(self.c.edits), 1)

    async def test_role_change_schedules_once(self):
        before = MagicMock(roles=[])
        with patch.object(self.cog, "update_roster", AsyncMock()) as upd, patch("asyncio.sleep", AsyncMock()):
            await self.cog.on_member_update(before, self.member)
            await self.cog.on_member_update(before, self.member)
            await asyncio.gather(*self.bot._bg_tasks)
            upd.assert_awaited_once_with(self.g)

    async def test_vacation_role_not_removed(self):
        """С-173: роль отпуска не снялась — запись остаётся, через час пробуем ещё раз."""
        self.db.q("INSERT INTO vacations(guild_id, user_id, until) VALUES(?,?,'2020-01-01')", GID, self.member.id)
        self.db.q("INSERT INTO vacations(guild_id, user_id, until) VALUES(77,1,'2020-01-01')")  # сервера у бота уже нет
        real, self.member.remove_roles.side_effect = self.member.remove_roles.side_effect, http_error()
        from cogs.staff import Staff
        run = Staff.vacation_loop.coro
        await run(self.cog)
        self.assertEqual([r["guild_id"] for r in self.db.all("SELECT guild_id FROM vacations")], [GID])
        self.member.remove_roles.side_effect = real
        await run(self.cog)
        self.assertEqual(self.db.all("SELECT * FROM vacations"), [])
        self.assertNotIn(self.roles["vacation"], self.member.roles)
        self.member.send.assert_awaited_once()


class Switches(Case):
    """Переключили в /настройки или на сайте — панели меняются сразу, а не через полчаса."""
    CHANNELS = ("apply",)

    async def test_hr_and_service(self):
        from cogs import control
        with patch.object(applications.Applications, "watch_loop", MagicMock()):
            cog = applications.Applications(self.bot)
        self.bot.get_cog = MagicMock(side_effect={"Applications": cog}.get)
        await cog.post_panels(self.g, False)
        edits = self.chans["apply"].edits

        async def change(mod, act, on):
            family.set_action(self.db, GID, mod, act, on)
            with patch.object(livepanel.asyncio, "sleep", AsyncMock()):
                control.module_changed(self.bot, self.g, mod)
                await asyncio.gather(*self.bot._bg_tasks)
        await change("hr", "exam", False)
        self.assertEqual(buttons(edits[0]), ["apply:open", "apply:status"])
        await change("service", "boards", False)  # картинку убрали — вернулся полный текст
        self.assertEqual(edits[1]["attachments"], [])
        self.assertIn("**Шаг 1.**", words(edits[1]))
        await change("service", "boards", True)
        self.assertEqual(picture(edits[2]).width, panelart.W)
        await change("garage", "log", False)  # к панелям не относится
        self.assertEqual(len(edits), 3)

    async def test_new_name_and_color(self):
        """М-77: сменили название или цвет семьи — панели и картинки перерисованы, а не через три часа."""
        from cogs import control
        cog = MagicMock(refresh=AsyncMock())
        self.bot.get_cog = MagicMock(return_value=None)
        livepanel.register("чужая панель", cog.refresh)
        livepanel.same(self.g, "чужая панель", {"n": 1})
        with patch.object(livepanel.asyncio, "sleep", AsyncMock()):
            await control.refresh_brand(self.bot, self.g)
        cog.refresh.assert_awaited_once_with(self.g)
        self.assertFalse(livepanel.same(self.g, "чужая панель", {"n": 1}))  # те же цифры, но рисовать надо заново


class Usual(unittest.TestCase):
    def test_words(self):
        h = 3600
        for spans, text in (([60, 70, 80], "за 5 минут"), ([20 * 60] * 3, "за 20 минут"), ([h, h, 90 * h], "за 1 час"),
                            ([3 * h] * 4, "за 3 часа"), ([21 * h] * 3, "за 21 час"), ([50 * h] * 3, "за 2 дня"), ([24 * h * 6] * 3, "за 6 дней")):
            self.assertEqual(panelart.usual(spans), text)
        self.assertIsNone(panelart.usual([h, h]))       # по двум ответам судить рано
        self.assertIsNone(panelart.usual([h, h, -5]))


if __name__ == "__main__":
    unittest.main()
