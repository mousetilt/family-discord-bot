# -*- coding: utf-8 -*-
"""«Живой» вид сайта: переливающийся фон, плавное появление карточек, подсветка за курсором, счётчики цифр,
печатающийся подкол Швейцара, полоска загрузки при переходах. Всё уважает «уменьшить движение» в системе."""

CSS = r"""
html{scroll-behavior:smooth}::selection{background:rgba(217,178,95,.35)}
body{position:relative;overflow-x:hidden}
body:before,body:after{content:"";position:fixed;z-index:-1;pointer-events:none;border-radius:50%;filter:blur(90px);opacity:.22}
body:before{width:620px;height:620px;left:-160px;top:-180px;background:radial-gradient(closest-side,#d9b25f,transparent);
 animation:drift1 26s ease-in-out infinite alternate}
body:after{width:700px;height:700px;right:-220px;bottom:-260px;background:radial-gradient(closest-side,#5865f2,transparent);
 animation:drift2 32s ease-in-out infinite alternate}
@keyframes drift1{to{transform:translate(220px,160px) scale(1.15)}}
@keyframes drift2{to{transform:translate(-260px,-180px) scale(1.1)}}
.card{animation:fadeUp .55s cubic-bezier(.2,.7,.2,1) both;position:relative;
 background:radial-gradient(600px circle at var(--mx,-999px) var(--my,-999px),rgba(217,178,95,.07),transparent 40%),var(--panel);
 transition:border-color .25s,transform .25s,box-shadow .25s}
.card:hover{border-color:rgba(217,178,95,.28)}
a.card:hover,.feat-c:hover,.srv:hover{transform:translateY(-3px);box-shadow:0 12px 30px rgba(0,0,0,.35)}
@keyframes fadeUp{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.btn{position:relative;overflow:hidden;transition:transform .15s,background .2s,box-shadow .2s}
.btn:active{transform:scale(.97)}
.btn:after{content:"";position:absolute;top:0;left:-60%;width:40%;height:100%;
 background:linear-gradient(100deg,transparent,rgba(255,255,255,.35),transparent);transform:skewX(-20deg);transition:left .6s}
.btn:hover:after{left:130%}
.btn.discord{box-shadow:0 8px 24px rgba(88,101,242,.35)}.btn.discord:hover{box-shadow:0 10px 30px rgba(88,101,242,.55)}
.brand .logo,.hero .logo{animation:float 4s ease-in-out infinite}
@keyframes float{50%{transform:translateY(-5px) rotate(-4deg)}}
.hero .logo{box-shadow:0 20px 60px rgba(217,178,95,.35)}
.hero h1{background:linear-gradient(90deg,#fff,#f1d18a,#fff);background-size:200% auto;-webkit-background-clip:text;
 background-clip:text;color:transparent;animation:shine 6s linear infinite}
@keyframes shine{to{background-position:200% center}}
.side a{transition:background .2s,transform .2s}.side a:hover{transform:translateX(3px)}
.sw span{transition:background .25s}.sw span:before{transition:transform .25s cubic-bezier(.3,1.6,.5,1)}
.meter i{animation:grow 1s cubic-bezier(.2,.7,.2,1) both;transform-origin:left}
@keyframes grow{from{transform:scaleX(0)}}
.bars div{animation:rise .8s cubic-bezier(.2,.7,.2,1) both;transform-origin:bottom}
@keyframes rise{from{transform:scaleY(0)}}
.flash{animation:slideIn .45s cubic-bezier(.2,.7,.2,1) both}
@keyframes slideIn{from{opacity:0;transform:translateY(-10px)}}
.stat{font-variant-numeric:tabular-nums}
#loadbar{position:fixed;top:0;left:0;height:3px;width:0;z-index:99;background:linear-gradient(90deg,#d9b25f,#f1d18a,#5865f2);
 box-shadow:0 0 12px #d9b25f;transition:width .3s,opacity .3s}
/* приветствие */
.hello{position:relative;border-radius:20px;padding:2px;margin-bottom:18px;background:linear-gradient(120deg,
 #d9b25f,#5865f2,#3ecf8e,#d9b25f);background-size:300% 300%;animation:hue 10s ease infinite,fadeUp .6s both}
@keyframes hue{50%{background-position:100% 50%}}
.hello-in{border-radius:18px;background:linear-gradient(160deg,#171c28,#11151e);padding:22px 24px}
.hi{font-size:30px;font-weight:700;letter-spacing:-.01em}
.wave{display:inline-block;transform-origin:70% 70%;animation:wave 2.4s ease-in-out infinite}
@keyframes wave{0%,60%,100%{transform:rotate(0)}10%,30%{transform:rotate(14deg)}20%{transform:rotate(-8deg)}40%{transform:rotate(-4deg)}50%{transform:rotate(10deg)}}
.jab{display:flex;gap:10px;align-items:flex-start;margin-top:10px;font-size:16px;color:#cfd5e2;min-height:26px}
.jab .hat{flex:none;filter:drop-shadow(0 2px 6px rgba(217,178,95,.5))}
.typed.on:after{content:"▍";color:var(--gold);animation:blink 1s steps(1) infinite;margin-left:1px}
@keyframes blink{50%{opacity:0}}
.chips{display:flex;flex-wrap:wrap;gap:10px;margin-top:16px}
.chip{background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.07);border-radius:12px;padding:8px 12px;
 display:flex;flex-direction:column;min-width:120px;backdrop-filter:blur(6px);animation:fadeUp .5s both}
.chip span{font-size:12px;color:var(--muted)}.chip b{font-size:17px}
@media(max-width:560px){.hi{font-size:23px}.chip{min-width:calc(50% - 5px)}}
@media(prefers-reduced-motion:reduce){*,*:before,*:after{animation:none!important;transition:none!important}}
"""

JS = r"""
(function(){
var reduce=window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches;
// карточки появляются по очереди
var cards=document.querySelectorAll('.card,.chip');for(var i=0;i<cards.length&&i<40;i++){cards[i].style.animationDelay=(i*0.035)+'s'}
// подсветка за курсором
document.addEventListener('pointermove',function(e){var c=e.target.closest&&e.target.closest('.card');if(!c)return;
 var r=c.getBoundingClientRect();c.style.setProperty('--mx',(e.clientX-r.left)+'px');c.style.setProperty('--my',(e.clientY-r.top)+'px')});
// цифры «набегают»
if(!reduce){document.querySelectorAll('.stat,.nums b,.chip b').forEach(function(el){var txt=el.textContent.trim();
 var m=txt.match(/^(\d+)(.*)$/);if(!m||el.children.length)return;var target=parseInt(m[1],10),tail=m[2];
 if(/^[.:,\d]/.test(tail))return;
 if(!target||target>1e9)return;var t0=null,dur=900+Math.min(700,target);el.textContent='0'+tail;
 function f(ts){if(!t0)t0=ts;var p=Math.min(1,(ts-t0)/dur),v=Math.round(target*(1-Math.pow(1-p,3)));
  el.textContent=v.toLocaleString('ru-RU')+tail;if(p<1)requestAnimationFrame(f)}requestAnimationFrame(f)})}
// подкол Швейцара печатается
document.querySelectorAll('.typed').forEach(function(el){if(reduce)return;var s=el.dataset.text||el.textContent;el.textContent='';
 el.classList.add('on');var i=0;setTimeout(function step(){el.textContent=s.slice(0,++i);if(i<s.length)setTimeout(step,18+Math.random()*30);
 else setTimeout(function(){el.classList.remove('on')},2500)},500)});
// пасхалка: 5 кликов по шляпе или код Konami — шляпный дождь 🎩
function rain(){if(reduce)return;for(var i=0;i<40;i++){(function(i){var h=document.createElement('div');h.textContent=['🎩','🎩','✨','👑'][i%4];
 h.style.cssText='position:fixed;top:-40px;left:'+(Math.random()*100)+'vw;font-size:'+(18+Math.random()*26)+'px;z-index:98;pointer-events:none;transition:transform '+(2+Math.random()*2)+'s linear,opacity .5s;';
 document.body.appendChild(h);setTimeout(function(){h.style.transform='translateY(110vh) rotate('+(Math.random()*720-360)+'deg)'},30+i*40);
 setTimeout(function(){h.remove()},5000)})(i)}}
var clicks=0,ct=null;document.querySelectorAll('.brand .logo,.hero .logo').forEach(function(l){l.style.cursor='pointer';
 l.addEventListener('click',function(e){e.preventDefault();clicks++;clearTimeout(ct);ct=setTimeout(function(){clicks=0},900);if(clicks>=5){clicks=0;rain()}})});
var K=[38,38,40,40,37,39,37,39,66,65],kp=0;document.addEventListener('keydown',function(e){kp=(e.keyCode===K[kp])?kp+1:0;if(kp===K.length){kp=0;rain()}});
// полоска загрузки при переходах
var bar=document.createElement('div');bar.id='loadbar';document.body.appendChild(bar);
function go(){bar.style.opacity=1;bar.style.width='35%';setTimeout(function(){bar.style.width='75%'},350)}
document.addEventListener('click',function(e){var a=e.target.closest&&e.target.closest('a');if(a&&a.href&&!a.target&&a.origin===location.origin&&!e.ctrlKey&&!e.metaKey&&a.getAttribute('href').charAt(0)!=='#')go()});
// картинка больше предела — говорим сразу, до отправки: сервер такую форму не примет целиком
document.addEventListener('submit',function(e){var n=0;e.target.querySelectorAll('input[type=file]').forEach(function(i){
 Array.prototype.forEach.call(i.files||[],function(f){n+=f.size})});
 if(n>8*1048576){e.preventDefault();e.stopImmediatePropagation();alert('Файл больше 8 МБ — прикрепи поменьше.')}},true);
// набранное не пропадает: перед отправкой текст формы запоминает сама вкладка браузера. Ошибка, кончился вход, файл не
// прошёл — вернёмся на страницу, и он снова в полях. Сохранилось — забываем. Пароли, ключи и файлы не запоминаем
var DK='shv_form',ME=document.body&&document.body.getAttribute&&document.body.getAttribute('data-u')||'',Q=new URLSearchParams(location.search),here=location.pathname+'?'+(Q.get('tab')||'');
function fields(f){return Array.prototype.filter.call(f.elements,function(x){return x.name&&x.name!=='csrf'&&x.name!=='once'&&x.name!=='next'&&
 !/^(hidden|password|file|submit|button)$/.test(x.type)&&x.type!=='fieldset'&&x.autocomplete!=='off'})}
function keep(f){var typed=false,v=fields(f).map(function(x){var on=x.type==='checkbox'||x.type==='radio';
 if((x.tagName==='TEXTAREA'||x.type==='text')&&x.value!==x.defaultValue)typed=true;
 return[x.name,x.value,on?x.checked:x.multiple?Array.prototype.map.call(x.selectedOptions,function(o){return o.value}):null]});
 if(typed)try{sessionStorage.setItem(DK,JSON.stringify({u:ME,a:f.getAttribute('action')||'',p:here,t:Date.now(),v:v}))}catch(_){}}
function forget(){try{sessionStorage.removeItem(DK)}catch(_){}}
(function(){var d;try{d=JSON.parse(sessionStorage.getItem(DK)||'null')}catch(_){}if(!d)return;
 if(ME&&d.u&&d.u!==ME)return forget(); // общий компьютер: вошёл другой человек
 var nav=(performance.getEntriesByType('navigation')[0]||{}).type,ref=null;try{ref=new URL(document.referrer)}catch(_){}
 // сервер вернул нас на ту же страницу без ошибки — форма принята (у чата и поддержки пометки saved нет)
 var same=nav==='navigate'&&ref&&ref.origin===location.origin&&ref.pathname+'?'+(ref.searchParams.get('tab')||'')===here;
 if(Date.now()-d.t>432e5||(!Q.get('err')&&(Q.get('saved')||Q.get('sent')||same)))return forget();
 if(d.p!==here){ // другая страница: ошибка или вход — ждём возвращения, иначе форма ушла успешно
  if(!Q.get('err')&&!Q.get('next')&&!document.querySelector('[data-oops]')&&!/^\/(login|callback|magic)?$/.test(location.pathname))forget();return}
 var f=Array.prototype.find.call(document.forms,function(x){return(x.getAttribute('action')||'')===d.a&&(x.method||'').toLowerCase()==='post'});if(!f)return;
 var used={},n=0;fields(f).forEach(function(x){var i=used[x.name]=(used[x.name]||0)+1,k=0,s=d.v.find(function(y){return y[0]===x.name&&++k===i});if(!s)return;
  if(s[2]===true||s[2]===false){if(x.checked!==s[2]){x.checked=s[2];n++}}
  else if(s[2]){Array.prototype.forEach.call(x.options,function(o){o.selected=s[2].indexOf(o.value)>=0})}
  else if(x.value!==s[1]){x.value=s[1];n++}
  x.dispatchEvent(new Event('input',{bubbles:true}));if(x.tagName==='SELECT')x.dispatchEvent(new Event('change',{bubbles:true}))});
 if(!n)return;var b=document.createElement('div');b.className='flash';b.textContent='Вернул то, что ты набрал: оно ещё не сохранено. Файл, если был, прикрепи заново. ';
 var x=document.createElement('button');x.type='button';x.className='btn ghost sm';x.textContent='Убрать';x.onclick=function(){forget();location.reload()};b.appendChild(x);
 f.parentNode.insertBefore(b,f)})();
document.addEventListener('click',function(e){if(e.target&&e.target.closest&&e.target.closest('a[href="/logout"]'))forget()});
// отправили форму — кнопки гаснут: второй клик, пока сервер думает, отправил бы её ещё раз
var held=[];function free(){held.forEach(function(b){b.disabled=false});held=[]}
document.addEventListener('submit',function(e){if(e.defaultPrevented)return;go();var f=e.target;
 if((f.getAttribute('action')||'')==='/logout')return forget();
 if((f.method||'').toLowerCase()!=='post')return;keep(f);setTimeout(function(){
 f.querySelectorAll('button:not([type=button])').forEach(function(b){if(!b.disabled){b.disabled=true;held.push(b)}})},0);setTimeout(free,15000)});
window.addEventListener('pageshow',function(){free();bar.style.width='0';bar.style.opacity=0});
})();
"""
