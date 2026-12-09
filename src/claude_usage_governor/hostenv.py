"""Installs go into a project's virtual environment, never the host's own development environment.

The owner, 9 Dec 2026: "whatever the coding language or environment, it should use a virtual environment; rather than installing
to the host's OS development env - e.g. python venv, probably using uv", and "the venv rule should be applied to projects that
the governor is governing". The kernel calls `host_install(command)` on every shell command, in every repository it routes.

Passes: `uv add`, `uv sync`, `uv pip install` (uv wants a venv), `uv run ...`, `uv tool run`/`uvx`, an interpreter or pip inside a
venv folder (.venv, venv, env, *-venv), a command that activates a venv first, `npm install`/`npm ci` without -g, `cargo
install --root <dir>`, `go install` with GOBIN set in the same command.
Refused: bare `pip install`/`python -m pip install` with the host interpreter, `--user`, `--system`, `--break-system-packages`,
`npm/pnpm -g`, `yarn global add`, `gem install`, `cargo install` without --root, `go install` without GOBIN, `uv tool install`.
"""
from __future__ import annotations

import re

VENV_DIR = r"(?:^|[\\/\s\"'])(?:\.venv|venv|\.?env|[\w.-]+-venv|\.tox[\\/][\w.-]+|\.nox[\\/][\w.-]+)[\\/]"
ACTIVATED = re.compile(r"(?:\bsource\s+|\.\s+|&\s*)?\S*(?:\.venv|venv|\.?env)[\\/](?:bin|Scripts)[\\/]activate|\bconda\s+activate\b|"
                       r"\bpoetry\s+run\b|\bpipenv\s+run\b|\bhatch\s+run\b|\bpdm\s+run\b", re.I)
SEP = re.compile(r"&&|\|\||;|\|")

PIP = re.compile(r"(?:^|\s)(?:(\S*?)(?:python[\d.]*|py)(?:\.exe)?\s+(?:-\S+\s+)*-m\s+pip|(\S*?)pip[\d.]*(?:\.exe)?)\s+install\b", re.I)
HOST_FLAG = re.compile(r"\s--(user|system|break-system-packages)\b|\s--target\s+\S*(site-packages|program files)", re.I)
RULES = [
    (re.compile(r"\b(npm|pnpm)(\.cmd)?\s+(i|install|add|update|link)\b[^&|;]*\s(-g|--global)\b", re.I), "a global npm/pnpm install"),
    (re.compile(r"\byarn\s+global\s+add\b", re.I), "a global yarn install"),
    (re.compile(r"\bgem\s+install\b(?![^&|;]*--install-dir)", re.I), "gem install into the host's Ruby"),
    (re.compile(r"\bcargo\s+install\b(?![^&|;]*--root)", re.I), "cargo install into ~/.cargo (give --root <project dir>)"),
    (re.compile(r"\buv\s+tool\s+install\b", re.I), "uv tool install puts a tool on the host's PATH (use uvx / uv tool run)"),
    (re.compile(r"\buv\s+pip\s+install\b[^&|;]*\s--system\b", re.I), "uv pip install --system"),
]


def host_install(command: str) -> str | None:
    """Why a shell command installs into the host's development environment, or None."""
    activated = bool(ACTIVATED.search(command))
    bare = re.sub(r"'[^']*'|\"[^\"]*\"", "''", command)        # a quoted message that mentions an install is not one
    for part in SEP.split(bare):
        p = part.strip()
        if not p:
            continue
        for rule, why in RULES:
            if rule.search(p):
                return why
        if re.search(r"\bgo\s+install\b", p) and not re.search(r"\bGOBIN\s*=|\$env:GOBIN\s*=", command, re.I):
            return "go install into the host's GOPATH (set GOBIN to a project folder)"
        m = PIP.search(p)
        if not m or re.search(r"\buv\s+(pip|run|tool\s+run)\b|\buvx\b", p, re.I):
            continue
        if HOST_FLAG.search(p):
            return "pip install " + HOST_FLAG.search(p).group(0).strip() + " writes into the host's Python"
        where = (m.group(1) or m.group(2) or "")
        if re.search(VENV_DIR, " " + where, re.I) or activated:
            continue
        return "pip install with the host's Python (use the project's .venv: uv add / uv pip install, or .venv's python)"
    return None
