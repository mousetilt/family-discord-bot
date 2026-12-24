# -*- coding: utf-8 -*-
"""Сайт: вкладка «🗣 Характер» — свой характер Швейцара у семьи (core/character.py).

Свой текст · готовые образы (кнопки заполняют поле) · «✨ Сгенерировать» (ИИ семьи пишет характер по описанию —
черновик, сохраняется только кнопкой) · «🧪 Проверить» (пример ответа с этим характером). Доступ — как у остальных
вкладок семьи (владелец сервера / Глава / зам). Подмешивается в Web."""
import hmac
import json
import time
import urllib.parse

from aiohttp import web

from . import character
from core.webform import form as read_form

TRY_MSG = "Швейцар, привет! Как дела в семье?"
AI_GAP = 15  # сек между запросами к ИИ с этой вкладки у одной семьи


class PersonaPages:
    def t_persona(self, g, sess):
        from cogs.web import csrf_of, esc
        db = self.bot.db
        own = character.get(db, g.id)
        draft = json.loads(db.gget(g.id, "persona:draft") or "null") or {}
        text = draft.get("text") or own or character.DEFAULT
        presets = "".join(
            f'<button class="btn ghost sm" type="button" data-p="{esc(k)}">{esc(t)}</button>'
            for k, (t, _x) in character.PRESETS.items())
        pjs = json.dumps({k: x for k, (_t, x) in character.PRESETS.items()}, ensure_ascii=False)
        pjs = pjs.replace("</", "<\\/")
        state = "свой" if own else "стандартный"
        sample = ""
        if draft.get("sample"):
            sample = (f'<div class="card"><h2>🧪 Пример ответа</h2><p class="muted small">На «{esc(draft.get("msg") or TRY_MSG)}»'
                      f'</p><div class="dpv"><div class="dbar"></div><div class="dbody"><div class="dd">'
                      f'{esc(draft["sample"])}</div></div></div></div>')
        note = ('<p class="muted small">⚠️ Это черновик (сгенерирован или проверен) — он ещё НЕ сохранён. Нажми '
                '«💾 Сохранить», чтобы Швейцар заговорил так, или отбрось.</p><div class="btns"><button class="btn ghost sm" '
                'type="submit" form="dropf">🗑 Отбросить черновик</button></div><details class="faq"><summary>Как Швейцар говорит '
                f'сейчас</summary><p style="white-space:pre-wrap">{esc(own or character.DEFAULT)}</p></details>'
                if draft.get("text") else "")
        csrf = csrf_of(sess)
        drop = (f'<form id="dropf" method="post" action="/g/{g.id}/persona_ai"><input type="hidden" name="csrf" value="{csrf}">'
                '<input type="hidden" name="do" value="drop"></form>' if note else "")
        hard = character.hard(db, g.id)
        rules_note = ("⚠️ Включён <b>жёсткий режим</b>: мат, грубость и жёсткий стёб без смягчений, 18+ — только в "
                      "каналах с отметкой 18+." if hard else
                      "Правила безопасности (без травли, угроз, дискриминации, 18+) действуют всегда — характер их не "
                      "отменяет. Снять часть ограничений может владелец сервера — блок «Жёсткий режим» ниже.")
        form = (f'<div class="card"><div class="mod-h"><h2>🗣 Характер Швейцара</h2><span class="pill">{state}</span>'
                f'</div><p class="muted small">Как Швейцар говорит и шутит в чате и голосом у вашей семьи. Пиши обычными '
                f'словами, «ты …». {rules_note} До {character.MAX} знаков.</p>{note}'
                f'<label class="f">Готовые образы — нажми, чтобы подставить</label><div class="btns">{presets}</div>'
                f'<label class="f">Характер</label><textarea name="character" id="chr" class="plain" rows="12" '
                f'maxlength="{character.MAX}">{esc(text)}</textarea><div class="muted small"><span id="chrn"></span> / '
                f'{character.MAX}</div><label class="chk"><input type="checkbox" name="reset" value="1"> вернуть '
                f'стандартный характер</label></div>')
        gen = (f'<form class="card" method="post" action="/g/{g.id}/persona_ai"><input type="hidden" name="csrf" '
               f'value="{csrf}"><input type="hidden" name="do" value="gen"><h2>✨ Сгенерировать ИИ</h2><p class="muted '
               f'small">Опиши, каким должен быть Швейцар, — ИИ семьи напишет характер. Он появится в поле выше как '
               f'черновик: поправь и сохрани.</p><input type="text" name="wish" maxlength="400" placeholder="Например: '
               f'старый мафиози, говорит загадками, обожает итальянскую кухню, добрый к новичкам"><div class="btns">'
               f'<button class="btn" type="submit">✨ Сгенерировать</button></div></form>')
        test = (f'<form class="card" method="post" action="/g/{g.id}/persona_ai" id="tryf"><input type="hidden" '
                f'name="csrf" value="{csrf}"><input type="hidden" name="do" value="try"><input type="hidden" '
                f'name="character" id="chr2"><h2>🧪 Проверить</h2><p class="muted small">Швейцар ответит на сообщение с '
                f'характером из поля выше (без сохранения).</p><input type="text" name="msg" maxlength="300" '
                f'value="{esc(draft.get("msg") or TRY_MSG)}"><div class="btns"><button class="btn ghost" type="submit">'
                f'🧪 Как ответит?</button></div></form>')
        js = ('<script>(function(){var P=' + pjs + ',t=document.getElementById("chr"),n=document.getElementById("chrn");'
              'function c(){n.textContent=t.value.length}t.addEventListener("input",c);c();'
              'document.querySelectorAll("[data-p]").forEach(function(b){b.onclick=function(){t.value=P[b.dataset.p];c()}});'
              'document.getElementById("tryf").addEventListener("submit",function(){'
              'document.getElementById("chr2").value=t.value})})()</script>')
        return self.form(g, sess, "persona", form, "Сохранится сразу — бот подхватит без перезапуска") + gen + test + \
            sample + self.hard_block(g, sess, hard) + drop + js

    def hard_block(self, g, sess, on):
        from cogs.web import csrf_of
        owner = sess.get("u") == getattr(g, "owner_id", None)
        what = ('<ul class="muted small"><li>✅ Станет можно: мат без ограничений, грубость, чёрный юмор, жёсткий стёб и '
                'подколы без смягчений; в каналах Discord с отметкой <b>18+</b> — пошлый юмор и взрослые темы.</li>'
                '<li>⛔ Останется нельзя: реальные угрозы, травля, оскорбления по национальности/расе/религии/полу/'
                'ориентации/болезни, личные данные, сексуальное с несовершеннолетними. Это не снимают и сами ИИ '
                '(Gemini, Groq, Claude) — за такое они блокируют ключ.</li><li>Ответственность за то, что бот говорит '
                'на сервере, — на владельце сервера. По правилам Discord взрослое — только в каналах 18+.</li></ul>')
        if not owner:
            return (f'<div class="card"><div class="mod-h"><h2>🔞 Жёсткий режим</h2><span class="pill">'
                    f'{"включён" if on else "выключен"}</span></div><p class="muted small">Включает и выключает только '
                    f'владелец сервера.</p>{what}</div>')
        if on:
            act = ('<button class="btn ghost" name="hard" value="0">Выключить жёсткий режим</button>')
        else:
            act = ('<label class="chk"><input type="checkbox" name="agree" value="1" required> Я владелец сервера, '
                   'понимаю, что Швейцар станет грубым, и беру ответственность на себя</label><div class="btns">'
                   '<button class="btn" name="hard" value="1">🔞 Включить жёсткий режим</button></div>')
        return (f'<form class="card" method="post" action="/g/{g.id}/persona_hard"><input type="hidden" name="csrf" '
                f'value="{csrf_of(sess)}"><div class="mod-h"><h2>🔞 Жёсткий режим</h2><span class="pill">'
                f'{"включён" if on else "выключен"}</span></div><p class="muted small">Снимает «вежливые» ограничения '
                f'с характера Швейцара — для семей, которым так веселее.</p>{what}{act}</form>')

    async def h_persona_hard(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        back = f"/g/{g.id}?tab=persona"
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        if sess.get("u") != getattr(g, "owner_id", None):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Жёсткий режим меняет только владелец сервера"))
        db = self.bot.db
        if data.get("hard") == "1":
            if data.get("agree") != "1":
                raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Поставь галочку согласия"))
            db.gset(g.id, character.HARD_KEY, "1")
            msg = "Жёсткий режим характера: включён (владелец сервера)"
        else:
            db.gdel(g.id, character.HARD_KEY)
            msg = "Жёсткий режим характера: выключен"
        try:
            await self.announce(g, sess, [msg])
        except Exception:  # noqa: BLE001
            pass
        raise web.HTTPFound(back + "&saved=" + urllib.parse.quote(msg))

    def save_persona(self, g, data):
        out, err = self.keep_persona(g, data)
        if not err:  # не сохранилось — черновик остаётся: в нём то, что человек набрал
            self.bot.db.gdel(g.id, "persona:draft")
        return out, err

    def keep_persona(self, g, data):
        db = self.bot.db
        if data.get("reset") == "1":
            if character.get(db, g.id):
                db.gdel(g.id, character.KEY)
                return ["Характер Швейцара: стандартный"], None
            return [], None
        text = character.clean(data.get("character"))
        if len(text) < 20:
            return [], "Характер слишком короткий — опиши хотя бы парой фраз"
        if text == character.clean(character.DEFAULT):
            if character.get(db, g.id):
                db.gdel(g.id, character.KEY)
                return ["Характер Швейцара: стандартный"], None
            return [], None
        if text == (character.get(db, g.id) or ""):
            return [], None
        db.gset(g.id, character.KEY, text)
        return [f"Характер Швейцара: свой ({len(text)} знаков)"], None

    async def h_persona_ai(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        back = f"/g/{g.id}?tab=persona"
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Форма устарела — обнови страницу"))
        db = self.bot.db
        if data.get("do") == "drop":
            db.gdel(g.id, "persona:draft")
            raise web.HTTPFound(back + "&saved=" + urllib.parse.quote("Черновик отброшен, в поле — сохранённый характер"))
        ai = self.bot.ai_for(g)
        if not getattr(ai, "on", False):
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("ИИ у семьи выключен — добавь ключ во вкладке «ИИ»"))
        last = str(db.gget(g.id, "persona:ai_at") or "")
        if last.isdecimal() and time.time() - int(last) < AI_GAP:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Подожди пару секунд и попробуй снова"))
        db.gset(g.id, "persona:ai_at", int(time.time()))
        draft = json.loads(db.gget(g.id, "persona:draft") or "null") or {}
        try:
            if str(data.get("do")) == "gen":
                wish = str(data.get("wish") or "").strip()[:400]
                if len(wish) < 3:
                    raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Опиши, каким должен быть Швейцар"))
                gen_sys = character.GEN_SYSTEM + (character.GEN_HARD if character.hard(db, g.id) else "")
                text = character.clean(await ai.ask(gen_sys, f"Пожелание владельца: {wish}",
                                                     max_tokens=700))
                if len(text) < 20:
                    raise web.HTTPFound(back + "&err=" + urllib.parse.quote("ИИ ответил пусто — попробуй ещё раз"))
                draft = {"text": text}
                msg = "Черновик характера готов — проверь и сохрани"
            else:
                text = character.clean(data.get("character")) or character.DEFAULT
                q = str(data.get("msg") or TRY_MSG).strip()[:300] or TRY_MSG
                system = self.bot.brand(g, (
                    "Ты «Швейцар» — помощник RP-семьи «Ульяновы» в Discord. Ответь на сообщение 1–3 фразами, "
                    "строго в своём характере. Только текст ответа.\n" + text + "\n" + character.rules(db, g.id)))
                sample = str(await ai.ask(system, f"Сообщение от участника семьи: {q}", max_tokens=200) or "").strip()
                draft = {"text": text, "sample": sample[:600], "msg": q}
                msg = "Вот как ответит Швейцар"
        except web.HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 — лимит/сеть ИИ
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote(f"ИИ не ответил: {str(e)[:120]}"))
        db.gset(g.id, "persona:draft", json.dumps(draft, ensure_ascii=False))
        raise web.HTTPFound(back + "&saved=" + urllib.parse.quote(msg))
