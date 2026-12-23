"""Исправления аудита: сайт, роли, сборка сервера, панели, настройки, ники."""
import os
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("DISCORD_TOKEN", "test-token-for-web")

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cogs import web as w  # noqa: E402
from tests.test_web import LEAD, OWNER, make_bot  # noqa: E402


def discord_inter(uid, g):
    """Нажатие/команда в Discord от человека uid."""
    it = MagicMock()
    it.user.id, it.guild = uid, g
    it.response.send_message = AsyncMock()
    it.response.edit_message = AsyncMock()
    it.response.defer = AsyncMock()
    it.followup.send = AsyncMock()
    return it


def said(it):
    return " ".join(str(c.args[0] if c.args else c.kwargs.get("content", "")) for c in
                    it.response.send_message.call_args_list)


class SiteCase(unittest.IsolatedAsyncioTestCase):
    """Сайт на настоящем приложении aiohttp."""

    async def asyncSetUp(self):
        self.bot, self.g = make_bot()
        self.cog = w.Web(self.bot)
        self.db = self.bot.db
        self.c = TestClient(TestServer(self.cog.make_app()))
        await self.c.start_server()
        self.addAsyncCleanup(self.c.close)

    def login(self, uid):
        self.sess = {"k": "s", "u": uid, "n": "Кто-то", "a": None, "e": int(time.time()) + 600}
        self.c.session.cookie_jar.update_cookies({w.COOKIE: w.sign(self.sess)})
        return w.csrf_of(self.sess)


class SiteUrl(SiteCase):
    """К-1: адрес сайта — только владелец бота, ссылка входа привязана к адресу."""

    async def test_only_bot_owner_changes_url(self):
        it = discord_inter(LEAD, self.g)
        await w.Web.site_cmd.callback(self.cog, it, "https://evil.example")
        self.assertIsNone(self.db.get("web:url"))
        self.assertIn(w.DEFAULT_URL, said(it))  # состояние по-прежнему видно
        self.db.set("web:url", "https://mine.example")
        await w.Web.site_cmd.callback(self.cog, discord_inter(LEAD, self.g), "сброс")
        self.assertEqual(self.db.get("web:url"), "https://mine.example")

    async def test_owner_https_and_notice(self):
        self.db.set("dev:user", "77")
        users = {i: MagicMock(send=AsyncMock()) for i in (OWNER, 77)}
        self.bot.get_user.side_effect = users.get
        it = discord_inter(OWNER, self.g)
        await w.Web.site_cmd.callback(self.cog, it, "http://plain.example")
        self.assertIsNone(self.db.get("web:url"))
        await w.Web.site_cmd.callback(self.cog, it, "https://mine.example/")
        self.assertEqual(self.db.get("web:url"), "https://mine.example")
        for u in users.values():
            self.assertIn("mine.example", u.send.await_args.args[0])

    async def test_link_only_for_its_host(self):
        self.db.set("web:url", "https://new.example")
        m = types.SimpleNamespace(id=OWNER, display_name="В", display_avatar=None)

        async def go(base, host):
            path = w.magic_link(base, m).split("example", 1)[-1].replace(w.DEFAULT_URL, "")
            r = await self.c.get(path, headers={"Host": host}, allow_redirects=False)
            return r.status
        real = w.DEFAULT_URL.split("//")[1]
        self.assertEqual(await go("https://evil.example", real), 400)
        self.assertEqual(await go("https://evil.example", "new.example"), 400)
        self.assertEqual(await go(w.DEFAULT_URL, real), 302)
        self.assertEqual(await go("https://new.example", "new.example"), 302)
        self.assertEqual(await go("https://new.example", "10.0.0.5:26076"), 302)  # прокси скрыл адрес — не мешаем


if __name__ == "__main__":
    unittest.main()
