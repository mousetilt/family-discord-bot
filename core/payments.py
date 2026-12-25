# -*- coding: utf-8 -*-
"""Онлайн-оплата подписок. Заказ (`pay_orders`) фиксирует расчёт из billing.quote — сумму, срок, промокод — до оплаты;
провайдер выставляет счёт на ЭТУ сумму. Оплату бот НЕ принимает на веру из входящих запросов: цикл
(`Billing.pay_loop`, раз в минуту) и возврат со страницы оплаты сами спрашивают у провайдера статус по своему
ключу → `settle` → billing.apply_payment (повтор не засчитается: payments UNIQUE провайдер+id).

Провайдеры (ключи вводит владелец бота на /admin/billing, хранятся зашифрованными в settings, в копии базы не уходят):
  cryptopay — счета @CryptoBot (Crypto Pay API): крипта, платит кто угодно, в т.ч. из России; цена в ₽ или €.
  polar     — Polar.sh (продавец от своего имени, сам платит налоги ЕС): карты; покупатели из России не могут.
Новый провайдер — класс с name/title/currencies, `create(order, ctx)` → (ext_id, url), `check(ext_id)` →
{"status": paid|open|expired|failed, "amount": float|None, "currency": str|None} и `probe()` → None или ошибка.
Ключ больше не подходит — `KeyRefused`. По желанию — `check_many([ext_id…])` → {ext_id: ответ check}.

Тестовый режим (`conf["test"]`, `pay_orders.test`) — ненастоящие деньги: способ виден только владельцу бота на главном
сервере, другой семье такая оплата тариф не даст и в выручку не попадёт."""
import asyncio
import json
import time

import aiohttp

from core import billing as B
from core import secret

# открытый заказ закрывает только ответ сервиса: первые сутки спрашиваем каждую минуту, потом раз в час (бот мог лежать,
# когда семья заплатила), через месяц перестаём — столько счета не живут
ORDER_TTL, ORDER_SLOW, ORDER_KEEP = 24 * 3600, 3600, 30 * 86400
REUSE_SEC, MAX_OPEN = 50 * 60, 3  # счёт у сервиса живёт час: тот же заказ — та же ссылка; неоплаченных на семью — не больше
INVOICE_LIFE = 65 * 60  # столько счёт, о котором сервис не спросить (ключи удалены, другой режим), держит промокод
SCHEMA = """CREATE TABLE IF NOT EXISTS pay_orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER, tier TEXT, months INTEGER,
    days INTEGER, currency TEXT, amount REAL, promo TEXT, provider TEXT, ext_id TEXT, url TEXT,
    status TEXT DEFAULT 'new', created INTEGER, checked INTEGER);"""


def ensure(db):
    db.c.executescript(SCHEMA)
    have = {r["name"] for r in db.c.execute("PRAGMA table_info(pay_orders)")}
    for col, typ in (("test", "INTEGER"), ("got", "REAL"), ("got_cur", "TEXT"), ("told", "INTEGER")):
        if col not in have:
            db.c.execute(f"ALTER TABLE pay_orders ADD COLUMN {col} {typ}")
    db.c.commit()


# ---------- ключи провайдеров ----------
def conf(db, name):
    raw = db.get(f"bill:{name}")
    if not raw:
        return {}
    try:
        return json.loads(secret.decrypt(raw) or "{}")
    except Exception:  # noqa: BLE001 — сменился ключ шифрования на хосте → ввести заново
        return {}


def set_conf(db, name, data):
    if data:
        db.set(f"bill:{name}", secret.encrypt(json.dumps(data)))
    else:
        db.q("DELETE FROM settings WHERE key=?", f"bill:{name}")


def enabled(db, name):
    return db.get(f"bill:{name}:on") == "1" and bool(conf(db, name))


def is_test(db, name):
    return bool(conf(db, name).get("test"))


# ---------- заказы ----------
def create_order(db, gid, uid, quote, provider):
    cur = db.q("INSERT INTO pay_orders(guild_id, user_id, tier, months, days, currency, amount, promo, provider, "
               "status, created, test) VALUES(?,?,?,?,?,?,?,?,?,'new',?,?)", int(gid), uid, quote["tier"], quote["months"],
               quote["days"], quote["currency"], quote["total"], quote["promo"], provider, int(time.time()),
               1 if is_test(db, provider) else 0)
    return db.one("SELECT * FROM pay_orders WHERE id=?", cur.lastrowid)


def same_order(db, gid, quote, provider):
    """Уже выставленный и ещё живой счёт на то же самое — чтобы не плодить новые на каждое нажатие."""
    return db.one("SELECT * FROM pay_orders WHERE guild_id=? AND status='open' AND url IS NOT NULL AND created>? AND tier=? "
                  "AND months=? AND days=? AND currency=? AND amount=? AND promo IS ? AND provider=? AND test=? "
                  "ORDER BY id DESC", int(gid), int(time.time()) - REUSE_SEC, quote["tier"], quote["months"],
                  quote["days"], quote["currency"], quote["total"], quote["promo"], provider,
                  1 if is_test(db, provider) else 0)


def promo_busy(db, gid, code):
    """Скидка уже стоит в выставленном и ещё не оплаченном счёте: одноразовый код во второй раз не даём. → причина или None."""
    p = B.promo(db, code) if code else None
    if not p:
        return None
    t = int(time.time())
    held = [o for o in db.all(
        "SELECT o.*, p.first_only FROM pay_orders o JOIN promos p ON p.code=o.promo WHERE (o.status='open' AND o.created>?) "
        "OR (o.status='new' AND o.created>?)", t - ORDER_TTL, t - 600)
        if o["status"] == "new" or o["created"] > t - INVOICE_LIFE or _askable(db, o)]
    mine = [o for o in held if o["guild_id"] == int(gid)]
    if p["per_guild"] and any(o["promo"] == p["code"] for o in mine) or p["first_only"] and any(o["first_only"] for o in mine):
        return ("Скидка уже стоит в счёте, который ваша семья ещё не оплатила. Оплати его (те же тариф, срок и способ оплаты) или "
                "подожди около часа, пока он истечёт")
    if p["max_uses"] and B.uses(db, p["code"]) + sum(o["promo"] == p["code"] for o in held) >= p["max_uses"]:
        return "Последнее использование промокода сейчас в чужом неоплаченном счёте. Попробуй через час"
    return None


def too_many(db, gid):
    return db.one("SELECT COUNT(*) n FROM pay_orders WHERE guild_id=? AND status IN ('new','open') AND created>?",
                  int(gid), int(time.time()) - REUSE_SEC)["n"] >= MAX_OPEN


def order(db, oid):
    return db.one("SELECT * FROM pay_orders WHERE id=?", int(oid))


def open_orders(db, at=None, waiting=False):
    """Кого пора спросить у сервиса; waiting — все, кто ещё ждёт оплаты."""
    at = at or int(time.time())
    if waiting:
        return db.all("SELECT * FROM pay_orders WHERE status='open' AND created>?", at - ORDER_KEEP)
    return db.all("SELECT * FROM pay_orders WHERE status='open' AND created>? AND (created>? OR COALESCE(checked,0)<=?)",
                  at - ORDER_KEEP, at - ORDER_TTL, at - ORDER_SLOW)


def settle(db, o, res, home=None):
    """Итог проверки у провайдера → заказ. Вернёт дату конца подписки, если оплата зачислена сейчас.
    home — ID главного сервера: оплата тестовыми деньгами даёт тариф только ему."""
    st = res.get("status")
    db.q("UPDATE pay_orders SET checked=? WHERE id=?", int(time.time()), o["id"])
    if st in ("expired", "failed"):
        db.q("UPDATE pay_orders SET status=? WHERE id=? AND status='open'", st, o["id"])
        return None
    if st != "paid":
        return None
    if paid_by_hand(db, o):
        # эту оплату, похоже, уже зачислили вручную: второй раз сами не выдаём — решает владелец бота
        db.q("UPDATE pay_orders SET status='byhand' WHERE id=? AND status='open'", o["id"])
        return None
    amount = res.get("amount")
    cur = (res.get("currency") or o["currency"] or "").upper()
    if cur != o["currency"] or (amount is not None and float(amount) + 0.009 < float(o["amount"])):
        # заплатили не ту сумму — владельцу уйдёт ЛС (Billing.pay_loop), зачесть можно на /admin/billing
        db.q("UPDATE pay_orders SET status='mismatch', got=?, got_cur=? WHERE id=? AND status='open'", amount, cur, o["id"])
        return None
    test = is_test(db, o["provider"]) if o["test"] is None else bool(o["test"])
    if test and int(o["guild_id"]) != int(home or 0):
        db.q("UPDATE pay_orders SET status='test' WHERE id=?", o["id"])
        return None
    return credit(db, o, float(amount if amount is not None else o["amount"]), o["currency"], test)


def paid_by_hand(db, o):
    """Есть ручная оплата того же тарифа этой семьи, отмеченная позже, чем выставлен счёт."""
    return db.one("SELECT 1 FROM payments WHERE provider='manual' AND guild_id=? AND tier=? AND ts>=?",
                  o["guild_id"], o["tier"], o["created"]) is not None


def close_by_hand(db, gid, tier, months):
    """Владелец отметил оплату вручную: неоплаченные счета семьи на то же самое, о которых сервис уже не спросить, закрываем.
    → (сколько закрыли, сколько ещё проверяем). Живой счёт семья ещё может оплатить: settle второй раз не зачислит и сообщит
    владельцу. told=1 — о закрытых скажет сама форма, отдельное письмо не нужно."""
    rows = db.all("SELECT * FROM pay_orders WHERE guild_id=? AND tier=? AND months=? AND status='open'", int(gid), tier, int(months))
    gone = [o for o in rows if not _askable(db, o) or o["created"] <= time.time() - ORDER_KEEP]  # старше месяца — уже не спрашиваем
    closed = sum(db.q("UPDATE pay_orders SET status='byhand', told=1 WHERE id=? AND status='open'", o["id"]).rowcount for o in gone)
    fresh = time.time() - ORDER_TTL
    return closed, sum(o["created"] > fresh for o in rows if o not in gone)


def by_owner(o, at=None):
    """Можно ли владельцу бота самому зачесть этот заказ («Зачесть» на /admin/billing)."""
    return o["status"] in ("mismatch", "byhand") or o["status"] == "open" and o["created"] <= (at or time.time()) - ORDER_TTL


def credit(db, o, amount, cur, test=False):
    """Заказ оплачен → тариф. Отметка заказа, платёж, промокод и подписка — одной записью: либо всё, либо ничего
    (тогда заказ остался открытым и проверится снова)."""
    with db.tx():
        db.q("UPDATE pay_orders SET status='paid' WHERE id=?", o["id"])
        return B.apply_payment(db, o["provider"], o["ext_id"], o["guild_id"], o["tier"], o["months"], amount, cur,
                               o["user_id"], o["promo"], o["days"], test=test)


# ---------- провайдеры ----------
async def _req(method, url, headers, **kw):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        async with s.request(method, url, headers=headers, **kw) as r:
            text = await r.text()
            try:
                data = json.loads(text) if text else {}
            except ValueError:
                data = {"raw": text[:200]}
            return r.status, data


class PayError(Exception):
    pass


class KeyRefused(PayError):
    """Сервис больше не принимает наш ключ — оплаты не проверяются, владельцу надо сказать."""


class CryptoPay:
    name, title, icon = "cryptopay", "Криптой (@CryptoBot)", "🪙"
    currencies = ("RUB", "EUR")
    fields = (("token", "API-токен приложения (@CryptoBot → Crypto Pay → Мои приложения)"),)

    def __init__(self, c):
        self.token = c.get("token", "")
        self.base = "https://testnet-pay.crypt.bot/api/" if c.get("test") else "https://pay.crypt.bot/api/"

    async def call(self, method, payload=None):
        st, data = await _req("POST", self.base + method, {"Crypto-Pay-API-Token": self.token}, json=payload or {})
        if not data.get("ok"):
            err = data.get("error") or data.get("raw") or st
            raise (KeyRefused if st in (401, 403) else PayError)(f"Crypto Pay {method}: {str(err)[:150]}")
        return data.get("result")

    async def probe(self):
        try:
            me = await self.call("getMe")
            return None if me else "пустой ответ"
        except Exception as e:  # noqa: BLE001
            return str(e)[:200]

    async def create(self, o, ctx):
        res = await self.call("createInvoice", {
            "currency_type": "fiat", "fiat": o["currency"], "amount": f"{float(o['amount']):.2f}",
            "description": ctx["description"][:1000], "payload": str(o["id"]), "expires_in": 3600,
            "paid_btn_name": "callback", "paid_btn_url": ctx["return_url"], "allow_anonymous": True})
        url = res.get("bot_invoice_url") or res.get("pay_url") or res.get("web_app_invoice_url")
        if not url:
            raise PayError("Crypto Pay не вернул ссылку на оплату")
        return str(res["invoice_id"]), url

    async def check(self, ext_id):
        return (await self.check_many([ext_id])).get(str(ext_id), {"status": "open"})

    async def check_many(self, ids):
        res = await self.call("getInvoices", {"invoice_ids": ",".join(map(str, ids)), "count": len(ids)})
        return {str(i.get("invoice_id") or ids[0]): self.parse(i) for i in (res or {}).get("items") or []}

    @staticmethod
    def parse(inv):
        st = {"paid": "paid", "expired": "expired", "active": "open"}.get(inv.get("status"), "open")
        amount = inv.get("amount") if inv.get("currency_type") == "fiat" else None
        return {"status": st, "amount": float(amount) if amount else None, "currency": inv.get("fiat")}


class Polar:
    name, title, icon = "polar", "Картой (Polar)", "💳"
    currencies = ("EUR",)
    fields = (("token", "Organization Access Token (Settings → Developers)"),
              ("product", "ID товара с ценой «Pay what you want» в евро"))

    def __init__(self, c):
        self.token, self.product = c.get("token", ""), c.get("product", "")
        self.base = "https://sandbox-api.polar.sh/v1/" if c.get("test") else "https://api.polar.sh/v1/"

    def headers(self):
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}

    async def probe(self):
        st, data = await _req("GET", self.base + f"products/{self.product}", self.headers())
        if st != 200:
            return f"Polar: {st} {str(data.get('detail') or data)[:150]}"
        return None

    async def create(self, o, ctx):
        cents = int(round(float(o["amount"]) * 100))
        body = {"products": [self.product], "metadata": {"order": str(o["id"]), "guild": str(o["guild_id"])},
                "success_url": ctx["return_url"]}
        # разовая твёрдая цена: сумму на странице оплаты не поменять. Не примет — как раньше, «сколько хочешь»
        st, data = await _req("POST", self.base + "checkouts/", self.headers(), json={**body, "prices": {
            self.product: [{"amount_type": "fixed", "price_amount": cents, "price_currency": o["currency"].lower()}]}})
        if st in (400, 422):
            st, data = await _req("POST", self.base + "checkouts/", self.headers(), json={**body, "amount": cents})
        if st not in (200, 201) or not data.get("url"):
            raise PayError(f"Polar: {st} {str(data.get('detail') or data)[:150]}")
        return str(data["id"]), data["url"]

    async def check(self, ext_id):
        st, data = await _req("GET", self.base + f"checkouts/{ext_id}", self.headers())
        if st in (401, 403):
            raise KeyRefused(f"Polar: {st} — ключ не подходит")
        if st != 200:
            return {"status": "open"}
        s = data.get("status")
        amount = data.get("amount")
        return {"status": {"succeeded": "paid", "expired": "expired", "failed": "failed"}.get(s, "open"),
                "amount": amount / 100 if isinstance(amount, (int, float)) else None,
                "currency": data.get("currency")}


PROVIDERS = {p.name: p for p in (CryptoPay, Polar)}


def provider(db, name):
    cls = PROVIDERS.get(name)
    return cls(conf(db, name)) if cls and enabled(db, name) else None


def checker(db, name):
    """Для проверки уже выставленных счетов: «Выключить» запрещает новые заказы, а оплаченные надо зачислить."""
    cls, c = PROVIDERS.get(name), conf(db, name)
    return cls(c) if cls and c else None


def available(db, currency=None, test=False):
    """Включённые провайдеры (для кнопок «Оплатить»). test — нужны те, что в тестовом режиме (иначе их не показываем)."""
    return [p for n, p in PROVIDERS.items() if enabled(db, n) and (currency is None or currency in p.currencies)
            and is_test(db, n) == test]


def _askable(db, o):
    """Спрашивать сервис об этом заказе есть смысл: ключ есть и в том же режиме, в каком выставляли счёт."""
    return o["ext_id"] and conf(db, o["provider"]) and (o["test"] is None or bool(o["test"]) == is_test(db, o["provider"]))


async def check_order(db, o, home=None):
    p = checker(db, o["provider"])
    if not p or not _askable(db, o):
        return None
    return settle(db, o, await p.check(o["ext_id"]), home)


async def check_all(db, orders):
    """Ответы сервисов по всем открытым заказам: [(заказ, ответ или исключение)]. Списком, если сервис умеет, иначе по 5 сразу."""
    out, gate = [], asyncio.Semaphore(5)

    async def one(p, o):
        async with gate:
            try:
                return o, await p.check(o["ext_id"])
            except Exception as e:  # noqa: BLE001 — разберёт цикл
                return o, e
    for name in {o["provider"] for o in orders}:
        p = checker(db, name)
        mine = [o for o in orders if o["provider"] == name and _askable(db, o)]
        if not p or not mine:
            continue
        if not hasattr(p, "check_many"):
            out += await asyncio.gather(*(one(p, o) for o in mine))
            continue
        for i in range(0, len(mine), 100):
            part = mine[i:i + 100]
            try:
                res = await p.check_many([o["ext_id"] for o in part])
            except Exception as e:  # noqa: BLE001
                out += [(o, e) for o in part]
            else:
                out += [(o, res.get(str(o["ext_id"]), {"status": "open"})) for o in part]
    return out
