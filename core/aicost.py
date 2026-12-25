# -*- coding: utf-8 -*-
"""Сколько стоил Claude: цена каждого ответа по его usage, расход по дням (МСК), семьям, моделям и виду запроса.

Цены — из списка Anthropic на 25.12.2026, поэтому всё «примерно»: точный счёт — в Claude Console. Сменились цены —
править PRICES и PRICES_AT. own=1 — платил свой ключ семьи, 0 — ключ хоста. Сбой учёта ответу не мешает."""
import datetime as dt
import logging
import re
import time

from . import billing, secret, stats

log = logging.getLogger("family-bot.aicost")

PRICES_AT = "25.12.2026"
# модель → (вход, выход, чтение кэша), $ за миллион токенов
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
}
DEAREST = max(PRICES.values())  # незнакомая модель: лучше завысить, чем проглядеть
LONG = {"claude-haiku-5-5": (100_000, 5)}  # запрос длиннее стольких токенов — всё дороже во столько раз
WRITE_5M, WRITE_1H = 1.25, 2.0  # запись кэша — от цены входа
SEARCH = 10 / 1000  # один веб-поиск
KINDS = ("ask", "web", "steps")
KEEP_DAYS, MONTH = 400, 30


def _n(d, key):
    try:
        return max(0, int((d or {}).get(key) or 0))
    except (TypeError, ValueError, AttributeError):
        return 0


def _tokens(u):
    """usage → (вход мимо кэша, выход, чтение кэша, запись на 5 минут, запись на час)."""
    split = u.get("cache_creation")
    wrote, hour = _n(u, "cache_creation_input_tokens"), _n(split, "ephemeral_1h_input_tokens")
    return (_n(u, "input_tokens"), _n(u, "output_tokens"), _n(u, "cache_read_input_tokens"),
            max(wrote - hour, _n(split, "ephemeral_5m_input_tokens")), hour)


def _parts(model, usage):
    """Ответ мог пройти через несколько моделей (отказ → запасная): каждую попытку считаем по её цене."""
    u = usage if isinstance(usage, dict) else {}
    steps = u.get("iterations")
    out = [(str(i.get("model") or model), _tokens(i)) for i in (steps if isinstance(steps, list) else ()) if isinstance(i, dict)]
    return out if any(any(t) for _, t in out) else [(str(model), _tokens(u))]


def _searches(usage, searches):
    return max(0, int(searches or 0)) or _n(usage.get("server_tool_use") if isinstance(usage, dict) else None, "web_search_requests")


def cost(model, usage, searches=0):
    """Цена одного ответа в долларах. searches не задан — число поисков берём из usage."""
    total = _searches(usage, searches) * SEARCH
    for name, (tin, tout, read, w5, w60) in _parts(model, usage):
        name = re.sub(r"-\d{8}$", "", name)
        pin, pout, pread = PRICES.get(name, DEAREST)
        edge, times = LONG.get(name, (0, 1))
        if tin + read + w5 + w60 <= edge:
            times = 1
        total += times * (tin * pin + tout * pout + read * pread + w5 * pin * WRITE_5M + w60 * pin * WRITE_1H) / 1e6
    return total


def guess(size, max_tokens, sec):
    """usage запроса, ответа на который не дождались: его могли посчитать. Оценка сверху — по знакам запроса и по тому, сколько модель
    успела бы написать за это время."""
    return {"input_tokens": size // 2, "output_tokens": min(int(max_tokens), int(max(0, sec) * 100))}


def _day(back=0):
    return stats.day_of(time.time() - back * 86400)


def record(db, gid, model, usage, kind="ask", searches=0, own=None):
    """Записать ответ Claude → его цена. own — чей ключ (не сказали — свой, если семья его ввела)."""
    try:
        usd = cost(model, usage, searches)
        if not isinstance(usage, dict) or not usage and not usd:
            return 0.0
        gid = int(gid or 0)
        if own is None:
            own = bool(gid and secret.read(db, "ai:claude", gid))
        t = [sum(x) for x in zip(*(p for _, p in _parts(model, usage)), strict=True)]
        db.q("INSERT INTO ai_cost(day, guild_id, model, kind, own, calls, tin, tout, cread, cwrite, searches, usd) "
             "VALUES(?,?,?,?,?,1,?,?,?,?,?,?) ON CONFLICT(day, guild_id, model, kind, own) DO UPDATE SET calls=calls+1, "
             "tin=tin+excluded.tin, tout=tout+excluded.tout, cread=cread+excluded.cread, cwrite=cwrite+excluded.cwrite, "
             "searches=searches+excluded.searches, usd=usd+excluded.usd",
             _day(), gid, str(model)[:80], kind if kind in KINDS else "ask", int(bool(own)),
             t[0], t[1], t[2], t[3] + t[4], _searches(usage, searches), usd)
        return usd
    except Exception:  # noqa: BLE001 — деньги уже потрачены, ответ человеку важнее записи о нём
        log.exception("Учёт расхода Claude")
        return 0.0


def spent(db, gid, days=1, kind=None, own=None):
    """Доллары за последние days суток по Москве, считая сегодня. gid=None — все семьи вместе."""
    sql, args = "SELECT SUM(usd) s FROM ai_cost WHERE day>=?", [_day(max(1, int(days)) - 1)]
    for col, v in (("guild_id", gid), ("kind", kind), ("own", None if own is None else int(own))):
        if v is not None:
            sql += f" AND {col}=?"
            args.append(v)
    return float(db.one(sql, *args)["s"] or 0)


def steps_left(bot, guild):
    """Сколько центов осталось «шагам» на сегодня (число семьи steps_cents; 0 — выключено или кончилось)."""
    gid = guild if isinstance(guild, int) else guild.id
    cents = bot.num(guild, "steps_cents")
    if gid != getattr(bot, "home_id", None) and not secret.read(bot.db, "ai:claude", gid):  # платит ключ хоста — число семьи не выше общего
        cents = min(cents, billing.steps_cap(bot.db))
    return max(0.0, round(cents - spent(bot.db, gid, kind="steps") * 100, 4))


def prune(db, days=KEEP_DAYS):
    db.q("DELETE FROM ai_cost WHERE day<?", (dt.date.fromisoformat(_day()) - dt.timedelta(days=days)).isoformat())


def money(usd):
    return "меньше 0.01 $" if 0 < usd < 0.01 else f"{usd:.2f} $"


def line(db, gid):
    """«Claude: сегодня … $, за месяц … $». gid=None — весь бот; семье — только её расход и чей ключ платил."""
    month, own = spent(db, gid, MONTH), spent(db, gid, MONTH, own=True)
    text = (f"Claude: сегодня {money(spent(db, gid))}, за месяц {money(month)} (примерно, по ценам на {PRICES_AT})")
    if gid is None:
        return text + " — всего по боту" + (f", из них на ключах самих семей за месяц {money(own)}" if own else "")
    if month and not own:
        return text + " — на ключе бота"
    return text + (f", из них на ключе семьи за месяц {money(own)}" if own < month else " — на ключе семьи") if own else text


def status(bot, guild):
    """Строки для /бот статус: главный сервер видит весь бот, семья — себя. Нет базы — без строки."""
    try:
        return ["💵 " + line(bot.db, None if bot.is_home(guild) else guild.id)]
    except Exception as e:  # noqa: BLE001 — статус важнее строки о деньгах
        log.info("Расход Claude не показать: %s", type(e).__name__)
        return []
