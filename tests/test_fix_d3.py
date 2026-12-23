# -*- coding: utf-8 -*-
"""Исправления аудита, участок d3: ленты новостей, скачивание документов, копия базы, форум, юрист, «что пропустил»."""
import time
import unittest

from cogs import automation as au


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


if __name__ == "__main__":
    unittest.main()
