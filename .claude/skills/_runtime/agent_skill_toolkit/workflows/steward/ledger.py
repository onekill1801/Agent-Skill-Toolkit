"""Steward ledger ⓪ — issues + features of every project, in ONE small SQLite file (docs/design/repo-steward.md §4.0).

    work/steward/ledger.db      ($STEWARD_LEDGER overrides) — no machine paths inside: it travels between machines
    work/steward/outbox/*.jsonl what a NON-writer machine recorded; the writer imports it (idempotent by event uuid)

Every change is an *op* `{uuid, op, by, at, ...}` applied by `apply()` — directly on the writer machine,
appended to the outbox elsewhere. One writer at a time: `meta.writer_machine_id` (set by the first machine
that writes; handoff between machines is a later step, §4.1). The machine id lives OUTSIDE every synced
folder (`~/.config/agent-skill-toolkit/machine_id`, $STEWARD_MACHINE_ID_FILE overrides) — never the hostname.

Status machine: agents/tools may only move along TRANSITIONS; a human may force any move with a reason.
Budgets per root are counted BEFORE work starts (`consume`) and only a human grants more (§4.0). Decisions =
the "needs you" inbox: an answer must name the decision's current revision, so a stale page can not answer twice.

Who is a human is NOT taken from the op's `by` (caller data): human-only steps (answer, grant, forced move,
confirmed link) call core.human.require() in THIS process — a TTY, or the dashboard's web_decision; refused
under an agent (TOOLKIT_HEADLESS). Ops imported from an outbox never carry human power.
KNOWN LIMIT (accepted 05/12, design §2 / §8 Q5 "workers run with full permissions for now"): any process of the
user's OS account — e.g. a Claude session not started by the toolkit — can enter human.web_decision(), fake a TTY,
or simply write ledger.db with sqlite3. These checks stop the toolkit's own agents and honest mistakes; they are
not a security boundary. The boundary is a separate OS account for workers (S1.5).
"""

import contextlib
import json
import os
import secrets
import sqlite3
import sys
import time
import uuid as uuid_mod

from agent_skill_toolkit.core import human, paths

KINDS = ("issue", "feature")
SEVERITIES = ("S1", "S2", "S3", "S4")
ENVS = ("", "dev", "sandbox", "prod")
OPEN = ("new", "triaged", "planned", "coding", "in_review", "merged", "deployed", "verified", "reopened",
        "blocked", "needs_human")
TERMINAL = ("closed", "wontfix")
# WHY an item ended — the toolkit's own metrics (§14) count false alarms (not_a_bug / duplicate) by it
CLOSE_CODES = ("fixed", "not_a_bug", "duplicate", "obsolete", "handed_off", "wontfix")
STATUSES = OPEN + TERMINAL
_WORK = ("new", "triaged", "planned", "reopened")
TRANSITIONS = {
    "new": ("triaged", "planned", "blocked", "needs_human", "wontfix", "closed"),
    "triaged": ("planned", "blocked", "needs_human", "wontfix", "closed"),
    "reopened": ("triaged", "planned", "blocked", "needs_human", "wontfix", "closed"),
    "planned": ("coding", "blocked", "needs_human", "wontfix", "closed"),
    "coding": ("in_review", "blocked", "needs_human"),
    "in_review": ("coding", "merged", "blocked", "needs_human"),
    "merged": ("deployed", "verified", "reopened", "closed"),
    "deployed": ("verified", "reopened", "needs_human"),
    "verified": ("closed", "reopened", "deployed"),
    "blocked": _WORK + ("coding", "in_review", "needs_human", "wontfix", "closed"),
    "needs_human": _WORK + ("coding", "in_review", "blocked", "wontfix", "closed"),
    "closed": ("reopened",),
    "wontfix": ("reopened",),
}
BUDGET_LIMITS = {"fix_attempts": 3, "mrs_opened": 2, "deploys": 2, "auto_reopens": 2, "integration_runs": 3}
LINK_RELS = ("same_root", "blocks", "related", "duplicate")
OPS = ("add", "note", "evidence", "status", "severity", "set", "link", "ask", "answer")
SETTABLE = ("title", "owner", "env", "policy", "branch", "components", "mrs", "envs", "pre_deploy", "refs")

SCHEMA = """
create table if not exists items (
  id text primary key, project text not null, kind text not null, title text not null,
  fingerprint text not null default '', source text not null default '', severity text not null default 'S3',
  env text not null default '', status text not null default 'new', root_id text not null,
  owner text not null default '', data text not null default '{}', seen_count integer not null default 1,
  created real not null, updated real not null, last_seen real not null, closed real,
  close_code text not null default '');
create index if not exists items_project on items(project, status);
create index if not exists items_fp on items(project, fingerprint);
create table if not exists events (
  seq integer primary key autoincrement, uuid text not null unique, item_id text, at real not null,
  by text not null, op text not null, data text not null default '{}');
create index if not exists events_item on events(item_id, seq);
create table if not exists links (
  a text not null, b text not null, rel text not null, by text not null, confirmed integer not null default 0,
  at real not null, primary key (a, b, rel));
create table if not exists decisions (
  id text primary key, item_id text, question text not null, proposal text not null default '',
  options text not null default '[]', status text not null default 'open', answer text, reason text,
  by text, rev integer not null default 1, created real not null, answered real);
create index if not exists decisions_open on decisions(status, created);
create table if not exists budgets (
  root_id text primary key, data text not null default '{}', updated real not null);
create table if not exists meta (key text primary key, value text not null)
"""


class LedgerError(ValueError):
    """A refused change (bad input, illegal transition, stale decision) — a message for the caller."""


class NotWriter(RuntimeError):
    """This machine is not the ledger's writer: the op belongs in the outbox."""


class BudgetExhausted(RuntimeError):
    """The root has used its budget for this counter: needs_human, only a human grants more."""


def ledger_path() -> str:
    return os.environ.get("STEWARD_LEDGER") or os.path.join(paths.work_dir(), "steward", "ledger.db")


def outbox_dir() -> str:
    return os.path.join(os.path.dirname(ledger_path()), "outbox")


def machine_id_file() -> str:
    return os.environ.get("STEWARD_MACHINE_ID_FILE") or os.path.join(
        os.path.expanduser("~"), ".config", "agent-skill-toolkit", "machine_id")


def machine_id() -> str:
    """Created once per machine, outside every folder that is copied between machines."""
    p = machine_id_file()
    try:
        with open(p, encoding="utf-8") as f:
            mid = f.read().strip()
        if mid:
            return mid
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(p), exist_ok=True)
    mid = "m-" + secrets.token_hex(6)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(mid + "\n")
    try:
        os.link(tmp, p)                       # first one wins: two processes never get two ids
    except FileExistsError:
        pass
    except OSError:
        if not os.path.exists(p):
            os.replace(tmp, p)
    with contextlib.suppress(FileNotFoundError):
        os.remove(tmp)
    with open(p, encoding="utf-8") as f:
        return f.read().strip()


def new_op(op: str, by: str, **fields) -> dict:
    if op not in OPS:
        raise LedgerError(f"unknown op {op!r}")
    return {"uuid": uuid_mod.uuid4().hex, "op": op, "by": str(by or "unknown"), "at": time.time(), **fields}


def human_label() -> str:
    return human.web_by() or "human:cli"


def human_ok(action: str) -> bool:
    """True when THIS process may take a human decision now (no exception)."""
    try:
        human.require(action)
        return True
    except PermissionError:
        return False


def _short(kind: str) -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    return ("F-" if kind == "feature" else "I-") + "".join(secrets.choice(alphabet) for _ in range(5))


def _item(r) -> dict:
    if r is None:
        return {}
    d = dict(r)
    d["data"] = json.loads(d.get("data") or "{}")
    return d


class Ledger:
    def __init__(self, path: str = "", *, read_only: bool = False):
        self.path = path or ledger_path()
        self.read_only = read_only
        if read_only:
            if not os.path.exists(self.path):
                raise FileNotFoundError(self.path)
            from pathlib import Path
            self.db = sqlite3.connect(Path(os.path.abspath(self.path)).as_uri() + "?mode=ro", uri=True,
                                      timeout=5, isolation_level=None, check_same_thread=False)
        else:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            self.db.execute("pragma journal_mode=wal")
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma busy_timeout=30000")
        if not read_only:
            with self._tx():
                for stmt in (s.strip() for s in SCHEMA.split(";")):
                    if stmt:
                        self.db.execute(stmt)
                have = {r[1] for r in self.db.execute("pragma table_info(items)")}
                if "close_code" not in have:                   # ledgers made before §14
                    self.db.execute("alter table items add column close_code text not null default ''")

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextlib.contextmanager
    def _tx(self):
        self.db.execute("begin immediate")
        try:
            yield
            self.db.execute("commit")
        except BaseException:
            self.db.execute("rollback")
            raise

    # ---------- writer ----------
    def meta(self, key: str, default: str = "") -> str:
        r = self.db.execute("select value from meta where key=?", (key,)).fetchone()
        return r["value"] if r else default

    def writer(self) -> dict:
        return {"machine_id": self.meta("writer_machine_id"), "epoch": int(self.meta("epoch", "0") or 0),
                "me": machine_id()}

    def _check_writer(self):
        """Inside a write transaction. The first machine that writes becomes the writer (epoch 1)."""
        me = machine_id()
        cur = self.meta("writer_machine_id")
        if not cur:
            self.db.execute("insert into meta(key, value) values ('writer_machine_id', ?)", (me,))
            self.db.execute("insert or replace into meta(key, value) values ('epoch', '1')")
            return
        if cur != me:
            raise NotWriter(f"ledger writer is {cur}, this machine is {me}")

    # ---------- reads ----------
    def get(self, item_id: str) -> dict:
        return _item(self.db.execute("select * from items where id=?", (item_id,)).fetchone())

    def list(self, project: str = "", status=None, kind: str = "", limit: int = 500) -> list:
        q, args = "select * from items where 1=1", []
        if project:
            q += " and project=?"
            args.append(project)
        if status:
            status = (status,) if isinstance(status, str) else tuple(status)
            q += f" and status in ({','.join('?' * len(status))})"
            args += list(status)
        if kind:
            q += " and kind=?"
            args.append(kind)
        q += " order by case severity when 'S1' then 1 when 'S2' then 2 when 'S3' then 3 else 4 end, updated desc limit ?"
        args.append(int(limit))
        return [_item(r) for r in self.db.execute(q, args)]

    def events(self, item_id: str, limit: int = 200) -> list:
        rows = self.db.execute("select * from events where item_id=? order by seq desc limit ?", (item_id, limit))
        out = []
        for r in rows:
            d = dict(r)
            d["data"] = json.loads(d.get("data") or "{}")
            out.append(d)
        return out[::-1]

    def links(self, item_id: str) -> list:
        return [dict(r) for r in self.db.execute("select * from links where a=? or b=? order by at", (item_id, item_id))]

    def decisions(self, status: str = "open", item_id: str = "", limit: int = 200) -> list:
        q, args = "select * from decisions where 1=1", []
        if status:
            q += " and status=?"
            args.append(status)
        if item_id:
            q += " and item_id=?"
            args.append(item_id)
        q += " order by created desc limit ?"
        args.append(limit)
        out = []
        for r in self.db.execute(q, args):
            d = dict(r)
            d["options"] = json.loads(d.get("options") or "[]")
            out.append(d)
        return out

    def budget(self, root_id: str) -> dict:
        r = self.db.execute("select data from budgets where root_id=?", (root_id,)).fetchone()
        used = json.loads(r["data"]) if r else {}
        granted = used.pop("granted", {})
        return {k: {"used": int(used.get(k, 0)), "limit": lim + int(granted.get(k, 0))}
                for k, lim in BUDGET_LIMITS.items()}

    def show(self, item_id: str) -> dict:
        it = self.get(item_id)
        if not it:
            raise LookupError(f"no item {item_id}")
        return {"item": it, "events": self.events(item_id), "links": self.links(item_id),
                "decisions": self.decisions(status="", item_id=item_id), "budget": self.budget(it["root_id"])}

    def summary(self, project: str = "") -> dict:
        q, args = "select project, kind, status, severity, count(*) n from items", []
        if project:
            q += " where project=?"
            args.append(project)
        q += " group by project, kind, status, severity"
        return {"rows": [dict(r) for r in self.db.execute(q, args)],
                "open_decisions": self.db.execute("select count(*) n from decisions where status='open'").fetchone()["n"],
                "writer": self.writer()}

    # ---------- writes: one op at a time ----------
    def apply(self, op: dict, *, from_outbox: bool = False) -> dict:
        """Apply one op (idempotent: an op whose uuid is already recorded returns {'duplicate': True}).
        from_outbox=True: the op was recorded on another machine — it never gets human power."""
        if self.read_only:
            raise NotWriter("read-only handle")
        if not isinstance(op, dict) or op.get("op") not in OPS or not op.get("uuid"):
            raise LedgerError("op must be a dict with uuid and a known op")
        op = dict(op)
        self._from_outbox = from_outbox
        if str(op.get("by") or "").startswith("human:"):
            # a "human:" label is a claim (S2 takes [Làm] only from a human) — checked in THIS process, never
            # trusted from the op; an unproven claim is kept but marked, so it can not start agent work
            if not from_outbox and human_ok("act as a human on the ledger"):
                op["by"] = human_label()
            else:
                op["by"] = "unverified:" + str(op["by"])[:80]
        with self._tx():
            self._check_writer()
            if self.db.execute("select 1 from events where uuid=?", (op["uuid"],)).fetchone():
                return {"duplicate": True, "uuid": op["uuid"]}
            out = getattr(self, "_op_" + op["op"])(op)
        return out

    def _human(self, op: dict, action: str, required: bool = True) -> bool:
        """Human-only step: checked in this process, never from op['by']. Sets op['by'] to the real label."""
        if getattr(self, "_from_outbox", False):
            if required:
                raise LedgerError(f"{action}: a human decision can not come from an outbox — do it on the writer machine")
            return False
        if not human_ok(action):
            if required:
                raise LedgerError(f"{action}: only a human (interactive terminal or the dashboard with its key)")
            return False
        op["by"] = human_label()
        return True

    def _event(self, op: dict, item_id, **data):
        self.db.execute("insert into events(uuid, item_id, at, by, op, data) values (?,?,?,?,?,?)",
                        (op["uuid"], item_id, float(op.get("at") or time.time()), op["by"], op["op"],
                         json.dumps(data, ensure_ascii=False, default=str)))

    def _need(self, item_id: str) -> dict:
        it = self.get(item_id)
        if not it:
            raise LookupError(f"no item {item_id}")
        return it

    def _touch(self, item_id: str, **cols):
        cols["updated"] = time.time()
        sets = ", ".join(f"{k}=?" for k in cols)
        self.db.execute(f"update items set {sets} where id=?", (*cols.values(), item_id))

    def _op_add(self, op: dict) -> dict:
        project, title = str(op.get("project") or "").strip(), str(op.get("title") or "").strip()
        if not project or not title:
            raise LedgerError("add needs project and title")
        kind = op.get("kind") or "issue"
        sev = op.get("severity") or "S3"
        env = op.get("env") or ""
        if kind not in KINDS or sev not in SEVERITIES or env not in ENVS:
            raise LedgerError(f"bad kind/severity/env: {kind}/{sev}/{env}")
        fp = str(op.get("fingerprint") or "").strip()
        evidence = op.get("evidence")
        now = float(op.get("at") or time.time())
        if fp:
            r = self.db.execute("select * from items where project=? and fingerprint=? order by created desc limit 1",
                                (project, fp)).fetchone()
            if r:
                it = _item(r)
                cols = {"seen_count": it["seen_count"] + 1, "last_seen": now}
                reopened = it["status"] in TERMINAL
                if reopened:
                    cols.update(status="reopened", closed=None, close_code="")
                    self._bump(it["root_id"], "auto_reopens", hard=False)
                if SEVERITIES.index(sev) < SEVERITIES.index(it["severity"]):
                    cols["severity"] = sev                      # a worse sighting raises the severity
                self._touch(it["id"], **cols)
                self._event(op, it["id"], seen=True, reopened=reopened, evidence=evidence, severity=sev)
                return {"id": it["id"], "created": False, "reopened": reopened}
        for _ in range(20):
            iid = f"{project}#{_short(kind)}"
            if not self.db.execute("select 1 from items where id=?", (iid,)).fetchone():
                break
        else:
            raise LedgerError("could not allocate an id")
        root = op.get("root_id") or iid
        data = {k: op[k] for k in SETTABLE if k in op and k not in ("title", "owner", "env")}
        self.db.execute(
            "insert into items(id, project, kind, title, fingerprint, source, severity, env, status, root_id, owner,"
            " data, created, updated, last_seen) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (iid, project, kind, title[:300], fp, str(op.get("source") or ""), sev, env, "new", root,
             str(op.get("owner") or ""), json.dumps(data, ensure_ascii=False), now, now, now))
        self._event(op, iid, created=True, title=title[:300], evidence=evidence, source=op.get("source"))
        return {"id": iid, "created": True, "reopened": False}

    def _op_note(self, op: dict) -> dict:
        self._need(op.get("item_id"))
        text = str(op.get("text") or "").strip()
        if not text:
            raise LedgerError("empty note")
        self._touch(op["item_id"])
        self._event(op, op["item_id"], text=text[:4000])
        return {"id": op["item_id"]}

    def _op_evidence(self, op: dict) -> dict:
        self._need(op.get("item_id"))
        self._touch(op["item_id"], last_seen=float(op.get("at") or time.time()))
        self._event(op, op["item_id"], evidence=op.get("evidence"))
        return {"id": op["item_id"]}

    def _op_status(self, op: dict) -> dict:
        it = self._need(op.get("item_id"))
        to = op.get("to")
        if to not in STATUSES:
            raise LedgerError(f"unknown status {to!r}")
        frm = it["status"]
        if to == frm:
            raise LedgerError(f"already {to}")
        forced = to not in TRANSITIONS.get(frm, ())
        if forced:
            self._human(op, f"force {frm} → {to}")
        reason = str(op.get("reason") or "").strip()
        if (forced or to in TERMINAL) and not reason:
            raise LedgerError(f"{frm} → {to} needs a reason")
        if it.get("updated") is not None and op.get("expected_updated") not in (None, "") \
                and abs(float(op["expected_updated"]) - float(it["updated"])) > 1e-6:
            raise RuntimeError("item changed meanwhile — reload")
        code = ""
        if to in TERMINAL:
            code = str(op.get("code") or ("wontfix" if to == "wontfix" else "")).strip()
            if code not in CLOSE_CODES:
                raise LedgerError(f"{frm} → {to} needs a close code: one of {CLOSE_CODES}")
        cols = {"status": to, "closed": time.time() if to in TERMINAL else None, "close_code": code}
        self._touch(it["id"], **cols)
        self._event(op, it["id"], frm=frm, to=to, reason=reason[:1000], forced=forced, code=code)
        return {"id": it["id"], "from": frm, "to": to, "forced": forced, "code": code}

    def _op_severity(self, op: dict) -> dict:
        it = self._need(op.get("item_id"))
        sev = op.get("severity")
        if sev not in SEVERITIES:
            raise LedgerError(f"bad severity {sev!r}")
        self._touch(it["id"], severity=sev)
        self._event(op, it["id"], frm=it["severity"], to=sev, reason=str(op.get("reason") or "")[:500])
        return {"id": it["id"], "severity": sev}

    def _op_set(self, op: dict) -> dict:
        it = self._need(op.get("item_id"))
        fields = op.get("fields") or {}
        bad = [k for k in fields if k not in SETTABLE]
        if not isinstance(fields, dict) or not fields or bad:
            raise LedgerError(f"set: fields must be some of {SETTABLE} (bad: {bad})")
        cols = {}
        data = dict(it["data"])
        for k, v in fields.items():
            if k in ("title", "owner", "env"):
                if k == "env" and v not in ENVS:
                    raise LedgerError(f"bad env {v!r}")
                cols[k] = str(v)[:300]
            else:
                data[k] = v
        cols["data"] = json.dumps(data, ensure_ascii=False, default=str)
        self._touch(it["id"], **cols)
        self._event(op, it["id"], fields=fields)
        return {"id": it["id"]}

    def _op_link(self, op: dict) -> dict:
        a, b, rel = op.get("a"), op.get("b"), op.get("rel")
        if rel not in LINK_RELS or a == b:
            raise LedgerError(f"link: rel must be one of {LINK_RELS}, two different items")
        self._need(a)
        self._need(b)
        confirmed = 1 if self._human(op, "confirm a link", required=False) else 0
        self.db.execute("insert into links(a, b, rel, by, confirmed, at) values (?,?,?,?,?,?) "
                        "on conflict(a, b, rel) do update set confirmed=max(confirmed, excluded.confirmed)",
                        (a, b, rel, op["by"], confirmed, time.time()))
        if rel == "same_root" and confirmed:            # a confirmed same root shares the budget (§4.0)
            self._merge_roots(self.get(a)["root_id"], self.get(b)["root_id"])
        self._event(op, a, link={"b": b, "rel": rel, "confirmed": bool(confirmed)})
        return {"a": a, "b": b, "rel": rel, "confirmed": bool(confirmed)}

    def _op_ask(self, op: dict) -> dict:
        q = str(op.get("question") or "").strip()
        if not q:
            raise LedgerError("ask needs a question")
        if op.get("item_id"):
            self._need(op["item_id"])
        did = "D-" + secrets.token_hex(4)
        self.db.execute("insert into decisions(id, item_id, question, proposal, options, created) values (?,?,?,?,?,?)",
                        (did, op.get("item_id"), q[:1000], str(op.get("proposal") or "")[:2000],
                         json.dumps(list(op.get("options") or []), ensure_ascii=False), time.time()))
        self._event(op, op.get("item_id"), decision=did, question=q[:1000])
        return {"decision": did}

    def _op_answer(self, op: dict) -> dict:
        self._human(op, "answer a decision")                          # silence or an agent is never approval
        d = self.db.execute("select * from decisions where id=?", (op.get("decision"),)).fetchone()
        if not d:
            raise LookupError(f"no decision {op.get('decision')}")
        if d["status"] != "open":
            raise RuntimeError(f"decision already {d['status']}")
        if op.get("rev") is not None and int(op["rev"]) != int(d["rev"]):
            raise RuntimeError("decision changed meanwhile — reload")
        answer = str(op.get("answer") or "").strip()
        opts = json.loads(d["options"] or "[]")
        if not answer or (opts and answer not in opts and answer != "cancel"):
            raise LedgerError(f"answer must be one of {opts or ['<text>']}")
        st = "cancelled" if answer == "cancel" else "answered"
        self.db.execute("update decisions set status=?, answer=?, reason=?, by=?, answered=?, rev=rev+1 where id=?",
                        (st, answer, str(op.get("reason") or "")[:1000], op["by"], time.time(), d["id"]))
        self._event(op, d["item_id"], decision=d["id"], answer=answer, reason=str(op.get("reason") or "")[:1000])
        return {"decision": d["id"], "status": st, "answer": answer}

    # ---------- budgets ----------
    def _merge_roots(self, keep: str, gone: str):
        """Inside a transaction: every item of root `gone` joins `keep`; used AND granted counts are summed, so
        nothing already spent is forgotten and the result does not depend on the link's direction."""
        if keep == gone:
            return
        rows = {r["root_id"]: json.loads(r["data"]) for r in self.db.execute(
            "select root_id, data from budgets where root_id in (?, ?)", (keep, gone))}
        a, b = rows.get(keep, {}), rows.get(gone, {})
        merged = {k: int(a.get(k, 0)) + int(b.get(k, 0)) for k in BUDGET_LIMITS}
        ga, gb = a.get("granted") or {}, b.get("granted") or {}
        merged["granted"] = {k: int(ga.get(k, 0)) + int(gb.get(k, 0)) for k in BUDGET_LIMITS
                             if int(ga.get(k, 0)) + int(gb.get(k, 0))}
        self.db.execute("insert into budgets(root_id, data, updated) values (?,?,?) on conflict(root_id) do update "
                        "set data=excluded.data, updated=excluded.updated", (keep, json.dumps(merged), time.time()))
        self.db.execute("delete from budgets where root_id=?", (gone,))
        self.db.execute("update items set root_id=? where root_id=?", (keep, gone))

    def _bump(self, root_id: str, counter: str, hard: bool = True):
        r = self.db.execute("select data from budgets where root_id=?", (root_id,)).fetchone()
        data = json.loads(r["data"]) if r else {}
        used = int(data.get(counter, 0))
        limit = BUDGET_LIMITS[counter] + int((data.get("granted") or {}).get(counter, 0))
        if hard and used >= limit:
            raise BudgetExhausted(f"{root_id}: {counter} {used}/{limit} — needs a human")
        data[counter] = used + 1
        self.db.execute("insert into budgets(root_id, data, updated) values (?,?,?) on conflict(root_id) do update "
                        "set data=excluded.data, updated=excluded.updated", (root_id, json.dumps(data), time.time()))
        return used + 1, limit

    def consume(self, item_id: str, counter: str, by: str) -> dict:
        """Count one unit of `counter` for the item's root BEFORE the work runs. Exhausted -> the item goes
        to needs_human and BudgetExhausted is raised (the caller must not run the work)."""
        if counter not in BUDGET_LIMITS:
            raise LedgerError(f"unknown budget counter {counter!r}")
        exhausted = None
        with self._tx():                     # one transaction: the needs_human move is committed, then we raise
            self._check_writer()
            it = self._need(item_id)
            try:
                used, limit = self._bump(it["root_id"], counter)
            except BudgetExhausted as e:
                exhausted = e
                if it["status"] not in TERMINAL + ("needs_human",):
                    self._touch(item_id, status="needs_human")
                    self.db.execute("insert into events(uuid, item_id, at, by, op, data) values (?,?,?,?,?,?)",
                                    (uuid_mod.uuid4().hex, item_id, time.time(), by, "status",
                                     json.dumps({"frm": it["status"], "to": "needs_human",
                                                 "reason": f"budget {counter} exhausted"})))
        if exhausted:
            raise exhausted
        return {"root_id": it["root_id"], counter: used, "limit": limit}

    def grant(self, item_id: str, counter: str, n: int, by: str = "", reason: str = "") -> dict:
        """Human only (checked in this process; `by` is ignored). Must run on the writer machine."""
        if not human_ok("grant budget"):
            raise LedgerError("grant budget: only a human (interactive terminal or the dashboard with its key)")
        by = human_label()
        if counter not in BUDGET_LIMITS or int(n) <= 0 or not str(reason).strip():
            raise LedgerError("grant needs a known counter, n > 0 and a reason")
        with self._tx():
            self._check_writer()
            it = self._need(item_id)
            r = self.db.execute("select data from budgets where root_id=?", (it["root_id"],)).fetchone()
            data = json.loads(r["data"]) if r else {}
            g = data.setdefault("granted", {})
            g[counter] = int(g.get(counter, 0)) + int(n)
            self.db.execute("insert into budgets(root_id, data, updated) values (?,?,?) on conflict(root_id) do "
                            "update set data=excluded.data, updated=excluded.updated",
                            (it["root_id"], json.dumps(data), time.time()))
            self.db.execute("insert into events(uuid, item_id, at, by, op, data) values (?,?,?,?,?,?)",
                            (uuid_mod.uuid4().hex, item_id, time.time(), by, "grant",
                             json.dumps({"counter": counter, "n": int(n), "reason": str(reason)[:500]})))
        return self.budget(it["root_id"])


# ---------- outbox (non-writer machines) ----------
HUMAN_OPS = ("answer",)          # always human; a forced status / confirmed link is decided at apply time


def outbox_append(op: dict) -> str:
    """ONE file per op, written to a temp name then renamed: a crash leaves no half op, writers never share a
    file. Layout: outbox/<machine_id>/<at>-<uuid>.json (sorted by time on import)."""
    d = os.path.join(outbox_dir(), machine_id())
    os.makedirs(d, exist_ok=True)
    name = f"{float(op.get('at') or time.time()):017.6f}-{op['uuid']}.json"
    tmp = os.path.join(d, "." + name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(op, f, ensure_ascii=False, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, os.path.join(d, name))
    # EVERY write (not only the first): the rename, the <machine_id>/ and outbox/ entries are durable before
    # we report "saved" — a failed / interrupted earlier fsync can not leave a later op on a volatile dir
    for x in (d, os.path.dirname(d), os.path.dirname(os.path.dirname(d))):
        _fsync_dir(x)
    return os.path.join(d, name)


def _fsync_dir(d: str):
    """POSIX: make a directory entry (create / rename) durable. Windows has no directory fsync — NTFS
    journals the rename; nothing to do there."""
    if os.name != "posix":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        if sys.platform == "darwin":
            import fcntl                              # posix-only module
            if hasattr(fcntl, "F_FULLFSYNC"):
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)    # macOS: plain fsync does not reach stable storage
                return
        os.fsync(fd)
    finally:
        os.close(fd)


def backup(path: str = "", keep: int = 14, force: bool = False) -> dict:
    """Consistent copy of the ledger (sqlite online backup — safe while others write):
    work/steward/backups/ledger-YYYYMMDD.db, one per day (`force` = make it again), the newest `keep` kept;
    plus work/steward/ledger.sync.db = the latest one, which secret_sync carries to the other machines
    (restore = copy it over ledger.db by hand on the machine that takes over — §13 manual recovery)."""
    src = path or ledger_path()
    if not os.path.isfile(src):
        return {"skipped": "no ledger"}
    d = os.path.join(os.path.dirname(src), "backups")
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, time.strftime("ledger-%Y%m%d.db"))
    made = False
    if force or not os.path.isfile(dst):
        a = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
        tmp = dst + ".tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        b = sqlite3.connect(tmp)
        try:
            a.backup(b)
            ok = b.execute("pragma integrity_check").fetchone()[0]
        finally:
            b.close()
            a.close()
        if ok != "ok":
            os.remove(tmp)
            raise LedgerError(f"backup failed the integrity check: {ok}")
        os.replace(tmp, dst)
        made = True
        sync = os.path.join(os.path.dirname(src), "ledger.sync.db")
        with open(dst, "rb") as f, open(sync + ".tmp", "wb") as g:
            g.write(f.read())
        os.replace(sync + ".tmp", sync)
    olds = sorted(f for f in os.listdir(d) if f.startswith("ledger-") and f.endswith(".db"))
    for f in olds[:-keep] if keep > 0 else []:
        os.remove(os.path.join(d, f))
    return {"backup": dst, "made": made, "kept": min(len(olds), keep)}


# ---------- moving the ledger between machines (S4 runner handoff, workflows/steward/runner.py) ----------
def snapshot(path: str = "") -> tuple:
    """(bytes, sha256) of a consistent copy (online backup API + integrity check)."""
    import hashlib
    import tempfile
    src = path or ledger_path()
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=os.path.dirname(os.path.abspath(src)))
    os.close(fd)
    try:
        a = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
        b = sqlite3.connect(tmp)
        try:
            a.backup(b)
            ok = b.execute("pragma integrity_check").fetchone()[0]
        finally:
            b.close()
            a.close()
        if ok != "ok":
            raise LedgerError(f"snapshot failed the integrity check: {ok}")
        with open(tmp, "rb") as f:
            data = f.read()
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)
    return data, hashlib.sha256(data).hexdigest()


def install(data: bytes, sha: str, path: str = "", writer: str = "", epoch: int = None) -> dict:
    """Replace this machine's ledger content with a snapshot, IN PLACE through the backup API (other
    processes keep a valid file; no WAL of another database is left next to it). The current content is
    kept in backups/ first. `writer`/`epoch` given = the handoff moves the writer cell with it."""
    import hashlib
    import tempfile
    if hashlib.sha256(data).hexdigest() != sha:
        raise LedgerError("snapshot hash mismatch — not installed")
    dst = path or ledger_path()
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".db", dir=os.path.dirname(os.path.abspath(dst)))
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    kept = ""
    try:
        src = sqlite3.connect(tmp)
        try:
            ok = src.execute("pragma integrity_check").fetchone()[0]
            if ok != "ok":
                raise LedgerError(f"snapshot failed the integrity check: {ok}")
            if writer:
                src.execute("insert or replace into meta(key, value) values ('writer_machine_id', ?)", (writer,))
            if epoch is not None:
                src.execute("insert or replace into meta(key, value) values ('epoch', ?)", (str(int(epoch)),))
            src.commit()
            if os.path.isfile(dst):
                bdir = os.path.join(os.path.dirname(os.path.abspath(dst)), "backups")
                os.makedirs(bdir, exist_ok=True)
                kept = os.path.join(bdir, time.strftime("ledger-before-install-%Y%m%d-%H%M%S.db"))
                a = sqlite3.connect(f"file:{dst}?mode=ro", uri=True, timeout=30)
                b = sqlite3.connect(kept)
                try:
                    a.backup(b)
                finally:
                    b.close()
                    a.close()
                olds = sorted(f for f in os.listdir(bdir) if f.startswith("ledger-before-install-"))
                for f in olds[:-20]:
                    os.remove(os.path.join(bdir, f))
            d = sqlite3.connect(dst, timeout=30)
            try:
                d.execute("pragma busy_timeout=30000")
                src.backup(d)
            finally:
                d.close()
        finally:
            src.close()
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)
    with Ledger(dst, read_only=True) as lg:
        w = lg.writer()
    return {"installed": dst, "backup": kept, "writer": w["machine_id"], "epoch": w["epoch"]}


def outbox_files(since: str = "", machine: str = None) -> list:
    """[(rel_path, text)] of the outbox op files THIS machine wrote (`machine` = another id, or "" = all),
    rel names > since, sorted."""
    root = outbox_dir()
    out = []
    if not os.path.isdir(root):
        return out
    machine = machine_id() if machine is None else machine
    for sub in sorted(os.listdir(root)):
        d = os.path.join(root, sub)
        if not os.path.isdir(d) or (machine and sub != machine):
            continue
        for name in sorted(os.listdir(d)):
            rel = f"{sub}/{name}"
            if name.endswith(".json") and not name.startswith(".") and rel > since:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    out.append((rel, f.read()))
    return out


def outbox_receive(files: list) -> int:
    """Store another machine's outbox op files under our outbox dir (same names): import_outbox then applies
    them without human power, idempotent by uuid."""
    n = 0
    root = outbox_dir()
    for rel, text in files:
        sub, name = rel.split("/", 1)
        if "/" in name or ".." in rel or not name.endswith(".json"):
            continue
        json.loads(text)                                   # refuse garbage before it lands
        d = os.path.join(root, sub)
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        if os.path.exists(p):
            continue
        tmp = os.path.join(d, "." + name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
        n += 1
    return n


def submit(op: dict, path: str = "") -> dict:
    """Apply on the writer, otherwise queue in this machine's outbox. A human decision is refused off the
    writer (an outbox op never carries human power) instead of being queued to fail later."""
    try:
        with Ledger(path) as lg:
            return {"applied": True, **lg.apply(op)}
    except NotWriter as e:
        if op.get("op") in HUMAN_OPS:
            raise LedgerError(f"{op['op']}: this machine is not the ledger's writer — answer on the writer machine") from e
        p = outbox_append(op)
        return {"applied": False, "outbox": p, "why": str(e), "uuid": op["uuid"]}


def import_outbox(lg: Ledger) -> dict:
    """Writer side: apply every outbox op not applied yet (uuid = idempotency key), without human power.
    Files are kept — re-importing is a no-op; an unreadable/refused file is reported, never dropped silently;
    leftover *.tmp (a crash before rename) are ignored."""
    root = outbox_dir()
    out = {"applied": 0, "duplicate": 0, "errors": []}
    if not os.path.isdir(root):
        return out
    files = []
    for sub in sorted(os.listdir(root)):
        d = os.path.join(root, sub)
        if os.path.isdir(d):
            files += [(name, os.path.join(d, name)) for name in os.listdir(d) if name.endswith(".json")]
    for name, p in sorted(files):
        try:
            with open(p, encoding="utf-8") as f:
                op = json.load(f)
            res = lg.apply(op, from_outbox=True)
            out["duplicate" if res.get("duplicate") else "applied"] += 1
        except (ValueError, LookupError, RuntimeError, OSError) as e:
            out["errors"].append(f"{os.path.relpath(p, root)}: {e}")
    return out


def open_context(project: str, limit: int = 15, path: str = "") -> str:
    """Short markdown of a project's open items + open decisions (SessionStart hook). '' when none."""
    try:
        lg = Ledger(path, read_only=True)
    except FileNotFoundError:
        return ""
    try:
        items = [i for i in lg.list(project, status=OPEN, limit=limit)]
        decs = [d for d in lg.decisions() if not d["item_id"] or d["item_id"].startswith(project + "#")]
    finally:
        lg.close()
    if not items and not decs:
        return ""
    lines = [f"Sổ steward — {project}: {len(items)} việc mở (tối đa {limit}), {len(decs)} quyết định chờ. "
             f"Ghi vấn đề mới: `python agentkit.py issues add --project {project} --title ...`."]
    for i in items:
        lines.append(f"- {i['id']} [{i['severity']}{('/' + i['env']) if i['env'] else ''}] {i['status']}: {i['title']}")
    for d in decs[:5]:
        lines.append(f"- quyết định {d['id']}: {d['question']}")
    return "\n".join(lines)
