# -*- coding: utf-8 -*-
"""Картинки семьи, загруженные с сайта (под «Правилами», «О семье» и т.п.). Лежат на хосте в uploads/<сервер>/
(папка в .gitignore — обновление бота её не трогает). В guild_settings: img:<ключ> = расширение файла или «none»
(без картинки); img:<ключ>:mode = image (большая) | thumb (значок справа)."""

import re
import secrets

from . import config

DIR = config.BASE_DIR / "uploads"
MAX_BYTES = 8 * 1024 * 1024
KINDS = {  # ключ → (что это, стандартный файл, как показывать по умолчанию)
    "rules": ("Картинка под правилами", "banner.png", "image"),
    "welcome": ("Картинка «О семье»", "emblem.png", "thumb"),
}


def sniff(data: bytes):
    """Тип картинки по первым байтам → расширение или None (не картинка — не принимаем)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def folder(gid):
    return DIR / str(int(gid))


def save(db, gid, key, data: bytes):
    """→ None или текст ошибки."""
    if key not in KINDS:
        return "неизвестная картинка"
    if not data:
        return "файл пустой"
    if len(data) > MAX_BYTES:
        return "файл больше 8 МБ"
    ext = sniff(data)
    if not ext:
        return "это не картинка (нужен PNG, JPG, GIF или WEBP)"
    d = folder(gid)
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob(f"{key}.*"):
        try:
            old.unlink()
        except OSError:
            pass
    (d / f"{key}{ext}").write_bytes(data)
    db.gset(gid, f"img:{key}", ext)
    return None


def reset(db, gid, key, none=False):
    """Вернуть стандартную (none=False) или убрать картинку совсем (none=True)."""
    for old in folder(gid).glob(f"{key}.*") if folder(gid).exists() else []:
        try:
            old.unlink()
        except OSError:
            pass
    if none:
        db.gset(gid, f"img:{key}", "none")
    else:
        db.gdel(gid, f"img:{key}")


def path(db, gid, key):
    """Свой файл (Path), «none» (без картинки) или None (стандартная)."""
    v = db.gget(gid, f"img:{key}")
    if v == "none":
        return "none"
    if v:
        p = folder(gid) / f"{key}{v}"
        if p.exists():
            return p
    return None


def mode(db, gid, key):
    m = db.gget(gid, f"img:{key}:mode")
    return m if m in ("image", "thumb") else KINDS.get(key, ("", "", "image"))[2]


def resolve(db, gid, key):
    """Что показать: (путь, имя файла, mode) или None (без картинки)."""
    own = path(db, gid, key)
    if own == "none":
        return None
    if own:
        return own, f"{key}{own.suffix}", mode(db, gid, key)
    default = KINDS[key][1]
    return config.ASSETS / default, default, mode(db, gid, key)


# ---------- картинки объявлений с сайта («Сообщения») ----------
POST_RX = re.compile(r"[0-9a-f]{16}\.(png|jpg|gif|webp)")


def check(data: bytes):
    """→ (расширение, None) или (None, текст ошибки)."""
    if not data:
        return None, "файл пустой"
    if len(data) > MAX_BYTES:
        return None, "файл больше 8 МБ"
    ext = sniff(data)
    return (ext, None) if ext else (None, "это не картинка (нужен PNG, JPG, GIF или WEBP)")


def save_post(gid, data: bytes):
    """Картинка для запланированного объявления → (имя файла, None) или (None, ошибка)."""
    ext, err = check(data)
    if err:
        return None, err
    d = folder(gid) / "posts"
    d.mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(8) + ext
    (d / name).write_bytes(data)
    return name, None


def take_post(gid, name, keep=False):
    """(имя, байты) картинки объявления и удалить файл (keep — не удалять); нет/чужое имя — None."""
    if not name or not POST_RX.fullmatch(str(name)):
        return None
    p = folder(gid) / "posts" / name
    try:
        data = p.read_bytes()
        if not keep:
            p.unlink()
    except OSError:
        return None
    return "image" + p.suffix, data


def drop_post(gid, name):
    if name and POST_RX.fullmatch(str(name)):
        try:
            (folder(gid) / "posts" / name).unlink()
        except OSError:
            pass
