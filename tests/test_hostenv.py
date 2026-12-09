"""The venv rule: installs go into a project's virtual environment, never the host's development environment."""
import json

import pytest

from claude_usage_governor import adhere
from claude_usage_governor.hostenv import host_install


@pytest.mark.parametrize("command", [
    "pip install requests",
    "pip3 install -r requirements.txt",
    "python -m pip install numpy",
    "py -3.12 -m pip install numpy",
    r"C:\Python313\python.exe -m pip install rich",
    "pip install --user black",
    ".venv/Scripts/pip install --break-system-packages x",
    "uv pip install --system httpx",
    "uv tool install ruff",
    "npm install -g typescript",
    "pnpm add --global vite",
    "yarn global add serve",
    "gem install rails",
    "cargo install ripgrep",
    "go install golang.org/x/tools/gopls@latest",
    "cd proj && pip install -e .",
])
def test_an_install_into_the_host_is_refused(command):
    assert host_install(command)


@pytest.mark.parametrize("command", [
    "uv add requests",
    "uv sync",
    "uv pip install -e .",
    "uv run pytest",
    "uvx ruff check",
    ".venv/Scripts/python -m pip install -e .",
    r".venv\Scripts\pip.exe install rich",
    "venv/bin/pip install flask",
    "source .venv/bin/activate && pip install flask",
    r".venv\Scripts\activate; pip install flask",
    "poetry run pip install x",
    "npm install",
    "npm ci",
    "npm install --save-dev vitest",
    "cargo install --root .tools just",
    "GOBIN=$PWD/bin go install golang.org/x/tools/gopls@latest",
    "pip list",
    "pip show requests",
    "python -m pytest -q",
    "git commit -m 'pip install docs'",
])
def test_a_venv_install_or_no_install_passes(command):
    assert host_install(command) is None, command


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_the_kernel_refuses_a_host_install_in_any_repository(tool, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "HOME", tmp_path / "home")
    monkeypatch.setattr(adhere, "LOG", tmp_path / "home" / "log.jsonl")
    ev = {"tool_name": tool, "tool_input": {"command": "pip install requests"}, "session_id": "s-venv",
          "cwd": str(tmp_path), "tool_use_id": "t-venv"}
    assert adhere.pre(ev) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "uv add" in out["permissionDecisionReason"]
