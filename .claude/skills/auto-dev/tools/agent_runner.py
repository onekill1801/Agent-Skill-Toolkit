#!/usr/bin/env python3
"""Reusable headless-agent runner — one turn in, raw text out.

Several pipeline steps (triage, grounding, pre-MR review) need the same thing the
debate engine already does: invoke a subscription CLI agent (or the Claude API)
headlessly and capture its stdout. That logic used to live tangled inside
`debate_engine.CliBackend`; this module factors out the single-turn primitive so
those steps don't each re-implement subprocess wrangling.

Backends (no ANTHROPIC_API_KEY needed except `api`):
    claude   ->  claude -p --model <m> --dangerously-skip-permissions   (stdin prompt)
    cursor   ->  agent  -p --output-format text --model <m> --force --trust (arg prompt)
    agy      ->  agy    --model <m> --print --dangerously-skip-permissions
                 (WARNING: agy does not run headless reliably — see debate_engine notes)
    codex    ->  codex exec -m <m> -s workspace-write --skip-git-repo-check -   (stdin prompt)
    custom   ->  your own argv via cmd_template "<cmd> {model}"
    api      ->  Claude API via urllib (this one needs ANTHROPIC_API_KEY)
    dry-run  ->  returns dry_run_text, calls nothing (for tests)

Stdlib only.

Usage (CLI, mostly for smoke tests):
    python agent_runner.py --backend dry-run --prompt "hi" --dry-run-text "<x>ok</x>"
    echo "review this diff" | python agent_runner.py --backend claude
    echo "review this diff" | python agent_runner.py --role review --avoid codex

Roles (work/agents.json — gitignored, machine-specific; see agents.sample.json):
    run_role(prompt, role) tries each "backend:model@account" of the role in order,
    skipping a backend in `avoid`, an account with no free slot (limits.max_parallel),
    and moving on when the CLI hits a usage/rate limit or an auth error. Accounts map to
    per-account config dirs via env (claude: CLAUDE_CONFIG_DIR, codex: CODEX_HOME).
Every agent started here gets TOOLKIT_HEADLESS=1 (the PreToolUse guard then DENIES
outward-facing writes instead of asking a human who isn't there).
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

# Reuse the repo's .env loader + UTF-8 stdout fix (config lives in dev-automation/tools).
_HERE = os.path.dirname(os.path.abspath(__file__))
_SKILLS = os.path.dirname(os.path.dirname(_HERE))  # .../.claude/skills
sys.path.insert(0, os.path.join(_SKILLS, "dev-automation", "tools"))
import config  # noqa: E402
import runpy  # noqa: E402

runpy.run_path(os.path.join(_SKILLS, "_runtime", "bootstrap.py"))["activate"]()
from agent_skill_toolkit.core import proc as proc_mod  # noqa: E402
from agent_skill_toolkit.core import paths  # noqa: E402
from agent_skill_toolkit.core import winexec  # noqa: E402
from agent_skill_toolkit.integrations import claude_usage as CU  # noqa: E402
from agent_skill_toolkit.workflows.execution import quota  # noqa: E402
from agent_skill_toolkit.workflows.execution import usage as usage_mod  # noqa: E402

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_API_MODEL = config.get("ANTHROPIC_MODEL") or "claude-opus-5-5"
DEFAULT_BASE_URL = "https://api.anthropic.com"
DEFAULT_MAX_TOKENS = 4000
CLI_TIMEOUT = 600
BUSY_RETRY_S = 120          # every usable account is busy (slots taken): pause the task this long, then retry
API_TIMEOUT = 300

# argv templates per CLI; {model} is replaced by the model (the --model pair is
# dropped entirely when no model is given). Flags verified against each CLI --help.
CLI_PRESETS = {
    "claude": {
        # json: the answer is in "result", with usage + cost for accounting (_claude_json)
        "argv": ["claude", "-p", "--output-format", "json", "--model", "{model}", "--dangerously-skip-permissions"],
        "default_model": "sonnet",
        "prompt_via": "stdin",
    },
    "cursor": {
        "argv": ["agent", "-p", "--output-format", "text", "--model", "{model}",
                 "--force", "--trust"],
        "default_model": None,
        "prompt_via": "arg",
    },
    "codex": {
        "argv": ["codex", "exec", "-m", "{model}", "-s", "workspace-write",
                 "--skip-git-repo-check", "-"],
        "default_model": None,
        "prompt_via": "stdin",
    },
    "agy": {
        "argv": ["agy", "--model", "{model}", "--print", "--dangerously-skip-permissions"],
        "default_model": "gemini-3-pro-preview",
        "prompt_via": "arg",
    },
}


# READ-ONLY runs (proposal debate, investigations): each backend's own hard switch — never the prompt.
READONLY_DENY = ["Bash", "PowerShell", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch",
                 "Task", "Agent", "KillShell", "BashOutput"]


def _read_only_argv(backend: str, argv: list) -> list:
    if backend == "claude":
        return argv + ["--disallowedTools", ",".join(READONLY_DENY), "--allowedTools", "Read,Grep,Glob",
                       "--strict-mcp-config"]
    if backend == "codex":
        out = list(argv)
        if "-s" in out:
            out[out.index("-s") + 1] = "read-only"
        else:
            out[2:2] = ["-s", "read-only"]
        return out
    raise AgentRunError(f"backend {backend!r} has no enforceable read-only mode", {"retry_other_backend": True})


DENY_ENV = "TOOLKIT_AGENT_DENY_PATHS"     # os.pathsep list of absolute paths the agent must not read/edit
DENY_WRITE_ENV = "TOOLKIT_AGENT_DENY_WRITE_PATHS"   # ... it may read but must not edit (review agent: toolkit code)
TRACE_ENV = "TOOLKIT_AGENT_TRACE"         # file: one JSON line per claude attempt with every tool call it made


def _deny_argv(backend: str, argv: list) -> list:
    """Paths a workflow forbids (its step sets DENY_ENV, e.g. ~/.ssh for the MR autofix agent): claude gets
    permission deny rules (they hold under --dangerously-skip-permissions); a backend that cannot enforce
    them is refused, so run_role moves on. Best effort — Bash can still read: an OS sandbox is the real fix."""
    paths = [p for p in (os.environ.get(DENY_ENV) or "").split(os.pathsep) if p.strip()]
    write_only = [p for p in (os.environ.get(DENY_WRITE_ENV) or "").split(os.pathsep) if p.strip()]
    if not paths and not write_only:
        return argv
    if backend != "claude":
        raise AgentRunError(f"backend {backend!r} cannot enforce denied paths", {"retry_other_backend": True})
    rules = []
    for group, tools in ((paths, ("Read", "Edit", "Write")), (write_only, ("Edit", "Write", "NotebookEdit"))):
        for p in group:
            p = os.path.abspath(os.path.expanduser(p)).replace("\\", "/")
            pat = "//" + p.lstrip("/") + ("/**" if os.path.isdir(p) else "")
            rules += [f"{tool}({pat})" for tool in tools]
    return argv + ["--disallowedTools", ",".join(rules)]


class AgentRunError(Exception):
    """Unrecoverable error invoking the agent (missing CLI, timeout, refusal, ...)."""

    def __init__(self, message: str, classification: dict = None):
        Exception.__init__(self, message)   # not super(): AgentQuotaError's MRO continues into QuotaExceeded
        self.classification = classification or quota.classify(message)


class AgentQuotaError(AgentRunError, quota.QuotaExceeded):
    """The provider refused for a limit (usage / rate / overloaded). Also a
    quota.QuotaExceeded, so the step engine PAUSES the task (no attempt used) until resume_at."""

    def __init__(self, message: str, classification: dict = None, backend: str = ""):
        AgentRunError.__init__(self, message, classification)
        self.resume_at = float(self.classification.get("resume_at") or 0)
        self.backend, self.reason = backend, message


def _cli_failure(message: str, output: str) -> AgentRunError:
    c = quota.classify(output)
    return AgentQuotaError(message, c) if c["kind"] == "quota" else AgentRunError(message, c)


def _resolve_exec(argv: list) -> list:
    """Make argv[0] directly executable across OSes — never through cmd.exe with untrusted
    arguments (a prompt carries MR content; cmd.exe would re-parse it). Windows .cmd/.bat
    launchers are resolved to what they run (node + script, powershell -File x.ps1, sibling
    .exe); see agent_skill_toolkit.core.winexec. No-op on macOS/Linux."""
    if not argv or not shutil.which(argv[0]):
        return argv  # let subprocess raise FileNotFoundError with the original name
    try:
        return winexec.command(argv)
    except winexec.UnsafeLauncher as e:
        raise AgentRunError(str(e), {"kind": "error", "retry_other_backend": True})


# Credentials of the systems the TOOLKIT talks to. An agent we start reads untrusted content
# (MR diffs, chat text), so it does not get them (Codex review F.4b #1 — interim until the
# isolated executor, design §10.2; the agent CLIs keep their OWN auth: config dirs / API key).
_SECRET_ENV = ("GITLAB_PRIVATE_TOKEN", "GITLAB_TOKEN", "AZURE_DEVOPS_PAT", "ATASK_PAT_TOKEN",
               "ATASK_BEARER_TOKEN", "FCHAT_TOKEN", "FCHAT_BEARER_TOKEN", "TELEGRAM_BOT_TOKEN",
               "TELEGRAM_APPROVAL_BOT_TOKEN", "JENKINS_TOKEN", "JENKINS_API_TOKEN", "DB_PASSWORD",
               "FORTIVPN_PASSWORD", "KUBECONFIG_PROD")
_SECRET_RX = None


def agent_env(env_extra: dict = None) -> dict:
    """Environment for an agent subprocess: headless guard on, toolkit service secrets removed."""
    import re
    global _SECRET_RX
    if _SECRET_RX is None:
        _SECRET_RX = re.compile(r"(TOKEN|_PAT|PASSWORD|PASSWD|SECRET|PRIVATE_KEY|COOKIE|SESSION)", re.I)
    keep = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"}  # agent's own auth
    env = {k: v for k, v in os.environ.items()
           if k in keep or not (k in _SECRET_ENV or _SECRET_RX.search(k))}
    env.update(env_extra or {})
    env["TOOLKIT_HEADLESS"] = "1"
    env["TOOLKIT_AGENT_SANDBOXED"] = "1"     # marker: toolkit tools may refuse writes when set
    return env


def _combine_prompt(system: str | None, prompt: str) -> str:
    """CLI print-mode has no separate system slot → prepend the system framing."""
    if not system:
        return prompt
    return f"{system}\n\n=== REQUEST ===\n{prompt}"


def _build_argv(argv_tmpl: list, model: str, prompt: str, prompt_via: str) -> list:
    argv = []
    for tok in argv_tmpl:
        if tok == "{model}":
            if not model:
                if argv and argv[-1] in ("--model", "-m"):
                    argv.pop()
                continue
            argv.append(model)
        else:
            argv.append(tok)
    if prompt_via == "arg":
        argv.append(prompt)
    return argv


def _claude_json(out: str, meter: dict = None) -> str:
    """`claude -p --output-format json` -> the answer text; usage/cost go into `meter`. Not JSON (an
    older CLI, a wrapper) -> the raw text, unmeasured. is_error -> a failure classified on its text."""
    try:
        j = json.loads(out)
    except ValueError:
        return out
    if not isinstance(j, dict) or "result" not in j:
        return out
    u = j.get("usage") or {}
    if meter is not None and u:
        meter.update({"tokens_in": int(u.get("input_tokens") or 0),
                      "tokens_out": int(u.get("output_tokens") or 0),
                      "tokens_cache": int(u.get("cache_creation_input_tokens") or 0)
                      + int(u.get("cache_read_input_tokens") or 0)})
        if j.get("total_cost_usd") is not None:
            meter["cost_usd"] = float(j["total_cost_usd"])
    text = str(j.get("result") or "").strip()
    if j.get("is_error"):
        raise _cli_failure(f"CLI 'claude' reported an error: {text[-400:]}", text)
    if not text:
        raise _cli_failure("CLI 'claude' returned an empty result.", out[-400:])
    return text


def _stream_argv(argv: list) -> list:
    """`--output-format json` -> `stream-json --verbose`: same final result event, plus every tool call."""
    out = list(argv)
    if "--output-format" in out:
        out[out.index("--output-format") + 1] = "stream-json"
    else:
        out[1:1] = ["--output-format", "stream-json"]
    return out if "--verbose" in out else out + ["--verbose"]


def _write_trace(path: str, rec: dict) -> None:
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass        # no trace line = the reader treats the attempt as unattributable (fail closed)


def _claude_stream(out: str, trace: str, returncode: int) -> str:
    """stream-json stdout -> (the trace line written) the final result event as the json-format stdout
    _claude_json expects. Tool calls of subagents are in the stream too (parent_tool_use_id)."""
    uses, result = [], None
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "assistant":
            for b in (ev.get("message") or {}).get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    uses.append({"name": b.get("name"), "input": b.get("input")})
        elif ev.get("type") == "result":
            result = ev
    _write_trace(trace, {"complete": result is not None, "returncode": returncode, "tool_uses": uses})
    return json.dumps(result) if result is not None else out


def _run_cli(prompt, system, backend, model, cmd_template, prompt_via, timeout,
             cwd=None, env_extra=None, read_only=False, meter=None) -> str:
    if read_only and (cmd_template or backend not in ("claude", "codex")):
        raise AgentRunError(f"backend {backend!r} has no enforceable read-only mode",
                            {"retry_other_backend": True})
    if cmd_template:
        argv_tmpl = shlex.split(cmd_template)
        default_model = None
        prompt_via = prompt_via or "stdin"
    elif backend in CLI_PRESETS:
        preset = CLI_PRESETS[backend]
        argv_tmpl = list(preset["argv"])
        default_model = preset["default_model"]
        prompt_via = prompt_via or preset["prompt_via"]
    else:
        raise AgentRunError(f"unknown CLI backend '{backend}'; pass cmd_template instead.")

    full_prompt = _combine_prompt(system, prompt)
    built = _build_argv(argv_tmpl, model or default_model or "", full_prompt, prompt_via)
    argv = _resolve_exec(_deny_argv(backend if not cmd_template else "custom",
                                    _read_only_argv(backend, built) if read_only else built))
    trace = os.environ.get(TRACE_ENV) if backend == "claude" and not cmd_template else None
    if trace:
        argv = _stream_argv(argv)
    elif os.environ.get(TRACE_ENV):   # a CLI we cannot trace may edit files: mark the attempt unattributable
        _write_trace(os.environ[TRACE_ENV], {"complete": False, "why": f"backend {backend!r} untraced",
                                             "tool_uses": []})
    stdin_data = full_prompt if prompt_via == "stdin" else None
    try:
        env = agent_env(env_extra)
        # proc.run kills the whole tree on timeout: a CLI launcher's agent child must not keep
        # editing files after we gave up (Codex review F.4b #5)
        proc = proc_mod.run(argv, input=stdin_data, timeout=timeout, cwd=cwd, env=env)
    except FileNotFoundError:
        raise AgentRunError(
            f"CLI '{argv[0]}' not found on PATH. Install it, change backend, or pass "
            f"cmd_template.")
    except subprocess.TimeoutExpired:
        if trace:
            _write_trace(trace, {"complete": False, "why": "timeout", "tool_uses": []})
        raise AgentRunError(f"CLI '{argv[0]}' did not respond within {timeout}s.")
    if trace:
        proc.stdout = _claude_stream(proc.stdout or "", trace, proc.returncode)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise _cli_failure(f"CLI '{argv[0]}' exit {proc.returncode}: {tail}",
                           (proc.stdout or "") + "\n" + (proc.stderr or ""))
    out = (proc.stdout or "").strip()
    if not out:
        raise _cli_failure(f"CLI '{argv[0]}' returned empty stdout.", proc.stderr or "")
    if backend == "claude" and not cmd_template:
        return _claude_json(out, meter)
    return out


def _api_post_child() -> int:
    """`agent_runner.py --api-post`: ONE HTTP POST read from stdin ({url, headers, body}), answer as
    JSON on stdout. Runs in its own process so the parent can kill it at any stage (DNS, TCP, TLS,
    response) — nothing is sent after the deadline (Codex F.11 R3/R4)."""
    import base64
    import http.client
    import ssl
    req_in = json.loads(sys.stdin.read())
    deadline = float(req_in["deadline"])               # wall clock, set by the parent
    u = urllib.parse.urlsplit(req_in["url"])
    left = deadline - time.time()
    if left <= 0:
        print(json.dumps({"error": "deadline passed before connecting", "late": True}))
        return 0
    if u.scheme == "https":
        conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=left, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=left)
    try:
        conn.connect()                                  # DNS + TCP + TLS first ...
        if time.time() >= deadline:                     # ... and nothing is SENT once the deadline passed
            print(json.dumps({"error": "deadline passed while connecting", "late": True}))
            return 0
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        conn.request("POST", path, body=base64.b64decode(req_in["body"]), headers=req_in["headers"])
        resp = conn.getresponse()
        status, headers, raw = resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    except (OSError, http.client.HTTPException) as e:
        print(json.dumps({"error": str(e)}))
        return 0
    finally:
        conn.close()
    print(json.dumps({"status": status, "headers": headers, "body": base64.b64encode(raw).decode("ascii")}))
    return 0


def _post_with_deadline(url: str, body: bytes, headers: dict, seconds: float) -> tuple:
    """POST with an OVERALL deadline that really stops it: the request runs in a child process that
    proc.run kills (whole tree) at the monotonic deadline — before or during DNS / connect / TLS /
    send / response. Returns (status, headers, body). The API key travels on stdin, never argv."""
    import base64
    payload = json.dumps({"url": url, "headers": headers, "body": base64.b64encode(body).decode("ascii"),
                          "deadline": time.time() + seconds})
    try:
        p = proc_mod.run([sys.executable, os.path.abspath(__file__), "--api-post"], input=payload,
                         timeout=seconds, env=agent_env())
    except subprocess.TimeoutExpired:
        raise AgentRunError(f"API turn exceeded its {seconds:.0f}s deadline (cancelled)")
    try:
        out = json.loads((p.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise AgentRunError(f"API worker failed: {(p.stderr or p.stdout or '')[-300:]}")
    if out.get("late"):
        raise AgentRunError(f"API turn exceeded its {seconds:.0f}s deadline ({out['error']}; nothing sent)")
    if out.get("error"):
        raise AgentRunError(f"network error calling Claude API: {out['error']}")
    return int(out["status"]), out.get("headers") or {}, base64.b64decode(out["body"])


def _run_api(prompt, system, model, max_tokens, timeout, meter=None) -> str:
    api_key = config.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise AgentRunError("backend 'api' needs ANTHROPIC_API_KEY; use --backend claude "
                            "(CLI subscription) or --backend dry-run.")
    base_url = config.get("ANTHROPIC_BASE_URL") or DEFAULT_BASE_URL
    payload = {"model": model or DEFAULT_API_MODEL, "max_tokens": max_tokens,
               "messages": [{"role": "user", "content": prompt}]}
    if system:
        payload["system"] = system
    headers = {"content-type": "application/json", "x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}
    status, rheaders, raw = _post_with_deadline(base_url.rstrip("/") + "/v1/messages",
                                                json.dumps(payload).encode("utf-8"), headers, float(timeout))
    if status >= 400:
        body = raw.decode("utf-8", "replace")[:400]
        hint = f" retry-after: {rheaders.get('retry-after')}" if rheaders.get("retry-after") else ""
        raise _cli_failure(f"Claude API HTTP {status}: {body}", f"HTTP {status} {body}{hint}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise AgentRunError(f"Claude API returned non-JSON: {raw[:200]!r}")
    if data.get("stop_reason") == "refusal":
        raise AgentRunError(f"model refusal: {data.get('stop_details')}")
    u = data.get("usage") or {}
    if meter is not None and u:
        meter.update({"tokens_in": int(u.get("input_tokens") or 0), "tokens_out": int(u.get("output_tokens") or 0),
                      "tokens_cache": int(u.get("cache_creation_input_tokens") or 0)
                      + int(u.get("cache_read_input_tokens") or 0)})
    parts = [b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"]
    return "\n".join(p for p in parts if p).strip()


class AgentBudgetError(AgentRunError):
    """This task's agent budget is spent (kind "budget": a human decides). Daily cap / exhausted usage
    raise AgentQuotaError instead (pause until the reset)."""


def _effective_model(backend: str, model: str, cmd_template: str) -> str:
    if backend == "api":
        return model or DEFAULT_API_MODEL
    if cmd_template or backend not in CLI_PRESETS:
        return model or ""
    return model or CLI_PRESETS[backend]["default_model"] or ""


def _charged_turn(backend, model, role, timeout, notes, fn, account=""):
    """Every REAL agent turn goes through here (Codex F.11 #1/#2/#7): the claude model follows the
    usage tier, the turn is reserved atomically against the daily cap / the task's budget BEFORE it
    starts (worst case = its timeout), then settled to the real duration. The task comes from
    TOOLKIT_TASK_ID (set by the workflow engine for every subprocess); none = daily cap only."""
    from agent_skill_toolkit.core import store as store_mod
    tier = usage_tier()
    if backend == "claude" and model:
        down = usage_mod.model_for(role, model, tier)
        if down != model:
            if notes is not None:
                notes.append({"model": f"{model} -> {down} ({tier})"})
            model = down
    task_id, step = os.environ.get("TOOLKIT_TASK_ID", ""), os.environ.get("TOOLKIT_STEP", "")
    with store_mod.Store() as st:
        try:
            res = usage_mod.reserve(st, task_id, step, backend, model, timeout, account=account or "")
        except usage_mod.BudgetSpent as b:
            if b.kind == "quota":
                raise AgentQuotaError(str(b), {"kind": "quota", "resume_at": b.resume_at,
                                               "retry_other_backend": False})
            raise AgentBudgetError(str(b), {"kind": "budget", "retry_other_backend": False})
    t0, meter = time.time(), {}
    try:
        return fn(model, float(res["timeout"]), meter)    # fractional, never rounded up
    finally:
        try:
            with store_mod.Store() as st:
                usage_mod.settle(st, res["row"], round(time.time() - t0, 1), meter)
        except Exception:  # noqa: BLE001 — accounting failure keeps the worst case, never hides output
            pass


def run_turn(prompt: str, *, system: str = None, backend: str = "claude",
             model: str = None, cmd_template: str = None, prompt_via: str = None,
             timeout: int = CLI_TIMEOUT, max_tokens: int = DEFAULT_MAX_TOKENS,
             dry_run_text: str = None, cwd: str = None, env_extra: dict = None,
             role: str = "", notes: list = None, read_only: bool = False, account: str = "") -> str:
    """Run one headless agent turn; return raw stdout text. Raises AgentRunError.

    `dry_run_text` (or backend='dry-run') short-circuits to a canned response so
    callers and their tests can exercise the parsing path without a real agent.
    `cwd` runs the CLI agent inside that directory — required when the agent must
    EDIT files there (e.g. fix_loop repairing code in a project clone).
    """
    if backend == "dry-run" or dry_run_text is not None:
        if dry_run_text is None:
            raise AgentRunError("backend 'dry-run' requires dry_run_text.")
        return dry_run_text
    if read_only and (cmd_template or backend not in ("claude", "codex", "api")):
        # refused BEFORE any budget is reserved; run_role moves on to the next candidate
        raise AgentRunError(f"backend {backend!r} has no enforceable read-only mode",
                            {"retry_other_backend": True})
    eff = _effective_model(backend, model, cmd_template)
    if backend == "api":
        return _charged_turn(backend, eff, role, timeout, notes,
                             lambda m, t, mt: _run_api(prompt, system, m, max_tokens, t, meter=mt), account)
    return _charged_turn(backend, eff, role, timeout, notes,
                         lambda m, t, mt: _run_cli(prompt, system, backend, m, cmd_template, prompt_via, t,
                                                   cwd=cwd, env_extra=env_extra, read_only=read_only, meter=mt),
                         account)


# --------------------------------------------------------------------------- role routing

def _agents_config() -> dict:
    work = os.environ.get("WORK_DIR") or os.path.join(os.path.dirname(_SKILLS.rstrip(os.sep)), "..", "work")
    for path in (os.path.join(work, "agents.json"), os.path.join(_HERE, "agents.sample.json")):
        try:
            with open(os.path.normpath(path), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return {}


def parse_candidate(spec: str) -> dict:
    """'codex:gpt-5.x@main' -> {backend, model, account}; model/account optional."""
    head, _, account = spec.partition("@")
    backend, _, model = head.partition(":")
    return {"backend": backend.strip(), "model": model.strip() or None,
            "account": account.strip() or None, "spec": spec}


def _account_env(cfg: dict, backend: str, account: str) -> dict:
    """`env` = literal values; `env_files` = {VAR: path} read at run time, so a secret (e.g. the
    long-lived `claude setup-token` token as CLAUDE_CODE_OAUTH_TOKEN) stays in work/secrets/ and never
    sits in agents.json. Path: `work:secrets/x.token` (relative to WORK_DIR), `~` or absolute.
    An unreadable file is skipped (the account then falls back to its CLAUDE_CONFIG_DIR login)."""
    acct = ((cfg.get("accounts") or {}).get(backend) or {}).get(account or "") or {}
    env = {k: os.path.expanduser(str(v)) for k, v in (acct.get("env") or {}).items()}
    for k, ref in (acct.get("env_files") or {}).items():
        ref = str(ref)
        path = os.path.join(paths.work_dir(), ref[len("work:"):]) if ref.startswith("work:") \
            else os.path.expanduser(ref)
        try:
            with open(path, encoding="utf-8") as f:
                val = f.read().strip()
        except OSError:
            continue
        if val:
            env[k] = val
    return env


SLOT_STALE_S = CLI_TIMEOUT * 3            # a slot file older than this is a crashed run (reclaimed)


def slots_dir() -> str:
    return os.path.normpath(os.path.join(os.path.dirname(_SKILLS.rstrip(os.sep)), "..", "temp", "agent_slots"))


class _Slot:
    """Cross-process slot for one account (O_EXCL lock files) — caps parallel sessions."""

    def __init__(self, key: str, limit: int, info: dict = None):
        self.key, self.limit, self.path, self.info = key, max(1, limit), None, info or {}

    def __enter__(self):
        d = slots_dir()
        os.makedirs(d, exist_ok=True)
        for i in range(self.limit):
            p = os.path.join(d, f"{self.key.replace('/', '_')}.{i}.lock")
            try:
                if os.path.exists(p) and time.time() - os.path.getmtime(p) > SLOT_STALE_S:
                    os.remove(p)                      # stale slot from a crashed run
                fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                # what this slot is doing, for `accounts.py` (who runs what right now)
                os.write(fd, json.dumps({"pid": os.getpid(), "started": time.time(), **self.info}).encode())
                os.close(fd)
                self.path = p
                return self
            except FileExistsError:
                continue
        return None

    def __exit__(self, *exc):
        if self.path:
            # a reader (accounts.py) may hold the file open for a moment; Windows then refuses the
            # delete — retry briefly instead of leaking the slot until it goes stale (Codex accounts #1)
            for i in range(10):
                try:
                    os.remove(self.path)
                    return
                except FileNotFoundError:
                    return
                except OSError:
                    time.sleep(0.05 * (i + 1))


def _auth_bad_path(key: str) -> str:
    return os.path.join(slots_dir(), "auth_bad", key.replace("/", "_") + ".json")


def auth_cooldown_s() -> int:
    """How long an account whose login failed is tried LAST (AGENT_AUTH_COOLDOWN_MIN, default 60)."""
    try:
        return max(0, int(config.get("AGENT_AUTH_COOLDOWN_MIN", "60") or 60)) * 60
    except ValueError:
        return 3600


def auth_bad(key: str, fingerprint: str = None) -> dict:
    """{"at", "message"} while the account's last login failure is inside the cooldown AND nothing about
    its login changed since (`fingerprint`, see auth_fingerprint: a re-login / new token clears it at
    once), else {}."""
    try:
        with open(_auth_bad_path(key), encoding="utf-8") as f:
            info = json.load(f)
        if fingerprint and info.get("fp") != fingerprint:
            return {}                                       # logged in again / token added since (or an old mark)
        return info if time.time() - float(info.get("at") or 0) < auth_cooldown_s() else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def mark_auth_bad(key: str, message: str = "", fingerprint: str = None) -> None:
    try:
        p = _auth_bad_path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "message": message[:300], "fp": fingerprint}, f, ensure_ascii=False)
    except OSError:
        pass


_OWN_AUTH = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY")


def _auth_env(env_extra: dict) -> dict:
    """The auth-relevant variables the agent subprocess will see (agent_env keeps _OWN_AUTH)."""
    keys = _OWN_AUTH + ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HOME", "USERPROFILE")
    env = {k: os.environ[k] for k in keys if os.environ.get(k)}
    env.update({k: v for k, v in (env_extra or {}).items() if k in keys})
    return env


def auth_fingerprint(backend: str, env_extra: dict) -> str:
    """Hash of what a re-login changes: the agent's own token (hashed) and its credentials file
    (path, mtime, size). Never contains a secret."""
    import hashlib
    env = _auth_env(env_extra)
    parts = [f"{k}={hashlib.sha256(env[k].encode('utf-8')).hexdigest()[:16]}" for k in _OWN_AUTH if env.get(k)]
    if backend == "claude":
        p = os.path.join(CU.config_dir(env), ".credentials.json")
    elif backend == "codex":
        p = os.path.join(os.path.expanduser(env.get("CODEX_HOME") or "~/.codex"), "auth.json")
    else:
        p = None
    if p:
        try:
            st = os.stat(p)
            parts.append(f"{p}|{st.st_mtime_ns}|{st.st_size}")
        except OSError:
            parts.append(f"{p}|none")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def login_ended(backend: str, env_extra: dict) -> str:
    """'' or why this account can not run WITHOUT spawning it: a claude account with no token of its own
    whose credentials file exists but holds no access token — the CLI blanks it when a login reaches its
    time limit (seen on all 6 Orca accounts 2026-11-15). A missing file is NOT a verdict (macOS keeps
    the login in the Keychain)."""
    if backend != "claude":
        return ""
    env = _auth_env(env_extra)
    if env.get("CLAUDE_CODE_OAUTH_TOKEN") or env.get("ANTHROPIC_API_KEY"):
        return ""
    if CU.read_access(CU.config_dir(env)).get("error") == "no_token":
        return "login ended: credentials hold no token (log in again, or: claude_token setup <account>)"
    return ""


def account_dead(cfg: dict, backend: str, account: str) -> str:
    """'' when this account can run, else why not (dead login inside the cooldown / blanked credentials)."""
    key = f"{backend}@{account or 'default'}"
    env_extra = _account_env(cfg, backend, account)
    bad = auth_bad(key, auth_fingerprint(backend, env_extra))
    return str(bad.get("message") or "login failed") if bad else login_ended(backend, env_extra)


def active_accounts(cfg: dict, backend: str) -> list:
    """Names of this backend's accounts (agents.json) that can run right now."""
    return [n for n in ((cfg.get("accounts") or {}).get(backend) or {}) if not account_dead(cfg, backend, n)]


def account_limit(cfg: dict, backend: str, account: str) -> int:
    """Parallel sessions allowed on ONE account. `"parallel": {"claude": 10}` in agents.json = 10 sessions
    in total for that backend, split evenly over its LIVE accounts (2 live -> 5 each; a re-login spreads
    them again). Without it: limits.<backend@account>.max_parallel (default 99), as before."""
    import math
    total = (cfg.get("parallel") or {}).get(backend)
    if isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0:
        return max(1, math.ceil(total / max(1, len(active_accounts(cfg, backend)))))
    key = f"{backend}@{account or 'default'}"
    return int(((cfg.get("limits") or {}).get(key) or {}).get("max_parallel", 99))


def _limited_path(key: str) -> str:
    return os.path.join(slots_dir(), "limited", key.replace("/", "_").replace(":", "_") + ".json")


def limited_until(key: str) -> float:
    """Epoch until which this account+model is known to be usage/rate limited, else 0."""
    try:
        with open(_limited_path(key), encoding="utf-8") as f:
            until = float(json.load(f).get("until") or 0)
        return until if until > time.time() else 0.0
    except (OSError, ValueError, TypeError, AttributeError):
        return 0.0


def mark_limited(key: str, until: float, limit: str = "") -> None:
    try:
        p = _limited_path(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "until": float(until), "limit": limit}, f)
    except (OSError, ValueError, TypeError):
        pass


def clear_limited(key: str) -> None:
    try:
        os.remove(_limited_path(key))
    except OSError:
        pass


def clear_auth_bad(key: str) -> None:
    try:
        os.remove(_auth_bad_path(key))
    except OSError:
        pass


def usage_tier() -> str:
    """Current throttling tier (F.11): TOOLKIT_USAGE_TIER overrides; else the level reported to the
    store (stale / missing / unreadable store = normal — throttling never blocks an agent turn)."""
    forced = os.environ.get("TOOLKIT_USAGE_TIER", "").strip().lower()
    if forced in ("normal", "save", "critical"):
        return forced
    try:
        from agent_skill_toolkit.core import store as store_mod
        if not os.path.exists(store_mod.default_path()):
            return "normal"
        with store_mod.Store() as st:
            return usage_mod.level(st)["tier"]
    except Exception:  # noqa: BLE001
        return "normal"


def _balanced(specs: list, cfg: dict) -> list:
    """Candidates re-ordered so the account with the most usage LEFT goes first inside each model group
    (F.22) — the written order used to send every turn to the first account until it ran dry. Readings:
    the shared cache (accounts.py writes it on every read, e.g. each dashboard refresh); stale -> read
    once now (parallel, bounded). ACCOUNT_BALANCE=0 keeps the written order; any failure keeps it too."""
    if (config.get("ACCOUNT_BALANCE", "1") or "1").strip().lower() in ("0", "false", "no", "off"):
        return specs
    try:
        from agent_skill_toolkit.workflows.execution import accounts as acct_mod
        import accounts as acct_tool                       # auto-dev/tools/accounts.py (same dir)
        ids = acct_tool.account_ids(cfg)
        usage = acct_mod.load_usage(acct_tool.usage_cache_path(), ids=ids)
        if usage is None:
            # wait the whole request deadline: a reading that arrives late must not be cached as a miss (R1 #2)
            acct_tool.read_api_usage(cfg, wait_s=acct_tool.API_WAIT_S)     # also refreshes the cache
            usage = acct_mod.load_usage(acct_tool.usage_cache_path(), ids=ids) or {}
        try:
            min_left = float(config.get("ACCOUNT_MIN_LEFT_PCT", "10") or 10)
        except ValueError:
            min_left = 10.0
        return acct_mod.order_by_load(specs, usage, acct_tool.runs_today_by_account(), min_left)
    except Exception:  # noqa: BLE001 — balancing is an optimisation; never block a turn on it
        return specs


def run_role(prompt: str, role: str, *, system: str = None, cwd: str = None,
             timeout: int = CLI_TIMEOUT, avoid: tuple = (), read_only: bool = False) -> dict:
    """Run one turn for `role` using the first usable candidate. Returns
    {"text", "used": spec, "tried": [...]}; raises AgentRunError if all fail."""
    cfg = _agents_config()
    roles = cfg.get("roles") or {}
    specs = roles.get(role) or roles.get("default") or ["claude"]
    if isinstance(specs, str):
        specs = [specs]
    specs = _balanced(specs, cfg)

    def _key(spec):
        c = parse_candidate(spec)
        return f"{c['backend']}@{c['account'] or 'default'}"
    # Known-dead accounts are SKIPPED without spawning them (2026-11-24: 6 ended logins were spawned on
    # every turn, 12 specs per review, before the one working account): a login that failed inside the
    # cooldown with nothing changed since (auth_fingerprint), a credentials file the CLI blanked
    # (login_ended), an account+model whose usage limit has not reset yet (limited_until). A re-login
    # or a new token changes the fingerprint, so it is tried again at once.
    tried = []
    for spec in specs:
        c = parse_candidate(spec)
        if c["backend"] in avoid:
            tried.append({"spec": spec, "skipped": "avoided"})
            continue
        key = _key(spec)
        env_extra = _account_env(cfg, c["backend"], c["account"])
        lim_key = f"{key}:{c['model'] or ''}"           # opus can be limited while sonnet still runs
        until = limited_until(lim_key)
        if until:
            tried.append({"spec": spec, "skipped": "limited", "kind": "quota", "resume_at": until})
            continue
        fp = auth_fingerprint(c["backend"], env_extra)
        bad = auth_bad(key, fp)
        if not bad:
            ended = login_ended(c["backend"], env_extra)
            if ended:
                mark_auth_bad(key, ended, fp)
                bad = {"message": ended}
        if bad:
            tried.append({"spec": spec, "skipped": "login failed", "kind": "auth",
                          "error": str(bad.get("message") or "")[:120]})
            continue
        limit = account_limit(cfg, c["backend"], c["account"])
        slot = _Slot(key, limit, {"spec": spec, "role": role, "task_id": os.environ.get("TOOLKIT_TASK_ID", ""),
                                  "step": os.environ.get("TOOLKIT_STEP", "")})
        if slot.__enter__() is None:
            tried.append({"spec": spec, "skipped": "no free slot"})
            continue
        try:
            text = run_turn(prompt, system=system, backend=c["backend"], model=c["model"],
                            timeout=timeout, cwd=cwd, role=role, notes=tried, read_only=read_only,
                            env_extra=env_extra, account=c["account"] or "")
            clear_auth_bad(key)
            clear_limited(lim_key)
            return {"text": text, "used": spec, "tried": tried}
        except AgentRunError as e:
            msg = str(e)
            c = e.classification
            if c.get("kind") == "auth":
                mark_auth_bad(key, msg, fp)
            elif c.get("kind") == "quota" and c.get("limit") in ("usage_limit", "rate_limit") and c.get("resume_at"):
                mark_limited(lim_key, c["resume_at"], c["limit"])     # "overloaded" is provider-wide: not this account
            tried.append({"spec": spec, "error": msg[:200], "kind": c.get("kind"),
                          "resume_at": c.get("resume_at")})
            if not c.get("retry_other_backend"):
                # keep the subtype: a quota stays QuotaExceeded (pause), a budget stays a budget error
                raise e.__class__(f"{spec}: {msg}", c) from e
        finally:
            slot.__exit__()
    quotas = [t["resume_at"] for t in tried if t.get("kind") == "quota" and t.get("resume_at")]
    busy = [t for t in tried if t.get("skipped") == "no free slot"]
    if quotas:                       # every candidate is limited: pause until the EARLIEST reset
        resume = min(quotas + ([time.time() + BUSY_RETRY_S] if busy else []))   # or until a busy slot frees
        raise AgentQuotaError(f"all candidates for role '{role}' are rate/usage limited: {tried}",
                              {"kind": "quota", "resume_at": resume, "retry_other_backend": False})
    ran = [t for t in tried if t.get("kind")]
    if busy and all(t["kind"] in ("auth", "quota") for t in ran):
        # a working account is only BUSY (all its slots taken): wait for a slot, never block on "log in again"
        raise AgentQuotaError(f"every usable candidate for role '{role}' is busy (no free slot): {tried}",
                              {"kind": "quota", "limit": "busy", "resume_at": time.time() + BUSY_RETRY_S,
                               "retry_other_backend": False})
    if ran and all(t["kind"] == "auth" for t in ran):   # every account that ran is logged out: a human re-logs
        raise AgentRunError(f"every candidate for role '{role}' failed to authenticate (log in again): {tried}",
                            {"kind": "auth", "resume_at": None, "retry_other_backend": False})
    raise AgentRunError(f"no candidate could run role '{role}': {tried}")


def main() -> int:
    if sys.argv[1:] == ["--api-post"]:
        return _api_post_child()
    ap = argparse.ArgumentParser(description="Run one headless agent turn, print raw text.")
    ap.add_argument("--prompt", default=None, help="prompt text (else read from stdin)")
    ap.add_argument("--system", default=None)
    ap.add_argument("--backend", default="claude",
                    choices=["claude", "codex", "cursor", "agy", "custom", "api", "dry-run"])
    ap.add_argument("--role", default=None, help="route via work/agents.json roles")
    ap.add_argument("--avoid", default="", help="comma list of backends to skip (with --role)")
    ap.add_argument("--cmd-template", default=None, help="for --backend custom; may contain {model}")
    ap.add_argument("--prompt-via", default=None, choices=[None, "stdin", "arg"])
    ap.add_argument("--model", default=config.get("ANTHROPIC_MODEL") or None)
    ap.add_argument("--timeout", type=int, default=CLI_TIMEOUT)
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    ap.add_argument("--dry-run-text", default=None)
    ap.add_argument("--cwd", default=None, help="run the agent inside this directory")
    ap.add_argument("--read-only", action="store_true",
                    help="enforce a read-only agent (claude: tools denied; codex: -s read-only; others refused)")
    args = ap.parse_args()

    prompt = args.prompt if args.prompt is not None else sys.stdin.read()
    backend = "custom" if args.cmd_template else args.backend

    def _err(e: AgentRunError) -> int:
        c = e.classification or {}
        # kind/resume_at let a calling workflow PAUSE on a provider limit instead of failing
        print(json.dumps({"error": True, "message": str(e), "kind": c.get("kind"),
                          "resume_at": c.get("resume_at")}, ensure_ascii=False))
        return 1
    if args.role:
        try:
            res = run_role(prompt, args.role, system=args.system, timeout=args.timeout, cwd=args.cwd,
                           avoid=tuple(x for x in args.avoid.split(",") if x), read_only=args.read_only)
        except AgentRunError as e:
            return _err(e)
        print(json.dumps({"used": res["used"], "tried": res["tried"]}, ensure_ascii=False), file=sys.stderr)
        sys.stdout.write(res["text"].rstrip("\n") + "\n")
        return 0
    try:
        out = run_turn(prompt, system=args.system, backend=backend, model=args.model,
                       cmd_template=args.cmd_template, prompt_via=args.prompt_via,
                       timeout=args.timeout, max_tokens=args.max_tokens,
                       dry_run_text=args.dry_run_text, cwd=args.cwd, read_only=args.read_only)
    except AgentRunError as e:
        return _err(e)
    sys.stdout.write(out)
    if not out.endswith("\n"):
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
