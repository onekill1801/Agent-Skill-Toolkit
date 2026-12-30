#!/usr/bin/env python3
"""MÁY CHẠY toolkit theo lịch (repo-steward §4.1 / S4, người dùng chốt 07/12): giờ làm việc (T2–T6 08:00–18:00)
chạy trên Windows, ngoài giờ + cuối tuần chạy trên ubuntu-c; chuyển tay bất kỳ lúc nào (tới mốc lịch kế tiếp).
Tới giờ mà máy kia không trả lời ⇒ máy đang chạy GIỮ NGUYÊN + báo Telegram, không tự giành quyền.

Ô quyết định ở máy HUB (ubuntu-c — luôn bật, là máy duy nhất SSH vào được): work/steward/runner.json. Máy kia
(Windows) chạy `tick` mỗi phút: đọc ô qua SSH, giữ bản sao, và CHÍNH NÓ thực hiện mọi lần chuyển (hub không SSH
được sang Windows). Chuyển = máy cũ ngừng nhận việc mới, chờ pipeline steward đang dở xong (tối đa 45') → chép
sổ (backup API + sha256) + outbox → máy mới thành người ghi sổ (epoch+1) → ô đổi máy chạy.

    python runner.py init --hub ubuntu-c [--other windows]        # [WRITE] trên hub: tạo ô (máy chạy = hub)
    python runner.py join --hub ubuntu-c --as windows             # [WRITE] trên máy kia: đăng ký qua SSH
    python runner.py status [--json]
    python runner.py switch <máy>                                 # chuyển tay (tới mốc lịch kế tiếp)
    python runner.py schedule [--from 08:00 --to 18:00 --days 0,1,2,3,4 --work windows --other ubuntu-c]
    python runner.py tick                                         # mỗi phút trên MỌI máy (timer)
    python runner.py takeover                                     # NGƯỜI, trên hub, khi máy kia đã TẮT HẲN
    python runner.py install-timer [--dry-run] | uninstall-timer  # Linux: systemd · Windows: Task Scheduler
    python runner.py peer <op>                                    # (nội bộ, qua SSH) JSON stdin -> JSON stdout
"""

import argparse
import base64
import json
import os
import platform
import runpy
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[2] / "_runtime" / "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import human, paths  # noqa: E402
from agent_skill_toolkit.core import store as store_mod  # noqa: E402
from agent_skill_toolkit.workflows.steward import ledger as L  # noqa: E402
from agent_skill_toolkit.workflows.steward import runner as R  # noqa: E402
import probe_common as pc  # noqa: E402,F401  (UTF-8 stdout on Windows)

UNIT = "agentkit-runner"
SYNC_EVERY_S = 300
ALERT_AFTER_S = 15 * 60
ABORT_DRAIN_S = R.DRAIN_MAX_S + 15 * 60


def _notify(text: str, key: str):
    try:
        import steward_notify as N
        return N.send(text, key=key)
    except Exception as e:  # noqa: BLE001 — never breaks the switch
        return {"sent": False, "why": str(e)}


def _local_path(name: str) -> str:
    return os.path.join(paths.work_dir(), "steward", name)


def _load(name: str) -> dict:
    try:
        with open(_local_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(name: str, d: dict):
    p = _local_path(name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)


def _ledger_epoch() -> int:
    try:
        with L.Ledger(read_only=True) as lg:
            return lg.writer()["epoch"]
    except FileNotFoundError:
        return 0


def _snap() -> dict:
    data, sha = L.snapshot()
    return {"ledger": base64.b64encode(data).decode(), "sha": sha}


def _install(payload: dict, writer: str = "", epoch: int = None) -> dict:
    return L.install(base64.b64decode(payload["ledger"]), payload["sha"], writer=writer, epoch=epoch)


def _autofix_kinds() -> tuple:
    """Kinds the MR autofix loop needs on THIS machine even when another machine is the runner: autofix is
    pinned by MR_AUTOFIX_MACHINE (mr-review/tools/autofix.py), not by the runner schedule."""
    try:
        d = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "mr-review", "tools"))
        if d not in sys.path:
            sys.path.append(d)                 # append: never shadow this tool's own modules
        import autofix
        return autofix.pinned_kinds()
    except Exception:  # noqa: BLE001 — autofix unavailable: no extra kinds
        return ()


def _hold() -> dict:
    with store_mod.Store() as st:
        return R.apply_hold(st, R.local_state(), extra_kinds=_autofix_kinds())


def _cancel_leftovers(st, why: str) -> list:
    """Past DRAIN_MAX_S: open steward pipeline tasks are cancelled; their items -> needs_human (not lost)."""
    out = []
    q = ",".join("?" * len(R.DRAIN_KINDS))
    for t in st.db.execute(f"select id, data from tasks where kind in ({q}) and status in ('queued','paused_quota')",
                           R.DRAIN_KINDS).fetchall():
        st.cancel(t["id"], by="runner", note=why)
        iid = (json.loads(t["data"] or "{}")).get("item_id")
        if iid:
            try:
                L.submit(L.new_op("status", "agent:runner", item_id=iid, to="needs_human", reason=why))
            except Exception:  # noqa: BLE001 — wrong state already: the note on the task is enough
                pass
        out.append({"task": t["id"], "item": iid})
    return out


# ------------------------------------------------------------------ hub side (local, or via SSH `peer`)
def peer_op(op: str, a: dict) -> dict:
    cell = R.read_cell()
    if op == "state":
        return {"cell": cell, "epoch": _ledger_epoch()}
    if not cell:
        return {"error": True, "message": "chưa có ô runner trên hub — chạy `runner.py init` ở hub"}
    if op == "register":
        cell = R.write_cell(dict(cell, machines={**cell.get("machines", {}), a["alias"]: a["machine_id"]}))
        return {"cell": cell}
    if op == "switch":
        return {"cell": R.write_cell(R.set_want(cell, a["machine"], a.get("by") or "?"))}
    if op == "schedule":
        return {"cell": R.write_cell(dict(cell, schedule={**R.DEFAULT_SCHEDULE, **(cell.get("schedule") or {}),
                                                          **a["schedule"]}))}
    if op == "begin":                          # start handing the run over to a["to"]
        if cell.get("phase") == "draining":
            return {"cell": cell}
        if a["to"] == cell.get("runner") or a["to"] not in cell.get("machines", {}):
            return {"error": True, "message": f"không chuyển được sang {a['to']}"}
        h = {"id": a.get("id") or uuid.uuid4().hex[:10], "from": cell["runner"], "to": a["to"], "started": time.time()}
        cell = R.write_cell(dict(cell, phase="draining", handoff=h))
        if cell["runner"] == R.me(cell):
            _hold()
        return {"cell": cell}
    if op == "drain":                          # the hub is the old runner: is its store quiet?
        h = cell.get("handoff") or {}
        with store_mod.Store() as st:
            ds = R.drain_status(st, float(h.get("started") or time.time()))
            if ds["ready"] and ds["late"]:
                ds["cancelled"] = _cancel_leftovers(st, f"chuyển máy sang {h.get('to')} (quá {R.DRAIN_MAX_S // 60}')")
        return ds
    if op == "export":                         # the hub hands its ledger + outbox to the new runner
        return {**_snap(), "outbox": L.outbox_files(), "epoch": _ledger_epoch()}
    if op == "finish":                         # the new runner installed it: the cell moves
        h = cell.get("handoff") or {}
        if h.get("id") != a["id"]:
            return {"error": True, "message": "handoff khác — bỏ"}
        data, sha = L.snapshot()
        L.install(data, sha, writer=cell["machines"][h["to"]], epoch=int(a["epoch"]))   # hub = read-only copy now
        cell = R.write_cell(dict(cell, runner=h["to"], epoch=int(a["epoch"]), phase="steady", handoff=None,
                                 since=time.time()))
        _hold()
        return {"cell": cell}
    if op == "accept":                         # the other machine hands the run back to the hub
        h = cell.get("handoff") or {}
        if h.get("id") != a["id"] or h.get("to") != R.me(cell):
            return {"error": True, "message": "handoff khác — bỏ"}
        epoch = max(int(a["epoch"]), int(cell.get("epoch") or 0)) + 1
        res = _install(a, writer=L.machine_id(), epoch=epoch)
        L.outbox_receive(a.get("outbox") or [])
        with L.Ledger() as lg:
            imp = L.import_outbox(lg)
        cell = R.write_cell(dict(cell, runner=R.me(cell), epoch=epoch, phase="steady", handoff=None, since=time.time()))
        _hold()
        return {"cell": cell, "installed": res, "imported": imp}
    if op == "abort":
        if cell.get("phase") == "draining" and (cell.get("handoff") or {}).get("id") == a.get("id"):
            cell = R.write_cell(dict(cell, phase="steady", handoff=None))
            _hold()
        return {"cell": cell}
    if op == "sync":                           # periodic: carry outboxes both ways + a fresh read copy
        n = L.outbox_receive(a.get("outbox") or [])
        out = {"received": n, "outbox": L.outbox_files(a.get("since") or "")}
        if cell.get("runner") == R.me(cell):   # hub writes the ledger: apply what came, send a copy back
            with L.Ledger() as lg:
                out["imported"] = L.import_outbox(lg)
            out.update(_snap())
        elif a.get("ledger"):                  # the other machine writes: keep our read copy fresh
            out["installed"] = _install(a)
        return out
    return {"error": True, "message": f"op lạ {op!r}"}


# ------------------------------------------------------------------ transport to the hub
def call_hub(hub: str, op: str, a: dict) -> dict:
    """Windows -> hub over SSH (hosts.json entry; key auth, BatchMode). Tests replace this seam."""
    from agent_skill_toolkit.integrations import secret_sync as SS
    spec = SS.peer(hub)
    py = spec.get("python", "python3")
    cmd = f"cd {shlex.quote(spec['toolkit_dir'])} && {shlex.quote(py)} agentkit.py runner peer {shlex.quote(op)}"
    try:
        cp = subprocess.run(SS._ssh_argv(spec, cmd), input=json.dumps(a), capture_output=True, text=True,
                            encoding="utf-8", timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": True, "unreachable": True, "message": f"{type(e).__name__}: {e}"}
    try:
        return json.loads(cp.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": True, "unreachable": cp.returncode == 255,
                "message": (cp.stderr or cp.stdout).strip()[-400:] or f"ssh exit {cp.returncode}"}


def _mirror(cell: dict) -> dict:
    R.write_cell(dict(cell, mirrored=time.time()))
    return R.read_cell()


# ------------------------------------------------------------------ tick
def tick_hub(now: float = None) -> dict:
    now = time.time() if now is None else now
    cell = R.read_cell()
    out = {"role": "hub", "hold": _hold()}
    if not cell:
        return out
    want = R.desired(cell, now)
    out["want"] = want
    h = cell.get("handoff") or {}
    if cell.get("phase") == "draining" and now - float(h.get("started") or now) > ABORT_DRAIN_S:
        peer_op("abort", {"id": h.get("id")})                       # the other machine vanished mid-switch
        out["aborted"] = h
        _notify(f"⚠️ Chuyển máy {h.get('from')} → {h.get('to')} bỏ dở quá {ABORT_DRAIN_S // 60}' — "
                f"{h.get('from')} chạy tiếp.", key=f"runner:abort:{h.get('id')}")
    elif want["machine"] != cell.get("runner"):
        since = max(float((cell.get("want") or {}).get("at") or 0),
                    _boundary_before(cell.get("schedule") or {}, now))
        if now - since > ALERT_AFTER_S:
            key = f"runner:stuck:{want['machine']}:{int(since)}"
            hint = (f"Nếu {cell.get('runner')} đã TẮT HẲN: chạy `agentkit.py runner takeover` trên {cell.get('hub')}."
                    if cell.get("runner") != cell.get("hub") else
                    f"{want['machine']} chưa đăng ký: trên {want['machine']} chạy `agentkit.py runner join --hub "
                    f"{cell.get('hub')} --as {want['machine']}` rồi `runner install-timer`."
                    if want["machine"] not in (cell.get("machines") or {}) else
                    f"{want['machine']} chưa bật hoặc chưa SSH được vào {cell.get('hub')}.")
            out["alert"] = _notify(f"⚠️ Theo {want['why']} máy chạy là <b>{want['machine']}</b> nhưng vẫn là "
                                   f"<b>{cell.get('runner')}</b> (giữ nguyên, không tự giành). {hint}", key=key)
    return out


def _boundary_before(schedule: dict, now: float) -> float:
    cur = R.scheduled(schedule, now)
    t = int(now // 60) * 60
    for _ in range(8 * 24 * 60):
        if R.scheduled(schedule, t - 60) != cur:
            return float(t)
        t -= 60
    return now - 8 * 86400


def tick_other(hub: str, now: float = None) -> dict:
    """The non-hub machine: refresh the mirror, then drive the switch both ways."""
    now = time.time() if now is None else now
    st_ = call_hub(hub, "state", {})
    out = {"role": "other"}
    if st_.get("error"):
        out["hub_error"] = st_.get("message")
        out["hold"] = _hold()                                        # stale mirror -> not runner after TTL
        cell = R.read_cell()
        if cell.get("runner") == R.me(cell) and now - float(cell.get("mirrored") or 0) > R.MIRROR_TTL_S:
            _notify(f"⚠️ Không đọc được ô runner trên {hub} — máy này ngừng nhận việc tới khi nối lại.",
                    key=f"runner:hub-down:{int(now // 3600)}")
        return out
    cell = _mirror(st_["cell"])
    alias = R.me(cell)
    if not alias:
        out["error"] = "máy này chưa đăng ký — chạy `runner.py join`"
        return out
    want = R.desired(cell, now)["machine"]
    out["want"] = want
    h = cell.get("handoff") or {}
    sync = _load("runner.sync.json")
    if cell.get("phase") == "steady" and want != cell.get("runner"):
        r = call_hub(hub, "begin", {"to": want})
        if r.get("error"):
            out["begin_error"] = r.get("message")
        else:
            cell = _mirror(r["cell"])
            h = cell.get("handoff") or {}
            out["begin"] = h
    out["hold"] = _hold()
    if cell.get("phase") == "draining" and h.get("to") == alias:          # hub -> me
        ds = call_hub(hub, "drain", {})
        out["drain"] = {k: ds.get(k) for k in ("ready", "late", "running", "open")}
        if ds.get("ready"):
            ex = call_hub(hub, "export", {})
            if ex.get("error"):
                out["export_error"] = ex.get("message")
                return out
            epoch = max(int(ex.get("epoch") or 0), int(cell.get("epoch") or 0)) + 1
            out["installed"] = _install(ex, writer=L.machine_id(), epoch=epoch)
            L.outbox_receive(ex.get("outbox") or [])
            with L.Ledger() as lg:
                out["imported"] = L.import_outbox(lg)
            fin = call_hub(hub, "finish", {"id": h["id"], "epoch": epoch})
            if fin.get("error"):
                out["finish_error"] = fin.get("message")
                return out
            _mirror(fin["cell"])
            out["hold"] = _hold()
            _save("runner.sync.json", {"since": "", "at": now})
            _notify(f"🔁 Máy chạy toolkit: <b>{alias}</b> (từ {h['from']}, epoch {epoch}).", key=f"runner:done:{h['id']}")
        return out
    if cell.get("phase") == "draining" and h.get("from") == alias:        # me -> hub
        with store_mod.Store() as st:
            ds = R.drain_status(st, float(h.get("started") or now))
            out["drain"] = {k: ds.get(k) for k in ("ready", "late", "running", "open")}
            if ds["ready"] and ds["late"]:
                out["cancelled"] = _cancel_leftovers(st, f"chuyển máy sang {h['to']} (quá {R.DRAIN_MAX_S // 60}')")
        if ds["ready"]:
            acc = call_hub(hub, "accept", {**_snap(), "outbox": L.outbox_files(), "epoch": _ledger_epoch(),
                                           "id": h["id"]})
            if acc.get("error"):
                out["accept_error"] = acc.get("message")
                return out
            cell = _mirror(acc["cell"])
            data, sha = L.snapshot()                                   # my copy: read-only from now on
            L.install(data, sha, writer=cell["machines"][cell["runner"]], epoch=int(cell["epoch"]))
            out["hold"] = _hold()
            _save("runner.sync.json", {"since": "", "at": now})
            _notify(f"🔁 Máy chạy toolkit: <b>{cell['runner']}</b> (từ {alias}, epoch {cell['epoch']}).",
                    key=f"runner:done:{h['id']}")
        return out
    if now - float(sync.get("at") or 0) >= SYNC_EVERY_S:                    # steady: carry outboxes + copy
        mine = cell.get("runner") == alias
        a = {"outbox": [] if mine else L.outbox_files(), "since": sync.get("since") or ""}
        if mine:
            a.update(_snap())
        r = call_hub(hub, "sync", a)
        if r.get("error"):
            out["sync_error"] = r.get("message")
            return out
        files = r.get("outbox") or []
        if mine:
            L.outbox_receive(files)
            with L.Ledger() as lg:
                out["imported"] = L.import_outbox(lg)
            if out["imported"].get("applied"):                     # hub's read copy: include what just came
                call_hub(hub, "sync", {"outbox": [], "since": "~", **_snap()})
        elif r.get("ledger"):
            out["copy"] = _install(r)
        _save("runner.sync.json", {"since": max([f[0] for f in files] + [sync.get("since") or ""]), "at": now})
        out["synced"] = {"sent": len(a["outbox"]), "got": len(files)}
    return out


def tick() -> dict:
    cell = R.read_cell()
    if not cell:
        return {"skipped": "chưa có ô runner (một máy)"}
    res = tick_hub() if R.is_hub(cell) else tick_other(cell.get("hub"))
    if platform.system() != "Linux" and R.local_state()["runner"]:
        res["steward"] = _spawn_steward()
    return res


def _spawn_steward() -> str:
    """Windows has no agentkit-steward systemd timer: the minute tick starts `steward work --once` every
    5 minutes (one at a time; a lock file holds the pid)."""
    lock = _local_path("steward-work.pid")
    st = _load("runner.steward.json")
    if time.time() - float(st.get("at") or 0) < 300:
        return "chưa tới lượt"
    try:
        with open(lock) as f:
            pid = int(f.read().strip() or 0)
        from agent_skill_toolkit.core import proc
        if pid and proc.pid_alive(pid):
            return f"đang chạy pid {pid}"
    except (OSError, ValueError):
        pass
    root = paths.toolkit_root()
    os.makedirs(paths.state_path("logs"), exist_ok=True)
    log = open(os.path.join(paths.state_path("logs"), "steward.log"), "a", encoding="utf-8")
    kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    p = subprocess.Popen([sys.executable, os.path.join(root, "agentkit.py"), "steward", "work", "--once"],
                         cwd=root, stdout=log, stderr=log, stdin=subprocess.DEVNULL, **kw)
    with open(lock, "w") as f:
        f.write(str(p.pid))
    _save("runner.steward.json", {"at": time.time(), "pid": p.pid})
    return f"chạy pid {p.pid}"


# ------------------------------------------------------------------ commands
def cmd_init(a):
    if R.read_cell():
        raise SystemExit("đã có ô runner — xem `runner.py status`")
    mid = L.machine_id()
    cell = R.write_cell({"hub": a.hub, "runner": a.hub, "epoch": _ledger_epoch() or 1, "phase": "steady",
                         "machines": {a.hub: mid}, "since": time.time(), "handoff": None, "want": None,
                         "schedule": dict(R.DEFAULT_SCHEDULE, work_machine=a.other, other_machine=a.hub)})
    return {"cell": cell, "hold": _hold()}


def cmd_join(a):
    r = call_hub(a.hub, "register", {"alias": getattr(a, "as"), "machine_id": L.machine_id()})
    if r.get("error"):
        return r
    cell = _mirror(r["cell"])
    return {"cell": cell, "hold": _hold()}


def cmd_switch(a):
    cell = R.read_cell()
    if not cell:
        raise SystemExit("chưa có ô runner")
    by = human.web_by() or f"cli@{R.me(cell) or '?'}"
    if R.is_hub(cell):
        res = peer_op("switch", {"machine": a.machine, "by": by})
    else:
        res = call_hub(cell["hub"], "switch", {"machine": a.machine, "by": by})
        if not res.get("error"):
            _mirror(res["cell"])
            res["tick"] = tick_other(cell["hub"])
    return res


def cmd_schedule(a):
    cell = R.read_cell()
    s = {k: v for k, v in {"from": a.from_, "to": a.to, "work_machine": a.work, "other_machine": a.other,
                           "work_days": [int(x) for x in a.days.split(",")] if a.days else None}.items() if v}
    if not s:
        return {"schedule": {**R.DEFAULT_SCHEDULE, **(cell.get("schedule") or {})}}
    if R.is_hub(cell):
        return peer_op("schedule", {"schedule": s})
    return call_hub(cell["hub"], "schedule", {"schedule": s})


def cmd_takeover(_a):
    human.require("runner takeover (máy kia đã tắt hẳn)")
    cell = R.read_cell()
    if not R.is_hub(cell):
        raise SystemExit("takeover chỉ chạy trên hub")
    if cell.get("runner") == R.me(cell) and cell.get("phase") == "steady":
        return {"skipped": "hub đang là máy chạy"}
    print(f"Máy chạy hiện là {cell.get('runner')}. Sổ ở hub là bản sao ≤ {SYNC_EVERY_S // 60}' — phần ghi sau đó "
          f"trên {cell.get('runner')} sẽ MẤT. Gõ 'đã tắt' nếu {cell.get('runner')} đã tắt/ngắt mạng:", flush=True)
    if input().strip().lower() != "đã tắt":
        raise SystemExit("huỷ")
    epoch = max(_ledger_epoch(), int(cell.get("epoch") or 0)) + 1
    data, sha = L.snapshot()
    L.install(data, sha, writer=L.machine_id(), epoch=epoch)
    cell = R.write_cell(dict(cell, runner=R.me(cell), epoch=epoch, phase="steady", handoff=None, since=time.time(),
                             want={"machine": R.me(cell), "by": "takeover", "at": time.time(),
                                   "until": R.next_boundary(cell.get("schedule") or {}, time.time())}))
    return {"cell": cell, "hold": _hold()}


def cmd_status(a):
    cell = R.read_cell()
    st = R.local_state(cell)
    with store_mod.Store() as s:
        hold = s.runner_hold()
    out = {"this": st, "store_hold": hold, "cell": cell, "desired": R.desired(cell) if cell else None,
           "ledger_epoch": _ledger_epoch()}
    if a.json:
        return out
    if not cell:
        print("Chưa có ô runner — toolkit chạy một máy (mọi việc chạy ở đây).")
        return None
    d = out["desired"]
    print(f"Máy chạy: {cell.get('runner')} (epoch {cell.get('epoch')}, {cell.get('phase')}) · theo {d['why']} "
          f"nên là: {d['machine']}")
    print(f"Máy này: {st.get('alias') or '?'} — {st['why']} · store hold: {hold}")
    s = {**R.DEFAULT_SCHEDULE, **(cell.get("schedule") or {})}
    print(f"Lịch: thứ {','.join(str(x + 2) for x in s['work_days'])} {s['from']}–{s['to']} → {s['work_machine']}, "
          f"còn lại → {s['other_machine']}")
    if cell.get("handoff"):
        print(f"Đang chuyển: {cell['handoff']}")
    return None


def cmd_peer(a):
    payload = json.loads(sys.stdin.read() or "{}")
    try:
        return peer_op(a.op, payload)
    except Exception as e:  # noqa: BLE001
        return {"error": True, "message": f"{type(e).__name__}: {e}"[:500]}


def cmd_install_timer(a):
    root = paths.toolkit_root()
    py = sys.executable or "python3"
    if platform.system() == "Windows":
        argv = ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", "1", "/TN", UNIT,
                "/TR", f'"{py}" "{os.path.join(root, "agentkit.py")}" runner tick']
        if a.dry_run:
            return {"would_run": argv}
        cp = subprocess.run(argv, capture_output=True, text=True)
        return {"installed": UNIT, "rc": cp.returncode, "out": (cp.stdout or cp.stderr).strip()[-300:]}
    if platform.system() != "Linux":
        return {"error": True, "message": "chưa hỗ trợ cài tự động trên OS này — chạy `runner.py tick` mỗi phút"}
    log = os.path.join(paths.state_path("logs"), "runner.log")
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    files = {
        os.path.join(unit_dir, f"{UNIT}.service"): f"""[Unit]
Description=Agent-Skill-Toolkit: máy chạy theo lịch (tick mỗi phút)

[Service]
Type=oneshot
WorkingDirectory={root}
Environment=PYTHONUTF8=1
ExecStart={py} agentkit.py runner tick
StandardOutput=append:{log}
StandardError=append:{log}
TimeoutStartSec=900
""",
        os.path.join(unit_dir, f"{UNIT}.timer"): """[Unit]
Description=Mỗi phút: máy chạy toolkit theo lịch

[Timer]
OnCalendar=*-*-* *:*:30
Persistent=false

[Install]
WantedBy=timers.target
"""}
    if a.dry_run:
        return {"would_write": files}
    os.makedirs(unit_dir, exist_ok=True)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    for p, text in files.items():
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"], check=True)
    return {"installed": list(files), "log": log}


def cmd_uninstall_timer(_a):
    if platform.system() == "Windows":
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", UNIT], check=False)
    elif platform.system() == "Linux":
        subprocess.run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"], check=False)
        for ext in ("timer", "service"):
            p = os.path.expanduser(f"~/.config/systemd/user/{UNIT}.{ext}")
            if os.path.isfile(p):
                os.remove(p)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return {"uninstalled": UNIT}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--hub", default="ubuntu-c")
    i.add_argument("--other", default="windows")
    j = sub.add_parser("join")
    j.add_argument("--hub", default="ubuntu-c")
    j.add_argument("--as", default="windows")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    w = sub.add_parser("switch")
    w.add_argument("machine")
    sc = sub.add_parser("schedule")
    sc.add_argument("--from", dest="from_")
    sc.add_argument("--to")
    sc.add_argument("--days")
    sc.add_argument("--work")
    sc.add_argument("--other")
    sub.add_parser("tick")
    sub.add_parser("takeover")
    pe = sub.add_parser("peer")
    pe.add_argument("op")
    t = sub.add_parser("install-timer")
    t.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall-timer")
    a = p.parse_args(argv)
    fn = {"init": cmd_init, "join": cmd_join, "status": cmd_status, "switch": cmd_switch, "schedule": cmd_schedule,
          "tick": lambda _a: tick(), "takeover": cmd_takeover, "peer": cmd_peer,
          "install-timer": cmd_install_timer, "uninstall-timer": cmd_uninstall_timer}[a.cmd]
    out = fn(a)
    if out is not None:
        print(json.dumps(out, ensure_ascii=False, indent=None if a.cmd in ("peer", "tick") else 2, default=str))
    return 1 if isinstance(out, dict) and out.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
