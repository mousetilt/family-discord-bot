# -*- coding: utf-8 -*-
"""Исправления после ревью, участок w4a: обновление, откат и перезапуск бота, запуск на ПК."""
import asyncio
import json
import os
import shutil
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import launcher
from tests import test_fix_w2b as w2b

GREEN, RED = w2b.GREEN, w2b.RED


@unittest.skipUnless(shutil.which("git"), "нет git")
class GitCase(w2b.LauncherCase):
    """Бот стоит на живом коммите v1; дальше тесты «пушат» на подставной GitHub."""

    def setUp(self):
        super().setUp()
        self.src = os.path.join(self.dir, "github")
        os.makedirs(self.src)
        self.g("init", "-q", "-b", "main")
        self.v1 = self.push("1")
        p = patch.object(launcher, "REPO", self.src)
        p.start()
        self.addCleanup(p.stop)
        launcher.sync_git()
        launcher.mark_alive()

    def g(self, *a, cwd=None):
        return w2b.LauncherGit.g(self, cwd or self.src, *a)

    def push(self, text, **files):
        for name, body in {"bot.py": text, **{k.replace("_", "."): v for k, v in files.items()}}.items():
            with open(os.path.join(self.src, name), "w", encoding="utf-8", newline="") as f:
                f.write(body)
        self.g("add", ".")
        self.g("commit", "-q", "-m", text)
        return self.g("rev-parse", "HEAD")

    def read(self, name="bot.py"):
        with open(os.path.join(self.root, name), encoding="utf-8") as f:
            return f.read()


class RedStaysRed(GitCase):
    """П-7: запуски сторожа не вытесняют упавшую «Проверку бота»."""

    def github(self, result, others):
        """Как отвечает GitHub: новые сверху, не больше 100 на странице, check_name отбирает по имени."""
        def api(path, accept=""):
            q = parse_qs(urlsplit(path).query)
            rows = [{"name": "watch", "status": "completed", "conclusion": "success"}] * others
            rows += [{"name": "check", "status": "completed", "conclusion": result}] if result else []
            rows = [r for r in rows if r["name"] in q.get("check_name", [r["name"]])]
            return json.dumps({"total_count": len(rows), "check_runs": rows[:int(q.get("per_page", ["30"])[0])]})
        return patch.object(launcher, "_api", api)

    def test_watch_runs_do_not_hide_check(self):
        self.push("2")
        with self.github("failure", 130):
            launcher.sync_git()
        self.assertEqual(self.read(), "1")
        self.assertIn("не пройдена", launcher.load_state()["skip"]["why"])
        with self.github("success", 130):
            self.clock = 0
            launcher.sync_git()
        self.assertEqual((self.read(), self.clock), ("2", 0))  # зелёный — без лишней минуты ожидания

    def test_known_red_stays_red_without_answer(self):
        v2 = self.push("2")
        self.api = [RED]
        launcher.sync_git()
        for answer in (w2b.runs(), OSError("GitHub молчит")):
            self.api = [answer]
            launcher.sync_git()
            self.assertEqual(self.read(), "1", answer)
        cog = w2b.importlib.import_module("cogs.maintenance").Maintenance
        self.assertIn("не прошёл", asyncio.run(cog.not_ready(AsyncMock(), v2)))
        self.api = [GREEN]  # проверку перезапустили, и она прошла
        launcher.sync_git()
        self.assertEqual(self.read(), "2")


if __name__ == "__main__":
    unittest.main()
