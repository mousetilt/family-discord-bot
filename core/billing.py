# -*- coding: utf-8 -*-
"""Подписки семей: тарифы, подарки, промокоды, оплаты. Без сети и без Discord — только база (тестируется сама).

Подписка — у СЕРВЕРА семьи (таблица `subs`). Бесплатный тариф — всё, что было (свои бесплатные ключи ИИ).
«Плюс» — ИИ работает на ключах хоста (не надо возиться с ключами), «Про» — ещё и Claude хоста.
Главный сервер — всегда «Про» (это сам владелец бота).

Источники подписки: pay (оплата — с льготными днями после конца), gift (подарок владельца бота),
code (подарочный промокод), manual (оплата вручную, переводом).

Промокоды (`promos`):
  percent — скидка N % · fixed — скидка суммой (в своей валюте) · bonus — +N дней к оплате ·
  days — подарок: N дней тарифа без оплаты (0 — навсегда).
Ограничения (любые вместе): тариф, минимум месяцев, лимит использований (0 — без лимита), раз на сервер,
срок «с»/«до» (0 — без срока), только новым (кто ни разу не платил), только для одного сервера, выключатель.
Оплаты (`payments`) — уникальны по (провайдер, внешний id): повторный вебхук ничего не добавит."""
import secrets
import time

DAY = 86400
GRACE_DAYS = 3        # оплата не прошла — ещё столько дней тариф работает
WARN_DAYS = 3         # напоминание за столько дней до конца
TIERS = {"free": (0, "Бесплатный", "🆓"), "plus": (1, "Плюс", "⭐"), "pro": (2, "Про", "💎")}
PAID = ("plus", "pro")
PERIODS = (1, 3, 6, 12)
CURRENCIES = {"RUB": "₽", "EUR": "€"}
DEFAULT_PRICES = {("plus", "RUB"): 249, ("pro", "RUB"): 549, ("plus", "EUR"): 2.99, ("pro", "EUR"): 5.99}
DEFAULT_DISC = {1: 0, 3: 10, 6: 15, 12: 25}  # скидка за длинный срок, %
KINDS = {"percent": "скидка %", "fixed": "скидка суммой", "bonus": "+дни к оплате", "days": "подарок (дни тарифа)"}
PERKS = {
    "free": ["Все модули бота", "ИИ — на своих бесплатных ключах (Gemini/Groq)", "Сайт-панель и статистика"],
    "plus": ["Всё из бесплатного", "ИИ работает сразу — ключи не нужны", "Отдельный дневной лимит ИИ семьи",
             "Значок ⭐ на сайте", "Ответ поддержки в первую очередь"],
    "pro": ["Всё из «Плюс»", "Claude — самый умный ИИ: агент, зрение, сквозной разбор", "Юрист и документы на Claude",
            "ИИ-наставник и инсайты для руководства", "Значок 💎 на сайте"],
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS subs(
    guild_id INTEGER PRIMARY KEY, tier TEXT NOT NULL, until INTEGER NOT NULL DEFAULT 0, source TEXT,
    note TEXT, updated INTEGER, base TEXT);
CREATE TABLE IF NOT EXISTS sub_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, tier TEXT, days INTEGER, kind TEXT,
    source TEXT, by_id INTEGER, note TEXT, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS promos(
    code TEXT PRIMARY KEY, kind TEXT NOT NULL, value REAL NOT NULL DEFAULT 0, currency TEXT, tier TEXT,
    min_months INTEGER DEFAULT 0, max_uses INTEGER DEFAULT 0, per_guild INTEGER DEFAULT 1, starts INTEGER DEFAULT 0,
    expires INTEGER DEFAULT 0, first_only INTEGER DEFAULT 0, only_guild INTEGER, note TEXT,
    active INTEGER DEFAULT 1, created_by INTEGER, created INTEGER);
CREATE TABLE IF NOT EXISTS promo_uses(
    id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, guild_id INTEGER NOT NULL, user_id INTEGER,
    payment_id INTEGER, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments(
    id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT NOT NULL, ext_id TEXT NOT NULL, guild_id INTEGER NOT NULL,
    user_id INTEGER, tier TEXT, months INTEGER, amount REAL, currency TEXT, promo TEXT, status TEXT, ts INTEGER,
    UNIQUE(provider, ext_id));
CREATE TABLE IF NOT EXISTS bill_once(key TEXT PRIMARY KEY, ts INTEGER NOT NULL);
"""


def ensure(db):
    db.c.executescript(SCHEMA)
    if "base" not in {r["name"] for r in db.c.execute("PRAGMA table_info(subs)")}:
        db.c.execute("ALTER TABLE subs ADD COLUMN base TEXT")
    db.c.commit()


def now():
    return int(time.time())


def first_time(db, key):
    """Номер формы: первый раз — True, повтор (двойной клик, обновление страницы) — False. Без номера — всегда True."""
    if not key:
        return True
    db.q("DELETE FROM bill_once WHERE ts<?", now() - 30 * DAY)
    return db.q("INSERT OR IGNORE INTO bill_once(key, ts) VALUES(?,?)", str(key)[:80], now()).rowcount == 1


def tier_name(t):
    lv = TIERS.get(t or "free", TIERS["free"])
    return f"{lv[2]} {lv[1]}"


def rank(t):
    return TIERS.get(t or "free", TIERS["free"])[0]


def fmt_money(amount, cur):
    a = round(float(amount or 0), 2)
    s = f"{int(a):,}".replace(",", " ") if a == int(a) else f"{a:.2f}"
    return f"{s} {CURRENCIES.get(cur, cur)}"


def fmt_until(until):
    if not until:
        return "навсегда"
    return time.strftime("%d.%m.%Y", time.gmtime(int(until) + 3 * 3600))


# ---------- цены (0 — тариф в этой валюте не продаётся) ----------
def base_price(db, tier, cur):
    v = db.get(f"bill:price:{tier}:{cur}")
    try:
        return max(0.0, float(v)) if v not in (None, "") else float(DEFAULT_PRICES.get((tier, cur), 0))
    except ValueError:
        return float(DEFAULT_PRICES.get((tier, cur), 0))


def period_disc(db, months):
    v = db.get(f"bill:disc:{months}")
    try:
        return min(90, max(0, int(v))) if v not in (None, "") else DEFAULT_DISC.get(months, 0)
    except ValueError:
        return DEFAULT_DISC.get(months, 0)


def price(db, tier, months, cur):
    """Цена тарифа за срок, со скидкой за длинный срок."""
    if tier not in PAID or months not in PERIODS:
        return 0.0
    full = base_price(db, tier, cur) * months * (100 - period_disc(db, months)) / 100
    return round(full, 2) if cur != "RUB" else float(int(full + 0.5))


def ratio(db, old, new):
    """Сколько дней тарифа new стоит день тарифа old. Берём валюту, где продаются оба; нет такой — обычные цены."""
    for cur in CURRENCIES:
        a, b = base_price(db, old, cur), base_price(db, new, cur)
        if a > 0 and b > 0:
            return a / b
    return DEFAULT_PRICES[(old, "RUB")] / DEFAULT_PRICES[(new, "RUB")]


def claude_cap(db):
    """Сколько ответов Claude в день даёт «Про» на ключе хоста (настраивает владелец бота на /admin/billing)."""
    try:
        return max(1, int(db.get("bill:claude_cap") or 300))
    except ValueError:
        return 300


def steps_cap(db):
    """Сколько центов в день семья на ключе хоста может отдать «шагам» Швейцара (число владельца бота на /admin/billing)."""
    try:
        return max(0, int(db.get("bill:steps_cap") or 100))
    except ValueError:
        return 100


# ---------- подписка ----------
def row(db, gid):
    return db.one("SELECT * FROM subs WHERE guild_id=?", int(gid))


def active_row(db, gid, at=None, grace=True):
    """Что действует сейчас. base — тариф «навсегда», поверх которого купили старший на срок: срок кончился — снова он."""
    r = row(db, gid)
    if not r or r["tier"] not in PAID:
        return None
    if not r["until"] or (at or now()) < r["until"] + (GRACE_DAYS * DAY if grace and r["source"] == "pay" else 0):
        return r
    return {**dict(r), "tier": r["base"], "until": 0, "base": None} if r["base"] in PAID else None


def tier_of(db, gid, home=False, at=None):
    if home:
        return "pro"
    r = active_row(db, gid, at)
    return r["tier"] if r else "free"


def in_the_way(db, gid, tier, at=None):
    """Почему покупка или код тарифа tier семье сейчас не нужны: тариф выше ещё действует или такой уже навсегда. None — можно."""
    r = active_row(db, gid, at, grace=False)
    if not r:
        return None
    if rank(r["tier"]) > rank(tier):
        till = f"до {fmt_until(r['until'])}" if r["until"] else "навсегда"
        return (f"Сейчас у вас {tier_name(r['tier'])} {till} — {tier_name(tier)} его бы понизил. "
                + ("Вернись к этому, когда он кончится" if r["until"] and rank(r["base"]) < rank(tier) else
                   f"А {tier_name(tier)} у вас уже навсегда" if r["until"] else "Он больше не понадобится"))
    if not r["until"] and r["tier"] == tier:
        return f"{tier_name(tier)} у вас уже навсегда"
    return None


def state_text(db, gid):
    """«💎 Про до 01.02.2027» — что у семьи на самом деле (после покупки тарифа ниже это не то, что купили)."""
    r = row(db, gid)
    if not r:
        return tier_name("free")
    return (f"{tier_name(r['tier'])} " + (f"до {fmt_until(r['until'])}" if r["until"] else "навсегда")
            + (f", потом снова {tier_name(r['base'])} навсегда" if r["until"] and r["base"] else ""))


def log(db, gid, tier, days, kind, source, by=None, note=None):
    db.q("INSERT INTO sub_log(guild_id, tier, days, kind, source, by_id, note, ts) VALUES(?,?,?,?,?,?,?,?)",
         int(gid), tier, days, kind, source, by, (note or "")[:300], now())


def grant(db, gid, tier, days, source="gift", by=None, note=None, at=None, keep=False):
    """Выдать/продлить тариф на days дней (0 — навсегда). Тот же тариф — продлевается с конца текущего;
    другой — оставшиеся дни старого пересчитываются по цене (Плюс → Про: меньше дней, Про → Плюс: больше).
    keep — тариф не понижать: действует тариф выше → купленные дни пересчитываются в него.
    Возвращает новую дату конца (0 — навсегда)."""
    if tier not in PAID:
        raise ValueError("tier")
    with db.tx():
        return _grant(db, gid, tier, days, source, by, note, at, keep)


def _grant(db, gid, tier, days, source, by, note, at, keep):
    at = at or now()
    days = max(0, int(days))
    cur, left, base = active_row(db, gid, at, grace=False) or row(db, gid), 0, None
    if keep and cur and cur["until"] > at and rank(cur["tier"]) > rank(tier) and days:
        add = max(1, round(days * ratio(db, tier, cur["tier"])))
        note = f"{note or ''} · {days} дн. {tier_name(tier)} = {add} дн. {tier_name(cur['tier'])}"
        tier, days = cur["tier"], add
    if cur and cur["tier"] in PAID:
        if not cur["until"]:
            if cur["tier"] == tier or rank(cur["tier"]) > rank(tier):
                log(db, gid, tier, days, "skip", source, by, (note or "") + " (уже навсегда)")
                return 0  # навсегда уже есть — ничего не портим
            if days:
                base = cur["tier"]  # «навсегда» не сгорает: кончится старший тариф — вернётся
        else:
            base = cur["base"]
            if base and rank(base) >= rank(tier):
                log(db, gid, tier, days, "skip", source, by, (note or "") + " (уже навсегда)")
                return cur["until"]
            left = max(0, cur["until"] - at)
            if left and cur["tier"] != tier:
                left = int(left * ratio(db, cur["tier"], tier))
    until = 0 if days == 0 else at + left + days * DAY
    db.q("INSERT INTO subs(guild_id, tier, until, source, note, updated, base) VALUES(?,?,?,?,?,?,?) ON CONFLICT(guild_id) "
         "DO UPDATE SET tier=excluded.tier, until=excluded.until, source=excluded.source, note=excluded.note, "
         "updated=excluded.updated, base=excluded.base", int(gid), tier, until, source, (note or "")[:300], at,
         base if until else None)
    log(db, gid, tier, days, "grant", source, by, note)
    return until


def expire(db, gid):
    """Срок тарифа кончился → тариф «навсегда», который был под ним, или None (бесплатный)."""
    r = row(db, gid)
    if not r or r["base"] not in PAID:
        revoke(db, gid, note="срок кончился")
        return None
    with db.tx():
        db.q("UPDATE subs SET tier=base, until=0, base=NULL, source='gift', updated=? WHERE guild_id=?", now(), int(gid))
        log(db, gid, r["base"], 0, "back", r["source"], None, f"{tier_name(r['tier'])} кончился")
    return r["base"]


def revoke(db, gid, by=None, note=None):
    r = row(db, gid)
    if not r:
        return False
    db.q("DELETE FROM subs WHERE guild_id=?", int(gid))
    log(db, gid, r["tier"], 0, "revoke", r["source"], by, note)
    return True


def history(db, gid, limit=20):
    return db.all("SELECT * FROM sub_log WHERE guild_id=? ORDER BY id DESC LIMIT ?", int(gid), limit)


def expiring(db, at=None):
    """Подписки, у которых до конца ≤ WARN_DAYS (и ещё не кончились) — для напоминаний."""
    at = at or now()
    return db.all("SELECT * FROM subs WHERE until>0 AND until>? AND until<=?", at, at + WARN_DAYS * DAY)


def ended(db, at=None):
    """Кончившиеся (с учётом льготы) — откатить на бесплатный."""
    at = at or now()
    return [r for r in db.all("SELECT * FROM subs WHERE until>0 AND until<=?", at)
            if at >= r["until"] + (GRACE_DAYS * DAY if r["source"] == "pay" else 0)]


def ever_paid(db, gid):
    return bool(db.one("SELECT 1 FROM payments WHERE guild_id=? AND status='paid' LIMIT 1", int(gid)))


# ---------- промокоды ----------
ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без 0/O/1/I


def gen_code(prefix=""):
    body = "".join(secrets.choice(ALPHA) for _ in range(8))
    p = norm_code(prefix)[:12]
    return f"{p}-{body[:4]}-{body[4:]}" if p else f"{body[:4]}-{body[4:]}"


def norm_code(code):
    return "".join(ch for ch in str(code or "").upper().strip() if ch.isalnum() or ch == "-")[:40]


def create_promo(db, code, kind, value, *, currency=None, tier=None, min_months=0, max_uses=0, per_guild=True,
                 starts=0, expires=0, first_only=False, only_guild=None, note=None, by=None):
    code = norm_code(code) or gen_code()
    if kind not in KINDS:
        raise ValueError("Неизвестный тип промокода")
    value = float(value or 0)
    if kind == "percent" and not 0 < value <= 100:
        raise ValueError("Скидка — от 1 до 100 %")
    if kind == "fixed" and (value <= 0 or currency not in CURRENCIES):
        raise ValueError("Скидка суммой — нужна сумма и валюта")
    if kind == "bonus" and value <= 0:
        raise ValueError("Бонус — сколько дней добавить")
    if kind == "days":
        if tier not in PAID:
            raise ValueError("Подарочный код — укажи тариф")
        if value < 0:
            raise ValueError("Дней не может быть меньше нуля")
        if value != int(value):
            raise ValueError("Подарок — целое число дней")
    if tier and tier not in PAID:
        tier = None
    if db.one("SELECT 1 FROM promos WHERE code=?", code):
        raise ValueError(f"Код {code} уже есть")
    db.q("INSERT INTO promos(code, kind, value, currency, tier, min_months, max_uses, per_guild, starts, expires, "
         "first_only, only_guild, note, active, created_by, created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
         code, kind, value, currency if kind == "fixed" else None, tier, max(0, int(min_months or 0)),
         max(0, int(max_uses or 0)), 1 if per_guild else 0, int(starts or 0), int(expires or 0),
         1 if first_only else 0, int(only_guild) if only_guild else None, (note or "")[:200], by, now())
    return code


def promo(db, code):
    return db.one("SELECT * FROM promos WHERE code=?", norm_code(code))


def uses(db, code):
    return db.one("SELECT COUNT(*) n FROM promo_uses WHERE code=?", norm_code(code))["n"]


def set_active(db, code, on):
    db.q("UPDATE promos SET active=? WHERE code=?", 1 if on else 0, norm_code(code))


def delete_promo(db, code):
    if uses(db, code):
        set_active(db, code, False)  # использованный — только выключаем (история оплат ссылается на него)
        return False
    db.q("DELETE FROM promos WHERE code=?", norm_code(code))
    return True


def promo_text(p):
    v = p["value"]
    if p["kind"] == "percent":
        what = f"−{int(v) if v == int(v) else v}%"
    elif p["kind"] == "fixed":
        what = f"−{fmt_money(v, p['currency'])}"
    elif p["kind"] == "bonus":
        what = f"+{int(v)} дн. к оплате"
    else:
        what = f"{tier_name(p['tier'])} на {int(v)} дн." if v else f"{tier_name(p['tier'])} навсегда"
    return what


def check_promo(db, code, gid, tier=None, months=None, purpose="pay", at=None):
    """(promo, None) — годится; (None, причина) — нет. purpose: pay — к оплате, gift — активировать подарок."""
    at = at or now()
    p = promo(db, code)
    if not p or not p["active"]:
        return None, "Такого промокода нет или он выключен"
    if p["starts"] and at < p["starts"]:
        return None, "Промокод ещё не начал действовать"
    if p["expires"] and at >= p["expires"]:
        return None, "Срок промокода кончился"
    if p["only_guild"] and int(p["only_guild"]) != int(gid):
        return None, "Этот промокод выдан другой семье"
    if p["max_uses"] and uses(db, p["code"]) >= p["max_uses"]:
        return None, "Промокод уже использовали максимальное число раз"
    if p["per_guild"] and db.one("SELECT 1 FROM promo_uses WHERE code=? AND guild_id=?", p["code"], int(gid)):
        return None, "Ваша семья уже использовала этот промокод"
    if p["first_only"] and ever_paid(db, gid):
        return None, "Промокод только для первой оплаты"
    if purpose == "gift":
        if p["kind"] != "days":
            return None, "Это код на скидку — введи его при оплате"
        why = in_the_way(db, gid, p["tier"], at)
        return (None, f"{why}. Код не потрачен") if why else (p, None)
    if p["kind"] == "days":
        return None, "Это подарочный код — активируй его кнопкой «Активировать»"
    if p["tier"] and tier and p["tier"] != tier:
        return None, f"Промокод только для тарифа {tier_name(p['tier'])}"
    if p["min_months"] and months and months < p["min_months"]:
        return None, f"Промокод — при оплате от {p['min_months']} мес."
    return p, None


def quote(db, gid, tier, months, cur, code=None, at=None):
    """Расчёт оплаты: {base, discount, total, bonus_days, days, promo, error}."""
    base = price(db, tier, months, cur)
    res = {"tier": tier, "months": months, "currency": cur, "base": base, "discount": 0.0, "total": base,
           "bonus_days": 0, "days": months * 30, "promo": None, "error": None}
    if base <= 0:
        res["error"] = f"{tier_name(tier)} в {cur} сейчас не продаётся"
        return res
    res["error"] = in_the_way(db, gid, tier, at)
    if res["error"]:
        return res
    if not code:
        return res
    p, err = check_promo(db, code, gid, tier, months, "pay", at)
    if err:
        res["error"] = err
        return res
    res["promo"] = p["code"]
    if p["kind"] == "percent":
        res["discount"] = base * p["value"] / 100
    elif p["kind"] == "fixed":
        res["discount"] = p["value"] if p["currency"] == cur else 0.0
        if not res["discount"]:
            res["error"] = f"Скидка этого кода — в {p['currency']}"
            res["promo"] = None
    elif p["kind"] == "bonus":
        res["bonus_days"] = int(p["value"])
    res["discount"] = min(base, round(res["discount"], 2))
    res["total"] = round(base - res["discount"], 2) if cur != "RUB" else float(int(base - res["discount"] + 0.5))
    res["days"] += res["bonus_days"]
    return res


def use_promo(db, code, gid, uid=None, payment_id=None):
    db.q("INSERT INTO promo_uses(code, guild_id, user_id, payment_id, ts) VALUES(?,?,?,?,?)",
         norm_code(code), int(gid), uid, payment_id, now())


def redeem_gift(db, code, gid, uid=None, at=None):
    """Активировать подарочный код. → (until, None) или (None, причина)."""
    p, err = check_promo(db, code, gid, purpose="gift", at=at)
    if err:
        return None, err
    with db.tx():  # тариф и отметка о коде — вместе
        until = grant(db, gid, p["tier"], int(p["value"]), "code", uid, f"код {p['code']}", at)
        use_promo(db, p["code"], gid, uid)
    return until, None


# ---------- оплаты ----------
def apply_payment(db, provider, ext_id, gid, tier, months, amount, currency, uid=None, promo_code=None, days=None,
                  at=None, test=False):
    """Зачислить оплату (вебхук или вручную). Повтор того же (provider, ext_id) → None (ничего не делаем).
    Оплата, промокод и подписка — одной записью: сбой посередине не оставит деньги без тарифа. test — тестовые деньги:
    в выручку не идут. Возвращает дату конца подписки."""
    if tier not in PAID:
        raise ValueError("tier")
    ext_id = str(ext_id)[:120]
    if db.one("SELECT 1 FROM payments WHERE provider=? AND ext_id=?", provider, ext_id):
        return None
    with db.tx():
        cur = db.q("INSERT INTO payments(provider, ext_id, guild_id, user_id, tier, months, amount, currency, promo, "
                   "status, ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)", provider, ext_id, int(gid), uid, tier,
                   int(months or 0), float(amount or 0), currency, norm_code(promo_code) or None,
                   "test" if test else "paid", at or now())
        if promo_code:
            use_promo(db, promo_code, gid, uid, cur.lastrowid)
        src = "pay" if provider != "manual" else "manual"
        return grant(db, gid, tier, days if days is not None else int(months) * 30, src, uid,
                     f"{'тестовая ' if test else ''}оплата {fmt_money(amount, currency)} ({provider})", at, keep=True)


def revenue(db, since=0):
    """{валюта: (сумма, число оплат)} с момента since."""
    out = {}
    for r in db.all("SELECT currency, SUM(amount) s, COUNT(*) n FROM payments WHERE status='paid' AND ts>=? "
                    "GROUP BY currency", since):
        out[r["currency"]] = (r["s"] or 0, r["n"])
    return out
