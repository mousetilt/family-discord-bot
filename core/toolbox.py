# -*- coding: utf-8 -*-
"""Действия Швейцара как инструменты Claude: одно описание каждого действия.

Имя инструмента = тип действия из Assistant.PERMS, поля — ровно те, что читают Assistant.run/info/problem (сверяет тест
tests/test_toolbox.py по коду). Новое действие помощника — строка и сюда. Набор уходит в каждый запрос: пишем коротко.
Здесь нет ни прав, ни Discord: кому что можно, решает Assistant.may, план после action() проходит обычный assistant.tidy()."""
import re
from typing import Any, NamedTuple

from core import config, gameapi


class Tool(NamedTuple):
    name: str
    when: str                    # когда звать — это и видит модель
    fields: dict[str, dict]      # поле → JSON Schema
    required: tuple[str, ...]
    reads: bool                  # True — справка (только чтение), False — что-то меняет или делает


def _s(about=""):
    return {"type": "string", **({"description": about} if about else {})}


def _n(low, high, about=""):
    return {"type": "integer", "minimum": low, "maximum": high, **({"description": about} if about else {})}


def _e(*values, about=""):
    return {"type": "string", "enum": list(values), **({"description": about} if about else {})}


def _b(about=""):
    return {"type": "boolean", **({"description": about} if about else {})}


def _l(about=""):
    return {"type": "array", "items": {"type": "string"}, **({"description": about} if about else {})}


ID = r"^\d+$"  # номера Discord — строкой: в число JSON они целиком не влезают


def _id(about):
    return {"type": "string", "pattern": ID, "description": about}


WHO = {"users": _l("id из списка людей"), "names": _l()}  # names — как назвал автор
FROM = {**WHO, "source": _s("вместо людей: my — войс автора («нас»), all — все войсы, channel:<id>")}
MONEY = _s("как сказал автор: 50к, 1.5кк")
WHY = {"reason": _s()}
CAR = {"plate": _s("номер или №"), "model": _s()}
GOODS = _e(*gameapi.MARKET)
ROLE = _e(*config.ROSTER_ORDER)
POST = _e(*config.STAFF_POSTS)
# признаки людей: поля people и filter у рассылок — одни и те же (core/people.filters)
SIGNS = {"rank": ROLE, "post": POST, "exam": _b("сдал экзамен"), "inactive_days": _n(1, 365, "не появлялся N+ дней"), "active": _b(),
         "probation_done": _b("отбыл срок новичка"), "in_voice": _b("сейчас в войсе"), "warns": _b("есть выговоры"),
         "dues": _e("paid", "unpaid", about="взнос"), "at_risk": _b("на грани неактива")}
FILTER = {"type": "object", "properties": SIGNS, "description": "часть семьи ровно по признаку, вместо users; условие точнее — сначала people, потом names"}

TOOLS: dict[str, Tool] = {}


def _add(reads, name, when, fields=None, need=""):
    TOOLS[name] = Tool(name, when, fields or {}, tuple(need.split()), reads)


def _read(*a):
    _add(True, *a)


def _do(*a):
    _add(False, *a)


# ---------- справки: семья ----------
_read("data", "Любой вопрос по данным семьи: сколько, когда, кто чаще, сравни, динамика, график (войс, сообщения, заявки, сборы, казна, "
      "выговоры, игра).", {"question": _s("вопрос целиком")}, "question")
_read("people", "Список людей семьи по признакам: «кто без экзамена», «кто неактив», «кто с выговорами». Лишние поля не указывай.",
      {**SIGNS, "in_family": _b("false — все на сервере"), "limit": _n(1, 60)})
_read("profile", "Профиль человека: ранг, активность, выговоры, сборы. Без имени — автора.", WHO)
_read("warns", "Активные выговоры одного человека. Без имени — автора.", WHO)
_read("top", "Топ активности.", {"period": _e("week", "all")})
_read("inactive", "Простой список, кто не появлялся N дней; с другими признаками — people.", {"days": _n(1, 90)})
_read("jobs", "Кто из семьи где работает в игре: по месту, по человеку или всё.", {"place": _s("МВД, больница…"), **WHO})
_read("company", "Компания семьи в игре: рейтинг, класс, какие контракты можно брать и когда кончится перерыв, почём закупать товар, кто "
      "сдавал.", {"contract": _s("пусто — всё"), "about": _e("class", "top")})
_read("events", "Ближайшие сборы семьи.", {"days": _n(1, 30)})
_read("digest", "Сводка по семье на сегодня.")
_read("missed", "Что автор пропустил в чатах за последние часы.", {"hours": _n(1, 72)})
_read("chat_find", "Что, когда и кто писал в чатах сервера. names — про кого, words — 3–8 слов и синонимов, которыми могли написать.",
      {"question": _s("вопрос целиком"), "words": _l(), **WHO, "days": _n(1, 400), "channel": _id("id канала")}, "question words")
_read("insights", "Разбор дел семьи по цифрам с советами: активность, набор.", {"topic": _e("activity", "recruit", "all"), "days": _n(1, 90)})
_read("recruit_stats", "Статистика рекрутёров: обзвоны, принятые, отказы.", {"days": _n(1, 365)})
_read("market", "Объявления на рынке семьи (продают свои). Цены игры — game_price.", {"query": _s("пусто — все")})
_read("bl_check", "Есть ли человек в чёрном списке семьи.", {**WHO, "nick": _s("ник в игре"), "static": _s("Static ID")})
_read("car_list", "Автопарк семьи: все машины или машины одного человека.", WHO)
_read("roll", "Бросить кубик.", {"max": _n(2, 1000000)})
_read("queue", "Что играет и что дальше в очереди.")
# ---------- справки: законы, форум, интернет, тексты ----------
_read("law", "Законы сервера, штрафы, правила проекта и устав, как действовать по закону. По памяти не отвечай.",
      {"question": _s("вопрос целиком")}, "question")
_read("law_doc", "Черновик документа юристом: иск, жалоба, ходатайство, отзыв. Факты сначала собери справками.",
      {"kind": _s("вид документа"), "question": _s("что составить и по кому"), "facts": _s("стороны, статики, номера дел, суть, даты")},
      "question")
_read("forum_check", "Жалобы, иски и дела на форуме. «На меня» — self, названный человек — member, «на наших» — family.",
      {"scope": _e("self", "member", "family"), **WHO, "target_name": _s("как назвали, если не с сервера"),
       "game_name": _s("Имя Фамилия в игре"), "static": _s("Static ID"),
       "status": _e("open", "reviewed", "all", about="open — не рассмотренные"), "fresh": _b("проверить форум прямо сейчас")}, "scope")
_read("brief", "Сквозной разбор сразу по делам, людям и законам: «что в целом по нашим», «позиция по всем делам».",
      {"question": _s("вопрос целиком"), "focus": _e("forum", "family", "law", "all")}, "question")
_read("web_search", "Интернет: новости, погода, курсы, наука, техника, советы — всё не о семье и не о законах сервера.",
      {"query": _s("вопрос целиком")}, "query")
_read("draft", "Написать черновик текста, не публикуя.",
      {"kind": _e("announce", "event", "pr", "recruit", "congrats"), "topic": _s("о чём")}, "topic")
# ---------- справки: игра ----------
_read("game_price", "Почём товар продают на маркетплейсе игры.", {"query": _s("название, как в игре"), "kind": GOODS}, "query")
_read("game_market", "Обзор маркетплейса игры: ходовое, дорогое, дешёвое, что подорожало или подешевело, обороты.",
      {"view": _e(*gameapi.VIEWS), "kind": GOODS, "min": MONEY, "max": MONEY})
_read("game_rating", "Рейтинг семей в игре и наше место.", {"period": _e(*gameapi.PERIODS)})
_read("game_orgs", "Организации и семьи сервера игры: весь список или карточка одной.", {"name": _s()})
_read("game_zones", "Кто держит ПСН (multipurpose), зоны каптов (captures), особняки (mansions).", {"kind": _e(*gameapi.ZONES)})
_read("game_changes", "Кто забирал и терял точки в игре.", {"days": _n(1, 180), "kind": _e(*gameapi.ZONES), "name": _s("организация")})
_read("game_wars", "Войны семей в игре: кто на кого, кто победил.", {"days": _n(1, 90), "name": _s("организация")})
_read("game_arena", "Матчи арены в игре.", {"days": _n(1, 90)})
# ---------- справки: казна ----------
_read("treasury_balance", "Сколько в казне.")
_read("treasury_debtors", "Кто не сдал взнос.")
_read("salary_rates", "Ставки зарплат.")
_read("fine_list", "Неоплаченные штрафы.")
# ---------- сам автор ----------
_do("remind", "Напомнить автору через N минут.", {"minutes": _n(1, 1440), "text": _s("о чём")}, "minutes text")
_do("vacation", "Отпуск на любой срок; без имени — автору, другому — только если просят оформить ему.",
    {"days": _n(1, 3650), "until": _s("15.03.2027, 3 месяца, бессрочно"), **WHY, **WHO})
_do("vacation_end", "Вернуть из отпуска; без имени — автора.", WHO)
_do("paid_claim", "Автор сам говорит, что сдал взнос или оплатил штраф: заявка казначею.", {"what": _e("due", "fine"), "amount": MONEY}, "what")
_do("contract_take", "Автор говорит, что контракт компании взяли, начали: отметить «в работе».", {"contract": _s("как назвал: рыба…")}, "contract")
_do("contract_done", "Автор говорит, что контракт компании сдали: отметить.", {"contract": _s("как назвал: рыба, перевозки…")}, "contract")
_do("company_set", "Записать рейтинг компании, который назвал автор.", {"xp": _n(0, 1000000)}, "xp")
_do("company_rest", "Поправить перерыв (КД) контракта: через сколько минут можно брать, 0 — сейчас.",
    {"contract": _s(), "minutes": _n(0, 1440), "at": _s("или время: в 21:30")}, "contract")
_do("room", "Личная войс-комната автора: закрыть, открыть, скрыть, показать, лимит, имя.",
    {"op": _e("lock", "unlock", "hide", "show", "limit", "name"), "value": _s("число для limit, название для name")}, "op")
_do("forget", "Стереть досье бота на автора («забудь про меня»).")
_do("undo", "Откатить последнее действие автора через бота (10 минут): «верни как было».")
_do("image", "Нарисовать картинку; придёт отдельным сообщением.", {"text": _s("что нарисовать, подробно")}, "text")
_do("image_edit", "Изменить картинку, которую автор приложил или на которую ответил.", {"text": _s("что изменить")}, "text")
# ---------- войс и музыка ----------
_do("music_play", "Включить песню.", {"query": _s("песня или ссылка")}, "query")
_do("music_pause", "Музыку на паузу.")
_do("music_resume", "Продолжить музыку.")
_do("music_skip", "Следующий трек.")
_do("music_stop", "Выключить музыку.")
_do("music_volume", "Громкость музыки.", {"percent": _n(5, 150)}, "percent")
_do("listen", "Зайти в войс автора и слушать команды («зайди», «слушай»). Сказать что-то — say.")
_do("listen_stop", "Перестать слушать, но остаться в войсе.")
_do("leave", "Боту самому выйти из войса («уйди», «свали»).")
_do("say", "Произнести фразу в войсе; канал бот найдёт сам, автору там быть не нужно. Ответ принести — ask_voice.",
    {"text": _s("готовая фраза"), **WHO, "to": _id("id канала"), "to_name": _s("канал, если назван"), "all": _b("во всех войсах")}, "text")
_do("ask_voice", "Найти человека в войсе, спросить вслух и прислать его ответ в ЛС.",
    {**WHO, "question": _s("готовая фраза"), "report_to": _id("id, кому ответ; пусто — автору"), "report_to_name": _s()}, "names question")
_do("invite", "Позвать человека в войс к автору.", {**WHO, "text": _s("что передать")}, "names")
_do("move", "Перенести людей в другой войс.", {**FROM, "to": _id("id канала"), "to_name": _s("как назвал автор")}, "to_name")
_do("disconnect", "Выкинуть людей из войса. Самому боту выйти — leave.", FROM)
_do("voice_mute", "Выключить людям микрофоны в войсе.", FROM)
_do("voice_unmute", "Включить людям микрофоны в войсе.", FROM)
_do("protocol", "Вести протокол собрания в войсе автора или закончить его.", {"on": _b()}, "on")
_do("alarm", "Тревога голосом во всех войсах. Только по прямой просьбе.", {"text": _s()}, "text")
# ---------- сообщения и сборы ----------
_do("gather", "Объявить сбор.", {"what": _s(), "when": _s("как сказал автор: завтра 19:30, через 2 часа"), "where": _s()}, "what when")
_do("announce", "Опубликовать объявление семьи, сразу или в срок.",
    {"title": _s(), "text": _s(), "voice": _b("прочитать и в войсе"), "at": _s("когда, если позже: завтра 18:00")}, "title text")
_do("poll", "Опрос в этом канале.", {"question": _s(), "options": _l(), "hours": _n(1, 168)}, "question options")
_do("dm", "Написать в ЛС: названным людям или части семьи по filter. Кого не нашёл — переспроси, автору не шли.",
    {**WHO, "text": _s(), "filter": FILTER, "source": _s("family — всей семье, если просят всем; all — всем в войсах; channel:<id>")}, "text")
_do("ask_yesno", "Спросить людей в ЛС с кнопками «Да» и «Нет»; ответы придут автору.",
    {"text": _s("вопрос с датой и временем"), **WHO, "group": _s("вариант распределения, место работы или «вся семья»"), "filter": FILTER}, "text")
_do("chronicle", "Записать событие в летопись семьи.", {"text": _s()}, "text")
_do("purge", "Удалить последние сообщения в этом канале.", {"count": _n(1, 100)}, "count")
_do("slowmode", "Медленный режим в этом канале, 0 — выключить.", {"seconds": _n(0, 600)}, "seconds")
# ---------- кадры и наказания ----------
_do("accept", "Принять в семью вручную, без экзамена.", {**WHO, "nick": _s("ник в игре"), "static": _s("Static ID")}, "names")
_do("rank", "Сменить ранг.", {**WHO, "rank": _e(*config.BASE_RANKS)}, "names rank")
_do("post", "Выдать должность или снять (add false).", {**WHO, "post": POST, "add": _b()}, "names post add")
_do("promote_newbies", "Перевести всех готовых новичков в члены семьи; кто готов, бот отберёт сам.",
    {"min_days": _n(1, 365, "только если назвали срок"), "only_active": _b("false — и неактивных")})
_do("mentor_assign", "Назначить новичку наставника.", {**WHO, "mentor": _id("id наставника; пусто — подобрать")}, "names")
_do("warn", "Выговор; нескольким — все в одном вызове.", {**WHO, **WHY, "fine": _s("и штраф, если просят: 30к")}, "names reason")
_do("unwarn", "Снять с человека все выговоры.", WHO, "names")
_do("mute", "Запретить писать и говорить на время.", {**WHO, "minutes": _n(1, 1440), **WHY}, "names minutes")
_do("unmute", "Снять мут.", WHO, "names")
_do("nick", "Сменить ник на сервере; nick пустой — сбросить.", {**WHO, "nick": _s()}, "names")
_do("expel", "Исключить из семьи (с сервера не выгоняет).", {**WHO, **WHY}, "names reason")
_do("kick", "Выгнать с сервера.", {**WHO, **WHY}, "names reason")
_do("ban", "Забанить на сервере.", {**WHO, **WHY}, "names reason")
_do("bl_add", "Внести в чёрный список: человека сервера, ник или Static ID.",
    {**WHO, "nick": _s("ник в игре"), "static": _s("Static ID"), **WHY, "days": _n(0, 3650, "0 — навсегда")}, "reason")
_do("raid", "Режим защиты от рейда: включить на час или выключить.", {"on": _b()}, "on")
# ---------- казна ----------
_do("treasury_in", "Приход в казну (не взнос).", {"amount": MONEY, **WHO, **WHY}, "amount")
_do("treasury_out", "Расход из казны.", {"amount": MONEY, **WHY}, "amount reason")
_do("treasury_due", "Человек сдал членский взнос.", {**WHO, "amount": MONEY}, "names")
_do("dues_set", "Настроить членский взнос.", {"amount": _s("100к; 0 — отключить"), "period": _e("week", "month")}, "amount")
_do("salary_pay", "Выплатить названным людям, каждому эту сумму.", {**WHO, "amount": MONEY, **WHY}, "names amount")
_do("salary_role", "Выплатить всем с ролью, каждому эту сумму.", {"role": ROLE, "amount": MONEY, **WHY}, "role amount")
_do("salary_ranks", "Выплатить всем зарплаты по ставкам.", WHY)
_do("salary_rate_set", "Ставка зарплаты для роли.", {"role": ROLE, "amount": _s("30к; 0 — убрать")}, "role amount")
_do("fine_add", "Штраф человеку.", {**WHO, "amount": MONEY, **WHY}, "names amount")
_do("fine_paid", "Человек оплатил штраф.", {**WHO, "id": _n(1, 1000000000, "номер штрафа, если назван")}, "names")
# ---------- автопарк, дипломатия, дела, бот ----------
_do("car_add", "Добавить машину семьи; без людей — общая.", {"model": _s(), "plate": _s("номер"), **WHO, "note": _s()}, "model")
_do("car_give", "Передать машину человеку; без людей — в общий гараж.", {**CAR, **WHO})
_do("car_status", "Машина в ремонте или снова в строю.", {**CAR, "status": _e("ok", "repair"), "note": _s(), "cost": _s("цена ремонта: 50к")}, "status")
_do("car_remove", "Списать машину.", {**CAR, **WHY})
_do("relation_set", "Отношения с другой семьёй.", {"family": _s(), "status": _e(*config.RELATIONS), "note": _s()}, "family status")
_do("case_add", "Завести жалобу или иск против нашего человека в список дел (по словам или скрину).",
    {"kind": _e("жалоба", "иск", "прокуратура", "обращение"), "defendant": _s("на кого"), "static": _s("Static ID ответчика"),
     "applicant": _s("кто подал"), "title": _s(), "summary": _s("суть"), "section": _s("куда подано"), "case_no": _s("номер дела"),
     "url": _s("ссылка на тему")}, "defendant")
_do("bot_request", "Заказать боту новую возможность, которой нет («научись…»).", {"text": _s("подробно, что нужно")}, "text")


def schema(types):
    """Инструменты для запроса к Claude. Порядок — всегда как в TOOLS, в каком бы виде ни пришли типы: иначе кэш запроса не работает."""
    want = set(types)
    return [{"name": t.name, "description": t.when,
             "input_schema": {"type": "object", "properties": t.fields, **({"required": list(t.required)} if t.required else {})}}
            for t in TOOLS.values() if t.name in want]


BAD: Any = object()  # значение не подошло — поля не будет
EMPTY = ("", "null", "none")
YES, NO = ("true", "1", "да", "yes"), ("false", "0", "нет", "no")


def _text(v):
    """Строка или число → строка; прочее — BAD."""
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return BAD
    v = str(int(v)) if isinstance(v, float) and v.is_integer() else str(v).strip()
    return BAD if v.lower() in EMPTY else v


def _discord_id(v):
    m = re.fullmatch(r"<?[@#]?!?(\d{1,25})>?", s) if (s := _text(v)) is not BAD else None
    return int(m[1]) if m and int(m[1]) else BAD


def _fit(v, spec):
    """Значение → к типу из схемы или BAD. Границы чисел не режем: это делает само действие и честно говорит, что урезало."""
    kind = spec["type"]
    if kind == "object":
        if not isinstance(v, dict):
            return BAD
        out = {}
        for k, x in v.items():
            if x is None:
                continue
            x = _fit(x, spec["properties"][k]) if k in spec["properties"] else BAD
            if x is BAD:  # признак потерялся — под остальные подошло бы больше людей, чем просили
                return BAD
            out[k] = x
        return out or BAD
    if kind == "array":
        items = [x for x in map(_text, v if isinstance(v, (list, tuple)) else [v]) if x is not BAD]
        return items or BAD
    if kind == "boolean":
        s = str(v).strip().lower()
        return True if s in YES else False if s in NO else BAD
    if kind == "integer":
        try:
            return BAD if isinstance(v, bool) else int(float(str(v).strip().replace(",", ".")))
        except (ValueError, OverflowError):
            return BAD
    if spec.get("pattern") == ID:
        return _discord_id(v)
    if isinstance(v, list):
        v = ", ".join(x for x in map(_text, v) if x is not BAD)
    s = _text(v)
    if s is BAD or "enum" not in spec:
        return s
    return s.lower() if s.lower() in spec["enum"] else BAD


def action(name, args) -> dict | None:
    """Вызов инструмента → действие помощника {"type": name, …}: только описанные поля, приведённые к своим типам; служебные
    «_…» и мусор выброшены. Нет такого инструмента — None. Имя вместо id в users остаётся строкой: его в names уберёт assistant.tidy."""
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        return None
    out: dict[str, Any] = {"type": tool.name}
    for k, spec in tool.fields.items():
        v = args.get(k) if isinstance(args, dict) else None
        if v is None or (v := _fit(v, spec)) is BAD:
            continue
        out[k] = v
    if "users" in out:
        out["users"] = [x if (uid := _discord_id(x)) is BAD else uid for x in out["users"]]
        if isinstance(first := out["users"][0], int):  # часть действий смотрит на user: «кому», а не «себе»
            out["user"] = first
    return out


def _blank(v):
    if isinstance(v, (list, tuple, dict)):
        return all(map(_blank, v.values() if isinstance(v, dict) else v))
    return v is None or isinstance(v, str) and v.strip().lower() in EMPTY


def wrong(args, raw, act) -> str | None:
    """Что не так с полями вызова (текст для модели) или None. raw — после action(), act — он же после assistant.tidy(). Молча терять
    поле нельзя: без суммы «поставь ставку» значит «убери её», без отбора «напиши новичкам» ушло бы всей семье."""
    tool = TOOLS[raw["type"]]
    lost = [k for k in tool.fields if isinstance(args, dict) and k in args and k not in raw and not _blank(args[k])]
    if lost:
        return f"Не понял значение полей: {', '.join(lost)} — сверь их с описанием «{tool.name}»."
    short = [k for k in tool.required if act.get(k) in (None, "", []) and not (k == "names" and act.get("users"))]
    return f"Не хватает полей: {', '.join('names или users' if k == 'names' else k for k in short)}." if short else None
