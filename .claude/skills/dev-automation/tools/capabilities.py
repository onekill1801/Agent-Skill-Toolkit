#!/usr/bin/env python3
"""Danh mục chức năng cho THÀNH VIÊN NHÓM: việc nào tự làm trên máy mình, việc nào gửi host, việc nào chưa mở.

Một nguồn duy nhất: docs/team/capabilities.json (tracked). Lệnh này đọc, kiểm, và sinh bản đọc cho người:

    python capabilities.py list [--group local|host|owner] [--json]
    python capabilities.py show <id>
    python capabilities.py check            # mọi skill / slash command / tool / lệnh @bot được nhắc tới phải tồn tại
    python capabilities.py render [--out-dir docs/team]   # -> CAPABILITIES.md + capabilities.html (màn tĩnh)

Chỉ đọc + ghi 2 file sinh ra; không gọi mạng, không đọc .env/secret.
"""

import argparse
import html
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


GUIDE = os.path.join(os.path.dirname(CATALOG), "TEAM-GUIDE.md")


def _inline(s: str) -> str:
    """The Markdown inline subset TEAM-GUIDE.md uses: `code`, **bold**, [text](url). Escapes everything else."""
    out, pos = [], 0
    for m in re.finditer(r"`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\(([^)\s]+)\)", s):
        out.append(html.escape(s[pos:m.start()]))
        if m.group(1) is not None:
            out.append(f"<code>{html.escape(m.group(1))}</code>")
        elif m.group(2) is not None:
            out.append(f"<strong>{_inline(m.group(2))}</strong>")
        else:
            url = m.group(4)
            if url.endswith(("CAPABILITIES.md", "capabilities.html")):
                url = "#catalog"                      # the catalog is on this same page
            elif not re.match(r"^(https?://|#)", url):
                out.append(_inline(m.group(3)))       # repo-relative link: text only
                pos = m.end()
                continue
            out.append(f'<a href="{html.escape(url)}">{_inline(m.group(3))}</a>')
        pos = m.end()
    out.append(html.escape(s[pos:]))
    return "".join(out)


def md_to_html(md: str) -> str:
    """Block subset: headings, paragraphs, - / 1. lists (one level, indented continuation), | tables, > quotes."""
    lines, out, i = md.splitlines(), [], 0

    def cells(row):
        return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row.strip().strip("|"))]

    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            i += 1
            continue
        h = re.match(r"^(#{1,3})\s+(.*)$", ln)
        if h:
            lvl = len(h.group(1)) + 1                 # page <h1> is the page title
            out.append(f"<h{lvl}>{_inline(h.group(2))}</h{lvl}>")
            i += 1
            continue
        if ln.lstrip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(lines[i])
                i += 1
            head, body = cells(rows[0]), [r for r in rows[1:] if not re.match(r"^\s*\|[\s:|-]+\|\s*$", r)]
            out.append('<div class="scroll"><table><thead><tr>' + "".join(f"<th>{_inline(c)}</th>" for c in head)
                       + "</tr></thead><tbody>" + "".join(
                           "<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells(r)) + "</tr>" for r in body)
                       + "</tbody></table></div>")
            continue
        lm = re.match(r"^(\s*)(-|\d+\.)\s+(.*)$", ln)
        if lm:
            tag = "ol" if lm.group(2)[0].isdigit() else "ul"
            start = f' start="{int(lm.group(2)[:-1])}"' if tag == "ol" and lm.group(2)[:-1] != "1" else ""
            items_, base = [], len(lm.group(1))
            while i < len(lines):
                m2 = re.match(r"^(\s*)(-|\d+\.)\s+(.*)$", lines[i])
                if m2 and len(m2.group(1)) == base:
                    items_.append([m2.group(3)])
                elif lines[i].strip() and lines[i].startswith(" " * (base + 2)) and items_:
                    items_[-1].append(lines[i][base + 3:] if tag == "ol" else lines[i][base + 2:])   # continuation
                elif not lines[i].strip() and items_:
                    nxt = next((x for x in lines[i + 1:] if x.strip()), "")   # blank line inside the list?
                    m3 = re.match(r"^(\s*)(-|\d+\.)\s+", nxt)
                    if (m3 and len(m3.group(1)) == base) or nxt.startswith(" " * (base + 2)):
                        items_[-1].append("")
                    else:
                        break
                else:
                    break
                i += 1
            out.append(f"<{tag}{start}>" + "".join(f"<li>{md_to_html(chr(10).join(it))}</li>" for it in items_)
                       + f"</{tag}>")
            continue
        if ln.startswith(">"):
            buf = []
            while i < len(lines) and lines[i].startswith(">"):
                buf.append(lines[i].lstrip("> "))
                i += 1
            out.append(f"<blockquote>{_inline(' '.join(buf))}</blockquote>")
            continue
        buf = []
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,3}\s|\s*\||\s*(-|\d+\.)\s|>)", lines[i]):
            buf.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_inline(' '.join(buf))}</p>")
    return "\n".join(out)


def _guide_html() -> str:
    try:
        with open(GUIDE, encoding="utf-8") as fh:
            md = fh.read()
    except OSError:
        return "<p>Chưa có TEAM-GUIDE.md.</p>"
    md = re.sub(r"\A#\s+.*\n", "", md)                # its title duplicates the tab name
    return md_to_html(md)


_CSS = """
:root{color-scheme:light dark;--bg:light-dark(#fff,#0f1613);--ink:light-dark(#14201c,#e6efe9);--mut:light-dark(#4d5c56,#a3b3ac);
--line:light-dark(#d8e0dc,#2c3a35);--card:light-dark(#f4f7f5,#16201c);--deep:#00463c;--lime:#e6f5c8;--coral:#ff6f59;--acc:light-dark(#00695a,#7fd8c2)}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}html{scroll-padding-top:72px}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;overflow-x:clip}
h1,h2,h3,h4{font-family:"Inter Tight",Inter,system-ui,sans-serif;line-height:1.15}
.top{background:var(--deep);color:#fff}.wrap{max-width:1100px;margin:0 auto;padding:0 18px}
.top .wrap{padding-top:36px;padding-bottom:28px}
.top h1{font-size:clamp(32px,5vw,48px);line-height:1.05;margin:0 0 10px;font-weight:700}
.top p{margin:0;max-width:62ch;color:var(--lime)}
.flow{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);gap:14px;align-items:stretch;margin-top:26px}
.node{background:rgba(255,255,255,.08);border:1px solid rgba(230,245,200,.35);border-radius:10px;padding:16px}
.node b{display:block;font:700 20px "Inter Tight",Inter,sans-serif;color:#fff}.node span{color:var(--lime);font-size:14px}
.node .n{font:700 40px/1 "Inter Tight",Inter,sans-serif;color:var(--lime);margin-top:10px}
.arrow{align-self:center;color:var(--coral);font-weight:700;text-align:center;font-size:14px;max-width:130px}
.arrow i{display:block;font-style:normal;font-size:28px;line-height:1}
nav{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line)}
nav .wrap{display:flex;gap:6px;flex-wrap:wrap;align-items:center;padding-top:10px;padding-bottom:10px}
nav a{padding:10px 14px;border-radius:8px;color:var(--ink);text-decoration:none;font-weight:600}
nav a[aria-current=page]{background:var(--deep);color:#fff}
main .wrap{padding-top:22px;padding-bottom:64px}
.tools{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:6px}
input{flex:1;min-width:220px;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:16px Inter,system-ui,sans-serif}
button{min-height:44px;padding:8px 14px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit;cursor:pointer}
button[aria-pressed=true]{background:var(--deep);border-color:var(--deep);color:#fff}
:focus-visible{outline:3px solid var(--coral);outline-offset:2px}
section{margin-top:26px}section h2{font-size:24px;margin:0 0 4px}.gdesc{color:var(--mut);margin:0 0 12px;max-width:75ch}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,320px),1fr));gap:12px}
.card{border:1px solid var(--line);border-radius:10px;background:var(--card);padding:14px 16px}
.card h3{font-size:17px;margin:0 0 6px}.tag{display:inline-block;font:600 12px Inter,sans-serif;padding:2px 8px;border-radius:10px;margin-left:6px;vertical-align:2px;background:var(--bg);border:1px solid var(--line);color:var(--mut)}
.tag.w{border-color:var(--coral);color:var(--coral)}.status{font-size:13px;color:var(--coral);margin-bottom:4px}
.card ul{margin:8px 0 0;padding-left:18px}.needs{color:var(--mut);font-size:13px;margin-top:8px}
code{font:13px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;background:var(--bg);border:1px solid var(--line);border-radius:4px;padding:1px 5px;overflow-wrap:anywhere}
.guide{max-width:820px}.guide h2{font-size:24px;margin:30px 0 8px}.guide h3{font-size:18px;margin:22px 0 6px}
.guide table{border-collapse:collapse;width:100%;margin:10px 0}.guide th,.guide td{border-bottom:1px solid var(--line);padding:8px;text-align:left;vertical-align:top}
.guide th{font-weight:600}.guide blockquote{margin:10px 0;padding:8px 14px;border-left:3px solid var(--acc);color:var(--mut)}
.guide a,.sub a{color:var(--acc)}.scroll{overflow-x:auto}.none{color:var(--mut);display:none}
footer{color:var(--mut);font-size:13px;margin-top:40px}
@media(max-width:700px){.flow{grid-template-columns:minmax(0,1fr)}.arrow{max-width:none}.arrow i{transform:rotate(90deg)}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
"""

_JS = """
{
const views={catalog:document.getElementById('catalog'),guide:document.getElementById('guide')};
const links=[...document.querySelectorAll('nav a')];
function route(){const v=(location.hash||'#catalog').slice(1);const name=views[v]?v:'catalog';
 for(const k in views)views[k].hidden=k!==name;links.forEach(a=>a.setAttribute('aria-current',a.getAttribute('href')==='#'+name?'page':'false'));}
addEventListener('hashchange',()=>{route();scrollTo(0,0);});route();scrollTo(0,0);
const q=document.getElementById('q'),btns=[...document.querySelectorAll('[data-g]')];let g='';
function apply(){const t=q.value.trim().toLowerCase();let any=false;
 document.querySelectorAll('#catalog section').forEach(s=>{let n=0;
  s.querySelectorAll('.card').forEach(c=>{const ok=(!g||s.dataset.group===g)&&(!t||c.textContent.toLowerCase().includes(t));c.hidden=!ok;if(ok)n++;});
  s.hidden=n===0;if(n)any=true;});
 document.getElementById('none').style.display=any?'none':'block';}
btns.forEach(b=>b.addEventListener('click',()=>{g=b.dataset.g;btns.forEach(x=>x.setAttribute('aria-pressed',String(x===b)));apply();}));
q.addEventListener('input',apply);
}
"""


def render_html(cat: dict) -> str:
    e = html.escape
    count = {g: len(items(cat, g)) for g in GROUP_ORDER}
    parts = ['<!DOCTYPE html><html lang="vi"><head><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             "<title>Toolkit làm được gì</title>",
             '<meta name="claude:search" content="Trang hướng dẫn cho thành viên nhóm dùng bộ toolkit agent: danh mục việc '
             'tự làm trên máy mình, việc gửi yêu cầu cho host qua group chat, và hướng dẫn cài đặt. Có ô tìm kiếm và lọc '
             'theo nhóm. Giống trang tài liệu nội bộ hoặc sổ tay onboarding.">',
             '<link rel="preconnect" href="https://fonts.googleapis.com">',
             '<link href="https://fonts.googleapis.com/css2?family=Inter+Tight:wght@700&family=Inter:wght@400;600&display=swap" '
             'rel="stylesheet">',
             f"<style>{_CSS}</style></head><body>",
             '<header class="top"><div class="wrap"><h1>Toolkit làm được gì</h1>',
             "<p>Việc hằng ngày bạn tự làm bằng tài khoản Claude của mình. Việc cần quyền host thì nhắn vào group "
             "yêu cầu host, host làm giúp.</p>",
             '<div class="flow">',
             f'<div class="node"><b>{e(cat["groups"]["local"]["title"])}</b><span>tài khoản Claude + token của bạn</span>'
             f'<div class="n">{count["local"]}</div><span>việc</span></div>',
             '<div class="arrow"><i>→</i>không đủ quyền thì nhắn group</div>',
             f'<div class="node"><b>{e(cat["groups"]["host"]["title"])}</b><span>host chạy, việc ghi chờ chủ host duyệt</span>'
             f'<div class="n">{count["host"]}</div><span>lệnh</span></div>',
             "</div></div></header>",
             '<nav aria-label="Mục"><div class="wrap"><a href="#catalog">Danh mục</a><a href="#guide">Hướng dẫn cài và dùng</a>'
             "</div></nav><main><div class=\"wrap\">",
             '<div id="catalog"><div class="tools">',
             '<input id="q" type="search" placeholder="Tìm: review, deploy, task, môi trường…" aria-label="Tìm trong danh mục">',
             '<button type="button" data-g="" aria-pressed="true">Tất cả</button>']
    for g in GROUP_ORDER:
        parts.append(f'<button type="button" data-g="{g}" aria-pressed="false">{e(cat["groups"][g]["title"])}</button>')
    parts.append("</div>")
    for g in GROUP_ORDER:
        meta = cat["groups"][g]
        parts.append(f'<section data-group="{g}"><h2>{e(meta["title"])}</h2><p class="gdesc">{e(meta["desc"])}</p>'
                     '<div class="grid">')
        for it in items(cat, g):
            w = it["mode"] == "write"
            parts.append(f'<div class="card"><h3>{e(it["title"])}<span class="tag{" w" if w else ""}">'
                         f'{e(MODE_LABEL[it["mode"]])}</span></h3>')
            if it.get("status"):
                parts.append(f'<div class="status">{e(it["status"])}</div>')
            parts.append(f"<div>{e(it['what'])}</div>")
            if it.get("how"):
                parts.append("<ul>" + "".join(f"<li><code>{e(h)}</code></li>" for h in it["how"]) + "</ul>")
            if it.get("needs"):
                parts.append('<div class="needs">Cần khoá .env: ' + ", ".join(f"<code>{e(k)}</code>" for k in it["needs"])
                             + "</div>")
            parts.append("</div>")
        parts.append("</div></section>")
    parts.append('<p id="none" class="none">Không có mục nào khớp.</p></div>')
    parts.append(f'<div id="guide" class="guide" hidden>{_guide_html()}</div>')
    parts.append(f'<footer>Cập nhật {e(cat.get("updated", "?"))} · sinh từ docs/team/capabilities.json + TEAM-GUIDE.md '
                 "bằng <code>python agentkit.py capabilities render</code></footer>")
    parts.append(f"</div></main><script>{_JS}</script></body></html>")
    return "\n".join(parts) + "\n"


def render(cat: dict, out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    md, page = os.path.join(out_dir, "CAPABILITIES.md"), os.path.join(out_dir, "capabilities.html")
    for path, text in ((md, render_md(cat)), (page, render_html(cat))):
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    return {"written": [md, page]}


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
