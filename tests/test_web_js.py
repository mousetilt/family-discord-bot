"""Скрипты сайта без синтаксических ошибок (node --check). Нет node — тест пропускается."""
import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from cogs import web as w  # noqa: E402
from core import webstyle, webvoice  # noqa: E402
from tests.test_web import LEAD, make_bot  # noqa: E402

NODE = shutil.which("node")


def check(js):
    f = tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8")
    f.write(js)
    f.close()
    try:
        r = subprocess.run([NODE, "--check", f.name], capture_output=True, text=True, timeout=30)
        return r.returncode, r.stderr
    finally:
        os.unlink(f.name)


@unittest.skipUnless(NODE, "нет node")
class Js(unittest.TestCase):
    def test_constants(self):
        for name, js in (("webstyle", webstyle.JS), ("voice", webvoice.JS), ("gantt", webvoice.GANTT_JS)):
            code, err = check(js)
            self.assertEqual(code, 0, f"{name}: {err[:300]}")

    def test_pages(self):
        async def go():
            bot, g = make_bot()
            g.voice_channels, g.categories, g.text_channels = [], [], []
            cog = w.Web(bot)
            cog.owner_ids = lambda: {LEAD}
            sess = {"k": "s", "u": LEAD, "n": "Глава", "e": int(time.time()) + 600}
            async with TestClient(TestServer(cog.make_app())) as c:
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                pages = ["/", "/me/5", "/commands", "/faq", "/support"] + [f"/g/5?tab={t}" for t, _, _ in w.TABS]
                out = []
                for p in pages:
                    html = await (await c.get(p)).text()
                    for js in re.findall(r"<script(?![^>]*application/json)[^>]*>(.*?)</script>", html, re.S):
                        out.append((p, js))
                return out
        for p, js in asyncio.run(go()):
            code, err = check(js)
            self.assertEqual(code, 0, f"{p}: {err[:300]}")


if __name__ == "__main__":
    unittest.main()
