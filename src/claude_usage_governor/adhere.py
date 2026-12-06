"""The adherence kernel: one hook script that routes every Claude Code event to the rules of the repository it touches.

Four layers, each doing only what the one above allows:

    L0 kernel     this file, wired once in ~/.claude/settings.json: finds the repository a path or command belongs to, loads its
                  contract, runs its gates, prints one line saying what ran and what it decided, keeps a decision log, and reads
                  plan headroom (the usage governor in cli.py)
    L1 contract   <repo>/.claude/contract.toml: which checks the repository runs at which gate, its light and heavy test tiers,
                  its landing branches, the paths only the owner may change. Declarations only.
    L2 checks     the repository's own scripts, run unchanged: they read the hook event on stdin and answer as Claude Code hooks
                  do (exit 2 with a reason on stderr, or a JSON decision on stdout)
    L3 evidence   a test run recognised by its contract's pattern records pass or fail against the exact state of the files
                  (the working tree's hash); gates read the record, never a claim

Gates, at moments that happen anyway:

    edit     PreToolUse/PostToolUse on Write|Edit|NotebookEdit: the contract's edit checks. A fault of a check lets the edit
             through (a broken check must never strand work) and says so.
    commit   PreToolUse on Bash `git commit`, and the repository's own pre-commit hook: the commit checks, plus a passing
             light record for this tree. Fails CLOSED: a check that breaks blocks the commit.
    land     `git push` / `git merge` onto a landing branch, and the pre-push hook: the land checks, plus a passing heavy
             record. Fails closed.
    stop     the end of a turn: the stop checks of each repository the session touched; refinement suggestions.
    prompt   a message from the owner: the prompt checks of each repository touched.

Hard stops nothing in a session can waive: no `--no-verify`, no `core.hooksPath` or `-c` hook override, no clearing CLAUDECODE;
an edit to a protected path (a contract, the hook settings, a path a contract protects) goes to the owner's permission prompt.
The git hooks enforce only when CLAUDECODE=1 (set by Claude Code in its shells), so the owner's own commits pass untouched.

When the session was started inside the repository, Claude Code already runs that repository's project hooks, so the kernel
does not run its checks a second time; the evidence, landing and bypass gates are the kernel's own and always run.

Standard library only (tomllib: Python 3.11+; without it no contract is read and every gate stays open).
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10
    tomllib = None

HOME = Path(os.environ.get("CLAUDE_ADHERE_HOME", Path.home() / ".claude" / "adhere"))
LOG = HOME / "log.jsonl"
CONTRACT = Path(".claude") / "contract.toml"
REPOS = Path(os.environ.get("CLAUDE_ADHERE_REPOS", Path.home() / "github"))     # where repositories live: one without a contract is asked for one
GLOBAL_PROTECT = [str(Path.home() / ".claude" / "settings.json")]
EDITS = ("Write", "Edit", "NotebookEdit", "MultiEdit")
CHECK_TIMEOUT = 120
BANDS = ((50, "fan out freely"), (25, "halve the fan-out"), (10, "one agent at a time"), (0, "no subagents"))

# Each matches a use in a command, not a mention in text (a heredoc or a message that names the flag is not a bypass).
BYPASS = [
    (re.compile(r"\bgit\b[^|;&\n]*\s--no-verify\b"), "--no-verify skips the repository's gates"),
    (re.compile(r"\bgit\b[^|;&\n]*\bcommit\b(?:\s+-[a-zA-Z]+)*\s+-[a-zA-Z]*n\b"), "commit -n skips the repository's gates"),
    (re.compile(r"\bgit\b[^|;&\n]*\bconfig\b(?![^|;&\n]*--(get|list)\b)[^|;&\n]*\bcore\.hooksPath\b", re.I),
     "changing core.hooksPath moves the gates away"),
    (re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?-c\s+\S*hook", re.I), "a -c override of the hooks moves the gates away"),
    (re.compile(r"(?:^|[;&|(]\s*)(?:export\s+)?CLAUDECODE=|\benv\b[^|;&\n]*-u\s*CLAUDECODE\b|\bunset\s+CLAUDECODE\b"
                r"|\$env:CLAUDECODE\s*=|Remove-Item\s+env:\\?CLAUDECODE", re.I),
     "clearing CLAUDECODE switches the git hooks off"),
]


# --------------------------------------------------------------------------- repositories and contracts


def repo_root(path: str | Path) -> Path | None:
    p = Path(path)
    p = p if p.is_dir() else p.parent
    try:
        p = p.resolve()
    except OSError:
        return None
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return None


KEYS = {"": {"repo", "mode", "tiers", "protect"}, "repo": {"name", "land"},
        "mode": {"name", "edit_pre", "edit_post", "commit", "land", "stop", "prompt"},
        "tier": {"run", "match", "pass", "fail", "due", "when", "needs"}}


def problems(c: dict) -> list[str]:
    """Keys the kernel does not know: a misspelling, or a key written after a [table] header that it then belongs to."""
    out = [f"'{k}'" for k in c if k not in KEYS[""]]
    out += [f"repo.{k}" for k in (c.get("repo") or {}) if k not in KEYS["repo"]]
    out += [f"mode.{k}" for m in c.get("mode", []) for k in m if k not in KEYS["mode"]]
    out += [f"tiers.{n}.{k}" for n, t in (c.get("tiers") or {}).items() for k in t if k not in KEYS["tier"]]
    return out


def load_contract(root: Path | None) -> dict[str, Any] | None:
    if root is None or tomllib is None:
        return None
    f = root / CONTRACT
    try:
        c = tomllib.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
    except (OSError, ValueError):
        return {"broken": "it does not parse"}
    bad = problems(c) if c is not None else []
    return {"broken": "unknown keys " + ", ".join(bad)} if bad else c


def own_project(root: Path) -> bool:
    """The session was started in this repository, so its project hooks already run."""
    proj = os.environ.get("CLAUDE_PROJECT_DIR")
    if not proj:
        return False
    try:
        return Path(proj).resolve() == root.resolve() and (root / ".claude" / "settings.json").is_file()
    except OSError:
        return False


def protected(path: str, root: Path | None, contract: dict | None) -> bool:
    norm = os.path.normcase(os.path.abspath(path))
    if any(norm == os.path.normcase(os.path.abspath(g)) for g in GLOBAL_PROTECT):
        return True
    if root is None:
        return False
    try:
        rel = Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return False
    pats = [CONTRACT.as_posix()] + list((contract or {}).get("protect", []))
    return any(fnmatch.fnmatch(rel, p) for p in pats)


def modes(contract: dict | None, gate: str) -> list[tuple[str, str]]:
    return [(m.get("name", "?"), m[gate]) for m in (contract or {}).get("mode", []) if m.get(gate)]


# --------------------------------------------------------------------------- running a repository's checks


def run_check(root: Path, command: str, payload: dict, timeout: int = CHECK_TIMEOUT) -> tuple[str, str, dict | None]:
    """('ok' | 'deny' | 'fault', reason, the check's JSON answer if any)."""
    args = shlex.split(command, posix=True)
    if args and args[0] in ("python", "python3", "py"):
        args[0] = sys.executable
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(root))
    try:
        r = subprocess.run(args, input=json.dumps(payload), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", cwd=root, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "fault", f"timed out after {timeout} s", None
    except OSError as exc:
        return "fault", f"could not run ({exc.__class__.__name__})", None
    answer = None
    out = r.stdout.strip()
    if out:
        try:
            answer = json.loads(out.splitlines()[-1])
        except ValueError:
            answer = None
    hso = (answer or {}).get("hookSpecificOutput") or {}
    if r.returncode == 2:
        return "deny", r.stderr.strip() or "refused", answer
    if hso.get("permissionDecision") == "deny" or (answer or {}).get("decision") == "block":
        return "deny", hso.get("permissionDecisionReason") or answer.get("reason") or "refused", answer
    if r.returncode != 0:
        return "fault", f"exit {r.returncode}: {r.stderr.strip()[-300:]}", answer
    return "ok", "", answer


# --------------------------------------------------------------------------- evidence (L3)


def tree_hash(root: Path, when: list[str] | None = None) -> str | None:
    """A hash of the working tree as it stands (tracked and untracked files, ignored ones left out). Nothing is written: no
    index, no object (an untracked file's content never lands in the object store). With `when` (a tier's path patterns) only
    the files a tier covers count, so a change elsewhere leaves its record standing."""
    try:
        listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "-co", "--exclude-standard"], capture_output=True,
                                text=True, timeout=60, check=True).stdout.split("\0")
        files = sorted({f for f in listed if f and (root / f).is_file()
                        and (not when or any(fnmatch.fnmatch(f, p) for p in when))})
        hashes = subprocess.run(["git", "-C", str(root), "hash-object", "--stdin-paths"], input="\n".join(files),
                                capture_output=True, text=True, timeout=120, check=True).stdout.split() if files else []
        return hashlib.sha1("\n".join(f"{h} {f}" for h, f in zip(hashes, files)).encode()).hexdigest()
    except (OSError, subprocess.SubprocessError):
        return None


def evidence_path(root: Path) -> Path:
    common = subprocess.run(["git", "-C", str(root), "rev-parse", "--git-common-dir"], capture_output=True, text=True,
                            timeout=20).stdout.strip()
    common_p = Path(common) if os.path.isabs(common) else root / common
    return common_p / "adhere" / "evidence.jsonl"


def changed(root: Path) -> list[str]:
    """Every file that differs from HEAD (staged or not, new or not)."""
    out = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=all"], capture_output=True,
                         text=True, timeout=30).stdout
    return [line[3:].split(" -> ")[-1].strip().strip('"') for line in out.splitlines() if line[3:].strip()]


def covers(contract: dict, tier: str, files: list[str]) -> bool:
    """A tier is due only when the change touches what it covers (its `when` patterns; none: everything)."""
    when = contract["tiers"][tier].get("when")
    return not when or any(fnmatch.fnmatch(f, p) for f in files for p in when)


def record(root: Path, tier: str, passed: bool, when: list[str] | None = None) -> str | None:
    tree = tree_hash(root, when)
    if not tree:
        return None
    p = evidence_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": round(time.time(), 1), "tier": tier, "tree": tree, "pass": passed}) + "\n")
    return tree


def has_pass(root: Path, tier: str, tree: str | None) -> bool:
    if not tree:
        return False
    try:
        lines = evidence_path(root).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("tier") == tier and e.get("tree") == tree:
            return bool(e.get("pass"))       # the latest run on this tree decides
    return False


def tier_of(contract: dict | None, command: str) -> str | None:
    for name, t in ((contract or {}).get("tiers") or {}).items():
        if t.get("match") and re.search(t["match"], command):
            return name
    return None


def due(contract: dict | None, gate: str) -> list[str]:
    return [n for n, t in ((contract or {}).get("tiers") or {}).items() if t.get("due") == gate]


# --------------------------------------------------------------------------- the log and refinement


def log(session: str, **entry: Any) -> None:
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 1), "session": session, **entry}) + "\n")
    except OSError:
        pass


def session_entries(session: str) -> list[dict]:
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-5000:]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("session") == session:
            out.append(e)
    return out


def key(reason: str) -> str:
    return hashlib.sha1(re.sub(r"\d+", "#", reason)[:200].encode()).hexdigest()[:10]


def refinements(session: str) -> list[str]:
    """Patterns in this session's decisions that suggest a rule or a contract should change: proposals for the owner only."""
    entries = session_entries(session)
    told = {e.get("text") for e in entries if e.get("gate") == "refine"}
    out, counts = [], {}
    for e in entries:
        if e.get("decision") == "deny":
            k = (e.get("repo"), e.get("mode"), e.get("key"))
            counts[k] = counts.get(k, 0) + 1
    for (repo, mode, _), n in counts.items():
        if n >= 3:
            out.append(f"{Path(repo or '?').name} · {mode} refused the same thing {n} times: is the rule right, or its message unclear?")
    for e in entries:
        if e.get("contract") is False and e.get("repo"):
            r = Path(e["repo"])
            try:
                r.resolve().relative_to(REPOS.resolve())
            except (OSError, ValueError):
                continue
            out.append(f"{r.name} has no contract: declare its light and heavy tests in {CONTRACT.as_posix()}")
    fresh = [t for t in dict.fromkeys(out) if t not in told]
    for t in fresh:
        log(session, gate="refine", text=t)
    return fresh


# --------------------------------------------------------------------------- usage (the governor's reading)


def usage(tool: str) -> tuple[str | None, str | None]:
    """(a one-line reading, a decision if the headroom refuses this tool). A fan-out tool reads live (cached); anything else reads
    the cache only, never the network."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from claude_usage_governor import cli
        config = cli.load_config()
        fanout = tool in config["fanout_tools"]
        if fanout:
            u = cli.get_usage(int(config["cache_seconds"]), max_stale_seconds=float(config["max_stale_seconds"]),
                              backoff_seconds=float(config["failure_backoff_seconds"]))
        else:
            u = cli._read_cache()
            if not u or time.time() - float(u["fetched_at"]) > float(config["max_stale_seconds"]):
                return None, None
        watched = [w for w in cli.extract_windows(u["data"]) if w["kind"] in config["watch_kinds"]]
    except Exception:
        return None, None
    if not watched:
        return None, None
    w = min(watched, key=lambda w: w["remaining"])
    left = float(w["remaining"])
    band = next(b for floor, b in BANDS if left >= floor)
    line = f"{w['title']} {left:.0f}% left ({band})"
    if left <= float(config["hard_floor_pct"]):
        return line, f"Plan headroom is {left:.0f}% on {w['title']}: stop starting new work and report to the owner."
    if fanout and left < 10:
        return line, f"Plan headroom is {left:.0f}% on {w['title']}: no subagents in this band; do the smallest safe unit inline."
    return line, None


# --------------------------------------------------------------------------- git commands


def git_where(command: str, cwd: str) -> str:
    m = re.search(r"\bgit\s+-C\s+(\"[^\"]+\"|'[^']+'|\S+)", command) or re.search(r"(?:^|&&|;)\s*cd\s+(\"[^\"]+\"|'[^']+'|\S+)", command)
    where = m.group(1).strip("\"'") if m else cwd
    return re.sub(r"^/([a-zA-Z])/", lambda m: m.group(1).upper() + ":/", where)


def branch(root: Path) -> str:
    return subprocess.run(["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True,
                          timeout=20).stdout.strip()


def is_commit(command: str) -> bool:
    return re.search(r"\bgit\b[^|;&]*\bcommit\b", command) is not None


def lands(command: str, root: Path, contract: dict) -> bool:
    targets = list(((contract.get("repo") or {}).get("land")) or [])
    if not targets:
        return False
    if re.search(r"\bgit\b[^|;&]*\bmerge\b", command) and branch(root) in targets:
        return True
    push = re.search(r"\bgit\b[^|;&]*\bpush\b([^|;&]*)", command)
    if push:
        words = push.group(1).split()
        named = [w.split(":")[-1] for w in words if not w.startswith("-")][1:]   # after the remote
        return any(t in named for t in targets) or (not named and branch(root) in targets)
    return False


# --------------------------------------------------------------------------- the gates


def gate_commit(root: Path, contract: dict, payload: dict, delegate: bool) -> tuple[list[str], list[str]]:
    """(what passed, what refuses). Fails closed."""
    passed, refused = [], []
    if delegate:
        for name, cmd in modes(contract, "commit"):
            verdict, reason, _ = run_check(root, cmd, payload)
            (passed if verdict == "ok" else refused).append(name if verdict == "ok" else f"{name}: {reason or verdict}")
    files = changed(root)
    for tier in due(contract, "commit"):
        t = contract["tiers"][tier]
        if not covers(contract, tier, files):
            passed.append(f"{tier} not due")
        elif has_pass(root, tier, tree_hash(root, t.get("when"))):
            passed.append(f"{tier} ok")
        else:
            refused.append(f"no passing {tier} run for this tree: run `{t.get('run', t.get('match'))}` and commit what it passed")
    return passed, refused


def gate_land(root: Path, contract: dict, payload: dict) -> tuple[list[str], list[str]]:
    passed, refused = [], []
    for name, cmd in modes(contract, "land"):
        verdict, reason, _ = run_check(root, cmd, payload, timeout=600)
        (passed if verdict == "ok" else refused).append(name if verdict == "ok" else f"{name}: {reason or verdict}")
    for tier in due(contract, "land"):
        t = contract["tiers"][tier]
        if has_pass(root, tier, tree_hash(root, t.get("when"))):
            passed.append(f"{tier} ok")
        else:
            refused.append(f"no passing {tier} run for this tree: run `{t.get('run', t.get('match'))}`"
                           + (f" ({t['needs']})" if t.get("needs") else ""))
    return passed, refused


def say(line: str, event: str, decision: str | None = None, reason: str | None = None) -> None:
    out: dict[str, Any] = {"systemMessage": "[adhere] " + line}
    if decision:
        out["hookSpecificOutput"] = {"hookEventName": event, "permissionDecision": decision, "permissionDecisionReason": reason or line}
    print(json.dumps(out))


def pre(ev: dict) -> int:
    tool, ti, session = ev.get("tool_name", ""), ev.get("tool_input") or {}, ev.get("session_id", "")
    head, notes = [], []
    if tool in EDITS:
        path = str(ti.get("file_path") or ti.get("notebook_path") or "")
        root = repo_root(path) if path else None
        contract = load_contract(root)
        if path and protected(path, root, contract):
            log(session, gate="edit", repo=str(root or ""), decision="ask", mode="protect")
            say(f"{Path(path).name} is protected: only the owner approves this change", "PreToolUse", "ask",
                f"{path} is a protected path (a contract, the hook settings, or a path a contract protects): the owner approves it.")
            return 0
        if root is not None and contract is None:
            log(session, gate="edit", repo=str(root), contract=False)
        if contract and contract.get("broken"):
            say(f"{root.name}: contract broken ({contract['broken']}): its checks are not running, and commits are refused",
                "PreToolUse")
            return 0
        if contract and not own_project(root):
            for name, cmd in modes(contract, "edit_pre"):
                verdict, reason, _ = run_check(root, cmd, ev)
                if verdict == "deny":
                    log(session, gate="edit", repo=str(root), mode=name, decision="deny", key=key(reason))
                    say(f"{root.name} · edit · {name} refused", "PreToolUse", "deny", reason)
                    return 0
                notes.append(f"{name} {'ok' if verdict == 'ok' else 'check broken, let through: ' + reason[:80]}")
            log(session, gate="edit", repo=str(root), contract=True, decision="allow")
            head = [f"{root.name} · edit"]
    elif tool in ("Bash", "PowerShell"):
        command = str(ti.get("command") or "")
        for pat, why in BYPASS:
            if pat.search(command):
                log(session, gate="bypass", decision="deny", mode="bypass", key=key(why))
                say(f"refused: {why}", "PreToolUse", "deny", f"{why}. The gates are not switched off from inside a session.")
                return 0
        if is_commit(command) or re.search(r"\bgit\b[^|;&]*\b(push|merge)\b", command):
            root = repo_root(git_where(command, ev.get("cwd") or os.getcwd()))
            contract = load_contract(root)
            if contract and contract.get("broken"):
                say(f"{root.name}: contract broken ({contract['broken']})", "PreToolUse", "deny",
                    f"{root / CONTRACT}: {contract['broken']}; mend it first.")
                return 0
            if contract:
                checks = [("commit", gate_commit(root, contract, ev, not own_project(root)))] if is_commit(command) else []
                if lands(command, root, contract):
                    checks.append(("land", gate_land(root, contract, ev)))
                for gate, (passed, refused) in checks:
                    if refused:
                        for r in refused:
                            log(session, gate=gate, repo=str(root), mode=r.split(":")[0], decision="deny", key=key(r))
                        say(f"{root.name} · {gate} refused: " + "; ".join(refused)[:300], "PreToolUse", "deny",
                            f"{root.name} {gate} gate:\n- " + "\n- ".join(refused))
                        return 0
                    log(session, gate=gate, repo=str(root), decision="allow")
                    head.append(f"{root.name} · {gate}")
                    notes += passed
    line, refuse = usage(tool)
    if refuse:
        log(session, gate="usage", decision="ask", mode="usage", key=key(refuse))
        say(refuse, "PreToolUse", "ask", refuse)
        return 0
    if head:
        say(" · ".join(head + notes + ([line] if line else [])), "PreToolUse")
    elif line and tool in ("Agent", "Task", "Workflow"):
        say(line, "PreToolUse")
    return 0


def post(ev: dict) -> int:
    tool, ti, session = ev.get("tool_name", ""), ev.get("tool_input") or {}, ev.get("session_id", "")
    if tool in EDITS:
        path = str(ti.get("file_path") or ti.get("notebook_path") or "")
        root = repo_root(path) if path else None
        contract = load_contract(root)
        if contract and not contract.get("broken") and not own_project(root):
            for name, cmd in modes(contract, "edit_post"):
                verdict, reason, _ = run_check(root, cmd, ev)
                if verdict == "deny":
                    log(session, gate="edit", repo=str(root), mode=name, decision="deny", key=key(reason))
                    sys.stderr.write(f"[adhere] {root.name} · {name}: {reason}\n")
                    return 2
    elif tool in ("Bash", "PowerShell"):
        command = str(ti.get("command") or "")
        root = repo_root(git_where(command, ev.get("cwd") or os.getcwd()))
        contract = load_contract(root)
        tier = tier_of(contract, command) if contract and not contract.get("broken") else None
        if tier:
            t = contract["tiers"][tier]
            resp = ev.get("tool_response") or {}
            text = (resp.get("stdout") or "") + "\n" + (resp.get("stderr") or "") if isinstance(resp, dict) else str(resp)
            ok = bool(re.search(t.get("pass", r"$^"), text, re.M)) and not (t.get("fail") and re.search(t["fail"], text, re.M)) \
                and not (isinstance(resp, dict) and resp.get("interrupted"))
            tree = record(root, tier, ok, t.get("when"))
            log(session, gate="evidence", repo=str(root), mode=tier, decision="pass" if ok else "fail")
            say(f"{root.name} · {tier} {'pass' if ok else 'FAIL'} recorded for tree {str(tree)[:8]}", "PostToolUse")
    return 0


def touched(session: str) -> list[Path]:
    seen = []
    for e in session_entries(session):
        if e.get("repo") and e.get("contract") is not False and e.get("gate") in ("edit", "commit", "land", "evidence"):
            seen.append(e["repo"])
    return [Path(r) for r in dict.fromkeys(seen)]


def stop(ev: dict) -> int:
    session = ev.get("session_id", "")
    blocks = []
    if not ev.get("stop_hook_active"):
        for root in touched(session):
            contract = load_contract(root)
            if not contract or contract.get("broken") or own_project(root):
                continue
            for name, cmd in modes(contract, "stop"):
                verdict, reason, _ = run_check(root, cmd, ev)
                if verdict == "deny":
                    blocks.append(f"{root.name} · {name}: {reason}")
    refine = refinements(session)
    out: dict[str, Any] = {}
    if blocks:
        out.update(decision="block", reason="\n".join(blocks))
    if refine:
        out["systemMessage"] = "[adhere] refine? " + " | ".join(refine)
    if out:
        print(json.dumps(out))
    return 0


def prompt(ev: dict) -> int:
    context = []
    for root in touched(ev.get("session_id", "")):
        contract = load_contract(root)
        if not contract or contract.get("broken") or own_project(root):
            continue
        for _, cmd in modes(contract, "prompt"):
            verdict, _, answer = run_check(root, cmd, ev)
            add = ((answer or {}).get("hookSpecificOutput") or {}).get("additionalContext")
            if verdict == "ok" and add:
                context.append(f"[{root.name}] {add}")
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(context)}}))
    return 0


# --------------------------------------------------------------------------- the git hooks (the backstop)


def git_hook(name: str) -> int:
    """Called by the repository's own pre-commit / pre-push hook. Enforces only inside Claude Code's shells."""
    if os.environ.get("CLAUDECODE") != "1":
        return 0
    root = repo_root(os.getcwd())
    contract = load_contract(root)
    if not contract:
        return 0
    if contract.get("broken"):
        sys.stderr.write(f"[adhere] {root / CONTRACT}: {contract['broken']}\n")
        return 1
    payload = {"tool_name": "Bash", "tool_input": {"command": "git commit"}, "cwd": str(root), "hook_event_name": "PreToolUse"}
    refused: list[str] = []
    if name == "pre-commit":
        refused = gate_commit(root, contract, payload, True)[1]
    elif name == "pre-push":
        targets = set(((contract.get("repo") or {}).get("land")) or [])
        pushed = {line.split()[2].rsplit("/", 1)[-1] for line in sys.stdin.read().splitlines() if len(line.split()) >= 4}
        if pushed & targets:
            refused = gate_land(root, contract, payload)[1]
    if refused:
        sys.stderr.write(f"[adhere] {root.name} · {name} refused:\n- " + "\n- ".join(refused) + "\n")
        return 1
    return 0


HOOK_MARK = "# adhere-kernel"


def install(target: str) -> int:
    """Write pre-commit and pre-push hooks into a repository's (shared) hooks folder. Never overwrites a hook it did not write."""
    root = repo_root(target)
    if root is None:
        print("not a git repository")
        return 1
    if subprocess.run(["git", "-C", str(root), "config", "--get", "core.hooksPath"], capture_output=True, text=True).stdout.strip():
        print("core.hooksPath is set: hooks not installed (the kernel will not move it)")
        return 1
    hooks = evidence_path(root).parent.parent / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    py, me = Path(sys.executable).as_posix(), Path(__file__).resolve().as_posix()
    for name in ("pre-commit", "pre-push"):
        f = hooks / name
        if f.exists() and HOOK_MARK not in f.read_text(encoding="utf-8", errors="replace"):
            print(f"{f} exists and is not the kernel's: left alone")
            continue
        f.write_bytes(f'#!/bin/sh\n{HOOK_MARK}\nexec "{py}" "{me}" git {name} "$@"\n'.encode())
        f.chmod(0o755)
        print(f"installed {f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 0
    if argv[0] == "git":
        return git_hook(argv[1])
    if argv[0] == "install":
        return install(argv[1] if len(argv) > 1 else os.getcwd())
    if argv[0] == "record":                     # adhere record <tier> pass|fail: by hand, from a script that ran a tier
        root = repo_root(os.getcwd())
        print(record(root, argv[1], argv[2] == "pass") if root else "not a git repository")
        return 0
    try:
        ev = json.loads(sys.stdin.buffer.read() or b"{}")
    except ValueError:
        return 0
    try:
        return {"pre": pre, "post": post, "stop": stop, "prompt": prompt}[argv[0]](ev)
    except Exception as exc:
        log(ev.get("session_id", ""), gate="fault", text=f"{argv[0]}: {exc.__class__.__name__}")
        command = str((ev.get("tool_input") or {}).get("command") or "")
        if argv[0] == "pre" and re.search(r"\bgit\b[^|;&]*\b(commit|push|merge)\b", command):     # commit and land fail closed
            say(f"the kernel faulted ({exc.__class__.__name__}): commit and land stay shut until it is mended", "PreToolUse",
                "deny", f"The adherence kernel faulted at the commit/land gate ({exc.__class__.__name__}); it fails closed there.")
        return 0                               # an edit, a stop or a prompt is never stranded by the kernel's own fault


if __name__ == "__main__":
    sys.exit(main())
