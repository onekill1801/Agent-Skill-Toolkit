"""Which machine RUNS the toolkit right now (repo-steward §4.1, S4 — user decision 07/12):
working hours -> the Windows machine (the Ubuntu box lags when agents run there), evenings + weekends ->
ubuntu-c (the user is on Windows then). Manual switch any time. At a switch time, if the other machine does
not answer, the current one KEEPS running and the user is told — never a silent grab.

ONE cell decides: work/steward/runner.json on the HUB (ubuntu-c, always on; the only machine the other can
SSH into). The other machine keeps a mirror refreshed by its `runner tick` every minute; a mirror older than
MIRROR_TTL_S means "can not read the cell" => not the runner (fail-safe: no machine runs rather than two).

    cell = {"hub": "ubuntu-c", "runner": "ubuntu-c", "epoch": 3, "phase": "steady"|"draining",
            "machines": {"ubuntu-c": "m-…", "windows": "m-…"}, "since": ts,
            "handoff": {"id", "from", "to", "started"} | null, "want": {"machine", "until", "by"} | null,
            "schedule": {...}}

What runs only on the runner: every store task (Store runner hold, set by apply_hold), steward reconcile,
mr_watch enqueue. What stays on the hub whatever the runner: the light timers (prod snapshot / detect, digest,
metrics) — their ledger writes go through the outbox while the other machine holds the ledger.
The ledger's writer moves WITH the runner (handoff copies it; see dev-automation/tools/runner.py).
"""

import json
import os
import time

from agent_skill_toolkit.core import paths

from . import ledger as L

MIRROR_TTL_S = 180
DRAIN_MAX_S = 45 * 60
# allowed to finish while a machine drains: a started steward pipeline (fix -> verify -> deliver)
DRAIN_KINDS = ("steward_fix", "steward_deliver", "verify")
DEFAULT_SCHEDULE = {"work_days": [0, 1, 2, 3, 4], "from": "08:00", "to": "18:00",
                    "work_machine": "windows", "other_machine": "ubuntu-c"}


def cell_path() -> str:
    return os.path.join(paths.work_dir(), "steward", "runner.json")


def read_cell(path: str = "") -> dict:
    try:
        with open(path or cell_path(), encoding="utf-8") as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def write_cell(cell: dict, path: str = "") -> dict:
    p = path or cell_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cell = dict(cell, updated=time.time())
    tmp = f"{p}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cell, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return cell


def me(cell: dict) -> str:
    """This machine's alias in the cell ('' = not registered)."""
    mid = L.machine_id()
    return next((a for a, m in (cell.get("machines") or {}).items() if m == mid), "")


def is_hub(cell: dict) -> bool:
    return bool(cell) and me(cell) == cell.get("hub")


def _hm(s: str) -> int:
    h, m = str(s).split(":")
    return int(h) * 60 + int(m)


def scheduled(schedule: dict, now: float) -> str:
    s = {**DEFAULT_SCHEDULE, **(schedule or {})}
    t = time.localtime(now)
    mins = t.tm_hour * 60 + t.tm_min
    if t.tm_wday in s["work_days"] and _hm(s["from"]) <= mins < _hm(s["to"]):
        return s["work_machine"]
    return s["other_machine"]


def next_boundary(schedule: dict, now: float) -> float:
    """The next minute at which the schedule changes its answer (≤ 8 days ahead)."""
    cur = scheduled(schedule, now)
    t = int(now // 60 + 1) * 60
    for _ in range(8 * 24 * 60):
        if scheduled(schedule, t) != cur:
            return float(t)
        t += 60
    return now + 8 * 86400


def desired(cell: dict, now: float = None) -> dict:
    """{"machine", "why"}: a manual switch wins until the next schedule boundary after it was made."""
    now = time.time() if now is None else now
    w = cell.get("want") or {}
    if w.get("machine") and float(w.get("until") or 0) > now:
        return {"machine": w["machine"], "why": f"chuyển tay bởi {w.get('by') or '?'}"}
    return {"machine": scheduled(cell.get("schedule") or {}, now), "why": "lịch"}


def set_want(cell: dict, machine: str, by: str, now: float = None) -> dict:
    now = time.time() if now is None else now
    if machine not in (cell.get("machines") or {}):
        raise ValueError(f"máy '{machine}' chưa đăng ký trong ô runner ({', '.join(cell.get('machines') or {})})")
    return dict(cell, want={"machine": machine, "by": by, "at": now,
                            "until": next_boundary(cell.get("schedule") or {}, now)})


def local_state(cell: dict = None, now: float = None) -> dict:
    """{"runner": bool, "draining": bool, "why"} for THIS machine. No cell = single-machine setup = runner."""
    now = time.time() if now is None else now
    cell = read_cell() if cell is None else cell
    if not cell:
        return {"runner": True, "draining": False, "why": "chưa có ô runner (một máy)"}
    alias = me(cell)
    if not alias:
        return {"runner": False, "draining": False, "why": "máy này chưa đăng ký trong ô runner"}
    if not is_hub(cell) and now - float(cell.get("mirrored") or 0) > MIRROR_TTL_S:
        return {"runner": False, "draining": False, "alias": alias,
                "why": f"bản sao ô runner cũ hơn {MIRROR_TTL_S}s (không đọc được máy {cell.get('hub')})"}
    mine = cell.get("runner") == alias
    drain = mine and cell.get("phase") == "draining"
    return {"runner": mine and not drain, "draining": drain, "alias": alias,
            "why": ("đang chạy" if mine and not drain else "đang giao việc" if drain else
                    f"máy chạy là {cell.get('runner')}")}


def is_runner() -> bool:
    try:
        return local_state()["runner"]
    except Exception:  # noqa: BLE001 — a broken cell: refuse (fail-safe)
        return False


def my_alias() -> str:
    """This machine's alias in the runner cell ('' = no cell / not registered / unreadable)."""
    try:
        return me(read_cell())
    except Exception:  # noqa: BLE001
        return ""


def apply_hold(st, state: dict, extra_kinds=()) -> dict:
    """Store claim gate for this machine: runner = no hold; draining = only a started steward pipeline;
    otherwise nothing new is claimed (a task already running is never stopped). `extra_kinds` = kinds this
    machine keeps claiming even when it is not the runner (MR autofix pinned to one machine)."""
    if state["runner"]:
        st.clear_runner_hold()
        return {"hold": None}
    kinds = list(DRAIN_KINDS) if state["draining"] else []
    kinds += [k for k in extra_kinds if k not in kinds]
    st.set_runner_hold(kinds, state["why"])
    return {"hold": kinds}


def drain_status(st, started: float, now: float = None) -> dict:
    """Ready to hand off when nothing runs and no steward pipeline is open; past DRAIN_MAX_S we go anyway
    (what is left is cancelled by the caller and its items go to needs_human)."""
    now = time.time() if now is None else now
    running = [dict(r) for r in st.db.execute(
        "select id, kind from tasks where status='running' and coalesce(lease_until,0)>=?", (now,))]
    q = ",".join("?" * len(DRAIN_KINDS))
    open_ = [dict(r) for r in st.db.execute(
        f"select id, kind, status from tasks where kind in ({q}) and status in ('queued','running','paused_quota')",
        DRAIN_KINDS)]
    late = now - started > DRAIN_MAX_S
    return {"ready": (not running and not open_) or (late and not running), "late": late,
            "running": running, "open": open_}
