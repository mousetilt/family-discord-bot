# -*- coding: utf-8 -*-
"""Средние и мелкие находки аудита, участок e4: объявления, ретранслятор, форум, игра, голос, юрист, слежка, картинки. Без сети."""
import asyncio
import io
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from core import imagine, newsart, uploads
from tests.discord_stand import GID, fail
from tests.test_fix_d4 import NS, JarvisCase, Man
from tests.test_medium_e2 import People


def picture(w, h, fmt="PNG", **kw):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (w, h), (40, 90, 160)).save(out, fmt, **kw)
    return out.getvalue()


def text_channel(cid=70, name="новости"):
    c = MagicMock(spec=discord.TextChannel, id=cid, mention=f"<#{cid}>")
    c.name = name
    c.send = AsyncMock()
    c.permissions_for.return_value = discord.Permissions.all()
    return c


def press(user, **kw):
    """Нажатие кнопки: ответы бота — в .said."""
    i = MagicMock(user=user, **kw)
    i.said = []
    for box, names in ((i.response, ("send_message", "edit_message", "defer", "send_modal")), (i.followup, ("send",)),
                       (i, ("edit_original_response",))):
        for n in names:
            async def say(*a, _n=n, **k):
                i.said.append(str(a[0] if a else k.get("content")))
            setattr(box, n, AsyncMock(side_effect=say))
    return i


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = People()
        self.bot, self.g = self.p.bot, self.p.g
        self.news = text_channel()
        self.bot.db.gset(GID, "ch:news", 70)
        self.g.get_channel.side_effect = lambda i: self.news if i == 70 else None
        self.g.me = MagicMock()
        self.bot.get_guild = lambda i: self.g if i == GID else None
        self.lead, self.boy = self.p.add(1, "leader"), self.p.add(2, "member")
        for p in (patch.object(type(self.bot), "home_guilds", [self.g]), patch.object(self.bot, "is_family", lambda g: True)):
            p.start()
            self.addCleanup(p.stop)
        self.bot.log = AsyncMock()

    async def bg(self):
        for t in list(self.bot.__dict__.get("_bg_tasks", ())):
            await asyncio.wait([t])


class Announce(Base):
    def setUp(self):
        super().setUp()
        from cogs import automation
        self.mod = automation
        with patch.object(automation.tasks.Loop, "start"):
            self.au = automation.Automation(self.bot)

    async def tick(self, ago, **kw):
        rid = self.bot.db.q("INSERT INTO scheduled(guild_id, author_id, title, text, ping_all, voice, run_at) VALUES(?,?,?,?,?,?,?)",
                            GID, 1, "Сбор сегодня", "в 20:00", 1, kw.get("voice", 0), int(time.time()) - ago).lastrowid
        await self.au.sched_loop.coro(self.au)
        return rid, self.status(rid)

    def status(self, rid):
        return self.bot.db.one("SELECT status FROM scheduled WHERE id=?", rid)["status"]

    async def test_late_asks_author(self):
        """С-119: опоздало больше чем на два часа — само не выходит, решает автор; второе нажатие ничего не публикует."""
        rid, st = await self.tick(3 * 3600)
        self.news.send.assert_not_awaited()
        self.assertEqual(st, "late")
        self.assertIn("не вышло", self.lead.send.await_args.args[0])
        ids = [c.custom_id for c in self.lead.send.await_args.kwargs["view"].children]
        self.assertEqual(ids, [f"schl:pub:{rid}", f"schl:del:{rid}"])
        no = press(self.boy)
        await self.au.late_decide(no, "pub", rid)
        self.assertIn("⛔", no.said[0])
        yes = [press(self.lead), press(self.lead)]
        await asyncio.gather(*(self.au.late_decide(i, "pub", rid) for i in yes))
        self.news.send.assert_awaited_once()
        self.assertEqual(self.status(rid), "done")
        self.assertEqual((await self.tick(3600))[1], "done")  # час — ещё выходит само

    async def test_module_off_and_gather(self):
        self.bot.db.gset(GID, "mod:auto:schedule", "0")
        self.assertEqual((await self.tick(5))[1], "late")
        self.news.send.assert_not_awaited()
        self.au.fire_reminder = AsyncMock()
        for kind, ago in (("gather", 1200), ("remind", 1200)):
            self.au.remind_later(self.g, kind, time.time() - ago, user_id=2)
        await self.au.sched_loop.coro(self.au)
        self.assertEqual([c.args[0]["kind"] for c in self.au.fire_reminder.await_args_list], ["remind"])

    async def test_voice_apart(self):
        """С-120: озвучка не держит очередь и не портит вышедшее объявление."""
        music = MagicMock(voice_targets=lambda g: [])
        gate = asyncio.Event()

        async def slow(*a, **k):
            await gate.wait()
            raise RuntimeError("голос упал")
        music.announce = slow
        self.bot.get_cog = lambda n: music if n == "Music" else None
        rid, st = await asyncio.wait_for(self.tick(5, voice=1), 2)
        self.assertEqual(st, "done")
        gate.set()
        with self.assertLogs("family-bot", "ERROR"):
            await self.bg()
            await asyncio.sleep(0)
        self.assertEqual(self.status(rid), "done")

    async def test_failure_says_why(self):
        self.news.send.side_effect = fail(400, 50035, "Invalid Form Body")
        with self.assertLogs("family-bot.auto", "ERROR"):
            _, st = await self.tick(5)
        self.assertEqual(st, "fail")
        self.assertIn("Invalid Form Body", self.bot.log.await_args.args[1])
        self.assertIn("Invalid Form Body", self.lead.send.await_args.args[0])

    async def test_feed_address(self):
        """С-10: внутренний адрес хостинга лентой не станет."""
        self.assertIsNone(await self.au.fetch_feed("http://127.0.0.1:26076/rss"))

    async def test_relay_isolated(self):
        """С-207: сбой и медленный ИИ одной семьи не останавливают остальных."""
        fams = [discord.Object(i) for i in range(1, 5)]
        seen, gate = [], asyncio.Event()
        self.bot.db.gset(2, "relay:rss", "https://x")
        self.bot.feature = lambda g, k: True

        async def catchup(g, until):
            if g.id == 1:
                await gate.wait()
            if g.id == 2:
                raise OSError("нет места")
            seen.append(g.id)
        self.au.relay_catchup, self.au.fetch_feed = catchup, AsyncMock(side_effect=OSError("диск"))
        with patch.object(type(self.bot), "home_guilds", fams), self.assertLogs("family-bot.auto", "ERROR") as logs:
            t = asyncio.create_task(self.au.rss_loop.coro(self.au))
            await asyncio.sleep(0.05)
            self.assertEqual(seen, [3, 4])
            gate.set()
            await t
        self.assertEqual((sorted(seen), len(logs.records)), ([1, 3, 4], 2))

    async def test_cover_without_place(self):
        """С-207: на диске нет места — новость выходит без обложки."""
        with patch.object(newsart, "cover", AsyncMock(return_value=b"png")), \
                patch.object(uploads, "save_post", side_effect=OSError("нет места")), self.assertLogs("family-bot.auto", "ERROR"):
            self.assertIsNone(await self.au.make_cover(self.g, "т", "т"))

    async def test_long_queue(self):
        """М-54: длинная очередь помещается и листается."""
        for i in range(45):
            self.bot.db.q("INSERT INTO scheduled(guild_id, author_id, title, text, run_at) VALUES(?,?,?,'',?)", GID,
                          10 ** 18, "Очень длинный заголовок объявления о сборе " * 3, int(time.time()) + 100 + i)
        i = press(self.lead, guild=self.g)
        await self.au.c_sched_list.callback(self.au, i)
        kw = i.response.send_message.await_args.kwargs
        self.assertLessEqual(len(kw["embed"].description), 4096)
        self.assertIn("страница 1 из 3", kw["embed"].footer.text)
        await kw["view"].children[2].callback(i)
        self.assertIn("страница 2 из 3", i.response.edit_message.await_args.kwargs["embed"].footer.text)

    async def test_draft_cover_in_time(self):
        """М-72: рисунок не успел — обложка без него; черновик устарел — кнопки сняты и сказано, что делать."""
        async def cover(bot, g, title, text, mode, **kw):
            if mode == "ai":
                await asyncio.sleep(5)
            return mode.encode()
        with patch.object(self.mod, "COVER_SEC", 0.01), patch.object(newsart, "cover", cover):
            self.assertEqual(await self.au.cover_png(self.g, "т", "т", "ai"), b"plain")
        v = self.mod.DraftView(self.au, 1, "pr", "т", "т", "т")
        v.last = press(self.lead)
        await v.on_timeout()
        self.assertIn("/черновик", v.last.said[0])


class Pictures(Base):
    def setUp(self):
        super().setUp()
        from cogs.pictures import Pictures as Cog
        self.cog = Cog(self.bot)

    def row(self, **kw):
        return {"id": 1, "guild_id": GID, "user_id": 2, "prompt": "cat", "shape": "wide", "title": "Кот", "src_msg": None, **kw}

    async def test_fast_presses(self):
        """С-197: быстрые нажатия — одна картинка и одно место в лимите; отказали в ответе — место вернулось."""
        self.cog.paint = AsyncMock()

        async def slow(*a, **k):
            await asyncio.sleep(0)
        clicks = [press(self.boy) for _ in range(5)]
        for c in clicks:
            c.response.send_message = AsyncMock(side_effect=slow)
        await asyncio.gather(*(self.cog.again(c, self.row()) for c in clicks))
        await self.bg()
        self.assertEqual((self.cog.paint.await_count, imagine.used(self.bot.db, GID, 2)), (1, 1))
        self.cog.busy.clear()
        bad = press(self.boy)
        bad.response.send_message = AsyncMock(side_effect=fail(404, 10062))
        with self.assertRaises(discord.NotFound):
            await self.cog.again(bad, self.row())
        self.assertEqual((self.cog.busy, imagine.used(self.bot.db, GID)), (set(), 1))

    async def test_covers_share_limit(self):
        """С-197: обложки тратят общий лимит семьи и без него не рисуются."""
        self.bot.get_cog = lambda n: self.cog
        self.bot.db.gset(GID, "set:image_daily", 2)
        draw = AsyncMock(return_value=(picture(64, 64), "x"))  # слишком мелкая — просит ещё попытку
        info = {}
        with patch.object(imagine, "compose", AsyncMock(return_value={"prompt": "p"})), patch.object(imagine, "draw", draw):
            await newsart.ai_background(self.bot, self.g, "Т", "т", info=info)
        self.assertEqual((draw.await_count, imagine.used(self.bot.db, GID)), (2, 2))
        self.assertIn("картинки семьи на сегодня кончились", info["notes"])
        self.assertIn("кончились", self.cog.deny(self.g, self.boy))

    def test_huge_pictures(self):
        """С-139: предел по числу точек — до распаковки; узкая полоса не раздувается."""
        big = picture(7700, 7700)
        self.assertLess(len(big), 1_000_000)
        from PIL import Image
        with patch.object(Image.Image, "convert", side_effect=AssertionError("распаковали")), \
                self.assertRaisesRegex(imagine.ImageError, "огромная"):
            imagine.prepare(big)
        with self.assertRaises(ValueError):
            newsart._cover_crop(Image.open(io.BytesIO(picture(20, 1500))))
        phone = Image.open(io.BytesIO(picture(7000, 5000, "JPEG")))
        self.assertLessEqual(max(uploads.shrink(phone, 1024).size), 2048)
        self.assertEqual(newsart._cover_crop(Image.open(io.BytesIO(picture(900, 1600)))).size, (newsart.W, newsart.H))


class Page:
    """Вместо ForumClient: темы раздела 1513 постранично."""
    closed = False

    def __init__(self, pages=(), error=None):
        self.pages, self.error, self.asked = list(pages), error, []

    async def forum_page(self, fid, page=1):
        self.asked.append((fid, page))
        if self.error:
            raise self.error
        return self.pages[page - 1] if fid == 1513 and page <= len(self.pages) else []

    async def thread(self, tid, latest=False):
        return {"title": "Жалоба", "prefix": "", "forum_id": 1513, "locked": False, "pages": 1}, [
            {"id": tid, "author": "Кто-то", "ts": 5, "text": "Ник нарушителя: Ваня Ульянов"}]


def threads(first, n, ts):
    return [{"id": first + i, "title": f"Тема {first + i}", "author": "А", "last_ts": ts - i, "prefix": "", "locked": False,
             "sticky": False} for i in range(n)]


class Forum(Base):
    def setUp(self):
        super().setUp()
        from cogs import forumwatch
        self.mod = forumwatch
        with patch.object(forumwatch.tasks.Loop, "start"):
            self.fw = forumwatch.ForumWatch(self.bot)
        self.bot.get_cog = lambda n: self.fw if n == "ForumWatch" else None
        self.bot.db.gset(GID, "family:name", "Ульяновы")
        self.bot.db.gset(GID, "forum:seeded", "1")
        self.cases = text_channel(71, "дела")
        self.bot.db.gset(GID, "ch:forumwatch", 71)
        self.g.get_channel.side_effect = {70: self.news, 71: self.cases}.get
        self.boy.display_name = "Петя Ульянов [55555]"

    def case(self, tid=100, who="Ваня Ульянов", **kw):
        d = {"guild_id": GID, "thread_id": tid, "title": f"Жалоба {tid}", "url": f"u{tid}", "kind": "жалоба", "role": "defendant",
             "defendant": who, "status": "pending", "updated_ts": tid, **kw}
        return self.bot.db.q(f"INSERT INTO forum_cases({','.join(d)}) VALUES({','.join('?' * len(d))})", *d.values()).lastrowid

    def row(self, cid):
        return self.bot.db.one("SELECT * FROM forum_cases WHERE id=?", cid)

    async def check(self, client):
        self.fw.client, self.fw.creds = lambda g, c: client, lambda g: ("a", "b")
        return await self.fw.check(self.g, manual=True)

    async def test_closed_channel_hides_cases(self):
        """С-24: канал дел закрыт человеку — Швейцар, команда, юрист и аналитик говорят только о его собственных делах."""
        from cogs.assistant import Assistant
        from core import analyst, brief
        self.case(100, "Ваня Ульянов")
        self.case(101, "Петя Ульянов (55555)")
        self.bot.db.gset(GID, "forum:last_ok", int(time.time()))
        self.cases.permissions_for.side_effect = lambda m: discord.Permissions(view_channel=m is self.lead)
        a = Assistant.__new__(Assistant)
        a.bot = self.bot
        for who, sees in ((self.boy, False), (self.lead, True)):
            text = await a.forum_check(MagicMock(), self.g, who, {"scope": "family"})
            i = press(who, guild=self.g)
            await self.fw.cases.callback(self.fw, i)
            kw = i.response.send_message.await_args
            shown = kw.kwargs["embed"].description if "embed" in kw.kwargs else kw.args[0]
            law = self.fw.cases_context(self.g, "какие дела?", who)[0]
            own = "\n".join(brief.case_lines(self.bot, self.g, member=who))
            space = analyst.Space(self.bot, self.g, who)
            data = str(space.l_forum_cases())
            space.close()
            for said in (text, shown, law, own, data):
                self.assertEqual(("Жалоба 101" in said, "Жалоба 100" in said), (True, sees), said)

    async def test_lead_only_channel(self):
        """С-24: «только руководство» закрывает канал и @everyone, и ролям с дополнительными значениями."""
        self.bot.db.gset(GID, "rolex:member", str(self.p.roles["mentor"].id))
        self.cases.set_permissions = AsyncMock()
        self.g.default_role = MagicMock()
        i = press(self.lead, guild=self.g)
        await self.fw.set_channel.callback(self.fw, i, self.cases, True)
        see = {id(c.args[0]): c.kwargs["view_channel"] for c in self.cases.set_permissions.await_args_list}
        self.assertIs(see[id(self.g.default_role)], False)
        self.assertIs(see[id(self.p.roles["mentor"])], False)
        self.assertIs(see[id(self.p.roles["leader"])], True)

    async def test_family_report_is_fast(self):
        """С-208: сводка по большой семье не держит бота: текст каждого дела разбирается один раз."""
        for n in range(3, 103):
            self.p.add(n, "member").display_name = f"Имя{n} Ульянов [{70000 + n}]"
        self.p.members[50].display_name = "Феликс Ульянов [70050]"
        body = "Истец Иса Мавроди. Нарушитель Феликс Ульянов стрелял. " * 70
        for n in range(200):
            self.case(1000 + n, "Феликс Ульянов", body=body)
        self.bot.db.gset(GID, "forum:last_ok", int(time.time()))
        with patch.object(self.mod, "norm", wraps=self.mod.norm) as norm:
            text = self.fw.family_report(self.g)
        self.assertIn("**Феликс Ульянов [70050]**", text)
        self.assertLess(norm.call_count, 3000)  # было — по разу на пару «человек × дело»: больше сорока тысяч

    async def test_one_card(self):
        """С-135: проверка и /форум канал ставят карточку одновременно — в канале одна."""
        cid = self.case()

        async def slow(*a, **k):
            await asyncio.sleep(0.01)
            return MagicMock(id=900)
        self.cases.send.side_effect = slow
        await asyncio.gather(self.fw.post_card(self.g, cid), self.fw.post_missing_cards(self.g))
        self.cases.send.assert_awaited_once()

    async def test_manual_case(self):
        """С-232: дело без ссылки руководство закрывает, правит и удаляет; рядовой — нет; всё — в журнал."""
        self.cases.send.return_value = MagicMock(id=900)
        self.assertIn("Изменить дело", await self.fw.add_manual_case(self.g, {"defendant": "Ваня Ульянов"}, self.lead))
        cid = self.bot.db.one("SELECT id FROM forum_cases")["id"]
        self.assertEqual(self.cases.send.await_args.kwargs["view"].children[0].custom_id, f"fcase:{cid}")
        card = MagicMock(edit=AsyncMock(), delete=AsyncMock())
        self.cases.fetch_message = AsyncMock(return_value=card)
        no = press(self.boy, guild=self.g)
        await self.fw.case_menu(no, cid)
        await self.fw.case_change(no, cid, {"status": "closed"})
        self.assertTrue(all("⛔" in x for x in no.said))
        yes = press(self.lead, guild=self.g)
        await self.fw.case_change(yes, cid, {"status": "reviewed", "result": "Жалоба отклонена", "defendant": "Петя Ульянов"})
        r = self.row(cid)
        self.assertEqual((r["status"], r["verdict"], r["member_id"]), ("reviewed", "good", 2))
        self.assertIn("Жалоба отклонена", str(card.edit.await_args.kwargs["embed"].to_dict()))
        self.assertIn("🟢 рассмотрено", self.bot.log.await_args.args[1])
        await self.fw.case_delete(yes, cid)
        card.delete.assert_awaited_once()
        self.assertIsNone(self.row(cid))

    async def test_deleted_case_stays_deleted(self):
        """С-232: удалённое дело с темой форума не заводится заново от нового ответа."""
        cid = self.case(100)
        await self.fw.case_delete(press(self.lead, guild=self.g), cid)
        await self.check(Page([threads(100, 1, int(time.time()))]))
        self.assertIsNone(self.bot.db.one("SELECT 1 FROM forum_cases"))

    async def test_no_mentions(self):
        """С-183: чужой текст с форума никого не зовёт."""
        ch = text_channel(5)
        self.fw.check_safe = AsyncMock()
        self.fw.fresh_later(self.g, ch, None, report=lambda: "Жалоба <@&1> @everyone")
        await self.bg()
        self.assertEqual(ch.send.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_pages_after_downtime(self):
        """С-70: после простоя раздел листаем до прошлого прохода; обычная проверка — одна страница."""
        now = int(time.time())
        pages = [threads(1000 * p, 20, now - p * 40000) for p in range(1, 6)]
        for fid in self.mod.SECTIONS:
            self.bot.db.gset(GID, f"forum:sec:{fid}", now - 100000)
        c = Page(pages)
        with patch.object(self.fw, "read", AsyncMock()):
            await self.check(c)
            self.assertEqual([p for f, p in c.asked if f == 1513], [1, 2, 3])
            c.asked.clear()
            await self.check(c)
        self.assertEqual([p for f, p in c.asked if f == 1513], [1])
        with patch.object(self.fw, "read", AsyncMock()):
            for fid in self.mod.SECTIONS:
                self.bot.db.gset(GID, f"forum:sec:{fid}", 5)
            c = Page([threads(9000, 20, now)] * 30)  # форум на лишние страницы отдаёт последнюю
            await self.check(c)
        self.assertEqual([p for f, p in c.asked if f == 1513], [1, 2])

    async def test_no_access_told_once(self):
        """С-134: аккаунту не видны разделы — сказали один раз и отдыхаем 6 часов."""
        from core.kb import NoAccess
        self.fw.alert = AsyncMock()
        for _ in range(3):
            await self.check(Page(error=NoAccess("нет прав")))
        self.fw.alert.assert_awaited_once()
        self.assertGreater(self.fw.backoff[GID] - time.time(), 5 * 3600)
        await self.check(Page([threads(1, 1, 1)]))
        self.assertIsNone(self.bot.db.gget(GID, "forum:noaccess_told"))

    async def test_forum_rest_is_common(self):
        """М-39: форум попросил сбавить обороты — не ходит никто, ручная проверка говорит, сколько ждать."""
        from core import kb
        from core.forum import ForumClient
        with patch.dict(kb._forum, {"until": time.monotonic() + 600}):
            c = Page()
            self.assertIn("мин", await self.check(c))
            self.assertEqual(c.asked, [])
            i = press(self.lead, guild=self.g)
            await self.fw.check_now.callback(self.fw, i)
            self.assertIn("через 10 мин", i.said[0])
            for go in (ForumClient().get("https://forum.russia.online/forums/1/"),
                       kb._fetch(None, "https://forum.russia.online/threads/x.1/", 1)):
                with self.assertRaises(kb.FetchBlocked):
                    await go
        slept = []
        with patch.dict(kb._forum, {"next": float("-inf"), "until": float("-inf")}), \
                patch.object(kb.asyncio, "sleep", AsyncMock(side_effect=slept.append)):
            await kb.forum_turn()
            await kb.forum_turn()  # другой клиент, а очередь та же
        self.assertEqual((len(slept), slept[0] >= 1.9), (1, True))

    async def test_forget_account(self):
        """М-79: «-» в /форум вход выключает модуль, а начатая проверка останавливается и куку не сохраняет."""
        from core.forum import Stopped
        from core import secret
        with patch.dict("os.environ", DISCORD_TOKEN="т"):
            self.bot.db.gset(GID, "forum:login", "a")
            self.bot.db.gset(GID, "forum:pass", secret.encrypt("p"))
            old = self.fw.client(self.g, self.fw.creds(self.g))
            m = self.mod.AccountModal(self.fw)
            m.login._value = "-"
            i = press(self.lead, guild=self.g)
            await m.on_submit(i)
            old.on_cookies({"xf_user": "1"})
        self.assertIn("выключен", i.said[-1])
        self.assertFalse(self.bot.feature(self.g, "forum:watch"))
        self.assertIsNone(self.bot.db.gget(GID, "forum:cookies"))
        with self.assertRaises(Stopped):
            await old.get("https://forum.russia.online/")
        self.assertIn("прервана", await self.check(Page(error=Stopped("x"))))
        self.assertIsNone(self.bot.db.gget(GID, "forum:auth_fail"))

    async def test_id_of_new_case(self):
        """М-21: пока ИИ читал тему, дело завели вручную — чужой номер (lastrowid прошлой вставки) не берём."""
        other = self.case(7)
        manual = []

        async def classify(*a):
            manual.append(self.case(100, "Ваня Ульянов"))
            self.bot.db.q("INSERT INTO forum_people(guild_id, name) VALUES(?, 'Кто')", GID)
            return {"role": "defendant", "who": "Ваня Ульянов"}
        self.fw.classify, self.fw.post_card = classify, AsyncMock()
        rx, hrx, people, ignore = self.fw.matchers(self.g)
        await self.fw.read(self.g, Page(), 100, None, rx, hrx, people, ignore, {"read": 0, "new": 0, "upd": 0})
        self.fw.post_card.assert_not_awaited()
        self.assertIsNone(self.row(other)["notified_status"])
        self.assertIn("уже есть", await self.fw.add_manual_case(
            self.g, {"defendant": "Ваня Ульянов", "url": "https://forum.russia.online/threads/x.100/"}, self.lead))

    async def test_guess_is_not_forever(self):
        """М-20: вердикт поставлен по словам, пока ИИ не отвечал, — позже ИИ его пересчитает, но не бесконечно."""
        cid = self.case(100, status="reviewed", decision="В удовлетворении отказано")
        ai = MagicMock(on=True, ask_json=AsyncMock(side_effect=RuntimeError("лимит")))
        self.bot.ai_for = lambda g: ai
        await self.fw.fill_verdicts(self.g)
        self.assertEqual(self.row(cid)["verdict"], "good")
        await self.fw.fill_verdicts(self.g)
        self.assertEqual(ai.ask_json.await_count, 1)  # не сразу же
        ai.ask_json = AsyncMock(return_value={"decided": True, "short": "штраф 5к", "verdict": "bad"})
        with patch.object(self.mod, "H_PAUSE", 0):
            await self.fw.fill_verdicts(self.g)
            await self.fw.fill_verdicts(self.g)
        self.assertEqual((self.row(cid)["verdict"], self.row(cid)["outcome"], ai.ask_json.await_count), ("bad", "штраф 5к", 1))

    async def test_surname(self):
        """С-231: фамилии на -ский, -ый, не склоняемые, короткие и латиницей; своя — /форум фамилия."""
        from core.forum import surname_rx, surname_stem
        for fam, yes, no in (("Ульяновы", "Ульянова Ulyanov ульяновым", "Ульяновск"),
                             ("Ковальские", "Ковальский Ковальского Ковальской Kovalsky", "Ковальчук"),
                             ("Чёрные", "Чёрный Черного Черных", "черный"), ("Трубецкие", "Трубецкой Трубецкому", "Трубец"),
                             ("Шелби", "Шелби Shelby", "Шелб"), ("Corleone", "Корлеоне Corleone", "Корлеон"), ("Ли", "Ли Li", "ли"),
                             ("Корлеоне", "Корлеоне Corleone", "Корлеон"), ("Новики", "Новик Новику Новики", "Новиков")):
            rx = surname_rx(surname_stem(fam))
            for w in yes.split():
                self.assertTrue(rx.search(f"на {w}".replace("ё", "е")), (fam, w))
            self.assertFalse(rx.search(f"на {no}"), (fam, no))
        i = press(self.lead, guild=self.g)
        await self.fw.surname_cmd.callback(self.fw, i, "Ковальский, Corleone")
        self.assertIn("Ковальского", i.said[0])
        self.assertTrue(self.fw.matchers(self.g)[0].search("жалоба на Корлеоне"))
        bad = press(self.lead, guild=self.g)
        await self.fw.surname_cmd.callback(self.fw, bad, "123")
        self.assertIn("❌", bad.said[0])


class LawBase(Base):
    def setUp(self):
        super().setUp()
        from cogs import lawyer
        self.mod, self.law = lawyer, lawyer.Lawyer(self.bot)
        self.kb = self.bot.kb

    def doc(self, title="УК", url="https://forum.russia.online/threads/x.12345/", text="", cat="laws"):
        return self.kb.add(GID, title, url, cat, text, 0)[0]

    def text(self, i):
        return self.bot.db.one("SELECT content FROM kb_docs WHERE id=?", i)["content"]


class LawDocs(LawBase):
    async def test_foreign_forum(self):
        """С-77: тема 12345 чужого форума — не тема 12345 нашего."""
        from core.forum import thread_id
        self.assertIsNone(thread_id("https://other.example/threads/ustav.12345/"))
        self.assertEqual([thread_id(x) for x in ("/threads/ustav.12345/", "https://forum.russia.online/threads/12345/")], [12345] * 2)
        fw = MagicMock(fetch_doc=AsyncMock(return_value=("чужое", "чужой текст", "u")))
        self.bot.get_cog = lambda n: fw if n == "ForumWatch" else None
        self.law.fetch = AsyncMock(return_value=("Устав", "наш текст", "u"))
        r = {"url": "https://other.example/threads/ustav.12345/", "category": "family"}
        self.assertEqual(await self.law.fetch_for(self.g, r, None, True), "наш текст")

    async def test_shrunk_law(self):
        """С-75: тему форума берём и сократившейся — с пометкой; короткий ответ обычного сайта — нет, и это видно в отчёте."""
        long = "\n".join(f"Статья {n}. Норма номер {n} о порядке в городе." for n in range(200))
        gone = "Документ утратил силу, новая редакция закона — по ссылке в соседней теме."
        a, b = self.doc(text=long), self.doc("Сайт", "https://site.example/law", long)
        for i, changed in ((a, True), (b, False)):
            self.assertIs(self.law.save_fetched(self.bot.db.one("SELECT * FROM kb_docs WHERE id=?", i), gone), changed)
        self.assertEqual((self.text(a), self.text(b)), (gone, long))
        self.assertIn("сильно сократился", self.bot.db.one("SELECT report FROM kb_changes")["report"])
        self.law.fetch_for = AsyncMock(return_value=gone)
        rows = [self.bot.db.one("SELECT * FROM kb_docs WHERE id=?", b)]
        await self.law.refresh_run(self.g, self.lead, rows, 1)
        self.assertIn("**0** из 1", self.lead.send.await_args.args[0])
        self.assertIn("прежний текст оставлен", self.lead.send.await_args.args[0])

    async def test_second_page_fails(self):
        """С-76: не открылась вторая страница — ошибка, а не обрезанный закон."""
        from core import kb
        html = '<h1 class="p-title-value">УК</h1><article class="message--post" data-author="А"><div class="bbWrapper">' \
               'Статья 1</div></article><ul class="pageNav-main"><a>1</a><a>2</a></ul>'
        with patch.object(kb, "_get", AsyncMock(side_effect=[html, kb.SiteError(500)])), patch.object(kb.asyncio, "sleep", AsyncMock()):
            with self.assertRaises(kb.SiteError):
                await kb._fetch(None, "https://site.example/threads/uk.1/", 10)

    async def test_deleted_practice(self):
        """С-237: удалённую из базы «практику» монитор сам не возвращает; добавили ссылкой — снова можно."""
        from cogs import forumwatch
        with patch.object(forumwatch.tasks.Loop, "start"):
            fw = forumwatch.ForumWatch(self.bot)
        fw.kb_put(self.g, 77, "Практика: дело", "practice", "Раздел: суд")
        n = lambda: self.bot.db.one("SELECT COUNT(*) n FROM kb_docs WHERE url LIKE '%77%'")["n"]  # noqa: E731
        self.assertEqual(n(), 1)
        self.kb.delete(GID, self.bot.db.one("SELECT id FROM kb_docs")["id"])
        fw.kb_put(self.g, 77, "Практика: дело", "practice", "Раздел: суд")
        self.assertEqual(n(), 0)
        self.doc("Дело", "https://forum.russia.online/threads/77/", "Раздел: суд", "practice")
        self.assertFalse(self.kb.skipped(GID, 77))

    async def test_same_title(self):
        """М-24: файл с тем же названием — спрашиваем: заменить или оставить оба."""
        i = press(self.lead, guild=self.g, client=self.bot)
        await self.mod.add_document(i, i.followup.send, "Устав", "family", "первая редакция")
        await self.mod.add_document(i, i.followup.send, "устав ", "family", "вторая редакция")
        self.assertIn("уже есть", i.said[-1])
        rows = lambda: [r["content"] for r in self.bot.db.all("SELECT content FROM kb_docs ORDER BY id")]  # noqa: E731
        self.assertEqual(rows(), ["первая редакция"])
        v = i.followup.send.await_args.kwargs["view"]
        await v.swap.callback(i)
        self.assertEqual(rows(), ["вторая редакция"])
        await v.both.callback(i)
        self.assertEqual(len(rows()), 2)

    async def test_index_keeps_done(self):
        """С-212: лимит посреди индексации не сжигает посчитанное, а вопрос человека базу целиком не индексирует."""
        for n in range(250):
            self.doc(f"Закон {n}", f"https://x.example/{n}", f"Статья {n}. Норма.")
        calls = []

        async def embed(texts, query=False):
            calls.append(len(texts))
            if len(calls) == 3:
                raise RuntimeError("429")
            return [[1.0, 0.5]] * len(texts)
        ai = MagicMock(keys={"gemini": "k"}, embed=embed)
        await self.kb.semantic(GID, "норма", ai)
        self.assertEqual(calls, [1])  # только сам вопрос
        self.assertEqual(await self.kb.warm(GID, ai), 100)
        self.assertEqual(self.bot.db.one("SELECT COUNT(*) n FROM kb_vec")["n"], 100)
        self.assertEqual(await self.kb.warm(GID, ai), 0)  # отдыхаем
        self.assertEqual(len(calls), 3)

    def test_full_code_names(self):
        """С-149: полные названия кодексов; кодекса нет в базе — так и говорим; чужие жалобы ссылку не подтверждают."""
        from core.legal import NO_CODE, verify
        docs = [{"title": "Уголовный кодекс", "content": "Статья 5. Кража.", "category": "laws"},
                {"title": "КоАП: административные правонарушения", "content": "Статья 105. Парковка.", "category": "laws"},
                {"title": "Практика: дело", "content": "по ст. 7 ТК уволен, ст. 77", "category": "practice"}]
        for said, bad in (("ст. 105 Уголовного кодекса", True), ("ст. 5 Уголовного кодекса", False), ("ст. 77", True),
                          ("ст. 105 Кодекса об административных правонарушениях", False), ("ст. 7 Трудового кодекса", True)):
            text, missing = verify(f"Грозит {said} — срок.", docs)
            self.assertEqual(bool(missing), bad, said)
        self.assertIn(NO_CODE, missing[0])
        self.assertIn("ст. 7 Трудового кодекса ⚠️", text)


class LawAsks(LawBase):
    async def test_questions_survive(self):
        """С-238: уточнения — кнопками из базы: переживают перезапуск, разбор один, про ветку — только в ветке."""
        sent = AsyncMock()
        res = {"mode": "case", "questions": ["Когда?", "Есть видео?"]}
        await self.law.ask_back(sent, "Меня уволили", res, 2, GID)
        self.assertNotIn("ветке", sent.await_args.kwargs["embed"].description)
        ids = [c.custom_id for c in sent.await_args.kwargs["view"].children]
        await self.law.ask_back(sent, "Меня уволили", res, 2, GID, thread=True)
        self.assertIn("ветке", sent.await_args.kwargs["embed"].description)
        fresh = self.mod.Lawyer(self.bot)  # перезапуск
        self.bot.get_cog = lambda n: fresh if n == "Lawyer" else None
        fresh.safe_full = AsyncMock(return_value={"text": "ответ", "sources": [], "mode": "case"})
        import re
        btn = self.mod.AskButton(*re.fullmatch(self.mod.AskButton.__discord_ui_compiled_template__, ids[1]).group("a", "id"))
        alien, me = press(self.lead, guild=self.g, client=self.bot), press(self.boy, guild=self.g, client=self.bot)
        me.message.edit = AsyncMock()
        await btn.callback(alien)
        self.assertIn("не твой", alien.said[0])
        await btn.callback(me)
        await btn.callback(me)
        fresh.safe_full.assert_awaited_once()
        self.assertIn("устарел", me.said[-1])


class GameSync(Base):
    def setUp(self):
        super().setUp()
        from cogs import game
        from core import gameapi, secret
        self.mod, self.ga = game, gameapi
        with patch.object(game.tasks.Loop, "start"):
            self.cog = game.Game(self.bot)
        p = patch.dict("os.environ", DISCORD_TOKEN="т")
        p.start()
        self.addCleanup(p.stop)
        self.bot.db.gset(GID, gameapi.KEY, secret.encrypt("good-key-0123456789"))
        self.bot.db.gset(GID, "game:sid", "RO1")
        self.bot.db.gset(GID, "mod:game", "1")
        for part in ("prices", "rating", "zones", "arena"):
            self.bot.db.gset(GID, f"mod:game:{part}", "1")
        self.bot.db.gset(GID, "family:project", "ro")
        self.g.owner = MagicMock()

    async def sync(self, shut=(), empty=()):
        """Один круг загрузки. → что спрашивали."""
        seen = []

        async def call(key, path, **kw):
            part = path.split("/")[0]
            seen.append(path)
            if part in shut or "все" in shut:
                raise self.ga.KeyRefused("нет")
            if part in empty:
                return {"organizations": []}
            return {"captures": {"zones": [{"zoneId": 1, "familyId": 7, "familyName": "А"}]},
                    "multipurpose": {"premises": [{"zoneId": 1}]},
                    "rating-organizations": {"organizations": [{"rank": 1, "familyId": 7, "name": "А"}]}}.get(part) or {
                self.ga.MARKET[path.split("/")[1]][0]: [{**{k: 1 for k in self.ga.MARKET[path.split("/")[1]][1]}, "averagePrice": 5}]
            } if part not in self.ga.OPTIONAL else {}
        with patch.object(self.ga, "call", call), patch.object(self.mod, "safe_dm", AsyncMock()) as self.dm:
            await self.cog.sync(self.g)
        return seen

    def err(self, what):
        return self.bot.db.one("SELECT * FROM game_sync WHERE guild_id=? AND what=?", GID, what)

    async def test_one_shut_section(self):
        """С-138: рейтинг закрыт — цены грузятся, отказ записан и один раз сказан владельцу семьи, ключ не считается плохим."""
        for _ in range(2):
            await self.sync(shut=("rating-organizations",))
            said = self.dm.await_count
            self.bot.db.q("UPDATE game_sync SET try_ts=0")
        self.assertEqual(said, 0)  # второй раз не повторяем
        self.assertEqual(self.bot.db.one("SELECT COUNT(*) n FROM game_prices")["n"], len(self.ga.MARKET))
        self.assertIn("не пускают", self.err("rating:week")["err"])
        self.assertIn("rating:week", self.bot.db.gget(GID, "game:shut"))
        self.assertEqual(self.bot.db.gget(GID, "game:bad"), "0")
        self.assertIn("не пускают", self.ga.rating_text(self.bot.db, GID))

    async def test_first_refusal_is_told(self):
        await self.sync(shut=("rating-organizations",))
        self.assertIn("рейтинг за неделю", self.dm.await_args.args[1])

    async def test_dead_key(self):
        """С-138: ключ отозвали — проверяем на разделе, который недавно отвечал, и после трёх кругов говорим владельцу."""
        await self.sync()
        for n in range(3):
            self.bot.db.q("UPDATE game_sync SET try_ts=0 WHERE what IN ('captures', 'multipurpose')")
            self.assertLessEqual(len(await self.sync(shut=("все",))), 2)
        self.assertIn("больше не принимают", self.dm.await_args.args[1])

    async def test_empty_answer(self):
        """С-140: API ответил пустым списком — это не «ещё грузится» и не ✅."""
        with self.assertLogs("family-bot.game", "WARNING") as logs:
            await self.sync(empty=("rating-organizations",))
        r = self.err("rating:week")
        self.assertEqual((r["ok_ts"], "пуст" in r["err"]), (0, True))
        self.assertIn("organizations[0]", logs.output[0])
        text = self.ga.rating_text(self.bot.db, GID)
        self.assertNotIn("несколько минут", text)
        self.assertIn("список пуст", text)

    def test_price_search(self):
        """С-210: нечёткое сравнение — только если точного нет; строки для поиска готовятся один раз на загрузку."""
        import difflib
        ga = self.ga
        rows = [{"component": i, "drawable": 1, "texture": 1, "gender": 0, "isProp": 0, "itemName": f"Куртка чёрная {i}", "averagePrice": 10 + i}
                for i in range(3000)]
        ga.save_market(self.bot.db, GID, "clothes", {"clothesStatistics": rows})
        with patch.object(ga, "latin", wraps=ga.latin) as latin, \
                patch.object(difflib.SequenceMatcher, "ratio", side_effect=AssertionError("нечёткий поиск не нужен")):
            self.assertEqual(ga.find(self.bot.db, GID, "куртка чёрная 77")[0]["avg"], 87)
            n = latin.call_count
            ga.find(self.bot.db, GID, "куртка")
            self.assertLess(latin.call_count - n, 5)
        t = time.monotonic()
        self.assertTrue(ga.find(self.bot.db, GID, "куртко"))
        self.assertLess(time.monotonic() - t, 2)
        ga.save_market(self.bot.db, GID, "clothes", {"clothesStatistics": [{**rows[0], "averagePrice": 999}]}, "2030-01-01")
        self.assertEqual([r["avg"] for r in ga.find(self.bot.db, GID, "куртка")], [999])


class VoiceBase(JarvisCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot.ai = NS(keys={"groq": "k"})
        self.bot.feature = lambda g, k: True
        self.bot.is_family = lambda g: True

    async def go(self, guild, ch):
        self.vc.left, self.vc.channel = False, ch
        return self.vc


class Meeting(VoiceBase):
    async def test_two_calls_one_connection(self):
        """С-143: второй /швейцар во время подключения не рвёт первое."""
        tries = []

        async def go(guild, ch):
            tries.append(ch.id)
            await asyncio.sleep(0.03)
            return await self.go(guild, ch)
        self.vc.left = True
        self.music.go, self.jv.say = go, AsyncMock()
        res = await asyncio.gather(self.jv.start(self.g, self.boss), self.jv.start(self.g, self.boss))
        self.assertEqual((tries, len(self.jv.listeners)), ([10], 1))
        self.assertIn("уже слушаю", res[1])

    async def test_warned_honestly(self):
        """С-32: ответ — о том, как предупредили на самом деле; пришедшему позже — одно сообщение; никак не вышло — не пишем."""
        self.music.go = self.go
        self.jv.say = AsyncMock(return_value=False)
        res = await self.jv.minutes_start(self.g, self.boss)
        self.assertIn("в чате войса (голосом не вышло)", res)
        late = Man(2, self.a)
        for _ in range(2):  # зашёл, вышел, зашёл
            for a, b in ((None, self.a), (self.a, None)):
                late.guild = self.g
                await self.jv.on_voice_state_update(late, NS(channel=a), NS(channel=b))
        await asyncio.sleep(0.05)
        said = [x[0] for x in self.a.sent if isinstance(x, tuple)]
        self.assertEqual([("<@2>" in x) for x in said], [False, True])
        await self.jv.stop(self.g)
        self.a.send = AsyncMock(side_effect=fail(403))
        self.assertIn("запись не включил", await self.jv.minutes_start(self.g, self.boss))
        self.assertNotIn(5, self.jv.listeners)

    async def test_recording_comes_back(self):
        """С-146: связь оборвалась, люди на месте — та же запись продолжается; разошлись — отчёт."""
        self.music.go, self.jv.say = self.go, AsyncMock(return_value=True)
        Man(2, self.a)
        li = self.listen(meeting=True)
        mid = li.meeting_id
        await self.jv.stop(self.g, "потерял связь", lost=True)
        self.jv.closing.add(mid)  # конец ещё дораспознаётся, а кто-то уже зашёл
        await self.jv._meeting_check(self.g)
        self.assertEqual(self.db.one("SELECT COUNT(*) n FROM meetings")["n"], 1)
        self.assertEqual(self.jv.listeners[5].meeting_id, mid)
        self.assertEqual(self.boss.sent, [])
        self.assertIn(mid, self.jv.broken)
        await self.jv.stop(self.g, "потерял связь", lost=True)
        await asyncio.sleep(0.05)
        self.a.members.clear()
        await self.jv.meet_tick(self.g)
        self.assertEqual(self.status(mid)["status"], "done")
        self.assertTrue(self.boss.sent)

    async def test_ended_is_not_resumed(self):
        """С-146: закончили руками после обрыва и возврата — запись не «оживает»."""
        self.jv.say = AsyncMock(return_value=True)
        li = self.listen(meeting=True)
        self.jv.broken[li.meeting_id] = [None, 1]
        self.jv.close_minutes(self.g, li, "Глава")
        self.assertEqual(self.jv.orphans(self.g), [])

    async def test_starts_when_people_already_sit(self):
        """С-146: все уже сидят (бот перезапустился, модуль поднимался) — запись включается по таймеру, сбой повторяется."""
        Man(2, self.a)
        self.jv.minutes_start = AsyncMock(return_value="❌ Голосовой модуль ещё запускается")
        self.jv.schedule_check = lambda g, delay=0: self.bot.spawn(self.jv._meeting_check(g))
        for n in range(2):
            await self.jv.meet_tick(self.g)
            await asyncio.sleep(0.02)
            self.assertEqual(self.jv.minutes_start.await_count, n + 1)
            self.jv.meet_fail[5] = (time.time() - 61, self.jv.meet_fail[5][1])
        self.assertEqual(len(self.a.sent), 1)  # жалуемся один раз

    async def test_host_key_counter(self):
        """С-216: ключ хоста — один счётчик на всех, свой ключ — свой; сбой чужого ключа сторожа не тревожит."""
        keys = {5: "k", 6: "k", 7: "own"}
        self.bot.ai_for = lambda g: NS(on=False, keys={"groq": keys[g.id]})
        self.bot.is_home = lambda g: g.id == 5
        a, b, c = (self.jv.whisper_counter(NS(id=i)) for i in (5, 6, 7))
        self.assertEqual((a == b, c == a, c.endswith(":7")), (True, False, True))
        self.jv.whisper_result("own", "ошибка 401")
        self.assertIsNone(self.jv.whisper_fail_since)
        self.assertIn("401", self.jv.diagnose(NS(id=7)))
        self.assertNotIn("401", self.jv.diagnose(NS(id=5)))
        self.jv.whisper_result("k", "ошибка 500")
        self.assertEqual(self.jv.whisper_fail_reason, "ошибка 500")
        self.jv.whisper_result("k")
        self.assertIsNone(self.jv.whisper_fail_since)

    async def test_reserve(self):
        """С-235: болтовня не тратит запас для обращений и собраний; кончилось — сказали один раз."""
        self.listen()
        self.jv.say = AsyncMock()
        self.jv._whisper_call = AsyncMock(return_value="привет")

        async def ask(left, low):
            for m in self.J.WHISPER_MODELS:
                self.db.set(f"{self.jv.whisper_counter(self.g)}:{m}", self.J.DAILY_LIMIT - left // 2)
            self.jv._whisper_by_key.clear()
            return await self.jv._whisper(self.g, "k", b"", "a", "b", low)
        chat = self.J.DAILY_LIMIT  # половина от двух моделей
        self.assertEqual([await ask(chat, True), await ask(chat, False)], [None, "привет"])
        for _ in range(3):
            self.assertIsNone(await ask(0, False))
            self.assertIsNone(await ask(chat, True))
        await asyncio.sleep(0.02)
        said = [c.args[1] for c in self.jv.say.await_args_list]
        self.assertEqual(["подходит к концу" in x for x in said], [True, False])

    def test_leave_words(self):
        """М-85: уйти — только если вся фраза об этом."""
        for t in ("выйди", "Ты свободен.", "уходи из войса", "всё, можешь идти", "ладно, хватит слушать", "отключись, пожалуйста"):
            self.assertTrue(self.J.leave_cmd(t), t)
        for t in ("свободен ли гараж?", "Петя вечером свободен?", "кто свободен", "скажи Пете уходи", "выйди и спроси Петю", ""):
            self.assertFalse(self.J.leave_cmd(t), t)

    def test_decode(self):
        """М-64: звук копируем из буфера целиком, а не через список чисел; буфер один."""
        def dec(state, frame, n, out, size, fec):
            for i in range(8):
                self.J._PCM[i] = i - 4
            return 4
        import array
        with patch.object(self.J, "disnake", MagicMock()) as d:
            d.opus.c_int16_ptr = self.J.ctypes.POINTER(self.J.ctypes.c_int16)
            d.opus._lib.opus_decode = dec
            pcm = self.J.safe_decode(MagicMock(), b"abc")
        self.assertEqual(list(array.array("h", pcm)), list(range(-4, 4)))


class MusicFixes(VoiceBase):
    async def test_thrown_out(self):
        """С-158: бота выкинули — старый трек, очередь и повтор забыты; связь вернулась сама — всё на месте."""
        p = self.music.player(self.g)
        self.music.update_panel = AsyncMock()
        with patch.object(self.M, "KICK_WAIT", 0):
            for left, want in ((False, "track"), (True, "off")):
                p.current, p.loop, self.vc.left = NS(title="старое"), "track", left
                p.queue.append(1)
                await self.music.on_voice_state_update(NS(id=999, bot=True, guild=self.g), NS(channel=self.a), NS(channel=None))
                await asyncio.gather(*self.bg, return_exceptions=True)
                self.assertEqual((p.loop, bool(p.current), bool(p.queue)), (want, not left, not left))

    async def test_volume_only_from_voice(self):
        """С-38: громкость и повтор — только тем, кто в войсе с ботом, и руководству."""
        self.music.update_panel = AsyncMock()
        p = self.music.player(self.g)
        for who, vol, loop in ((Man(2, self.b), 0.6, "off"), (self.boss, 1.5, "track")):
            i = MagicMock(guild=self.g, user=who)
            i.response.send_message = AsyncMock()
            self.music.may_steer = lambda g, m: m.voice.channel is self.a
            await self.music.m_volume.callback(self.music, i, 150)
            await self.music.m_loop.callback(self.music, i, NS(value="track", name="трек"))
            self.assertEqual((p.volume, p.loop), (vol, loop))

    async def test_voice_module_restarts(self):
        """С-199: голосовой модуль упал — новое подключение после паузы; неверный токен — не долбим."""
        made, naps = [], []

        class Client:
            def __init__(self, **kw):
                made.append(self)

            async def start(self, token):
                raise [RuntimeError("503"), RuntimeError("закрыт"), Fail("токен")][len(made)]

            async def close(self):
                pass
        Fail = type("Fail", (Exception,), {})
        self.bot.wait_until_ready = AsyncMock()
        self.music.dn = Client.__new__(Client)

        async def nap(s):
            naps.append(s)
        with patch.object(self.M, "disnake", NS(Client=Client, LoginFailure=Fail, Intents=lambda **k: None)), \
                patch.object(self.M.asyncio, "sleep", nap), self.assertLogs("family-bot", "WARNING"):
            await self.music._run_voice()
        self.assertEqual((len(made), naps), (2, [5, 15]))


class Watch(Base):
    """Слежка за онлайном: только в сторону меньшего."""

    def setUp(self):
        super().setUp()
        from cogs import onlinewatch
        from core import presence
        self.mod, self.pr = onlinewatch, presence
        with patch.object(onlinewatch.tasks.Loop, "start"):
            self.cog = onlinewatch.OnlineWatch(self.bot)
        self.g.owner_id = 1  # владелец главного сервера
        self.bot.db.set("dev:user", 77)
        self.dev = self.p.add(77, "member")
        self.g.name = "Дом"
        self.boy.status = "online"
        self.boy.activities = ()
        for w in (1, 77):
            presence.add(self.bot.db, w, 2)
            presence.set_events(self.bot.db, w, 2, list(presence.KINDS))
        p = patch.object(type(self.bot), "guilds", [self.g])
        p.start()
        self.addCleanup(p.stop)
        self.cog.refresh_ids()

    def message(self, ch):
        return MagicMock(author=self.boy, guild=self.g, channel=ch, content="секрет", attachments=[], jump_url="u")

    async def test_private_threads(self):
        """С-46: приватная ветка — ни строчки, хотя канал следящий видит; нет права читать историю — тоже."""
        th = MagicMock(spec=discord.Thread, mention="#т")
        th.permissions_for.return_value = discord.Permissions.all()
        th.is_private.return_value = True
        await self.cog.on_message(self.message(th))
        blind = text_channel()
        blind.permissions_for.return_value = discord.Permissions(view_channel=True)
        await self.cog.on_message(self.message(blind))
        self.assertEqual(self.cog.queue, {})
        th.is_private.return_value = False
        await self.cog.on_message(self.message(th))
        self.assertEqual(sorted(self.cog.queue), [1, 77])

    async def test_former_developer(self):
        """С-47: назначили другого разработчика — прежний сразу ничего не получает, его список удалён."""
        await self.cog.on_message(self.message(text_channel()))
        self.bot.db.set("dev:user", 78)
        user = MagicMock(send=AsyncMock())
        self.bot.get_user = lambda i: user if i == 77 else None
        await self.cog.flush.coro(self.cog)
        user.send.assert_not_awaited()
        self.cog.push(77, "x")
        self.assertNotIn(77, self.cog.queue)
        from cogs.errorwatch import ErrorWatch
        ew = MagicMock(bot=self.bot, allowed=lambda i: True)
        self.bot.get_cog = lambda n: self.cog if n == "OnlineWatch" else None
        await ErrorWatch.c_who.callback(ew, press(self.lead), MagicMock(id=79, mention="@x"))
        self.assertEqual((self.pr.targets(self.bot.db, 77), len(self.pr.targets(self.bot.db, 1))), ([], 1))
        self.bot.get_guild = lambda i: None  # сервер временно не виден — чужого не удаляем
        self.cog.refresh_ids()
        self.assertEqual(len(self.pr.targets(self.bot.db, 1)), 1)

    async def test_gone_and_lost(self):
        """С-93, С-94: ушёл с последнего общего сервера и долгий обрыв связи — «неизвестно», а не «в сети»."""
        now = int(time.time())
        self.pr.log(self.bot.db, 2, "online", now=now - 9000)
        self.cog.ready_once = True
        with patch.object(self.mod.time, "time", lambda: now - 7200):
            await self.cog.on_disconnect()
        self.bot.db.set(self.mod.ALIVE, 1)
        await self.cog.beat.coro(self.cog)
        self.assertEqual(self.bot.db.get(self.mod.ALIVE), "1")  # без связи — не «жив»
        await self.cog.on_ready()
        rep = self.pr.report(self.bot.db, 2, now - 9000, now)
        self.assertEqual((rep["online"], rep["unknown"]), (1800, 7200))
        del self.p.members[2]
        await self.cog.on_member_remove(self.boy)
        self.assertEqual(self.pr.last(self.bot.db, 2)["status"], self.pr.UNKNOWN)

    async def test_foreign_family(self):
        """М-14: статистика семьи, где следящего нет, в отчёт не попадает."""
        other = MagicMock(spec=discord.Guild, id=900)
        other.get_member.side_effect = {2: self.boy}.get
        from core import stats
        self.bot.db.c.executescript(stats.SCHEMA)
        now = int(time.time())
        for gid in (GID, 900):
            self.bot.db.q("INSERT INTO msg_day(guild_id, user_id, channel_id, day, n) VALUES(?,2,1,?,5)", gid, self.pr.day_of(now - 60))
        with patch.object(type(self.bot), "home_guilds", [self.g, other]):
            self.assertEqual(self.cog.activity(2, now - 86400, now, 1)[1], 5)
            self.assertEqual(self.cog.activity(2, now - 86400, now)[1], 5)

    def test_report_reads_little(self):
        """С-213: отчёт за неделю не читает всю историю, периоды считаются из одного чтения и сходятся с отдельными."""
        db, now = self.bot.db, 1_797_458_000
        for i in range(2000):
            self.pr.log(db, 2, "online" if i % 2 else "offline", now=now - 80 * 86400 + i * 3400)
        for d in (1, 7, 30):
            big = self.pr.segments(db, 2, now - 90 * 86400, now)
            self.assertEqual(self.pr.report(db, 2, now - d * 86400, now, segs=big), self.pr.report(db, 2, now - d * 86400, now))
        got = []
        real = db.all
        with patch.object(db, "all", lambda *a: got.append(real(*a)) or got[-1]):
            self.pr.segments(db, 2, now - 86400, now)
        self.assertLess(sum(map(len, got)), 40)


if __name__ == "__main__":
    unittest.main()
