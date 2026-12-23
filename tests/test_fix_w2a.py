# -*- coding: utf-8 -*-
"""Исправления аудита, вторая волна (участок w2a). Без сети и Discord."""
import inspect
import logging
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("DISCORD_TOKEN", "test-token")

import discord  # noqa: E402

from cogs import hub as H  # noqa: E402
from core import config  # noqa: E402
from core.botcore import FamilyBot  # noqa: E402

GID = 5


def offline_bot():
    """Настоящий FamilyBot на пустой базе в памяти (без входа в Discord)."""
    with patch.object(config, "DB_PATH", ":memory:"), patch.object(config, "GUILD_ID", 0):
        return FamilyBot()


class Inter:
    """Интеракция, как её видит код: ответ подменяется через _cs_response, правила окон — как у Discord."""

    def __init__(self, bot, kind, user=None):
        self.client, self.type = bot, kind
        self.guild = MagicMock(id=GID)
        self.user = user or MagicMock(id=1, guild_permissions=discord.Permissions.all())
        self._cs_response = discord.InteractionResponse(self)
        self.followup = MagicMock(send=AsyncMock())
        self.sent, self.modal = [], None

    @property
    def response(self):
        return self._cs_response


async def fake_send(self, content=None, **kw):
    self._response_type = discord.InteractionResponseType.channel_message
    self._parent.sent.append((content, kw))


async def fake_modal(self, modal, /):
    if self._parent.type is discord.InteractionType.modal_submit:
        raise discord.HTTPException(MagicMock(status=400, reason="Bad Request"),
                                    {"code": 50035, "message": "Value must be one of {4, 5, 6, 7, 10, 12}."})
    self._response_type = discord.InteractionResponseType.modal
    self._parent.modal = modal


class PanelWindows(unittest.IsolatedAsyncioTestCase):
    """В-57: кнопка панели → окно → команда со своим окном. Второе окно открывается кнопкой, а не ошибкой 400."""

    async def asyncSetUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.bot = offline_bot()
        self.addAsyncCleanup(self.bot.close)
        for ext in config.EXTENSIONS:
            await self.bot.load_extension(ext)
        for p in (patch.object(self.bot, "is_family", return_value=True),
                  patch.object(self.bot, "has", return_value=True),
                  patch.object(self.bot, "feature", return_value=True),
                  patch.object(self.bot, "ch", return_value=MagicMock()),
                  patch.object(discord.app_commands.Command, "_check_can_run", AsyncMock(return_value=True)),
                  patch.object(discord.InteractionResponse, "send_message", fake_send),
                  patch.object(discord.InteractionResponse, "send_modal", fake_modal)):
            p.start()
            self.addCleanup(p.stop)

    def inter(self, kind):
        return Inter(self.bot, kind)

    @staticmethod
    def fill(modal):
        for k, (p, ti) in getattr(modal, "inputs", {}).items():
            ti._value = "завтра 18:30" if k == "when" else "1" if p.type is not discord.AppCommandOptionType.string else "Слово"
        for kind, _p, c in getattr(modal, "fields", {}).values():
            if kind == "choice":
                c._values = [c.options[0].value]
            elif kind == "text":
                c._value = "Слово"

    async def press(self, key):
        it = self.inter(discord.InteractionType.component)
        await H.start_action(self.bot, it, key)
        return it

    async def test_every_two_window_action(self):
        double = set()
        for key, (_, _, qname, fixed) in H.ACTIONS.items():
            cmd = H.find_command(self.bot, qname) if qname else None
            if cmd and "send_modal(" in inspect.getsource(cmd.callback):
                plan = H.Plan(cmd, fixed)
                if plan.users or plan.choices or plan.texts:
                    double.add(key)
        self.assertEqual(double, {"mk_sell", "sched", "treaty_add", "kb_text"})
        for key in sorted(double - {"mk_sell"}):
            with self.subTest(key):
                first = (await self.press(key)).modal
                self.assertIsNotNone(first)
                self.fill(first)
                sub = self.inter(discord.InteractionType.modal_submit)
                await first.on_submit(sub)
                text, kw = sub.sent[-1]
                self.assertIn("Остался один шаг", text)
                self.assertTrue(kw["ephemeral"])
                button = kw["view"].children[0]
                self.assertEqual(button.label, "Продолжить")
                for _ in range(2):  # закрыл окно случайно — можно открыть ещё раз
                    click = self.inter(discord.InteractionType.component)
                    await button.callback(click)
                    self.assertNotIsInstance(click.modal, (H.OneModal, H.ArgModal, type(None)))
                click.modal.stop()  # отправлено
                again = self.inter(discord.InteractionType.component)
                await button.callback(again)
                self.assertIsNone(again.modal)
                self.assertIn("уже отправлено", again.sent[-1][0])

    async def test_sell_is_one_window(self):
        market = self.bot.get_cog("Market")
        with patch.object(market, "create", AsyncMock()) as create:
            modal = (await self.press("mk_sell")).modal
            data = modal.to_dict()
            self.assertEqual([c["type"] for c in data["components"]], [18] * 5)
            modal.category._values, modal.kind._values = ["realty"], ["buy"]
            modal.name._value, modal.price._value, modal.desc._value = "Дом", "1кк", ""
            sub = self.inter(discord.InteractionType.modal_submit)
            await modal.on_submit(sub)
            create.assert_awaited_once_with(sub, "buy", "realty", "Дом", "1кк", "", None)
        for i in range(10):
            self.bot.db.q("INSERT INTO market(guild_id, user_id, kind, category, title, price, created_at, bumped_at, status) "
                          "VALUES(?,1,'sell','auto',?,'1','2026-12-01','2026-12-01','active')", GID, str(i))
        it = await self.press("mk_sell")
        self.assertIsNone(it.modal)
        self.assertIn("10 активных", it.sent[-1][0])


if __name__ == "__main__":
    unittest.main()
