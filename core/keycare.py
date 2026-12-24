# -*- coding: utf-8 -*-
"""Присмотр за секретами в базе после старта бота: когда шифровать ключи прежних версий (сам шифр — core/secret.py)."""
import asyncio
import logging

import launcher

from . import secret

log = logging.getLogger("family-bot.secret")
SEAL_AFTER = 31 * 60  # от готовности: минута до отметки «жив» (maintenance.ALIVE_SEC) и ещё полчаса


def alive():
    """Этот код отмечен живым: launcher прежний уже не вернёт. Коммит неизвестен (нет git) — возвращать некуда."""
    cur = launcher.current()
    return not cur or launcher.load_state()["good"] == cur


async def seal_later(bot):
    """Зашифровать ключи, записанные прежней версией открыто. Не раньше: не поднимется новая версия — launcher вернёт
    прежнюю, а она шифр этих ключей не понимает, и ИИ замолчал бы у всех семей."""
    await bot.wait_until_ready()
    await asyncio.sleep(SEAL_AFTER)
    if bot.is_closed():
        return
    if not await asyncio.to_thread(alive):
        log.warning("Ключи в базе пока не шифрую: эта версия ещё не отмечена живой")
        return
    secret.seal_all(bot.db)
