# -*- coding: utf-8 -*-
"""Кнопка «Обновить бота» на главной сайта: только владелец бота, перезапуск — лишь когда есть что ставить."""
import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402

maintenance = None


class Update(unittest.TestCase):
    def setUp(self):  # загрузка когов в других тестах подменяет модуль — берём текущий
        global maintenance
        import importlib
        maintenance = importlib.import_module("cogs.maintenance")

    def run_as(self, uid, fn):
        async def go():
            bot, _ = make_bot()
            cog = w.Web(bot)
            cog.hello_card = lambda *a: ""
            self.m = MagicMock(fetch_update=AsyncMock(return_value=(True, "⬇️ `Новое`")), restart_updated=AsyncMock())
            bot.get_cog.side_effect = lambda n: self.m if n == "Maintenance" else None
            async with TestClient(TestServer(cog.make_app())) as c:
                sess = {"k": "s", "u": uid, "n": "Я", "a": None, "e": int(time.time()) + 600}
                c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(sess)})
                with patch.object(maintenance, "REMOTE_CHANGELOG", "http://127.0.0.1:9/x"):
                    await fn(c, w.csrf_of(sess))
        asyncio.run(go())

    def test_owner_updates(self):
        async def fn(c, csrf):
            t = await (await c.get("/")).text()
            self.assertIn("Обновить бота", t)
            js = next(x for x in re.findall(r"<script>(.*?)</script>", t, re.S) if "admin/update" in x)
            if shutil.which("node"):
                with tempfile.TemporaryDirectory() as d:
                    p = os.path.join(d, "a.js")
                    with open(p, "w", encoding="utf-8") as f:
                        f.write(js)
                    self.assertEqual(subprocess.run(["node", "--check", p]).returncode, 0)
            j = await (await c.get("/admin/update")).json()
            self.assertEqual((j["start"], j["remote"], j["rec"]), (int(maintenance.START_TS), "", False))
            j = await (await c.post("/admin/update", data={"csrf": "нет"})).json()
            self.assertFalse(j["ok"])
            self.m.fetch_update.assert_not_awaited()
            self.m.fetch_update.return_value = (False, "✅ Уже последняя версия.")
            self.assertFalse((await (await c.post("/admin/update", data={"csrf": csrf})).json())["ok"])
            self.m.restart_updated.assert_not_called()
            self.m.fetch_update.return_value = (True, "⬇️ `Новое`")
            j = await (await c.post("/admin/update", data={"csrf": csrf})).json()
            self.assertEqual((j["ok"], j["text"]), (True, "⬇️ Новое"))
            await asyncio.sleep(0)
            self.m.restart_updated.assert_awaited_once()
        self.run_as(OWNER, fn)

    def test_others_cannot(self):
        async def fn(c, csrf):
            self.assertNotIn("Обновить бота", await (await c.get("/")).text())
            for r in (await c.get("/admin/update", allow_redirects=False),
                      await c.post("/admin/update", data={"csrf": csrf}, allow_redirects=False)):
                self.assertEqual((r.status, r.headers["Location"]), (302, "/"))
            self.m.fetch_update.assert_not_awaited()
        self.run_as(LEAD, fn)

    def test_restart_even_if_close_fails(self):
        cog = maintenance.Maintenance.__new__(maintenance.Maintenance)
        cog.bot = MagicMock(close=AsyncMock(side_effect=RuntimeError("x")))
        with patch.object(maintenance, "_restart_in_place") as go, patch.object(maintenance.asyncio, "sleep", AsyncMock()):
            asyncio.run(cog.restart_updated())
        go.assert_called_once_with(via_launcher=True)

    def test_fetch(self):
        cog = maintenance.Maintenance.__new__(maintenance.Maintenance)
        for out, ok in (([(0, ""), (0, "abc Новое")], True), ([(0, ""), (0, "")], False), ([(1, "нет сети")], False)):
            with patch.object(maintenance, "_run", AsyncMock(side_effect=out)), \
                    patch.object(maintenance.os.path, "isdir", return_value=True), \
                    patch.object(maintenance.shutil, "which", return_value="git"):
                self.assertEqual(asyncio.run(cog.fetch_update())[0], ok)


if __name__ == "__main__":
    unittest.main()
