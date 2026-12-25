# -*- coding: utf-8 -*-
"""Инструменты Claude (core/toolbox): описано каждое действие помощника, и поля те же, что читает код."""
import ast
import functools
import inspect
import json
import textwrap
import unittest

from cogs import assistant as A
from cogs import automation, forumwatch, game, garage, treasury, voice_rooms
from core import brief, config, gameapi, insights, listed, people, toolbox

COGS = {"Treasury": treasury.Treasury, "Garage": garage.Garage, "Game": game.Game, "ForumWatch": forumwatch.ForumWatch}
PEOPLE = {"users", "names", "source"}
UNKNOWN = object()


@functools.lru_cache(None)
def parsed(fn):
    return ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]


class Reader:
    """Какие поля действия читает код, если тип — t: проходит функцию, отсекая ветки «if t == …» других действий,
    и заходит в функции, которым действие передали дальше."""

    def __init__(self, t):
        self.t, self.fields, self.names, self.seen = t, set(), set(), set()

    def go(self, fn, param="a"):
        fn = inspect.unwrap(fn)
        if (fn, param) in self.seen:
            return self
        self.seen.add((fn, param))
        tree = parsed(fn)
        old = getattr(self, "ctx", None)
        self.ctx = {"acts": {param}, "types": {"t"}, "cogs": {}, "loops": {}, "glob": fn.__globals__, "fn": fn}
        self.block(tree.body)
        self.ctx = old
        return self

    def is_type(self, e):
        return isinstance(e, ast.Name) and e.id in self.ctx["types"] or \
            isinstance(e, ast.Subscript) and self.is_act(e.value) and isinstance(e.slice, ast.Constant) and e.slice.value == "type"

    def is_act(self, e):
        return isinstance(e, ast.Name) and e.id in self.ctx["acts"]

    def value(self, e):
        """Условие для нашего типа: True · False · UNKNOWN (зависит от данных)."""
        if isinstance(e, ast.BoolOp):
            stop = isinstance(e.op, ast.Or)
            got = []
            for x in e.values:
                got.append(self.value(x))
                if got[-1] is stop:
                    return stop
            return UNKNOWN if UNKNOWN in got else not stop
        if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            v = self.value(e.operand)
            return v if v is UNKNOWN else not v
        if isinstance(e, ast.Compare) and self.is_type(e.left) and len(e.ops) == 1:
            try:
                right = eval(compile(ast.Expression(e.comparators[0]), "<test>", "eval"), self.ctx["glob"])  # noqa: S307 — свой же код
            except Exception:  # noqa: BLE001 — сравнивают с местной переменной
                right = None
            if right is not None:
                return {ast.Eq: lambda: self.t == right, ast.NotEq: lambda: self.t != right, ast.In: lambda: self.t in right,
                        ast.NotIn: lambda: self.t not in right}[type(e.ops[0])]()
        if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "startswith" and self.is_type(e.func.value):
            return self.t.startswith(e.args[0].value)
        if isinstance(e, ast.Name) and e.id in self.ctx["cogs"]:
            return True  # модуль загружен
        self.look(e)
        return UNKNOWN

    def block(self, body):
        """→ True, если дальше этого места для нашего типа код не идёт."""
        for s in body:
            if isinstance(s, ast.If):
                v = self.value(s.test)
                ends = [self.block(b) for b, on in ((s.body, v is not False), (s.orelse, v is not True)) if on]
                if all(ends):
                    return True
            elif isinstance(s, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.FunctionDef, ast.AsyncFunctionDef)):
                for f, v in ast.iter_fields(s):
                    if f in ("body", "orelse", "finalbody"):
                        self.block(v)
                    elif f == "handlers":
                        for h in v:
                            self.block(h.body)
                    elif isinstance(v, ast.AST):
                        self.look(v)
            else:
                if isinstance(s, ast.Assign):
                    self.assign(s)
                self.look(s)
                if isinstance(s, (ast.Return, ast.Continue, ast.Raise, ast.Break)):
                    return True
        return False

    def assign(self, s):
        pairs = [(s.targets[0], s.value)]
        if isinstance(s.targets[0], ast.Tuple) and isinstance(s.value, ast.Tuple):
            pairs = list(zip(s.targets[0].elts, s.value.elts))
        for to, v in pairs:
            if not isinstance(to, ast.Name):
                continue
            if isinstance(v, ast.Dict) and any(k is None and self.is_act(x) for k, x in zip(v.keys, v.values)):
                self.ctx["acts"].add(to.id)  # a2 = {**a, …}
            for c in ast.walk(v):
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "get_cog":
                    self.ctx["cogs"][to.id] = c.args[0].value

    def look(self, e):
        if e is None or self.is_type(e):
            return
        if isinstance(e, ast.IfExp) or isinstance(e, ast.BoolOp):
            if isinstance(e, ast.BoolOp):
                self.value(e)
                return
            v = self.value(e.test)
            for x, on in ((e.body, v is not False), (e.orelse, v is not True)):
                if on:
                    self.look(x)
            return
        if isinstance(e, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            for g in e.generators:
                if isinstance(g.target, ast.Name) and isinstance(g.iter, ast.Tuple):
                    self.ctx["loops"][g.target.id] = [x.value for x in g.iter.elts if isinstance(x, ast.Constant)]
        if isinstance(e, ast.Name):
            self.names.add((self.ctx["fn"].__name__, e.id))
        if isinstance(e, ast.Subscript) and self.is_act(e.value) and isinstance(e.slice, ast.Constant):
            self.fields.add(e.slice.value)
        if isinstance(e, ast.Call):
            self.call(e)
        for x in ast.iter_child_nodes(e):
            self.look(x)

    def call(self, e):
        f = e.func
        if isinstance(f, ast.Attribute) and f.attr == "get" and self.is_act(f.value):
            k = e.args[0]
            self.fields.update([k.value] if isinstance(k, ast.Constant) else self.ctx["loops"].get(k.id, []))
            return
        at = next((i for i, x in enumerate(e.args) if self.is_act(x) or isinstance(x, ast.Dict) and any(
            k is None and self.is_act(v) for k, v in zip(x.keys, x.values))), None)
        if at is None:
            return
        fn = None
        if isinstance(f, ast.Attribute):
            name = f.value.id if isinstance(f.value, ast.Name) else None
            own = next((c for c in (A.Assistant, *COGS.values()) if c.__dict__.get(self.ctx["fn"].__name__)), None)
            where = own if name == "self" else COGS.get(self.ctx["cogs"].get(name, "")) or (people if name == "people" else None)
            fn = getattr(where, f.attr, None)
        elif isinstance(f, ast.Name):
            fn = self.ctx["glob"].get(f.id)
        if inspect.isfunction(fn):
            params = [p for p in inspect.signature(fn).parameters if p != "self"]
            self.go(fn, params[at])


def reads(t, *roots):
    r = Reader(t)
    for fn in roots:
        r.go(fn)
    return r


def told(t):
    """Поля действия по коду: выполнение, справка и проверка перед «Выполнить»."""
    r = reads(t, A.Assistant.run, A.Assistant.info, A.Assistant.problem)
    return {f for f in r.fields - PEOPLE - {"user", "type"} if not f.startswith("_")}


# Код поле читает, а этому действию оно ни к чему: общая на несколько действий строка разбора или второе имя того же поля
SKIP = {"car": {"car_give", "car_status", "car_remove"}, "target_name": {"say", "ask_voice"}, "text": {"ask_voice"},
        "minutes": {"unmute"}, "reason": {"unmute"}, "amount": {"salary_ranks", "salary_rates", "treasury_balance", "treasury_debtors", "fine_list", "fine_paid"},
        "percent": {"music_pause", "music_resume", "music_skip", "music_stop"},
        "days": {"game_market", "game_rating", "game_orgs", "game_zones"},
        "name": {"game_market", "game_rating", "game_zones", "game_arena"}}


class Toolbox(unittest.TestCase):
    def test_every_action(self):
        self.assertEqual(set(toolbox.TOOLS), set(A.PERMS))
        for n, t in toolbox.TOOLS.items():
            self.assertEqual((t.name, t.reads), (n, n in A.ASK))
            self.assertTrue(8 <= len(t.when) <= 220, n)
            self.assertLessEqual(set(t.required), set(t.fields), n)

    def test_fields_as_in_code(self):
        self.assertEqual(told("warn"), {"reason", "fine"})  # сам разбор кода работает
        self.assertEqual(told("law_doc"), {"kind", "question", "facts"})
        for n, t in toolbox.TOOLS.items():
            with self.subTest(n):
                mine, code = set(t.fields) - PEOPLE - {"filter"}, told(n)
                self.assertEqual(mine - code, set(), "описано, но код этого не читает")
                self.assertEqual({f for f in code - mine if n not in SKIP.get(f, ())}, set(), "код читает, а в описании нет")

    def test_people_as_in_code(self):
        for n, t in toolbox.TOOLS.items():
            with self.subTest(n):
                r = reads(n, A.Assistant.run, A.Assistant.info)
                if n in A.TREASURY_ACTS or n.startswith("car_"):  # там человек приходит отдельным аргументом
                    uses = ("speech", "who") in r.names or ("speech", "member") in r.names
                else:
                    uses = "users" in r.fields
                self.assertEqual("users" in t.fields, uses)
                self.assertEqual("users" in t.fields, "names" in t.fields)
        for n in A.NEED_PERSON | listed.SINGLE:
            self.assertIn("names", toolbox.TOOLS[n].fields, n)
        for n in A.NEED_PERSON:
            self.assertIn("names", toolbox.TOOLS[n].required, n)

    def test_groups(self):
        want = people.filters({}).keys() - {"in_family", "limit"}
        for n in ("dm", "ask_yesno"):
            self.assertEqual(set(toolbox.TOOLS[n].fields["filter"]["properties"]), want)
        self.assertEqual({n for n, t in toolbox.TOOLS.items() if "source" in t.fields},
                         {"dm", "move", "disconnect", "voice_mute", "voice_unmute"})

    def test_enums_as_in_code(self):
        def enum(n, f):
            return set(toolbox.TOOLS[n].fields[f]["enum"])
        for n, f, code in (("draft", "kind", automation.DRAFT_KINDS), ("room", "op", voice_rooms.SPEECH), ("brief", "focus", brief.FOCUS),
                           ("insights", "topic", insights.TOPICS), ("dues_set", "period", treasury.PERIODS),
                           ("salary_role", "role", treasury.RATE_ROLES), ("salary_rate_set", "role", treasury.RATE_ROLES),
                           ("post", "post", config.STAFF_POSTS), ("rank", "rank", config.BASE_RANKS),
                           ("relation_set", "status", config.RELATIONS), ("game_market", "view", gameapi.VIEWS)):
            self.assertEqual(enum(n, f), set(code), n)

    def test_schema(self):
        def check(s, path):
            self.assertIn(s["type"], ("string", "integer", "boolean", "array", "object"), path)
            self.assertLessEqual(set(s), {"type", "description", "enum", "items", "properties", "required", "minimum", "maximum", "pattern"}, path)
            self.assertEqual("items" in s, s["type"] == "array", path)
            self.assertEqual("properties" in s, s["type"] == "object", path)
            if "enum" in s:
                self.assertEqual(len(s["enum"]), len(set(s["enum"])), path)
            if "minimum" in s:
                self.assertLess(s["minimum"], s["maximum"], path)
            for k, v in s.get("properties", {}).items():
                self.assertRegex(k, r"^[a-z][a-z_]*$")
                check(v, f"{path}.{k}")
            if "items" in s:
                check(s["items"], path)
        got = toolbox.schema(toolbox.TOOLS)
        self.assertEqual(len(got), len(A.PERMS))
        for t in got:
            self.assertEqual(set(t), {"name", "description", "input_schema"})
            self.assertRegex(t["name"], r"^[a-zA-Z0-9_-]{1,64}$")
            check(t["input_schema"], t["name"])
        self.assertEqual(json.loads(json.dumps(got)), got)

    def test_order_and_size(self):
        some = ["warn", "law", "dm", "queue"]
        a, b = toolbox.schema(some), toolbox.schema([*reversed(some), "law", "нет такого"])
        self.assertEqual(json.dumps(a), json.dumps(b))
        self.assertEqual([x["name"] for x in toolbox.schema(set(toolbox.TOOLS))], list(toolbox.TOOLS))
        size = len(json.dumps(toolbox.schema(toolbox.TOOLS), ensure_ascii=False, separators=(",", ":")))
        self.assertLess(size, 33000)  # весь набор — в каждом запросе

    def test_action_cleans(self):
        do = toolbox.action
        self.assertEqual(do("warn", {"users": ["<@12>", 34], "names": "Петя", "reason": " опоздал ", "_ids": [1], "_group": "x",
                                     "type": "ban", "zzz": 1, "fine": 30000}),
                         {"type": "warn", "users": [12, 34], "user": 12, "names": ["Петя"], "reason": "опоздал", "fine": "30000"})
        self.assertEqual(do("mute", {"names": ["Петя"], "minutes": "5000", "reason": None}),
                         {"type": "mute", "names": ["Петя"], "minutes": 5000})  # об урезанном сроке скажет само действие
        self.assertEqual(do("post", {"names": ["Петя"], "post": "Mentor", "add": "false"}),
                         {"type": "post", "names": ["Петя"], "post": "mentor", "add": False})
        self.assertEqual(do("move", {"to": "<#77>", "to_name": "Балкон", "source": "my"}),
                         {"type": "move", "to": 77, "to_name": "Балкон", "source": "my"})
        for bad in (None, [], "x", {"minutes": "скоро", "text": {"a": 1}}, {"minutes": True}, {"minutes": float("inf")}, {"text": "null"}):
            self.assertEqual(do("remind", bad), {"type": "remind"})
        for name in ("нет такого", None, ["warn"], "_run"):
            self.assertIsNone(do(name, {}))

    def test_action_filter_never_wider(self):
        """Признак не поняли — рассылки «почти всем» не будет."""
        f = {"rank": "newbie", "exam": False, "warns": None}
        self.assertEqual(toolbox.action("dm", {"text": "т", "filter": f})["filter"], {"rank": "newbie", "exam": False})
        for wrong in ({"rank": "newbie", "exam": "как-то"}, {"rank": "newbie", "city": "Казань"}, {"_ids": [1]}, {}, "все"):
            self.assertNotIn("filter", toolbox.action("dm", {"text": "т", "filter": wrong}))

    def test_action_goes_through_tidy(self):
        a = toolbox.action("vacation", {"users": ["55"], "days": "7"})
        self.assertEqual(A.tidy([a]), [{"type": "vacation", "days": 7, "users": [55], "user": 55}])
        a = toolbox.action("warn", {"users": ["Дима"], "reason": "т"})  # имя вместо id
        self.assertEqual(A.tidy([a]), [{"type": "warn", "reason": "т", "names": ["Дима"]}])


if __name__ == "__main__":
    unittest.main()
