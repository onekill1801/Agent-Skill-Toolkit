#!/usr/bin/env python3
"""Danh mục chức năng cho THÀNH VIÊN NHÓM: việc nào tự làm trên máy mình, việc nào gửi host, việc nào chưa mở.

Một nguồn duy nhất: docs/team/capabilities.json (tracked). Lệnh này đọc, kiểm, và sinh bản đọc cho người:

    python capabilities.py list [--group local|host|owner] [--json]
    python capabilities.py show <id>
    python capabilities.py check            # mọi skill / slash command / tool / lệnh @bot được nhắc tới phải tồn tại
    python capabilities.py render [--out-dir docs/team]   # -> CAPABILITIES.md

Chỉ đọc + ghi 2 file sinh ra; không gọi mạng, không đọc .env/secret.
"""

import argparse
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(_HERE, "..", "..", "..", ".."))
SKILLS = os.path.join(ROOT, ".claude", "skills")
CATALOG = os.path.join(ROOT, "docs", "team", "capabilities.json")
BOARD_CMDS = os.path.join(SKILLS, "_runtime", "agent_skill_toolkit", "workflows", "group_board", "commands.py")
GROUP_ORDER = ("local", "host", "owner")
MODE_LABEL = {"read": "chỉ đọc", "write": "có ghi (hỏi xác nhận)"}

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass


def load(path: str = CATALOG) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _board_names() -> set:
    try:
        with open(BOARD_CMDS, encoding="utf-8") as fh:
            src = fh.read()
    except OSError:
        return set()
    return set(re.findall(r'^\s*\("(\w+)", re\.compile', src, re.M))


def _tool_exists(name: str) -> bool:
    if not os.path.isdir(SKILLS):
        return False
    for skill in os.listdir(SKILLS):
        if os.path.isfile(os.path.join(SKILLS, skill, "tools", name + ".py")):
            return True
    return False


def check(cat: dict) -> list:
    """Problems as strings; [] = catalog matches the code."""
    probs, seen, board = [], set(), _board_names()
    groups = cat.get("groups") or {}
    for g in GROUP_ORDER:
        if g not in groups:
            probs.append(f"thiếu nhóm '{g}'")
    for it in cat.get("items") or []:
        iid = it.get("id") or "?"
        if iid in seen:
            probs.append(f"{iid}: id trùng")
        seen.add(iid)
        for k in ("group", "mode", "title", "what"):
            if not it.get(k):
                probs.append(f"{iid}: thiếu '{k}'")
        if it.get("group") not in groups:
            probs.append(f"{iid}: nhóm '{it.get('group')}' không có")
        if it.get("mode") not in MODE_LABEL:
            probs.append(f"{iid}: mode '{it.get('mode')}' không hợp lệ")
        if it.get("group") in ("local", "host") and not it.get("how"):
            probs.append(f"{iid}: thiếu cách dùng 'how'")
        for ref in it.get("refs") or []:
            kind, name = (list(ref) + ["", ""])[:2]
            ok = {"skill": lambda n: os.path.isfile(os.path.join(SKILLS, n, "SKILL.md")),
                  "command": lambda n: os.path.isfile(os.path.join(ROOT, ".claude", "commands", n + ".md")),
                  "tool": _tool_exists,
                  "board": lambda n: n in board}.get(kind)
            if ok is None:
                probs.append(f"{iid}: loại ref '{kind}' lạ")
            elif not ok(name):
                probs.append(f"{iid}: {kind} '{name}' không tồn tại")
    return probs


def items(cat: dict, group: str = "") -> list:
    return [it for it in cat.get("items") or [] if not group or it.get("group") == group]


# ----------------------------------------------------------------------------- render

def render_md(cat: dict) -> str:
    out = ["# Toolkit làm được gì — danh mục cho thành viên nhóm", "",
           f"> Sinh tự động từ `docs/team/capabilities.json` (cập nhật {cat.get('updated', '?')}) bằng "
           "`python agentkit.py capabilities render`. Đừng sửa tay file này. Hướng dẫn cài: `docs/team/TEAM-GUIDE.md`.", ""]
    for g in GROUP_ORDER:
        meta = cat["groups"][g]
        out += [f"## {meta['title']}", "", meta["desc"], ""]
        for it in items(cat, g):
            status = f" — _{it['status']}_" if it.get("status") else ""
            out += [f"### {it['title']}{status}", "", it["what"], "",
                    f"- Loại: {MODE_LABEL[it['mode']]}"]
            for h in it.get("how") or []:
                out.append(f"- Cách dùng: `{h}`")
            if it.get("needs"):
                out.append("- Cần khoá `.env`: " + ", ".join(f"`{k}`" for k in it["needs"]))
            out.append("")
    return "\n".join(out).rstrip() + "\n"


def render(cat: dict, out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    md = os.path.join(out_dir, "CAPABILITIES.md")
    for path, text in ((md, render_md(cat)),):
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    return {"written": [md]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="capabilities.py", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("--group", choices=GROUP_ORDER, default="")
    p.add_argument("--json", action="store_true")
    s = sub.add_parser("show")
    s.add_argument("id")
    sub.add_parser("check")
    r = sub.add_parser("render")
    r.add_argument("--out-dir", default=os.path.dirname(CATALOG))
    a = ap.parse_args(argv)
    cat = load()
    if a.cmd == "check":
        probs = check(cat)
        print(json.dumps({"ok": not probs, "problems": probs}, ensure_ascii=False, indent=2))
        return 1 if probs else 0
    if a.cmd == "render":
        probs = check(cat)
        if probs:
            print(json.dumps({"error": True, "message": "catalog không khớp code", "problems": probs},
                             ensure_ascii=False, indent=2))
            return 1
        print(json.dumps(render(cat, a.out_dir), ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "show":
        it = next((x for x in items(cat) if x["id"] == a.id), None)
        if not it:
            print(json.dumps({"error": True, "message": f"không có mục '{a.id}'"}, ensure_ascii=False))
            return 1
        print(json.dumps(it, ensure_ascii=False, indent=2))
        return 0
    rows = items(cat, a.group)
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for g in GROUP_ORDER:
        sel = [x for x in rows if x["group"] == g]
        if not sel:
            continue
        print(f"\n== {cat['groups'][g]['title']}")
        for x in sel:
            how = (x.get("how") or [""])[0]
            print(f"  {x['id']:<18} {x['title']}" + (f"  →  {how}" if how else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
