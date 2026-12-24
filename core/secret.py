# -*- coding: utf-8 -*-
"""Шифрование секретов в базе (аккаунт форума, ключи ИИ семей, токен GitHub, оплата) — только стандартная библиотека.
Ключ НЕ в базе и НЕ в репозитории: переменная окружения хоста FORUM_SECRET, а если её нет — выводится из
DISCORD_TOKEN (он и так лежит только во вкладке «Окружение»). Утекла база без окружения — пароля в ней не прочесть.
Схема: HMAC-SHA256 в режиме счётчика (поток) + случайный nonce + HMAC-подпись (подмена/порча — обнаруживается).
Сменили токен/FORUM_SECRET — старые секреты не расшифруются: бот попросит ввести вход заново."""
import base64
import hashlib
import hmac
import logging
import os

log = logging.getLogger("family-bot.secret")
PREFIX = "enc1:"
# раньше лежали в базе открытым текстом — при старте шифруем на месте (seal_all)
GUILD_KEYS = ("ai:groq", "ai:gemini", "ai:claude")
GLOBAL_KEYS = ("dev:gh_token",)


def _key():
    raw = os.getenv("FORUM_SECRET") or os.getenv("DISCORD_TOKEN") or ""
    if not raw.strip():
        raise RuntimeError("нет ключа шифрования (FORUM_SECRET / DISCORD_TOKEN в окружении)")
    return hashlib.sha256(b"family-bot/secret/v1/" + raw.strip().encode("utf-8")).digest()


def _stream(key, nonce, n):
    out, i = bytearray(), 0
    while len(out) < n:
        out += hmac.new(key, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return bytes(out[:n])


def encrypt(text):
    key = _key()
    data = str(text).encode("utf-8")
    nonce = os.urandom(16)
    body = bytes(a ^ b for a, b in zip(data, _stream(key, nonce, len(data))))
    tag = hmac.new(key, b"tag" + nonce + body, hashlib.sha256).digest()[:16]
    return PREFIX + base64.urlsafe_b64encode(nonce + tag + body).decode("ascii")


def decrypt(value):
    """Расшифровать; старое значение без шифра (до этой версии) возвращается как есть. Порча/чужой ключ → None."""
    if value is None:
        return None
    if not str(value).startswith(PREFIX):
        return value
    try:
        raw = base64.urlsafe_b64decode(str(value)[len(PREFIX):].encode("ascii"))
        nonce, tag, body = raw[:16], raw[16:32], raw[32:]
        key = _key()
        if not hmac.compare_digest(tag, hmac.new(key, b"tag" + nonce + body, hashlib.sha256).digest()[:16]):
            return None
        return bytes(a ^ b for a, b in zip(body, _stream(key, nonce, len(body)))).decode("utf-8")
    except Exception:  # noqa: BLE001 — битое значение
        return None


# ---------- секреты в настройках ----------
def read(db, key, gid=None):
    """Секрет из настроек (gid — семьи, без него — общих), расшифрованный. Нет или не читается → None."""
    return decrypt(db.gget(gid, key) if gid is not None else db.get(key)) or None


def lost(db, key, gid=None):
    """Секрет записан, но не читается: сменился DISCORD_TOKEN / FORUM_SECRET — нужно ввести заново."""
    raw = db.gget(gid, key) if gid is not None else db.get(key)
    return bool(raw) and decrypt(raw) is None


def write(db, key, value, gid=None):
    """Записать секрет в настройки зашифрованным. Шифровать нечем — как есть: терять введённый ключ хуже."""
    try:
        value = encrypt(value)
    except RuntimeError as e:
        log.warning("Секрет %s записан без шифрования: %s", key, e)
    if gid is not None:
        db.gset(gid, key, value)
    else:
        db.set(key, value)


def seal_all(db):
    """Старт бота: ключи, записанные прежними версиями открыто, зашифровать на месте. → сколько."""
    rows = [("guild_settings", r["guild_id"], k, r["value"]) for k in GUILD_KEYS
            for r in db.all("SELECT guild_id, value FROM guild_settings WHERE key=?", k)]
    rows += [("settings", None, k, r["value"]) for k in GLOBAL_KEYS
             for r in db.all("SELECT value FROM settings WHERE key=?", k)]
    rows = [r for r in rows if r[3] and not str(r[3]).startswith(PREFIX)]
    if not rows:
        return 0
    try:
        _key()
    except RuntimeError as e:
        log.warning("Ключи в базе (%d) остались без шифрования: %s", len(rows), e)
        return 0
    db.c.execute("PRAGMA secure_delete=ON")  # старое значение в файле затереть, а не просто пометить свободным
    n = 0
    for table, gid, key, value in rows:
        sealed = encrypt(value)
        if decrypt(sealed) != str(value):  # не расшифровалось обратно — не трогаем, ключ дороже
            log.error("Секрет %s: проверка шифра не прошла, оставлен как был", key)
            continue
        if table == "settings":
            n += db.q("UPDATE settings SET value=? WHERE key=? AND value=?", sealed, key, value).rowcount
        else:
            n += db.q("UPDATE guild_settings SET value=? WHERE guild_id=? AND key=? AND value=?", sealed, gid, key,
                      value).rowcount
    db.c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()  # и в журнале WAL открытого ключа не остаётся
    log.info("Ключи в базе зашифрованы: %d", n)
    return n
