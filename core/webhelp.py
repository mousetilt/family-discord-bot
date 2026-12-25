# -*- coding: utf-8 -*-
"""Сайт: вкладка «💬 Помощник» — ИИ-помощник по настройке для семьи (core/helpdesk.py).

Отвечает по базе знаний и ТЕКУЩЕМУ состоянию семьи («Проверка», модули, тариф, ИИ), даёт ссылки на нужные вкладки.
Работает на ИИ семьи (`bot.ai_for`): у Плюс/Про — ИИ хоста, у бесплатных — свои ключи. Не справился — кнопка
«Спросить разработчика» (поддержка). История — последние вопросы семьи (`help:chat`). Подмешивается в Web."""
import hmac
import json
import time
import urllib.parse

from aiohttp import web

from . import helpdesk
from core.webform import form as read_form

KEY = "help:chat"
GAP = 8  # сек между вопросами одной семьи


class HelpPages:
    def t_assistant(self, g, sess):
        from cogs.web import csrf_of, esc
        db = self.bot.db
        chat = json.loads(db.gget(g.id, KEY) or "[]")
        on = getattr(self.bot.ai_for(g), "on", False)
        msgs = []
        for m in chat[-8:]:
            msgs.append(f'<div class="item"><div class="muted small">❓ {esc(m.get("who") or "")}</div>'
                        f'<p style="white-space:pre-wrap"><b>{esc(m["q"])}</b></p>'
                        f'<div>{helpdesk.render(m["a"], g.id)}</div>'
                        + ('<p class="muted small" style="margin-top:8px">Тут нужен человек — <a href="/support">'
                           'спросить разработчика</a>.</p>' if m.get("human") else "") + '</div>')
        hist = (f'<div class="card"><div class="mod-h"><h2>Разговор</h2><form method="post" action="/g/{g.id}/ask">'
                f'<input type="hidden" name="csrf" value="{csrf_of(sess)}"><button class="btn ghost sm" name="do" '
                f'value="clear">🧹 Очистить</button></form></div>{"".join(msgs)}</div>' if msgs else "")
        if not on:
            ask = ('<div class="card"><h2>💬 Помощник</h2><p class="muted">ИИ у семьи выключен. Подключи тариф '
                   f'<a href="/g/{g.id}?tab=plan">Плюс или Про</a> или добавь свой бесплатный ключ во вкладке '
                   f'<a href="/g/{g.id}?tab=ai">«ИИ»</a> — и помощник заработает.</p></div>')
        else:
            ask = (f'<form class="card" method="post" action="/g/{g.id}/ask"><input type="hidden" name="csrf" '
                   f'value="{csrf_of(sess)}"><h2>💬 Помощник по настройке</h2><p class="muted small">Спроси обычными '
                   f'словами: «как сделать, чтобы новички сдавали тест?», «почему Швейцар не отвечает?», «как '
                   f'настроить взносы?». Помощник видит, что сейчас настроено у вашей семьи, и даёт ссылки на нужные '
                   f'вкладки.</p><textarea name="q" maxlength="1500" required style="min-height:90px" '
                   f'placeholder="Твой вопрос…"></textarea><div class="btns"><button class="btn" type="submit">'
                   f'Спросить</button><a class="btn ghost" href="/support">🛟 Разработчику</a></div></form>')
        return ask + hist

    async def h_ask(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        back = f"/g/{g.id}?tab=assistant"
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        db = self.bot.db
        if data.get("do") == "clear":
            db.gdel(g.id, KEY)
            raise web.HTTPFound(back)
        q = str(data.get("q") or "").strip()[:1500]
        if len(q) < 3:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Напиши вопрос"))
        ai = self.bot.ai_for(g)
        if not getattr(ai, "on", False):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("ИИ у семьи выключен — добавь ключ во вкладке «ИИ»"))
        last = str(db.gget(g.id, "help:at") or "")
        if last.isdecimal() and time.time() - int(last) < GAP:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Секунду — помощник ещё думает над прошлым"))
        db.gset(g.id, "help:at", int(time.time()))
        chat = json.loads(db.gget(g.id, KEY) or "[]")
        res = await helpdesk.answer(ai, q, helpdesk.knowledge(self.bot, self.command_list(), q),
                                    helpdesk.family_state(self.bot, g), [(m["q"], m["a"]) for m in chat])
        if not res:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("ИИ не ответил — попробуй через минуту"))
        chat = (chat + [{"q": q, "a": res["answer"], "human": res["human"], "who": sess.get("n") or ""}])[-12:]
        db.gset(g.id, KEY, json.dumps(chat, ensure_ascii=False))
        raise web.HTTPFound(back)
