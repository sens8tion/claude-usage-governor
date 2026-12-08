"""Hermetic tests for the adherence kernel: temporary git repositories, stand-in checks, no network, no real account."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from claude_usage_governor import adhere

CHECK = r'''
import json, os, sys
mode = sys.argv[1]
ev = json.load(sys.stdin)
if mode == "deny":
    sys.stderr.write("not in its component"); sys.exit(2)
if mode == "denyjson":
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "leak"}}))
if mode == "block":
    print(json.dumps({"decision": "block", "reason": "end with the ledger"}))
if mode == "crash":
    raise RuntimeError("broken")
if mode == "context":
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "record the ledger"}}))
'''


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t"))


def make_repo(tmp_path, name="repo", contract=None):
    root = tmp_path / name
    root.mkdir()
    git(root, "init", "-q", "-b", "work")
    (root / "chk.py").write_text(CHECK)
    (root / "a.py").write_text("x = 1\n")
    (root / "notes.md").write_text("notes\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    if contract is not None:
        (root / ".claude").mkdir()
        (root / ".claude" / "contract.toml").write_text(contract)
    return root


LIGHT = '''
[repo]
land = ["main"]
[tiers.light]
run = "python t.py"
match = 'run_tests\\.py'
pass = '^ALL OK$'
fail = 'did not pass'
due = "commit"
when = ["*.py"]
[tiers.heavy]
match = 'heavy_tests\\.py'
pass = '^0 failed$'
due = "land"
'''


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "_adhere"
    monkeypatch.setattr(adhere, "HOME", home)
    monkeypatch.setattr(adhere, "LOG", home / "log.jsonl")
    monkeypatch.setattr(adhere, "REPOS", tmp_path)
    monkeypatch.setattr(adhere, "GLOBAL_PROTECT", [str(tmp_path / "settings.json")])
    monkeypatch.setattr(adhere, "usage", lambda tool: (None, None))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


def out(capsys):
    text = capsys.readouterr().out.strip()
    return json.loads(text.splitlines()[-1]) if text else {}


def decision(o):
    return (o.get("hookSpecificOutput") or {}).get("permissionDecision")


def edit(path, session="s"):
    return {"tool_name": "Edit", "tool_input": {"file_path": str(path)}, "session_id": session}


def bash(command, cwd, session="s", response=None):
    ev = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), "session_id": session}
    if response is not None:
        ev["tool_response"] = response
    return ev


# --------------------------------------------------------------------------- edit gate


def test_edit_check_refusal_denies(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "components"\nedit_pre = "python chk.py deny"\n')
    adhere.pre(edit(root / "a.py"))
    o = out(capsys)
    assert decision(o) == "deny" and "not in its component" in o["hookSpecificOutput"]["permissionDecisionReason"]


def test_edit_check_json_refusal_denies(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "cascade"\nedit_pre = "python chk.py denyjson"\n')
    adhere.pre(edit(root / "a.py"))
    assert decision(out(capsys)) == "deny"


def test_edit_check_fault_lets_through_and_says_so(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "components"\nedit_pre = "python chk.py crash"\n')
    adhere.pre(edit(root / "a.py"))
    o = out(capsys)
    assert decision(o) is None and "check broken, let through" in o["systemMessage"]


def test_edit_passing_prints_one_line(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "components"\nedit_pre = "python chk.py ok"\n')
    adhere.pre(edit(root / "a.py"))
    assert out(capsys)["systemMessage"] == "[adhere] repo · edit · components ok"


def test_post_edit_refusal_exits_2(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "cascade"\nedit_post = "python chk.py deny"\n')
    assert adhere.post(edit(root / "a.py")) == 2


def test_own_project_skips_delegation(tmp_path, capsys, monkeypatch):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "components"\nedit_pre = "python chk.py deny"\n')
    (root / ".claude" / "settings.json").write_text("{}")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    adhere.pre(edit(root / "a.py"))
    assert decision(out(capsys)) is None


def test_protected_paths_ask(tmp_path, capsys):
    root = make_repo(tmp_path, contract='protect = ["tools/hooks/*"]\n')
    for p in (root / ".claude" / "contract.toml", root / "tools" / "hooks" / "x.py", tmp_path / "settings.json"):
        adhere.pre(edit(p))
        assert decision(out(capsys)) == "ask", p


# --------------------------------------------------------------------------- bypass


@pytest.mark.parametrize("command", [
    "git commit --no-verify -m x", "git commit -n -m x", "git config core.hooksPath /dev/null",
    "git -c core.hooksPath=x commit -m y", "CLAUDECODE= git commit -m x", "env -u CLAUDECODE git commit -m x",
])
def test_bypass_refused(tmp_path, capsys, command):
    adhere.pre(bash(command, tmp_path))
    assert decision(out(capsys)) == "deny"


@pytest.mark.parametrize("command", [
    "git commit -am 'tidy'", "ls -n", "git commit -m 'no -n here' -a",
    "cat >> CLAUDE.md <<'EOF'\nrefuses when core.hooksPath is set; enforces when CLAUDECODE=1; never --no-verify\nEOF",
    "grep -n CLAUDECODE adhere.py", "git config --get core.hooksPath",
])
def test_mentions_and_ordinary_commands_pass(tmp_path, capsys, command):
    adhere.pre(bash(command, tmp_path))
    assert decision(out(capsys)) is None, command


# --------------------------------------------------------------------------- evidence and the commit gate


def test_commit_needs_light_then_passes_on_this_tree(tmp_path, capsys):
    root = make_repo(tmp_path, contract=LIGHT)
    (root / "a.py").write_text("x = 2\n")
    adhere.pre(bash("git commit -am change", root))
    assert decision(out(capsys)) == "deny"
    adhere.post(bash("python run_tests.py", root, response={"stdout": "proof 1\nALL OK\n", "stderr": ""}))
    assert "light pass recorded" in out(capsys)["systemMessage"]
    adhere.pre(bash("git commit -am change", root))
    o = out(capsys)
    assert decision(o) is None and "light ok" in o["systemMessage"]


def test_a_change_after_the_run_voids_it_but_a_doc_does_not(tmp_path, capsys):
    root = make_repo(tmp_path, contract=LIGHT)
    (root / "a.py").write_text("x = 2\n")
    adhere.post(bash("python run_tests.py", root, response={"stdout": "ALL OK\n"}))
    (root / "notes.md").write_text("more notes\n")
    adhere.pre(bash("git commit -am change", root))
    assert decision(out(capsys)) is None
    (root / "a.py").write_text("x = 3\n")
    adhere.pre(bash("git commit -am change", root))
    assert decision(out(capsys)) == "deny"


def test_hashing_writes_no_object(tmp_path):
    """An untracked file (a secret, say) is hashed without its content ever entering the object store."""
    root = make_repo(tmp_path, contract=LIGHT)
    (root / "secret.py").write_text("token = 'unique-content-7f3a'\n")
    blob = subprocess.run(["git", "-C", str(root), "hash-object", "secret.py"], capture_output=True, text=True).stdout.strip()
    assert adhere.tree_hash(root) and adhere.tree_hash(root, ["*.py"])
    assert subprocess.run(["git", "-C", str(root), "cat-file", "-e", blob], capture_output=True).returncode != 0


def test_failed_run_records_fail(tmp_path, capsys):
    root = make_repo(tmp_path, contract=LIGHT)
    (root / "a.py").write_text("x = 2\n")
    adhere.post(bash("python run_tests.py", root, response={"stdout": "ALL OK\n2 of 5 did not pass\n"}))
    assert "FAIL" in out(capsys)["systemMessage"]
    adhere.pre(bash("git commit -am change", root))
    assert decision(out(capsys)) == "deny"


def test_doc_only_commit_needs_no_light(tmp_path, capsys):
    root = make_repo(tmp_path, contract=LIGHT)
    (root / "notes.md").write_text("changed\n")
    adhere.pre(bash("git commit -am docs", root))
    o = out(capsys)
    assert decision(o) is None and "light not due" in o["systemMessage"]


def test_commit_check_refusal_and_fault_both_block(tmp_path, capsys):
    for mode in ("deny", "crash"):
        root = make_repo(tmp_path, name=mode, contract=f'[[mode]]\nname = "cascade"\ncommit = "python chk.py {mode}"\n')
        adhere.pre(bash("git commit -am x", root))
        assert decision(out(capsys)) == "deny", mode


def test_land_needs_heavy(tmp_path, capsys):
    root = make_repo(tmp_path, contract=LIGHT)
    adhere.pre(bash("git push origin main", root))
    assert decision(out(capsys)) == "deny"
    adhere.post(bash("python heavy_tests.py", root, response={"stdout": "0 failed\n"}))
    capsys.readouterr()
    adhere.pre(bash("git push origin main", root))
    assert decision(out(capsys)) is None
    adhere.pre(bash("git push origin work", root))
    assert decision(out(capsys)) is None


def test_broken_contract_blocks_commit(tmp_path, capsys):
    root = make_repo(tmp_path, contract="this is = = not toml")
    adhere.pre(bash("git commit -am x", root))
    assert decision(out(capsys)) == "deny"


def test_misplaced_key_breaks_the_contract(tmp_path, capsys):
    """A key written after a [table] header belongs to that table: the kernel says so, and commits stay shut."""
    root = make_repo(tmp_path, contract='[tiers.light]\nmatch = "x"\nprotect = ["a.py"]\n')
    adhere.pre(edit(root / "a.py"))
    assert "tiers.light.protect" in out(capsys)["systemMessage"]
    adhere.pre(bash("git commit -am x", root))
    assert decision(out(capsys)) == "deny"


def test_kernel_fault_at_commit_fails_closed(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "pre", lambda ev: 1 / 0)
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": type("B", (), {"read": lambda self: json.dumps(bash("git commit -m x", tmp_path)).encode()})()})())
    adhere.main(["pre"])
    assert decision(out(capsys)) == "deny"


# --------------------------------------------------------------------------- stop, prompt, refinement


def test_stop_runs_touched_repos_checks(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "cascade"\nedit_pre = "python chk.py ok"\nstop = "python chk.py block"\nprompt = "python chk.py context"\n')
    adhere.pre(edit(root / "a.py", session="x"))
    adhere.post(edit(root / "a.py", session="x"))
    capsys.readouterr()
    adhere.prompt({"session_id": "x"})
    assert "record the ledger" in out(capsys)["hookSpecificOutput"]["additionalContext"]
    adhere.stop({"session_id": "x"})
    o = out(capsys)
    assert o["decision"] == "block" and "ledger" in o["reason"]
    adhere.stop({"session_id": "x", "stop_hook_active": True})
    assert "decision" not in out(capsys)


SCOPED = ('[[mode]]\nname = "cascade"\nstop = "python chk.py block"\nprompt = "python chk.py context"\nwhen = ["music/*"]\n'
          '[[mode]]\nname = "content"\nstop = "python chk.py block"\n')


def stop_names(capsys, session):
    adhere.stop({"session_id": session})
    return out(capsys).get("reason", "")


def test_editing_only_the_contract_summons_no_mode(tmp_path, capsys):
    root = make_repo(tmp_path, contract=SCOPED)
    adhere.post(edit(root / ".claude" / "contract.toml", session="c"))
    capsys.readouterr()
    assert stop_names(capsys, "c") == ""
    adhere.prompt({"session_id": "c"})
    assert out(capsys) == {}


def test_a_mode_with_when_needs_a_covered_file(tmp_path, capsys):
    root = make_repo(tmp_path, contract=SCOPED)
    adhere.post(edit(root / "a.py", session="w"))
    capsys.readouterr()
    reason = stop_names(capsys, "w")
    assert "content" in reason and "cascade" not in reason      # no `when`: any file; `when`: only its own
    (root / "music").mkdir()
    adhere.post(edit(root / "music" / "x.music", session="w"))
    capsys.readouterr()
    assert "cascade" in stop_names(capsys, "w")


def test_tests_and_landing_alone_touch_nothing(tmp_path, capsys):
    root = make_repo(tmp_path, contract=SCOPED + LIGHT)
    adhere.post(bash("python run_tests.py", root, session="t", response={"stdout": "ALL OK"}))
    capsys.readouterr()
    assert stop_names(capsys, "t") == ""


def test_a_commit_counts_the_files_it_takes(tmp_path, capsys):
    root = make_repo(tmp_path, contract=SCOPED)
    (root / "music").mkdir()
    (root / "music" / "y.music").write_text("y\n")                # changed from a shell, not through an edit tool
    git(root, "add", "music/y.music")
    adhere.pre(bash("git commit -m y", root, session="k"))
    capsys.readouterr()
    assert "cascade" in stop_names(capsys, "k")


def test_refine_asks_for_a_contract_once(tmp_path, capsys):
    root = make_repo(tmp_path, name="bare")
    adhere.pre(edit(root / "a.py", session="y"))
    adhere.stop({"session_id": "y"})
    assert "bare has no contract" in out(capsys)["systemMessage"]
    adhere.stop({"session_id": "y"})
    assert out(capsys) == {}


def test_refine_after_three_same_refusals(tmp_path, capsys):
    root = make_repo(tmp_path, contract='[[mode]]\nname = "components"\nedit_pre = "python chk.py deny"\n')
    for _ in range(3):
        adhere.pre(edit(root / "a.py", session="z"))
    capsys.readouterr()
    adhere.stop({"session_id": "z"})
    assert "refused the same thing 3 times" in out(capsys)["systemMessage"]


# --------------------------------------------------------------------------- the git hooks


def test_git_hook_enforces_only_in_claude_shells(tmp_path, monkeypatch):
    root = make_repo(tmp_path, contract=LIGHT)
    (root / "a.py").write_text("x = 2\n")
    monkeypatch.chdir(root)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert adhere.git_hook("pre-commit") == 0
    monkeypatch.setenv("CLAUDECODE", "1")
    assert adhere.git_hook("pre-commit") == 1


def test_install_writes_hooks_and_leaves_foreign_ones(tmp_path, capsys):
    root = make_repo(tmp_path, contract=LIGHT)
    hooks = root / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-push").write_text("#!/bin/sh\necho mine\n")
    assert adhere.install(str(root)) == 0
    assert adhere.HOOK_MARK in (hooks / "pre-commit").read_text()
    assert "echo mine" in (hooks / "pre-push").read_text()


def test_installed_hook_blocks_a_real_commit_from_claude(tmp_path, monkeypatch):
    root = make_repo(tmp_path, contract=LIGHT)
    adhere.install(str(root))
    (root / "a.py").write_text("x = 9\n")
    git(root, "add", "-A")
    env = dict(os.environ, CLAUDECODE="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    r = subprocess.run(["git", "-C", str(root), "commit", "-qm", "x"], capture_output=True, text=True, env=env)
    assert r.returncode != 0 and "light" in r.stderr
    env.pop("CLAUDECODE")
    r = subprocess.run(["git", "-C", str(root), "commit", "-qm", "x"], capture_output=True, text=True, env=env)
    assert r.returncode == 0
