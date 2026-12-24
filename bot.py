# -*- coding: utf-8 -*-
"""Бот семьи Ульяновы — Россия Онлайн (сервер Арбатский). Запуск: python bot.py (или start.bat на Windows)."""
import errno
import logging
import socket
import sqlite3
import sys

import launcher

# нет места на диске или нет сети — новый код ни при чём
OS_TROUBLE = (errno.ENOSPC, errno.EDQUOT, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN)
DB_TROUBLE = ("disk is full", "disk i/o error", "database is locked")


def not_code(e):
    """Не поднялись из-за связи, самого Discord, места на диске или нас остановили руками, а не из-за нового кода —
    launcher не должен его за это откатывать. Библиотеки берём из загруженных: упасть мог и сам их импорт."""
    if isinstance(e, (KeyboardInterrupt, ConnectionError, TimeoutError, socket.gaierror)):
        return True
    if isinstance(e, OSError) and e.errno in OS_TROUBLE:
        return True
    if isinstance(e, sqlite3.OperationalError) and any(x in str(e).lower() for x in DB_TROUBLE):
        return True
    http, ds = sys.modules.get("aiohttp"), sys.modules.get("discord")
    if http and isinstance(e, http.ClientError):
        return True
    return bool(ds) and (isinstance(e, (ds.GatewayNotFound, ds.DiscordServerError, ds.ConnectionClosed))
                         or (isinstance(e, ds.HTTPException) and e.status == 429))


def fell(e):
    """Бот упал: записать для launcher, чья это вина, и, если кода, — сразу передать ему управление. Вернулась — выходим."""
    if isinstance(e, SystemExit):
        return
    logging.critical("Бот упал", exc_info=e)
    if not_code(e):
        return launcher.forgive_start()
    launcher.mark_crash(f"{type(e).__name__}: {e}")
    launcher.relaunch()


try:  # всё, что может не загрузиться в новой версии, — под тем же присмотром, что и сам запуск
    from logging.handlers import RotatingFileHandler

    import discord

    from core import config
    from core.botcore import FamilyBot
except BaseException as err:
    if __name__ == "__main__":
        fell(err)
    raise


def main():
    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    logging.basicConfig(level=logging.INFO, format=fmt)
    for noisy in ("discord.gateway", "disnake.gateway"):  # служебные переподключения к Discord — не ошибки
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # Предупреждения и ошибки с трассировкой — ещё и в файл: консоль хостинга хранит только последние строки.
    try:
        fh = RotatingFileHandler(config.ERR_LOG, maxBytes=300_000, backupCount=1, encoding="utf-8")
        fh.setLevel(logging.WARNING)
        fh.setFormatter(logging.Formatter(fmt))
        logging.getLogger().addHandler(fh)
        logging.warning("=== бот запускается ===")
    except OSError as e:
        print(f"⚠️ Не могу писать журнал ошибок: {e}")
    if not config.TOKEN:
        print("❌ Нет DISCORD_TOKEN. Открой файл .env и вставь токен бота после DISCORD_TOKEN=")
        launcher.forgive_start()
        sys.exit(2)
    for presences in (True, False):
        bot = FamilyBot(presences=presences)
        try:
            bot.run(config.TOKEN, log_handler=None)
            logging.warning("=== бот остановлен штатно ===")
            launcher.forgive_start()
            return
        except discord.LoginFailure:
            print("❌ Неверный токен. Developer Portal → Bot → Reset Token, вставь новый в .env")
            launcher.forgive_start()
            sys.exit(2)
        except discord.PrivilegedIntentsRequired:
            if presences:
                print("⚠️ Presence Intent выключен — запускаюсь без автоанонсов стримов. Включить: Developer Portal → "
                      "Bot → Privileged Gateway Intents → Presence Intent → Save Changes, потом перезапусти бота.")
                continue
            print("❌ Включи интенты: Developer Portal → твоё приложение → Bot → Privileged Gateway Intents → "
                  "включи Presence, Server Members и Message Content → Save Changes")
            launcher.forgive_start()
            sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except BaseException as err:
        fell(err)
        raise
