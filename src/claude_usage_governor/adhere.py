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

try:                                             # leak checks and the venv rule: run as a script by the hook, or as the package
    from . import hostenv, leaks
except ImportError:
    import hostenv
    import leaks

HOME = Path(os.environ.get("CLAUDE_ADHERE_HOME", Path.home() / ".claude" / "adhere"))
LOG = HOME / "log.jsonl"
CONTRACT = Path(".claude") / "contract.toml"
REPOS = Path(os.environ.get("CLAUDE_ADHERE_REPOS", Path.home() / "github"))     # where repositories live: one without a contract is asked for one
GLOBAL_PROTECT = [str(Path.home() / ".claude" / "settings.json")]
EDITS = ("Write", "Edit", "NotebookEdit", "MultiEdit")
CHECK_TIMEOUT = 120
BANDS = ((50, "fan out freely"), (25, "halve the fan-out"), (10, "one agent at a time"), (0, "no subagents"))

# A bypass is a use in a command, not a mention in text: the command is read as a shell reads it (bypass(), below). These
# plain patterns are only the fallback for a command that cannot be read so (unbalanced quotes), where refusing is the safe side.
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
NO_VERIFY, COMMIT_N = BYPASS[0][1], BYPASS[1][1]
HOOKS_PATH, HOOK_C, CLEAR = BYPASS[2][1], BYPASS[3][1], BYPASS[4][1]
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n(.*?)^\s*\2\s*$", re.S | re.M)
GIT_INNARDS = re.compile(r"(^|[\\/])\.git[\\/](hooks|config\b|info[\\/]attributes)", re.I)   # where git keeps its hooks and settings
READ_ONLY = {"cat", "ls", "dir", "type", "head", "tail", "grep", "rg", "less", "more", "get-content", "gc", "get-childitem",
             "gci", "test-path", "stat", "file", "wc", "diff", "git", "find"}
INNARDS = "changing a repository's git hooks or config from a shell moves the gates away"
SHELLS = {"bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd"}
INTERPRETERS = {"python", "python3", "py", "node", "perl", "ruby"}
CODE_FLAG = {"-c", "-command", "/c", "-e", "-encodedcommand"}
WRAPPERS = {"env", "nice", "timeout", "sudo", "command", "exec", "time", "nohup", "&"}
TAKES_VALUE = {"-m", "--message", "-F", "--file", "-C", "-c", "--reuse-message", "--reedit-message", "--author", "--date",
               "-t", "--template", "--fixup", "--squash", "--cleanup", "--trailer"}


def segments(command: str) -> list[list[str]] | None:
    """The command's words as a shell reads them: heredoc bodies dropped, a quoted string one word, split into simple commands at
    ; & | ( ) and line ends. None when it cannot be read (unbalanced quotes)."""
    text = HEREDOC.sub("<<heredoc", command)
    try:
        lex = shlex.shlex(text.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.escape = ""                                  # a backslash is a Windows path's separator here, not an escape
        words = list(lex)
    except ValueError:
        return None
    out, cur = [], []
    for w in words:
        if w and set(w) <= set(";&|()"):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(w)
    return out + [cur] if cur else out


def _clears_claudecode(words: list[str]) -> bool:
    head = words[0].lower()
    upper = [w.upper() for w in words]
    if head == "export" and any(w.startswith("CLAUDECODE=") for w in upper[1:]):
        return True
    if head == "unset" and "CLAUDECODE" in upper[1:]:
        return True
    if head == "env" and ("-UCLAUDECODE" in upper or "--UNSET=CLAUDECODE" in upper
                          or any(a == "-U" and b == "CLAUDECODE" for a, b in zip(upper, upper[1:]))):
        return True
    if any(w.startswith("$ENV:CLAUDECODE") for w in upper) and ("=" in words or any("=" in w for w in upper if w.startswith("$ENV:CLAUDECODE"))):
        return True
    return head in ("remove-item", "ri", "rm", "del") and any(re.fullmatch(r"ENV:\\?CLAUDECODE", w) for w in upper[1:])


def _git_bypass(g: list[str]) -> str | None:
    """A git invocation's words after 'git': global options, the subcommand, its arguments (option values skipped)."""
    j, sub = 0, ""
    while j < len(g):
        w = g[j]
        if w == "-c" and j + 1 < len(g) and "hook" in g[j + 1].lower():
            return HOOK_C
        if w.startswith("-c") and len(w) > 2 and "hook" in w.lower():
            return HOOK_C
        if w in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            j += 2
            continue
        if w.startswith("-"):
            j += 1
            continue
        sub = w.lower()
        break
    args = g[j + 1:]
    if "--no-verify" in args or (sub == "config" and any("--no-verify" in w for w in args)):     # (an alias that skips)
        return NO_VERIFY
    if sub == "config" and any(w.lower() == "core.hookspath" for w in args) \
            and not any(w in ("--get", "--get-all", "--get-regexp", "--list", "-l") for w in args):
        return HOOKS_PATH
    if sub == "commit":
        skip = False
        for w in args:
            if skip:
                skip = False
                continue
            if w in TAKES_VALUE:
                skip = True
                continue
            if re.fullmatch(r"-[a-zA-Z]+", w):
                for ch in w[1:]:
                    if ch == "n":
                        return COMMIT_N
                    if ch in "mFCct":              # the rest of the cluster, or the next word, is this option's value
                        skip = ch == w[-1]
                        break
    return None


def _strict(code: str) -> str | None:
    """Code handed to an interpreter might run git any way it likes (a list of arguments, a string it builds): judged by what
    it names, not by how a shell would read it. Refusing is the safe side."""
    if "--no-verify" in code:
        return NO_VERIFY
    if re.search(r"hookspath", code, re.I):
        return HOOKS_PATH
    if "CLAUDECODE" in code and re.search(r"CLAUDECODE['\"]?\s*\]?\s*(=|\)|,)|(pop|del|unset|remove)\W[^\n]*CLAUDECODE", code, re.I):
        return CLEAR
    return next((why for pat, why in BYPASS if pat.search(code)), None)


def bypass(command: str) -> str | None:
    """Why this command switches a gate off, or None. Reads it as a shell does, so a flag named inside a message, a heredoc or
    a search is not a bypass; a command handed to a nested shell is read the same way; code handed to an interpreter (an
    argument or a heredoc) is judged strictly; a command that cannot be read is judged by the plain patterns."""
    segs = segments(command)
    if segs is None:
        return next((why for pat, why in BYPASS if pat.search(command)), None)
    bodies = [m.group(3) for m in HEREDOC.finditer(command)]
    for words in segs:
        i = 0
        while i < len(words) and re.match(r"^[A-Za-z_]\w*=", words[i]):        # VAR=value before a command
            if words[i].upper().startswith("CLAUDECODE="):
                return CLEAR
            if "HOOKSPATH" in words[i].upper():
                return HOOK_C
            i += 1
        words = words[i:]
        if not words:
            continue
        if _clears_claudecode(words):
            return CLEAR
        if any(GIT_INNARDS.search(w) for w in words) and re.sub(r"\.exe$", "", os.path.basename(words[0]).lower()) not in READ_ONLY:
            return INNARDS
        names =[re.sub(r"\.exe$", "", os.path.basename(w).lower()) for w in words[:4]]
        for n, name in enumerate(names):
            if name in SHELLS | INTERPRETERS:
                rest = words[n + 1:]
                at = next((x for x, a in enumerate(rest[:-1]) if a.lower() in CODE_FLAG), None)
                # bash -c takes one word as its command; cmd /c and powershell -Command take every word after the flag
                code = None if at is None else (" ".join(rest[at + 1:]) if name in ("cmd", "powershell", "pwsh") else rest[at + 1])
                why = (bypass(code) if name in SHELLS else _strict(code)) if code is not None else None
                if why is None and "<<" in rest:
                    why = next(filter(None, ((bypass(b) if name in SHELLS else _strict(b)) for b in bodies)), None)
                if why:
                    return why
                break
        k = 0
        while k < len(words) and k < 6 and (k == 0 and words[0].lower() in WRAPPERS or k > 0) \
                and os.path.basename(words[k]).lower() not in ("git", "git.exe"):
            k += 1
        if k < len(words) and os.path.basename(words[k]).lower() in ("git", "git.exe"):
            why = _git_bypass(words[k + 1:])
            if why:
                return why
    return None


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


KEYS = {"": {"repo", "mode", "tiers", "protect", "thread", "dumps"}, "repo": {"name", "land"},
        "thread": {"prefix", "name", "files", "cites"},
        "mode": {"name", "edit_pre", "edit_post", "commit", "land", "stop", "prompt", "when"},
        "tier": {"run", "match", "pass", "fail", "due", "when", "needs"}}


def problems(c: dict) -> list[str]:
    """Keys the kernel does not know: a misspelling, or a key written after a [table] header that it then belongs to."""
    out = [f"'{k}'" for k in c if k not in KEYS[""]]
    out += [f"repo.{k}" for k in (c.get("repo") or {}) if k not in KEYS["repo"]]
    out += [f"mode.{k}" for m in c.get("mode", []) for k in m if k not in KEYS["mode"]]
    out += [f"tiers.{n}.{k}" for n, t in (c.get("tiers") or {}).items() for k in t if k not in KEYS["tier"]]
    out += [f"thread.{k}" for t in c.get("thread", []) for k in t if k not in KEYS["thread"]]
    out += [f"thread {t.get('prefix')!r} (a prefix is capitals and digits)" for t in c.get("thread", [])
            if not re.fullmatch(r"[A-Z][A-Z0-9]*", str(t.get("prefix", "")))]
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


def trust_path() -> Path:
    return HOME / "trust.json"


def _repo_key(root: Path) -> str:
    try:
        return os.path.normcase(str(root.resolve()))
    except OSError:
        return os.path.normcase(str(root))


def trust_of(root: Path | None) -> str:
    """'additive' (rule changes that only add gates pass without the owner) or 'strict' (every one goes to the owner): the
    repository's own setting, else the default, else strict. Set only by the owner: `adhere.py trust`, outside a session."""
    try:
        t = json.loads(trust_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "strict"
    v = (t.get("repos") or {}).get(_repo_key(root)) if root is not None else None
    v = v or t.get("default") or "strict"
    return v if v in ("additive", "strict") else "strict"


def loosened(old: dict, new: dict) -> list[str]:
    """What a contract change takes away or relaxes. Empty: it only adds (modes, tiers, threads, protected paths, landing
    branches, dump folders), and everything already there is unchanged."""
    out = [f"removes [{k}]" for k in old if k not in new]
    ro, rn = old.get("repo") or {}, new.get("repo") or {}
    if "name" in ro and rn.get("name") != ro["name"]:
        out.append("renames the repository")
    for label, a, b in (("repo.land", ro.get("land"), rn.get("land")), ("protect", old.get("protect"), new.get("protect")),
                        ("dumps", old.get("dumps"), new.get("dumps"))):
        gone = set(a or []) - set(b or [])
        if gone:
            out.append(f"drops {label} {', '.join(sorted(gone))}")
    for label in ("mode", "thread"):
        for item in old.get(label) or []:
            if item not in (new.get(label) or []):
                out.append(f"changes or removes {label} {item.get('name') or item.get('prefix') or '?'!r}")
    for name, tier in (old.get("tiers") or {}).items():
        if (new.get("tiers") or {}).get(name) != tier:
            out.append(f"changes or removes tier {name!r}")
    return out


def proposed_text(path: str, tool: str, ti: dict) -> str | None:
    """The file as the edit would leave it, or None when it cannot be told."""
    if tool == "Write":
        return str(ti.get("content") or "")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    edits = ti.get("edits") if tool == "MultiEdit" else [ti] if tool == "Edit" else None
    for e in edits or []:
        old, new = str(e.get("old_string") or ""), str(e.get("new_string") or "")
        if not old or old not in text:
            return None
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text if edits else None


def self_serve(path: str, root: Path | None, tool: str, ti: dict) -> tuple[bool, str]:
    """In a repository the owner set to 'additive': may this change to a protected path pass without the owner? Only a change
    that adds rules: a contract that keeps everything it had, or a new file under a path the contract protects. Never the
    kernel's own settings, the hook settings, any .claude/settings*.json (a raw hook can answer 'allow'), or git's innards."""
    if root is None or trust_of(root) != "additive":
        return False, ""
    norm = os.path.normcase(os.path.abspath(path))
    if any(norm == os.path.normcase(os.path.abspath(g)) for g in GLOBAL_PROTECT + [str(trust_path())]) \
            or GIT_INNARDS.search(norm) or re.search(r"[\\/]\.claude[\\/]settings[^\\/]*\.json$", norm):
        return False, "the hook settings and git's innards are always the owner's"
    rel = rel_path(path, root)
    if rel == CONTRACT.as_posix():
        if tomllib is None:
            return False, ""
        f = root / CONTRACT
        try:
            old = tomllib.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
        except (OSError, ValueError):
            return False, "the contract as it stands does not parse"
        text = proposed_text(path, tool, ti)
        if text is None:
            return False, "the change to the contract could not be worked out"
        try:
            new = tomllib.loads(text)
        except ValueError:
            return False, "the contract would not parse"
        if problems(new):
            return False, "the contract would have unknown keys " + ", ".join(problems(new))
        lost = loosened(old, new)
        if lost:
            return False, "it loosens the rules: " + "; ".join(lost)
        added = [f"{k} {x.get('name') or x.get('prefix')}" for k in ("mode", "thread") for x in new.get(k) or []
                 if x not in (old.get(k) or [])]
        added += [f"tier {n}" for n in (new.get("tiers") or {}) if n not in (old.get("tiers") or {})]
        return True, "contract: adds " + (", ".join(added) if added else "to its lists")
    if tool == "Write" and not Path(path).exists():
        return True, f"new file {rel}"
    return False, "it changes an existing protected file"


def protected(path: str, root: Path | None, contract: dict | None) -> bool:
    norm = os.path.normcase(os.path.abspath(path))
    if any(norm == os.path.normcase(os.path.abspath(g)) for g in GLOBAL_PROTECT + [str(trust_path())]) \
            or GIT_INNARDS.search(norm):
        return True
    if root is None:
        return False
    try:
        rel = Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return False
    pats = [CONTRACT.as_posix()] + list((contract or {}).get("protect", []))
    return any(fnmatch.fnmatch(rel, p) for p in pats)


GIT_WRITES = {"checkout", "restore", "reset", "stash", "apply", "am", "merge", "pull", "rebase", "cherry-pick", "revert", "rm",
              "mv", "clean", "switch"}
QUIET = READ_ONLY - {"git"} | {"cd", "echo", "pwd", "true", "sed", "awk", "sort", "uniq", "cut", "tr", "jq", "select-string",
                                "sls", "measure-object", "format-list", "fl", "select-object", "where-object", "write-output"}


def guarded_files(command: str, cwd: str) -> list[Path]:
    """The protected files a shell command could reach: the hook settings, and the contract and protected paths of the repository
    it runs in and of every repository whose path it names."""
    roots = {repo_root(git_where(command, cwd))}
    for m in re.finditer(r"(?:[A-Za-z]:|/[a-zA-Z](?=/))?[\\/][^\s\"'<>|;&]+", command):
        p = re.sub(r"^/([a-zA-Z])/", lambda g: g.group(1).upper() + ":/", m.group(0))
        if os.path.isabs(p):
            roots.add(repo_root(p))
    out = [Path(g) for g in GLOBAL_PROTECT] + [trust_path()]
    for root in filter(None, roots):
        contract = load_contract(root) or {}
        out.append(root / CONTRACT)
        for pat in contract.get("protect", []) if not contract.get("broken") else []:
            out += [f for f in root.glob(pat) if f.is_file()]
    return list(dict.fromkeys(out))


def _names(command: str, f: Path, cwd: str) -> bool:
    text = command.replace("\\", "/").lower()
    full = f.as_posix().lower()
    msys = re.sub(r"^([a-z]):", lambda g: "/" + g.group(1), full)
    if full in text or msys in text:
        return True
    if any(os.path.normcase(str(f)) == os.path.normcase(g) for g in GLOBAL_PROTECT + [str(trust_path())]) \
            and f"{f.parent.name}/{f.name}".lower() in text:          # ~/.claude/settings.json, ~/.claude/adhere/trust.json ...
        return True
    here = repo_root(git_where(command, cwd))          # by its name alone only where the command runs in the file's repository
    try:
        same = here is not None and f.resolve().is_relative_to(here.resolve())
    except OSError:
        same = False
    return same and re.search(r"(^|[\s\"'/=(])" + re.escape(f.name.lower()) + r"($|[\s\"')])", text) is not None


def writes(command: str) -> bool:
    """Whether a command might change a file: anything but a read, a listing or a search. A redirect, an interpreter, a copy or
    a git command that rewrites the working tree is a write; a command that cannot be read is taken as one."""
    segs = segments(command)
    if segs is None:
        return True
    for words in segs:
        if any(w in (">", ">>", ">|") for w in words):
            return True
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words = words[1:]
        if not words:
            continue
        name = re.sub(r"\.exe$", "", os.path.basename(words[0]).lower())
        if name == "git":
            sub = next((w for w in words[1:] if not w.startswith("-") and not re.match(r"^[A-Za-z]:|^/", w)), "")
            if sub.lower() in GIT_WRITES:
                return True
            continue
        if name == "sed" and any(w.startswith("-i") or w == "--in-place" for w in words[1:]):
            return True
        if name not in QUIET:
            return True
    return False


def shell_protected(command: str, cwd: str) -> list[Path]:
    """The protected files a shell command names and might change: these go to the owner's prompt, as an edit tool's would."""
    if not writes(command):
        return []
    return [f for f in guarded_files(command, cwd) if _names(command, f, cwd)]


def fingerprints(files: list[Path]) -> dict[str, str | None]:
    out = {}
    for f in files:
        try:
            out[str(f)] = hashlib.sha1(f.read_bytes()).hexdigest()
        except OSError:
            out[str(f)] = None
    return out


def watch_path(ev: dict) -> Path:
    k = ev.get("tool_use_id") or hashlib.sha1((ev.get("session_id", "") + str((ev.get("tool_input") or {}).get("command"))).encode()).hexdigest()
    return HOME / "watch" / f"{re.sub(r'[^A-Za-z0-9_-]', '', str(k))[:80]}.json"


def modes(contract: dict | None, gate: str, paths: set[str] | None = None) -> list[tuple[str, str]]:
    """A mode's command for a gate. With `paths` (the files a session changed in the repository: the stop and prompt gates),
    only the modes whose `when` patterns cover one of them; a mode with no `when` takes any file but the contract itself."""
    out = []
    for m in (contract or {}).get("mode", []):
        if not m.get(gate):
            continue
        if paths is not None:
            files = [p for p in paths if p != CONTRACT.as_posix()]
            when = m.get("when")
            if not files or (when and not any(fnmatch.fnmatch(f, w) for f in files for w in when)):
                continue
        out.append((m.get("name", "?"), m[gate]))
    return out


def rel_path(path: str, root: Path) -> str | None:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def staged(root: Path, command: str) -> list[str]:
    """The files a commit takes: what is staged, and with -a / --all what is changed in tracked files."""
    def names(*extra: str) -> list[str]:
        r = subprocess.run(["git", "-C", str(root), "diff", "--name-only", *extra], capture_output=True, text=True, timeout=60)
        return [n for n in r.stdout.splitlines() if n] if r.returncode == 0 else []
    out = names("--cached")
    if re.search(r"(^|\s)(-[a-zA-Z]*a[a-zA-Z]*|--all)(\s|$)", command):
        out += names()
    return sorted(set(out))


# --------------------------------------------------------------------------- running a repository's checks


def run_check(root: Path, command: str, payload: dict, timeout: int | None = None) -> tuple[str, str, dict | None]:
    """('ok' | 'deny' | 'fault', reason, the check's JSON answer if any). The timeout is CHECK_TIMEOUT as it stands when the
    check runs (not when this module was loaded), unless a gate gives its own."""
    timeout = timeout or CHECK_TIMEOUT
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


def git_calls(command: str) -> list[tuple[str, list[str]]] | None:
    """(subcommand, its arguments) for every git invocation the command really makes, read as a shell reads it: a script or a
    heredoc that only contains the words 'git commit' makes none. None when the command cannot be read so."""
    segs = segments(command)
    if segs is None:
        return None
    out = []
    for words in segs:
        while words and re.match(r"^[A-Za-z_]\w*=", words[0]):
            words = words[1:]
        k = 0
        while k < len(words) and k < 6 and (k == 0 and words[0].lower() in WRAPPERS or k > 0) \
                and os.path.basename(words[k]).lower() not in ("git", "git.exe"):
            k += 1
        if not (k < len(words) and os.path.basename(words[k]).lower() in ("git", "git.exe")):
            continue
        g, j = words[k + 1:], 0
        while j < len(g) and g[j].startswith("-"):
            j += 2 if g[j] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
        if j < len(g):
            out.append((g[j].lower(), g[j + 1:]))
    return out


def is_commit(command: str) -> bool:
    calls = git_calls(command)
    if calls is None:                                    # unreadable: treated as a commit (the gate's safe side)
        return re.search(r"\bgit\b[^|;&]*\bcommit\b", command) is not None
    return any(sub == "commit" for sub, _ in calls)


def pushes_or_merges(command: str) -> bool:
    calls = git_calls(command)
    if calls is None:
        return re.search(r"\bgit\b[^|;&]*\b(push|merge)\b", command) is not None
    return any(sub in ("push", "merge") for sub, _ in calls)


def lands(command: str, root: Path, contract: dict) -> bool:
    targets = list(((contract.get("repo") or {}).get("land")) or [])
    if not targets:
        return False
    calls = git_calls(command)
    if calls is None:                                    # unreadable: landing if it names a land branch or pushes from one
        return pushes_or_merges(command) and (any(t in command for t in targets) or branch(root) in targets)
    for sub, args in calls:
        if sub == "merge" and branch(root) in targets:
            return True
        if sub == "push":
            named = [w.split(":")[-1] for w in args if not w.startswith("-")][1:]      # after the remote
            if any(t in named for t in targets) or (not named and branch(root) in targets):
                return True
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


def _diff_names(root: Path, a: str, b: str) -> list[str] | None:
    r = subprocess.run(["git", "-C", str(root), "diff", "--name-only", a, b], capture_output=True, text=True, timeout=60)
    return r.stdout.split() if r.returncode == 0 else None


def landing_files(root: Path, command: str) -> list[str] | None:
    """The files a push or merge would change on its land branch: for a push, the remote branch's tip (as last fetched) to the
    pushed ref; for a merge, what the merged branch brings since the common base. None when that cannot be told (a branch the
    remote does not have yet, a command that cannot be read): then every tier stays due."""
    calls = git_calls(command)
    if not calls:
        return None
    files: set[str] = set()
    for sub, args in calls:
        pos = [w for w in args if not w.startswith("-")]
        if sub == "push":
            remote = pos[0] if pos else "origin"
            for spec in pos[1:] or [branch(root)]:
                src, _, dst = spec.lstrip("+").partition(":")
                names = _diff_names(root, f"{remote}/{dst or src}", src or "HEAD")
                if names is None:
                    return None
                files.update(names)
        elif sub == "merge":
            for b in pos:
                r = subprocess.run(["git", "-C", str(root), "diff", "--name-only", f"HEAD...{b}"], capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    return None
                files.update(r.stdout.split())
    return sorted(files)


def gate_land(root: Path, contract: dict, payload: dict, files: list[str] | None = None) -> tuple[list[str], list[str]]:
    """A landing: the land checks, then each tier due at landing, unless what lands touches nothing the tier covers (the
    owner, 8 Dec 2026: "Docs needn't wait"). `files` None: what lands is unknown, so every tier is due."""
    passed, refused = [], []
    for name, cmd in modes(contract, "land"):
        verdict, reason, _ = run_check(root, cmd, payload, timeout=600)
        (passed if verdict == "ok" else refused).append(name if verdict == "ok" else f"{name}: {reason or verdict}")
    for tier in due(contract, "land"):
        t = contract["tiers"][tier]
        if files is not None and not covers(contract, tier, files):
            passed.append(f"{tier} not due ({len(files)} files land, none it covers)")
        elif has_pass(root, tier, tree_hash(root, t.get("when"))):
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
            served, why = self_serve(path, root, tool, ti)
            if served:                           # the owner set this repository to 'additive', and this change only adds rules
                log(session, gate="self-serve", repo=str(root), decision="allow", mode="additive", text=why)
                notes.append(f"self-serve: {why}")
            else:
                log(session, gate="edit", repo=str(root or ""), decision="ask", mode="protect")
                say(f"{Path(path).name} is protected: only the owner approves this change"
                    + (f" ({why})" if why else ""), "PreToolUse", "ask",
                    f"{path} is a protected path (a contract, the hook settings, or a path a contract protects): the owner "
                    f"approves it." + (f" Not self-serve: {why}." if why else ""))
                return 0
        text = "\n".join(str(x) for x in [ti.get("content"), ti.get("new_string"), ti.get("new_source")]
                         + [e.get("new_string") for e in ti.get("edits") or [] if isinstance(e, dict)] if x)
        leak = leaks.guard(text) if text else None
        if leak:
            log(session, gate="leak", repo=str(root or ""), decision="ask", mode="leak", key=key(leak))
            say(f"{Path(path).name}: the code written {leak}: the owner approves it", "PreToolUse", "ask",
                f"This edit writes code where {leak}. Leaks to disk are the owner's call (client-sensitive machine).")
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
        why = bypass(command)
        if why:
            log(session, gate="bypass", decision="deny", mode="bypass", key=key(why))
            say(f"refused: {why}", "PreToolUse", "deny", f"{why}. The gates are not switched off from inside a session.")
            return 0
        said = re.sub(r"'[^']*'|\"[^\"]*\"", "''", HEREDOC.sub("", command))     # a message that quotes it is not a call
        if re.search(r"adhere\S*\s+trust\s+\S+\s+(additive|strict)\b", said, re.I):
            log(session, gate="trust", decision="deny", mode="trust")
            say("refused: only the owner sets a repository's trust", "PreToolUse", "deny",
                "Setting a repository to 'additive' or 'strict' is the owner's, from their own terminal "
                "(`python adhere.py trust <repo> additive`). Ask them.")
            return 0
        leak = leaks.guard(command)
        if leak:
            log(session, gate="leak", decision="deny", mode="leak", key=key(leak))
            say(f"refused: {leak}", "PreToolUse", "deny",
                f"Refused: {leak}. This machine holds client-sensitive data; turning dumps, error reports or snapshots back "
                f"on is the owner's to run, in their own terminal. Tell them what you needed it for.")
            return 0
        host = hostenv.host_install(command)
        if host:
            log(session, gate="venv", decision="deny", mode="venv", key=key(host))
            say(f"refused: {host}", "PreToolUse", "deny",
                f"Refused: {host}. Every project installs into its own virtual environment, never the host's development "
                f"environment (the owner's rule). Python: `uv venv` once, then `uv add <pkg>` or `uv pip install <pkg>`, "
                f"and run with `uv run` or .venv's python.")
            return 0
        cwd = ev.get("cwd") or os.getcwd()
        named = shell_protected(command, cwd)
        try:                                            # the backstop: what the command reaches, fingerprinted before it runs
            w = watch_path(ev)
            w.parent.mkdir(parents=True, exist_ok=True)
            w.write_text(json.dumps({"asked": [str(f) for f in named],
                                     "before": fingerprints(guarded_files(command, cwd))}), encoding="utf-8")
        except OSError:
            pass
        if named:
            log(session, gate="edit", repo=str(repo_root(named[0]) or ""), decision="ask", mode="protect")
            names = ", ".join(f.name for f in named)
            say(f"{names} is protected: only the owner approves this change", "PreToolUse", "ask",
                f"This shell command names and may change {', '.join(str(f) for f in named)}, a protected path (a contract, "
                f"the hook settings, or a path a contract protects): the owner approves it.")
            return 0
        if is_commit(command) or pushes_or_merges(command):
            root = repo_root(git_where(command, ev.get("cwd") or os.getcwd()))
            contract = load_contract(root)
            if contract and contract.get("broken"):
                say(f"{root.name}: contract broken ({contract['broken']})", "PreToolUse", "deny",
                    f"{root / CONTRACT}: {contract['broken']}; mend it first.")
                return 0
            if contract:
                checks = [("commit", gate_commit(root, contract, ev, not own_project(root)))] if is_commit(command) else []
                if lands(command, root, contract):
                    checks.append(("land", gate_land(root, contract, ev, landing_files(root, command))))
                for gate, (passed, refused) in checks:
                    if refused:
                        for r in refused:
                            log(session, gate=gate, repo=str(root), mode=r.split(":")[0], decision="deny", key=key(r))
                        say(f"{root.name} · {gate} refused: " + "; ".join(refused)[:300], "PreToolUse", "deny",
                            f"{root.name} {gate} gate:\n- " + "\n- ".join(refused))
                        return 0
                    log(session, gate=gate, repo=str(root), decision="allow",
                        **({"paths": staged(root, command)} if gate == "commit" else {}))
                    head.append(f"{root.name} · {gate}")
                    notes += passed
    line, refuse = usage(tool)
    if refuse:
        log(session, gate="usage", decision="ask", mode="usage", key=key(refuse))
        say(refuse, "PreToolUse", "ask", refuse)
        return 0
    if notes and not head:
        head = ["edit"]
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
        rel = rel_path(path, root) if contract and path else None
        if rel:
            log(session, gate="touch", repo=str(root), paths=[rel])      # what the session changed: scopes its stop and prompt
        if contract and not contract.get("broken") and not own_project(root):
            for name, cmd in modes(contract, "edit_post"):
                verdict, reason, _ = run_check(root, cmd, ev)
                if verdict == "deny":
                    log(session, gate="edit", repo=str(root), mode=name, decision="deny", key=key(reason))
                    sys.stderr.write(f"[adhere] {root.name} · {name}: {reason}\n")
                    return 2
    elif tool in ("Bash", "PowerShell"):
        command = str(ti.get("command") or "")
        w = watch_path(ev)
        try:
            seen = json.loads(w.read_text(encoding="utf-8"))
            w.unlink()
        except (OSError, ValueError):
            seen = None
        if seen:
            before = seen.get("before") or {}
            now = fingerprints([Path(p) for p in before])
            slipped = [p for p in before if now.get(p) != before[p] and p not in (seen.get("asked") or [])]
            if slipped:
                log(session, gate="protect-shell", repo=str(repo_root(slipped[0]) or ""), decision="deny", mode="protect",
                    key=key(" ".join(sorted(slipped))))
                sys.stderr.write(f"[adhere] a shell command changed {', '.join(slipped)}, a protected path, without the owner's "
                                 f"prompt. Put it back (git checkout -- <file>, or undo the change) and make it through the "
                                 f"edit tool, where the owner approves it.\n")
                print(json.dumps({"systemMessage": f"[adhere] protected file changed from a shell: "
                                                   f"{', '.join(Path(p).name for p in slipped)}"}))
                return 2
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


def touched(session: str) -> dict[Path, set[str]]:
    """The repositories the session changed files in, with those files (from its edits and its commits). Running tests, landing
    or editing only a repository's contract does not make a session one of that repository's: its modes' `when` decide."""
    seen: dict[str, set[str]] = {}
    for e in session_entries(session):
        if e.get("repo") and e.get("gate") in ("touch", "commit") and e.get("paths"):
            seen.setdefault(e["repo"], set()).update(e["paths"])
    return {Path(r): p for r, p in seen.items()}


def stop(ev: dict) -> int:
    session = ev.get("session_id", "")
    blocks, leaked = [], []
    if not ev.get("stop_hook_active"):
        extra = []
        for root, paths in touched(session).items():
            contract = load_contract(root)
            if contract and not contract.get("broken"):
                extra += [root / d for d in contract.get("dumps", []) if isinstance(d, str)]
            if not contract or contract.get("broken") or own_project(root):
                continue
            for name, cmd in modes(contract, "stop", paths):
                verdict, reason, _ = run_check(root, cmd, ev)
                if verdict == "deny":
                    blocks.append(f"{root.name} · {name}: {reason}")
        leaked = leaks.check(HOME, extra)
        if leaked:
            log(session, gate="leak", decision="found", mode="leak", text=" | ".join(leaked)[:500])
            blocks.append("leak check (names, counts and settings only; report it to the owner, change nothing yourself):\n- "
                          + "\n- ".join(leaked))
    refine = refinements(session)
    out: dict[str, Any] = {}
    if blocks:
        out.update(decision="block", reason="\n".join(blocks))
    entries = session_entries(session)          # rule changes that passed without the owner since the last turn's end: told
    told = max((e.get("ts", 0) for e in entries if e.get("gate") == "self-serve-told"), default=0)
    served = [f"{Path(e['repo']).name}: {e.get('text', '')}" for e in entries
              if e.get("gate") == "self-serve" and e.get("ts", 0) > told and e.get("repo")]
    if served:
        log(session, gate="self-serve-told")
    notes = ([f"leaks: {len(leaked)} new"] if leaked else []) \
        + (["added without asking: " + " | ".join(dict.fromkeys(served))] if served else []) \
        + (["refine? " + " | ".join(refine)] if refine else [])
    if notes:
        out["systemMessage"] = "[adhere] " + " · ".join(notes)
    if out:
        print(json.dumps(out))
    return 0


def prompt(ev: dict) -> int:
    context = []
    for root, paths in touched(ev.get("session_id", "")).items():
        contract = load_contract(root)
        if not contract or contract.get("broken") or own_project(root):
            continue
        for _, cmd in modes(contract, "prompt", paths):
            verdict, _, answer = run_check(root, cmd, ev)
            add = ((answer or {}).get("hookSpecificOutput") or {}).get("additionalContext")
            if verdict == "ok" and add:
                context.append(f"[{root.name}] {add}")
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(context)}}))
    return 0


# --------------------------------------------------------------------------- the git hooks (the backstop)


def git_hook(name: str, args: list[str] | None = None) -> int:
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
    elif name == "commit-msg":
        if contract.get("thread") and args:
            try:
                message = Path(args[0]).read_text(encoding="utf-8", errors="replace")
            except OSError:
                message = ""
            refused = [f"Trace: {i} is defined by no thread (adhere.py trace lists them)"
                       for i in unknown_traces(root, contract, message)]
    elif name == "pre-push":
        targets = set(((contract.get("repo") or {}).get("land")) or [])
        lines = [line.split() for line in sys.stdin.read().splitlines() if len(line.split()) >= 4]
        landing = [w for w in lines if w[2].rsplit("/", 1)[-1] in targets]
        if landing:
            files: set[str] | None = set()       # what each landing ref changes: the remote's tip to the pushed commit
            for _, local_sha, _, remote_sha in landing:
                names = None if set(remote_sha) == {"0"} or set(local_sha) == {"0"} else _diff_names(root, remote_sha, local_sha)
                if names is None:
                    files = None
                    break
                files.update(names)
            refused = gate_land(root, contract, payload, sorted(files) if files is not None else None)[1]
    if refused:
        sys.stderr.write(f"[adhere] {root.name} · {name} refused:\n- " + "\n- ".join(refused) + "\n")
        return 1
    return 0


# --------------------------------------------------------------------------- traceability (light): threads of labelled statements


ID = r"\b([A-Z][A-Z0-9]*)-(\d+)\b"
LEAD = re.compile(r"^\s*(?:#+\s*|[-*+]\s+|\d+[.)]\s+|>\s*)*[*_`\[]*([A-Z][A-Z0-9]*-\d+)\b")


def trace(root: Path, contract: dict) -> dict[str, Any]:
    """The matrix, derived and never stored: each thread's statements (a line in one of its files that begins with one of its IDs,
    after any heading, list or emphasis marks), what each cites (other threads' IDs on its line), and the commits that name it in
    a `Trace:` trailer. Problems: an ID defined twice, a citation or trailer naming an ID no thread defines, and a statement in
    a thread that cites another that names none of that thread's IDs."""
    threads = {t["prefix"]: t for t in contract.get("thread", []) if t.get("prefix")}
    stmts: dict[str, dict] = {}
    found: list[str] = []
    for prefix, t in threads.items():
        for pat in t.get("files", []):
            for f in sorted(root.glob(pat)):
                rel = f.relative_to(root).as_posix()
                try:
                    lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for n, line in enumerate(lines, 1):
                    m = LEAD.match(line)
                    if not m or m.group(1).split("-")[0] != prefix:
                        continue
                    sid = m.group(1)
                    if sid in stmts:
                        found.append(f"{sid} defined twice: {stmts[sid]['at']} and {rel}:{n}")
                        continue
                    cites = sorted({f"{a}-{b}" for a, b in re.findall(ID, line[m.end():]) if a in threads and a != prefix})
                    stmts[sid] = {"id": sid, "thread": prefix, "at": f"{rel}:{n}", "text": line.strip()[:200], "cites": cites,
                                  "cited_by": [], "commits": []}
    for s in stmts.values():
        for c in s["cites"]:
            if c in stmts:
                stmts[c]["cited_by"].append(s["id"])
            else:
                found.append(f"{s['id']} ({s['at']}) cites {c}, which no thread defines")
        want = threads[s["thread"]].get("cites") or []
        if want and not any(c.split("-")[0] in want for c in s["cites"]):
            found.append(f"{s['id']} ({s['at']}) cites nothing in " + ", ".join(want))
    history = subprocess.run(["git", "-C", str(root), "log", "--format=%h%x1f%s%x1f%B%x1e"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace").stdout
    for rec in history.split("\x1e"):
        parts = rec.strip("\n").split("\x1f")
        if len(parts) < 3:
            continue
        sha, subject, body = parts
        for sid in trailer_ids(body):
            if sid in stmts:
                stmts[sid]["commits"].append(f"{sha} {subject[:70]}")
            elif sid.split("-")[0] in threads:
                found.append(f"commit {sha} traces to {sid}, which no thread defines")
    return {"threads": {p: t.get("name", p) for p, t in threads.items()}, "statements": stmts, "problems": found}


def trailer_ids(message: str) -> list[str]:
    """The IDs a commit message's `Trace:` lines name (`Trace: FR-006, NFR-002`)."""
    out = []
    for line in message.splitlines():
        m = re.match(r"^\s*Trace:\s*(.+)$", line, re.I)
        if m:
            out += [f"{a}-{b}" for a, b in re.findall(ID, m.group(1))]
    return out


def unknown_traces(root: Path, contract: dict, message: str) -> list[str]:
    """IDs in the message's Trace: lines that no thread defines (an unknown prefix counts as unknown too)."""
    ids = trailer_ids(message)
    if not ids:
        return []
    known = trace(root, contract)["statements"]
    return [i for i in ids if i not in known]


def trace_report(root: Path, as_json: bool = False) -> int:
    contract = load_contract(root)
    if not contract or contract.get("broken") or not contract.get("thread"):
        print((contract or {}).get("broken") or "no threads in this repository's contract")
        return 1
    m = trace(root, contract)
    if as_json:
        print(json.dumps(m, indent=1))
        return 1 if m["problems"] else 0
    for prefix, name in m["threads"].items():
        rows = [s for s in m["statements"].values() if s["thread"] == prefix]
        print(f"== {prefix}: {name} ({len(rows)})")
        for s in sorted(rows, key=lambda r: int(r["id"].split("-")[1])):
            print(f"  {s['id']}  {s['at']}")
            if s["cites"]:
                print(f"      cites     {', '.join(s['cites'])}")
            if s["cited_by"]:
                print(f"      cited by  {', '.join(sorted(s['cited_by']))}")
            for c in s["commits"]:
                print(f"      commit    {c}")
    print(f"\n{len(m['problems'])} problems" + "".join(f"\n- {p}" for p in m["problems"]))
    return 1 if m["problems"] else 0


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
    for name in ("pre-commit", "commit-msg", "pre-push"):
        f = hooks / name
        if f.exists() and HOOK_MARK not in f.read_text(encoding="utf-8", errors="replace"):
            print(f"{f} exists and is not the kernel's: left alone")
            continue
        f.write_bytes(f'#!/bin/sh\n{HOOK_MARK}\nexec "{py}" "{me}" git {name} "$@"\n'.encode())
        f.chmod(0o755)
        print(f"installed {f}")
    return 0


def trust_cmd(args: list[str]) -> int:
    """No arguments: show each repository's trust. `<repo> additive|strict` or `default additive|strict`: set it. Refused in a
    Claude Code shell (CLAUDECODE=1): loosening the owner's approval is the owner's own act."""
    f = trust_path()
    try:
        t = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        t = {}
    if not args:
        print(f"default: {t.get('default', 'strict')}")
        for repo, level in sorted((t.get("repos") or {}).items()):
            print(f"{level:9} {repo}")
        return 0
    if len(args) != 2 or args[1] not in ("additive", "strict"):
        print("usage: adhere.py trust [<repo>|default additive|strict]")
        return 2
    if os.environ.get("CLAUDECODE") == "1":
        print("refused: a repository's trust is set by the owner, in their own terminal, not from a Claude Code session")
        return 1
    if args[0] == "default":
        t["default"] = args[1]
        said = "default"
    else:
        root = repo_root(args[0])
        if root is None:
            print(f"{args[0]} is not in a git repository")
            return 1
        t.setdefault("repos", {})[_repo_key(root)] = args[1]
        said = str(root)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(t, indent=1), encoding="utf-8")
    print(f"{said}: {args[1]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 0
    if argv[0] == "git":
        return git_hook(argv[1], argv[2:])
    if argv[0] == "trace":                      # adhere trace [repo] [--json]: the matrix, from the files and the git log
        rest = [a for a in argv[1:] if a != "--json"]
        root = repo_root(rest[0] if rest else os.getcwd())
        return trace_report(root, "--json" in argv) if root else 1
    if argv[0] == "trust":                      # adhere trust [<repo>|default additive|strict]: the owner's, never a session's
        return trust_cmd(argv[1:])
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
