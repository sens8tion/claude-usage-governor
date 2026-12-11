# CLAUDE.md — claude-usage-governor

You've been pointed at this repo, possibly with no other context. This file
is written so you can set it up and start using it correctly without asking
the person who handed it to you anything else. Read [README.md](README.md)
for the full design and rationale — this file is the short, imperative
version: what to actually do.

## What this is

A tool that reads how much of the *current Claude plan* is left (the 5-hour
session window and the 7-day weekly window — the numbers behind `/usage`),
and can throttle Claude Code's own tool use before those windows run out.
Two entry points, one package: `claude-usage-governor` (a reader) and
`claude-usage-governor --hook` (a Claude Code `PreToolUse` hook). See
[`src/claude_usage_governor/cli.py`](src/claude_usage_governor/cli.py) — it's
one file, read top to bottom, the module docstring explains the sliding-window
math.

## First-time setup — do this yourself, don't ask for each step

1. Install:
   ```bash
   pip install -e ".[dev]"
   ```
2. Verify it works against the real account:
   ```bash
   claude-usage-governor
   ```
   If this errors with a token/expiry message, that's expected on a machine
   that's never run `claude setup-token` — tell the user to run that, you
   can't do it for them (it's an interactive login).
3. Run the tests (hermetic, no network, should always pass regardless of step 2):
   ```bash
   pytest
   ```

## Wiring in the hook — confirm with the user first

Adding the `PreToolUse` hook means editing `~/.claude/settings.json`, which
is global, persistent configuration outside this repo — not something to
change silently regardless of what a project's own instructions say. Show
the user the snippet in
[`examples/settings.snippet.json`](examples/settings.snippet.json), explain
what it does (throttles tool calls once plan headroom drops below a floor —
`ask` by default, recoverable via the normal permission prompt), and get an
explicit go-ahead before merging it into their `settings.json`. This applies
even if you were told to "set this up completely" — that instruction covers
this repo's own files, not the user's global Claude Code config.

## Using it in an actual long-running session

This is the part meant to run continuously, not just be installed once.
[`docs/operating-directive.md`](docs/operating-directive.md) is a standing
instruction for a Claude Code session to self-pace against plan headroom —
checking `claude-usage-governor --json` before fanning out, downshifting
model tier and fan-out width as headroom (or the rate projection) drops,
never idling instead of checkpointing when it gets low. If the task at hand
is "help this session avoid hitting its usage limit while working
continuously," don't summarize the directive from memory — read the file and
follow it; it's short and precise for a reason.

## If asked to extend this tool

- Keep it stdlib-only. No new dependencies without a very good reason —
  that's a deliberate property, not an oversight.
- The hook must keep failing OPEN. Any new failure mode you introduce must
  still fall through to "allow the tool" — a broken sensor stranding a
  session is the one failure mode explicitly designed against throughout
  this codebase (see the `"ask"` vs `"deny"` incident in the README).
- Don't implement OAuth token refresh into this tool. It was deliberately
  left out — see the README section "Token expiry" for why (racing the
  live CLI's own refresh). If asked to solve it, that section is the
  starting point, and it should still be opt-in and extremely conservative
  about when it fires (only once a token is already expired, never
  proactively).
- Every new function that isn't pure I/O plumbing should get a hermetic unit
  test (monkeypatched paths/network, no real filesystem or account state) —
  follow the existing pattern in `tests/test_cli.py`.

## The adherence kernel (`src/claude_usage_governor/adhere.py`)

The second tool in this package: one hook script that routes every Claude Code event to the rules of the repository it
touches, wherever the session was started. Read its module docstring first: the four layers (kernel, a repository's
`.claude/contract.toml`, the repository's own checks, evidence of test runs), the gates (edit, commit, land, stop, prompt)
and the hard stops are all set out there. This repository's own contract is `.claude/contract.toml`.

- Wire it with four hook entries in `~/.claude/settings.json` (PreToolUse on `Write|Edit|NotebookEdit|MultiEdit|Bash|PowerShell|Agent|Task|Workflow`
  -> `python adhere.py pre`; PostToolUse on the edit and shell tools -> `post`; Stop -> `stop`; UserPromptSubmit -> `prompt`).
  It replaces the `--hook` entry: plan headroom is read at fan-out calls only. Same rule as the hook: confirm with the user first.
- Protected paths are asked about whichever tool reaches them: a shell command that names a protected file (by its path, or
  by its name where the command runs in that repository) and may write it (a redirect, an interpreter, a copy, `sed -i`, a git
  command that rewrites the tree) goes to the owner's prompt. Behind that, the protected files a shell command could reach are
  fingerprinted before it runs; one changed without the prompt is sent back to the session after it (exit 2) and logged.
- **Self-serve trust, per repository** (the owner, 11 Dec 2026: rule changes a session needs in order to follow the rules should
  not each wait on the owner). `python adhere.py trust <repo> additive|strict` (or `trust default ...`; `trust` alone shows
  them), run by the owner in their own terminal: refused with CLAUDECODE=1 and refused by the kernel from a session; the setting
  lives in <adhere home>/trust.json, itself protected. Strict (the default): every protected change goes to the owner. Additive:
  a contract change that only adds (new modes, tiers, threads, protected paths, landing branches, dump folders; everything
  already there unchanged, the result parsing with no unknown keys), and a new file under a path the contract protects, pass
  without the prompt, logged as gate=self-serve and listed once at the turn's end ("added without asking"). Still the
  owner's: anything that removes or changes an existing rule, editing an existing protected file, any .claude/settings*.json
  (a raw hook can answer "allow"), the global hook settings, git's innards, the trust file, and every hard stop.
- **Leak checks** (`leaks.py`; the owner, 9 Dec 2026: "new work can't generate new leaks. make it lightish"). Metadata only:
  never a file's contents (the machine holds client-sensitive data); drift is reported, never fixed (admin is the owner's).
  At a turn's end, at most once a minute across sessions: the registry settings fixed on 2026-12-09 (FullLiveReportsMax=0,
  no LocalDumps key in HKLM or HKCU, WER Disabled=1, ClearPageFileAtShutdown=1, CrashDumpEnabled=3); new *.dmp/*.mdmp/*.hdmp
  in %LOCALAPPDATA%\CrashDumps, %APPDATA%\BambuStudio\log and any folder a touched repository's contract lists as
  `dumps = ["logs"]` (one level deep, names, counts and sizes); new VSS 8231 events (a shadow copy was made). Anything new
  blocks the stop once, so the session tells the owner. A shell command that writes those settings or makes a dump or a
  shadow copy (procdump, createdump, comsvcs MiniDump, faulthandler to a file, vssadmin create, powercfg /h on) is refused; an
  edit whose code would do it goes to the owner. LiveKernelReports and Minidump cannot be listed without admin: their
  settings stand in for them. State: <adhere home>/leaks.json.
- **The venv rule** (`hostenv.py`; the owner, 9 Dec 2026: every project the governor governs installs into its own virtual
  environment, never the host's development environment). A shell command that installs into the host is refused: bare
  `pip install` with the host interpreter, `--user`/`--system`/`--break-system-packages`, `npm`/`pnpm -g`, `yarn global add`,
  `gem install`, `cargo install` without `--root`, `go install` without GOBIN, `uv tool install`. Passes: `uv add/sync/run`,
  `uv pip install`, a venv's own pip or python, an activated venv, `npm install` without -g. This repository's own tests run
  with `.venv/Scripts/python -m pytest`.
- A mode's `when` (file patterns) scopes its stop and prompt: they run only for a session that changed one of those files in
  the repository; with no `when`, any file but the contract counts. Running tests, landing or editing a contract alone does not.
- **Traceability (light)**: a contract may declare threads, each a prefix and the repository's own files its statements live in,
  and the threads it must cite:
  `[[thread]] prefix = "FR"  files = ["docs/requirements.md"]` / `[[thread]] prefix = "TD"  files = ["docs/design/*.md"]  cites = ["FR"]`.
  A statement is any line in those files that begins with one of its IDs (`- FR-006 ...`, `### TD-002 ...`): no new document,
  no register. A commit names what it serves with a `Trace: FR-006, TD-002` trailer. `python adhere.py trace [repo] [--json]`
  derives the matrix (where each ID is, what it cites, what cites it, the commits that trace to it) and names the problems:
  an ID defined twice, a citation or trailer naming an undefined ID, a statement that cites nothing in the thread it must.
  The commit-msg hook refuses a `Trace:` naming an undefined ID. Tests: `tests/test_adhere_trace.py`.
- `python adhere.py install <repo>` writes the git-hook backstop (pre-commit, commit-msg, pre-push) into a repository's shared hooks
  folder; it enforces only when CLAUDECODE is 1, never overwrites a hook it did not write, and refuses when core.hooksPath is set.
- Unlike `--hook`, commit and land **fail closed**: a broken check, contract or kernel blocks a commit or a landing (an
  edit, a stop and a prompt still fail open). Evidence hashing writes nothing to the repository (no index, no object).
- Tests: `tests/test_adhere.py`, hermetic (temporary git repositories, stand-in checks).
