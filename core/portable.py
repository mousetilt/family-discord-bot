"""Экспорт и импорт настроек семьи файлом (/семья экспорт, /семья импорт).

В файл идёт только то, что имеет смысл на другом сервере: модули, числа, тексты, профиль, ставки, взносы, шаблон ника,
настройки форума, голос озвучки, прозвища и отказы от визитов. НЕ идут: ключи ИИ и любые секреты, ID ролей/каналов/
сообщений этого сервера (на новом сервере их создаст/привяжет мастер), служебные отметки «уже сделано».
"""
import json
import re
import time

FORMAT = "family-bot-settings"
VERSION = 1
PREFIXES = ("mod:", "set:", "text:", "salary:", "recruit:rate:", "alias:", "persona:novisit:", "persona:catchup:", "relay:filter",
            "relay:mode", "relay:rss", "design:base", "design:panel:")
KEYS = {"family:name", "family:gen", "family:server", "family:title", "family:project", "nick:template",
        "probation:days", "tts:voice", "ai:primary", "dues:amount", "dues:period", "forum:titles", "forum:ignore",
        "forum:interval", "forum:surname", "music:autoplay", "jobs:list", "game:zones", "quest:form", "quest:who", "sensor:bad", "sensor:must", "apply:form", "rt:apply", "rt:accept", "rt:quest", "bot:names", "site:public", "family:color", "family:footer"}
# личное: ID людей и их прозвища — только по просьбе, для своего переезда, а не «поделиться настройками»
PEOPLE = ("alias:", "persona:novisit:", "persona:catchup:")
MAX_BYTES = 512 * 1024


def portable(key):
    """Переносим только то, что перечислено выше: ключей ИИ, паролей и ID этого сервера в списках нет."""
    return key in KEYS or key.startswith(PREFIXES)


def export(db, gid, name="", people=True):
    """people — вместе с прозвищами и личными настройками людей (в ключах — их ID)."""
    rows = db.all("SELECT key, value FROM guild_settings WHERE guild_id=? ORDER BY key", gid)
    data = {r["key"]: r["value"] for r in rows if portable(r["key"]) and (people or not r["key"].startswith(PEOPLE))}
    for k in [k for k in data if k.startswith("design:")]:
        try:
            data[k] = _design(k, data[k])
        except (ValueError, TypeError):  # в теме были только картинки — переносить нечего
            del data[k]
    return {"format": FORMAT, "version": VERSION, "family": name, "exported": int(time.time()), "settings": data}


def dumps(payload):
    return json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")


def parse(raw: bytes):
    """Файл → {ключ: значение} (только переносимые). ValueError — с понятной причиной."""
    if len(raw) > MAX_BYTES:
        raise ValueError("файл слишком большой")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("это не файл настроек (не JSON)") from None
    if not isinstance(payload, dict) or payload.get("format") != FORMAT:
        raise ValueError("это не файл настроек бота")
    if int(payload.get("version") or 0) > VERSION:
        raise ValueError("файл от более новой версии бота — сначала обновите бота")
    data = payload.get("settings")
    if not isinstance(data, dict):
        raise ValueError("в файле нет настроек")
    out = {}
    for k, v in data.items():
        if isinstance(k, str) and portable(k) and isinstance(v, (str, int, float)) and len(str(v)) <= 20000:
            out[k] = str(v)
    return out, str(payload.get("family") or "")[:60]


def _line(v, n):
    return " ".join(str(v).split())[:n]


def _money(v):
    n = int(float(v))
    if not 0 <= n < 10 ** 13:
        raise ValueError("сумма")
    return str(n)


def _flag(v):
    if str(v) not in ("0", "1"):
        raise ValueError("нужно 0 или 1")
    return str(v)


def _one_of(*allowed):
    def f(v):
        if v not in allowed:
            raise ValueError("нет такого варианта")
        return v
    return f


def _quest(v):
    from . import quest
    items = quest.harmless(json.loads(v))
    if not items:
        raise ValueError("нет годных пунктов")
    return json.dumps(items, ensure_ascii=False)


def _form(v):
    from . import quest
    from cogs.applications import FORM_FIELDS
    out = {}
    for k, pair in json.loads(v).items():
        if k in FORM_FIELDS and isinstance(pair, list) and len(pair) == 2:
            q, h = _line(pair[0], 45), _line(pair[1], 100)
            if quest.asks_real(q + " " + h):
                raise ValueError("просит настоящие личные данные")
            out[k] = [q, h]
    return json.dumps(out, ensure_ascii=False)


def _nick(v):
    from cogs.nickcheck import compile_template
    if compile_template(v) is None:
        raise ValueError("непонятный шаблон")
    return v


def _jobs(v):
    from cogs.jobs import parse_jobs
    out = parse_jobs(v)
    if len(out) < 2:
        raise ValueError("меньше двух мест")
    return ", ".join(out)


def _names(v):
    from .addressing import full_names
    return ", ".join(full_names(v))


def _bad(v):
    from . import sensor
    return "\n".join(w + (f" | {n}" if n else "") for w, n in sensor.parse_bad(v))


def _match(rx):
    def f(v):
        if not re.fullmatch(rx, v):
            raise ValueError("непонятное значение")
        return v
    return f


CHECKS = {"family:color": lambda v: _match(r"[0-9a-f]{6}")(v.strip().lstrip("#").lower()), "family:footer": lambda v: _line(v, 80), "nick:template": _nick,
          "tts:voice": _match(r"[a-z]{2}-[A-Z]{2}-\w{3,50}"), "ai:primary": _one_of("groq", "gemini", "claude"),
          "dues:amount": _money, "dues:period": _one_of("week", "month"), "forum:titles": lambda v: _line(v, 300),
          "forum:ignore": lambda v: _line(v, 500), "forum:surname": lambda v: _line(v, 60),
          "forum:interval": lambda v: str(max(5, min(120, int(v)))), "music:autoplay": _flag, "jobs:list": _jobs,
          "game:zones": _one_of("ours", "all"), "quest:form": _quest, "quest:who": _one_of("newbie", "all", "family"),
          "sensor:bad": _bad, "sensor:must": _flag, "apply:form": _form, "bot:names": _names, "site:public": _flag,
          "relay:filter": lambda v: _line(v, 300), "relay:mode": _one_of("draft", "auto")}


def _design(key, v):
    """Тема панелей: картинки лежат на этом хосте, в файл их имена не идут; хохлома главного сервера другим не достаётся."""
    from . import design, design_demo
    panel = key[len(design.PANEL):] if key.startswith(design.PANEL) else None
    if panel is not None and panel not in design_demo.PANELS:
        raise ValueError("такой панели нет")
    t = {k: x for k, x in design.clean(json.loads(v), panel is not None).items() if k not in ("image", "emblem", "own")}
    if not t:
        raise ValueError("пусто")
    return json.dumps(t, ensure_ascii=False)


def _number(name, v):
    from .family import NUMBERS
    _, _, lo, hi = NUMBERS[name][:4]
    return str(max(lo, min(hi, int(v))))


def check(key, v):
    """Те же правила, что у формы на сайте и команды: значение поправлено или ValueError/KeyError — не годится."""
    from . import config, quest
    from .family import FIELDS, MODULES, TEXTS
    if key in CHECKS:
        return CHECKS[key](v)
    head, _, rest = key.partition(":")
    if key == "relay:rss":
        # лента без отметки «это уже было» сразу вывалила бы в новости старые анонсы — отмечает их команда
        raise ValueError("ленту подключи командой /ретранслятор rss")
    if head == "mod":
        mod, _, act = rest.partition(":")
        if mod not in MODULES or act and act not in MODULES[mod][1]:
            raise ValueError("такого модуля нет")
        return _flag(v)
    if head == "design":
        return _design(key, v)
    if head == "set" or key == "probation:days":
        return _number(rest if head == "set" else "probation_days", v)
    if head == "text":
        val = str(v).replace("\r\n", "\n").strip()[:4000]
        if rest not in TEXTS or rest == "situational" and len([x for x in val.splitlines() if x.strip()]) < 2:
            raise ValueError("не подходит")
        if rest == "situational" and quest.asks_real(val):
            raise ValueError("просит настоящие личные данные")
        return val
    if head == "family":
        if rest not in FIELDS or not _line(v, 40):
            raise ValueError("пусто")
        return _line(v, 40)
    if head in ("salary", "recruit"):
        if head == "salary" and rest not in config.ROSTER_ORDER or head == "recruit" and rest not in ("rate:interview", "rate:accepted"):
            raise ValueError("такой ставки нет")
        return _money(v)
    if head == "rt":
        return str(v).replace("\r\n", "\n").strip()[:1500]
    if key.startswith(PEOPLE) and re.fullmatch(r"[0-9]{15,20}|[0-9]{1,14}", key.rsplit(":", 1)[1]):
        return _line(v, 60)
    raise ValueError("не знаю такой настройки")


def apply(db, gid, data):
    """Записывает настройки (поверх текущих), негодные пропускает. → Applied: сколько записано, `.bad` — что не взято и почему."""
    good, bad = {}, []
    for k, v in data.items():
        if not portable(k):
            continue
        try:
            good[k] = check(k, str(v))
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as e:
            bad.append(f"{k} — {e if isinstance(e, ValueError) and re.search('[а-я]', str(e)) else 'непонятное значение'}")
    from . import design
    looks = {k: json.loads(v) for k, v in good.items() if k.startswith("design:")}
    with db.tx():
        for k, v in good.items():
            if k not in looks:
                db.gset(gid, k, v)
        if looks:
            design.load_file(db, getattr(gid, "id", gid), looks)
    n = Applied(len(good))
    n.bad, n.look = bad, bool(looks)
    return n


class Applied(int):
    bad: list = []
    look = False  # в файле было оформление


def describe(data):
    groups = {"mod:": "модули", "set:": "числа", "text:": "тексты", "family:": "профиль", "salary:": "зарплаты",
              "alias:": "прозвища", "design:": "оформление"}
    counts = {}
    for k in data:
        name = next((v for p, v in groups.items() if k.startswith(p)), "прочее")
        counts[name] = counts.get(name, 0) + 1
    return ", ".join(f"{v}: {n}" for v, n in sorted(counts.items()))
