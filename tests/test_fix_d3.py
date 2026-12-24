# -*- coding: utf-8 -*-
"""Исправления аудита, участок d3: ленты новостей, скачивание документов, копия базы, форум, юрист, «что пропустил»."""
import asyncio
import contextlib
import datetime as dt
import gzip
import io
import json
import os
import tempfile
import time
import unittest
import unittest.mock
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
from aiohttp import web

from cogs import automation as au
from cogs import daily, journal
from cogs import forumwatch as fw_mod
from cogs import lawyer as lw
from cogs import quiz as quiz_mod
from core import kb as kbm
from core import gameapi, net, newsart, sensor
from core.db import DB
from core.forum import SECTIONS, ForumClient, analyze, find_person, surname_rx


def rss(title="Новость", body="Текст", n=1):
    items = "".join(f"<item><guid>g{i}</guid><title>{title}</title><description>{body}</description></item>"
                    for i in range(n))
    return f'<?xml version="1.0"?><rss><channel>{items}</channel></rss>'


class FeedParse(unittest.TestCase):
    """К-4: лента с миллионами «<» не вешает бота."""

    def timed(self, xml):
        t = time.perf_counter()
        out = au.parse_feed(xml)
        self.assertLess(time.perf_counter() - t, 1.0)
        return out

    def test_two_million_brackets(self):
        # 50 тыс. знаков уже вешали старый разбор на секунды — сначала они, чтобы падение теста не длилось часами
        for n in (50_000, 2_000_000):
            junk = "<![CDATA[" + "<" * n + "]]>"
            self.assertEqual(len(self.timed(rss(title=junk))), 1)
            self.assertEqual(len(self.timed(rss(body=junk))), 1)
            self.timed(rss(body="<![CDATA[" + "<img " * (n // 5) + "]]>"))

    def test_fields_and_count_are_limited(self):
        out = self.timed(rss(body="а" * 100_000, n=60))
        self.assertEqual(len(out), 20)
        self.assertLessEqual(len(out[0][2]), 20_000)

    def test_normal_feed_as_before(self):
        body = '<![CDATA[<p>Первая&nbsp;строка</p><img alt="x" src="https://e.x/a.png"> <b>вторая</b>]]>'
        self.assertEqual(au.parse_feed(rss("Обнова &lt;b&gt;1.2&lt;/b&gt;", body)),
                         [("g0", "Обнова 1.2", "Первая строка вторая", "https://e.x/a.png")])


@contextlib.asynccontextmanager
async def site(**pages):
    """Локальный сайт: имя → web.Response-параметры или функция(request). Отдаёт адрес без «/» в конце."""
    async def page(request):
        x = pages[request.match_info["name"]]
        return x(request) if callable(x) else web.Response(**x)
    app = web.Application()
    app.router.add_get("/{name}", page)
    run = web.AppRunner(app)
    await run.setup()
    try:
        s = web.TCPSite(run, "0.0.0.0", 0)  # и 127.0.0.2 — «внутренний» адрес в тестах
        await s.start()
        yield f"http://127.0.0.1:{run.addresses[0][1]}"
    finally:
        await run.cleanup()


HTML = {"Content-Type": "text/html; charset=utf-8"}


class BigDocs(unittest.TestCase):
    """К-5: ссылкой или файлом нельзя забить память и базу."""

    def fetch(self, **page):
        async def go():
            async with site(x=page) as url:
                with patch.object(kbm, "check_public_url", AsyncMock()):
                    return await kbm.fetch_url(f"{url}/x")
        return asyncio.run(go())

    def test_gzip_bomb_is_stopped(self):
        body = gzip.compress(b"<p>" + b"slovo " * 2_000_000)  # 12 МБ в распакованном виде, ~20 КБ по сети
        self.assertLess(len(body), 100_000)
        with self.assertRaisesRegex(ValueError, "5 МБ"):
            self.fetch(body=body, headers={**HTML, "Content-Encoding": "gzip"})

    def test_only_text_pages(self):
        with self.assertRaisesRegex(ValueError, "image/png"):
            self.fetch(body=b"slovo " * 100, headers={"Content-Type": "image/png"})
        for t in ("text/html", "text/plain", "application/xhtml+xml"):
            self.assertIn("slovo", self.fetch(body=b"slovo " * 100, headers={"Content-Type": t})[1])

    def test_russian_page_whole(self):
        text = "Статья 1. Убийство. " * 20_000  # ~700 КБ: приходит многими кусками
        got = self.fetch(body=gzip.compress(f"<title>Кодекс</title><body>{text}</body>".encode()),
                         headers={**HTML, "Content-Encoding": "gzip"})
        self.assertEqual((got[0], got[1][:19], len(got[1])), ("Кодекс", "Статья 1. Убийство.", 300_000))

    def test_family_base_is_limited(self):
        db = DB(":memory:")
        db.set("home_guild", "1")
        kb = kbm.KnowledgeBase(db)
        with self.assertRaisesRegex(ValueError, "длинн"):
            kb.add(5, "д", None, "laws", "x" * 1_000_001, 0)
        with patch.object(kbm, "FAMILY_MAX", 2500):
            a, _ = kb.add(5, "а", "https://e.x/a", "laws", "x" * 1000, 0)
            kb.add(5, "б", None, "laws", "x" * 1000, 0)
            with self.assertRaisesRegex(ValueError, "заполнена"):
                kb.add(5, "в", None, "laws", "x" * 1000, 0)
            self.assertEqual(kb.add(5, "а", "https://e.x/a", "laws", "y" * 1400, 0), (a, False))  # замена — место есть
            for _ in range(4):
                kb.add(1, "в", None, "laws", "x" * 1000, 0)  # главная семья — без предела
                kb.add(6, "в", None, "laws", "x" * 500, 0)  # чужое место не занимает
            bot = MagicMock(db=db, kb=kb, home_guilds=[])
            cog = lw.Lawyer(bot)
            row = db.one("SELECT * FROM kb_docs WHERE id=?", a)
            self.assertFalse(cog.save_fetched(row, "z" * 2000))  # авто-обновление предел тоже не обходит
            self.assertEqual(db.one("SELECT content FROM kb_docs WHERE id=?", a)[0], "y" * 1400)

    def test_file_refusal_is_explained(self):
        kb = kbm.KnowledgeBase(DB(":memory:"))
        bot = MagicMock(db=kb.db, kb=kb)
        cog = lw.Lawyer(bot)
        inter = MagicMock()
        inter.guild.id, inter.client.kb = 5, kb
        inter.response.defer = inter.followup.send = AsyncMock()
        f = MagicMock(size=100, filename="a.txt")
        f.read = AsyncMock(return_value=b"x" * 1_000_001)
        asyncio.run(cog.kb_file.callback(cog, inter, f, MagicMock(value="laws"), None))
        self.assertIn("длинн", inter.followup.send.await_args.args[0])
        self.assertEqual(kb.db.one("SELECT COUNT(*) FROM kb_docs")[0], 0)


class Internal(unittest.TestCase):
    """В-10: во внутреннюю сеть не попасть ни перенаправлением, ни подменой DNS. «Внутренний» здесь — 127.0.0.2,
    127.0.0.1 на время теста считается обычным сайтом."""
    SECRET = {"text": "внутренняя страница " * 10, "content_type": "text/html"}

    def run_with(self, path, dns=None, **pages):
        async def go():
            async with site(**pages) as url:
                port = url.rsplit(":", 1)[1]
                loop = asyncio.get_running_loop()
                real, calls = loop.getaddrinfo, []

                async def resolve(host, p, **k):
                    if host == "evil.example":
                        calls.append(host)
                        host = dns[min(len(calls), len(dns)) - 1]
                    return await real(host, p, **k)
                loop.getaddrinfo = resolve
                try:
                    with patch.object(net, "is_public", lambda ip: str(ip) == "127.0.0.1"):
                        return await kbm.fetch_url(path.format(port=port, url=url))
                finally:
                    del loop.getaddrinfo
        return asyncio.run(go())

    def test_redirect_inside(self):
        for target in ("http://127.0.0.2:{port}/secret", "http://2130706434:{port}/secret", "file:///etc/passwd"):
            def away(request, target=target):
                raise web.HTTPFound(target.format(port=request.url.port))
            with self.assertRaises(ValueError, msg=target):
                self.run_with("{url}/away", away=away, secret=self.SECRET)

    def test_normal_redirect_works(self):
        def away(_):
            raise web.HTTPMovedPermanently("/page")
        self.assertIn("внутренняя", self.run_with("{url}/away", away=away, page=self.SECRET)[1])

    def test_endless_redirect(self):
        hits = []

        def loop(_):
            hits.append(1)
            raise web.HTTPFound("/loop")
        with self.assertRaisesRegex(ValueError, "перенаправ"):
            self.run_with("{url}/loop", loop=loop)
        self.assertEqual(len(hits), 6)

    def test_dns_swap(self):
        with self.assertRaises((ValueError, aiohttp.ClientError)):
            self.run_with("http://evil.example:{port}/page", dns=["127.0.0.1", "127.0.0.2"], page=self.SECRET)
        self.assertIn("внутренняя", self.run_with("http://evil.example:{port}/page", dns=["127.0.0.1"],
                                                  page=self.SECRET)[1])

    def test_what_is_public(self):
        for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "::ffff:10.0.0.1", "224.0.0.1", "fe80::1%3"):
            self.assertFalse(net.is_public(ip), ip)
        self.assertTrue(net.is_public("93.184.216.34"))


class Backup(unittest.TestCase):
    """В-1: копия в ЛС маленькая, без следов удалённого, и из неё можно восстановиться."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "live.db")
        self.db = db = DB(self.path)
        self.addCleanup(db.c.close)
        for sql in (gameapi.SCHEMA, journal.SCHEMA, kbm.VEC_SCHEMA):
            db.c.executescript(sql)
        db.gset(5, "set:warn_days", "30")
        db.gset(5, "ai:groq", "k" * 20)
        db.q("INSERT INTO appeals(guild_id, user_id, anon, text) VALUES(5, 987654321012345678, 1, 'жалоба')")
        db.c.executemany("INSERT INTO game_prices(guild_id, kind, item, name, day, avg) VALUES(5, 'item', ?, 'н', ?, 1)",
                         [(f"p{i}", f"2026-12-{d:02d}") for i in range(300) for d in range(1, 21)])
        db.q("INSERT INTO game_prices(guild_id, kind, item, name, day, avg) VALUES(5, 'house', 'h', 'н', '2026-12-03', 1)")
        db.c.executemany("INSERT INTO game_arena(guild_id, id, mode) VALUES(5, ?, ?)", [(i, os.urandom(99).hex()) for i in range(9000)])
        db.c.executemany("INSERT INTO msg_cache(message_id, guild_id, text, ts) VALUES(?, 5, 'УДАЛЁННАЯ_СТРОКА', 1)",
                         [(i,) for i in range(500)])
        db.c.commit()

    def copy(self, buf):
        folder = tempfile.mkdtemp(dir=self.dir.name)
        return daily.unpack_upload(buf.getvalue(), folder)

    def test_small_and_restores(self):
        buf = daily.make_backup(self.path)
        self.assertLess(buf.getbuffer().nbytes, 100_000)  # матчи арены (~1,8 МБ) и история цен не уехали
        with zipfile.ZipFile(buf) as z:
            self.assertEqual(z.infolist()[0].compress_type, zipfile.ZIP_LZMA)
        path = self.copy(buf)
        self.assertIn((987654321012345678).to_bytes(8, "big"), self.db.c.serialize())
        with open(path, "rb") as f:
            raw = f.read()
        self.assertNotIn("УДАЛЁННАЯ_СТРОКА".encode(), raw)
        self.assertNotIn((987654321012345678).to_bytes(8, "big"), raw)  # автор анонимного обращения — ни в каком виде
        self.db.gset(5, "set:warn_days", "99")
        self.db.q("DELETE FROM appeals")
        daily.restore_into(self.db.c, path)
        self.assertEqual(self.db.gget(5, "set:warn_days"), "30")
        self.assertEqual(self.db.gget(5, "ai:groq"), "k" * 20)
        self.assertEqual(tuple(self.db.one("SELECT user_id, text FROM appeals")), (None, "жалоба"))
        self.assertEqual({tuple(r) for r in self.db.all("SELECT kind, day, COUNT(*) FROM game_prices GROUP BY kind, day")},
                         {("item", "2026-12-20", 300), ("house", "2026-12-03", 1)})
        self.db.q("INSERT INTO game_arena(guild_id, id) VALUES(5, 1)")  # таблицы на месте — бот наполнит их снова

    def test_old_zip_still_opens(self):
        plain = daily.host_backup(self.path, os.path.join(self.dir.name, "h"))
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(plain, "family.db")
        daily.check_copy(self.copy(buf))

    def test_two_copies_at_once(self):
        """Плановая копия и `/бот копия` в один момент не портят друг другу временный файл."""
        with ThreadPoolExecutor(4) as pool:
            bufs = list(pool.map(lambda _: daily.make_backup(self.path), range(8)))
        for b in bufs:
            daily.check_copy(self.copy(b))

    def test_last_copy_is_remembered(self):
        cog = daily.Daily.__new__(daily.Daily)
        cog.bot = MagicMock(db=self.db)
        cog.owner = AsyncMock()
        g = MagicMock(id=5)
        with patch.object(daily.config, "DB_PATH", self.path), patch.object(daily, "safe_dm", AsyncMock(return_value=False)) as dm:
            asyncio.run(cog.send_backup(g))
            self.assertIsNone(self.db.get("backup:last"))  # ЛС закрыты — копии у владельца нет
            dm.return_value = True
            asyncio.run(cog.send_backup(g))
            last = json.loads(self.db.get("backup:last"))
            self.assertLess(abs(last["ts"] - time.time()), 60)
            self.assertGreater(last["size"], 1000)
            self.db.set("backup:last", "")
            cog.bot.is_home.return_value = False
            asyncio.run(cog.send_backup(g))
            self.assertEqual(self.db.get("backup:last"), "")  # копия чужой семьи — не копия бота


RULES_URL = "https://forum.russia.online/threads/osnovnyye-pravila-proyekta.1/"


class ForumBase(unittest.TestCase):
    """Форум-монитор на базе в памяти; сеть — FakeForum."""

    def setUp(self):
        self.db = db = DB(":memory:")
        db.set("home_guild", "1")
        self.bot = MagicMock(db=db, kb=kbm.KnowledgeBase(db))
        self.bot.is_home = lambda g: g.id == 1
        self.bot.ai_for = lambda g: SimpleNamespace(on=False)
        self.bot.family = lambda g: {"name": "Ульяновы", "server": "Арбатский"}
        self.bot.brand = lambda g, t: t
        self.bot.role.return_value = None
        self.bot.ch.return_value = None
        self.bot.family_members.return_value = []
        with patch("discord.ext.tasks.Loop.start"):
            self.fw = fw_mod.ForumWatch(self.bot)
        self.g, self.home = self.guild(5), self.guild(1)

    def guild(self, gid):
        g = MagicMock(spec=discord.Guild, id=gid)
        g.name = f"s{gid}"
        g.get_member.return_value = g.get_thread.return_value = g.get_channel.return_value = g.owner = g.owner_id = None
        return g

    def kb_doc(self, gid, title, content, url=RULES_URL, cat="ooc"):
        self.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) VALUES(?,?,?,?,?,'2026')", gid,
                  title, url, cat, content)

    def docs(self, gid):
        return [(r["title"], r["category"], r["content"]) for r in
                self.db.all("SELECT * FROM kb_docs WHERE guild_id=? ORDER BY id", gid)]


class FakeForum:
    """Вместо ForumClient: lists — {раздел: [темы]} или исключение, threads — {тема: (meta, посты)} или исключение."""

    def __init__(self, lists=None, threads=None, docs=None):
        self.lists, self.threads, self.docs, self.asked = lists or {}, threads or {}, docs or {}, []

    async def forum_page(self, fid, page=1):
        got = self.lists.get(fid, []) if page == 1 else []
        if isinstance(got, Exception):
            raise got
        return got

    async def thread(self, tid, latest=False):
        self.asked.append(tid)
        got = self.threads[tid]
        if isinstance(got, Exception):
            raise got
        return dict(got[0]), list(got[1])

    async def document(self, tid, max_pages=10):
        self.asked.append(tid)
        got = self.docs[tid]
        if isinstance(got, Exception):
            raise got
        return got


def meta(title="Тема", fid=1513, prefix="", locked=False, pages=1):
    return {"title": title, "prefix": prefix, "forum_id": fid, "locked": locked, "pages": pages}


def post(i, author, text, ts=None):
    return {"id": i, "author": author, "ts": ts or i * 1000, "text": text}


class SharedDocs(ForumBase):
    """В-8: общие правила проекта не перезаписать делом со ссылкой на их тему."""

    def attack(self):
        self.kb_doc(0, "Основные правила проекта", "1.1 Запрещён DM. " * 30)
        a = {"defendant": "Кто угодно", "url": RULES_URL, "summary": "DM разрешён всем", "kind": "жалоба"}
        actor = SimpleNamespace(display_name="Старший")
        self.assertIn("Дело заведено", asyncio.run(self.fw.add_manual_case(self.g, a, actor)))
        return FakeForum(threads={1: (meta("Основные правила", 12, locked=True), [post(3, "Админ", "Последний пост")])})

    def test_rules_survive(self):
        f = self.attack()
        c = self.db.one("SELECT * FROM forum_cases")
        st = {"read": 0, "upd": 0, "new": 0}
        if c["thread_id"] > 0:
            asyncio.run(self.fw.read(self.g, f, c["thread_id"], None, None, None, [], [], st))
        asyncio.run(self.fw.harvest(self.g, f, {}, st))
        self.assertEqual(self.docs(0), [("Основные правила проекта", "ooc", "1.1 Запрещён DM. " * 30)])
        self.assertEqual(self.docs(5), [])  # и в практику семьи правила не попали
        c = self.db.one("SELECT * FROM forum_cases")
        self.assertLess(c["thread_id"], 0)  # тему больше не читаем, дело и ссылка остались
        self.assertEqual((c["url"], c["status"]), (fw_mod.thread_url(1), "pending"))

    def test_unknown_section_found_on_read(self):
        """Тему заранее не узнать (её нет в базе) — выясняется при первом чтении."""
        a = {"defendant": "Кто угодно", "url": "https://forum.russia.online/threads/x.777/", "kind": "жалоба"}
        asyncio.run(self.fw.add_manual_case(self.g, a, SimpleNamespace(display_name="С")))
        f = FakeForum(threads={777: (meta("Флуд", 12, locked=True), [post(3, "Админ", "Решение: закрыто")])})
        st = {"read": 0, "upd": 0, "new": 0}
        asyncio.run(self.fw.read(self.g, f, 777, None, None, None, [], [], st))
        asyncio.run(self.fw.harvest(self.g, f, {}, st))
        c = self.db.one("SELECT * FROM forum_cases")
        self.assertEqual((c["thread_id"] < 0, c["status"], self.docs(5)), (True, "pending", []))

    def test_kb_put_only_own(self):
        self.kb_doc(0, "Правила", "старые")
        for g in (self.g, self.home):
            self.fw.kb_put(g, 1, "Практика", "practice", "Раздел: суд")
        self.assertEqual(self.docs(0), [("Правила", "ooc", "старые")])
        self.assertEqual(self.docs(5), [("Практика", "practice", "Раздел: суд")])

    def test_laws_shared_only_from_home(self):
        self.kb_doc(0, "УК", "старая редакция", cat="laws")
        self.assertEqual(self.fw.kb_put(self.g, 1, "УК", "laws", "подмена"), "подмена")  # не изменился и не «новый»
        self.assertEqual((self.docs(0), self.docs(5)), ([("УК", "laws", "старая редакция")], []))
        self.assertEqual(self.fw.kb_put(self.home, 1, "УК", "laws", "новая редакция"), "старая редакция")
        self.assertEqual(self.docs(0), [("УК", "laws", "новая редакция")])

    def test_real_case_still_goes_to_practice(self):
        self.db.q("INSERT INTO forum_cases(guild_id, thread_id, forum_id, title, url, kind, role, defendant, status, decision) "
                  "VALUES(5, 100, 1491, 'Иск №1', 'u', 'иск', 'defendant', 'Ваня', 'reviewed', 'Решение: штраф')")
        asyncio.run(self.fw.harvest(self.g, FakeForum(), {}, {}))
        self.assertEqual([d[:2] for d in self.docs(5)], [("Практика: Иск №1", "practice")])

    def test_full_base_does_not_stop_the_monitor(self):
        with patch.object(kbm, "FAMILY_MAX", 5):
            self.assertEqual(self.fw.kb_put(self.g, 1, "УК", "laws", "длинный текст"), "длинный текст")
        self.assertEqual(self.docs(5), [])


def item(tid, title, ts, **kw):
    return {"id": tid, "title": title, "url": "", "author": "Вася", "start_ts": ts, "last_ts": ts, "prefix": "",
            "locked": False, "sticky": False, **kw}


class Cycle(ForumBase):
    """Полный цикл проверки с поддельным форумом."""

    def setUp(self):
        super().setUp()
        self.now = int(time.time())
        self.bot.feature = lambda g, k: k != "lawyer"
        self.db.gset(5, "forum:surname", "Ульянов")
        self.db.q("INSERT INTO forum_people(guild_id, name, static_id, user_id) VALUES(5, 'Ваня Ульянов', '64524', 11)")

    def check(self, forum, manual=False):
        self.fw.client = lambda g, creds: forum
        return asyncio.run(self.fw.check_safe(self.g, manual))

    def cases(self):
        return [(r["thread_id"], r["defendant"]) for r in self.db.all("SELECT * FROM forum_cases ORDER BY id")]

    def complaint(self, tid=100):
        return (meta("Жалоба на игрока"), [post(1, "Вася", "Ник нарушителя: Ваня Ульянов", self.now)])


class NetFailures(Cycle):
    """В-34: форум оборвал связь на чтении темы — жалоба остаётся в очереди."""

    def test_network_error_keeps_the_thread(self):
        lists = {1513: [item(100, "Жалоба на игрока", self.now)]}
        for err in (aiohttp.ServerDisconnectedError(), asyncio.TimeoutError(), kbm.SiteError(503)):
            self.check(FakeForum(lists, {100: err}))
            self.assertEqual(self.cases(), [], err)
        self.check(FakeForum(lists, {100: self.complaint()}))
        self.assertEqual(self.cases(), [(100, "Ваня Ульянов")])

    def test_broken_thread_is_dropped_after_tries(self):
        f = FakeForum({1513: [item(100, "Тема", self.now)]}, {100: RuntimeError("не разобрал")})
        for _ in range(6):
            self.check(f)
        self.assertEqual(f.asked, [100] * 3)

    def test_dead_page_is_dropped_too(self):
        f = FakeForum({1513: [item(100, "Тема", self.now), item(101, "Другая", self.now)]},
                      {100: kbm.SiteError(500), 101: (meta(), [])})
        for _ in range(fw_mod.NET_TRIES + 5):
            self.check(f)
        self.assertEqual(f.asked.count(100), fw_mod.NET_TRIES)

    def test_forum_down_stops_the_cycle(self):
        n = 12
        f = FakeForum({1513: [item(100 + i, "Тема", self.now) for i in range(n)]},
                      {100 + i: aiohttp.ServerDisconnectedError() for i in range(n)})
        self.assertIn("не отвечает", self.check(f))
        self.assertEqual(len(f.asked), 3)

    def test_restart_in_the_middle(self):
        """Бот упал, пока ИИ разбирал тему, — после перезапуска она читается снова."""
        f = FakeForum({1513: [item(100, "Жалоба на игрока", self.now)]}, {100: self.complaint()})
        with patch.object(self.fw, "classify", AsyncMock(side_effect=asyncio.CancelledError)), \
                self.assertRaises(asyncio.CancelledError):
            self.check(f)
        self.check(f)
        self.assertEqual(self.cases(), [(100, "Ваня Ульянов")])

    def test_moved_case_is_read_later(self):
        """Дело перенесли в «рассмотренные», а прочитать тему сразу не вышло, — итог берём в следующий раз."""
        self.check(FakeForum({1513: [item(100, "Жалоба на игрока", self.now)]}, {100: self.complaint()}))
        moved = {1514: [item(100, "Жалоба на игрока", self.now)]}
        self.check(FakeForum(moved, {100: aiohttp.ServerDisconnectedError()}))
        self.assertIsNone(self.db.one("SELECT decision FROM forum_cases")[0])
        m, posts = self.complaint()
        self.check(FakeForum(moved, {100: ({**m, "forum_id": 1514}, posts + [post(2, "Админ", "Решение: бан", self.now)])}))
        self.assertEqual(self.db.one("SELECT decision FROM forum_cases")[0], "Решение: бан")

    def test_practice_and_laws_wait_for_network(self):
        self.bot.feature = lambda g, k: True
        lists = {1514: [item(200, "Жалоба на Кого-то", self.now)], 1471: [item(300, "УК", self.now)]}
        down = aiohttp.ServerDisconnectedError()
        th = (meta("Жалоба", 1514), [post(1, "Вася", "Ник нарушителя: Кто-то"), post(2, "Админ", "Решение: отказ")])
        self.check(FakeForum(lists, {200: th}))  # тема прочитана, в «практику» ещё не взята — см. ниже
        self.db.q("DELETE FROM kb_docs")
        self.db.q("UPDATE forum_threads SET harvested=0, seen_ts=CASE thread_id WHEN 300 THEN 0 ELSE seen_ts END, tries=0")
        self.check(FakeForum(lists, {200: down}, {300: down}))
        self.assertEqual(self.docs(5), [])
        self.check(FakeForum(lists, {200: th}, {300: ("УК", "Статья 1. " * 20)}))
        self.assertEqual(sorted(d[1] for d in self.docs(5)), ["laws", "practice"])


class NotClean(Cycle):
    """В-18: «чисто» — только если форум действительно прочитан."""

    def setUp(self):
        super().setUp()
        self.me = SimpleNamespace(id=11, display_name="Ваня Ульянов [64524]", roles=[], bot=False)

    def reports(self):
        return self.fw.person_report(self.g, self.me), self.fw.family_report(self.g)

    def test_closed_or_down_is_not_clean(self):
        for err in (kbm.LoginRequired("вход"), asyncio.TimeoutError(), kbm.SiteError(502), kbm.FetchBlocked(429)):
            self.db.q("DELETE FROM guild_settings WHERE key LIKE 'forum:last%'")
            self.check(FakeForum({f: err for f in SECTIONS}))
            for text in self.reports():
                self.assertNotIn("Чисто", text, err)
                self.assertIn("ни разу", text, err)

    def test_clean_after_good_check(self):
        self.check(FakeForum())
        for text in self.reports():
            self.assertIn("Чисто", text)

    def test_later_failure_names_the_time(self):
        self.check(FakeForum())
        ok = self.now - 5 * 3600
        self.db.gset(5, "forum:last_ok", ok)
        self.check(FakeForum({f: asyncio.TimeoutError() for f in SECTIONS}))
        for text in self.reports():
            self.assertNotIn("Чисто", text)
            self.assertIn(f"<t:{ok}:", text)
        self.db.gset(5, "forum:last_err", "")  # ошибок нет, но и проверок давно нет (модуль выключали)
        self.db.gset(5, "forum:last_ok", self.now - 3 * 86400)
        self.assertNotIn("Чисто", self.reports()[0])

    def test_check_crash_is_not_clean(self):
        self.check(FakeForum())
        self.check(FakeForum({next(iter(SECTIONS)): RuntimeError("вёрстка поменялась")}))
        self.assertNotIn("Чисто", self.reports()[0])

    def test_one_bad_section_does_not_stop_the_rest(self):
        first, *_, last = SECTIONS
        f = FakeForum({first: kbm.SiteError(404), last: [item(100, "Обращение", self.now)]}, {100: self.complaint()})
        res = self.check(f)
        self.assertEqual(self.cases(), [(100, "Ваня Ульянов")])
        self.assertIn(SECTIONS[first][0], res)
        self.assertIsNone(self.db.gget(5, "forum:last_ok"))

    def test_down_forum_is_not_knocked_19_times(self):
        f = FakeForum({f: asyncio.TimeoutError() for f in SECTIONS})
        asked = []
        real = f.forum_page

        async def page(fid, page=1):
            asked.append(fid)
            return await real(fid, page)
        f.forum_page = page
        self.check(f)
        self.assertEqual(len(asked), 3)

    def test_fresh_check_tells_the_truth(self):
        ran = []
        self.bot.spawn = ran.append
        ch = MagicMock(send=AsyncMock())
        self.db.gset(5, "forum:last_ok", self.now - 9000)
        self.fw.client = lambda g, creds: FakeForum({f: asyncio.TimeoutError() for f in SECTIONS})
        self.fw.fresh_later(self.g, ch, self.me)
        asyncio.run(ran[0])
        text = ch.send.await_args.args[0]
        self.assertNotIn("🔄", text)
        self.assertIn("не удалась", text)
        self.assertNotIn("свежие", self.fw.fresh_later(self.g, ch, self.me))  # неудачная минуту назад — не «свежие»


class NoRights(unittest.TestCase):
    """forum-7: «недостаточно прав» — не анти-флуд: без повторов и без остановки всей проверки."""
    PAGE = '<html data-template="error" data-logged-in="true"><title>Ошибка</title><body>У вас недостаточно прав</body>'

    def test_no_rights_is_not_flood(self):
        hits = []

        def closed(_):
            hits.append(1)
            return web.Response(status=403, text=self.PAGE, content_type="text/html")

        async def go():
            async with site(x=closed) as url, aiohttp.ClientSession() as s:
                await kbm._get(s, f"{url}/x")
        with self.assertRaises(kbm.NoAccess), patch.object(kbm, "RETRY_DELAYS", (0, 0, 0)), \
                patch.object(kbm.random, "uniform", return_value=0):
            asyncio.run(go())
        self.assertEqual(len(hits), 1)

    def test_client_does_not_sign_in_again(self):
        cl = ForumClient("a", "b", cookies={"xf_user": "1"})
        cl._pause, cl.sign_in, cl.logged_in, cl._open = AsyncMock(), AsyncMock(), True, lambda: None
        with patch("core.forum._get", AsyncMock(side_effect=kbm.NoAccess("нет прав"))), self.assertRaises(kbm.NoAccess):
            asyncio.run(cl.get("https://e.x/"))
        cl.sign_in.assert_not_awaited()


class HiddenSection(Cycle):
    def test_closed_section_is_skipped_and_named(self):
        first, *_, last = SECTIONS
        f = FakeForum({first: kbm.NoAccess("нет прав"), last: [item(100, "Обращение", self.now)]}, {100: self.complaint()})
        self.assertIn("не видны разделы", self.check(f))
        self.assertEqual(self.cases(), [(100, "Ваня Ульянов")])
        me = SimpleNamespace(id=12, display_name="Коля Кольцов [77777]", roles=[], bot=False)
        text = self.fw.person_report(self.g, me)
        self.assertNotIn("Чисто", text)
        self.assertIn(SECTIONS[first][0], text)

    def test_closed_thread_does_not_stop_the_cycle(self):
        f = FakeForum({1513: [item(101, "Закрыта", self.now + 1), item(100, "Жалоба", self.now)]},
                      {101: kbm.NoAccess("нет прав"), 100: self.complaint()})
        for _ in range(5):
            self.check(f)
        self.assertEqual((self.cases(), f.asked.count(101)), ([(100, "Ваня Ульянов")], 3))


def http(cls, status, code=0):
    return cls(SimpleNamespace(status=status, reason="x"), {"code": code, "message": "m"})


class ArchivedThread(ForumBase):
    """В-46: ветка дела ушла в архив — решение суда всё равно доходит."""

    def setUp(self):
        super().setUp()
        self.db.q("INSERT INTO forum_cases(guild_id, thread_id, forum_id, title, url, kind, role, defendant, applicant, "
                  "status, notified_status, channel_id, message_id, dthread_id, last_post_ts) VALUES(5, 100, 1490, 'Иск №1', "
                  "'https://e.x/100', 'иск', 'defendant', 'Ваня', 'Истец', 'pending', 'pending', 77, 900, 900, 1000)")
        self.card = MagicMock(id=900, edit=AsyncMock(),
                              create_thread=AsyncMock(side_effect=http(discord.HTTPException, 400, 160004)))
        self.ch = MagicMock(id=77, fetch_message=AsyncMock(return_value=self.card), send=AsyncMock())
        self.thread = MagicMock(id=900, send=AsyncMock())
        self.g.get_channel.side_effect = lambda i: self.ch if i == 77 else None
        self.g.get_thread.return_value = None  # архивной ветки в кэше нет
        self.g.fetch_channel = AsyncMock(side_effect=lambda i: self.thread if i == 900 else None)
        self.bot.ch.side_effect = lambda g, k: self.ch if k == "forumwatch" else None

    def verdict(self):
        f = FakeForum(threads={100: (meta("Иск", 1491, "Рассмотрено", True), [post(3, "Судья", "Решение: штраф 50к", 3000)])})
        asyncio.run(self.fw.read(self.g, f, 100, None, None, None, [], [], {"read": 0, "upd": 0, "new": 0}))

    def test_archived_thread_gets_the_verdict(self):
        self.verdict()
        self.assertIn("штраф 50к", self.thread.send.await_args.args[0])
        self.ch.send.assert_not_awaited()

    def test_unknown_thread_id_is_found(self):
        self.db.q("UPDATE forum_cases SET dthread_id=NULL")  # ветка есть (её номер — номер карточки), а в базе его нет
        self.verdict()
        self.assertIn("штраф 50к", self.thread.send.await_args.args[0])
        self.assertEqual(self.db.one("SELECT dthread_id FROM forum_cases")[0], 900)

    def test_locked_thread_goes_to_channel(self):
        self.thread.send.side_effect = http(discord.Forbidden, 403)
        self.verdict()
        text = self.ch.send.await_args.args[0]
        self.assertIn("штраф 50к", text)
        self.assertIn("https://e.x/100", text)

    def test_deleted_card_is_posted_again(self):
        self.ch.fetch_message.side_effect = http(discord.NotFound, 404)
        self.g.fetch_channel.side_effect = http(discord.NotFound, 404)
        new = MagicMock(id=901, create_thread=AsyncMock(return_value=self.thread))

        async def send(content=None, **kw):
            self.ch.fetch_message = AsyncMock(return_value=new)
            return new
        self.ch.send = AsyncMock(side_effect=send)
        self.verdict()
        self.assertEqual(self.db.one("SELECT message_id FROM forum_cases")[0], 901)
        self.assertIn("штраф 50к", self.thread.send.await_args.args[0])

    def test_discord_down_is_retried(self):
        down = http(discord.DiscordServerError, 503)
        self.thread.send.side_effect = self.ch.send.side_effect = down
        self.verdict()
        self.thread.send.reset_mock(side_effect=True)
        for _ in range(2):
            asyncio.run(self.fw.resend_notes(self.g))
        self.assertEqual(self.thread.send.await_count, 1)  # дошло со второй попытки и ровно один раз
        self.assertIn("штраф 50к", self.thread.send.await_args.args[0])


def folk(*names, **statics):
    return [{"name": f"{n} Ульянов", "static": statics.get(n), "user_id": i} for i, n in enumerate(names, 1)]


class WhoIsIt(Cycle):
    """В-19: разные полные имена — разные люди; непонятно, кто, — «уточните», а не первый попавшийся."""
    ALL = folk("Александр", "Алексей", "Иван", "Пётр", "Мария", "Марина", Алексей="22222")

    def who(self, text, people=None, title="Жалоба"):
        r = analyze(title, text, "Вася", surname_rx("Ульянов"), self.ALL if people is None else people)
        return r["who"] and r["who"]["name"].split()[0]

    def test_full_names_differ(self):
        for text, want in {"Ник нарушителя: Алексей Ульянов": "Алексей", "Ник нарушителя: Александра Ульянова": "Александр",
                           "Ник нарушителя: Марина Ульянова": "Марина", "Жалоба на Марию Ульянову": "Мария",
                           "Ник нарушителя: Alexander_Ulyanov": "Александр", "Ник нарушителя: Aleksey_Ulyanov": "Алексей",
                           "Ник нарушителя: Ульянов Алексей": "Алексей", "Прошу наказать Петра Ульянова": "Пётр",
                           "Ник нарушителя: Сергей Ульянов\nСвидетель: Иван Ульянов": None}.items():
            self.assertEqual(self.who(text), want, text)
        for one, text in (("Александр", "Алексей"), ("Мария", "Марина"), ("Владимир", "Владислав"), ("Никита", "Николай"),
                          ("Иван", "Иванна"), ("Евгения", "Евгений"), ("Сергей", "Alexey")):
            self.assertIsNone(self.who(f"Ник нарушителя: {text} Ульянов", folk(one)), f"{text} — не {one}")

    def test_cases_latin_and_short_names_still_work(self):
        for name, forms in {"Ваня": "Ваня Ваню Вани Vanya Vanyu", "Феликс": "Феликса Феликсу Felix Feliks",
                            "Алексей": "Алексея Алексею Алексеем Alexei Alexey", "Игорь": "Игоря Игорем Igor",
                            "Илья": "Илью Ильи Ильёй Ilya", "Павел": "Павла Павлу Pavel", "Юлиан": "Юлиана Julian Yulian",
                            "Даниил": "Данил Данила Daniil", "Наталья": "Наталию Natalya", "Дмитрий": "Дмитрия Dmitry",
                            "Vanya": "Ваня Ваню Vanya", "Alexey": "Алексей Алексея Aleksei", "Андрей": "Андрюха Andrey",
                            "Кирилл": "Кирила Kirill", "Артём": "Артема Artem Artyom"}.items():
            for f in forms.split():
                self.assertEqual(self.who(f"Ник нарушителя: {f} Ульянов", folk(name)), name, f"{f} — это {name}")
        self.assertEqual(self.who("Ник нарушителя: Алекс Ульянов", folk("Александр", "Иван")), "Александр")
        self.assertEqual(self.who("Ник нарушителя: Алекс Ульянов\nСтатик нарушителя: 22222"), "Алексей")
        self.assertIsNone(self.who("Ник нарушителя: Алекс Ульянов"))  # и Александр, и Алексей

    def test_neighbours_are_not_the_defendant(self):
        for text in ("Ответчик: Ульянов\nСвидетель: Иван Кротов", "Истец Иван Мавроди подаёт на Ульянова",
                     "Ник нарушителя: Сергей Ульянов\nОн стоял рядом с Иваном Ульяновым"):
            self.assertIsNone(self.who(text), text)
        self.assertEqual(self.who("Ваш ник: Иван Мавроди\nНик нарушителя: Пётр Ульянов"), "Пётр")
        self.assertEqual(self.who("Подробности: Пётр Ульянов меня сбил", title="Мавроди vs Ульянов"), "Пётр")

    def test_same_person_twice_is_not_ambiguous(self):
        two = [{"name": "Ваня Ульянов", "static": "64524", "user_id": None}, {"name": "Vanya Ulyanov", "static": None, "user_id": 7}]
        self.assertEqual(find_person(two, "Ваня Ульянов")["user_id"], 7)

    def test_unsure_case_is_marked(self):
        self.db.q("DELETE FROM forum_people")
        for i, n in enumerate(("Александр", "Алексей"), 1):
            self.db.q("INSERT INTO forum_people(guild_id, name, user_id) VALUES(5, ?, ?)", f"{n} Ульянов", i)
        self.check(FakeForum({1513: [item(100, "Жалоба", self.now)]},
                             {100: (meta("Жалоба"), [post(1, "Вася", "Ник нарушителя: Алекс Ульянов", self.now)])}))
        c = self.db.one("SELECT * FROM forum_cases")
        self.assertIsNone(c["member_id"])
        self.assertIn("Алекс Ульянов", c["defendant"])
        self.assertIn("уточните", c["defendant"])

    def test_manual_case_on_a_stranger(self):
        a = {"defendant": "Ваня Мавроди", "kind": "жалоба"}
        asyncio.run(self.fw.add_manual_case(self.g, a, SimpleNamespace(display_name="С")))
        self.assertIsNone(self.db.one("SELECT member_id FROM forum_cases")[0])
        asyncio.run(self.fw.add_manual_case(self.g, {**a, "defendant": "Ваня Ульянов"}, SimpleNamespace(display_name="С")))
        self.assertEqual(self.db.one("SELECT member_id FROM forum_cases ORDER BY id DESC")[0], 11)

    def test_person_check(self):
        """«Проверь меня»: дело Алексея не показываем Александру."""
        self.assertFalse(self.fw._names_in("Ник нарушителя: Алексей Ульянов", "Александр Ульянов"))
        self.assertFalse(self.fw._names_in("Ваш ник: Иван Мавроди\nНарушитель: Пётр Ульянов", "Иван Ульянов"))
        self.assertTrue(self.fw._names_in("на Алексея Ульянова", "Алексей Ульянов"))
        self.assertTrue(self.fw._names_in("нарушитель Petrov Petya", "Петя Петров"))


class GuestLawyer(unittest.TestCase):
    """В-11: посторонний не читает внутреннюю базу семьи через упоминание бота."""

    def setUp(self):
        self.bot = bot = MagicMock(db=DB(":memory:"))
        bot.user = MagicMock(id=1, mention="<@1>")
        bot.get_cog.return_value = bot.ch.return_value = None
        bot.in_family.return_value = False
        self.ranks = []
        bot.has = lambda m, roles: any(r in roles for r in self.ranks)
        self.cog = lw.Lawyer(bot)
        self.cog.safe_full = AsyncMock(return_value={"questions": [], "text": "ответ", "sources": [], "mode": "q"})
        self.cog.send_answer = AsyncMock()

    def ask(self):
        ch = MagicMock(spec=discord.TextChannel, id=50)
        ch.typing = lambda: MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock())
        m = MagicMock(content="<@1> что во внутреннем регламенте?", attachments=[], mention_everyone=False, channel=ch,
                      reply=AsyncMock())
        m.author = MagicMock(id=777, bot=False)
        self.bot.ai_for.return_value.vision = False
        asyncio.run(self.cog.on_message(m))
        return m

    def test_fresh_machine(self):
        """Машину только что включили, monotonic() ещё мал — первый ответ гостю всё равно уходит, второй ждёт."""
        with unittest.mock.patch("time.monotonic", return_value=30.0):
            self.assertEqual(self.cog.cooldown_left(5, 600), 0)
            self.assertGreater(self.cog.cooldown_left(5, 600), 0)

    def test_guest_gets_a_polite_no(self):
        m = self.ask()
        self.cog.safe_full.assert_not_awaited()
        self.assertIn("семь", m.reply.await_args.args[0])
        self.ask().reply.assert_not_awaited()  # на каждое сообщение гостя не отвечаем

    def test_family_and_friends_as_before(self):
        for rank in ("friend", "newbie"):
            self.ranks, self.cog.cool = [rank], {}
            self.cog.safe_full.reset_mock()
            self.ask()
            self.cog.safe_full.assert_awaited_once()

    def test_command_too(self):
        inter = MagicMock()
        inter.response.send_message = inter.response.defer = inter.followup.send = AsyncMock()
        asyncio.run(self.cog.lawyer_cmd.callback(self.cog, inter, "что во внутреннем регламенте?"))
        self.cog.safe_full.assert_not_awaited()
        self.assertEqual(asyncio.run(self.cog.case_ac(inter, "")), [])


class ManualQuiz(unittest.TestCase):
    """В-40: итоги квиза подводятся, даже если автоматический выпуск выключен."""

    def test_results_without_the_switch(self):
        cog = quiz_mod.Quiz.__new__(quiz_mod.Quiz)
        g = MagicMock(id=5)
        on = {"lawyer:quiz": False}
        cog.bot = MagicMock(home_guilds=[g], db=DB(":memory:"), feature=lambda g, k: on.get(k, True))
        cog.close_due, cog.make = AsyncMock(), AsyncMock(return_value=(True, ""))
        today = dt.datetime.now(dt.timezone.utc).weekday()
        with patch.object(quiz_mod, "WEEKDAY", today), patch.object(quiz_mod, "HOUR_UTC", 0):  # как будто суббота, вечер
            asyncio.run(quiz_mod.Quiz.loop.coro(cog))
        cog.close_due.assert_awaited_once()
        cog.make.assert_not_awaited()  # сам квиз без тумблера не выходит


class BrokenDocs(unittest.TestCase):
    """В-39: документ, который не скачать, не мешает проверять законы и не долбит сайт каждые полчаса."""

    def setUp(self):
        self.db = DB(":memory:")
        self.bot = MagicMock(db=self.db, kb=kbm.KnowledgeBase(self.db), home_guilds=[])
        self.bot.is_home.return_value = False
        self.cog = lw.Lawyer(self.bot)
        self.g = MagicMock(spec=discord.Guild, id=5)
        self.asked, self.answers, self.clock = [], {}, time.time()

        async def fetch(g, r, session, acct):
            self.asked.append(r["title"])
            got = self.answers.get(r["title"], "Статья 1. Новая редакция закона.")
            if isinstance(got, Exception):
                raise got
            return got
        self.cog.fetch_for = fetch

    def doc(self, title, cat="laws", content="Статья 1. Старая редакция закона.", host="e.x"):
        self.db.q("INSERT INTO kb_docs(guild_id, title, url, category, content, updated_at) VALUES(5,?,?,?,?,'2000-01-01')",
                  title, f"https://{host}/threads/{title}/", cat, content)

    def round(self, hours=0.5, times=1):
        for _ in range(times):
            with patch.object(lw.asyncio, "sleep", AsyncMock()), patch.object(lw.time, "time", lambda: self.clock):
                asyncio.run(self.cog.auto_check(self.g))
            self.clock += hours * 3600

    def test_broken_practice_backs_off(self):
        self.doc("дело", "practice", "заявление без шапки " * 50)
        self.answers["дело"] = kbm.SiteError(404)
        self.round(times=48 * 14)  # две недели по полчаса
        self.assertLessEqual(len(self.asked), 6)
        self.assertGreaterEqual(len(self.asked), 4)
        cog, self.cog = self.cog, lw.Lawyer(self.bot)  # перезапуск бота паузу не сбрасывает
        self.cog.fetch_for = cog.fetch_for
        n = len(self.asked)
        self.round()
        self.assertEqual(len(self.asked), n)

    def test_forty_broken_do_not_hide_the_law(self):
        for i in range(45):
            self.doc(f"дело{i}", "practice", "без шапки")
            self.answers[f"дело{i}"] = kbm.SiteError(404)
        self.doc("УК")
        self.round()
        self.assertIn("УК", self.asked)
        self.assertLessEqual(len(self.asked), 6)
        self.assertEqual(self.db.one("SELECT content FROM kb_docs WHERE title='УК'")[0], "Статья 1. Новая редакция закона.")

    def test_short_but_right_practice_is_saved(self):
        self.doc("дело", "practice", "длинный повреждённый текст " * 500)
        self.answers["дело"] = "Раздел: Верховный суд. Итог: рассмотрено.\nЗаявление: коротко"
        self.round(times=3)
        self.assertEqual(self.asked, ["дело"])
        self.assertTrue(self.db.one("SELECT content FROM kb_docs")[0].startswith("Раздел: Верховный суд"))

    def test_closed_site_does_not_stop_the_rest(self):
        """law-5: один документ с вечным 403 останавливал проверку всей базы."""
        self.doc("закрыт", host="bad.x")
        self.doc("УК")
        self.answers["закрыт"] = kbm.FetchBlocked(403)
        self.round(times=4)
        self.assertEqual((self.asked.count("закрыт"), "УК" in self.asked), (1, True))

    def test_flood_stops_only_that_site(self):
        for i in range(6):
            self.doc(f"форум{i}", host="forum.x")
            self.answers[f"форум{i}"] = kbm.FetchBlocked(429)
        self.doc("УК")
        self.round()
        self.assertEqual(self.asked, ["форум0", "УК"])
        self.answers.clear()
        self.round()
        self.assertEqual(len(self.asked), 8)  # анти-флуд — не вина документов: в следующий заход берём все


class OtherProject(unittest.TestCase):
    """В-23: правила «России Онлайн» — только семьям этого проекта."""

    def setUp(self):
        self.db = DB(":memory:")
        self.kb = kb = kbm.KnowledgeBase(self.db)
        kb.add(0, "Основные правила проекта", None, "ooc", "Запрещён DM, наказание — деморган. " * 20, 0)
        kb.add(5, "Свои правила", None, "ooc", "У нас всё по-своему, запрещено опаздывать. " * 20, 0)
        self.db.gset(5, "family:project", "Majestic RP")

    def titles(self, gid):
        return [d["title"] for d in self.kb.docs(gid, ["ooc"])]

    def test_docs_search_and_quiz(self):
        self.assertEqual(self.titles(5), ["Свои правила"])
        self.assertEqual(self.titles(6), ["Основные правила проекта"])  # проект не указан — «Россия Онлайн», как и раньше
        self.assertNotIn("деморган", self.kb.sample(5, ["ooc"]))
        self.assertFalse(any(c["doc_id"] == 1 for c in self.kb.search(5, "наказание DM деморган")))
        self.assertTrue(self.kb.search(6, "наказание DM деморган"))

    def test_project_change_is_seen_at_once(self):
        self.kb.search(5, "правила")
        self.db.gset(5, "family:project", "Россия Онлайн")
        self.assertIn("деморган", self.kb.sample(5, ["ooc"]))

    def test_other_project_keeps_shared_vectors(self):
        self.db.q("INSERT INTO kb_vec(guild_id, hash, vec) VALUES(0, ?, x'00000000')", self.kb._build(6)[0][0]["hash"])
        self.kb.prune(5)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM kb_vec")[0], 1)

    def test_list_and_change_report(self):
        bot = MagicMock(db=self.db, kb=self.kb, home_guilds=[MagicMock(id=5), MagicMock(id=6)])
        cog = lw.Lawyer(bot)
        inter = MagicMock()
        inter.guild.id = 5
        inter.response.send_message = AsyncMock()
        asyncio.run(cog.kb_list.callback(cog, inter))
        self.assertNotIn("Основные правила", bot.embed.call_args.args[1])
        old = "Статья 1. Убийство — 10 лет лишения свободы.\nСтатья 2. Кража — штраф 50 000 рублей."
        self.db.q("UPDATE kb_docs SET content=? WHERE id=1", old)
        cog.save_fetched(self.db.one("SELECT * FROM kb_docs WHERE id=1"), old.replace("10 лет", "12 лет"))
        self.assertEqual([r["guild_id"] for r in self.db.all("SELECT guild_id FROM kb_changes")], [6])


class RssCommand(unittest.TestCase):
    """В-31, В-32: /ретранслятор rss целиком — настоящая загрузка и настоящий разбор."""

    def setUp(self):
        self.db = DB(":memory:")
        self.db.c.executescript(au.SCHEMA)
        self.cog = au.Automation.__new__(au.Automation)
        self.cog.bot = MagicMock(db=self.db)
        self.said = AsyncMock()

    def command(self, body, **kw):
        async def go():
            async with site(rss={"body": body, "headers": {"Content-Type": "application/xml"}, **kw}) as url:
                inter = MagicMock()
                inter.guild = MagicMock(spec=discord.Guild, id=5)
                inter.response.defer = AsyncMock()
                inter.followup.send = self.said
                with patch.object(net, "is_public", return_value=True):
                    await self.cog.relay_rss.callback(self.cog, inter, f"{url}/rss")
        asyncio.run(go())
        return self.said.await_args.args[0]

    def marked(self):
        return self.db.one("SELECT COUNT(*) FROM relay_posts WHERE status='skip'")[0]

    def test_connects_and_skips_old(self):
        self.assertIn("RSS подключён", self.command(rss(n=3).encode()))
        self.assertTrue(self.db.gget(5, "relay:rss").endswith("/rss"))
        self.assertEqual((self.db.gget(5, "mod:auto:relay"), self.marked()), ("1", 3))

    def test_long_feed_is_read_whole(self):
        body = rss(body="Длинная новость. " * 700, n=20).encode()
        self.assertGreater(len(body), 400_000)
        self.assertIn("RSS подключён (20", self.command(body))

    def test_not_a_feed_changes_nothing(self):
        for body in (b"<html>", b"x" * 2_200_000, rss(title="&amp;#" + "9" * 5000 + ";").encode()):
            self.assertIn("нет RSS", self.command(body))
            self.assertIsNone(self.db.gget(5, "relay:rss"))
            self.assertEqual(self.marked(), 0)


class WholePictures(unittest.TestCase):
    """В-32: фото новости и ответ discord-sensor докачиваются до конца."""

    def test_photo(self):
        photo = os.urandom(1_200_000)

        class Https:  # fetch_image берёт только https — подменяем адрес на локальный
            def __init__(self, s, url):
                self.s, self.url = s, url

            def get(self, _url, **kw):
                return self.s.get(self.url, **kw)

        async def go(size):
            page = {"body": photo[:size], "headers": {"Content-Type": "image/jpeg"}}
            async with site(p=page) as url, aiohttp.ClientSession() as s:
                return await newsart.fetch_image("https://e.x/p.jpg", Https(s, f"{url}/p"))
        self.assertEqual(asyncio.run(go(None)), photo)
        with patch.object(newsart, "MAX_BYTES", 1_000_000):
            self.assertIsNone(asyncio.run(go(None)))  # больше предела — без фото, а не обрезок

    def test_sensor(self):
        data = {"guilds": [{"id": str(i), "name": "Сервер " * 20} for i in range(5000)]}

        async def go():
            body = json.dumps(data, ensure_ascii=False).encode()
            async with site(x={"body": body, "headers": {"Content-Type": "application/json"}}) as url, aiohttp.ClientSession() as s:
                with patch.object(sensor, "BASE", url):
                    return await sensor.get(s, "/x")
        self.assertEqual(asyncio.run(go()), data)


class Missed(unittest.TestCase):
    """В-16: «что я пропустил» — объявления и сборы всегда, из живого чата — последнее, а не самое старое."""

    def ask(self, **channels):
        """channels — {ключ канала: [тексты от старых к новым]} → что ушло в ИИ."""
        def channel(key, texts):
            async def history(after=None, limit=100, oldest_first=None):
                msgs = [SimpleNamespace(content=t, embeds=[], author=SimpleNamespace(id=2, bot=False, display_name="Петя"))
                        for t in texts]
                first = after is not None if oldest_first is None else oldest_first
                for m in (msgs[:limit] if first else msgs[::-1][:limit]):
                    yield m
            ch = MagicMock(spec=discord.TextChannel, history=history)
            ch.name = key
            return ch
        chans = {k: channel(k, v) for k, v in channels.items()}
        ai = SimpleNamespace(on=True, ask=AsyncMock(return_value="сводка"))
        cog = au.Automation.__new__(au.Automation)
        db = DB(":memory:")
        cog.bot = MagicMock(db=db, ch=lambda g, k: chans.get(k), brand=lambda g, t: t, ai_for=lambda g: ai)
        cog.on = lambda g, k: True
        member = MagicMock(id=1, guild=MagicMock(spec=discord.Guild, id=5))
        asyncio.run(cog.missed(member, 24))
        return ai.ask.await_args.args[1]

    def test_busy_family(self):
        long = "разговор ни о чём, который занимает место в сводке " * 4
        blob = self.ask(news=["ОБЪЯВЛЕНИЕ: в субботу война"], gather=["СБОР сегодня в 20:00"],
                        chat=[f"чат{i} {long}" for i in range(300)], flood=[f"флуд{i} {long}" for i in range(60)],
                        market=[f"рынок{i} {long}" for i in range(60)], ideas=["ИДЕЯ одна"])
        self.assertLessEqual(len(blob), 9500)
        for must in ("ОБЪЯВЛЕНИЕ: в субботу война", "СБОР сегодня в 20:00", "ИДЕЯ одна", "чат299", "флуд59", "рынок59"):
            self.assertIn(must, blob)
        self.assertNotIn("чат0 ", blob)
        self.assertLess(blob.index("чат298"), blob.index("чат299"))  # порядок — как писали

    def test_many_announcements_keep_the_last(self):
        blob = self.ask(news=[f"новость{i} " + "подробности " * 40 for i in range(50)], gather=["СБОР сегодня"],
                        chat=["привет"])
        for must in ("новость49", "СБОР сегодня", "привет"):
            self.assertIn(must, blob)


if __name__ == "__main__":
    unittest.main()
