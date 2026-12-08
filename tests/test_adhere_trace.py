"""Light traceability: threads of labelled statements in a repository's own files, the matrix derived from them and the git log,
and the commit-msg gate that refuses a Trace: trailer naming an ID no thread defines. Hermetic: temporary repositories only."""
import os
import subprocess
from pathlib import Path

import pytest

from claude_usage_governor import adhere

ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

CONTRACT = '''
[[thread]]
prefix = "FR"
name = "functional requirements"
files = ["docs/requirements.md"]

[[thread]]
prefix = "TD"
name = "technical design"
files = ["docs/design/*.md"]
cites = ["FR"]
'''

REQS = """# Requirements

- FR-001 The player starts within two seconds.
- **FR-002** A piece can be stopped at any bar.
Text that mentions FR-001 in passing is not a statement.
"""

DESIGN = """## Design

### TD-001 The player preloads its first bar (FR-001).
TD-002: Stopping waits for the bar line; see FR-002.
"""


def git(root, *args, check=True):
    return subprocess.run(["git", "-C", str(root), *args], check=check, capture_output=True, text=True, env=ENV)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(adhere, "HOME", tmp_path / "_adhere")
    monkeypatch.setattr(adhere, "LOG", tmp_path / "_adhere" / "log.jsonl")
    root = tmp_path / "r"
    (root / "docs" / "design").mkdir(parents=True)
    (root / ".claude").mkdir()
    (root / ".claude" / "contract.toml").write_text(CONTRACT)
    (root / "docs" / "requirements.md").write_text(REQS)
    (root / "docs" / "design" / "player.md").write_text(DESIGN)
    git(root, "init", "-q", "-b", "work")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "the player\n\nTrace: FR-001, TD-001")
    return root


def matrix(root):
    return adhere.trace(root, adhere.load_contract(root))


def test_the_contract_with_threads_loads(repo):
    assert not adhere.load_contract(repo).get("broken")


@pytest.mark.parametrize("bad", ['[[thread]]\nprefix = "fr"\n', '[[thread]]\nprefix = "FR"\nfile = ["x"]\n'])
def test_a_bad_thread_breaks_the_contract(repo, bad):
    (repo / ".claude" / "contract.toml").write_text(bad)
    assert adhere.load_contract(repo).get("broken")


def test_statements_are_the_lines_that_begin_with_an_id(repo):
    m = matrix(repo)
    assert sorted(m["statements"]) == ["FR-001", "FR-002", "TD-001", "TD-002"]       # the passing mention is not one
    assert m["statements"]["FR-002"]["at"] == "docs/requirements.md:4"
    assert m["problems"] == []


def test_citations_run_both_ways(repo):
    s = matrix(repo)["statements"]
    assert s["TD-001"]["cites"] == ["FR-001"] and s["FR-001"]["cited_by"] == ["TD-001"]
    assert s["TD-002"]["cites"] == ["FR-002"]


def test_commits_are_found_by_their_trailer(repo):
    s = matrix(repo)["statements"]
    assert len(s["FR-001"]["commits"]) == 1 and "the player" in s["FR-001"]["commits"][0]
    assert s["FR-002"]["commits"] == []


def test_problems_are_named(repo):
    (repo / "docs" / "design" / "more.md").write_text("TD-003 Something with no requirement.\nTD-004 Needs FR-009.\nTD-001 again.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "x\n\nTrace: FR-077")
    p = "\n".join(matrix(repo)["problems"])
    assert "TD-003" in p and "cites nothing in FR" in p
    assert "TD-004" in p and "FR-009, which no thread defines" in p
    assert "TD-001 defined twice" in p
    assert "traces to FR-077" in p


def test_report_prints_and_exits_by_its_problems(repo, capsys):
    assert adhere.trace_report(repo) == 0
    text = capsys.readouterr().out
    assert "== FR: functional requirements (2)" in text and "cited by  TD-001" in text and "0 problems" in text
    (repo / "docs" / "requirements.md").write_text(REQS + "- FR-001 twice\n")
    assert adhere.trace_report(repo) == 1


def test_a_repository_without_threads_says_so(tmp_path, capsys):
    root = tmp_path / "plain"
    root.mkdir()
    git(root, "init", "-q")
    assert adhere.trace_report(root) == 1 and "no threads" in capsys.readouterr().out


def test_unknown_traces(repo):
    c = adhere.load_contract(repo)
    assert adhere.unknown_traces(repo, c, "fix\n\nTrace: FR-001, TD-002") == []
    assert adhere.unknown_traces(repo, c, "fix\n\nTrace: FR-001, FR-404") == ["FR-404"]
    assert adhere.unknown_traces(repo, c, "no trailer, mentions FR-404 in prose") == []


def test_the_installed_commit_msg_hook_refuses_an_unknown_trace(repo, monkeypatch):
    assert adhere.install(str(repo)) == 0
    (repo / "notes.txt").write_text("n\n")
    git(repo, "add", "notes.txt")
    env = dict(ENV, CLAUDECODE="1")
    bad = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "n\n\nTrace: FR-404"], capture_output=True, text=True, env=env)
    assert bad.returncode != 0 and "FR-404 is defined by no thread" in bad.stderr
    good = subprocess.run(["git", "-C", str(repo), "commit", "-qm", "n\n\nTrace: FR-002"], capture_output=True, text=True, env=env)
    assert good.returncode == 0, good.stderr
    owner = subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "o\n\nTrace: FR-404"],
                           capture_output=True, text=True, env={k: v for k, v in ENV.items() if k != "CLAUDECODE"})
    assert owner.returncode == 0                                       # the owner's own commits pass
