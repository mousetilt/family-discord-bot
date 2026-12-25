# -*- coding: utf-8 -*-
"""Картинки семьи, загруженные с сайта (под «Правилами», «О семье» и т.п.). Лежат на хосте в uploads/<сервер>/
(папка в .gitignore — обновление бота её не трогает). В guild_settings: img:<ключ> = расширение файла или «none»
(без картинки); img:<ключ>:mode = image (большая) | thumb (значок справа).
Стандартные картинки (герб/баннер Ульяновых) — ТОЛЬКО у домашней семьи; у остальных по умолчанию картинки нет,
своя — по желанию с сайта. Размер проверяем (`dims`/`advice`): слишком маленькую/огромную не берём, неудачные
пропорции — принимаем с подсказкой."""

import io
import re
import secrets
import time
from collections import OrderedDict

from . import config

DIR = config.BASE_DIR / "uploads"
MAX_BYTES = 8 * 1024 * 1024
KINDS = {  # ключ → (что это, стандартный файл, как показывать по умолчанию)
    "rules": ("Картинка под правилами", "banner.png", "image"),
    "welcome": ("Картинка «О семье»", "emblem.png", "thumb"),
    "apply": ("Картинка в заявке", "banner.png", "image"),
    "chronicle": ("Значок летописи", "family/arch.png", "thumb"),
    "newcard": ("Фон карточек: «Добро пожаловать» и «Новый член семьи»", "welcome_bg.png", "card"),
}
# как показываем → (рекомендуемая ширина, высота, пропорции, минимум ширина×высота)
SIZES = {"image": (1200, 600, "2:1", (400, 150)), "thumb": (512, 512, "1:1", (128, 128)),
         "card": (1100, 400, "11:4", (550, 200))}  # card — фон карточки (слева аватар, справа текст)
MAX_SIDE = 4096


def recommended(mode):
    w, h, ratio, _ = SIZES.get(mode, SIZES["image"])
    return f"{w}×{h} ({ratio})"


def dims(data: bytes):
    """(ширина, высота) или None (Pillow не открыл)."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:  # noqa: BLE001 — битый файл / нет Pillow
        return None


MAX_PIXELS, JPEG_PIXELS = 16_000_000, 60_000_000  # точек в картинке целиком · в JPEG, который можно открыть уменьшенным


def shrink(im, side):
    """Проверить только что открытую (ещё не распакованную) картинку: файл в 200 КБ может занять в памяти сотни мегабайт.
    Обычный JPEG сразу уменьшаем при распаковке (не меньше side точек по стороне). Слишком большая — ValueError."""
    if im.format == "JPEG" and not im.info.get("progressive") and im.width * im.height <= JPEG_PIXELS:
        im.draft("RGB", (side, side))
    if im.width * im.height > MAX_PIXELS:
        raise ValueError("слишком много точек")
    return im


def size_error(data: bytes, mode):
    """Текст ошибки, если картинка слишком маленькая или огромная; иначе None."""
    wh = dims(data)
    if not wh:
        return "не получилось открыть картинку — файл повреждён?"
    w, h = wh
    mw, mh = SIZES.get(mode, SIZES["image"])[3]
    if w < mw or h < mh:
        return f"картинка {w}×{h} слишком маленькая — нужно хотя бы {mw}×{mh}, лучше {recommended(mode)}"
    if w > MAX_SIDE or h > MAX_SIDE:
        return f"картинка {w}×{h} слишком большая — не больше {MAX_SIDE} точек по стороне, лучше {recommended(mode)}"
    return None


def advice(data: bytes, mode):
    """Подсказка, если пропорции далеки от рекомендуемых (картинку всё равно принимаем); иначе None."""
    wh = dims(data)
    if not wh:
        return None
    w, h = wh
    rw, rh = SIZES.get(mode, SIZES["image"])[:2]
    k = (w / h) / (rw / rh)
    if 0.75 <= k <= 1.33:
        return None
    how = "вытянутая в ширину" if k > 1 else "высокая"
    return f"картинка {w}×{h} {how} — Discord покажет её не так красиво, лучше {recommended(mode)}"


def has_default(db, gid):
    """Стандартная картинка (герб/баннер Ульяновых) — только у домашней семьи."""
    return str(db.get("home_guild") or "") == str(int(gid))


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
    ext, err = check(data)
    if err:
        return err
    err = size_error(data, mode(db, gid, key))
    if err:
        return err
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
    if not has_default(db, gid):
        return None  # чужой семье — без картинки, пока не загрузит свою
    default = KINDS[key][1]
    return config.ASSETS / default, default, mode(db, gid, key)


def card_bg(db, gid):
    """Фон для images.welcome_card: свой файл семьи, "default" (герб Ульяновых — только домашней) или None (тёмный)."""
    pic = resolve(db, gid, "newcard")
    if not pic:
        return None
    return "default" if pic[1] == KINDS["newcard"][1] else pic[0]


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


# ---------- картинки оформления панелей (сайт → «Оформление»): фон, герб, примеры из переписки ----------
DESIGN_KINDS = {"bg": 1600, "em": 512, "msg": 1600, "ic": 256}  # что это → предел точек по стороне: больше панели не нужно; ic — свой значок
DESIGN_RX = re.compile(r"(?:bg|em|msg)-[0-9a-f]{16}\.jpg|ic-[0-9a-f]{16}\.png")  # значки — PNG: у них бывает прозрачность
DESIGN_KEEP, DESIGN_SHOW = 40, 60  # столько лишних (нигде не стоящих) картинок храним · столько держим в памяти
DESIGN_HOUR, DESIGN_ALL = 30, 200  # столько картинок семья загрузит за час · столько у неё всего: диск общий, на полном бот не запустится
_pics: OrderedDict = OrderedDict()  # (сервер, имя) → байты; имя у каждой картинки новое, поэтому устареть они не могут


def _files(d):
    """Все картинки оформления в папке семьи."""
    return [p for p in d.iterdir() if DESIGN_RX.fullmatch(p.name)] if d.exists() else []


def _icon(im):
    """Свой значок: прозрачный — без пустых полей (иначе на кнопке он мельче остальных), обычный — без лишнего канала. Прозрачность
    дальше узнаём по режиму картинки: RGBA — вырезан, RGB — прямоугольный снимок."""
    im = im.convert("RGBA")
    solid = im.getchannel("A").point(lambda v: 255 if v > 24 else 0)
    if sum(solid.histogram()[:128]) < im.width * im.height * 0.01:
        return im.convert("RGB")
    if not solid.getbbox():
        raise ValueError("картинка пустая: непрозрачных точек в ней нет")
    return im.crop(solid.getbbox())


def save_design(gid, kind, data: bytes):
    """Проверить, уменьшить и сохранить картинку оформления → (имя, None) или (None, ошибка). Долго — звать в потоке."""
    from PIL import Image, ImageOps
    err = check(data)[1]
    if err:
        return None, err
    side = DESIGN_KINDS[kind]
    try:
        with Image.open(io.BytesIO(data)) as src:
            im: Image.Image = ImageOps.exif_transpose(shrink(src, side))
            if min(im.size) < (32 if kind == "ic" else 64):
                return None, f"картинка {im.width}×{im.height} слишком маленькая"
            if kind == "ic":
                im.thumbnail((side * 4, side * 4), Image.Resampling.LANCZOS)  # поля вокруг рисунка срезаем до того, как уменьшать
                im = _icon(im)
            im.thumbnail((side, side), Image.Resampling.LANCZOS)
            if kind != "ic" and im.mode != "RGB":  # прозрачное — на тёмном: JPEG его не умеет, а круг герба тёмный
                im = im.convert("RGBA")
                im = Image.alpha_composite(Image.new("RGBA", im.size, (18, 20, 28, 255)), im).convert("RGB")
            buf = io.BytesIO()
            im.save(buf, "PNG" if kind == "ic" else "JPEG", quality=90, optimize=kind == "ic")
    except Exception as e:  # noqa: BLE001 — файл повреждён или в нём сотни миллионов точек
        return None, str(e) if isinstance(e, ValueError) and "точек" in str(e) else "не получилось открыть картинку — файл повреждён?"
    d = folder(gid) / "design"
    d.mkdir(parents=True, exist_ok=True)
    have = [p.stat().st_mtime for p in _files(d)]
    if sum(t > time.time() - 3600 for t in have) >= DESIGN_HOUR:
        return None, f"за час загружено уже {DESIGN_HOUR} картинок — подожди немного"
    if len(have) >= DESIGN_ALL:
        return None, f"у семьи уже {DESIGN_ALL} картинок оформления — закрой старые запросы на дизайн, и место освободится"
    name = f"{kind}-{secrets.token_hex(8)}.{'png' if kind == 'ic' else 'jpg'}"
    (d / name).write_bytes(buf.getvalue())
    return name, None


def read_design(gid, name):
    """Байты картинки оформления этой семьи или None (чужое имя, файла нет)."""
    if not DESIGN_RX.fullmatch(str(name or "")):
        return None
    key = (int(gid), name)
    data = _pics.get(key)
    if data is None:
        try:
            data = _pics[key] = (folder(gid) / "design" / name).read_bytes()
        except OSError:
            return None
        while len(_pics) > DESIGN_SHOW:
            _pics.popitem(last=False)
    return data


def has_design(gid, name):
    return bool(DESIGN_RX.fullmatch(str(name or ""))) and (folder(gid) / "design" / name).is_file()


def list_design(gid, kind):
    """Имена картинок семьи этого вида, новые первыми."""
    d = folder(gid) / "design"
    files = [p for p in _files(d) if p.name.startswith(f"{kind}-")]
    return [p.name for p in sorted(files, key=lambda p: -p.stat().st_mtime)]


def tidy_design(gid, used):
    """Убрать старые картинки, которые нигде не стоят (used — имена, что нужны теме, истории и переписке)."""
    d = folder(gid) / "design"
    extra = sorted((p for p in _files(d) if p.name not in used), key=lambda p: -p.stat().st_mtime)
    for p in extra[DESIGN_KEEP:]:
        if time.time() - p.stat().st_mtime > 3600:  # только что загруженную человек ещё не успел применить
            try:
                p.unlink()
            except OSError:
                pass
