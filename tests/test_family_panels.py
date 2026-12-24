"""Живые панели семьи: уведомления, работа, обращения, заявка, отношения, состав. Без сети и Discord."""
import asyncio
import io
import os
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402
from PIL import Image  # noqa: E402

from core import family, livepanel, panelart  # noqa: E402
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
        m.add_roles, m.remove_roles, m.send = AsyncMock(side_effect=add), AsyncMock(side_effect=remove), AsyncMock()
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

        async def fake(bot, guild, draw, data):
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
        self.db.gset(GID, "roleoff:n_news", 1)
        await self.cog.refresh_notify(self.g)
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


if __name__ == "__main__":
    unittest.main()
