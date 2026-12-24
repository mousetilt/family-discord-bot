# -*- coding: utf-8 -*-
"""Запросы семей на оформление панелей — этим пользуется Claude на ПК владельца (сайт: core/webdesign.py, ключ — как у announce.py).

  python tools/design.py list [--all]                      — кто ждёт заготовку
  python tools/design.py show 7                            — переписка, цвет семьи, текущая тема
  python tools/design.py file 7 msg-….jpg out.jpg          — картинка-пример из запроса
  python tools/design.py preview theme.json папка [--panels ch_review,ch_treasury_log|all] [--accent #4C7BD9] [--home]
                                                           — нарисовать заготовку здесь, без сети, и посмотреть глазами
  python tools/design.py send 7 --text "…" [--theme theme.json] [--panels ch_review] [--image пример.jpg …]
theme.json — поля core/design (цвета #rrggbb, ornament, font, frame, tile, fill, …). Свой фон и герб: "image" и "emblem" — путь к файлу
рядом с theme.json. Без --panels заготовка для всех панелей; с ними — только для этих (там можно и "title", "sub")."""
import argparse
import base64
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tools")]


def read(path):
    with open(path, "rb") as f:
        return f.read()


def load(path):
    """theme.json → (тема без картинок, {"image": байты, "emblem": байты})."""
    t = json.loads(read(path).decode("utf-8-sig"))
    here = os.path.dirname(os.path.abspath(path))
    pics = {k: read(os.path.join(here, t.pop(k))) for k in ("image", "emblem") if t.get(k)}
    if "emblem" in pics:
        t.setdefault("crest", "own")
    return t, pics


def preview(a):
    from core import design, design_demo
    t, pics = load(a.theme)
    want = list(design_demo.PANELS) if a.panels == "all" else a.panels.split(",")
    full = design.full(a.home, a.accent, design.clean(t, True, a.home))
    os.makedirs(a.out, exist_ok=True)
    out = []
    for p in want:
        path = os.path.join(a.out, f"{p}.jpg")
        with open(path, "wb") as f:
            f.write(design_demo.render(full, p, a.home, None, pics.get("image"), pics.get("emblem")))
        out.append(path)
    return {"ok": True, "saved": out, "ignored": sorted(set(t) - set(design.clean(t, True, a.home)))}


def reply(a):
    """Тело ответа для API."""
    t, pics = load(a.theme) if a.theme else (None, {})
    images = [{"data": base64.b64encode(v).decode(), "as": k} for k, v in pics.items()]
    images += [{"data": base64.b64encode(read(p)).decode()} for p in a.image]
    return {"text": a.text, "theme": t, "panels": [p for p in (a.panels or "").split(",") if p], "images": images}


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").add_argument("--all", action="store_true")
    sub.add_parser("show").add_argument("id", type=int)
    s = sub.add_parser("file")
    s.add_argument("id", type=int)
    s.add_argument("name")
    s.add_argument("out")
    s = sub.add_parser("preview")
    s.add_argument("theme")
    s.add_argument("out")
    s.add_argument("--panels", default="hub_member,ch_review,ch_treasury_log,roster")
    s.add_argument("--accent", default="#d9b25f")
    s.add_argument("--home", action="store_true")
    s = sub.add_parser("send")
    s.add_argument("id", type=int)
    s.add_argument("--text", default="")
    s.add_argument("--theme")
    s.add_argument("--panels")
    s.add_argument("--image", action="append", default=[])
    a = p.parse_args(argv)
    from announce import call
    if a.cmd == "list":
        res = call("/api/v1/design" + ("?all=1" if a.all else ""))
    elif a.cmd == "show":
        res = call(f"/api/v1/design/{a.id}")
    elif a.cmd == "file":
        with open(a.out, "wb") as f:
            f.write(call(f"/api/v1/design/{a.id}/file/{a.name}", raw=True))
        res = {"ok": True, "saved": a.out}
    elif a.cmd == "preview":
        res = preview(a)
    else:
        res = call(f"/api/v1/design/{a.id}/reply", reply(a))
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
