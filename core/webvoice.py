# -*- coding: utf-8 -*-
"""Вкладка «🎙 Войс» сайта: «запись Discord» — голосовые каналы сервера как в Discord, и кто где сидел, кто когда
выключал микрофон/звук, стримил — по секундам, с перемоткой, скоростью и лентой событий. Данные — core/voicelog.
Подмешивается в ког Web (cogs/web.py)."""
import datetime as dt
import html
import json
import time

from aiohttp import web

from . import voicelog
from .parse import as_id

MSK = dt.timezone(dt.timedelta(hours=3))
MAX_RANGE = 24 * 3600


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


CSS = """
.vp{display:grid;grid-template-columns:300px 1fr;gap:16px}
@media(max-width:860px){.vp{grid-template-columns:1fr}}
.vside{background:#2b2d31;border-radius:14px;padding:10px 8px;max-height:640px;overflow:auto;color:#949ba4;
 border:1px solid var(--line)}
.vcat{font-size:11px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;margin:14px 8px 4px}
.vch{display:flex;align-items:center;gap:6px;padding:6px 8px;border-radius:6px;font-weight:600;transition:.2s}
.vch.has{color:#f2f3f5}.vch.empty{opacity:.55}.vch .cnt{margin-left:auto;font-size:11px;opacity:.8}
.vusers{padding-left:22px}
.vu{display:flex;align-items:center;gap:8px;padding:3px 6px;border-radius:6px;color:#dbdee1;font-size:14px;
 animation:vin .35s ease both;transition:background .2s}
.vu.out{animation:vout .3s ease both}
.vu:hover{background:#35373c}.vu.hl{background:rgba(217,178,95,.18);box-shadow:inset 2px 0 0 var(--gold)}
.vu .ava{width:24px;height:24px;border-radius:50%;flex:none;object-fit:cover;background:#5865f2;display:grid;
 place-items:center;color:#fff;font-size:11px;font-weight:700;transition:box-shadow .2s}
.vu.pulse .ava{box-shadow:0 0 0 2px #23a55a,0 0 12px #23a55a}
.vu .nm{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.vu .ic{display:flex;gap:3px;flex:none}.vu .ic svg{width:16px;height:16px}
.live{background:#da373c;color:#fff;font-size:10px;font-weight:800;border-radius:4px;padding:1px 5px;letter-spacing:.03em}
.vmain{display:flex;flex-direction:column;gap:12px;min-width:0}
.vclock{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.vtime{font-size:34px;font-weight:700;font-variant-numeric:tabular-nums;letter-spacing:.02em}
.vdate{color:var(--muted)}
.vctl{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.vctl .btn{padding:9px 14px}.vctl select{width:auto;max-width:100%;min-width:0}
.vtl{position:relative;height:56px;background:var(--bg);border-radius:10px;border:1px solid var(--line);overflow:hidden;
 cursor:pointer}
.vtl canvas{position:absolute;inset:0;width:100%;height:100%}
.vtl .head{position:absolute;top:0;bottom:0;width:2px;background:var(--gold);box-shadow:0 0 10px var(--gold);
 pointer-events:none}
.vtl .ticks{position:absolute;left:0;right:0;bottom:2px;display:flex;justify-content:space-between;
 font-size:10px;color:var(--muted);padding:0 6px;pointer-events:none}
.vfeed{max-height:430px;overflow:auto;border-radius:10px}
.vfeed .ev{display:flex;gap:10px;padding:7px 10px;border-radius:8px;cursor:pointer;transition:.15s;align-items:center}
.vfeed .ev:hover{background:var(--panel2)}.vfeed .ev.now{background:rgba(217,178,95,.14)}
.vfeed .ev.fut{opacity:.4}.vfeed .ev .t{font-variant-numeric:tabular-nums;color:var(--muted);flex:none;width:64px}
.vfeed .ev .ava{width:22px;height:22px;border-radius:50%;flex:none;object-fit:cover;background:#5865f2;display:grid;
 place-items:center;color:#fff;font-size:10px;font-weight:700}
@keyframes vin{from{opacity:0;transform:translateX(-10px) scale(.9)}to{opacity:1;transform:none}}
@keyframes vout{to{opacity:0;transform:translateX(10px) scale(.9)}}
.vstat{display:flex;gap:18px;flex-wrap:wrap;color:var(--muted);font-size:13px}.vstat b{color:var(--text)}
.livedot{width:9px;height:9px;border-radius:50%;background:#da373c;display:inline-block;animation:blink 1.2s infinite}
@keyframes blink{50%{opacity:.25}}
"""

JS = r"""
(function(){
var D=JSON.parse(document.getElementById('vdata').textContent);
var U=D.users, CH=D.channels, S=D.start, E=D.end, EV=D.events, LIVE=D.live;
var MUTE=1,DEAF=2,SMUTE=4,SDEAF=8,STREAM=16,VIDEO=32;
var chById={};CH.forEach(function(c){chById[c.id]=c});
var t=S, playing=false, speed=60, last=null, focus=null, ptr=0, state={};
var I={mic:'<svg viewBox="0 0 24 24" fill="none" stroke="#949ba4" stroke-width="2"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/><path d="M4 4l16 16" stroke="RED"/></svg>',
 hp:'<svg viewBox="0 0 24 24" fill="none" stroke="#949ba4" stroke-width="2"><path d="M4 15v-3a8 8 0 0 1 16 0v3"/><rect x="3" y="14" width="4" height="6" rx="1.5"/><rect x="17" y="14" width="4" height="6" rx="1.5"/><path d="M4 4l16 16" stroke="RED"/></svg>',
 cam:'<svg viewBox="0 0 24 24" fill="none" stroke="#949ba4" stroke-width="2"><rect x="3" y="6" width="13" height="12" rx="2"/><path d="M16 10l5-3v10l-5-3z"/></svg>'};
function ic(k,red){var c=red?'#f23f43':'#949ba4';return I[k].split('#949ba4').join(c).split('RED').join('#f23f43')}
function hms(ts){var d=new Date((ts+10800)*1000);return d.toISOString().substr(11,8)}
function dmy(ts){var d=new Date((ts+10800)*1000);return d.toISOString().substr(8,2)+'.'+d.toISOString().substr(5,2)}
function user(uid){return U[uid]||{n:'id '+uid,a:null}}
function ava(uid){var u=user(uid);if(u.a)return '<img class="ava" src="'+esc(u.a)+'" alt="" loading="lazy" onerror="this.removeAttribute(&quot;src&quot;);this.style.background=&quot;'+col(uid)+'&quot;">';
 return '<div class="ava" style="background:'+col(uid)+'">'+esc((u.n||'?').charAt(0).toUpperCase())+'</div>'}
function col(uid){var h=0;String(uid).split('').forEach(function(c){h=(h*31+c.charCodeAt(0))%360});return 'hsl('+h+',55%,45%)'}
function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function cn(id){var c=chById[id];return c?c.name:'канал'}
var TXT={join:'зашёл(а) в',leave:'вышел(а) из',mute:'выключил(а) микрофон',unmute:'включил(а) микрофон',
 deaf:'выключил(а) звук',undeaf:'включил(а) звук',smute:'замьючен(а) сервером',sunmute:'размьючен(а) сервером',
 sdeaf:'заглушен(а) сервером',sundeaf:'снова слышит (сервер)',stream:'начал(а) стрим',unstream:'закончил(а) стрим',
 video:'включил(а) камеру',unvideo:'выключил(а) камеру'};
var EM={join:'🟢',leave:'🔴',move:'🔀',mute:'🎙️',unmute:'🎙️',deaf:'🎧',undeaf:'🎧',smute:'⛔',sunmute:'✅',sdeaf:'⛔',
 sundeaf:'✅',stream:'📺',unstream:'📺',video:'📹',unvideo:'📹'};
// склеиваем «вышел + зашёл» в одну секунду в «перешёл»
var FEED=[];
for(var i=0;i<EV.length;i++){var e=EV[i],n=EV[i+1];
 if(e[3]==='leave'&&n&&n[3]==='join'&&n[1]===e[1]&&Math.abs(n[0]-e[0])<1.5){FEED.push({ts:n[0],uid:e[1],k:'move',a:e[2],b:n[2],i:i+1});i++;continue}
 FEED.push({ts:e[0],uid:e[1],k:e[3],a:e[2],i:i})}
function feedText(f){var nm='<b>'+esc(user(f.uid).n)+'</b> ';
 if(f.k==='move')return nm+'перешёл(а) «'+esc(cn(f.a))+'» → «'+esc(cn(f.b))+'»';
 if(f.k==='join'||f.k==='leave')return nm+TXT[f.k]+' «'+esc(cn(f.a))+'»';return nm+TXT[f.k]+' <span class="muted">· '+esc(cn(f.a))+'</span>'}
function reset(){state={};for(var k in D.init){state[k]=[D.init[k][0],D.init[k][1]]}ptr=0}
function step(e){var uid=String(e[1]),k=e[3];
 if(k==='join'){state[uid]=[e[2],e[4]]}else if(k==='leave'){if(state[uid]&&state[uid][0]===e[2])delete state[uid]}
 else{var fl={mute:[MUTE,1],unmute:[MUTE,0],deaf:[DEAF,1],undeaf:[DEAF,0],smute:[SMUTE,1],sunmute:[SMUTE,0],sdeaf:[SDEAF,1],
  sundeaf:[SDEAF,0],stream:[STREAM,1],unstream:[STREAM,0],video:[VIDEO,1],unvideo:[VIDEO,0]}[k];
  if(fl){var c=state[uid]||(state[uid]=[e[2],0]);c[0]=e[2];c[1]=fl[1]?(c[1]|fl[0]):(c[1]&~fl[0])}}}
var recent={};
function seek(to){if(to<t)reset();
 while(ptr<EV.length&&EV[ptr][0]<=to){step(EV[ptr]);if(to-EV[ptr][0]<2)recent[EV[ptr][1]]=performance.now();ptr++}
 t=to}
// ---------- отрисовка каналов ----------
var side=document.getElementById('vside'),els={},hideEmpty=false;
function build(){var h='',lastCat=null;CH.forEach(function(c){if(c.cat!==lastCat){lastCat=c.cat;h+='<div class="vcat">'+esc(c.cat||'Без категории')+'</div>'}
 h+='<div class="vchw" data-c="'+c.id+'"><div class="vch empty" id="ch'+c.id+'"><span>🔊</span><span>'+esc(c.name)+'</span><span class="cnt"></span></div><div class="vusers" id="cu'+c.id+'"></div></div>'});
 side.innerHTML=h}
function rowHTML(uid,fl){var s='',u=user(uid);
 if(fl&STREAM)s+='<span class="live">LIVE</span>';if(fl&VIDEO)s+=ic('cam',0);
 if(fl&(MUTE|SMUTE))s+=ic('mic',fl&SMUTE);if(fl&(DEAF|SDEAF))s+=ic('hp',fl&SDEAF);
 return ava(uid)+'<span class="nm">'+esc(u.n)+(u.b?' <span class="pill" style="font-size:10px">БОТ</span>':'')+'</span><span class="ic">'+s+'</span>'}
function render(){var by={};for(var uid in state){var c=state[uid][0];(by[c]=by[c]||[]).push(uid)}
 var now=performance.now(),total=0;
 CH.forEach(function(c){var box=document.getElementById('cu'+c.id);if(!box)return;var want=by[c.id]||[];total+=want.length;
  var head=document.getElementById('ch'+c.id);head.className='vch '+(want.length?'has':'empty');
  head.querySelector('.cnt').textContent=want.length?want.length+(c.limit?'/'+c.limit:''):'';
  head.parentNode.style.display=(hideEmpty&&!want.length)?'none':'';
  var have={};Array.prototype.forEach.call(box.children,function(el){if(!el.classList.contains('out'))have[el.dataset.u]=el});
  for(var u in have){if(want.indexOf(u)<0){var el=have[u];el.classList.add('out');(function(x){setTimeout(function(){x.remove()},300)})(el)}}
  want.sort(function(a,b){return user(a).n.localeCompare(user(b).n)}).forEach(function(u){var fl=state[u][1],el=have[u];
   if(!el){el=document.createElement('div');el.className='vu';el.dataset.u=u;box.appendChild(el)}
   var html=rowHTML(u,fl);if(el.dataset.h!==html){el.innerHTML=html;el.dataset.h=html}
   el.classList.toggle('hl',focus===u);el.classList.toggle('pulse',recent[u]&&now-recent[u]<1500)});});
 document.getElementById('vtime').textContent=hms(t);document.getElementById('vdate').textContent=dmy(t)+' · МСК';
 document.getElementById('vcount').textContent=total;window.vcur=t;window.vS=S;window.vE=E;
 var p=(t-S)/Math.max(1,E-S);document.getElementById('vhead').style.left=(p*100)+'%';
 feedMark()}
// ---------- лента ----------
var feed=document.getElementById('vfeed'),fels=[];
function buildFeed(){var h='';FEED.forEach(function(f,j){if(focus&&String(f.uid)!==focus)return;
 h+='<div class="ev" data-j="'+j+'" data-ts="'+f.ts+'"><span class="t">'+hms(f.ts)+'</span><span>'+EM[f.k]+'</span>'+ava(f.uid)+'<span>'+feedText(f)+'</span></div>'});
 feed.innerHTML=h||'<div class="muted" style="padding:10px">За этот отрезок событий нет</div>';fels=Array.prototype.slice.call(feed.children);
 fels.forEach(function(el){el.onclick=function(){go(+el.dataset.ts);}})}
var lastNow=null;
function feedMark(){var cur=null;fels.forEach(function(el){var ts=+el.dataset.ts;el.classList.toggle('fut',ts>t);if(ts<=t)cur=el});
 if(lastNow)lastNow.classList.remove('now');if(cur){cur.classList.add('now');if(playing&&cur!==lastNow){var r=cur.offsetTop-feed.offsetTop-feed.clientHeight/2;feed.scrollTop=r}}lastNow=cur}
// ---------- шкала ----------
var cv=document.getElementById('vcv');
function drawTL(){var w=cv.clientWidth,h=cv.clientHeight,dpr=window.devicePixelRatio||1;cv.width=w*dpr;cv.height=h*dpr;
 var x=cv.getContext('2d');x.scale(dpr,dpr);var n=Math.max(40,Math.floor(w/4)),bins=new Array(n).fill(0),occ=new Array(n).fill(0);
 EV.forEach(function(e){var b=Math.min(n-1,Math.floor((e[0]-S)/(E-S)*n));if(b>=0)bins[b]++});
 var st={};for(var k in D.init)st[k]=1;var p=0;for(var b=0;b<n;b++){var te=S+(b+1)*(E-S)/n;while(p<EV.length&&EV[p][0]<=te){var e=EV[p];if(e[3]==='join')st[e[1]]=1;else if(e[3]==='leave')delete st[e[1]];p++}occ[b]=Object.keys(st).length}
 var mo=Math.max.apply(null,occ.concat([1])),mb=Math.max.apply(null,bins.concat([1])),bw=w/n;
 var g=x.createLinearGradient(0,0,0,h);g.addColorStop(0,'rgba(217,178,95,.55)');g.addColorStop(1,'rgba(217,178,95,.05)');
 x.fillStyle=g;x.beginPath();x.moveTo(0,h);occ.forEach(function(o,i){x.lineTo(i*bw,h-6-(h-16)*o/mo)});x.lineTo(w,h);x.fill();
 x.fillStyle='rgba(88,101,242,.9)';bins.forEach(function(c,i){if(c){var bh=Math.max(2,10*c/mb);x.fillRect(i*bw,0,Math.max(1,bw-1),bh)}})}
function go(ts){ts=Math.max(S,Math.min(E,ts));seek(ts);render()}
window.vgo=go;
document.getElementById('vtl').addEventListener('click',function(ev){var r=this.getBoundingClientRect();go(S+(ev.clientX-r.left)/r.width*(E-S))});
var drag=false;document.getElementById('vtl').addEventListener('pointerdown',function(){drag=true});
window.addEventListener('pointerup',function(){drag=false});
document.getElementById('vtl').addEventListener('pointermove',function(ev){if(!drag)return;var r=this.getBoundingClientRect();go(S+(ev.clientX-r.left)/r.width*(E-S))});
// ---------- кнопки ----------
var pb=document.getElementById('vplay');
function setPlay(p){playing=p;pb.textContent=p?'⏸ Пауза':'▶ Играть';last=null;if(p)requestAnimationFrame(tick)}
pb.onclick=function(){if(t>=E&&!LIVE)go(S);setPlay(!playing)};
document.getElementById('vspeed').onchange=function(){speed=+this.value};
document.getElementById('vprev').onclick=function(){for(var i=FEED.length-1;i>=0;i--)if(FEED[i].ts<t-0.5){go(FEED[i].ts);return}go(S)};
document.getElementById('vnext').onclick=function(){for(var i=0;i<FEED.length;i++)if(FEED[i].ts>t+0.5){go(FEED[i].ts);return}};
document.getElementById('vempty').onchange=function(){hideEmpty=this.checked;render()};
document.getElementById('vwho').onchange=function(){focus=this.value||null;buildFeed();render()};
function tick(ts){if(!playing)return;if(last!==null){var nt=t+(ts-last)/1000*speed;if(nt>=E){if(LIVE){nt=E}else{go(E);setPlay(false);return}}go(nt)}last=ts;requestAnimationFrame(tick)}
document.addEventListener('keydown',function(e){if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT'||e.target.tagName==='TEXTAREA')return;
 if(e.code==='Space'){e.preventDefault();pb.click()}if(e.code==='ArrowRight')document.getElementById('vnext').click();if(e.code==='ArrowLeft')document.getElementById('vprev').click()});
// ---------- живой режим: подтягиваем новые события ----------
if(LIVE){setInterval(function(){fetch(D.feed+'&since='+(EV.length?EV[EV.length-1][0]:S),{credentials:'same-origin'}).then(function(r){return r.json()}).then(function(d){
 Object.assign(U,d.users||{});var atEnd=t>=E-2;(d.events||[]).forEach(function(e){EV.push(e);FEED.push({ts:e[0],uid:e[1],k:e[3],a:e[2]})});
 E=Math.max(E,d.now||E);if(atEnd)go(E);buildFeed();drawTL();render()}).catch(function(){})},10000)}
build();reset();seek(LIVE?E:(D.at?Math.min(E,Math.max(S,D.at-2)):S));buildFeed();drawTL();render();if(LIVE)feed.scrollTop=feed.scrollHeight;window.addEventListener('resize',drawTL);
if(!LIVE)setPlay(false)})();
"""


def sid(x):
    """ID Discord — строкой: в JS числа больше 2^53 округляются (…041 → …040) и имя/канал не находится."""
    return None if x is None else str(x)


def sev(e):
    """Событие [ts, uid, канал, вид, флаги] — с ID строками."""
    return [e[0], sid(e[1]), sid(e[2]), e[3], e[4]]


class VoicePages:
    """Вкладка «Войс» и данные для проигрывателя."""

    def voice_channels(self, g):
        out = []
        cats = sorted(getattr(g, "categories", []) or [], key=lambda c: c.position)
        seen = set()
        groups = [(None, [c for c in getattr(g, "voice_channels", []) or [] if not getattr(c, "category", None)])]
        groups += [(cat, [c for c in getattr(cat, "voice_channels", []) or []]) for cat in cats]
        for cat, chans in groups:
            for c in sorted(chans, key=lambda c: c.position):
                if c.id in seen:
                    continue
                seen.add(c.id)
                out.append({"id": sid(c.id), "name": c.name, "cat": getattr(cat, "name", "") if cat else "",
                            "limit": int(getattr(c, "user_limit", 0) or 0)})
        return out

    def voice_users(self, g, uids):
        out = {}
        for uid in uids:
            try:
                uid = int(uid)
            except (TypeError, ValueError):
                continue
            m = g.get_member(uid)
            if m:
                av = getattr(getattr(m, "display_avatar", None), "url", None)
                out[str(uid)] = {"n": str(m.display_name), "a": str(av) if av else None,
                                 "b": getattr(m, "bot", False) is True}
            else:
                out[str(uid)] = {"n": f"ушёл с сервера ({uid})", "a": None}
        return out

    def voice_range(self, q):
        """Отрезок из параметров (?day=ГГГГ-ММ-ДД&from=ЧЧ:ММ&to=ЧЧ:ММ) → (начало, конец, живой ли)."""
        now = time.time()
        at = as_id(q.get("at"))
        if at:  # «▶» из журнала: ±45 минут вокруг момента
            t = float(min(at, now))
            return max(0, t - 2700), min(now, t + 2700), False
        day = str(q.get("day") or "")
        if not day:
            hrs = q.get("h", "3")
            hrs = int(hrs) if str(hrs).isdecimal() and 1 <= int(hrs) <= 24 else 3
            return now - hrs * 3600, now, True
        try:
            d = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=MSK)
        except ValueError:
            return now - 3 * 3600, now, True

        def hm(v, default):
            for raw in (v, default):
                try:
                    h, m = str(raw).split(":")[:2]
                    return max(0, min(86399, int(h) * 3600 + int(m) * 60))
                except (TypeError, ValueError):
                    continue
            return 0
        a = d.timestamp() + hm(q.get("from"), "00:00")
        b = d.timestamp() + hm(q.get("to"), "23:59") + 59
        if b <= a:
            b = a + 3600
        b = min(b, a + MAX_RANGE, now)
        return a, b, False

    def voice_origin(self, g):
        """Пометка: старая история поднята из журнала действий (точность та же, но серверный мут — без канала)."""
        try:
            t = int(self.bot.db.gget(g.id, "backfill:from") or 0)
        except (TypeError, ValueError):
            t = 0
        if not t:
            return ""
        d = time.strftime("%d.%m", time.gmtime(t + 3 * 3600))
        return f" История до включения записи восстановлена из журнала действий (с {d})."

    # ---------- доступ: запись войса видят и старший состав / совет (не только те, кто управляет семьёй) ----------
    def can_voice(self, g, uid):
        from core import config
        m = g.get_member(uid)
        if not m:
            return False
        return self.can_manage(g, uid) or bool(self.bot.has(m, config.LEAD + ["senior"]))

    def voice_guild(self, request, sess):
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        if not g or g not in self.bot.home_guilds or not self.can_voice(g, sess["u"]):
            raise web.HTTPFound("/")
        return g

    async def h_voice_page(self, request):
        """/voice/<id> — запись войса для старшего состава и совета (отдельная страница, без панели управления)."""
        sess = self.need(request)
        g = self.voice_guild(request, sess)
        self.q = request.query
        body = (f'<div class="mod-h" style="margin-bottom:12px"><h1>🎙 Запись войса · {esc(g.name)}</h1>'
                f'<a class="btn ghost" href="/me/{g.id}">↩️ Мой профиль</a></div>'
                + self.t_voice(g, sess, base=f"/voice/{g.id}"))
        return self.html(self.page_of("Запись войса", body, sess))

    def t_voice(self, g, sess, base=None):
        voicelog.ensure(self.bot.db)
        own = base is not None
        base = base or f"/g/{g.id}"
        q = self.q
        a, b, live = self.voice_range(q)
        data = voicelog.replay(self.bot.db, g.id, a, b)
        uids = set(data["init"]) | {e[1] for e in data["events"]}
        payload = {"start": a, "end": b, "live": live, "init": {k: [sid(v[0]), v[1]] for k, v in data["init"].items()},
                   "events": [sev(e) for e in data["events"]],
                   "channels": self.voice_channels(g), "users": self.voice_users(g, uids),
                   "feed": f"{base}/voice.json?x=1",
                   "at": float(as_id(q.get("at"))) if as_id(q.get("at")) else None}
        blob = json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c")  # ник «<!--<script>» иначе ломает разбор страницы
        day = esc(q.get("day") or dt.datetime.fromtimestamp(time.time(), MSK).strftime("%Y-%m-%d"))
        hours = "".join(f'<option value="{h}"{" selected" if str(q.get("h", "3")) == str(h) else ""}>{h} ч</option>'
                        for h in (1, 3, 6, 12, 24))
        people = sorted({uid: u["n"] for uid, u in payload["users"].items()}.items(), key=lambda x: x[1].lower())
        who = '<option value="">Все</option>' + "".join(f'<option value="{u}">{esc(n)}</option>' for u, n in people)
        n_ev = len(data["events"])
        controls = (
            f'<form class="card filters" method="get" action="{base}">'
            + ("" if own else '<input type="hidden" name="tab" value="voice">') +
            f'<div><label class="f small">Живой режим: последние</label><select name="h">{hours}</select></div>'
            f'<div><button class="btn ghost" type="submit">🔴 Сейчас</button></div>'
            f'<div><label class="f small">или день</label><input type="date" name="day" value="{day if q.get("day") else ""}">'
            f'</div><div><label class="f small">с</label><input type="time" name="from" value="{esc(q.get("from", "18:00"))}">'
            f'</div><div><label class="f small">до</label><input type="time" name="to" value="{esc(q.get("to", "23:59"))}">'
            f'</div><button class="btn" type="submit">⏪ Запись</button></form>')
        player = (
            f'<div class="card"><div class="vclock"><div><div class="vtime" id="vtime">--:--:--</div><div class="vdate" '
            f'id="vdate"></div></div><div class="vstat">{"<span><span class=livedot></span> <b>LIVE</b></span>" if live else ""}'
            f'<span>в войсе: <b id="vcount">0</b></span><span>событий: <b>{n_ev}</b></span></div></div>'
            f'<div class="vtl" id="vtl" style="margin-top:12px"><canvas id="vcv"></canvas><div class="head" id="vhead"></div>'
            f'<div class="ticks"><span>{esc(dt.datetime.fromtimestamp(a, MSK).strftime("%H:%M"))}</span><span>'
            f'{esc(dt.datetime.fromtimestamp((a + b) / 2, MSK).strftime("%H:%M"))}</span><span>'
            f'{esc(dt.datetime.fromtimestamp(b, MSK).strftime("%H:%M"))}</span></div></div>'
            f'<div class="vctl" style="margin-top:12px"><button class="btn ghost" id="vprev" type="button">⏮</button>'
            f'<button class="btn" id="vplay" type="button">▶ Играть</button><button class="btn ghost" id="vnext" '
            f'type="button">⏭</button><select id="vspeed"><option value="1">×1 (как было)</option><option value="10">×10'
            f'</option><option value="60" selected>×60 (минута за секунду)</option><option value="300">×300</option>'
            f'<option value="1800">×1800</option></select><select id="vwho">{who}</select><label class="muted small">'
            f'<input type="checkbox" id="vempty"> скрыть пустые</label></div></div>'
            f'<div class="vp"><div class="vside" id="vside"></div><div class="vmain"><div class="card" style="padding:'
            f'8px"><div class="vfeed" id="vfeed"></div></div><p class="muted small">Пробел — пауза, ← → — к событию. '
            f'Клик по шкале или событию — перемотка. Жёлтая заливка на шкале — сколько людей в войсе, синие '
            f'черточки — события.{self.voice_origin(g)}</p></div></div>'
            f'<div class="card" style="margin-top:16px"><div class="mod-h"><h2>🧭 Кто где был</h2><span class="muted small">'
            f'полоса — канал, штриховка — микрофон выключен, клик — перемотка</span></div><div class="gantt" id="vgantt">'
            f'</div><div class="glegend" id="vlegend"></div></div>')
        return (f'<style>{CSS}{GANTT_CSS}</style>{controls}{player}<script type="application/json" id="vdata">{blob}'
                f'</script><script>{JS}</script><script>{GANTT_JS}</script>')

    async def h_voice_json(self, request):
        """Живой режим: новые события после since."""
        sess = self.need(request)
        g = self.voice_guild(request, sess)
        voicelog.ensure(self.bot.db)
        try:
            since = float(request.query.get("since") or 0)
        except ValueError:
            since = 0
        since = max(since, time.time() - 3600)
        rows = self.bot.db.all("SELECT user_id, channel_id, kind, flags, ts FROM voice_ev WHERE guild_id=? AND ts>? "
                               "AND kind NOT IN ('snap','here') ORDER BY ts, id LIMIT 2000", g.id, since)
        # время — как в базе, без округления: по нему браузер спрашивает «что новее», и округлённое событие приходило бы снова
        evs = [[r["ts"], r["user_id"], r["channel_id"], r["kind"], r["flags"] or 0] for r in rows]
        return web.json_response({"now": time.time(), "events": [sev(e) for e in evs],
                                  "users": self.voice_users(g, {e[1] for e in evs})})

GANTT_CSS = """
.gantt{position:relative;margin-top:10px;display:flex;flex-direction:column;gap:6px}
.grow{display:grid;grid-template-columns:150px 1fr;gap:10px;align-items:center}
.gname{font-size:13px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gtrack{position:relative;height:20px;border-radius:6px;background:var(--bg);overflow:hidden;cursor:pointer}
.gseg{position:absolute;top:2px;bottom:2px;border-radius:4px;opacity:.9;transition:opacity .15s,transform .15s;
 animation:grow .8s cubic-bezier(.2,.7,.2,1) both;transform-origin:left}
.gseg:hover{opacity:1;transform:scaleY(1.25);z-index:2}
.gseg.m{background-image:repeating-linear-gradient(45deg,rgba(0,0,0,.35) 0 4px,transparent 4px 8px)!important}
.gcur{position:absolute;top:0;bottom:0;width:2px;background:var(--gold);box-shadow:0 0 8px var(--gold);pointer-events:none;
 left:150px;transition:left .1s linear}
.gsum{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-top:12px}
.gsum div{background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:10px 12px;display:flex;
 flex-direction:column;animation:fadeUp .5s both}
.gsum span{font-size:12px;color:var(--muted)}.gsum b{font-size:17px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gsum i{font-style:normal;font-size:12px;color:var(--gold2)}
.glegend{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px;font-size:12px;color:var(--muted)}
.glegend span{display:flex;align-items:center;gap:6px}.glegend i{width:12px;height:12px;border-radius:3px;display:inline-block}
@media(max-width:560px){.grow{grid-template-columns:90px 1fr}}
"""

GANTT_JS = r"""
(function(){
var D=JSON.parse(document.getElementById('vdata').textContent),S=D.start,E=D.end,box=document.getElementById('vgantt');
if(!box)return;var chName={};D.channels.forEach(function(c){chName[c.id]=c.name});
var PAL=['#d9b25f','#5865f2','#3ecf8e','#f0616d','#a970ff','#2bc4e8','#ff9f43','#ff6bcb','#9be15d','#f9d71c','#6c8cff','#00d2a8'],cIdx={};
D.channels.forEach(function(c,i){cIdx[c.id]=i});
function col(id){var i=cIdx[id];return i===undefined?'#8d97ab':PAL[i%PAL.length]}
function hms(ts){return new Date((ts+10800)*1000).toISOString().substr(11,5)}
var cur={},segs={};function open(u,ch,fl,ts){cur[u]={ch:ch,fl:fl,ts:ts}}
function close(u,ts){var c=cur[u];if(!c)return;if(ts>c.ts)(segs[u]=segs[u]||[]).push({a:c.ts,b:ts,ch:c.ch,m:!!(c.fl&5)});delete cur[u]}
for(var k in D.init)open(k,D.init[k][0],D.init[k][1],S);
D.events.forEach(function(e){var u=String(e[1]),k=e[3],ts=e[0];
 if(k==='join'){close(u,ts);open(u,e[2],e[4],ts)}else if(k==='leave'){close(u,ts)}
 else if(cur[u]){var fl=e[4];if(fl!==cur[u].fl){var ch=cur[u].ch;close(u,ts);open(u,ch,fl,ts)}}});
for(var u in cur)close(u,E);
var users=Object.keys(segs).sort(function(a,b){var ta=segs[a].reduce(function(s,x){return s+x.b-x.a},0),tb=segs[b].reduce(function(s,x){return s+x.b-x.a},0);return tb-ta});
if(!users.length){box.innerHTML='<div class="muted">За этот отрезок в войсе никого не было</div>';return}
var used={},h='';users.forEach(function(u){var n=(D.users[u]||{}).n||('id '+u);
 h+='<div class="grow"><div class="gname" title="'+n.replace(/"/g,'&quot;')+'">'+n.replace(/</g,'&lt;')+'</div><div class="gtrack" data-u="'+u+'">';
 segs[u].forEach(function(s,i){used[s.ch]=1;var l=(s.a-S)/(E-S)*100,w=Math.max(.3,(s.b-s.a)/(E-S)*100);
  h+='<div class="gseg'+(s.m?' m':'')+'" style="left:'+l+'%;width:'+w+'%;background:'+col(s.ch)+';animation-delay:'+(i*0.02)+'s" title="'+
  ((chName[s.ch]||'канал')+' · '+hms(s.a)+'–'+hms(s.b)+(s.m?' · микрофон выкл':'')).replace(/"/g,'&quot;')+'" data-a="'+s.a+'"></div>'});
 h+='</div></div>'});
box.innerHTML=h+'<div class="gcur" id="gcur"></div>';
// сводка отрезка: пик, дольше всех, самый людный канал
(function(){var pts=[];users.forEach(function(u){segs[u].forEach(function(s){pts.push([s.a,1]);pts.push([s.b,-1])})});
 pts.sort(function(a,b){return a[0]-b[0]||a[1]-b[1]});var c=0,best=0,bt=S;pts.forEach(function(p){c+=p[1];if(c>best){best=c;bt=p[0]}});
 var top=users[0],tsec=segs[top].reduce(function(s,x){return s+x.b-x.a},0),byCh={};
 users.forEach(function(u){segs[u].forEach(function(s){byCh[s.ch]=(byCh[s.ch]||0)+s.b-s.a})});
 var chTop=Object.keys(byCh).sort(function(a,b){return byCh[b]-byCh[a]})[0];
 function hm(sec){sec=Math.round(sec);return sec>=3600?Math.floor(sec/3600)+' ч '+Math.floor(sec%3600/60)+' мин':Math.floor(sec/60)+' мин'}
 var nm=((D.users[top]||{}).n||'').replace(/</g,'&lt;');
 var sum=document.createElement('div');sum.className='gsum';
 sum.innerHTML='<div><span>👥 Пик</span><b>'+best+' чел.</b><i>в '+hms(bt)+'</i></div><div><span>⏱ Дольше всех</span><b>'+nm+'</b><i>'+hm(tsec)+'</i></div>'+
  '<div><span>🔊 Самый людный канал</span><b>'+((chName[chTop]||'канал').replace(/</g,'&lt;'))+'</b><i>'+hm(byCh[chTop])+' на всех</i></div>'+
  '<div><span>🙋 Заходили</span><b>'+users.length+' чел.</b><i>за отрезок</i></div>';
 box.parentNode.insertBefore(sum,box)})();
document.getElementById('vlegend').innerHTML=Object.keys(used).map(function(c){return '<span><i style="background:'+col(c)+'"></i>'+(chName[c]||'канал').replace(/</g,'&lt;')+'</span>'}).join('');
box.addEventListener('click',function(e){var tr=e.target.closest('.gtrack');if(!tr||!window.vgo)return;var r=tr.getBoundingClientRect();
 window.vgo(S+(e.clientX-r.left)/r.width*(E-S));document.getElementById('vtime').scrollIntoView({behavior:'smooth',block:'center'})});
var gc=document.getElementById('gcur');function loop(){var t=window.vcur||S,tr=box.querySelector('.gtrack');if(tr){var br=box.getBoundingClientRect(),r=tr.getBoundingClientRect();
 gc.style.left=(r.left-br.left+(t-S)/(E-S)*r.width)+'px'}requestAnimationFrame(loop)}loop();
})();
"""
