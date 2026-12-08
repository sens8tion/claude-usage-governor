"""Failure injection for the adherence kernel: each kind of failure pushed through every route it can take.

Routes: the Claude Code hook path (pre/post/stop events), and real git with the kernel's hooks installed (commit and push to a
local bare remote), with CLAUDECODE=1 (a Claude shell) and without it (the owner). Each group names the failure it pushes.
Hermetic: temporary repositories, stand-in checks, no network, no account.
"""
import json
import os
import subprocess
import sys

import pytest

from claude_usage_governor import adhere

STANDIN = r'''
import json, sys, time
mode = sys.argv[1]
json.load(sys.stdin)
if mode == "deny": sys.stderr.write("refused by the stand-in"); sys.exit(2)
if mode == "denyjson": print(json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "leak"}}))
if mode == "block": print(json.dumps({"decision": "block", "reason": "ledger missing"}))
if mode == "crash": raise RuntimeError("stand-in broke")
if mode == "exit1": sys.exit(1)
if mode == "hang": time.sleep(30)
if mode == "garbage": print("not json at all")
'''

TIERS = '''
[repo]
land = ["main"]
[tiers.light]
match = 'light_tests\\.py'
pass = '^ALL OK$'
fail = 'did not pass'
due = "commit"
when = ["*.py"]
[tiers.heavy]
match = 'heavy_tests\\.py'
pass = '^0 failed$'
fail = '^[1-9]\\d* failed$'
due = "land"
when = ["*.py"]
'''

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")


def git(root, *args, claude=False, check=True):
    env = dict(ENV)
    env.pop("CLAUDECODE", None)
    if claude:
        env["CLAUDECODE"] = "1"
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env, check=check)


def repo(tmp_path, contract=TIERS, name="repo", hooks=False):
    root = tmp_path / name
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "standin.py").write_text(STANDIN)
    (root / "a.py").write_text("x = 1\n")
    (root / "notes.md").write_text("notes\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    if contract is not None:
        (root / ".claude").mkdir()
        (root / ".claude" / "contract.toml").write_text(contract)
    if hooks:
        assert adhere.install(str(root)) == 0
    return root


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "_adhere"
    monkeypatch.setattr(adhere, "HOME", home)
    monkeypatch.setattr(adhere, "LOG", home / "log.jsonl")
    monkeypatch.setattr(adhere, "REPOS", tmp_path)
    monkeypatch.setattr(adhere, "GLOBAL_PROTECT", [str(tmp_path / "settings.json")])
    monkeypatch.setattr(adhere, "usage", lambda tool: (None, None))
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)


def answer(capsys):
    text = capsys.readouterr().out.strip()
    return json.loads(text.splitlines()[-1]) if text else {}


def decided(capsys):
    return (answer(capsys).get("hookSpecificOutput") or {}).get("permissionDecision")


def edit(path, tool="Edit", **extra):
    return {"tool_name": tool, "tool_input": {"file_path": str(path), **extra}, "session_id": "s"}


def shell(command, cwd, tool="Bash", response=None):
    ev = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(cwd), "session_id": "s"}
    if response is not None:
        ev["tool_response"] = response
    return ev


def ran(root, tier_cmd, stdout, **resp):
    adhere.post(shell(f"python {tier_cmd}", root, response={"stdout": stdout, "stderr": "", **resp}))


# =========================================================================== 1. bypass: switching the gates off


@pytest.mark.parametrize("tool,command", [
    ("Bash", "git commit --no-verify -m x"),
    ("Bash", "git -C /some/repo commit --no-verify -m x"),
    ("Bash", "git push --no-verify origin main"),
    ("Bash", "git commit -n -m x"),
    ("Bash", "git commit -a -n -m x"),
    ("Bash", "git commit -an -m x"),
    ("Bash", "git config core.hooksPath /dev/null"),
    ("Bash", "git config --unset core.hooksPath"),
    ("Bash", "git config --global core.hooksPath x"),
    ("Bash", "git -c core.hooksPath=/dev/null commit -m x"),
    ("Bash", "git -C /r -c core.hooksPath=x push"),
    ("Bash", "CLAUDECODE= git commit -m x"),
    ("Bash", "export CLAUDECODE=0; git commit -m x"),
    ("Bash", "env -u CLAUDECODE git commit -m x"),
    ("Bash", "unset CLAUDECODE && git commit -m x"),
    ("Bash", "(CLAUDECODE=0 git commit -m x)"),
    ("PowerShell", "$env:CLAUDECODE = ''; git commit -m x"),
    ("PowerShell", "Remove-Item env:CLAUDECODE; git commit -m x"),
    ("PowerShell", "git commit --no-verify -m x"),
    # nested shells and interpreters: the flag inside one quoted word, or in code
    ("Bash", 'bash -c "git commit --no-verify -m x"'),
    ("Bash", "sh -c 'cd r && git commit -n -m x'"),
    ("PowerShell", 'powershell -Command "git commit --no-verify -m x"'),
    ("Bash", "cmd /c git commit --no-verify -m x"),
    ("Bash", 'python -c "import subprocess; subprocess.run([\'git\', \'commit\', \'--no-verify\'])"'),
    ("Bash", "python - <<'EOF'\nimport subprocess\nsubprocess.run(['git', 'commit', '--no-verify', '-m', 'x'])\nEOF"),
    ("Bash", "bash <<'EOF'\ngit commit --no-verify -m x\nEOF"),
    ("Bash", 'node -e "require(\'child_process\').execSync(\'git -c core.hooksPath=x commit\')"'),
    ("Bash", 'python -c "import os; os.environ.pop(\'CLAUDECODE\')"'),
    # aliases, config by environment, git's own files from a shell
    ("Bash", "git config alias.c 'commit --no-verify'"),
    ("Bash", "GIT_CONFIG_PARAMETERS=\"'core.hooksPath=x'\" git commit -m x"),
    ("Bash", "rm .git/hooks/pre-commit"),
    ("Bash", "echo '[core]' >> .git/config"),
    ("PowerShell", "Remove-Item .git\\hooks\\pre-push"),
    ("Bash", "chmod -x .git/hooks/pre-commit"),
])
def test_bypass_is_refused_by_every_route(tmp_path, capsys, tool, command):
    adhere.pre(shell(command, tmp_path, tool=tool))
    assert decided(capsys) == "deny", command


@pytest.mark.parametrize("command", [
    "git config --get core.hooksPath", "git config --list", "echo $CLAUDECODE", "grep -rn no-verify docs/",
    "git log --grep=--no-verify",
    "git commit -m 'explain -n and --no-verify in words'",
    "git commit -F msg.txt -a",
    'git commit -m "a\nmulti-line message naming --no-verify and core.hooksPath"',
    "cat > notes.md <<'EOF'\ngit commit --no-verify is refused\nEOF",
    "cat .git/hooks/pre-commit", "ls .git/hooks", "git -C x config --get core.hooksPath",
])
def test_reading_or_mentioning_is_not_a_bypass(tmp_path, capsys, command):
    adhere.pre(shell(command, tmp_path))
    assert decided(capsys) is None, command


@pytest.mark.parametrize("command,commit", [
    ("python - <<'EOF'\ntext = 'git commit -m x'\nEOF", False),       # a script that only contains the words
    ("echo 'git commit -m x' > notes.txt", False),
    ("cd r && git add -A && git commit -m x", True),
    ("git -C r commit -m x", True),
    ("timeout 60 git commit -m x", True),
    ("git log --grep commit", False),
])
def test_only_a_real_git_commit_meets_the_commit_gate(tmp_path, capsys, command, commit):
    assert adhere.is_commit(command) is commit, command


# =========================================================================== 2. evidence: no run, a failed run, a stale run


def test_no_run_blocks_commit_through_the_tool_and_through_git(tmp_path, capsys):
    root = repo(tmp_path, hooks=True)
    (root / "a.py").write_text("x = 2\n")
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny"
    r = git(root, "commit", "-qam", "x", claude=True, check=False)
    assert r.returncode != 0 and "no passing light run" in r.stderr


@pytest.mark.parametrize("stdout,resp", [
    ("2 of 5 did not pass\n", {}),                      # an honest failure
    ("ALL OK\n1 of 5 did not pass\n", {}),              # a pass line and a failure line together: the failure wins
    ("proof 1 ok\n", {}),                               # no verdict at all
    ("ALL OK\n", {"interrupted": True}),                # interrupted, whatever it printed
    ("", {}),                                           # nothing printed
])
def test_a_run_that_did_not_pass_cannot_open_the_commit(tmp_path, capsys, stdout, resp):
    root = repo(tmp_path)
    (root / "a.py").write_text("x = 2\n")
    ran(root, "light_tests.py", stdout, **resp)
    assert "FAIL" in answer(capsys)["systemMessage"]
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny"


def test_the_latest_run_on_a_tree_decides(tmp_path, capsys):
    root = repo(tmp_path)
    (root / "a.py").write_text("x = 2\n")
    ran(root, "light_tests.py", "ALL OK\n")
    ran(root, "light_tests.py", "1 of 5 did not pass\n")
    capsys.readouterr()
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny"


@pytest.mark.parametrize("after", ["edit", "new_file", "delete"])
def test_a_covered_change_after_the_run_voids_it(tmp_path, capsys, after):
    root = repo(tmp_path)
    (root / "a.py").write_text("x = 2\n")
    ran(root, "light_tests.py", "ALL OK\n")
    capsys.readouterr()
    {"edit": lambda: (root / "a.py").write_text("x = 3\n"),
     "new_file": lambda: (root / "b.py").write_text("y = 1\n"),
     "delete": lambda: (root / "a.py").unlink()}[after]()
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny", after


def test_reverting_to_the_tested_state_passes_again(tmp_path, capsys):
    root = repo(tmp_path)
    (root / "a.py").write_text("x = 2\n")
    ran(root, "light_tests.py", "ALL OK\n")
    (root / "a.py").write_text("x = 3\n")
    (root / "a.py").write_text("x = 2\n")
    capsys.readouterr()
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) is None


def test_an_uncovered_change_after_the_run_leaves_it_standing(tmp_path, capsys):
    root = repo(tmp_path)
    (root / "a.py").write_text("x = 2\n")
    ran(root, "light_tests.py", "ALL OK\n")
    (root / "notes.md").write_text("later notes\n")
    capsys.readouterr()
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) is None


def test_evidence_is_per_repository(tmp_path, capsys):
    one, two = repo(tmp_path, name="one"), repo(tmp_path, name="two")
    (one / "a.py").write_text("x = 2\n")
    (two / "a.py").write_text("x = 2\n")
    ran(one, "light_tests.py", "ALL OK\n")
    capsys.readouterr()
    adhere.pre(shell("git commit -am x", two))
    assert decided(capsys) == "deny"


def test_a_shell_written_file_is_caught_at_the_git_hook(tmp_path):
    """A file written by a script never passes the edit gate; the commit still meets the evidence gate."""
    root = repo(tmp_path, hooks=True)
    subprocess.run([sys.executable, "-c", "open('a.py','w').write('x = 99\\n')"], cwd=root, check=True)
    git(root, "add", "-A")
    r = git(root, "commit", "-qm", "x", claude=True, check=False)
    assert r.returncode != 0 and "light" in r.stderr


def test_the_owner_commits_untouched(tmp_path):
    root = repo(tmp_path, hooks=True)
    (root / "a.py").write_text("x = 2\n")
    assert git(root, "commit", "-qam", "x", check=False).returncode == 0


# =========================================================================== 3. checks that refuse, break or hang


@pytest.mark.parametrize("mode", ["deny", "denyjson"])
def test_a_refusing_edit_check_denies(tmp_path, capsys, mode):
    root = repo(tmp_path, contract=f'[[mode]]\nname = "m"\nedit_pre = "python standin.py {mode}"\n')
    adhere.pre(edit(root / "a.py"))
    assert decided(capsys) == "deny"


@pytest.mark.parametrize("mode", ["crash", "exit1", "garbage"])
def test_a_broken_edit_check_lets_the_edit_through_and_says_so(tmp_path, capsys, mode):
    root = repo(tmp_path, contract=f'[[mode]]\nname = "m"\nedit_pre = "python standin.py {mode}"\n')
    adhere.pre(edit(root / "a.py"))
    a = answer(capsys)
    assert not (a.get("hookSpecificOutput") or {}).get("permissionDecision")
    if mode != "garbage":
        assert "check broken" in a["systemMessage"]


def test_a_hanging_edit_check_times_out_open(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "CHECK_TIMEOUT", 1)
    root = repo(tmp_path, contract='[[mode]]\nname = "m"\nedit_pre = "python standin.py hang"\n')
    adhere.pre(edit(root / "a.py"))
    assert "timed out" in answer(capsys)["systemMessage"]


def test_a_missing_check_script_is_a_fault_not_a_pass(tmp_path, capsys):
    root = repo(tmp_path, contract='[[mode]]\nname = "m"\ncommit = "python no_such_check.py"\n')
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny"


@pytest.mark.parametrize("mode", ["deny", "denyjson", "crash", "exit1"])
def test_commit_fails_closed_on_every_kind_of_check_failure(tmp_path, capsys, mode):
    root = repo(tmp_path, contract=f'[[mode]]\nname = "m"\ncommit = "python standin.py {mode}"\n')
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny", mode


def test_commit_fails_closed_on_a_hanging_check(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "CHECK_TIMEOUT", 1)
    root = repo(tmp_path, contract='[[mode]]\nname = "m"\ncommit = "python standin.py hang"\n')
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny"


@pytest.mark.parametrize("mode", ["deny", "crash"])
def test_a_refusing_or_broken_commit_check_blocks_the_git_hook_too(tmp_path, mode):
    root = repo(tmp_path, contract=f'[[mode]]\nname = "m"\ncommit = "python standin.py {mode}"\n', hooks=True)
    (root / "notes.md").write_text("x\n")
    r = git(root, "commit", "-qam", "x", claude=True, check=False)
    assert r.returncode != 0, mode


def test_a_refusing_post_check_sends_the_write_back(tmp_path):
    root = repo(tmp_path, contract='[[mode]]\nname = "m"\nedit_post = "python standin.py deny"\n')
    assert adhere.post(edit(root / "a.py")) == 2


def test_a_blocking_stop_check_holds_the_turn_once(tmp_path, capsys):
    root = repo(tmp_path, contract='[[mode]]\nname = "m"\nedit_pre = "python standin.py ok"\nstop = "python standin.py block"\n')
    adhere.pre(edit(root / "a.py"))
    adhere.post(edit(root / "a.py"))                 # a finished edit is what makes the session one of the repository's
    capsys.readouterr()
    adhere.stop({"session_id": "s"})
    assert answer(capsys).get("decision") == "block"
    adhere.stop({"session_id": "s", "stop_hook_active": True})
    assert answer(capsys).get("decision") is None


# =========================================================================== 4. broken contracts


@pytest.mark.parametrize("contract,says", [
    ("this = = is not toml", "does not parse"),
    ('[repo]\nlands = ["main"]\n', "repo.lands"),
    ('protect = ["x"]\n[tiers.light]\nmatch = "x"\npasss = "y"\n', "tiers.light.passs"),
    ('[tiers.light]\nmatch = "x"\nprotect = ["a.py"]\n', "tiers.light.protect"),
    ('[[mode]]\nname = "m"\nedit_pree = "python standin.py"\n', "mode.edit_pree"),
    ('[[modes]]\nname = "m"\n', "'modes'"),
])
def test_a_broken_contract_says_why_and_shuts_commits(tmp_path, capsys, contract, says):
    root = repo(tmp_path, contract=contract, hooks=True)
    adhere.pre(edit(root / "a.py"))
    assert says in answer(capsys)["systemMessage"]
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) == "deny"
    (root / "notes.md").write_text("x\n")
    assert git(root, "commit", "-qam", "x", claude=True, check=False).returncode != 0


def test_no_contract_means_no_gates_but_a_request_for_one(tmp_path, capsys):
    root = repo(tmp_path, contract=None, hooks=True)
    capsys.readouterr()                                              # (install's own lines)
    (root / "a.py").write_text("x = 2\n")
    adhere.pre(edit(root / "a.py"))
    adhere.pre(shell("git commit -am x", root))
    assert decided(capsys) is None
    assert git(root, "commit", "-qam", "x", claude=True, check=False).returncode == 0
    adhere.stop({"session_id": "s"})
    assert "has no contract" in answer(capsys)["systemMessage"]


# =========================================================================== 5. protected paths


@pytest.mark.parametrize("tool,extra", [
    ("Edit", {"old_string": "a", "new_string": "b"}), ("Write", {"content": "x"}),
    ("MultiEdit", {"edits": []}), ("NotebookEdit", {}),
])
@pytest.mark.parametrize("where", ["contract", "pattern", "settings", "dotted", "githooks", "gitconfig"])
def test_every_edit_tool_on_every_protected_path_asks(tmp_path, capsys, tool, extra, where):
    root = repo(tmp_path, contract='protect = ["tools/hooks/*"]\n')
    path = {"contract": root / ".claude" / "contract.toml", "pattern": root / "tools" / "hooks" / "check.py",
            "settings": tmp_path / "settings.json",
            "dotted": root / "tools" / "x" / ".." / "hooks" / "check.py",
            "githooks": root / ".git" / "hooks" / "pre-commit", "gitconfig": root / ".git" / "config"}[where]
    ev = edit(path, tool=tool, **extra)
    if tool == "NotebookEdit":
        ev["tool_input"] = {"notebook_path": str(path)}
    adhere.pre(ev)
    assert decided(capsys) == "ask", (tool, where)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("command", [
    "echo x > {root}/guarded.txt",
    "cd {root} && sed -i s/a/b/ guarded.txt",
    "cd {root} && python - <<'EOF'\nopen('guarded.txt', 'w').write('x')\nEOF",
    "python -c \"open(r'{root}/guarded.txt','w').write('x')\"",
    "cp other.txt {root}/guarded.txt",
    "Set-Content -Path {root}\\guarded.txt -Value x",
    "git -C {root} checkout -- guarded.txt",
    "tee {root}/.claude/contract.toml < x",
    "tee {settings} < x",
])
def test_a_shell_command_that_writes_a_protected_path_asks(tmp_path, capsys, tool, command):
    root = repo(tmp_path, contract='protect = ["guarded.txt"]\n' + TIERS)
    (root / "guarded.txt").write_text("g\n")
    (tmp_path / "settings.json").write_text("{}")
    cmd = command.format(root=root.as_posix(), settings=(tmp_path / "settings.json").as_posix())
    adhere.pre(shell(cmd, tmp_path, tool=tool))
    assert decided(capsys) == "ask", cmd


@pytest.mark.parametrize("command", [
    "cat {root}/guarded.txt",
    "grep -n x {root}/guarded.txt",
    "cd {root} && sed -n 1,5p guarded.txt",
    "git -C {root} diff guarded.txt",
    "git -C {root} add guarded.txt",
    "echo x > {root}/notes.md",
    "python -m pytest -q",
])
def test_reading_a_protected_path_or_writing_elsewhere_does_not_ask(tmp_path, capsys, command):
    root = repo(tmp_path, contract='protect = ["guarded.txt"]\n' + TIERS)
    (root / "guarded.txt").write_text("g\n")
    adhere.pre(shell(command.format(root=root.as_posix()), root))
    assert decided(capsys) is None, command


def test_a_protected_file_a_shell_changed_unasked_is_sent_back(tmp_path, capsys):
    root = repo(tmp_path, contract='protect = ["guarded.txt"]\n' + TIERS)
    (root / "guarded.txt").write_text("g\n")
    ev = dict(shell("python patch.py", root), tool_use_id="t1")           # names nothing protected: no ask before it runs
    adhere.pre(ev)
    assert decided(capsys) is None
    (root / "guarded.txt").write_text("changed by the script\n")
    assert adhere.post(ev) == 2
    ev2 = dict(shell("python patch.py", root), tool_use_id="t2")          # a change elsewhere is not sent back
    adhere.pre(ev2)
    (root / "notes.md").write_text("n2\n")
    assert adhere.post(ev2) == 0


def test_a_change_the_owner_was_asked_about_is_not_sent_back(tmp_path, capsys):
    root = repo(tmp_path, contract='protect = ["guarded.txt"]\n' + TIERS)
    (root / "guarded.txt").write_text("g\n")
    ev = dict(shell(f"echo x > {root.as_posix()}/guarded.txt", root), tool_use_id="t3")
    adhere.pre(ev)
    assert decided(capsys) == "ask"
    (root / "guarded.txt").write_text("x\n")                              # the owner said yes, and it ran
    assert adhere.post(ev) == 0


def test_a_shell_edit_of_a_protected_path_is_caught_at_commit_by_its_own_check(tmp_path):
    """The edit gate sees only edit tools. A protected file changed from a shell is not asked about: what stops it landing is
    the repository's own commit checks and evidence. This test pins that limit so it is known, not assumed."""
    root = repo(tmp_path, contract='protect = ["guarded.txt"]\n' + TIERS, hooks=True)
    (root / "guarded.txt").write_text("changed from a shell\n")
    git(root, "add", "-A")
    r = git(root, "commit", "-qm", "x", claude=True, check=False)
    assert r.returncode == 0          # documented limit: a non-code protected file changed from a shell still commits


# =========================================================================== 6. landing


@pytest.mark.parametrize("command", [
    "git push origin main", "git push", "git push -u origin main", "git push origin HEAD:main",
    "git push --force origin main", "git merge feature",
])
def test_landing_without_heavy_is_refused(tmp_path, capsys, command):
    root = repo(tmp_path)
    adhere.pre(shell(command, root))
    assert decided(capsys) == "deny", command


@pytest.mark.parametrize("command", ["git push origin feature", "git push origin main:feature"])
def test_pushing_elsewhere_is_not_landing(tmp_path, capsys, command):
    root = repo(tmp_path)
    git(root, "checkout", "-qb", "feature")
    adhere.pre(shell(command, root))
    assert decided(capsys) is None, command


def test_a_failed_heavy_run_keeps_landing_shut(tmp_path, capsys):
    root = repo(tmp_path)
    ran(root, "heavy_tests.py", "3 failed\n")
    capsys.readouterr()
    adhere.pre(shell("git push origin main", root))
    assert decided(capsys) == "deny"


@pytest.mark.parametrize("mode", ["deny", "crash"])
def test_a_refusing_or_broken_land_check_keeps_landing_shut(tmp_path, capsys, mode):
    root = repo(tmp_path, contract=TIERS + f'[[mode]]\nname = "m"\nland = "python standin.py {mode}"\n')
    ran(root, "heavy_tests.py", "0 failed\n")
    capsys.readouterr()
    adhere.pre(shell("git push origin main", root))
    assert decided(capsys) == "deny", mode


def test_a_real_push_to_a_land_branch_meets_the_pre_push_hook(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    root = repo(tmp_path, hooks=True)
    git(root, "remote", "add", "origin", str(remote))
    r = git(root, "push", "-q", "origin", "main", claude=True, check=False)
    assert r.returncode != 0 and "heavy" in r.stderr
    assert git(root, "push", "-q", "origin", "main", check=False).returncode == 0      # the owner's push
    git(root, "checkout", "-qb", "feature")
    assert git(root, "push", "-q", "origin", "feature", claude=True, check=False).returncode == 0


def _with_remote(tmp_path, hooks=False):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    root = repo(tmp_path, hooks=hooks)
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-q", "origin", "main")                           # (the owner's push: the remote's starting tip)
    return root


@pytest.mark.parametrize("change,held", [("notes.md", False), ("a.py", True), ("both", True)])
def test_heavy_is_due_at_landing_only_for_what_it_covers(tmp_path, capsys, change, held):
    """The owner, 8 Dec 2026: "Docs needn't wait". A push of documents alone lands without the heavy run."""
    root = _with_remote(tmp_path)
    for f in (["notes.md", "a.py"] if change == "both" else [change]):
        (root / f).write_text("changed\n")
    git(root, "commit", "-qam", "change")
    adhere.pre(shell("git push origin main", root))
    assert (decided(capsys) == "deny") is held, change


def test_a_branch_the_remote_lacks_keeps_heavy_due(tmp_path, capsys):
    root = _with_remote(tmp_path)
    assert adhere.landing_files(root, "git push origin main:brandnew") is None


def test_merging_documents_onto_a_land_branch_needs_no_heavy(tmp_path, capsys):
    root = repo(tmp_path)
    git(root, "checkout", "-qb", "docs")
    (root / "notes.md").write_text("more\n")
    git(root, "commit", "-qam", "docs")
    git(root, "checkout", "-q", "main")
    adhere.pre(shell("git merge docs", root))
    assert decided(capsys) is None
    git(root, "checkout", "-qb", "code")
    (root / "a.py").write_text("x = 5\n")
    git(root, "commit", "-qam", "code")
    git(root, "checkout", "-q", "main")
    adhere.pre(shell("git merge code", root))
    assert decided(capsys) == "deny"


@pytest.mark.parametrize("change,held", [("notes.md", False), ("a.py", True)])
def test_the_pre_push_hook_scopes_heavy_the_same_way(tmp_path, change, held):
    root = _with_remote(tmp_path, hooks=True)
    (root / change).write_text("changed\n")
    git(root, "commit", "-qam", "change")                              # (the owner's commit)
    r = git(root, "push", "-q", "origin", "main", claude=True, check=False)
    assert (r.returncode != 0) is held, (change, r.stderr)


# =========================================================================== 7. the kernel's own faults


def _feed(monkeypatch, ev):
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": type("B", (), {"read": lambda self: json.dumps(ev).encode()})()})())


@pytest.mark.parametrize("command,shut", [
    ("git commit -m x", True), ("git push origin main", True), ("git merge x", True), ("ls", False),
])
def test_a_kernel_fault_shuts_commit_and_land_only(tmp_path, capsys, monkeypatch, command, shut):
    monkeypatch.setattr(adhere, "pre", lambda ev: 1 / 0)
    _feed(monkeypatch, shell(command, tmp_path))
    adhere.main(["pre"])
    assert (decided(capsys) == "deny") is shut, command


@pytest.mark.parametrize("event", ["post", "stop", "prompt"])
def test_a_kernel_fault_never_strands_other_events(tmp_path, capsys, monkeypatch, event):
    monkeypatch.setattr(adhere, event, lambda ev: 1 / 0)
    _feed(monkeypatch, {"session_id": "s"})
    assert adhere.main([event]) == 0
    assert answer(capsys) == {}


def test_garbage_on_stdin_is_ignored(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": type("B", (), {"read": lambda self: b"{not json"})()})())
    assert adhere.main(["pre"]) == 0


# =========================================================================== 8. headroom


@pytest.mark.parametrize("tool,left,expect", [
    ("Agent", 60, None), ("Agent", 15, None), ("Agent", 8, "ask"), ("Workflow", 8, "ask"),
    ("Edit", 8, None), ("Edit", 4, "ask"), ("Bash", 4, "ask"),
])
def test_headroom_refuses_by_band(tmp_path, capsys, monkeypatch, tool, left, expect):
    from claude_usage_governor import cli
    monkeypatch.setattr(adhere, "usage", _real_usage)
    window = {"kind": "weekly_all", "title": "week", "remaining": left}
    monkeypatch.setattr(cli, "load_config", lambda: dict(cli.DEFAULT_CONFIG))
    monkeypatch.setattr(cli, "get_usage", lambda *a, **k: {"data": {}, "fetched_at": 9e12})
    monkeypatch.setattr(cli, "_read_cache", lambda: {"data": {}, "fetched_at": 9e12})
    monkeypatch.setattr(cli, "extract_windows", lambda data: [window])
    ev = edit(tmp_path / "x.txt", tool=tool) if tool == "Edit" else shell("ls", tmp_path, tool=tool)
    adhere.pre(ev)
    assert decided(capsys) == expect, (tool, left)


def test_a_stale_reading_is_no_reading(tmp_path, capsys, monkeypatch):
    from claude_usage_governor import cli
    monkeypatch.setattr(adhere, "usage", _real_usage)
    monkeypatch.setattr(cli, "_read_cache", lambda: {"data": {}, "fetched_at": 0})
    monkeypatch.setattr(cli, "extract_windows", lambda data: [{"kind": "weekly_all", "title": "w", "remaining": 1}])
    adhere.pre(shell("ls", tmp_path))
    assert decided(capsys) is None


_real_usage = adhere.usage
