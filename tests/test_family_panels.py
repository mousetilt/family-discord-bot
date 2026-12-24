"""Живые панели семьи: уведомления, работа, обращения, заявка, отношения, состав. Без сети и Discord."""
import asyncio
import io
import os
import time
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
