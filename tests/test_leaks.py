"""Leak checks: settings drift, new dumps, new shadow copies, and the guard. Stand-ins only: a fake registry, empty files in a
temporary folder, synthetic event lists. Nothing reads the machine's own dumps or reports."""
import json
import os
import time

import pytest

from claude_usage_governor import adhere, leaks

FIXED = {("HKLM", s[1], s[2]): (s[2] is not None, s[3]) for s in leaks.SETTINGS}   # every setting at its fix


def reader(**changes):
    table = dict(FIXED)
    for name, v in changes.items():
        for k in table:
            if (k[2] or k[1].rsplit("\\", 1)[-1]) == name:
                table[k] = v

    def read(hive, key, value):
        return table.get(("HKLM", key, value), (False, None))
    return read


def test_settings_at_their_fix_show_no_drift():
    assert leaks.drift(reader()) == []


@pytest.mark.parametrize("name,state,said", [
    ("FullLiveReportsMax", (True, 2), "FullLiveReportsMax = 2 (wanted 0)"),
    ("LocalDumps", (True, None), "LocalDumps exists"),
    ("Disabled", (True, 0), "Disabled = 0 (wanted 1)"),
    ("ClearPageFileAtShutdown", (False, None), "ClearPageFileAtShutdown is missing"),
    ("CrashDumpEnabled", (True, 1), "CrashDumpEnabled = 1 (wanted 3)"),
])
def test_a_setting_turned_back_on_is_named(name, state, said):
    out = leaks.drift(reader(**{name: state}))
    assert len(out) >= 1 and any(said in line for line in out)


def test_the_real_registry_reads_without_admin_in_milliseconds():
    if os.name != "nt":
        pytest.skip("Windows only")
    t = time.perf_counter()
    leaks.drift()
    assert time.perf_counter() - t < 0.2


def test_new_dumps_are_told_once_by_name_count_and_size(tmp_path):
    d = tmp_path / "CrashDumps"
    d.mkdir()
    (d / "old.dmp").write_bytes(b"\0" * 10)
    home = tmp_path / "home"
    kw = dict(read=reader(), events=[], dirs=[d], force=True)
    assert leaks.check(home, **kw) == []                      # the first check is the baseline
    (d / "python.exe.123.dmp").write_bytes(b"\0" * 2048)
    (d / "sub").mkdir()
    (d / "sub" / "app.mdmp").write_bytes(b"\0")
    (d / "notes.txt").write_bytes(b"x")
    out = leaks.check(home, **kw)
    assert len(out) == 2
    assert any("1 new dump(s)" in o and "python.exe.123.dmp" in o and "2.0 KB" in o for o in out)
    assert any("app.mdmp" in o for o in out) and not any("old.dmp" in o or "notes.txt" in o for o in out)
    assert leaks.check(home, **kw) == []                      # told once


def test_a_repositorys_own_dump_folder_is_watched(tmp_path):
    repo_dumps = tmp_path / "repo" / "logs"
    repo_dumps.mkdir(parents=True)
    home = tmp_path / "home"
    kw = dict(read=reader(), events=[], dirs=[], force=True)
    leaks.check(home, [repo_dumps], **kw)
    (repo_dumps / "crash.hdmp").write_bytes(b"\0")
    assert any("crash.hdmp" in o for o in leaks.check(home, [repo_dumps], **kw))


def test_dumps_are_found_one_level_deep_only(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "one.dmp").write_bytes(b"")
    (tmp_path / "a" / "b" / "two.dmp").write_bytes(b"")
    assert [os.path.basename(p) for p in leaks.dumps_in(tmp_path)] == ["one.dmp"]


def test_a_missing_or_unreadable_folder_is_skipped(tmp_path):
    assert leaks.dumps_in(tmp_path / "nowhere") == {}


def test_new_shadow_copies_are_told_and_history_is_the_baseline(tmp_path):
    home = tmp_path / "home"
    kw = dict(read=reader(), dirs=[], force=True)
    assert leaks.check(home, events=[(100, "2026-12-08T06:58:39"), (90, "2026-12-07T06:58:36")], **kw) == []
    out = leaks.check(home, events=[(101, "2026-12-09T06:58:00"), (100, "2026-12-08T06:58:39")], **kw)
    assert len(out) == 1 and "1 new shadow copy" in out[0] and "2026-12-09T06:58:00" in out[0]
    assert leaks.check(home, events=[(101, "2026-12-09T06:58:00")], **kw) == []


def test_a_drift_is_told_once_and_again_after_it_comes_back(tmp_path):
    home = tmp_path / "home"
    kw = dict(events=[], dirs=[], force=True)
    bad = reader(Disabled=(True, 0))
    assert len(leaks.check(home, read=bad, **kw)) == 1
    assert leaks.check(home, read=bad, **kw) == []
    assert leaks.check(home, read=reader(), **kw) == []
    assert len(leaks.check(home, read=bad, **kw)) == 1


def test_checks_are_throttled_across_sessions(tmp_path):
    home = tmp_path / "home"
    leaks.check(home, read=reader(), events=[], dirs=[], force=True)
    assert leaks.check(home, read=reader(Disabled=(True, 0)), events=[], dirs=[]) == []


@pytest.mark.parametrize("command", [
    r'reg add "HKLM\SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps" /v DumpType /t REG_DWORD /d 2',
    r'reg add "HKLM\SOFTWARE\Microsoft\Windows\Windows Error Reporting" /v Disabled /t REG_DWORD /d 0 /f',
    r"Set-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl\FullLiveKernelReports' -Name FullLiveReportsMax -Value 10",
    r"New-Item -Path 'HKLM:\SOFTWARE\Microsoft\Windows\Windows Error Reporting\LocalDumps'",
    r"Remove-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management' ClearPageFileAtShutdown",
    r"reg import werdumps.reg  # LocalDumps",
    "procdump -ma 1234 out.dmp",
    "procdump64.exe -e python.exe",
    "createdump --full 4242",
    r"rundll32.exe C:\Windows\System32\comsvcs.dll, MiniDump 600 C:\t\l.dmp full",
    "python -c \"import faulthandler; faulthandler.enable(file=open('crash.log','w'))\"",
    "vssadmin create shadow /for=C:",
    "wmic shadowcopy call create Volume=C:\\",
    "Checkpoint-Computer -Description before",
    "powercfg /h on",
])
def test_a_command_that_turns_a_leak_back_on_is_refused(command):
    assert leaks.guard(command)


@pytest.mark.parametrize("command", [
    r'reg query "HKLM\SOFTWARE\Microsoft\Windows\Windows Error Reporting" /v Disabled',
    r"Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl'",
    "python -X faulthandler -m pytest",
    "python -c \"import faulthandler; faulthandler.enable()\"",
    "vssadmin list shadows",
    "powercfg /h off",
    "git commit -m 'note the crash dump folder'",
    "reg add HKCU\\Software\\MyApp /v Theme /d dark",
])
def test_reading_settings_or_unrelated_work_passes(command):
    assert leaks.guard(command) is None


def run_pre(tool, tool_input, tmp_path, capsys):
    ev = {"tool_name": tool, "tool_input": tool_input, "session_id": "s-leak", "cwd": str(tmp_path),
          "tool_use_id": "t1"}
    assert adhere.pre(ev) == 0
    out = capsys.readouterr().out
    return json.loads(out)["hookSpecificOutput"] if out.strip() else {}


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_the_kernel_refuses_a_leaking_command(tool, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "HOME", tmp_path / "home")
    monkeypatch.setattr(adhere, "LOG", tmp_path / "home" / "log.jsonl")
    out = run_pre(tool, {"command": "procdump -ma 1234"}, tmp_path, capsys)
    assert out.get("permissionDecision") == "deny" and "procdump" in out["permissionDecisionReason"]


def test_an_edit_writing_dump_code_goes_to_the_owner(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "HOME", tmp_path / "home")
    monkeypatch.setattr(adhere, "LOG", tmp_path / "home" / "log.jsonl")
    out = run_pre("Write", {"file_path": str(tmp_path / "crash.py"),
                            "content": "import ctypes\nctypes.windll.dbghelp.MiniDumpWriteDump(h, pid, f, 2, 0, 0, 0)\n"},
                  tmp_path, capsys)
    assert out.get("permissionDecision") == "ask"
    assert run_pre("Write", {"file_path": str(tmp_path / "ok.py"), "content": "print('hello')\n"}, tmp_path, capsys) == {}


def test_stop_blocks_once_on_a_new_leak(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(adhere, "HOME", tmp_path / "home")
    monkeypatch.setattr(adhere, "LOG", tmp_path / "home" / "log.jsonl")
    d = tmp_path / "CrashDumps"
    d.mkdir()
    monkeypatch.setattr(leaks, "known_dirs", lambda: [d])
    monkeypatch.setattr(leaks, "drift", lambda read=None: [])
    monkeypatch.setattr(leaks, "vss_events", lambda count=20: [])
    monkeypatch.setattr(leaks, "EVERY", 0)
    adhere.stop({"session_id": "s-leak"})
    assert capsys.readouterr().out.strip() == ""
    (d / "python.exe.9.dmp").write_bytes(b"\0" * 5)
    adhere.stop({"session_id": "s-leak"})
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "python.exe.9.dmp" in out["reason"] and "leaks: 1 new" in out["systemMessage"]
    adhere.stop({"session_id": "s-leak", "stop_hook_active": True})
    adhere.stop({"session_id": "s-leak"})
    assert capsys.readouterr().out.strip() == ""


def test_a_contract_may_name_its_dump_folders(tmp_path):
    assert adhere.problems({"dumps": ["logs"]}) == []
