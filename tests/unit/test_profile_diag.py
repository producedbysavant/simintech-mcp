"""Диагностика замка профиля SimInTech без запуска COM."""

from __future__ import annotations

import json
import os

from simintech_mcp import profile_diag
from simintech_api.headless import profile as profile_mod

_REAL_LOCK_DIAGNOSTICS = profile_diag.lock_diagnostics
_REAL_CLEANUP_STALE = profile_diag.cleanup_stale_profile_files
_REAL_CLEANUP_OWN = profile_diag.cleanup_own_profile_files


def _install_files(monkeypatch, tmp_path, pid, *, cleanup="active"):
    owner = tmp_path / "sitECRT-com-session.owner"
    state = tmp_path / "sitECRT-com-session.state.json"
    if pid is not None:
        owner.write_text(str(pid), encoding="ascii")
        state.write_text(
            json.dumps({
                "owner_kind": "com",
                "pid": pid,
                "acquired_at": 1.0,
                "opid": "",
                "cleanup_status": cleanup,
            }),
            encoding="utf-8")
    monkeypatch.setattr(profile_mod, "OWNER_FILE", str(owner))
    monkeypatch.setattr(profile_mod, "STATE_FILE", str(state))
    return owner, state


def test_lock_diagnostics_reports_foreign_busy_owner(monkeypatch, tmp_path):
    _install_files(monkeypatch, tmp_path, 4242)
    monkeypatch.setattr(profile_diag, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(profile_diag, "_probe_mutex", lambda: True)

    info = _REAL_LOCK_DIAGNOSTICS()

    assert info["mutex_held"] is True
    assert info["holder"] == "foreign"
    assert info["owner_pid"] == 4242
    assert info["owner_alive"] is True
    assert info["cleanup_status"] == "active"
    assert info["stale_files"] is False
    text = profile_diag.format_lock_status(info)
    assert "PID=4242" in text
    assert "другим живым процессом" in text
    assert "cleanup_status=active" in text


def test_lock_diagnostics_reports_self_and_unknown_holder(
        monkeypatch, tmp_path):
    _install_files(monkeypatch, tmp_path, os.getpid())
    monkeypatch.setattr(profile_diag, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(profile_diag, "_probe_mutex", lambda: True)
    own = _REAL_LOCK_DIAGNOSTICS()
    assert own["holder"] == "self"
    assert "этим процессом" in profile_diag.format_lock_status(own)

    owner = tmp_path / "sitECRT-com-session.owner"
    state = tmp_path / "sitECRT-com-session.state.json"
    owner.unlink()
    state.unlink()
    monkeypatch.setattr(profile_diag, "_pid_alive", lambda pid: None)
    monkeypatch.setattr(profile_diag, "_probe_mutex", lambda: True)
    unknown = _REAL_LOCK_DIAGNOSTICS()
    assert unknown["holder"] == "unknown"
    assert unknown["stale_files"] is False
    assert "без читаемых файлов" in profile_diag.format_lock_status(unknown)


def test_stale_files_reported_and_cleaned_only_when_mutex_free(
        monkeypatch, tmp_path):
    owner, state = _install_files(monkeypatch, tmp_path, 99999)
    monkeypatch.setattr(profile_diag, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(profile_diag, "_probe_mutex", lambda: False)

    info = _REAL_LOCK_DIAGNOSTICS()
    assert info["holder"] == "dead"
    assert info["stale_files"] is True
    assert "устарели" in profile_diag.format_lock_status(info)

    removed = _REAL_CLEANUP_STALE()
    assert set(removed) == {
        "sitECRT-com-session.owner", "sitECRT-com-session.state.json"}
    assert not owner.exists() and not state.exists()
    after = _REAL_LOCK_DIAGNOSTICS()
    assert after["stale_files"] is False
    assert after["holder"] == "none"


def test_stale_files_not_cleaned_while_mutex_busy(monkeypatch, tmp_path):
    owner, state = _install_files(monkeypatch, tmp_path, 99999)
    monkeypatch.setattr(profile_diag, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(profile_diag, "_probe_mutex", lambda: True)
    info = _REAL_LOCK_DIAGNOSTICS()
    assert info["stale_files"] is False
    assert _REAL_CLEANUP_STALE() == ()
    assert owner.exists() and state.exists()


def test_cleanup_own_profile_files_only_own_pid(monkeypatch, tmp_path):
    owner, state = _install_files(monkeypatch, tmp_path, os.getpid())
    removed = _REAL_CLEANUP_OWN()
    assert set(removed) == {
        "sitECRT-com-session.owner", "sitECRT-com-session.state.json"}
    assert not owner.exists() and not state.exists()

    owner, state = _install_files(monkeypatch, tmp_path, 4242)
    assert _REAL_CLEANUP_OWN() == ()
    assert owner.exists() and state.exists()
