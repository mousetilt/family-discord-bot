# -*- coding: utf-8 -*-
"""Сайт: «🛡 Подтвердить Discord» — кандидат САМ (по желанию) разрешает Discord показать боту список своих серверов, бот сверяет его
с плохими серверами семьи (core/sensor) и пишет итог в карточку заявки. Официальный OAuth2, scope `identify guilds`.

Храним только итог: сколько серверов проверено и какие совпали со списком. Сам список не сохраняем и никому не показываем.
Ссылка личная (подписана, привязана к заявке и человеку): чужим аккаунтом её не закрыть. Входа на сайт она не даёт."""
import hmac
import json
import logging
import secrets as pysecrets
import time
import urllib.parse

from aiohttp import web

from . import sensor

log = logging.getLogger("family-bot.webverify")

DAYS = 7
COOKIE_V = "shv_verify"
PREFIX = "v."  # state, начинающийся так, — проверка заявки, а не вход на сайт
OPEN = ("verify", "new", "taken", "interview")  # verify — заявка ждёт этого шага (sensor:must)


class VerifyPages:
    def verify_link(self, app):
        """Личная ссылка кандидату или None, если вход через Discord у бота не настроен."""
        from cogs.web import sign
        if not self.client_secret() or not self.bot.application_id:
            return None
        return f"{self.base_url()}/verify/" + sign({"k": "v", "i": app["id"], "u": app["user_id"], "g": app["guild_id"],
                                                    "e": int(time.time()) + DAYS * 86400})

    def verify_app(self, token):
        """Токен → (сервер, заявка) или None: подпись, срок, заявка ещё открыта, проверка включена."""
        from cogs.web import unsign
        d = unsign(token)
        if not d or d.get("k") != "v":
            return None
        g = next((x for x in self.bot.home_guilds if x.id == d["g"]), None)
        if not d["i"]:  # проверка без заявки (/пробить)
            r = sensor.probe_row(self.bot.db, d["g"], d["u"])
            if not g or not r or r["ts"] < time.time() - DAYS * 86400 or not self.bot.feature(g, sensor.FEATURE):
                return None
            return g, {"id": 0, "guild_id": g.id, "user_id": d["u"], "status": "probe"}
        a = self.bot.db.one("SELECT * FROM applications WHERE id=? AND guild_id=? AND user_id=?", d["i"], d["g"], d["u"])
        if not a or not g or a["status"] not in OPEN or not self.bot.feature(g, sensor.FEATURE):
            return None
        return g, a

    def verify_page(self, title, inner, status=200):
        from cogs.web import page
        return self.html(page(title, f'<div class="card"><h2>{title}</h2>{inner}</div>', bot_name=self.bot_name()), status)

    def verify_stale(self):
        return self.verify_page("Ссылка устарела", '<p class="muted">Заявка уже рассмотрена, или ссылке больше недели. Ничего делать не '
                                                   'нужно.</p>', 400)

    async def h_verify(self, request):
        from cogs.web import esc
        hit = self.verify_app(request.match_info["token"])
        if not hit:
            return self.verify_stale()
        g, a = hit
        why = ('Это последний шаг: без него заявка не уйдёт рекрутёрам. Не хочешь или не получается — напиши руководству семьи, могут '
               'пропустить.' if a["status"] == "verify" else 'Это <b>по желанию</b>: можно просто закрыть страницу.')
        what = f'Заявка №{a["id"]} в' if a["id"] else 'Проверка для'
        return self.verify_page("🛡 Подтвердить Discord", (
            f'<p>{what} <b>{esc(g.name)}</b>. {why}</p>'
            '<p>Discord спросит, можно ли показать боту список твоих серверов. Бот сверит его со списком нежелательных серверов '
            'семьи (читы, враждебные семьи).</p><p><b>Что увидит семья:</b> сколько серверов проверено и какие из них совпали со списком. '
            'Остальные серверы бот не показывает и не сохраняет. Пароль, переписка и друзья боту не видны.</p>'
            f'<form method="post"><button class="btn discord" type="submit">Продолжить в Discord</button></form>'))

    async def h_verify_go(self, request):
        token = request.match_info["token"]
        if not self.verify_app(token) or not self.client_secret():
            return self.verify_stale()
        state = PREFIX + pysecrets.token_urlsafe(24)
        q = urllib.parse.urlencode({"client_id": self.bot.application_id, "response_type": "code", "scope": "identify guilds",
                                    "redirect_uri": self.redirect_uri(), "state": state, "prompt": "consent"})
        resp = web.HTTPFound(f"https://discord.com/oauth2/authorize?{q}")
        resp.set_cookie(COOKIE_V, f"{state}~{token}", max_age=900, httponly=True, secure=self.secure(), samesite="Lax")
        raise resp

    async def verify_callback(self, request):
        """Возврат из Discord (state начинается с PREFIX)."""
        state, _, token = request.cookies.get(COOKIE_V, "").partition("~")
        if not state or not hmac.compare_digest(state.encode(), request.query.get("state", "").encode()):
            return self.verify_page("Не получилось", '<p class="muted">Открой ссылку из Discord ещё раз — в том же браузере.</p>', 400)
        hit = self.verify_app(token)
        if not hit:
            return self.verify_stale()
        if not request.query.get("code"):
            return self.verify_page("Хорошо, без проверки", '<p class="muted">Ничего не передано. ' + (
                'Но заявка пока не отправлена: открой ссылку ещё раз или напиши руководству семьи.' if hit[1]["status"] == "verify"
                else 'Это было по желанию, страницу можно закрыть.') + '</p>')
        g, a = hit
        try:
            user, guilds = await self.oauth_user(request.query["code"])
        except Exception as e:  # noqa: BLE001
            log.warning("Проверка заявки: Discord не ответил — %s", str(e)[:200])
            user, guilds = None, None
        if not user or not isinstance(guilds, list):
            return self.verify_page("Discord не ответил", '<p class="muted">Попробуй открыть ссылку ещё раз чуть позже.</p>', 502)
        if int(user["id"]) != a["user_id"]:
            return self.verify_page("Другой аккаунт", '<p class="muted">Заявка подана с другого аккаунта Discord. Войди в браузере в тот, с '
                                                      'которого подавал, и открой ссылку ещё раз.</p>', 403)
        old = a["sensor"] if a["id"] else (sensor.probe_row(self.bot.db, g.id, a["user_id"]) or {"sensor": None})["sensor"]
        bad = sensor.bad_list(self.bot.db, g.id)
        hits = []
        for d in guilds:
            s = {"id": str(d.get("id") or ""), "name": str(d.get("name") or "")[:100]}
            if why := sensor.match(s, bad):
                hits.append([s["name"], why, s["id"]])
        res = json.dumps(sensor.with_past(old, {"t": int(time.time()), "n": len(guilds), "hits": hits[:20], "bad": len(bad)},
                                          {str(d.get("id") or ""): str(d.get("name") or "")[:100] for d in guilds}), ensure_ascii=False)
        if a["id"]:
            self.bot.db.q("UPDATE applications SET sensor=? WHERE id=?", res, a["id"])
        else:
            self.bot.db.q("UPDATE probes SET sensor=? WHERE guild_id=? AND user_id=?", res, g.id, a["user_id"])
            self.bot.spawn(sensor.tell_result(self.bot, g, a["user_id"]), name="probe-result")
        ap = self.bot.get_cog("Applications")
        sent = True
        if a["id"] and a["status"] == "verify":  # говорим «у рекрутёров», только когда карточка и правда ушла
            try:
                sent = bool(ap) and await ap.deliver(g, a["id"]) is not False
            except Exception:  # noqa: BLE001 — итог в базе: verify_watch отправит заявку сам
                log.exception("Заявка №%s: карточка не ушла после проверки", a["id"])
                sent = False
        elif ap and a["id"]:
            self.bot.spawn(ap.redraw(g, a["id"]), name="app-verify")
        tail = ("" if not a["id"] else ", заявка у рекрутёров: ответ придёт в личные сообщения" if sent else
                ". Заявка уйдёт рекрутёрам чуть позже: сейчас канал заявок не ответил. Тебе ничего делать не нужно")
        resp = self.verify_page("✅ Готово", f'<p class="muted">Итог передан{tail}. Страницу можно закрыть.</p>')
        resp.del_cookie(COOKIE_V)
        return resp
