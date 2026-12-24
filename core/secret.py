# -*- coding: utf-8 -*-
"""Шифрование секретов в базе (аккаунт форума, ключи ИИ семей, токен GitHub, оплата) — только стандартная библиотека.
Ключ НЕ в базе и НЕ в репозитории: переменная окружения хоста FORUM_SECRET, а если её нет — выводится из
DISCORD_TOKEN (он и так лежит только во вкладке «Окружение»). Утекла база без окружения — пароля в ней не прочесть.
Схема: HMAC-SHA256 в режиме счётчика (поток) + случайный nonce + HMAC-подпись (подмена/порча — обнаруживается).
Читаем обоими ключами: заполнили FORUM_SECRET при прежнем токене — старое откроется токеном, и rekey_all на старте
перешифрует его. Сменили сам ключ — старые секреты не расшифруются: бот попросит ввести их заново (core/keycare.py).

Ключи ИИ и токен GitHub версии до 2026.12.24 хранили открыто и шифра не понимают. Поэтому seal_all зовут не на старте, а
через полчаса после отметки «жив» (core/keycare.py), до того и новые ключи пишутся открыто. Возвращаешь такую старую
версию руками — сначала открой ключи обратно (в папке бота, потом сразу ставь старый код):
python3 -c "from core import config, db, secret; print(secret.unseal_all(db.DB(config.DB_PATH)))"
"""
import base64
import hashlib
import hmac
import logging
import os

log = logging.getLogger("family-bot.secret")
PREFIX = "enc1:"
SEALED = "secret:sealed"  # настройка: ключи прежних версий уже зашифрованы (seal_all)
# раньше лежали в базе открытым текстом — шифрует на месте seal_all
GUILD_KEYS = ("ai:groq", "ai:gemini", "ai:claude")
GLOBAL_KEYS = ("dev:gh_token",)


def _keys():
    """Ключи шифра из окружения: первый — текущий (им шифруем), второй — запасной, только для чтения."""
    raw = [(x or "").strip() for x in (os.getenv("FORUM_SECRET"), os.getenv("DISCORD_TOKEN"))]
    return [hashlib.sha256(b"family-bot/secret/v1/" + r.encode("utf-8")).digest() for r in raw if r]


def _key():
    keys = _keys()
    if not keys:
        raise RuntimeError("нет ключа шифрования (FORUM_SECRET / DISCORD_TOKEN в окружении)")
    return keys[0]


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


def decrypt(value, keys=None):
    """Расшифровать; старое значение без шифра (до этой версии) возвращается как есть. Порча/чужой ключ → None.
    keys — какими ключами пробовать (по умолчанию всеми из окружения)."""
    if value is None:
        return None
    if not str(value).startswith(PREFIX):
        return value
    try:
        raw = base64.urlsafe_b64decode(str(value)[len(PREFIX):].encode("ascii"))
        nonce, tag, body = raw[:16], raw[16:32], raw[32:]
        for key in _keys() if keys is None else keys:
            if hmac.compare_digest(tag, hmac.new(key, b"tag" + nonce + body, hashlib.sha256).digest()[:16]):
                return bytes(a ^ b for a, b in zip(body, _stream(key, nonce, len(body)))).decode("utf-8")
        return None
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
    """Записать ключ ИИ или токен GitHub в настройки. Пока seal_all не прошёл — открыто: прошлая версия, если к ней
    вернёмся, должна его прочесть. Потом — шифром; шифровать нечем — как есть: терять введённый ключ хуже."""
    if db.get(SEALED):
        try:
            value = encrypt(value)
        except RuntimeError as e:
            log.warning("Секрет %s записан без шифрования: %s", key, e)
    if gid is not None:
        db.gset(gid, key, value)
    else:
        db.set(key, value)


def _key_rows(db):
    """Ключи ИИ семей и токен GitHub: [(таблица, guild_id или None, ключ настройки, значение)]."""
    rows = [("guild_settings", r["guild_id"], k, r["value"]) for k in GUILD_KEYS
            for r in db.all("SELECT guild_id, value FROM guild_settings WHERE key=?", k)]
    return rows + [("settings", None, k, r["value"]) for k in GLOBAL_KEYS
                   for r in db.all("SELECT value FROM settings WHERE key=?", k)]


def _replace(db, table, gid, key, old, new):
    """Заменить значение, если его не успели поменять. → 1 или 0."""
    if table == "settings":
        return db.q("UPDATE settings SET value=? WHERE key=? AND value=?", new, key, old).rowcount
    return db.q("UPDATE guild_settings SET value=? WHERE guild_id=? AND key=? AND value=?", new, gid, key, old).rowcount


def seal_all(db):
    """Ключи, записанные прежними версиями открыто, зашифровать на месте; дальше и новые пишутся шифром. → сколько."""
    rows = [r for r in _key_rows(db) if r[3] and not str(r[3]).startswith(PREFIX)]
    try:
        _key()
    except RuntimeError as e:
        log.warning("Ключи в базе (%d) остались без шифрования: %s", len(rows), e)
        return 0
    db.set(SEALED, "1")
    if not rows:
        return 0
    db.c.execute("PRAGMA secure_delete=ON")  # старое значение в файле затереть, а не просто пометить свободным
    n = 0
    for table, gid, key, value in rows:
        sealed = encrypt(value)
        if decrypt(sealed) != str(value):  # не расшифровалось обратно — не трогаем, ключ дороже
            log.error("Секрет %s: проверка шифра не прошла, оставлен как был", key)
            continue
        n += _replace(db, table, gid, key, value, sealed)
    db.c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()  # и в журнале WAL открытого ключа не остаётся
    log.info("Ключи в базе зашифрованы: %d", n)
    return n


def _sealed_rows(db):
    """Всё зашифрованное в настройках — любые секреты, не только ключи ИИ: [(таблица, guild_id, ключ, значение)]."""
    like = PREFIX + "%"
    return [("guild_settings", r["guild_id"], r["key"], r["value"]) for r in
            db.all("SELECT guild_id, key, value FROM guild_settings WHERE value LIKE ?", like)] + \
           [("settings", None, r["key"], r["value"]) for r in
            db.all("SELECT key, value FROM settings WHERE value LIKE ?", like)]


def rekey_all(db):
    """Старт бота: что открылось только запасным ключом — перешифровать под текущий. → сколько."""
    keys, n = _keys(), 0
    if len(keys) < 2:
        return 0
    for table, gid, key, value in _sealed_rows(db):
        if decrypt(value, keys[:1]) is None and (text := decrypt(value, keys[1:])) is not None:
            n += _replace(db, table, gid, key, value, encrypt(text))
    if n:
        log.info("Секреты в базе перешифрованы под новый ключ: %d", n)
    return n


def unreadable(db):
    """Секреты, которые не открыл ни один ключ: [(guild_id или None — общие, ключ настройки)]."""
    return [(gid, key) for _, gid, key, value in _sealed_rows(db) if decrypt(value) is None]


def unseal_all(db):
    """Перед ручным возвратом старой версии: ключи ИИ и токен GitHub — снова открытым текстом (как запустить — в начале
    файла). Нечитаемые остаются как есть. → сколько открыто."""
    db.q("DELETE FROM settings WHERE key=?", SEALED)
    n = 0
    for table, gid, key, value in _key_rows(db):
        text = decrypt(value)
        if text and text != value:
            n += _replace(db, table, gid, key, value, text)
    log.warning("Ключи в базе снова открыты: %d", n)
    return n
