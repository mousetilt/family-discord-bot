# -*- coding: utf-8 -*-
"""Исправления аудита, участок d3: ленты новостей, скачивание документов, копия базы, форум, юрист, «что пропустил»."""
import asyncio
import contextlib
import gzip
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web

from cogs import automation as au
from cogs import lawyer as lw
from core import kb as kbm
from core import net
from core.db import DB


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
        inter.guild.id = 5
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


if __name__ == "__main__":
    unittest.main()
