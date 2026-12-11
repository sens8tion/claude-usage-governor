"""Self-serve ('additive') trust per repository: rule changes that only add gates pass without the owner; anything that loosens a
rule, the hook settings, the kernel and the trust setting itself stay the owner's. Temporary repositories only."""
import json
import os

import pytest

from claude_usage_governor import adhere, leaks
from test_adhere import git, make_repo, out

BASE = '''protect = ["checks/*"]
[repo]
land = ["main"]
[[mode]]
name = "ledger"
stop = "python chk.py ok"
[tiers.light]
run = "pytest"
match = 'pytest'
pass = 'passed'
due = "commit"
'''


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "_adhere"
    monkeypatch.setattr(adhere, "HOME", home)
    monkeypatch.setattr(adhere, "LOG", home / "log.jsonl")
    monkeypatch.setattr(adhere, "REPOS", tmp_path)
    monkeypatch.setattr(adhere, "GLOBAL_PROTECT", [str(tmp_path / "settings.json")])
    monkeypatch.setattr(adhere, "usage", lambda tool: (None, None))
    monkeypatch.setattr(leaks, "check", lambda *a, **k: [])
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)


def set_trust(root, level):
    assert adhere.trust_cmd([str(root), level]) == 0


def pre(tool, ti, root, capsys, session="s"):
    capsys.readouterr()
    adhere.pre({"tool_name": tool, "tool_input": ti, "session_id": session, "cwd": str(root), "tool_use_id": "t"})
    return out(capsys)


def decision(o):
    return (o.get("hookSpecificOutput") or {}).get("permissionDecision")


def contract_path(root):
    return str(root / ".claude" / "contract.toml")


ADD_MODE = BASE + '''[[mode]]
name = "new-check"
edit_post = "python chk.py ok"
'''


def test_strict_is_the_default_and_an_additive_change_still_asks(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    assert adhere.trust_of(root) == "strict"
    assert decision(pre("Write", {"file_path": contract_path(root), "content": ADD_MODE}, root, capsys)) == "ask"


def test_in_additive_a_contract_change_that_only_adds_passes_and_is_told_at_turn_end(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    set_trust(root, "additive")
    o = pre("Write", {"file_path": contract_path(root), "content": ADD_MODE}, root, capsys)
    assert decision(o) is None and "self-serve" in o["systemMessage"] and "new-check" in o["systemMessage"]
    capsys.readouterr()
    adhere.stop({"session_id": "s"})
    told = out(capsys)
    assert "added without asking" in told["systemMessage"] and "new-check" in told["systemMessage"]
    adhere.stop({"session_id": "s"})
    assert "added without asking" not in (out(capsys).get("systemMessage") or "")      # told once


def test_an_edit_tool_change_is_worked_out_from_the_file(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    set_trust(root, "additive")
    ti = {"file_path": contract_path(root), "old_string": 'land = ["main"]', "new_string": 'land = ["main", "release"]'}
    assert decision(pre("Edit", ti, root, capsys)) is None


@pytest.mark.parametrize("old,new,said", [
    ('land = ["main"]', 'land = []', "drops repo.land"),
    ('protect = ["checks/*"]', 'protect = []', "drops protect"),
    ('stop = "python chk.py ok"', 'stop = "python -c pass"', "mode 'ledger'"),
    ("pass = 'passed'", "pass = '.*'", "tier 'light'"),
    ('due = "commit"', 'due = "land"', "tier 'light'"),
])
def test_in_additive_a_change_that_loosens_still_asks(tmp_path, capsys, old, new, said):
    root = make_repo(tmp_path, contract=BASE)
    set_trust(root, "additive")
    o = pre("Edit", {"file_path": contract_path(root), "old_string": old, "new_string": new}, root, capsys)
    assert decision(o) == "ask" and said in o["hookSpecificOutput"]["permissionDecisionReason"]


def test_removing_a_mode_or_a_tier_asks(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    set_trust(root, "additive")
    no_mode = BASE.replace('[[mode]]\nname = "ledger"\nstop = "python chk.py ok"\n', "")
    assert decision(pre("Write", {"file_path": contract_path(root), "content": no_mode}, root, capsys)) == "ask"
    no_tier = BASE.split("[tiers.light]")[0]
    assert decision(pre("Write", {"file_path": contract_path(root), "content": no_tier}, root, capsys)) == "ask"


def test_a_contract_that_would_be_broken_asks(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    set_trust(root, "additive")
    assert decision(pre("Write", {"file_path": contract_path(root), "content": BASE + "typo = 1\n"}, root, capsys)) == "ask"
    assert decision(pre("Write", {"file_path": contract_path(root), "content": BASE + "[[[\n"}, root, capsys)) == "ask"


def test_a_first_contract_is_additive(tmp_path, capsys):
    root = make_repo(tmp_path)
    set_trust(root, "additive")
    assert decision(pre("Write", {"file_path": contract_path(root), "content": BASE}, root, capsys)) is None


def test_a_new_check_script_passes_and_an_existing_one_asks(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    (root / "checks").mkdir()
    (root / "checks" / "old.py").write_text("pass\n")
    set_trust(root, "additive")
    assert decision(pre("Write", {"file_path": str(root / "checks" / "new.py"), "content": "print(1)\n"}, root, capsys)) is None
    assert decision(pre("Write", {"file_path": str(root / "checks" / "old.py"), "content": "print(1)\n"}, root, capsys)) == "ask"
    assert decision(pre("Edit", {"file_path": str(root / "checks" / "old.py"), "old_string": "pass", "new_string": "x"},
                        root, capsys)) == "ask"


def test_hook_settings_and_the_trust_file_are_never_self_serve(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE.replace('protect = ["checks/*"]', 'protect = ["checks/*", ".claude/*.json"]'))
    set_trust(root, "additive")
    new_settings = str(root / ".claude" / "settings.local.json")
    assert decision(pre("Write", {"file_path": new_settings, "content": "{}"}, root, capsys)) == "ask"
    assert decision(pre("Write", {"file_path": str(tmp_path / "settings.json"), "content": "{}"}, root, capsys)) == "ask"
    assert decision(pre("Write", {"file_path": str(adhere.trust_path()), "content": "{}"}, root, capsys)) == "ask"


def test_trust_is_per_repository_with_a_default(tmp_path):
    a, b = make_repo(tmp_path, "a", BASE), make_repo(tmp_path, "b", BASE)
    set_trust(a, "additive")
    assert (adhere.trust_of(a), adhere.trust_of(b)) == ("additive", "strict")
    assert adhere.trust_cmd(["default", "additive"]) == 0
    set_trust(a, "strict")
    assert (adhere.trust_of(a), adhere.trust_of(b)) == ("strict", "additive")


def test_a_session_cannot_set_trust(tmp_path, capsys, monkeypatch):
    root = make_repo(tmp_path, contract=BASE)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert adhere.trust_cmd([str(root), "additive"]) == 1
    assert adhere.trust_of(root) == "strict"
    for cmd in [f"python adhere.py trust {root} additive", "python -m claude_usage_governor.adhere trust default additive"]:
        assert decision(pre("Bash", {"command": cmd}, root, capsys)) == "deny"
    assert decision(pre("Bash", {"command": "python adhere.py trust"}, root, capsys)) is None     # reading it is fine
    for quoting in ["cat > notes.md <<'EOF'\nAdd `adhere.py trust <repo> additive`\nEOF",              # quoting it is fine
                    "echo 'adhere.py trust x additive'"]:
        o = pre("Bash", {"command": quoting}, root, capsys)
        assert "trust" not in json.dumps(o.get("hookSpecificOutput") or {})


def test_a_shell_write_to_the_trust_file_asks(tmp_path, capsys):
    root = make_repo(tmp_path, contract=BASE)
    cmd = f"echo {{}} > {adhere.trust_path().as_posix()}"
    assert decision(pre("Bash", {"command": cmd}, root, capsys)) == "ask"
