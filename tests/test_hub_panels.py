# -*- coding: utf-8 -*-
"""Живые панели хаба, чёрный список и казна в Discord: картинка над коротким текстом, лишний раз не правим, новая панель
появляется сама."""
import asyncio
import datetime as dt
import logging
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "test.db"))  # не трогать боевую базу

import aiohttp  # noqa: E402
import discord  # noqa: E402

from cogs import blacklist, hub, livepanels, server_setup, treasury  # noqa: E402
from core import config, livepanel  # noqa: E402
from core.botcore import FamilyBot  # noqa: E402
from tests.test_boards import GID, OTHER, World, iso  # noqa: E402

JPG = b"\xff\xd8"


def http_error(kind=discord.HTTPException, status=500):
    return kind(MagicMock(status=status, reason="нет"), "сбой")


class Channel:
    """Канал Discord: помнит, что в него отправили, что поправили и закрепили."""

    def __init__(self, cid, name):
        self.id, self.name, self.sent, self.edits, self.pins, self.fail = cid, name, [], [], [], None
        self.mention, self.can_attach = f"<#{cid}>", True

    def permissions_for(self, who):
        return discord.Permissions(send_messages=True, attach_files=self.can_attach)

    async def send(self, **kw):
        if self.fail:
            raise self.fail
        self.sent.append(kw)
        mid = self.id * 100 + len(self.sent)
        return MagicMock(id=mid, pin=AsyncMock(side_effect=lambda reason=None: self.pins.append(mid)))

    def get_partial_message(self, mid):
        async def edit(**kw):
            if self.fail:
                raise self.fail
            self.edits.append(kw)
        return MagicMock(id=mid, edit=edit, delete=AsyncMock())

    async def fetch_message(self, mid):
        return MagicMock(id=mid, delete=AsyncMock())


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for box in (livepanel._reg, livepanel._wait, livepanel._seen, livepanel._ava):
            box.clear()
        self.w = w = World([("Глава", "leader"), ("Петя", "member"), ("Рекрутёр", "recruiter", "member"), ("Кадры", "hr_head", "member")])
        b = self.bot = w.bot
        self.ch = {k: Channel(200 + i, k) for i, k in enumerate(("panel", "lead_panel", "botcmd", "hrlog", *hub.CHANNEL_PANELS))}
        b.ch.side_effect = lambda g, k: self.ch.get(k)
        b.embed = lambda title=None, text=None, color=None, guild=None: discord.Embed(title=title, description=text, color=color)
        b.brand.side_effect = lambda g, text: text
        b.home_guilds = [w.g]
        b.panel_once = lambda *a, **kw: FamilyBot.panel_once(b, *a, **kw)
        b.has.side_effect = lambda m, keys: any(w.roles[k] in m.roles for k in keys)
        b.in_family.side_effect = lambda m: m in w.people
        b.outranks.return_value = True
        b.log, b.expel = AsyncMock(), AsyncMock()
        b.blacklist_find.side_effect = lambda *a, **kw: FamilyBot.blacklist_find(b, *a, **kw)
        b.spawn = lambda c, name=None: asyncio.get_running_loop().create_task(c)
        w.g.owner_id, w.g.me = 1, MagicMock()
        for m in w.people:
            m.guild, m.mention = w.g, f"<@{m.id}>"
            m.display_avatar = MagicMock(key="k")
            m.display_avatar.replace.return_value.read = AsyncMock(return_value=None)
        self.bl = blacklist.Blacklist.__new__(blacklist.Blacklist)
        self.bl.bot = b
        self.hub = hub.Hub(b)
        w.cogs.update({"Hub": self.hub, "Blacklist": self.bl})
        self.boss, self.petya, _, self.hr = w.people

    def off(self, *keys):
        self.w.off = set(keys)

    def stand(self, key, mid=1):
        """Панель уже стоит в канале."""
        self.w.db.gset(GID, f"panel:{key}", mid)
        return self.ch[self.hub.place(self.w.g, key)]


class Panels(Base):
    async def test_every_panel_is_wired(self):
        """У каждой панели есть данные, рисунок, текст, место и обновление; ключи — те, что ждёт cogs/livepanels."""
        keys = {"hub_member", "hub_lead"} | {f"ch_{k}" for k in hub.CHANNEL_PANELS}
        self.assertEqual(keys, set(hub.BOARDS))
        self.assertEqual(keys, set(hub.SHORT))
        self.assertEqual(keys, set(livepanel.keys()))
        self.assertLessEqual({k for k in livepanels.STAFF_PANELS if k != "apply"}, keys)
        channels = {key for cat in config.STRUCTURE for _, key, *_ in cat["channels"]}
        self.assertLessEqual({self.hub.place(self.w.g, k) for k in keys}, channels)

    async def test_picture_and_short_text(self):
        """Есть картинка — она отдельным вложением над текстом, а в тексте только что делать."""
        for key in hub.BOARDS:
            with self.subTest(key):
                data = await self.hub.data(self.w.g, key)
                kw = await self.hub.content(self.w.g, key, data)
                self.assertEqual(kw["file"].fp.read(2), JPG)
                self.assertIsNone(kw["embed"].image.url)
                self.assertIsNone(kw["embed"].title)
                self.assertLess(len(kw["embed"].description), 330)
                full = await self.hub.content(self.w.g, key, None, edit=True)
                self.assertEqual(full["attachments"], [])  # картинку выключили — со стоящей панели она уходит
                self.assertTrue(full["embed"].title)
                self.assertGreater(len(full["embed"].description), len(kw["embed"].description) / 2)
                self.assertEqual([b.custom_id for b in kw["view"].children], [b.custom_id for b in full["view"].children])
        game = await self.hub.content(self.w.g, "ch_game", await self.hub.data(self.w.g, "ch_game"))
        self.assertIn("Данные получены с", game["embed"].description)  # условие API игры

    async def test_text_when_no_picture(self):
        w = self.w
        w.add("blacklist", nick="Vasya", reason="слив", created_at=iso(1))
        self.off("service:boards")
        kw = await self.hub.content(w.g, "ch_blacklist_ch", await self.hub.data(w.g, "ch_blacklist_ch"))
        self.assertNotIn("file", kw)
        self.assertIn("Vasya", kw["embed"].description)
        self.assertIn("Добавить, Убрать, Проверить, Список", kw["embed"].description)
        self.off()
        self.ch["warns"].can_attach = False  # в этот канал боту нельзя прикладывать файлы — панель остаётся текстом
        self.assertIsNone(await self.hub.data(w.g, "ch_warns"))
        with patch.object(hub.livepanel, "picture", AsyncMock(return_value=None)):  # рисунок не вышел
            kw = await self.hub.content(w.g, "ch_review", await self.hub.data(w.g, "ch_review"))
        self.assertIn("Открытых заявок", kw["embed"].description)

    async def test_redraw_only_changes(self):
        """Те же цифры — сообщение не трогаем; новые — правим; не дошло — пробуем снова; удалили руками — не навязываем."""
        w, c = self.w, self.stand("ch_review")
        await self.hub.redraw(w.g, "ch_review")
        await self.hub.redraw(w.g, "ch_review")
        self.assertEqual(len(c.edits), 1)
        self.assertEqual(c.edits[0]["attachments"][0].fp.read(2), JPG)
        w.add("applications", nick="Ivan", status="new", created_at=iso(1))
        for err in (http_error(), aiohttp.ServerDisconnectedError()):
            c.fail = err
            with self.assertLogs("family-bot.hub", "WARNING"):
                await self.hub.redraw(w.g, "ch_review")
        c.fail = None
        await self.hub.redraw(w.g, "ch_review")
        self.assertEqual(len(c.edits), 2)
        self.off("service:boards")  # выключили картинки — правка нужна, хотя цифры те же
        await self.hub.redraw(w.g, "ch_review")
        self.assertEqual((c.edits[-1]["attachments"], len(c.sent)), ([], 0))
        w.add("applications", nick="Petr", status="new", created_at=iso(1))
        c.fail = http_error(discord.NotFound, 404)
        await self.hub.redraw(w.g, "ch_review")
        self.assertEqual((len(c.sent), w.db.gget(GID, "panel:ch_review")), (0, "1"))

    async def test_module_off_panel_is_left_alone(self):
        c = self.stand("ch_garage")
        self.off("garage")
        await self.hub.redraw(self.w.g, "ch_garage")
        self.assertEqual(c.edits, [])

    async def test_treasury_cards_toggle_is_main(self):
        """Казна: картинку на панели решает treasury:cards, а не общий тумблер."""
        c, g = self.stand("ch_treasury_log"), self.w.g
        self.off("service:boards")
        await self.hub.refresh_channel(g, "treasury_log")
        self.assertEqual(c.edits[-1]["attachments"][0].fp.read(2), JPG)
        self.off("treasury:cards")
        await self.hub.redraw(g, "ch_treasury_log")
        self.assertEqual(c.edits[-1]["attachments"], [])
        self.assertIn("Казна", c.edits[-1]["embed"].title)

    async def test_refresh_channel(self):
        """С картинками частые изменения склеиваются (и панель руководства тоже), без них — правим сразу."""
        g, c = self.w.g, self.stand("ch_review")
        with patch.object(livepanel, "touch") as touch:
            await self.hub.refresh_channel(g, "review")
            self.assertEqual(touch.call_args.args[2:], ("ch_review", "hub_lead"))
            self.assertEqual(c.edits, [])
            self.off("service:boards")
            await self.hub.refresh_channel(g, "review")
            touch.assert_called_once()
        self.assertEqual(len(c.edits), 1)
        await self.hub.refresh_channel(g, "нет такого")

    async def test_stars_get_avatars(self):
        w = self.w
        from core import stats
        stats.add_voice(w.db, GID, self.petya.id, 70, time.time() - 90000, time.time() - 80000)
        self.petya.display_avatar.replace.return_value.read = AsyncMock(return_value=b"webp")
        data = await self.hub.data(w.g, "hub_member")
        self.assertEqual(data["wide"]["items"], [("Петя", b"webp", "2 ч")])

    async def test_toggle_works_at_once(self):
        """Переключили картинки в /настройки или на сайте — панели меняются сразу, а не через полчаса."""
        from cogs import control
        with patch.object(livepanel, "refresh_all", AsyncMock()) as run:
            for mod in ("garage", "service", "treasury"):
                control.module_changed(self.bot, self.w.g, mod)
            await asyncio.sleep(0)
        self.assertEqual(run.await_count, 2)

    async def test_events(self):
        with patch.object(livepanel, "touch") as touch:
            await self.hub.on_family_event(self.w.g, "treaty", {})
            await self.hub.on_family_event(self.w.g, "rank", {})  # это делает cogs/livepanels
            self.hub.bot.is_family.return_value = True
            await self.hub.on_member_update(MagicMock(roles=[1]), MagicMock(roles=[1], guild=self.w.g))
            await self.hub.on_member_update(MagicMock(roles=[1]), MagicMock(roles=[1, 2], guild=self.w.g))
        self.assertEqual([c.args[2:] for c in touch.call_args_list], [("ch_diplo_archive",), ("ch_warns", "hub_member")])


class Update(Base):
    """На уже собранном сервере новая панель появляется сама при первом запуске новой версии."""

    def setUp(self):
        super().setUp()
        w = self.w
        w.db.gset(GID, "role:leader", w.roles["leader"].id)
        w.db.gset(GID, "hub_lead:moved", 1)
        for key in hub.BOARDS:
            if key != "ch_blacklist_ch":  # всё остальное поставлено прошлой версией
                w.db.gset(GID, f"panel:{key}", 9)
                w.db.gset(GID, f"panelv:{key}", hub.VERSIONS.get(key, 2))
        for k in ("audit", "voice_log", "forumwatch", "app_archive", "jobs", "quest", "friends_voice", "stream_creator", "meeting"):
            w.db.gset(GID, f"auto:{k}", 1)
        self.w.g.name = "Драгуновы"

    async def start(self):
        cog = server_setup.ServerSetup(self.bot)
        with patch.object(server_setup, "hide_voices_from_friends", AsyncMock(return_value=0)), \
                patch.object(server_setup.layout, "heal_bound", return_value=[]), \
                patch.object(server_setup, "ensure_new_channels", AsyncMock(return_value=[])):
            await cog.on_ready()

    async def test_blacklist_panel_appears(self):
        await self.start()
        sent = {k: len(c.sent) for k, c in self.ch.items() if c.sent}
        self.assertEqual(sent, {"blacklist_ch": 1})
        c = self.ch["blacklist_ch"]
        self.assertEqual([b.item.label for b in c.sent[0]["view"].children], ["Добавить", "Убрать", "Проверить", "Список"])
        self.assertEqual(c.sent[0]["file"].fp.read(2), JPG)
        self.assertEqual([str(m) for m in c.pins], [self.w.db.gget(GID, "panel:ch_blacklist_ch")])
        await self.start()  # следующий запуск: всё на месте
        self.assertEqual((len(c.sent), len(c.pins)), (1, 1))

    async def test_one_closed_channel(self):
        """В один канал боту писать нельзя — остальные панели всё равно ставятся."""
        for k in ("ch_warns", "ch_garage", "ch_game"):
            self.w.db.gdel(GID, f"panel:{k}")
        self.ch["warns"].fail = http_error(discord.Forbidden, 403)
        with self.assertLogs("family-bot.hub", "WARNING"):
            await self.start()
        self.assertEqual({k for k, c in self.ch.items() if c.sent}, {"garage", "game", "blacklist_ch"})


def press(user, guild):
    it = MagicMock(user=user, guild=guild, response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock())
    it.response.is_done = MagicMock(return_value=False)
    return it


class BlackList(Base):
    def setUp(self):
        super().setUp()
        self.panel = patch.object(self.bl, "changed").start()
        self.addCleanup(patch.stopall)

    def rows(self):
        return self.w.db.all("SELECT * FROM blacklist WHERE guild_id=? AND active=1 ORDER BY id", GID)

    async def enter(self, reason="слив", **kw):
        return await self.bl.enter(self.w.g, self.boss, reason, **kw)

    async def test_enter(self):
        w = self.w
        w.add("applications", user_id=self.petya.id, nick="Petya_Ivanov", static_id="137700", created_at=iso(9))
        r, notes = await self.enter("  слил \n состав " + "!" * 900, member=self.petya, days=7)
        self.assertEqual((r["discord_id"], r["static_id"], r["nick"], len(r["reason"]), notes), (self.petya.id, "137700", "Petya_Ivanov", 400,
                                                                                                         ["Исключён из семьи."]))
        self.assertTrue(r["reason"].startswith("слил состав"))
        self.assertGreater(r["until"], iso(-24 * 6))
        self.bot.expel.assert_awaited_once()
        self.assertEqual(len(self.ch["blacklist_ch"].sent), 1)
        self.bot.log.assert_awaited_once()
        self.panel.assert_called_once_with(w.g)

    async def test_one_record_per_person(self):
        """М-33: внесли второй раз — обновляем запись, иначе «убрать» сняло бы только одну."""
        await self.enter(nick="Vasya_Pupkin")
        r, notes = await self.enter("кидок", nick="vasya pupkin", static="55", days=3)
        self.assertEqual([(x["static_id"], x["reason"], bool(x["until"])) for x in self.rows()], [("55", "кидок", True)])
        self.assertIn("уже был", notes[0])
        await self.enter(nick="Vasya_Pupkin", static="99")  # тот же ник, другой Static ID — другой человек
        await self.enter(member=self.petya, static="55", expel=False)  # тот же Static — тот же человек
        self.assertEqual([(x["static_id"], x["discord_id"]) for x in self.rows()], [("55", self.petya.id), ("99", None)])

    async def test_closed_channel_is_not_a_failure(self):
        """М-33: карточка не ушла — человек всё равно в списке, и об этом сказано."""
        for err in (http_error(discord.Forbidden, 403), aiohttp.ServerDisconnectedError()):
            self.ch["blacklist_ch"].fail = err
            it = press(self.boss, self.w.g)
            with self.assertLogs("family-bot.blacklist", "WARNING"):
                await blacklist.Blacklist.add.callback(self.bl, it, "кидок", None, "7", None, 0, True)
            text = it.followup.send.await_args.args[0]
            self.assertIn("✅ В чёрном списке", text)
            self.assertIn("не ушла", text)
        self.assertEqual(len(self.rows()), 1)

    async def test_take_out(self):
        w = self.w
        r, _ = await self.enter(nick="A")
        w.add("blacklist", guild_id=OTHER, nick="Чужой", created_at=iso(1))
        self.assertIsNone(await self.bl.take_out(w.g, self.boss, r["id"] + 1))  # запись другой семьи
        self.assertEqual((await self.bl.take_out(w.g, self.boss, r["id"]))["id"], r["id"])
        self.assertIsNone(await self.bl.take_out(w.g, self.boss, r["id"]))  # уже убрана
        self.assertEqual((self.rows(), len(self.ch["blacklist_ch"].sent), self.panel.call_count), ([], 2, 2))
        self.assertIn("Убран из ЧС", self.bot.log.await_args.args[1])

    async def test_find(self):
        """С-4: находим по ID Discord в поле «ник или ID», по упоминанию и по Static ID из заявки участника."""
        w, uid = self.w, 111222333444555666
        w.add("blacklist", discord_id=uid, reason="а", created_at=iso(1))
        w.add("blacklist", static_id="137700", nick="Старый_Ник", reason="б", created_at=iso(1))
        w.add("blacklist", nick="Срок_вышел", until=iso(1), reason="в", created_at=iso(9))
        w.add("applications", user_id=self.petya.id, nick="Petya", static_id="137700", created_at=iso(9))
        w.add("applications", user_id=self.petya.id, nick="Petya", created_at=iso(1))  # в последней заявке Static не указан
        g, find = w.g, lambda **kw: (self.bl.find(w.g, **kw) or {"reason": None})["reason"]
        self.assertEqual([find(query=str(uid)), find(query=f"<@{uid}>"), find(query="137700"), find(query=" старый ")], ["а", "а", "б", "б"])
        self.assertEqual([find(member=self.petya), find(member=self.boss), find(query="Срок_вышел"), find(query="777"), find(query="")],
                         ["б", None, None, None, None])
        it = press(self.petya, g)
        await blacklist.Blacklist.check.callback(self.bl, it, str(uid), None)
        self.assertIn("Найден", it.response.send_message.await_args.kwargs["embed"].title)

    async def test_remove_by_choice(self):
        """«Убрать» без номера: список с выбором; права — на каждое нажатие."""
        await self.enter(nick="A")
        await self.enter(nick="B")
        it = press(self.hr, self.w.g)
        await blacklist.Blacklist.remove.callback(self.bl, it)
        view = it.response.send_message.await_args.kwargs["view"]
        self.assertTrue(it.response.send_message.await_args.kwargs["ephemeral"])
        self.assertEqual([o.label for o in view.children[0].options], ["B", "A"])
        view.children[0]._values = [view.children[0].options[0].value]
        pick = press(self.hr, self.w.g)
        self.assertTrue(await view.interaction_check(pick))
        await view.children[0].callback(pick)
        self.assertEqual([r["nick"] for r in self.rows()], ["A"])
        self.assertIn("Убран: B", pick.edit_original_response.await_args.kwargs["embed"].description)
        self.hr.roles = [self.w.roles["member"]]  # сняли с должности, а окно осталось открытым
        self.assertFalse(await view.interaction_check(press(self.hr, self.w.g)))
        self.assertFalse(await view.interaction_check(press(self.boss, self.w.g)))  # чужое окно

    async def test_long_list_by_pages(self):
        """М-33: показываем, сколько всего, и листаем; в эмбед влезает всегда."""
        for i in range(40):
            self.w.add("blacklist", nick=f"Ник{i}", reason="длинная причина " * (25 if i % 2 else 1), created_at=iso(1))
        it = press(self.petya, self.w.g)
        await blacklist.Blacklist.list_cmd.callback(self.bl, it)
        view, seen = it.response.send_message.await_args.kwargs["view"], 0
        self.assertIn("40", view.embed.title)
        for _ in range(40):
            self.assertLess(len(view.embed.description), 4096)
            seen += view.embed.description.count("`№")
            arrow = view.children[-1]
            if arrow.disabled:
                break
            await arrow.callback(press(self.petya, self.w.g))
        self.assertEqual(seen, 40)
        for c in view.children:
            self.assertNotIsInstance(c, discord.ui.Select)  # «Список» — только смотреть

    async def test_expired(self):
        """Срок вышел — запись больше не действует, панель обновляется."""
        self.w.add("blacklist", nick="A", until=iso(1), created_at=iso(9))
        self.w.add("blacklist", guild_id=OTHER, nick="B", until=iso(-1), created_at=iso(9))
        self.bot.get_guild.side_effect = lambda gid: self.w.g if gid == GID else MagicMock(id=gid)
        await blacklist.Blacklist.expire_loop.coro(self.bl)
        self.panel.assert_called_once_with(self.w.g)
        self.assertEqual(self.rows(), [])

    async def test_known_person_joins(self):
        w = self.w
        w.add("blacklist", static_id="137700", reason="б", created_at=iso(1))
        w.add("applications", user_id=self.petya.id, static_id="137700", created_at=iso(9))
        await self.bl.on_member_join(self.boss)
        self.assertEqual(self.ch["hrlog"].sent, [])
        await self.bl.on_member_join(self.petya)
        self.assertEqual(len(self.ch["hrlog"].sent), 1)


class Money(Base):
    def setUp(self):
        super().setUp()
        self.tr, self.t = self.w.treasury, int(time.time())
        self.off("service:boards")  # панель правится сразу, без паузы
        w = self.w
        w.add("treasury_tx", amount=12_000_000, kind="in", reason="продажа", ts=self.t - 10 * 86400)

    async def test_recount_is_not_income(self):
        """С-92: остаток после перерасчёта — не доход, а график не начинается с нуля."""
        await self.tr.recount(self.w.g, self.boss, 10_000_000)
        d = self.tr.board_data(self.w.g)
        self.assertEqual((d["balance"], d["week_in"], d["week_out"]), (10_000_000, 0, 0))
        self.assertEqual([d["points"][i][1] for i in (19, 21, 29, 30)], [0, 12_000_000, 12_000_000, 10_000_000])
        self.assertIn("Приход: 0", self.tr.report_text(self.w.g))
        await self.tr.recount(self.w.g, self.boss, 9_000_000)  # второй раз: прежний остаток тоже уходит в архив
        points = self.tr.board_data(self.w.g)["points"]
        self.assertEqual((points[29][1], points[30][1]), (12_000_000, 9_000_000))
        await self.tr.recount_undo(self.w.g, self.boss)
        self.assertEqual(self.tr.board_data(self.w.g)["points"][30][1], 10_000_000)

    def test_debtors_fit_one_message(self):
        """М-57: сколько бы ни было должников, ответ влезает в сообщение Discord (2000 знаков)."""
        self.w.db.gset(GID, "dues:amount", 50_000)
        for i in range(60):
            m = self.w.person(111222333444000000 + i, f"Боец {i}", "member")
            m.mention = f"<@{m.id}>"
            self.w.people.append(m)
            self.w.add("treasury_tx", user_id=m.id, amount=1234 + i, kind="due", ts=self.t)
        text = self.tr.debtors_text(self.w.g)
        self.assertLessEqual(len(text), 1950)
        self.assertEqual(text.count("• ") + int(text.rsplit(" ", 1)[1]), len(self.w.people))  # остальные — числом

    async def test_debtors_follow_the_calendar(self):
        """М-92: начался новый период взносов — табло обновляется и без операций, в любой час."""
        self.stand("ch_treasury_log")
        self.w.db.gset(GID, "dues:amount", 50_000)
        clock = patch.object(treasury, "msk_now", return_value=dt.datetime(2026, 12, 21, 1, 0, tzinfo=dt.timezone(dt.timedelta(hours=3))))
        with clock:
            await treasury.Treasury.remind_loop.coro(self.tr)
        self.assertEqual(len(self.ch["treasury_log"].edits), 1)

    async def test_lost_connection_does_not_repeat_payout(self):
        """С-174: связь оборвалась на ЛС и на журнале — выплата проведена один раз, человеку сказано «выплачено»."""
        for m in self.w.people:
            m.send = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
        self.ch["treasury_log"].fail = aiohttp.ServerDisconnectedError()
        with self.assertLogs("family-bot.treasury", "INFO"):
            text = await self.tr.payout(self.w.g, self.boss, [(self.petya, 100), (self.hr, 200)], "за ивент")
            fine = await self.tr.fine(self.w.g, self.boss, self.petya, 500, "опоздал")
        self.assertIn("Выплачено 2 чел.", text)
        self.assertIn("Штраф №1", fine)
        self.assertEqual(self.tr.balance(GID), 12_000_000 - 300)

    async def test_confirmed_operation_is_not_lost(self):
        """С-175: Discord не принял ответ на кнопку — подтверждённую операцию всё равно проводим."""
        self.w.add("treasury_pending", actor_id=self.boss.id, kind="payout", ts=self.t,
                   payload='{"pairs": [[%d, 700]], "reason": "премия"}' % self.boss.id)
        self.boss.send = AsyncMock()
        it = press(self.petya, self.w.g)
        self.petya.roles = [self.w.roles["treasurer"]]
        it.response.edit_message = AsyncMock(side_effect=http_error(discord.NotFound, 404))
        it.followup.send = AsyncMock(side_effect=http_error(discord.NotFound, 404))
        with self.assertLogs("family-bot.treasury", "WARNING"):
            await self.tr.decide_pending(it, 1, True)
        self.assertEqual(self.tr.balance(GID), 12_000_000 - 700)
        self.assertIn("Выплачено 1 чел.", self.bot.log.await_args.args[1])  # итог — в канал казны
        await self.tr.decide_pending(it, 1, True)  # второе нажатие
        self.assertEqual(self.tr.balance(GID), 12_000_000 - 700)


class Buttons(unittest.IsolatedAsyncioTestCase):
    """С-233: кнопка, которую человек видит в разделе, ему не отказывает — у каждой должности."""

    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.bot = FamilyBot(presences=False)
        self.addAsyncCleanup(self.bot.close)
        self.bot.wait_until_ready = AsyncMock(side_effect=asyncio.Event().wait)  # фоновые циклы не стартуют
        for ext in config.EXTENSIONS:
            await self.bot.load_extension(ext)
        for name in ("is_family", "feature"):
            patch.object(self.bot, name, return_value=True).start()
        self.addCleanup(patch.stopall)

    def inter(self, role):
        rights = next(perms for key, _, _, perms, _ in config.ROLES if key == role)
        perms = discord.Permissions.all() if rights.get("administrator") else discord.Permissions(send_messages=True, **rights)
        m = MagicMock(spec=discord.Member, id=7, guild_permissions=perms)
        m.guild = MagicMock(id=GID, owner_id=1)
        patch.object(self.bot, "has", side_effect=lambda who, keys: role in keys).start()
        it = MagicMock(client=self.bot, user=m, guild=m.guild, response=AsyncMock(), command=None)
        it.response.is_done = MagicMock(return_value=False)
        return it

    async def test_visible_buttons_work(self):
        seen = {}
        for role in config.FAMILY_RANKS:
            it = self.inter(role)
            for sec, (_, _, need, acts) in hub.SECTIONS.items():
                if not hub.can_see(self.bot, it.user, need):
                    continue
                seen[role, sec] = [b.k for b in hub.section_view(self.bot, sec, it.user).children]
                for key in seen[role, sec]:
                    cmd = hub.find_command(self.bot, hub.ACTIONS[key][2] or "")
                    if cmd:
                        with self.subTest(role=role, button=key):
                            self.assertTrue(await hub.can_run(self.bot, it, cmd))
                self.assertLessEqual(set(seen[role, sec]), set(acts))
        for role in ("deputy", "council"):  # рейд включает руководство — речью и кнопкой одинаково
            self.assertLessEqual({"sec", "raid_on", "raid_off"}, set(seen[role, "mod"]))
        self.assertEqual(set(seen["deputy", "setup"]), {"wizard", "modules", "ai", "perms"})
        self.assertNotIn("raid_on", seen["hr_head", "mod"])  # кадрам рейд не по должности — кнопки и нет
        self.assertIn("bl_del", seen["hr_head", "mod"])
        self.assertEqual(seen["member", "black"], ["bl_check", "bl_list"])
        self.assertIn("appeals", seen["council", "apps"])
        self.assertNotIn("appeals", seen["recruiter", "apps"])  # обращения читает только руководство

    async def test_admin_group_still_closed(self):
        cmd = hub.find_command(self.bot, "бот статус")
        self.assertFalse(cmd.checks)
        self.assertFalse(await hub.can_run(self.bot, self.inter("council"), cmd))

    async def test_blacklist_window(self):
        """«Добавить» на панели ЧС: всё одним окном, причина — не длиннее, чем примет команда."""
        it = self.inter("leader")
        await hub.start_action(self.bot, it, "bl_add")
        modal = it.response.send_modal.await_args.args[0]
        self.assertEqual(set(modal.fields), {"member", "reason", "static", "nick", "days"})
        self.assertEqual(modal.fields["reason"][2].max_length, blacklist.REASON_MAX)
        self.assertEqual(modal.fields["nick"][2].max_length, 200)
        with patch.object(self.bot.get_cog("Blacklist"), "window", AsyncMock()) as window:
            await hub.start_action(self.bot, self.inter("hr_head"), "bl_del")  # номер не спрашиваем — сразу список
        self.assertTrue(window.await_args.args[1])

    async def test_channel_choice_in_window(self):
        """М-84: у команды есть параметр «канал» — выбираем его прямо в окне, а не «набери команду»."""
        plan = hub.Plan(hub.find_command(self.bot, "ретранслятор настроить"), {})
        self.assertEqual((plan.missing, [p.name for p in plan.channels]), ([], ["src", "dst"]))
        it = self.inter("leader")
        await hub.start_action(self.bot, it, "relay_set")
        modal = it.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, hub.OneModal)
        news, chosen = MagicMock(id=77), MagicMock()
        chosen.resolve.return_value = news
        for name, (kind, _p, c) in modal.fields.items():
            if kind == "channel":
                self.assertIn(discord.ChannelType.text, c.channel_types)
                c._values = [chosen] if name == "src" else []
            elif kind == "text":
                c._value = ""
        with patch.object(hub, "execute", AsyncMock()) as run:
            await modal.on_submit(self.inter("leader"))
        self.assertEqual(run.await_args.args[3], {"src": news})


class Failure(unittest.TestCase):
    """М-10: команда из панели упала — человеку без внутренностей (пути, SQL, коды Discord)."""

    def test_text(self):
        cmd = MagicMock(qualified_name="ранг", binding=None)
        for err, words in ((ValueError("no such column: secret_col"), "Ошибка уже записана"),
                           (discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Permissions"), "роль бота")):
            it = press(MagicMock(), MagicMock())
            cmd.callback = AsyncMock(side_effect=err)
            with patch.object(hub, "can_run", AsyncMock(return_value=True)), self.assertLogs("family-bot.hub", "ERROR"):
                asyncio.run(hub.execute(MagicMock(), it, cmd, {}))
            text = it.response.send_message.await_args.args[0]
            self.assertIn(words, text)
            self.assertNotRegex(text, "secret_col|Missing Permissions|403")


if __name__ == "__main__":
    unittest.main()
