"""Leak checks: new work must not make Windows write new copies of memory or data to disk unnoticed.

Light by design (the owner, 9 Dec 2026: "add a set of checks to governor such that new work can't generate new leaks. make it
lightish"). Metadata only: registry values, file names, counts, sizes and dates, event record ids and times. Nothing here opens a
file's contents ("do not read content - this is client sensitive"). Drift is reported, never fixed: admin changes are the owner's.

- `drift()`       the settings fixed on 2026-12-09, read from the registry (no admin needed, well under a millisecond).
- `new_dumps()`   *.dmp/*.mdmp/*.hdmp in the known folders (one level deep, never a recursive profile scan), and in each
                  directory a repository's contract lists under `dumps`; only files not seen at the last check.
- `new_shadows()` VSS event 8231 (a shadow copy was made) since the last check, by record id and time.
- `guard()`       a shell command that writes a dump or error-report setting, or makes a dump or a shadow copy, is refused;
                  an edit whose text would do the same goes to the owner (the kernel calls `guard` on it too).

C:\\Windows\\LiveKernelReports and C:\\Windows\\Minidump cannot be listed without admin, so they are watched through their
settings (FullLiveReportsMax, CrashDumpEnabled), not their folders.

State (what was seen at the last check) lives in <adhere home>/leaks.json.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

DUMP_EXT = (".dmp", ".mdmp", ".hdmp")
EVERY = 60                      # seconds between checks: the stop hook fires every turn in every session

# (hive, key, value, wanted, what it means when it drifts). value None: the key itself must be absent.
SETTINGS = [
    ("HKLM", r"SYSTEM\CurrentControlSet\Control\CrashControl\FullLiveKernelReports", "FullLiveReportsMax", 0,
     "live kernel dumps (GPU hangs) are written to C:\\Windows\\LiveKernelReports again"),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps", None, None,
     "every program's crash writes a dump again"),
    ("HKCU", r"Software\Microsoft\Windows\Windows Error Reporting\LocalDumps", None, None,
     "every program's crash writes a dump again (per user)"),
    ("HKLM", r"SOFTWARE\Microsoft\Windows\Windows Error Reporting", "Disabled", 1,
     "error reporting is on again and can queue and upload reports"),
    ("HKLM", r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management", "ClearPageFileAtShutdown", 1,
     "the page file keeps memory across shutdowns again"),
    ("HKLM", r"SYSTEM\CurrentControlSet\Control\CrashControl", "CrashDumpEnabled", 3,
     "a system crash writes more than a small dump"),
]

Reader = Callable[[str, str, "str | None"], "tuple[bool, Any]"]


def known_dirs() -> list[Path]:
    dirs = []
    if os.environ.get("LOCALAPPDATA"):
        dirs.append(Path(os.environ["LOCALAPPDATA"]) / "CrashDumps")
    if os.environ.get("APPDATA"):
        dirs.append(Path(os.environ["APPDATA"]) / "BambuStudio" / "log")
    return dirs


def _read(hive: str, key: str, value: str | None) -> tuple[bool, Any]:
    """(present, value) of a registry key or value."""
    import winreg
    root = winreg.HKEY_LOCAL_MACHINE if hive == "HKLM" else winreg.HKEY_CURRENT_USER
    try:
        with winreg.OpenKey(root, key) as h:
            return (True, None) if value is None else (True, winreg.QueryValueEx(h, value)[0])
    except OSError:
        return False, None


def drift(read: Reader | None = None) -> list[str]:
    """Each setting no longer at its fixed value, said with what that turns back on."""
    if read is None:
        if sys.platform != "win32":
            return []
        read = _read
    out = []
    for hive, key, value, wanted, means in SETTINGS:
        present, got = read(hive, key, value)
        if value is None:
            if present:
                out.append(f"{hive}\\{key} exists: {means}")
        elif not present:
            out.append(f"{hive}\\{key}\\{value} is missing (wanted {wanted}): {means}")
        elif got != wanted:
            out.append(f"{hive}\\{key}\\{value} = {got} (wanted {wanted}): {means}")
    return out


def dumps_in(d: Path) -> dict[str, list]:
    """Dump files directly in d or one level down: path -> [size, mtime]. Names and stat only; unreadable folders are skipped."""
    found: dict[str, list] = {}

    def take(e: os.DirEntry) -> None:
        try:
            if e.name.lower().endswith(DUMP_EXT) and e.is_file(follow_symlinks=False):
                s = e.stat()
                found[e.path] = [s.st_size, int(s.st_mtime)]
        except OSError:
            pass

    subs = []
    try:
        with os.scandir(d) as top:
            for e in top:
                try:
                    if e.is_dir(follow_symlinks=False):
                        subs.append(e.path)
                    else:
                        take(e)
                except OSError:
                    pass
    except OSError:
        return found
    for s in subs:
        try:
            with os.scandir(s) as inner:
                for e in inner:
                    take(e)
        except OSError:
            pass
    return found


def _size(n: float) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def new_dumps(dirs: list[Path], seen: dict[str, list]) -> tuple[list[str], dict[str, list]]:
    """Dumps new or changed since `seen`, one line per folder (count, total size, names); and the dumps there now."""
    now: dict[str, list] = {}
    for d in dirs:
        now.update(dumps_in(d))
    by_dir: dict[str, list[str]] = {}
    for p in now:
        if seen.get(p) != now[p]:
            by_dir.setdefault(str(Path(p).parent), []).append(p)
    lines = []
    for d, ps in sorted(by_dir.items()):
        names = sorted(Path(p).name for p in ps)
        lines.append(f"{len(ps)} new dump(s), {_size(sum(now[p][0] for p in ps))}, in {d}: "
                     + ", ".join(names[:5]) + (" …" if len(names) > 5 else ""))
    return lines, now


def vss_events(count: int = 20) -> list[tuple[int, str]]:
    """The latest VSS 8231 events (a shadow copy was made) as (record id, time), from the event's System part only."""
    if sys.platform != "win32":
        return []
    try:
        r = subprocess.run(["wevtutil", "qe", "Application", "/q:*[System[Provider[@Name='VSS'] and EventID=8231]]",
                            "/rd:true", f"/c:{count}", "/f:xml"], capture_output=True, text=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for ev in re.findall(r"<System>(.*?)</System>", r.stdout or "", re.S):
        rid, when = re.search(r"<EventRecordID>(\d+)</EventRecordID>", ev), re.search(r"SystemTime='([^']+)'", ev)
        if rid:
            out.append((int(rid.group(1)), when.group(1)[:19] if when else "?"))
    return out


def new_shadows(last: int | None, events: list[tuple[int, str]]) -> tuple[list[str], int | None]:
    top = max([r for r, _ in events] + ([last] if last is not None else []), default=None)
    if last is None:                             # the first check takes the history as its baseline: it is not news
        return [], top
    fresh = sorted((r, t) for r, t in events if r > last)
    if not fresh:
        return [], top
    return [f"{len(fresh)} new shadow copy event(s) (VSS 8231) at {', '.join(t for _, t in fresh)}: "
            f"a snapshot of C: keeps deleted files"], top


def check(home: Path, extra_dirs: list[Path] | None = None, *, read: Reader | None = None,
          events: list[tuple[int, str]] | None = None, dirs: list[Path] | None = None, force: bool = False) -> list[str]:
    """Everything new since the last check, one line each. At most once a minute across sessions (unless forced).
    A drift is told once and again only after it was mended and came back; the first check is the baseline for dumps."""
    state_file = home / "leaks.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not force and time.time() - state.get("at", 0) < EVERY:
        return []
    found = drift(read)
    told = set(state.get("drift", []))
    lines = [f"setting drifted: {d}" for d in found if d not in told]
    dump_lines, now = new_dumps((known_dirs() if dirs is None else dirs) + list(extra_dirs or []), state.get("dumps", {}))
    if "dumps" in state:
        lines += dump_lines
    shadow_lines, top = new_shadows(state.get("vss"), vss_events() if events is None else events)
    lines += shadow_lines
    state.update(at=time.time(), drift=found, dumps=now, vss=top)
    try:
        home.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass
    return lines


# --- the guard ---------------------------------------------------------------------------------------------------------------

REG_WRITE = re.compile(r"\breg(\.exe)?\s+(add|delete|import|copy|restore|load)\b|\b(set|new|remove|rename)-itemproperty\b|"
                       r"\b(new|remove)-item\b|\bregedit(\.exe)?\s+/s\b|winreg\.(setvalue|createkey|deletekey|deletevalue)|"
                       r"\.(setvalue|createsubkey|deletevalue|deletesubkey(tree)?)\(", re.I)
SETTING = re.compile(r"localdumps|fulllivekernelreports|fullliveReportsMax|crashdumpenabled|clearpagefileatshutdown|"
                     r"windows error reporting|alwayskeepmemorydump|\bdumpfolder\b|\bdumptype\b|\bdumpcount\b", re.I)
TOOLS = [
    (r"\bprocdump(64)?(\.exe)?\b", "procdump writes a process's memory to disk"),
    (r"\bcreatedump(\.exe)?\b", "createdump writes a process's memory to disk"),
    (r"\bminidumpwritedump\b", "MiniDumpWriteDump writes a process's memory to disk"),
    (r"\bout-minidump\b", "Out-Minidump writes a process's memory to disk"),
    (r"comsvcs(\.dll)?\W+\s*minidump", "comsvcs MiniDump writes a process's memory to disk"),
    (r"faulthandler\.(enable|dump_traceback_later|register)\([^)]*\bfile\s*=", "faulthandler output written to a file"),
    (r"\bvssadmin(\.exe)?\s+create\b|\bshadowcopy\s+call\s+create\b|\bwin32_shadowcopy\b[^\n]*\bcreate\b|"
     r"\bcheckpoint-computer\b", "a shadow copy keeps deleted files"),
    (r"\bpowercfg(\.exe)?\s+[/-]h(ibernate)?\s+on\b", "hibernation writes memory to disk"),
]


def guard(text: str) -> str | None:
    """Why a command (or the text an edit writes) would leak: it writes a dump or error-report setting, or makes a dump or a
    shadow copy. Reading those settings (reg query, Get-ItemProperty) is never refused."""
    if REG_WRITE.search(text) and SETTING.search(text):
        return "it writes a dump or error-report setting: those changes are the owner's (admin) to make"
    for pattern, why in TOOLS:
        if re.search(pattern, text, re.I):
            return f"it would leak memory or data to disk ({why})"
    return None
