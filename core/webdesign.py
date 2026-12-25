# -*- coding: utf-8 -*-
"""Сайт: вкладка «🎨 Оформление» (`tab=design`) — семья сама меняет вид живых панелей и может заказать дизайн.

Настройки слева, справа просмотр на выдуманных данных (core/design_demo). Правила темы — core/design, картинки — uploads/<семья>/design.
Сохраняем только отличия: у общей темы — от стандартной, у отдельной панели — от общей. Так цвет семьи и общая тема продолжают
действовать там, где их не меняли. Без скриптов работает всё, кроме просмотра на лету.
Варианты от ИИ семьи — core/designai (просьба в фоне, `dz_think`). Свои значки — поле own общей темы: меняются сразу, мимо «Применить».
Заказ: `design_req` (запрос) и `design_msg` (переписка; заготовка — theme JSON {"theme", "panels"}). Отвечает владелец бота на
/admin/design или Claude через /api/v1/design (tools/design.py). Подмешивается в Web."""
import asyncio
import base64
import hmac
import io
import json
import logging
import time
import urllib.parse
from collections import OrderedDict

import discord
from aiohttp import web

from core import appemoji, design, design_demo, designai, imagine, livepanel, newsart, uploads
from core.ai import AIUnavailable
from core.botcore import safe_dm
from core.parse import as_id
from core.webform import form as read_form

log = logging.getLogger("family-bot.webdesign")
SCHEMA = """
CREATE TABLE IF NOT EXISTS design_req(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'new', ts INTEGER NOT NULL, upd INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS design_msg(id INTEGER PRIMARY KEY AUTOINCREMENT, req_id INTEGER NOT NULL, guild_id INTEGER NOT NULL,
    user_id INTEGER, who TEXT NOT NULL, text TEXT, files TEXT, theme TEXT, ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS design_msg_req ON design_msg(req_id);
"""
OPEN_MAX, DAY_MAX, FILES_MAX, TEXT_MAX = 3, 10, 5, 2000  # открытых запросов · сообщений в день · картинок в сообщении · знаков
TALK_DAYS = 60       # столько после закрытия запроса храним картинки из переписки
GAP = 0.4            # просмотр: не чаще двух раз в секунду на человека
JOB_KEEP = 600       # столько помним, чем кончилось рисование
STATUS = {"new": ("🆕 Ждёт дизайнера", "warn"), "draft": ("🎨 Готова заготовка", "ok"), "fix": ("✏️ Правим", "warn"),
          "human": ("💬 Дизайнер ответил", "ok"), "done": ("✅ Готово", "")}
OWN = {"image": "bg", "emblem": "em"}  # поле темы → вид картинки в uploads
SHOW = ("hub_member", "ch_review", "ch_treasury_log")  # на чём показываем заготовку, если она для всех панелей
NAMES = {"strength": "Насколько виден узор", "dark": "Затемнить свой фон", "blur": "Размыть свой фон", "radius": "Скругление плашек",
         "alpha": "Плотность плашек"}
HEADS = {"ornament": "Узор", "font": "Шрифт заголовка", "frame": "Рамка", "crest": "Значок справа сверху", "tile": "Форма значков",
         "fill": "Цвет значков", "glyph": "Рисунок на значках"}
HINT = {"image": "Фон для панели: спокойный, без текста, букв и цифр, без крупных лиц, детали по краям, середина темнее. ",
        "emblem": "Герб для круглого значка: один крупный символ по центру, простой фон, без текста и букв. "}
_seen: OrderedDict = OrderedDict()  # готовые примеры: ключ → JPEG


def ensure(db):
    db.c.executescript(SCHEMA)


def _js(data):
    """JSON внутрь <script>: «<» не должен закрыть тег."""
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def flat(home, accent, *layers):
    """Тема как в форме: без подстройки читаемости, чтобы показать и сохранить ровно то, что выбрали."""
    t = {**{k: v[2] for k, v in design.LIMITS.items()}, **design.FLAGS, "image": "", "emblem": "", "own": {}, **design.default(home, accent)}
    for x in layers:
        t.update(x or {})
    return t


def preset(key, accent, home=False):
    """Поля готового стиля. Пустой ключ — стандартный; чужой ключ — None."""
    if key and key not in design.PRESETS:
        return None
    t = flat(home, accent) if not key else flat(False, accent, design.PRESETS[key][1])
    return {k: t[k] for k in design.LOOK}


def presets(home):
    """(ключ, название) карточек. «Спокойный» у обычной семьи — это и есть стандартный."""
    return [("", "Хохлома" if home else "Стандартный"), *((k, v[0]) for k, v in design.PRESETS.items() if home or k != "clean")]


def taken(data, panel=False, home=False):
    """Поля формы → проверенная тема. Галочку браузер не присылает, когда она снята."""
    raw = {k: data.get(k) for k in (*design.COLORS, *design.CHOICES, *design.LIMITS, "image", "emblem", *design.TEXTS) if data.get(k) is not None}
    return design.clean({**raw, "icons": "1" if data.get("icons") else "0"}, panel, home)


def changed(theme, base):
    return {k: v for k, v in theme.items() if v != base.get(k)}


def used(db, gid):
    """Все картинки, которые ещё нужны: стоят в теме, лежат в истории или в переписке, которая не закрыта давным-давно."""
    texts = [r["value"] for r in db.all("SELECT value FROM guild_settings WHERE guild_id=? AND (key IN (?,?) OR key LIKE ?)", gid, design.BASE,
                                        design.HIST, design.PANEL + "%")]
    for r in db.all("SELECT m.files, m.theme FROM design_msg m JOIN design_req r ON r.id=m.req_id WHERE m.guild_id=? AND (r.status<>'done' OR r.upd>?)",
                    gid, int(time.time()) - TALK_DAYS * 86400):
        texts += [r["files"] or "", r["theme"] or ""]
    return {m[0] for t in texts for m in uploads.DESIGN_RX.finditer(t)}


def keep_seen(key, jpg):
    _seen[key] = jpg
    while len(_seen) > 60:
        _seen.popitem(last=False)
    return jpg


def small(jpg, width=460):
    from PIL import Image
    with Image.open(io.BytesIO(jpg)) as im:
        buf = io.BytesIO()
        im.resize((width, round(im.height * width / im.width)), Image.LANCZOS).save(buf, "JPEG", quality=82)
    return buf.getvalue()


def msk(ts):
    return time.strftime("%d.%m %H:%M", time.gmtime(ts + 10800))


CSS = """<style>.wrap{max-width:1480px}.dz{display:grid;grid-template-columns:minmax(300px,420px) minmax(0,1fr);gap:18px;align-items:start}
.dz .see{position:sticky;top:76px}.dz .see img{display:block;width:100%;border-radius:12px;border:1px solid var(--line);background:var(--panel2);min-height:120px}
.dz .see.wait img{opacity:.75}.dz input[type=range]{width:100%;accent-color:var(--gold)}
.dzp{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-top:10px}
.dzp button{padding:0;border:2px solid var(--line);border-radius:10px;overflow:hidden;background:var(--panel2);color:var(--text);font:inherit;font-size:13px;cursor:pointer;text-align:left}
.dzp button.on,.dzp button:hover{border-color:var(--gold)}.dzp img{display:block;width:100%;aspect-ratio:2/1;object-fit:cover}.dzp span{display:block;padding:5px 9px}
.dzp.idea{grid-template-columns:1fr;margin:8px 0 0}.dzp.idea button{display:grid;grid-template-columns:46% minmax(0,1fr);align-items:center}
.dzp.idea small{display:block;color:var(--muted);margin-top:2px;overflow-wrap:anywhere}#dzil{margin-bottom:18px}#dzis,#dzos{margin-top:8px}
.dzo{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:8px;margin-top:10px}.dzo>div{display:flex;align-items:center;gap:10px;padding:8px;
 border:1px solid var(--line);border-radius:10px;background:var(--panel2);min-width:0}.dzo img{width:44px;height:44px;object-fit:contain;flex:none}
.dzo span{min-width:0;font-size:13px;overflow-wrap:anywhere}.dzo .btn{display:block;margin-top:4px;padding:4px 9px;font-size:12px}
.dzc{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:8px}.dzc label{font-size:12px;color:var(--muted)}.dzc input{height:38px;margin-top:3px}
.dzi{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}.dzi label{cursor:pointer;position:relative}.dzi input{position:absolute;opacity:0}
.dzi img,.dzi b{display:grid;place-items:center;width:92px;height:52px;object-fit:cover;border-radius:8px;border:2px solid var(--line);font-size:12px;font-weight:600;background:var(--panel2)}
.dzi input:checked+img,.dzi input:checked+b{border-color:var(--gold)}.dzi input:focus-visible+img,.dzi input:focus-visible+b{outline:2px solid var(--gold2)}
.dz details{border-top:1px dashed var(--line);padding:12px 0}.dz details>summary{cursor:pointer;font-weight:600}.dz .btn:disabled{opacity:.45;cursor:default}.hid{position:absolute;left:-9999px}
.msgs{display:flex;flex-direction:column;gap:12px;margin:12px 0}.msg{padding:12px 14px;border-radius:12px;background:var(--panel2);max-width:1000px}
.msg.studio{border-left:3px solid var(--gold)}.msg p{margin:4px 0;white-space:pre-wrap;overflow-wrap:anywhere}
.shots{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}.shots img{height:120px;border-radius:8px;border:1px solid var(--line);display:block}
.shots.big{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr))}.shots.big img{height:auto;width:100%}
@media(max-width:860px){.dz{grid-template-columns:minmax(0,1fr)}.dz .see{order:-1;top:0;z-index:5;background:var(--bg);padding:6px 0 8px}.top{position:static!important}
 .dz .see .btns{margin-top:6px;gap:6px}.dz .see .btn{padding:8px;font-size:12.5px;gap:3px}.dz details{scroll-margin-top:300px}}</style>"""

JS = r"""
(function(){
var f=document.getElementById('dz');if(!f||!window.fetch)return;
var D=JSON.parse(document.getElementById('dzd').textContent),img=document.getElementById('dzv'),box=img.parentNode,note=document.getElementById('dzn'),
 show=document.getElementById('dzs'),busy=false,again=false,timer=null,dirty=false,last=null;
function data(){var d=new FormData();Array.prototype.forEach.call(f.elements,function(x){
 if(!x.name||x.type==='file'||x.type==='submit'||x.name==='wish'||(/^(checkbox|radio)$/.test(x.type)&&!x.checked))return;d.append(x.name,x.value)});
 if(show)d.set('show',show.value);return d}
function say(t){note.textContent=t||''}
function draw(){timer=null;if(busy){again=true;return}busy=true;again=false;box.classList.add('wait');
 fetch(D.url+'/preview',{method:'POST',body:data(),credentials:'same-origin',headers:{'X-Design':'1'}}).then(function(r){
  if(r.status===429){again=true;return null}
  if(!r.ok||(r.headers.get('content-type')||'').indexOf('image/')){say('Просмотр не обновился — перезагрузи страницу');return null}return r.blob()})
 .then(function(b){if(!b)return;if(last)URL.revokeObjectURL(last);last=URL.createObjectURL(b);img.src=last;say(dirty?'Это просмотр. В Discord поменяется после «Применить»':'')})
 .catch(function(){say('Нет связи с сайтом')}).then(function(){busy=false;box.classList.remove('wait');if(again)plan(500)})}
function plan(ms){if(timer)return; // тянут ползунок — рисуем по ходу, а не когда отпустят
 timer=setTimeout(draw,ms||250)}
f.addEventListener('input',function(e){if(e.target.type==='file'||e.target===show||e.target.form!==f)return;dirty=true;nums();plan()});
if(show)show.addEventListener('change',function(){plan(1)});
function nums(){f.querySelectorAll('output').forEach(function(o){var x=f.elements[o.getAttribute('data-for')];if(x)o.textContent=x.value})}
function set(t){Object.keys(t).forEach(function(k){var x=f.elements[k];if(!x)return;if(x.type==='checkbox')x.checked=!!t[k];else x.value=t[k]});nums()}
f.addEventListener('click',function(e){var b=e.target.closest('[data-style],[data-icon]');if(!b)return;e.preventDefault();
 if(b.hasAttribute('data-icon'))return icon(b);
 set(D.styles[b.getAttribute('data-style')]);f.querySelectorAll('[data-style]').forEach(function(x){x.classList.toggle('on',x===b)});dirty=true;plan(1)});
var pick=document.getElementById('dzw');if(pick)pick.addEventListener('change',function(){
 if(dirty&&!confirm('Изменения не применены и пропадут. Перейти?')){pick.value=D.panel;return}dirty=false;location.href=D.tab+(pick.value?'&p='+pick.value:'')});
function add(kind,name){var list=f.querySelector('[data-list="'+kind+'"]'),l=document.createElement('label'),r=document.createElement('input'),i=document.createElement('img');
 r.type='radio';r.name=kind;r.value=name;r.checked=true;i.src=D.url+'/file/'+name;i.alt='Своя картинка';l.appendChild(r);l.appendChild(i);
 list.insertBefore(l,list.children[1]||null);if(kind==='emblem')f.elements.crest.value='own';dirty=true;plan(1)}
function poll(job,slow,ok,end){(function wait(n){setTimeout(function(){fetch(D.url+'/job?j='+job,{credentials:'same-origin'}).then(function(r){return r.json()})
 .then(function(k){if(k.err)return end(k.err);if(ok(k))return;if(n>80)return end(slow);wait(n+1)}).catch(function(){n>80?end('Нет связи с сайтом'):wait(n+1)})},2500)})(0)}
function post(d){d.append('csrf',f.elements.csrf.value);return fetch(D.url,{method:'POST',body:d,credentials:'same-origin',headers:{'X-Design':'1'}}).then(function(r){return r.json()})}
var ib=f.querySelector('[data-idea]'),is=document.getElementById('dzis');
function idle(t){ib.disabled=false;is.textContent=t||''}
function think(job){ib.disabled=true;is.textContent='Придумываю, это до минуты. Можно пока менять остальное';
 poll(job,'Придумываю дольше обычного. Обнови страницу позже — варианты появятся здесь',function(k){if(!k.html)return false;
  document.getElementById('dzil').innerHTML=k.html;Object.keys(k.styles).forEach(function(x){D.styles[x]=k.styles[x]});
  idle('Готово. Нажми на вариант — увидишь его в просмотре');return true},idle)}
if(ib){ib.addEventListener('click',function(e){e.preventDefault();var t=document.getElementById('dzt-idea'),d=new FormData();if(!t.value.trim()){t.focus();return}
 d.append('do','ideas');d.append('wish',t.value);ib.disabled=true;is.textContent='Отправляю…';
 post(d).then(function(j){if(j.err)return idle(j.err);think(j.job)}).catch(function(){idle('Не получилось — обнови страницу и попробуй ещё раз')})});
 if(D.job)think(D.job)}
function icon(b){var d=new FormData(),st=document.getElementById('dzos'),x=document.getElementById('dzo-f');d.append('do',b.value);
 if(b.value==='icon'){if(!x.files.length){st.textContent='Сначала выбери картинку';x.focus();return}
  if(x.files[0].size>8*1048576){st.textContent='Файл больше 8 МБ — выбери поменьше';return}
  d.append('ic',document.getElementById('dzo-n').value);d.append('f_icon',x.files[0])}
 b.disabled=true;st.textContent='Меняю…';
 post(d).then(function(j){b.disabled=false;st.textContent=j.err||j.saved||'';if(!j.html)return;document.getElementById('dzol').innerHTML=j.html;x.value='';
  f.querySelector('[value=undo]').disabled=false;plan(1)})
 .catch(function(){b.disabled=false;st.textContent='Не получилось — обнови страницу и попробуй ещё раз'})}
function send(kind,act,b,extra){var d=new FormData(),st=f.querySelector('[data-state="'+kind+'"]');d.append('do',act+':'+kind);extra(d);
 b.disabled=true;st.textContent=act==='up'?'Загружаю…':'Рисую, это до минуты…';
 function end(t){b.disabled=false;st.textContent=t||''}
 post(d).then(function(j){
  if(j.err)return end(j.err);if(j.name){add(kind,j.name);return end('Готово, осталось «Применить»')}
  poll(j.job,'Рисую дольше обычного. Обнови страницу позже — картинка появится в списке',
   function(k){if(!k.name)return false;add(kind,k.name);end('Готово, осталось «Применить»');return true},end)})
 .catch(function(){end('Не получилось — обнови страницу и попробуй ещё раз')})}
f.querySelectorAll('input[data-kind]').forEach(function(x){x.addEventListener('change',function(){if(!x.files.length)return;
 if(x.files[0].size>8*1048576){alert('Файл больше 8 МБ — выбери поменьше.');x.value='';return}
 send(x.getAttribute('data-kind'),'up',x,function(d){d.append('file',x.files[0])});x.value=''})});
f.querySelectorAll('[data-draw]').forEach(function(b){b.addEventListener('click',function(e){e.preventDefault();var k=b.getAttribute('data-draw'),t=document.getElementById('dzt-'+k);
 if(!t.value.trim()){t.focus();return}send(k,'gen',b,function(d){d.append('wish',t.value)})})});
f.addEventListener('submit',function(){dirty=false});
window.addEventListener('beforeunload',function(e){if(dirty){e.preventDefault();e.returnValue=''}});
nums();
})();
"""


class DesignPages:
    # ---------- общее ----------
    def dz_accent(self, g):
        return design.hexed(newsart.family_look(self.bot, g)[1])

    def dz_home(self, g):
        return bool(self.bot.is_home(g))

    def dz_base(self, g):
        """Тема, от которой считаются отличия отдельной панели, — общая."""
        return flat(self.dz_home(g), self.dz_accent(g), design.saved(self.bot.db, g.id, home=self.dz_home(g)))

    def dz_mine(self, g, theme):
        """Картинки темы, которых у этой семьи нет, убираем: имя могли подставить чужое."""
        for k in OWN:
            if theme.get(k) and uploads.read_design(g.id, theme[k]) is None:
                theme[k] = ""
        if theme.get("own"):
            theme["own"] = {k: n for k, n in theme["own"].items() if uploads.has_design(g.id, n)}
        return theme

    def dz_own(self, g):
        """Свои значки семьи {значок: файл}. Меняются отдельно от остальной темы, поэтому в форме их нет."""
        return design.saved(self.bot.db, g.id, home=self.dz_home(g)).get("own") or {}

    async def dz_shot(self, g, theme, panel, mini=False):
        """Пример панели в этой теме (design.full) → JPEG. Рисуем по одной, в потоке — той же очередью, что живые панели."""
        crest = await livepanel._read(g.icon, ("icon", g.id, getattr(g.icon, "key", None)))
        pics = [uploads.read_design(g.id, theme.get(k)) for k in OWN]

        own = livepanel.own_icons(g.id, theme)

        def work():
            jpg = design_demo.render(theme, panel, self.dz_home(g), crest, *pics, own=own)
            return small(jpg) if mini else jpg
        async with livepanel._draw.setdefault(id(asyncio.get_running_loop()), asyncio.Lock()):
            return await asyncio.to_thread(work)

    @staticmethod
    def dz_jpg(jpg, keep=0):
        return web.Response(body=jpg, content_type="image/png" if jpg[:4] == b"\x89PNG" else "image/jpeg", headers={"Cache-Control": f"private, max-age={keep}" if keep else "no-store"})

    async def dz_post(self, request):
        """Вход, сервер и форма. Подпись не сошлась — отказ (скрипту — данными, странице — обратно на вкладку)."""
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise self.dz_end(request, g, err="Форма устарела — обнови страницу и попробуй ещё раз")
        return sess, g, data

    def dz_end(self, request, g, panel=None, err="", saved="", anchor="", **more):
        """Чем кончилось: скрипту — JSON, обычной форме — переход на вкладку с сообщением. Возвращаем исключение, чтобы можно было и
        прервать, и вернуть."""
        if request.headers.get("X-Design"):
            body = json.dumps({**({"err": err} if err else {}), **({"saved": saved} if saved else {}), **more}, ensure_ascii=False)
            return web.HTTPOk(text=body, content_type="application/json")
        q = {"tab": "design", **({"p": panel} if panel else {}), **({"saved": saved} if saved else {}), **({"err": err} if err else {})}
        return web.HTTPFound(f"/g/{g.id}?{urllib.parse.urlencode(q)}{anchor}")

    def dz_repaint(self, g, sess, what):
        appemoji.want_set(self.bot, g)  # значки на кнопках — в том же стиле: набор догрузится в фоне
        livepanel.repaint(self.bot, g)
        self.bot.spawn(self.announce(g, sess, [f"Оформление панелей: {what}"]), name="web-announce")
        return "" if livepanel.on(self.bot, g) else ". Живые картинки у семьи выключены: включи их во вкладке «Модули», иначе в Discord ничего не изменится"

    # ---------- варианты от ИИ ----------
    def dz_thinking(self, g):
        """Просьба, которую ИИ ещё выполняет, или None."""
        j = self.dz_think.get(g.id)
        return j if j and not j.get("done") and not j.get("err") and time.time() - j["t"] < JOB_KEEP else None

    def dz_ideas(self, g):
        """Последние варианты: (карточки, {ключ: поля темы}). Ключ — «idea:<время>-<номер>»: старая страница не применит чужой вариант."""
        from cogs.web import esc
        d = designai.load(self.bot.db, g.id, self.dz_home(g))
        styles = {f"idea:{d['ts']}-{i}": x["theme"] for i, x in enumerate(d["list"])}
        if not styles:
            return "", {}
        cards = "".join(f'<button type="submit" name="do" value="{k}" data-style="{k}"><img src="/g/{g.id}/design/idea/{k[5:]}" alt="" loading="lazy">'
                        f'<span><b>{esc(x["name"])}</b><small>{esc(x["why"])}</small></span></button>' for k, x in zip(styles, d["list"], strict=True))
        return (f'<p class="muted small">По просьбе «{esc(d["wish"])}». На сегодня осталось просьб: {designai.left(self.bot.db, g.id)}.</p>'
                f'<div class="dzp idea">{cards}</div>'), styles

    def dz_idea_block(self, g, cards):
        if not getattr(self.bot.ai_for(g), "on", False):
            ask = (f'<p class="muted">Нужен ИИ семьи, а он не подключён. Вставь бесплатный ключ во вкладке <a href="/g/{g.id}?tab=ai">«ИИ»</a> — '
                   f'и здесь можно будет попросить дизайн словами.</p>')
        else:
            now = self.dz_thinking(g)
            ask = (f'<label class="f small" for="dzt-idea">Чего хочется</label><textarea class="plain" id="dzt-idea" name="wish" form="dzg-idea" rows="2" '
                   f'maxlength="{designai.WISH_MAX}" style="min-height:62px" placeholder="Зимняя ночь, синий с серебром, строго и дорого"></textarea>'
                   f'<div class="btns"><button class="btn sm" form="dzg-idea" name="do" value="ideas" data-idea>✨ Придумать {designai.COUNT} варианта</button></div>'
                   f'<div class="muted small" id="dzis" role="status">{"Придумываю, обнови страницу через минуту" if now else ""}</div>')
        return f'<h2>✨ Придумать с ИИ</h2>{ask}<div id="dzil">{cards}</div>'

    async def dz_idea_shot(self, g, key):
        """Карточка варианта — та же панель, что у готовых стилей."""
        d = designai.load(self.bot.db, g.id, self.dz_home(g))
        ts, _, n = key.partition("-")
        if ts != str(d["ts"]) or n not in map(str, range(len(d["list"]))):
            raise web.HTTPNotFound()
        theme, seen = design.full(False, self.dz_accent(g), d["list"][int(n)]["theme"]), ("idea", g.id, key)
        async with self.dz_style:
            jpg = _seen.get(seen) or keep_seen(seen, await asyncio.to_thread(lambda: small(design_demo.render(theme, "ch_review"))))
        return self.dz_jpg(jpg, 86400)

    def dz_ask_ideas(self, request, g, data, panel):
        """Попросить ИИ семьи придумать варианты: в фоне, одна просьба за раз."""
        wish = " ".join(str(data.get("wish") or "").split())[:designai.WISH_MAX]
        ai, err = self.bot.ai_for(g), ""
        if not getattr(ai, "on", False):
            err = "ИИ у семьи не подключён. Вставь бесплатный ключ во вкладке «ИИ»"
        elif not wish:
            err = "Опиши, чего хочется"
        elif self.dz_thinking(g):
            err = "Ещё придумываю прошлую просьбу — дождись её"
        elif not designai.left(self.bot.db, g.id):
            err = f"На сегодня хватит: не больше {designai.DAY_MAX} просьб в день. Завтра можно снова"
        if err:
            return self.dz_end(request, g, panel, err=err)
        self.dz_think[g.id] = job = {"id": f"i{time.time_ns()}", "t": time.time()}
        self.bot.spawn(self.dz_invent(g, ai, job, wish), name="design-ideas")
        return self.dz_end(request, g, panel, saved="Придумываю. Обнови страницу через минуту: варианты появятся над готовыми стилями", job=job["id"])

    async def dz_invent(self, g, ai, job, wish):
        db, home = self.bot.db, self.dz_home(g)
        try:
            found = await designai.ask(ai, wish, self.dz_accent(g), home)
            designai.save(db, g.id, wish, found)
            designai.spend(db, g.id)  # неудачные просьбы не считаем
            job["done"] = True
        except designai.IdeasError as e:
            job["err"] = str(e)
        except AIUnavailable as e:
            job["err"] = f"ИИ не ответил: {str(e)[:200]}"
        except Exception:  # noqa: BLE001 — человек ждёт ответа на странице
            log.exception("Оформление: варианты не придумались")
            job["err"] = "Что-то сломалось, вариантов не будет. Попробуй ещё раз"

    # ---------- свои значки ----------
    def dz_icon_list(self, g):
        own, url = self.dz_own(g), f"/g/{g.id}/design"
        rows = "".join(f'<div><img src="{url}/file/{f}" alt="" loading="lazy"><span>{design.ICONS[n]}<button class="btn ghost" form="dzg-icon" name="do" '
                       f'value="noicon:{n}" data-icon>↩️ Вернуть обычный</button></span></div>' for n, f in own.items())
        return f'<div class="dzo">{rows}</div>' if rows else '<p class="muted small">Пока все значки обычные.</p>'

    def dz_icon_block(self, g, panel):
        if panel:
            return (f'<details><summary>Свои значки</summary><p class="muted small">Они одни на все панели и кнопки. Меняются на '
                    f'<a href="/g/{g.id}?tab=design">общей странице оформления</a>.</p></details>')
        opts = "".join(f'<option value="{n}">{design.ICONS[n]}</option>' for n in sorted(design.ICONS, key=design.ICONS.get))
        return (f'<details{" open" if self.dz_own(g) else ""}><summary>Свои значки</summary><p class="muted small">Вместо любого значка можно поставить свою '
                f'картинку. Она появится на панелях и на кнопках сразу, без «Применить». Лучше всего PNG с прозрачным фоном. Можно заменить до {design.OWN_MAX}. «Вернуть прошлый» отменяет сразу все замены, сделанные подряд.</p>'
                f'<label class="f small" for="dzo-n">Какой значок</label><select id="dzo-n" name="ic" form="dzg-icon">{opts}</select>'
                f'<label class="f small" for="dzo-f">Своя картинка</label><input type="file" id="dzo-f" name="f_icon" form="dzg-icon" accept="image/png,image/webp,image/jpeg">'
                f'<div class="btns"><button class="btn sm" form="dzg-icon" name="do" value="icon" data-icon>Заменить</button></div>'
                f'<div class="muted small" id="dzos" role="status"></div><div id="dzol">{self.dz_icon_list(g)}</div></details>')

    async def dz_icon(self, request, sess, g, data, name, back):
        """Заменить значок своей картинкой (back — вернуть обычный). Сохраняется сразу и отменяется кнопкой «Вернуть прошлый»."""
        db, home, title = self.bot.db, self.dz_home(g), design.ICONS.get(name)
        if not title:
            raise self.dz_end(request, g, err="Такого значка нет")
        if back:
            if name not in self.dz_own(g):
                raise self.dz_end(request, g, saved=f"Значок «{title}» и так обычный", html=self.dz_icon_list(g))
            file = None
        else:
            if name not in self.dz_own(g) and len(self.dz_own(g)) >= design.OWN_MAX:
                raise self.dz_end(request, g, err=f"Своих значков уже {design.OWN_MAX}. Верни обычный вместо одного из них")
            raw = await self.dz_file(data.get("f_icon"))
            if not raw:
                raise self.dz_end(request, g, err="Выбери картинку")
            file, err = await self.dz_store(g, "ic", raw)
            if err:
                raise self.dz_end(request, g, err=err[:1].upper() + err[1:])
        own = {**{k: v for k, v in self.dz_own(g).items() if k != name}, **({name: file} if file else {})}  # читаем заново: пока сохраняли, мог смениться другой
        if len(own) > design.OWN_MAX:
            raise self.dz_end(request, g, err=f"Своих значков уже {design.OWN_MAX}. Верни обычный вместо одного из них")
        design.save(db, g.id, {**design.saved(db, g.id, home=home), "own": own}, None, home)
        more = self.dz_repaint(g, sess, f"значок «{title}» — {'своя картинка' if file else 'обычный'}")
        raise self.dz_end(request, g, saved=f"{'Заменил' if file else 'Вернул обычный'} значок «{title}». Панели и кнопки обновятся в течение пары минут{more}",
                          html=self.dz_icon_list(g))

    # ---------- вкладка ----------
    def t_design(self, g, sess):
        from cogs.web import csrf_of, esc
        db, home, accent = self.bot.db, self.dz_home(g), self.dz_accent(g)
        panel = self.q.get("p") if self.q.get("p") in design_demo.PANELS else None
        base = self.dz_base(g)
        t = flat(home, accent, base, design.saved(db, g.id, panel, home) if panel else None)
        names, url = design_demo.names(), f"/g/{g.id}/design"
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        ver = accent.strip("#")

        def options(items, now):
            return "".join(f'<option value="{esc(k)}"{" selected" if k == now else ""}>{esc(n)}</option>' for k, n in items)

        def choice(k):
            items = [(x, n) for x, n in design.CHOICES[k].items() if x != design.HOME_ONLY or home]
            return f'<label class="f small">{HEADS[k]}</label><select name="{k}">{options(items, t[k])}</select>'

        def slider(k):
            lo, hi, _ = design.LIMITS[k]
            return (f'<label class="f small">{NAMES[k]}: <output data-for="{k}">{t[k]}</output></label>'
                    f'<input type="range" name="{k}" min="{lo}" max="{hi}" step="{1 if isinstance(lo, int) else 0.01}" value="{t[k]}">')

        def own(k, title):
            have = uploads.list_design(g.id, OWN[k])[:8]
            if t[k] and t[k] not in have:
                have.insert(0, t[k])
            opts = (f'<label><input type="radio" name="{k}" value=""{"" if t[k] else " checked"}><b>Без неё</b></label>' + "".join(
                f'<label><input type="radio" name="{k}" value="{n}"{" checked" if n == t[k] else ""}>'
                f'<img src="{url}/file/{n}" alt="Своя картинка" loading="lazy"></label>' for n in have))
            job = self.dz_jobs.get(g.id)
            state = "Рисую, обнови страницу через минуту" if job and job["kind"] == k and not job.get("name") and not job.get("err") else ""
            return (f'<label class="f small">{title}</label><div class="dzi" data-list="{k}">{opts}</div>'
                    f'<input type="file" name="f_{k}" data-kind="{k}" accept="image/png,image/jpeg,image/webp" aria-label="{title}: загрузить">'
                    f'<label class="f small" for="dzt-{k}">Или опиши — нарисую</label><div class="row2"><div><input type="text" id="dzt-{k}" name="wish" '
                    f'form="dzg-{k}" maxlength="400" placeholder="{"Ночной город с высоты, неон" if k == "image" else "Золотой лев на чёрном щите"}"></div>'
                    f'<button class="btn ghost sm" form="dzg-{k}" name="do" value="gen:{k}" data-draw="{k}">🎨 Нарисовать</button></div>'
                    f'<div class="muted small" data-state="{k}" role="status">{state}</div>')

        cards = "".join(f'<button type="submit" name="do" value="preset:{k}" data-style="{k}"><img src="{url}/style/{k or "std"}?v={ver}" alt="" '
                        f'loading="lazy" fetchpriority="low"><span>{esc(n)}</span></button>' for k, n in presets(home))
        colors = "".join(f'<label>{esc(n)}<input type="color" name="{k}" value="{t[k]}"></label>' for k, n in design.COLORS.items())
        mine = [k for k in names if design.saved(db, g.id, k, home)]
        links = ", ".join(f'<a href="/g/{g.id}?tab=design&p={k}">{esc(names[k])}</a>' for k in mine)
        text = ""
        if panel and design_demo.PANELS[panel][3]:
            demo = design_demo.PANELS[panel][2]
            text = "".join(f'<label class="f small" for="dzx-{k}">{n}</label><input type="text" id="dzx-{k}" name="{k}" maxlength="{design.TEXTS[k]}" '
                           f'value="{esc(t.get(k) or "")}" placeholder="{esc(demo.get(k) or names[panel] if k == "title" else demo.get(k) or "")}">'
                           for k, n in (("title", "Заголовок"), ("sub", "Подпись под ним")))
            text = f'<details open><summary>Заголовок этой панели</summary>{text}<p class="muted small">Пусто — обычный.</p></details>'
        off = ("" if livepanel.on(self.bot, g) else f'<div class="flash err">Живые картинки у семьи выключены. Включи их во вкладке '
               f'<a href="/g/{g.id}?tab=modules">«Модули»</a>, иначе оформление в Discord не появится.</div>')
        see = ("" if panel else f'<label class="f small" for="dzs">Показать на панели</label><select id="dzs">{options(names.items(), "ch_review")}</select>')
        state = {"url": url, "tab": f"/g/{g.id}?tab=design", "panel": panel or "", "styles": {k: preset(k, accent, home) for k, _ in presets(home)}}
        cards_ai, styles_ai = self.dz_ideas(g)
        state["styles"].update(styles_ai)
        now = self.dz_thinking(g)
        if now:
            state["job"] = now["id"]
        avatar = getattr(self, "avatar_block", None)
        return f"""{CSS}{off}<div class="card"><h2>🎨 Оформление панелей</h2><p class="muted">Так выглядят картинки, которые бот держит в каналах:
заявки, казна, состав и другие. Выбери стиль, поправь под себя и нажми «Применить». Панели в Discord перерисуются сами, в течение минуты.
В просмотре выдуманные люди и цифры.</p><form method="get" action="/g/{g.id}" class="row2"><input type="hidden" name="tab" value="design">
<div><label class="f small" for="dzw">Что оформляем</label><select id="dzw" name="p">{options([("", "Все панели"), *names.items()], panel or "")}</select></div>
<noscript><button class="btn ghost">Открыть</button></noscript></form>
{f'<p class="muted small">Своё оформление есть у панелей: {links}. Общие изменения их не трогают.</p>' if mine and not panel else ''}
{'<p class="muted small">Меняется только эта панель. Что не трогаешь, остаётся как у всех.</p>' if panel else ''}</div>
{''.join(f'<form method="post" action="{url}" id="dzg-{k}">{csrf}</form>' for k in (*OWN, "idea"))}
<form method="post" action="{url}" id="dzg-icon" enctype="multipart/form-data">{csrf}</form>
<form method="post" action="{url}" enctype="multipart/form-data" class="dz" id="dz">{csrf}<input type="hidden" name="p" value="{panel or ''}">
<button class="hid" name="do" value="apply" tabindex="-1" aria-hidden="true">Применить</button>
<div class="card">{self.dz_idea_block(g, cards_ai)}<h2>Готовые стили</h2><div class="dzp">{cards}</div>
<details open><summary>Цвета</summary><div class="dzc">{colors}</div><p class="muted small">Если текст станет плохо видно, бот сам его чуть подправит.</p></details>
<details><summary>Узор и рамка</summary>{choice("ornament")}{slider("strength")}{choice("frame")}{slider("radius")}{slider("alpha")}</details>
<details><summary>Шрифт и значки</summary>{choice("font")}<label class="act" style="border:0"><span>Значок у заголовка</span><span class="sw">
<input type="checkbox" name="icons" value="1"{" checked" if t["icons"] else ""}><span></span></span></label>{choice("tile")}{choice("fill")}{choice("glyph")}</details>
<details{" open" if t["image"] else ""}><summary>Свой фон</summary>{own("image", "Картинка на фоне")}{slider("dark")}{slider("blur")}</details>
<details{" open" if t["crest"] == "own" and t["emblem"] else ""}><summary>Значок семьи</summary>{choice("crest")}{own("emblem", "Своя картинка")}</details>{self.dz_icon_block(g, panel)}{text}</div>
<div class="see"><img id="dzv" src="{url}/see?p={panel or "ch_review"}&v={int(time.time())}" alt="Просмотр панели"><p class="muted small" id="dzn" role="status"></p>
<div class="btns"><button class="btn" name="do" value="apply">✅ Применить</button>
<button class="btn ghost" name="do" value="undo"{"" if design.history(db, g.id) else " disabled"}>↩️ Вернуть прошлый</button>
<button class="btn ghost" name="do" value="reset" onclick="return confirm('{"Эта панель станет как все. " if panel else "Все панели станут обычными. "}Передумаешь — «Вернуть прошлый».')">
{"Как у всех" if panel else "Сбросить"}</button></div>{see}</div></form>
<script type="application/json" id="dzd">{_js(state)}</script><script>{JS}</script>{avatar(g, sess) if callable(avatar) else ''}{self.dz_orders(g, sess)}"""

    # ---------- картинки вкладки ----------
    async def h_design_get(self, request):
        """GET /g/<id>/design/<see · style · idea · file · draft · job>[/<что>]"""
        sess = self.need(request)
        g = self.guild_for(request, sess)
        what, name = request.match_info["what"], request.match_info.get("name", "")
        home, accent = self.dz_home(g), self.dz_accent(g)
        if what == "see":
            panel = request.query.get("p") if request.query.get("p") in design_demo.PANELS else "ch_review"
            return self.dz_jpg(await self.dz_shot(g, design.load(self.bot.db, g.id, panel, home, accent), panel))
        if what == "style":
            fields = preset("" if name == "std" else name, accent, home)
            if fields is None:
                raise web.HTTPNotFound()
            key = ("style", name, home, accent if name in ("std", "clean") else "")
            async with self.dz_style:  # по одной и своей очередью: дюжина карточек разом заняла бы процессор, и просмотр бы ждал
                jpg = _seen.get(key) or keep_seen(key, await asyncio.to_thread(
                    lambda: small(design_demo.render(design.full(home and name == "std", accent, fields), "ch_review", home and name == "std"))))
            return self.dz_jpg(jpg, 86400)
        if what == "idea":
            return await self.dz_idea_shot(g, name)
        if what == "file":
            jpg = uploads.read_design(g.id, name)
            if jpg is None:
                raise web.HTTPNotFound()
            return self.dz_jpg(jpg, 86400)
        if what == "draft":
            return await self.dz_draft_jpg(g, as_id(name), request.query.get("p"))
        if what == "job" and request.query.get("j", "").startswith("i"):
            j = self.dz_think.get(g.id) or {}
            if j.get("id") != request.query["j"]:
                return web.json_response({"err": "Не вышло: бот перезапускался. Попробуй ещё раз"})
            html, styles = self.dz_ideas(g) if j.get("done") else ("", {})
            return web.json_response({"err": j["err"]} if j.get("err") else {"html": html, "styles": styles} if html else {})
        if what == "job":
            j = self.dz_jobs.get(g.id) or {}
            if str(j.get("id")) != request.query.get("j"):
                return web.json_response({"err": "Картинка не нарисовалась: бот перезапускался. Попробуй ещё раз"})
            return web.json_response({k: j[k] for k in ("name", "err") if j.get(k)})
        raise web.HTTPNotFound()

    async def dz_draft_jpg(self, g, mid, panel):
        m = self.bot.db.one("SELECT * FROM design_msg WHERE id=? AND guild_id=?", mid or 0, g.id)
        d = self.dz_theme(m) if m else None
        if not d:
            raise web.HTTPNotFound()
        panel = panel if panel in design_demo.PANELS else (d["panels"] or SHOW)[0]
        return self.dz_jpg(await self.dz_draft_shot(g, m["id"], d, panel), 3600)

    async def dz_draft_shot(self, g, mid, d, panel):
        key = ("draft", mid, panel, *self.dz_own(g).items())
        if key in _seen:
            return _seen[key]
        home = self.dz_home(g)
        base = design.saved(self.bot.db, g.id, home=home) if d["panels"] else {"own": self.dz_own(g)}
        theme = design.full(home, self.dz_accent(g), base, design.clean(d["theme"], True, home))
        return keep_seen(key, await self.dz_shot(g, theme, panel))

    # ---------- действия ----------
    async def h_design_preview(self, request):
        sess, g, data = await self.dz_post(request)
        now, uid = time.monotonic(), sess["u"]
        if now < self.dz_next.get(uid, float("-inf")):
            return web.json_response({"err": "Слишком часто"}, status=429)
        home = self.dz_home(g)
        panel = data.get("p") if data.get("p") in design_demo.PANELS else None
        shown = panel or (data.get("show") if data.get("show") in design_demo.PANELS else "ch_review")
        theme = design.full(home, self.dz_accent(g), self.dz_mine(g, {**taken(data, bool(panel), home), "own": self.dz_own(g)}))
        self.dz_next[uid] = float("inf")  # пока рисуем — вторую не начинаем
        try:
            return self.dz_jpg(await self.dz_shot(g, theme, shown))
        finally:
            self.dz_next[uid] = max(now, time.monotonic() - GAP / 2) + GAP
            if len(self.dz_next) > 500:
                self.dz_next = {k: v for k, v in self.dz_next.items() if v > now}

    async def h_design(self, request):
        sess, g, data = await self.dz_post(request)
        do, _, arg = str(data.get("do") or "apply").partition(":")
        db, home, accent = self.bot.db, self.dz_home(g), self.dz_accent(g)
        panel = data.get("p") if data.get("p") in design_demo.PANELS else None
        where = f"панель «{design_demo.names()[panel]}»" if panel else "все панели"
        if do in ("up", "gen") and arg in OWN:
            return await (self.dz_upload if do == "up" else self.dz_generate)(request, sess, g, data, arg, panel)
        if do == "ideas":
            raise self.dz_ask_ideas(request, g, data, panel)
        if do in ("icon", "noicon"):
            return await self.dz_icon(request, sess, g, data, str(arg if do == "noicon" else data.get("ic") or ""), do == "noicon")
        if do == "undo":
            if not design.undo(db, g.id):
                raise self.dz_end(request, g, panel, err="Возвращать нечего: оформление ещё не меняли")
            raise self.dz_end(request, g, panel, saved="Вернул прошлое оформление" + self.dz_repaint(g, sess, "вернули прошлое"))
        if do == "reset":
            with db.tx():
                design.save(db, g.id, {}, panel, home)
                if not panel:  # одним шагом: «Вернуть прошлый» вернёт и общую тему, и отдельные
                    db.q("DELETE FROM guild_settings WHERE guild_id=? AND key LIKE ?", g.id, design.PANEL + "%")
            raise self.dz_end(request, g, panel, saved="Готово, оформление обычное" + self.dz_repaint(g, sess, where + " — обычное"))
        base = self.dz_base(g) if panel else flat(home, accent)
        if do in ("preset", "idea"):  # без скриптов: нажали карточку — стиль применяется сразу
            fields = preset(arg, accent, home) if do == "preset" else self.dz_ideas(g)[1].get(f"idea:{arg}")
            if fields is None:
                raise self.dz_end(request, g, panel, err="Такого стиля нет" if do == "preset" else "Этого варианта уже нет: ИИ придумал новые")
            theme = {**flat(home, accent, self.dz_base(g), design.saved(db, g.id, panel, home) if panel else None), **fields}
        else:
            theme = {**taken(data, bool(panel), home), **({} if panel else {"own": self.dz_own(g)})}
            for k in OWN:  # без скриптов файл приходит вместе с формой
                raw = await self.dz_file(data.get(f"f_{k}"))
                if raw:
                    theme[k], err = await self.dz_store(g, OWN[k], raw)
                    if err:
                        raise self.dz_end(request, g, panel, err=err)
                    if k == "emblem":
                        theme["crest"] = "own"
        if panel and not design_demo.PANELS[panel][3]:
            theme.pop("title", None), theme.pop("sub", None)
        new = changed(self.dz_mine(g, theme), base)
        if new == design.saved(db, g.id, panel, home):
            raise self.dz_end(request, g, panel, saved="Ничего не поменялось")
        design.save(db, g.id, new, panel, home)
        raise self.dz_end(request, g, panel, saved="Применил. Панели в Discord перерисуются в течение минуты" + self.dz_repaint(g, sess, where))

    # ---------- свои картинки ----------
    @staticmethod
    async def dz_file(f):
        if not getattr(f, "file", None):
            return b""
        return await asyncio.to_thread(f.file.read, uploads.MAX_BYTES + 1)

    async def dz_store(self, g, kind, raw):
        name, err = await asyncio.to_thread(uploads.save_design, g.id, kind, raw)
        if name:
            uploads.tidy_design(g.id, used(self.bot.db, g.id) | {name})
        return name, err

    async def dz_upload(self, request, sess, g, data, kind, panel):
        raw = await self.dz_file(data.get("file") or data.get(f"f_{kind}"))
        name, err = await self.dz_store(g, OWN[kind], raw)
        raise self.dz_end(request, g, panel, **({"err": err[:1].upper() + err[1:]} if err else {"name": name}))

    async def dz_generate(self, request, sess, g, data, kind, panel):
        """Нарисовать фон или герб по описанию: в фоне, из дневного лимита картинок семьи (cogs/pictures)."""
        pics, m = self.bot.get_cog("Pictures"), g.get_member(sess["u"])
        wish = " ".join(str(data.get("wish") or "").split())[:400]
        job = self.dz_jobs.get(g.id)
        if not wish:
            raise self.dz_end(request, g, panel, err="Опиши, что нарисовать")
        if job and not job.get("name") and not job.get("err") and time.time() - job["t"] < JOB_KEEP:
            raise self.dz_end(request, g, panel, err="Ещё рисую прошлую картинку — дождись её")
        err = pics.take(g, m) if pics else "Рисование сейчас не работает. Загрузи готовую картинку"
        if err:
            raise self.dz_end(request, g, panel, err=err)
        self.dz_jobs[g.id] = job = {"id": time.time_ns(), "t": time.time(), "kind": kind}
        self.bot.spawn(self.dz_paint(g, m, pics, job, wish), name="design-draw")
        raise self.dz_end(request, g, panel, saved="Рисую. Обнови страницу через минуту: картинка появится в списке", job=str(job["id"]))

    async def dz_paint(self, g, m, pics, job, wish):
        kind, name = job["kind"], None
        try:
            spec = await imagine.compose(self.bot.ai_for(g), HINT[kind] + "Что нарисовать: " + wish)
            raw, _ = await imagine.draw(spec["prompt"], "wide" if kind == "image" else "square", pics.creds(g)[0])
            name, err = await self.dz_store(g, OWN[kind], raw)
            job.update({"name": name} if name else {"err": err})
        except imagine.ImageError as e:
            job["err"] = str(e)
        except Exception:  # noqa: BLE001 — человек ждёт ответа на странице
            log.exception("Оформление: картинка не нарисована")
            job["err"] = "Что-то сломалось, картинки не будет. Попробуй ещё раз"
        finally:
            pics.free(g, m, back=not name)

    # ---------- заказ дизайна: семья ----------
    @staticmethod
    def dz_theme(m):
        """Заготовка в сообщении → {"theme", "panels"} или None."""
        try:
            d = json.loads(m["theme"] or "null")
        except ValueError:
            return None
        return {"theme": d["theme"], "panels": [p for p in d.get("panels") or [] if p in design_demo.PANELS]} if isinstance(d, dict) and d.get("theme") else None

    def dz_talk(self, req, base, forms=None):
        """Переписка запроса. base — откуда брать картинки: /g/<id>/design (семья) или /admin/design/<запрос> (владелец бота)."""
        from cogs.web import esc
        out, names = [], design_demo.names()
        for m in self.bot.db.all("SELECT * FROM design_msg WHERE req_id=? ORDER BY id", req["id"]):
            files = "".join(f'<a href="{base}/file/{n}" target="_blank"><img src="{base}/file/{n}" alt="Пример" loading="lazy"></a>'
                            for n in json.loads(m["files"] or "[]") if uploads.has_design(req["guild_id"], n))
            d, draft = self.dz_theme(m), ""
            if d:
                shots = "".join(f'<a href="{base}/draft/{m["id"]}?p={p}" target="_blank"><img src="{base}/draft/{m["id"]}?p={p}" alt="{esc(names[p])}" '
                                f'loading="lazy"></a>' for p in (d["panels"] or SHOW)[:4])
                to = ", ".join(names[p] for p in d["panels"]) or "все панели"
                draft = f'<div class="muted small">Заготовка для: {esc(to)}</div><div class="shots big">{shots}</div>{forms(m) if forms else ""}'
            out.append(f'<div class="msg {"studio" if m["who"] == "studio" else ""}"><b>{"🎨 Дизайнер" if m["who"] == "studio" else "Семья"}</b> '
                       f'<span class="muted small">{msk(m["ts"])}</span><p>{esc(m["text"])}</p>{f"""<div class="shots">{files}</div>""" if files else ""}{draft}</div>')
        return f'<div class="msgs">{"".join(out)}</div>'

    def dz_orders(self, g, sess):
        from cogs.web import csrf_of
        db, url = self.bot.db, f"/g/{g.id}/design"
        csrf = f'<input type="hidden" name="csrf" value="{csrf_of(sess)}">'
        rows = db.all("SELECT * FROM design_req WHERE guild_id=? ORDER BY status='done', upd DESC LIMIT 6", g.id)

        def say(label, hint, button, rid=""):
            return (f'<form method="post" action="{url}/say" enctype="multipart/form-data">{csrf}<input type="hidden" name="r" value="{rid}">'
                    f'<label class="f small" for="dzq{rid}">{label}</label><textarea class="plain" id="dzq{rid}" name="text" rows="3" maxlength="{TEXT_MAX}" '
                    f'style="min-height:90px" placeholder="{hint}"></textarea><label class="f small" for="dzf{rid}">Примеры: до {FILES_MAX} картинок, вместе до 8 МБ</label>'
                    f'<input type="file" id="dzf{rid}" name="files" multiple accept="image/png,image/jpeg,image/webp"><div class="btns"><button class="btn sm">{button}</button></div></form>')

        def take(m):
            return (f'<form method="post" action="{url}/take">{csrf}<input type="hidden" name="m" value="{m["id"]}"><div class="btns">'
                    f'<button class="btn">✅ Применить</button></div></form>')
        out = []
        for i, r in enumerate(rows):
            name, cls = STATUS.get(r["status"], (r["status"], ""))
            close = (f'<form method="post" action="{url}/close">{csrf}<input type="hidden" name="r" value="{r["id"]}"><div class="btns">'
                     f'<button class="btn ghost sm">Закрыть запрос</button></div></form>' if r["status"] != "done" else "")
            out.append(f'<details class="card" id="r{r["id"]}"{" open" if not i and r["status"] != "done" else ""}><summary><b>Запрос №{r["id"]}</b> '
                       f'<span class="pill {cls}">{name}</span></summary>{self.dz_talk(r, url, take)}'
                       f'{say("Что поправить" if r["status"] == "draft" else "Написать дизайнеру", "Темнее, без цветов, герб крупнее…", "Отправить", r["id"])}{close}</details>')
        opened = db.one("SELECT COUNT(*) n FROM design_req WHERE guild_id=? AND status<>'done'", g.id)["n"]
        new = (say("Опиши, что хочется", "Тёмно-синий с серебром, волк на фоне, строгий шрифт. Для казны — свой заголовок…", "📨 Отправить запрос")
               if opened < OPEN_MAX else f'<p class="muted">Открытых запросов уже {OPEN_MAX}. Закрой один — и отправишь новый.</p>')
        return (f'<div class="card" id="order"><h2>✉️ Заказать дизайн</h2><p class="muted">Не хочется возиться самим — опиши, что нужно, и приложи примеры. '
                f'Дизайнер соберёт заготовку, бот пришлёт её тебе в личку. Понравится — применишь одной кнопкой, нет — напишешь, что поправить. '
                f'Это бесплатно.</p>{new}</div>{"".join(out)}')

    async def h_design_say(self, request):
        """Новый запрос или сообщение в открытый."""
        sess, g, data = await self.dz_post(request)
        db, text = self.bot.db, str(data.get("text") or "").replace("\r\n", "\n").strip()[:TEXT_MAX]
        rid = as_id(data.get("r"))
        req = db.one("SELECT * FROM design_req WHERE id=? AND guild_id=?", rid, g.id) if rid else None
        files = [f for f in data.getall("files", []) if getattr(f, "file", None) and getattr(f, "filename", "")]

        def why():
            if data.get("r") and not req:
                return "Такого запроса нет"
            if not text and not files:
                return "Напиши, что хочется, или приложи пример"
            if len(files) > FILES_MAX:
                return f"Картинок — не больше {FILES_MAX} за раз"
            day = int(time.time()) - 86400
            if db.one("SELECT COUNT(*) n FROM design_msg WHERE guild_id=? AND who='family' AND ts>?", g.id, day)["n"] >= DAY_MAX:
                return f"На сегодня хватит: не больше {DAY_MAX} сообщений в день"
            if (not req or req["status"] == "done") and db.one("SELECT COUNT(*) n FROM design_req WHERE guild_id=? AND status<>'done'", g.id)["n"] >= OPEN_MAX:
                return f"Открытых запросов уже {OPEN_MAX}. Закрой один из них"
            return None
        err = why()
        names = []
        for f in files if not err else []:
            name, bad = await self.dz_store(g, "msg", await self.dz_file(f))
            if bad:
                err = f"{str(f.filename)[:60]}: {bad}"
                break
            names.append(name)
        err = err or why()  # пока сохраняли картинки, предел могли выбрать соседним запросом
        if err:
            raise self.dz_end(request, g, err=err, anchor="#order")
        now = int(time.time())
        with db.tx():
            if req:
                rid = req["id"]
                talked = db.one("SELECT 1 FROM design_msg WHERE req_id=? AND who='studio'", rid)
                db.q("UPDATE design_req SET status=?, upd=? WHERE id=?", "fix" if talked else "new", now, rid)
            else:
                rid = db.q("INSERT INTO design_req(guild_id, user_id, status, ts, upd) VALUES(?,?,'new',?,?)", g.id, sess["u"], now, now).lastrowid
            db.q("INSERT INTO design_msg(req_id, guild_id, user_id, who, text, files, ts) VALUES(?,?,?,'family',?,?,?)", rid, g.id, sess["u"], text,
                 json.dumps(names), now)
        self.bot.spawn(self.dz_tell_owner(g, rid, text, len(names), bool(req)), name="design-dm")
        raise self.dz_end(request, g, saved="Отправил дизайнеру. Ответ придёт тебе в личку от бота", anchor=f"#r{rid}")

    async def dz_tell_owner(self, g, rid, text, pics, more):
        from core.family import quote
        for uid in self.owner_ids():
            u = self.bot.get_user(uid)
            if u:
                await safe_dm(u, f"🎨 **{'Правки к запросу' if more else 'Запрос на дизайн'} №{rid}** — {quote(g.name)}\n{quote(text[:900]) or 'Только картинки'}"
                                 f"{f'{chr(10)}Картинок: {pics}' if pics else ''}\n{self.base_url()}/admin/design?r={rid}")

    async def h_design_take(self, request):
        """Применить заготовку дизайнера: для всех панелей или только для тех, на которые она сделана. Отменяется одним нажатием."""
        sess, g, data = await self.dz_post(request)
        db, home = self.bot.db, self.dz_home(g)
        m = db.one("SELECT * FROM design_msg WHERE id=? AND guild_id=? AND who='studio'", as_id(data.get("m")) or 0, g.id)
        d = self.dz_theme(m) if m else None
        if not d:
            raise self.dz_end(request, g, err="Этой заготовки уже нет", anchor="#order")
        past, now = design.history(db, g.id), design._snapshot(db, g.id)
        with db.tx():
            for p in d["panels"] or [None]:
                keep = {} if p else {"own": self.dz_own(g)}  # заготовка меняет вид панелей, а свои значки семья выбрала сама
                design.save(db, g.id, self.dz_mine(g, {**keep, **design.clean(d["theme"], bool(p), home)}), p, home)
            db.gset(g.id, design.HIST, json.dumps([*past, now][-design.KEEP:], ensure_ascii=False))
            db.q("UPDATE design_req SET status='done', upd=? WHERE id=?", int(time.time()), m["req_id"])
        raise self.dz_end(request, g, saved="Применил. Панели в Discord перерисуются в течение минуты"
                          + self.dz_repaint(g, sess, f"заготовка дизайнера, запрос №{m['req_id']}"))

    async def h_design_close(self, request):
        _, g, data = await self.dz_post(request)
        self.bot.db.q("UPDATE design_req SET status='done', upd=? WHERE id=? AND guild_id=?", int(time.time()), as_id(data.get("r")) or 0, g.id)
        raise self.dz_end(request, g, saved="Запрос закрыт", anchor="#order")

    # ---------- заказ дизайна: ответ дизайнера ----------
    async def dz_reply(self, req, uid, text, theme=None, panels=(), images=()):
        """Ответ в запрос. images — [(байты, куда)]: куда — image · emblem (в тему) или пусто (просто приложить). → (номер, ошибка)."""
        db, g = self.bot.db, self.bot.get_guild(req["guild_id"])
        if g is None:
            return None, "Бота на этом сервере больше нет"
        text, home = str(text or "").replace("\r\n", "\n").strip()[:TEXT_MAX], self.dz_home(g)
        if theme is not None and not isinstance(theme, dict):
            return None, "Тема — объект JSON"
        bad = [p for p in panels if p not in design_demo.PANELS]
        if bad:
            return None, f"Нет такой панели: {', '.join(map(str, bad))[:100]}. Есть: {', '.join(design_demo.PANELS)}"
        if len(images) > FILES_MAX:
            return None, f"Картинок — не больше {FILES_MAX}"
        theme, names = dict(theme or {}), []
        for raw, to in images:
            name, err = await self.dz_store(g, OWN.get(to, "msg"), raw)
            if err:
                return None, err
            if to in OWN:
                theme[to] = name
            else:
                names.append(name)
        ready = self.dz_mine(g, design.clean(theme, bool(panels), home))
        if theme and not ready:
            return None, "В теме нет ни одного понятного поля"
        if not text and not ready and not names:
            return None, "Пустой ответ"
        now = int(time.time())
        with db.tx():
            mid = db.q("INSERT INTO design_msg(req_id, guild_id, user_id, who, text, files, theme, ts) VALUES(?,?,?,'studio',?,?,?,?)", req["id"], g.id, uid, text,
                       json.dumps(names), json.dumps({"theme": ready, "panels": list(panels)}, ensure_ascii=False) if ready else None, now).lastrowid
            db.q("UPDATE design_req SET status=?, upd=? WHERE id=?", "draft" if ready else "human", now, req["id"])
        self.bot.spawn(self.dz_tell_family(g, req, mid), name="design-dm")
        return mid, None

    async def dz_tell_family(self, g, req, mid):
        from core.family import quote
        m = self.bot.db.one("SELECT * FROM design_msg WHERE id=?", mid)
        d = self.dz_theme(m)
        text = (f"🎨 **{'Готова заготовка' if d else 'Дизайнер ответил'}** — оформление панелей, {quote(g.name)}\n{quote(m['text'] or '')[:1200]}\n"
                f"{'Применить или написать, что поправить' if d else 'Ответить'}: {self.base_url()}/g/{g.id}?tab=design#r{req['id']}")
        jpg = None
        if d:
            try:
                jpg = await self.dz_draft_shot(g, mid, d, (d["panels"] or SHOW)[0])
            except Exception:  # noqa: BLE001 — без картинки письмо всё равно нужно
                log.exception("Оформление: заготовка не нарисовалась")
        for uid in dict.fromkeys((req["user_id"], g.owner_id)):  # заказчику, а если не дошло — владельцу сервера
            who = g.get_member(uid)
            if who and self.can_manage(g, uid) and await safe_dm(who, text, **({"file": discord.File(io.BytesIO(jpg), "design.jpg")} if jpg else {})):
                return
        log.info("Оформление: ответ на запрос %s не дошёл в личку", req["id"])

    # ---------- страница владельца бота ----------
    def dz_admin(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        rid = as_id(request.match_info.get("rid") or request.query.get("r"))
        return sess, self.bot.db.one("SELECT * FROM design_req WHERE id=?", rid) if rid else None, csrf_of(sess)

    async def h_design_admin(self, request):
        from cogs.web import esc, page
        sess, req, csrf = self.dz_admin(request)
        db = self.bot.db

        def fam(r):
            g = self.bot.get_guild(r["guild_id"])
            return esc(g.name if g else f"сервер {r['guild_id']}")
        flash = "".join(f'<div class="flash{c}">{esc(request.query[k])}</div>' for k, c in (("saved", ""), ("err", " err")) if request.query.get(k))
        one = ""
        if req:
            opts = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in design_demo.names().items())
            one = f"""<div class="card"><div class="mod-h"><h2>Запрос №{req['id']} — {fam(req)}</h2><span class="pill">{STATUS[req['status']][0]}</span></div>
{self.dz_talk(req, f"/admin/design/{req['id']}")}<form method="post" action="/admin/design/{req['id']}" enctype="multipart/form-data">
<input type="hidden" name="csrf" value="{csrf}"><label class="f small" for="at">Ответ семье</label><textarea class="plain" id="at" name="text" maxlength="{TEXT_MAX}" style="min-height:90px"></textarea>
<div class="grid2"><div><label class="f small" for="ap">Готовый стиль за основу</label><select id="ap" name="preset"><option value="">Без заготовки</option>
{''.join(f'<option value="{k}">{esc(v[0])}</option>' for k, v in design.PRESETS.items())}</select>
<label class="f small" for="aj">Тема (JSON) — поверх стиля</label><textarea id="aj" name="theme" style="min-height:90px" placeholder='{{"bg": "#101820", "ornament": "hex"}}'></textarea></div>
<div><label class="f small" for="aw">Для каких панелей (не выбрано — для всех)</label><select id="aw" name="panels" multiple size="7">{opts}</select></div></div>
<label class="f small">Фон</label><input type="file" name="f_image" accept="image/*"><label class="f small">Герб</label><input type="file" name="f_emblem" accept="image/*">
<label class="f small">Приложить картинки</label><input type="file" name="files" multiple accept="image/*">
<div class="btns"><button class="btn" name="do" value="send">📨 Отправить</button><button class="btn ghost" name="do" value="done">Закрыть запрос</button></div></form></div>"""
        rows = db.all("SELECT r.*, (SELECT text FROM design_msg m WHERE m.req_id=r.id ORDER BY id LIMIT 1) t FROM design_req r "
                      "ORDER BY status IN ('done','draft','human'), upd DESC LIMIT 100")
        trs = "".join(f'<tr><td><a href="/admin/design?r={r["id"]}">№{r["id"]}</a></td><td>{fam(r)}</td><td>{esc((r["t"] or "")[:120])}</td>'
                      f'<td class="kind">{STATUS[r["status"]][0]}</td><td class="kind">{msk(r["upd"])}</td></tr>' for r in rows)
        body = (f'{CSS}<h1>🎨 Запросы на дизайн</h1><p class="muted">Видно только владельцу бота. Заготовку может собрать и Claude: tools/design.py.</p>{flash}{one}'
                f'<div class="card tbl"><table>{trs or "<tr><td class=muted>Запросов пока нет</td></tr>"}</table></div><a class="btn ghost" href="/admin">↩️ Назад</a>')
        return self.html(page("Запросы на дизайн", body, sess, self.bot_name(), self.invite()))

    async def h_design_admin_get(self, request):
        """Картинки переписки для владельца бота: /admin/design/<запрос>/<file · draft>/<что>."""
        _, req, _ = self.dz_admin(request)
        g = self.bot.get_guild(req["guild_id"]) if req else None
        if g is None:
            raise web.HTTPNotFound()
        what, name = request.match_info["what"], request.match_info["name"]
        if what == "draft":
            return await self.dz_draft_jpg(g, as_id(name), request.query.get("p"))
        jpg = self.dz_attached(req, name) if what == "file" else None
        if jpg is None:
            raise web.HTTPNotFound()
        return self.dz_jpg(jpg, 3600)

    def dz_attached(self, req, name):
        """Байты картинки, если она действительно из этого запроса."""
        rows = self.bot.db.all("SELECT files, theme FROM design_msg WHERE req_id=?", req["id"])
        have = {m[0] for r in rows for t in (r["files"], r["theme"]) for m in uploads.DESIGN_RX.finditer(t or "")}
        return uploads.read_design(req["guild_id"], name) if name in have else None

    async def h_design_admin_post(self, request):
        _, req, csrf = self.dz_admin(request)
        data = await read_form(request)
        if not req:
            raise web.HTTPFound("/admin/design")

        def back(**q):
            return web.HTTPFound(f"/admin/design?{urllib.parse.urlencode({'r': req['id'], **q})}")
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf.encode()):
            raise back(err="Форма устарела — обнови страницу")
        if data.get("do") == "done":
            self.bot.db.q("UPDATE design_req SET status='done', upd=? WHERE id=?", int(time.time()), req["id"])
            raise back(saved="Запрос закрыт")
        theme, raw = {}, str(data.get("theme") or "").strip()
        g = self.bot.get_guild(req["guild_id"])
        if data.get("preset") in design.PRESETS and g:
            theme = preset(data["preset"], self.dz_accent(g))
        if raw:
            try:
                theme.update(json.loads(raw))
            except (ValueError, TypeError):
                raise back(err="Тема — не JSON") from None
        images = [(await self.dz_file(data.get(f"f_{k}")), k) for k in OWN] + [(await self.dz_file(f), "") for f in data.getall("files", [])]
        _, err = await self.dz_reply(req, self.session(request)["u"], data.get("text"), theme or None, data.getall("panels", []), [x for x in images if x[0]])
        raise back(**({"err": err} if err else {"saved": "Отправил семье"}))

    # ---------- API: /api/v1/design (Claude на ПК владельца, tools/design.py) ----------
    def dz_out(self, r, full=False):
        g = self.bot.get_guild(r["guild_id"])
        out = {"id": r["id"], "guild": g.name if g else None, "guild_id": r["guild_id"], "status": r["status"], "ts": r["ts"], "upd": r["upd"]}
        rows = self.bot.db.all("SELECT * FROM design_msg WHERE req_id=? ORDER BY id", r["id"])
        if not full:
            return {**out, "messages": len(rows), "text": (rows[-1]["text"] or "")[:200] if rows else ""}
        if g:
            home = self.dz_home(g)
            out.update(home=home, accent=self.dz_accent(g), theme=self.dz_base(g), own_panels=[k for k in design_demo.PANELS if design.saved(self.bot.db, g.id, k, home)])
        out["messages"] = [{"id": m["id"], "who": m["who"], "text": m["text"], "files": json.loads(m["files"] or "[]"), "draft": self.dz_theme(m), "ts": m["ts"]}
                           for m in rows]
        return out

    async def api_design(self, request, uid, body):
        from core.webapi import jerr, jok
        did, act, name = (request.match_info.get(k) for k in ("did", "act", "name"))
        db = self.bot.db
        if not did:
            rows = db.all("SELECT * FROM design_req WHERE status<>'done' OR ? ORDER BY status IN ('done','draft','human'), upd DESC LIMIT 50",
                          int(request.query.get("all") == "1"))
            return jok(requests=[self.dz_out(r) for r in rows])
        req = db.one("SELECT * FROM design_req WHERE id=?", as_id(did) or 0)
        if not req:
            return jerr("Такого запроса нет", 404)
        if act == "file" and request.method == "GET":
            jpg = self.dz_attached(req, name or "")
            return self.dz_jpg(jpg) if jpg else jerr("Такой картинки в запросе нет", 404)
        if not act and request.method == "GET":
            return jok(request=self.dz_out(req, True), panels=design_demo.names())
        if act != "reply" or request.method != "POST":
            return jerr("Нет такого действия", 404)
        panels, images = body.get("panels") or [], []
        if not isinstance(panels, list) or not isinstance(body.get("images") or [], list):
            return jerr("panels и images — списки")
        for x in (body.get("images") or [])[:FILES_MAX + 1]:
            d = x if isinstance(x, dict) else {"data": x}
            try:
                images.append((base64.b64decode(str(d.get("data") or "").encode(), validate=True), str(d.get("as") or "")))
            except ValueError:
                return jerr("images: картинка — base64")
        mid, err = await self.dz_reply(req, uid, body.get("text"), body.get("theme"), [str(p) for p in panels], images)
        return jerr(err) if err else jok(message=mid, request=self.dz_out(db.one("SELECT * FROM design_req WHERE id=?", req["id"]), True))
