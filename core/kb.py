# -*- coding: utf-8 -*-
"""База знаний для ИИ-юриста: тексты правил и законов, импорт с форума, поиск по ним."""
import asyncio
import hashlib
import io
import logging
import math
import random
import re
import time
from array import array
from urllib.parse import urlsplit
from collections import Counter

import aiohttp
import discord
from bs4 import BeautifulSoup

from . import config, projects
from .family import brand, text as family_text
from .net import TooBig, check_public_url, open_public, public_session, text_limited

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")
WORD = re.compile(r"[0-9]+(?:\.[0-9]+)+|[a-zа-яё0-9]+", re.I)
VOWELS = set("аеёиоуыэюяьй")
STOP = set("""и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот
от меня еще нет о из ему теперь когда даже ну ли если уже или ни быть был него до вас нибудь опять уж вам ведь там
потом себя ничего ей может они тут где есть надо ней для мы тебя их чем была сам чтоб без будто чего раз тоже себе
под будет ж тогда кто этот того потому этого какой совсем ним здесь этом один почти мой тем чтобы нее сейчас были
куда зачем всех никогда можно при наконец два об другой хоть после над больше тот через эти нас про всего них какая
много разве три эту моя впрочем хорошо свою этой перед иногда лучше чуть том нельзя такой им более всегда конечно
всю между это ли ах ох эх the a of to is""".split())
log = logging.getLogger("family-bot.kb")
VEC_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_vec(guild_id INTEGER NOT NULL, hash TEXT NOT NULL, vec BLOB NOT NULL,
                                  PRIMARY KEY(guild_id, hash));
CREATE TABLE IF NOT EXISTS kb_skip(guild_id INTEGER NOT NULL, thread_id INTEGER NOT NULL, PRIMARY KEY(guild_id, thread_id));
"""
INDEX_BATCH = 100   # кусков в одном запросе: посчитанное сразу в базу, лимит посреди индексации ничего не сжигает
INDEX_REST = 600    # Gemini ответил отказом — столько секунд не индексируем
SMART_CHARS = 10000  # смысловой поиск точнее — ИИ хватает в 2 раза меньше текста, чем при поиске по словам
SMART_CHARS_CLAUDE = 18000  # у Claude длинный контекст: больше найденных фрагментов — полнее ответ юриста
SHARED_PROJECT = "ro"     # чьи общие документы (guild_id=0): правила и законы «России Онлайн»
PAGE_MAX = 5_000_000      # байт одной страницы в распакованном виде
PAGE_TYPES = ("text/html", "text/plain", "application/xhtml+xml")
DOC_MAX = 1_000_000       # знаков в одном документе
FAMILY_MAX = 30_000_000   # знаков во всей базе подключённой семьи (главная — без предела): память у всех семей общая
WARM_BATCH = 400    # фоновая доиндексация за один заход (эмбеддинги Gemini бесплатны, но с лимитом в минуту)


SENTENCE_END = re.compile(r"(?<!\bст)(?<!\bп)[.!?;…]\s+")


def chunk_hash(ch):
    return hashlib.md5((ch["title"] + "\n" + ch["text"]).encode("utf-8")).hexdigest()


def unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def pack(v):
    return array("f", unit(v)).tobytes()


def unpack(b):
    a = array("f")
    a.frombytes(b)
    return a


HEADING = re.compile(r"^\s*(статья|глава|раздел|часть|пункт|§)\s*[0-9IVXLC]+|^\s*[0-9]{1,2}\.\s+\S|^\s*[0-9]{1,2}\.[0-9]+\.?\s",
                     re.I)


def stem(w):
    w = w.lower().replace("ё", "е")
    if any(c.isdigit() for c in w) or len(w) <= 3:
        return w
    w = w[:6]
    while len(w) > 3 and w[-1] in VOWELS:
        w = w[:-1]
    return w


def tokens(text):
    return [stem(t) for t in WORD.findall(text or "") if t.lower() not in STOP]


def split_line(ln, size):
    """Строка длиннее size → части по предложениям (нет их — по словам): иначе весь абзац стал бы одним куском и не влез в запрос."""
    out = []
    while len(ln) > size:
        head = ln[:size]
        ends = [m.end() for m in SENTENCE_END.finditer(head)]
        cut = ends[-1] if ends and ends[-1] > size // 3 else head.rfind(" ") + 1 or size
        out.append(ln[:cut].rstrip())
        ln = ln[cut:].lstrip()
    return [*out, ln]


def chunk_text(text, size=1400):
    """Режем документ на куски, стараясь начинать новый кусок со статьи/пункта."""
    lines = [part for ln in (text or "").splitlines() for part in split_line(ln.rstrip(), size)]
    chunks, cur = [], []
    cur_len = 0
    for ln in lines:
        if (HEADING.match(ln) and cur_len > 350) or cur_len + len(ln) > size:
            if cur:
                chunks.append("\n".join(cur).strip())
            cur, cur_len = [], 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur).strip())
    return [c for c in chunks if c]


_THREAD = re.compile(r"/threads/(?:[^/]*\.)?(\d+)")


def law_key(title):
    """Название закона без кавычек, «Федеральный», «РО» — по нему узнаём две редакции одного закона."""
    t = re.sub(r"[^\w\s-]", " ", str(title or "").lower().replace("ё", "е"))
    return " ".join(re.sub(r"\b(?:федеральн\w+|конституционн\w+|закон|ро)\b", " ", t).split())


def outdated(docs):
    """Законы, у которых в базе есть более новая редакция: на форуме старую тему не удаляют, а новую заводят рядом с тем же названием.
    Новее та, у которой больше номер темы. → {id устаревшего документа}."""
    last, old = {}, set()
    for d in docs:
        m = _THREAD.search(d["url"] or "") if d["category"] == "laws" else None
        if not m:
            continue
        key, n = law_key(d["title"]), int(m[1])
        if len(key) < 4:  # «Конституционный закон РО» без названия — не с чем сравнивать
            continue
        if key in last and last[key][0] != n:
            old.add(d["id"] if n < last[key][0] else last[key][1])
        if key not in last or n > last[key][0]:
            last[key] = (n, d["id"])
    return old


class KnowledgeBase:
    # Если вся база меньше — отдаём ИИ целиком (точнее). Больше — только подходящие куски: 60 тыс. знаков в каждом
    # вопросе (~20 тыс. токенов) съедали лимит, а резервный Groq (8 тыс. токенов/мин) отвечал ошибкой 413.
    FULL_LIMIT = 20000

    def __init__(self, db):
        self.db = db
        self._chunks = {}  # guild_id -> (chunks, df, avg)
        self._parsed = {}  # (guild_id, id документа) -> (примета текста, куски): поменялся один закон — разбираем только его
        self._gen = 0      # растёт с каждой правкой базы: собранное по старым документам не сохраняем
        self._making = {}  # guild_id -> замок: два вопроса сразу собирают куски один раз
        self._seen = {}    # guild_id -> чьи документы вошли в куски (gids)
        self._vec = {}     # (guild_id куска, hash) -> вектор (array): кэш смыслового поиска
        self._rest = {}    # ключ Gemini -> до какого времени (monotonic) не индексируем: на этом ключе был отказ
        self._pruned = set()  # guild_id, у которых после пересборки уже почищены векторы удалённых кусков
        try:
            db.c.executescript(VEC_SCHEMA)
            db.c.commit()
        except Exception:  # noqa: BLE001 — база только для чтения в тестах и т.п.: просто без векторов
            log.exception("kb_vec: таблица не создана")

    # ---------- документы ----------
    def family_doc(self, gid):
        # свои правила и «о семье» из /настройки → «Тексты», иначе стандартные (под семью)
        rules = family_text(self.db, gid, "rules") or brand(self.db, gid, config.RULES_TEXT)
        welcome = family_text(self.db, gid, "welcome") or brand(self.db, gid, config.WELCOME_TEXT)
        text = re.sub(r"\*\*|`", "", rules + "\n\n" + welcome)
        return {"id": 0, "title": brand(self.db, gid, f"Правила семьи {config.FAMILY}"), "url": None, "category": "family",
                "content": text}

    def gids(self, gid):
        """Чьи документы видит семья: свои и общие (guild_id=0). Общие — правила и законы «России Онлайн», семьям других
        проектов они не нужны: юрист и квиз учили бы их чужим правилам."""
        return (0 if projects.key_of(self.db, gid) == SHARED_PROJECT else gid, gid)

    def docs(self, gid, cats=None, actual=False):
        """Документы семьи + общие (guild_id=0, правила проекта) — если проект тот же. actual — без устаревших редакций законов."""
        rows = [dict(r) for r in self.db.all("SELECT * FROM kb_docs WHERE guild_id IN (?, ?) ORDER BY id", *self.gids(gid))]
        rows.append({**self.family_doc(gid), "guild_id": gid})
        if actual:
            old = outdated(rows)
            rows = [r for r in rows if r["id"] not in old]
        if cats:
            rows = [r for r in rows if r["category"] in cats]
        return rows

    def check_size(self, gid, content, doc_id=None):
        """Поместится ли документ (doc_id — вместо этого старого). Нет — ValueError с объяснением для человека."""
        if len(content or "") > DOC_MAX:
            raise ValueError(f"документ слишком длинный — {len(content):,} знаков, а можно до {DOC_MAX:,}. Раздели его на "
                             "части.".replace(",", " "))
        if not gid or str(self.db.get("home_guild") or "") == str(gid):
            return
        used = self.db.one("SELECT COALESCE(SUM(LENGTH(content)), 0) AS n FROM kb_docs WHERE guild_id=? AND id<>?", gid,
                           doc_id or 0)["n"]
        if used + len(content or "") > FAMILY_MAX:
            raise ValueError("база юриста заполнена — удали ненужные документы: /база список, /база удалить")

    def add(self, gid, title, url, category, content, by):
        """Новый документ (или замена по той же ссылке) → (id, новый ли). Не помещается — ValueError (check_size)."""
        now = discord.utils.utcnow().isoformat()
        if url:
            old = self.db.one("SELECT id FROM kb_docs WHERE guild_id=? AND url=?", gid, url)
            if old:
                self.check_size(gid, content, old["id"])
                self.db.q("UPDATE kb_docs SET title=?, category=?, content=?, updated_at=? WHERE id=?",
                          title, category, content, now, old["id"])
                self.invalidate()
                return old["id"], False
        self.check_size(gid, content)
        from .forum import thread_id
        if tid := thread_id(url):  # добавили снова — монитору её опять можно обновлять
            self.db.q("DELETE FROM kb_skip WHERE guild_id=? AND thread_id=?", gid, tid)
        cur = self.db.q("INSERT INTO kb_docs(guild_id,title,url,category,content,added_by,added_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?)", gid, title, url, category, content, by, now, now)
        self.invalidate()
        return cur.lastrowid, True

    def same(self, gid, title, category):
        """Документ семьи без ссылки с тем же названием и разделом (прошлая редакция файла) или None."""
        key = " ".join(str(title or "").lower().split())
        return next((r for r in self.db.all("SELECT * FROM kb_docs WHERE guild_id=? AND category=? AND url IS NULL ORDER BY id DESC",
                                            gid, category) if " ".join((r["title"] or "").lower().split()) == key), None)

    def replace(self, gid, doc_id, content, by):
        """Новая редакция документа на месте старой. Не помещается — ValueError. → был ли такой документ."""
        self.check_size(gid, content, doc_id)
        n = self.db.q("UPDATE kb_docs SET content=?, added_by=?, updated_at=? WHERE guild_id=? AND id=?", content, by,
                      discord.utils.utcnow().isoformat(), gid, doc_id).rowcount
        self.invalidate()
        return bool(n)

    def delete(self, gid, doc_id):
        """Удалить документ. Тему форума запоминаем: иначе монитор вернул бы её в базу в следующую же проверку."""
        from .forum import thread_id
        r = self.db.one("SELECT url FROM kb_docs WHERE guild_id=? AND id=?", gid, doc_id)
        tid = thread_id(r["url"]) if r else None
        with self.db.tx():
            self.db.q("DELETE FROM kb_docs WHERE guild_id=? AND id=?", gid, doc_id)
            if tid:
                self.db.q("INSERT OR IGNORE INTO kb_skip(guild_id, thread_id) VALUES(?,?)", gid, tid)
        self.invalidate()

    def skipped(self, gid, tid):
        """Тему из базы удалили руками — сам монитор её не возвращает (добавить обратно — /база ссылка)."""
        return bool(self.db.one("SELECT 1 FROM kb_skip WHERE guild_id=? AND thread_id=?", gid, tid))

    def invalidate(self):
        self._chunks = {}  # соберётся заново из готовых кусков (_parsed)
        self._gen += 1
        self._pruned = set()  # база поменялась — при следующем индексе почистить векторы исчезнувших кусков

    def total_chars(self, gid, cats=None):
        return sum(len(d["content"] or "") for d in self.docs(gid, cats))

    # ---------- поиск ----------
    def _parse(self, d):
        """Документ → его куски. Уже разобранный и не менявшийся — готовые (общие законы у всех семей одни)."""
        key, sig = (d["guild_id"], d["id"]), (d["title"], d["url"], d["category"], len(d["content"] or ""), hash(d["content"]))
        if (old := self._parsed.get(key)) and old[0] == sig:
            return old[1]
        out = []
        for i, c in enumerate(chunk_text(d["content"])):
            toks = tokens(d["title"] + " " + c)
            ch = {"doc_id": d["id"], "title": d["title"], "url": d["url"], "category": d["category"],
                  "text": c, "tf": Counter(toks), "len": len(toks) or 1, "n": i, "gid": d["guild_id"]}
            ch["hash"] = chunk_hash(ch)
            out.append(ch)
        self._parsed[key] = (sig, out)
        return out

    def _collect(self, docs):
        """Куски всех документов и их счётчики. К базе не обращается — можно в потоке."""
        chunks = [ch for d in docs for ch in self._parse(d)]
        df = Counter()
        for ch in chunks:
            df.update(ch["tf"].keys())
        return chunks, df, sum(c["len"] for c in chunks) / max(len(chunks), 1)

    def _keep(self, gid, docs, built):
        alive = {(d["guild_id"], d["id"]) for d in docs}
        for key in [k for k in list(self._parsed) if k[0] in self.gids(gid) and k not in alive]:
            self._parsed.pop(key, None)  # документ удалили
        self._chunks[gid], self._seen[gid] = built, self.gids(gid)
        return built

    def _build(self, gid):
        docs = self.docs(gid, actual=True)
        return self._keep(gid, docs, self._collect(docs))

    async def prepare(self, gid):
        """Собрать куски базы семьи заранее, в потоке: разбор всех законов — секунды, и бот на это время замирал бы для всех."""
        async with self._making.setdefault(gid, asyncio.Lock()):
            for _ in range(3):
                if gid in self._chunks and self._seen.get(gid) == self.gids(gid):
                    return
                gen, docs = self._gen, self.docs(gid, actual=True)
                built = await asyncio.to_thread(self._collect, docs)
                if gen == self._gen:  # пока собирали, базу не меняли
                    self._keep(gid, docs, built)
                    return

    def _ready(self, gid):
        """Куски базы семьи — из памяти; семья сменила проект (общие документы появились или ушли) — собрать заново."""
        if gid in self._chunks and self._seen.get(gid) == self.gids(gid):
            return self._chunks[gid]
        return self._build(gid)

    def search(self, gid, query, k=10, cats=None):
        from .legal import asked_refs, exists, expand_query, title_fits
        chunks, df, avg = self._ready(gid)
        refs = asked_refs(query)  # «ст. 12.3 УК» — кусок с этой статьёй должен быть первым
        query = expand_query(query)  # «УК», «ДМ», «ВС» → слова, которые есть в документах
        q = tokens(query)
        if not q or not chunks:
            return []
        N = len(chunks)
        nums = set(re.findall(r"\b\d+(?:\.\d+)*\b", query))
        scored = []
        for ch in chunks:
            if cats and ch["category"] not in cats:
                continue
            s = 0.0
            for t in q:
                f = ch["tf"].get(t)
                if not f:
                    continue
                idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * f * 2.5 / (f + 1.5 * (0.25 + 0.75 * ch["len"] / avg))
            for n in nums:
                if re.search(rf"(?<![\d.]){re.escape(n)}(?![\d])", ch["text"]):
                    s += 3
            for r in refs:
                if title_fits(r["code"], ch["title"]) and exists({**r, "code": ""}, [{"content": ch["text"]}]):
                    s += 12
            if s > 0:
                scored.append((s, ch))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [c for _, c in scored[:k]]

    def context(self, gid, query, cats=None, max_chars=18000):
        """Текст для ИИ + список источников."""
        docs = self.docs(gid, cats, actual=True)
        total = sum(len(d["content"] or "") for d in docs)
        parts, sources = [], []
        if total <= self.FULL_LIMIT:
            for d in docs:
                parts.append(f"=== ДОКУМЕНТ: {d['title']} [{config.KB_CATEGORIES.get(d['category'], d['category'])}]"
                             f"{' — ' + d['url'] if d['url'] else ''} ===\n{d['content']}")
                sources.append((d["title"], d["url"]))
            return "\n\n".join(parts), sources, True
        used = 0
        for ch in self.search(gid, query, k=40, cats=cats):
            block = f"=== {ch['title']} [{config.KB_CATEGORIES.get(ch['category'], ch['category'])}] ===\n{ch['text']}"
            if not parts:
                block = block[:max_chars]
            if used + len(block) > max_chars:
                continue
            parts.append(block)
            used += len(block)
            if (ch["title"], ch["url"]) not in sources:
                sources.append((ch["title"], ch["url"]))
        return "\n\n".join(parts), sources, False

    # ---------- смысловой поиск (эмбеддинги Gemini) ----------
    def _load_vecs(self, chunks):
        need = [c for c in chunks if (c["gid"], c["hash"]) not in self._vec]
        for gid in {c["gid"] for c in need}:
            for r in self.db.all("SELECT hash, vec FROM kb_vec WHERE guild_id=?", gid):
                self._vec[(gid, r["hash"])] = unpack(r["vec"])

    def prune(self, gid):
        """Удалить векторы кусков, которых больше нет (документ обновили/удалили). Вектор привязан к хэшу текста
        куска, так что изменённый кусок просто получит новый вектор, а старый тут уйдёт. → сколько удалено."""
        chunks = self._ready(gid)[0]
        removed = 0
        for g in set(self.gids(gid)):  # общие документы (guild_id=0) входят в базу семьи целиком — или не входят вовсе
            alive = {c["hash"] for c in chunks if c["gid"] == g}
            for r in self.db.all("SELECT hash FROM kb_vec WHERE guild_id=?", g):
                if r["hash"] not in alive:
                    self.db.q("DELETE FROM kb_vec WHERE guild_id=? AND hash=?", g, r["hash"])
                    self._vec.pop((g, r["hash"]), None)
                    removed += 1
        self._pruned.add(gid)
        return removed

    def missing(self, gid):
        """Сколько кусков базы семьи ещё без вектора."""
        chunks = self._ready(gid)[0]
        self._load_vecs(chunks)
        return sum(1 for c in chunks if (c["gid"], c["hash"]) not in self._vec)

    async def warm(self, gid, ai, limit=WARM_BATCH):
        """Фоновая доиндексация (цикл юриста): почистить старое, досчитать до limit новых векторов.
        Без ключа Gemini — ничего (поиск по словам). → сколько кусков проиндексировано."""
        if ai is None or not getattr(ai, "keys", {}).get("gemini"):
            return 0
        await self.prepare(gid)
        if gid not in self._pruned:
            self.prune(gid)
        chunks = self._ready(gid)[0]
        before = self.missing(gid)
        done = 0
        try:
            while done < limit and not self.resting(ai):
                n = await self._index(chunks, ai, batch=min(INDEX_BATCH, limit - done))
                if not n:
                    break
                done += n
        except Exception as e:  # noqa: BLE001 — лимит, сеть: посчитанное уже в базе, остальное — в следующий раз
            log.info("База знаний %s: индексация прервана — %s", gid, str(e)[:150])
        if before and done:
            log.info("База знаний %s: проиндексировано %d из %d кусков", gid, done, before)
        return done

    def resting(self, ai):
        """Отдыхает ли ключ этой семьи после отказа Gemini (чужие отказы её не касаются)."""
        return time.monotonic() < self._rest.get(ai.keys.get("gemini"), float("-inf"))

    async def _index(self, chunks, ai, batch=INDEX_BATCH):
        """Досчитать векторы одной порции кусков, у которых их ещё нет, и сразу записать. → сколько посчитано.
        Отказ Gemini — исключение и пауза INDEX_REST для этого ключа."""
        self._load_vecs(chunks)
        todo = [c for c in chunks if (c["gid"], c["hash"]) not in self._vec][:batch]
        if not todo:
            return 0
        try:
            vecs = await ai.embed([f"{c['title']}\n{c['text']}" for c in todo])
        except Exception:
            self._rest[ai.keys.get("gemini")] = time.monotonic() + INDEX_REST
            raise
        for c, v in zip(todo, vecs):
            if not v:
                continue
            b = pack(v)
            self.db.q("INSERT OR REPLACE INTO kb_vec(guild_id, hash, vec) VALUES(?,?,?)", c["gid"], c["hash"], b)
            self._vec[(c["gid"], c["hash"])] = unpack(b)
        return len(todo)

    async def semantic(self, gid, query, ai, k=12, cats=None):
        """Ближайшие по смыслу куски. Нет ключа Gemini / ошибка — None (тогда работает поиск по словам)."""
        if ai is None or not getattr(ai, "keys", {}).get("gemini"):
            return None
        await self.prepare(gid)
        chunks = self._ready(gid)[0]
        if cats:
            chunks = [c for c in chunks if c["category"] in cats]
        if not chunks:
            return None
        self._load_vecs(chunks)
        left = sum((c["gid"], c["hash"]) not in self._vec for c in chunks)
        try:
            if left <= INDEX_BATCH and not self.resting(ai):  # мелочь досчитаем тут же, базу целиком — в фоне (warm)
                await self._index(chunks, ai)
        except Exception as e:  # noqa: BLE001 — ищем по тому, что уже посчитано
            log.info("Индексация на вопросе не вышла: %s", str(e)[:150])
        try:
            q = unit((await ai.embed([query], query=True))[0])
        except Exception as e:  # noqa: BLE001 — лимит, сеть: молча откатываемся на поиск по словам
            log.info("Смысловой поиск недоступен: %s", str(e)[:150])
            return None
        scored = []
        for c in chunks:
            v = self._vec.get((c["gid"], c["hash"]))
            if v is not None and len(v) == len(q):
                scored.append((sum(a * b for a, b in zip(q, v)), c))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [c for _, c in scored[:k]] or None

    def big(self, gid):
        """База не влезает в запрос целиком — ищем куски (и стоит подумать, чем искать)."""
        return sum(len(d["content"] or "") for d in self.docs(gid)) > self.FULL_LIMIT

    def rules(self, gid, queries, max_chars=4500):
        """Правила проекта и семьи по этим запросам: юрист сверяется с ними раньше законов. → (текст, источники, ключи кусков)."""
        rank = {}
        for q in [x for x in queries if str(x).strip()][:7]:
            for i, c in enumerate(self.search(gid, q, k=5, cats=("ooc", "family"))):
                rank.setdefault((c["doc_id"], c["n"]), [c, 0.0])[1] += 1.0 / (5 + i)
        parts, sources, keys, used = [], [], set(), 0
        for key, (c, _) in sorted(rank.items(), key=lambda x: -x[1][1]):
            block = f"=== {c['title']} [{config.KB_CATEGORIES.get(c['category'], c['category'])}] ===\n{c['text']}"
            if used + len(block) > max_chars:
                continue
            parts.append(block)
            keys.add(key)
            used += len(block)
            if (c["title"], c["url"]) not in sources:
                sources.append((c["title"], c["url"]))
        return "\n\n".join(parts), sources, keys

    async def context_smart(self, gid, query, ai, cats=None, extra=(), lead=None):
        """Как context(), но большая база — гибридом: смысл (эмбеддинги) + слова, объединённые по рангу (RRF).
        Текста ИИ уходит меньше (SMART_CHARS), а нужный пункт находится, даже если сказано другими словами.
        extra — ещё запросы для поиска по словам (как это же называется в законах). lead — что поставить первым (rules)."""
        docs = self.docs(gid, cats, actual=True)
        if sum(len(d["content"] or "") for d in docs) <= self.FULL_LIMIT:
            return self.context(gid, query, cats)
        await self.prepare(gid)
        big = getattr(ai, "is_claude", False)
        sem = await self.semantic(gid, query, ai, k=24 if big else 12, cats=cats)
        extra = [str(x) for x in extra or [] if str(x).strip()][:7]
        if not sem and not extra and not lead:
            return self.context(gid, query, cats)
        words = self.search(gid, query, k=24 if big else 12, cats=cats)
        rank = {}
        for lst in (sem or [], words, *(self.search(gid, x, k=8, cats=cats) for x in extra)):
            for i, c in enumerate(lst):
                key = (c["doc_id"], c["n"])
                rank.setdefault(key, [c, 0.0])[1] += 1.0 / (60 + i)
        merged = [c for c, _ in sorted(rank.values(), key=lambda x: x[1], reverse=True)]
        first, sources, taken = lead if lead and lead[0] else ("", [], set())
        parts, sources, used = [], list(sources), len(first)
        cap = SMART_CHARS_CLAUDE if getattr(ai, "is_claude", False) else SMART_CHARS
        for ch in merged:
            if (ch["doc_id"], ch["n"]) in taken:
                continue
            block = f"=== {ch['title']} [{config.KB_CATEGORIES.get(ch['category'], ch['category'])}] ===\n{ch['text']}"
            if not used:
                block = block[:cap]
            if used + len(block) > cap:
                continue
            parts.append(block)
            used += len(block)
            if (ch["title"], ch["url"]) not in sources:
                sources.append((ch["title"], ch["url"]))
        if first:
            parts = [f"ПРАВИЛА ПРОЕКТА И СЕМЬИ (они выше законов, сверься с ними первыми):\n{first}", "ЗАКОНЫ И ОСТАЛЬНЫЕ ДОКУМЕНТЫ:", *parts]
        return "\n\n".join(parts), sources, False

    def sample(self, gid, cats=None, max_chars=20000):
        """Кусок базы для генерации вопросов экзамена."""
        import random
        built = self._ready(gid)
        chunks = [c for c in built[0] if not cats or c["category"] in cats]
        random.shuffle(chunks)
        out, used = [], 0
        for c in chunks:
            if used + len(c["text"]) > max_chars:
                continue
            out.append(f"[{c['title']}]\n{c['text']}")
            used += len(c["text"])
        return "\n\n".join(out)


# ---------- импорт ----------
def _clean_block(el):
    for bad in el.select("script, style, noscript, .bbCodeBlock-expandLink, .bbCodeBlock-shrinkLink, "
                         ".js-unfurl, .bbImageWrapper, img, .message-lastEdit"):
        bad.decompose()
    for br in el.find_all("br"):
        br.replace_with("\n")
    for blk in el.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "table", "ul", "ol", "blockquote"]):
        blk.insert_after("\n")
    text = el.get_text()
    text = re.sub(r"[ \t ​]+", " ", text)
    lines = [ln.strip() for ln in text.splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_thread(html, author=None):
    """Разбор страницы темы XenForo: заголовок, автор, посты автора, число страниц."""
    soup = BeautifulSoup(html, "html.parser")
    t = soup.select_one("h1.p-title-value")
    title = t.get_text(" ", strip=True) if t else (soup.title.get_text(strip=True) if soup.title else "Документ")
    articles = soup.select("article.message--post") or soup.select("article.message")
    posts = []
    if articles:
        author = author or articles[0].get("data-author")
        for art in articles:
            if author and art.get("data-author") != author:
                continue
            body = art.select_one(".message-body .bbWrapper") or art.select_one(".bbWrapper")
            if body:
                txt = _clean_block(body)
                if txt:
                    posts.append(txt)
    pages = 1
    for a in soup.select(".pageNav-main a"):
        txt = a.get_text(strip=True)
        if txt.isdigit():
            pages = max(pages, int(txt))
    return title, author, posts, pages


def parse_generic(html):
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else "Документ"
    main = soup.select_one("main, article, #content, .content") or soup.body or soup
    return title, _clean_block(main)


LAWS_SECTION = "https://forum.russia.online/forums/zakonodatel-naya-baza.1471/"  # Referer для форума
RETRY_CODES = (403, 429)       # временный анти-флуд форума — пробуем ещё раз с паузой
RETRY_DELAYS = (3, 6, 12)      # 4 попытки: сразу, +3 с, +6 с, +12 с (плюс джиттер)
PAGE_PAUSE = 1.5               # пауза между страницами одной темы
FORUM_HOST = "forum.russia.online"
FORUM_PAUSE = 2.0              # секунд между запросами к форуму — анти-флуд XenForo режет частые обращения кодом 403
FORUM_REST = 1800              # форум попросил сбавить обороты — столько к нему не ходит никто
# Адрес у бота один на все семьи, поэтому и очередь к форуму одна: монитор, юрист, ручная проверка, вход
_forum = {"next": float("-inf"), "until": float("-inf")}


def forum_rest():
    """Сколько секунд ещё не ходить на форум (0 — можно)."""
    return int(max(0, _forum["until"] - time.monotonic()))


async def forum_turn():
    """Дождаться своей очереди к форуму. Он просил сбавить обороты — FetchBlocked сразу, без запроса."""
    if forum_rest():
        raise FetchBlocked(429, forum_rest())
    now = time.monotonic()
    at = max(now, _forum["next"])
    _forum["next"] = at + FORUM_PAUSE + random.uniform(0, 0.6)  # место занимаем до ожидания: двое разом не пойдут
    if at > now:
        await asyncio.sleep(at - now)


class FetchBlocked(ValueError):
    """Сайт так и не пустил (403/429) после всех повторов — временно, стоит попробовать позже."""

    def __init__(self, status, left=0):
        super().__init__(f"Форум попросил сбавить обороты — попробуй через {(left + 59) // 60} мин." if left else
                         f"Сайт ответил кодом {status} (анти-флуд) — временно недоступен, попробуй позже")
        self.status, self.left = status, left


class SiteError(ValueError):
    """Сайт ответил ошибкой. 5xx — беда на его стороне: документ не виноват, стоит попробовать позже."""

    def __init__(self, status):
        super().__init__(f"Сайт ответил кодом {status}")
        self.status = status


def _headers(url):
    parts = urlsplit(url)
    referer = LAWS_SECTION if parts.netloc == FORUM_HOST else f"{parts.scheme}://{parts.netloc}/"
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Accept-Encoding": "gzip, deflate",  # br не просим — для него нужна отдельная библиотека
        "Connection": "keep-alive",
        "Referer": referer,
    }


class LoginRequired(ValueError):
    """Форум отдал страницу входа: раздел только для зарегистрированных (повторы не помогут)."""


class NoAccess(ValueError):
    """Форум ответил «недостаточно прав»: вход есть, но раздел или тема этому аккаунту закрыты. Повторы не помогут."""


NO_RIGHTS = re.compile(r"недостаточно\s+прав|нет\s+прав|not\s+have\s+permission", re.I)


def _is_no_rights(html):
    """403 от XenForo со страницей ошибки о правах (а не анти-флуд и не страница входа)."""
    return 'data-template="error"' in html[:5000] and bool(NO_RIGHTS.search(html))


def _is_login_wall(html):
    """403 от XenForo со страницей входа — это не анти-флуд, повторять бессмысленно."""
    head = html[:5000]
    return 'data-template="login"' in head or bool(re.search(r"<title>\s*(Вход|Log in)\b", head, re.I))


def new_session():
    """Сессия для скачивания документов: одна на прогон — общие куки и keep-alive. Внутренняя сеть недоступна."""
    return public_session(timeout=aiohttp.ClientTimeout(total=40))


async def _get(session, url):
    status = None
    host = urlsplit(url).hostname
    for attempt in range(len(RETRY_DELAYS) + 1):
        if attempt:
            await asyncio.sleep(RETRY_DELAYS[attempt - 1] + random.uniform(0, 1.5))
        async with open_public(session, url, _headers, checked=True) as r:  # саму ссылку проверил fetch_url
            if r.status == 200:
                kind = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if kind and kind not in PAGE_TYPES:
                    raise ValueError(f"по ссылке не страница с текстом ({kind[:60]}) — загрузи документ файлом: /база файл")
                return await text_limited(r, PAGE_MAX)
            status = r.status
            if status >= 500 and attempt < 2:  # сервер споткнулся — та же пауза и ещё раз
                continue
            if status not in RETRY_CODES:
                raise SiteError(status)
            page = await text_limited(r, PAGE_MAX) if status == 403 else ""
            if _is_no_rights(page):
                raise NoAccess("у аккаунта форума нет прав на этот раздел или тему")
            if page and _is_login_wall(page):
                raise LoginRequired("Тема закрыта для гостей (форум просит войти) — владелец сервера может "
                                    "подключить общий аккаунт (/форум вход), или загрузи текст файлом: /база файл")
            retry_after = r.headers.get("Retry-After", "")
        if retry_after.isdigit() and attempt < len(RETRY_DELAYS):
            await asyncio.sleep(min(int(retry_after), 30))
    if host == FORUM_HOST:
        _forum["until"] = time.monotonic() + FORUM_REST
    raise FetchBlocked(status)


async def _fetch(s, url, max_pages):
    forum = urlsplit(url).hostname == FORUM_HOST
    if forum:
        await forum_turn()
    m = re.match(r"(https?://[^/]+/threads/[^/?#]+?)/?(?:page-\d+)?/?(?:\?.*)?$", url)
    if m:
        base = m.group(1) + "/"
        html = await _get(s, base)
        title, author, posts, pages = await asyncio.to_thread(parse_thread, html)  # разбор — не в цикле событий
        for p in range(2, min(pages, max_pages) + 1):
            await (forum_turn() if forum else asyncio.sleep(PAGE_PAUSE))
            # любая ошибка страницы — наверх: полдокумента вместо целого не сохраняем, пусть останется старая версия
            _, _, more, _ = await asyncio.to_thread(parse_thread, await _get(s, f"{base}page-{p}"), author)
            posts += more
        content = "\n\n".join(posts).strip()
        if not content:
            raise ValueError("Не нашёл текст в теме — возможно, она закрыта для гостей.")
        if len(content) > DOC_MAX:
            raise TooBig("тема слишком длинная для одного документа — загрузи нужную часть текстом или файлом")
        return title, content, base
    html = await _get(s, url)
    title, content = await asyncio.to_thread(parse_generic, html)
    if len(content) < 50:
        raise ValueError("На странице почти нет текста.")
    return title, content[:300000], url


async def fetch_url(url, max_pages=10, session=None):
    """Скачивает тему форума (все посты автора, до max_pages страниц) или обычную страницу.
    session — общая сессия прогона (куки/keep-alive); без неё создаётся своя."""
    url = url.strip().split("#")[0]
    await check_public_url(url)
    if session is not None:
        return await _fetch(session, url, max_pages)
    async with new_session() as s:
        return await _fetch(s, url, max_pages)


def read_file(filename, data: bytes):
    name = filename.lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in reader.pages).strip()
    if name.endswith((".html", ".htm")):
        return parse_generic(data.decode("utf-8", errors="replace"))[1]
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc).strip()
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace").strip()
