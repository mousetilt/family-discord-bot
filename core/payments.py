# -*- coding: utf-8 -*-
"""Онлайн-оплата подписок. Заказ (`pay_orders`) фиксирует расчёт из billing.quote — сумму, срок, промокод — до оплаты;
провайдер выставляет счёт на ЭТУ сумму. Оплату бот НЕ принимает на веру из входящих запросов: цикл
(`Billing.pay_loop`, раз в минуту) и возврат со страницы оплаты сами спрашивают у провайдера статус по своему
ключу → `settle` → billing.apply_payment (повтор не засчитается: payments UNIQUE провайдер+id).

Провайдеры (ключи вводит владелец бота на /admin/billing, хранятся зашифрованными в settings, в копии базы не уходят):
  cryptopay — счета @CryptoBot (Crypto Pay API): крипта, платит кто угодно, в т.ч. из России; цена в ₽ или €.
  polar     — Polar.sh (продавец от своего имени, сам платит налоги ЕС): карты; покупатели из России не могут.
Новый провайдер — класс с name/title/currencies, `create(order, ctx)` → (ext_id, url), `check(ext_id)` →
{"status": paid|open|expired|failed, "amount": float|None, "currency": str|None} и `probe()` → None или ошибка."""
import json
import time

import aiohttp

from core import billing as B
from core import secret

ORDER_TTL = 24 * 3600  # открытый заказ проверяем сутки
SCHEMA = """CREATE TABLE IF NOT EXISTS pay_orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER, tier TEXT, months INTEGER,
    days INTEGER, currency TEXT, amount REAL, promo TEXT, provider TEXT, ext_id TEXT, url TEXT,
    status TEXT DEFAULT 'new', created INTEGER, checked INTEGER);"""


def ensure(db):
    db.c.executescript(SCHEMA)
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


# ---------- заказы ----------
def create_order(db, gid, uid, quote, provider):
    cur = db.q("INSERT INTO pay_orders(guild_id, user_id, tier, months, days, currency, amount, promo, provider, "
               "status, created) VALUES(?,?,?,?,?,?,?,?,?,'new',?)", int(gid), uid, quote["tier"], quote["months"],
               quote["days"], quote["currency"], quote["total"], quote["promo"], provider, int(time.time()))
    return db.one("SELECT * FROM pay_orders WHERE id=?", cur.lastrowid)


def order(db, oid):
    return db.one("SELECT * FROM pay_orders WHERE id=?", int(oid))


def open_orders(db, at=None):
    at = at or int(time.time())
    return db.all("SELECT * FROM pay_orders WHERE status='open' AND created>?", at - ORDER_TTL)


def settle(db, o, res):
    """Итог проверки у провайдера → заказ. Вернёт дату конца подписки, если оплата зачислена сейчас."""
    st = res.get("status")
    db.q("UPDATE pay_orders SET checked=? WHERE id=?", int(time.time()), o["id"])
    if st in ("expired", "failed"):
        db.q("UPDATE pay_orders SET status=? WHERE id=? AND status='open'", st, o["id"])
        return None
    if st != "paid":
        return None
    amount = res.get("amount")
    cur = (res.get("currency") or o["currency"] or "").upper()
    if cur != o["currency"] or (amount is not None and float(amount) + 0.009 < float(o["amount"])):
        db.q("UPDATE pay_orders SET status='mismatch' WHERE id=?", o["id"])  # заплатили не ту сумму — разберёт владелец
        return None
    db.q("UPDATE pay_orders SET status='paid' WHERE id=?", o["id"])
    return B.apply_payment(db, o["provider"], o["ext_id"], o["guild_id"], o["tier"], o["months"],
                           float(amount if amount is not None else o["amount"]), o["currency"], o["user_id"],
                           o["promo"], o["days"])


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
            raise PayError(f"Crypto Pay {method}: {str(err)[:150]}")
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
        res = await self.call("getInvoices", {"invoice_ids": str(ext_id)})
        items = (res or {}).get("items") or []
        if not items:
            return {"status": "open"}
        inv = items[0]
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
        st, data = await _req("POST", self.base + "checkouts/", self.headers(), json={
            "products": [self.product], "amount": int(round(float(o["amount"]) * 100)),
            "metadata": {"order": str(o["id"]), "guild": str(o["guild_id"])},
            "success_url": ctx["return_url"]})
        if st not in (200, 201) or not data.get("url"):
            raise PayError(f"Polar: {st} {str(data.get('detail') or data)[:150]}")
        return str(data["id"]), data["url"]

    async def check(self, ext_id):
        st, data = await _req("GET", self.base + f"checkouts/{ext_id}", self.headers())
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


def available(db, currency=None):
    """Включённые провайдеры (для кнопок «Оплатить»)."""
    return [p for n, p in PROVIDERS.items() if enabled(db, n) and (currency is None or currency in p.currencies)]


async def check_order(db, o):
    p = provider(db, o["provider"])
    if not p or not o["ext_id"]:
        return None
    return settle(db, o, await p.check(o["ext_id"]))
