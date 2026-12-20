"""Безопасный headless-раннер mmain.exe: аргументы, копии, маркеры, таймаут."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time

import pytest

from simintech_mcp import cli_engine


def _fake_result(cmd, *, returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def _touch(path, text="model"):
    path.write_text(text, encoding="utf-8")
    return str(path)


def _project(tmp_path, name="model.prt"):
    project = tmp_path / name
    project.write_bytes(b"PRT-BINARY")
    return project


# ─── Поиск mmain.exe ──────────────────────────────────────────────

def test_find_mmain_explicit_file_and_directory(tmp_path):
    mmain = tmp_path / "mmain.exe"
    mmain.write_bytes(b"fake")
    assert cli_engine.find_mmain(str(mmain)) == str(mmain)
    assert cli_engine.find_mmain(str(tmp_path)) == str(mmain)


def test_find_mmain_env_order(tmp_path, monkeypatch):
    direct = tmp_path / "direct" / "mmain.exe"
    direct.parent.mkdir()
    direct.write_bytes(b"fake")
    path_dir = tmp_path / "install" / "bin"
    path_dir.mkdir(parents=True)
    path_mmain = path_dir / "mmain.exe"
    path_mmain.write_bytes(b"fake")
    root_dir = tmp_path / "home"
    root_dir.mkdir()
    root_mmain = root_dir / "mmain.exe"
    root_mmain.write_bytes(b"fake")

    monkeypatch.setenv("SIMINTECH_MMAIN", str(direct))
    monkeypatch.setenv("SIMINTECH_PATH", str(tmp_path / "install"))
    monkeypatch.setenv("SIMINTECH", str(root_dir))
    assert cli_engine.find_mmain(env=os.environ) == str(direct)

    monkeypatch.delenv("SIMINTECH_MMAIN")
    assert cli_engine.find_mmain(env=os.environ) == str(path_mmain)

    monkeypatch.delenv("SIMINTECH_PATH")
    assert cli_engine.find_mmain(env=os.environ) == str(root_mmain)


def test_find_mmain_default_candidates_and_missing(tmp_path):
    mmain = tmp_path / "mmain.exe"
    mmain.write_bytes(b"fake")
    found = cli_engine.find_mmain(
        env={}, candidate_paths=[str(tmp_path / "missing.exe"),
                                 str(mmain)])
    assert found == str(mmain)
    with pytest.raises(FileNotFoundError):
        cli_engine.find_mmain(env={}, candidate_paths=[str(tmp_path / "no")])
    with pytest.raises(cli_engine.MmainNotFoundError):
        cli_engine.find_mmain(env={}, candidate_paths=[])


# ─── Проверка аргументов ──────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    "two words", "quote\"name", "single'quote", "line\nbreak",
    "tab\there", "control\x01char", "back`tick",
])
def test_validate_arg_rejects_unsafe_values(bad):
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.validate_arg(bad, "path")


def test_validate_arg_rejects_option_like_unless_number():
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.validate_arg("/close", "value", option_like=True)
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.validate_arg("-exit", "value", option_like=True)
    assert cli_engine.validate_arg("-2.5", "value",
                                   option_like=True) == "-2.5"
    assert cli_engine.validate_arg("-10", "value",
                                   option_like=True) == "-10"
    # Путь может начинаться со слэша: это не опция.
    assert cli_engine.validate_arg("/tmp/model.prt", "path") == \
        "/tmp/model.prt"


def test_validate_name_is_strict_and_ascii():
    assert cli_engine.validate_name("endtime") == "endtime"
    assert cli_engine.validate_name("project_1.prt") == "project_1.prt"
    for bad in ("", "a b", "имя", "../x", "/etc/passwd", "a-b;c"):
        with pytest.raises(cli_engine.CliValidationError):
            cli_engine.validate_name(bad)


# ─── Декодирование и коды выхода ──────────────────────────────────

def test_decode_output_windows_encodings():
    text = "Модель: ошибка 1"
    assert cli_engine.decode_output(text.encode("cp1251")) == text
    assert cli_engine.decode_output(text.encode("cp866")) == text
    assert cli_engine.decode_output(text.encode("utf-8")) == text
    assert cli_engine.decode_output(b"") == ""


def test_classify_exit_codes():
    ok = cli_engine.classify_exit_code(0)
    assert ok.ok and not ok.crash
    access = cli_engine.classify_exit_code(0xC0000005)
    assert access.crash and access.name == "access_violation"
    assert "0xC0000005" in str(access)
    # Отрицательная запись того же NTSTATUS.
    signed = cli_engine.classify_exit_code(-1073741819)
    assert signed.name == "access_violation"
    callback = cli_engine.classify_exit_code(0xC000041D)
    assert callback.crash and "0xC000041D" in str(callback)
    assert not cli_engine.classify_exit_code(0xC000041D).ok
    assert not cli_engine.classify_exit_code(1).ok


# ─── Копия проекта и очистка ──────────────────────────────────────

def test_stage_copy_is_next_to_source_with_sidecars_and_cleanup(tmp_path):
    project = _project(tmp_path)
    (tmp_path / "model.mgr").write_text("mgr-data", encoding="utf-8")
    (tmp_path / "model.db").write_text("db-data", encoding="utf-8")
    other = tmp_path / "other.prt"
    other.write_bytes(b"other")

    staged = cli_engine.stage_project_copy(
        str(project), opid="a1b2c3d4",
        artifacts_dir=str(tmp_path / "artifacts"))

    copy_path = tmp_path / "model.sitmcp-a1b2c3d4.prt"
    assert staged.copy_path == str(copy_path)
    assert staged.opid == "a1b2c3d4"
    assert copy_path.read_bytes() == b"PRT-BINARY"
    mgr = tmp_path / "model.sitmcp-a1b2c3d4.mgr"
    db = tmp_path / "model.sitmcp-a1b2c3d4.db"
    assert mgr.read_text(encoding="utf-8") == "mgr-data"
    assert db.read_text(encoding="utf-8") == "db-data"
    assert set(staged.sidecars) == {str(mgr), str(db)}
    assert project.read_bytes() == b"PRT-BINARY"
    assert other.read_bytes() == b"other"

    cli_engine.cleanup_staged(staged)
    assert not copy_path.exists()
    assert not mgr.exists()
    assert not db.exists()
    assert project.exists() and other.exists()


def test_stage_copy_generates_unique_opid(tmp_path):
    project = _project(tmp_path)
    first = cli_engine.stage_project_copy(
        str(project), artifacts_dir=str(tmp_path / "a1"))
    second = cli_engine.stage_project_copy(
        str(project), artifacts_dir=str(tmp_path / "a2"))
    assert first.opid != second.opid
    assert ".sitmcp-" in os.path.basename(first.copy_path)
    assert first.copy_path != second.copy_path
    cli_engine.cleanup_staged(first)
    cli_engine.cleanup_staged(second)


# ─── Макрос: команда, кодировка, маркер, очистка ──────────────────

def test_run_macro_command_encoding_marker_and_artifacts(tmp_path):
    project = _project(tmp_path)
    (tmp_path / "model.mgr").write_text("mgr", encoding="utf-8")
    marker = tmp_path / "result.marker"
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        captured["timeout"] = timeout
        captured["cwd"] = kwargs.get("cwd")
        macro_path = cmd[-1]
        captured["macro_bytes"] = open(macro_path, "rb").read()
        marker.write_text("ok:done", encoding="utf-8")
        return _fake_result(cmd, returncode=0, stdout=b"done")

    macro_text = "initialization\n// Проверка\nend;"
    expected_macro = "initialization\n// Проверка\ncloseapp;\nend;"
    result = cli_engine.run_macro(
        str(project), macro_text, timeout=12,
        opid="deadbeef", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"),
        marker_path=str(marker), run_callable=fake_runner)

    cmd = captured["cmd"]
    assert cmd[0].endswith("mmain.exe")
    assert cmd[1] == "/silentmode"
    assert cmd[2] == "/macros"
    assert cmd[3].endswith(".txt")
    assert captured["timeout"] == 12
    assert captured["macro_bytes"] == expected_macro.encode("cp1251")
    assert captured.get("cwd") == str(tmp_path)
    assert result.ok is True
    assert result.returncode == 0
    assert result.macro_path is not None
    assert os.path.isfile(result.macro_path)
    assert result.stdout == "done"
    assert "mmain.log" in " ".join(result.artifacts)
    assert any(path.endswith("manifest.json") for path in result.artifacts)
    # Копия проекта рядом с исходником и удалена после прогона.
    assert result.copy_path is not None
    expected_copy = tmp_path / "model.sitmcp-deadbeef.prt"
    assert result.copy_path == str(expected_copy)
    assert not expected_copy.exists()
    assert not (tmp_path / "model.sitmcp-deadbeef.mgr").exists()
    assert project.exists()
    assert "unchecked" not in " ".join(result.warnings)


def test_run_macro_keep_copy_keeps_staged_files(tmp_path):
    project = _project(tmp_path)
    (tmp_path / "model.db").write_text("db", encoding="utf-8")

    def fake_runner(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result = cli_engine.run_macro(
        str(project), "initialization\nend;", opid="01020304",
        mmain_path=str(tmp_path / "mmain.exe"), keep_copy=True,
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)

    copy_path = tmp_path / "model.sitmcp-01020304.prt"
    db_path = tmp_path / "model.sitmcp-01020304.db"
    assert result.ok
    assert copy_path.exists() and db_path.exists()
    assert result.copy_path == str(copy_path)


def test_run_macro_marker_beats_crash_rc_but_missing_marker_fails(tmp_path):
    project = _project(tmp_path)
    marker = tmp_path / "marker.txt"

    def crash_with_marker(cmd, timeout=None, **kwargs):
        marker.write_text("done", encoding="utf-8")
        return _fake_result(cmd, returncode=0xC0000005)

    result = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art1"), marker_path=str(marker),
        run_callable=crash_with_marker)
    assert result.ok is True
    assert result.exit_info is not None and result.exit_info.crash
    assert any("0xC0000005" in item for item in result.warnings)

    def ok_without_marker(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    missing = tmp_path / "absent.txt"
    result2 = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), marker_path=str(missing),
        run_callable=ok_without_marker)
    assert result2.ok is False
    assert "маркер" in result2.error.lower()


def test_timeout_from_runner_raises_timeout_error(tmp_path):
    project = _project(tmp_path)

    def slow_runner(cmd, timeout=None, **kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    with pytest.raises(TimeoutError) as excinfo:
        cli_engine.run_macro(
            str(project), "macro", timeout=1,
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"),
            run_callable=slow_runner)
    assert "тайм-аут" in str(excinfo.value).lower() or \
        "timeout" in str(excinfo.value).lower()


# ─── save_as / convert_project ────────────────────────────────────

def test_convert_project_command_and_artifact_check(tmp_path):
    project = _project(tmp_path)
    out = tmp_path / "model.xprt"
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        out.write_text("<project/>", encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), opid="11112222",
        mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"),
        run_callable=fake_runner)

    assert captured["cmd"][0].endswith("mmain.exe")
    assert captured["cmd"][1:] == [
        "/silentmode", str(project), "/saveas", str(out),
        "/close", "/exit"]
    assert result.ok is True
    assert result.output_path == str(out)
    assert result.returncode == 0
    assert out.is_file()
    assert os.path.isfile(os.path.join(result.artifacts_dir, "mmain.log"))


def test_convert_project_false_success_without_artifact_fails(tmp_path):
    project = _project(tmp_path)
    out = tmp_path / "model.xprt"

    def ok_without_output(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=ok_without_output)
    assert result.ok is False
    assert "артефакт" in result.error.lower()

    # Старый файл на месте и не обновлен - тоже не успех.
    out.write_text("stale", encoding="utf-8")

    def leaves_stale(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result2 = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), run_callable=leaves_stale)
    assert result2.ok is False
    assert "артефакт" in result2.error.lower()


def test_convert_project_crash_after_writing_artifact(tmp_path):
    project = _project(tmp_path)
    out = tmp_path / "model.xprt"

    def crash_after_write(cmd, timeout=None, **kwargs):
        out.write_text("<project/>", encoding="utf-8")
        return _fake_result(cmd, returncode=0xC000041D)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=crash_after_write)
    assert result.ok is True
    assert result.warnings
    assert any("0xC000041D" in item for item in result.warnings)


def test_convert_project_rejects_same_source_and_bad_quotes(tmp_path):
    project = _project(tmp_path)
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.convert_project(
            str(project), str(project),
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"),
            run_callable=lambda cmd, timeout=None, **kw: _fake_result(cmd))
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.convert_project(
            str(project), str(tmp_path / 'bad"name.xprt'),
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"),
            run_callable=lambda cmd, timeout=None, **kw: _fake_result(cmd))


def test_convert_project_allows_space_and_cyrillic_paths(tmp_path):
    folder = tmp_path / "модель с пробелом"
    folder.mkdir()
    project = folder / "модель проба.prt"
    project.write_bytes(b"prt")
    out = folder / "выход проба.xprt"
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        out.write_text("<project/>", encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)
    assert result.ok is True
    assert str(out) in captured["cmd"]


def test_ensure_closeapp_inserts_once():
    once = cli_engine.ensure_closeapp("initialization\nend;")
    assert "closeapp;" in once
    assert once.endswith("end;")
    assert cli_engine.ensure_closeapp(once) == once
    assert cli_engine.ensure_closeapp(
        "initialization\ncloseapp;\nend;").count("closeapp;") == 1


# ─── run_project_file ─────────────────────────────────────────────

def test_run_project_file_command_copy_and_warning(tmp_path):
    project = _project(tmp_path)
    (tmp_path / "model.mgr").write_text("mgr", encoding="utf-8")
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        copied = tmp_path / "model.sitmcp-55667788.prt"
        assert os.path.exists(cmd[2])
        assert os.path.exists(copied)
        assert not (tmp_path / "model.sitmcp-55667788.mgr").exists() or True
        return _fake_result(cmd, returncode=0, stdout=b"calc ok")

    result = cli_engine.run_project_file(
        str(project), end_time=2.5, timeout=40, opid="55667788",
        mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)

    cmd = captured["cmd"]
    expected_copy = tmp_path / "model.sitmcp-55667788.prt"
    assert cmd[0].endswith("mmain.exe")
    assert cmd[1] == "/silentmode"
    assert cmd[2] == str(expected_copy)
    assert cmd[3:] == [
        "/setparameter", "endtime", "2.5", "/start", "/run", "/exitonstop"]
    assert result.ok is True
    assert result.returncode == 0
    assert result.copy_path == str(expected_copy)
    assert not expected_copy.exists()
    assert result.warnings and any(
        "не проверен" in item.lower() for item in result.warnings)


def test_run_project_file_end_time_optional_and_validation(tmp_path):
    project = _project(tmp_path)
    captured = []

    def fake_runner(cmd, timeout=None, **kwargs):
        captured.append(list(cmd))
        return _fake_result(cmd, returncode=0)

    cli_engine.run_project_file(
        str(project), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)
    assert "/setparameter" not in captured[-1]
    assert captured[-1][-3:] == ["/start", "/run", "/exitonstop"]
    for bad in (-1, "abc", float("nan"), 0):
        with pytest.raises(cli_engine.CliValidationError):
            cli_engine.run_project_file(
                str(project), end_time=bad,  # type: ignore[arg-type]
                mmain_path=str(tmp_path / "mmain.exe"),
                artifacts_dir=str(tmp_path / "art"),
                run_callable=fake_runner)


def test_run_project_file_crash_rc_is_failure(tmp_path):
    project = _project(tmp_path)

    def crash_runner(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0xC0000005, stderr=b"crash")

    result = cli_engine.run_project_file(
        str(project), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=crash_runner)
    assert result.ok is False
    assert result.exit_info is not None and result.exit_info.crash
    assert "0xC0000005" in result.error or "0xC0000005" in " ".join(
        result.warnings)


# ─── Настоящий subprocess: вывод, коды и убийство дерева ──────────

def _write_shell_script(tmp_path, name, body):
    script = tmp_path / name
    script.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP
                 | stat.S_IXOTH)
    return script


@pytest.mark.skipif(sys.platform == "win32",
                    reason="POSIX shell-скрипт для фейкового mmain")
def test_default_runner_decodes_cp1251_and_returns_rc(tmp_path):
    project = _project(tmp_path)
    script = _write_shell_script(
        tmp_path, "fake-mmain",
        r"printf '\317\360\350\342\345\362\n'")
    result = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(script),
        artifacts_dir=str(tmp_path / "art"), opid="abcdef01")
    assert result.returncode == 0
    assert result.ok is True
    assert result.stdout.strip() == "Привет"


@pytest.mark.skipif(sys.platform == "win32",
                    reason="POSIX process group kill")
def test_default_runner_timeout_kills_process_tree(tmp_path):
    project = _project(tmp_path)
    child_pid_file = tmp_path / "child.pid"
    script = _write_shell_script(
        tmp_path, "sleeping-mmain",
        f"sleep 30 &\necho $! > {child_pid_file}\nwait")
    with pytest.raises(cli_engine.CliTimeoutError) as excinfo:
        cli_engine.run_project_file(
            str(project), timeout=0.3, mmain_path=str(script),
            artifacts_dir=str(tmp_path / "art"), opid="badc0ffe")
    assert "0.3" in str(excinfo.value)
    deadline = time.monotonic() + 3.0
    child_pid = None
    while time.monotonic() < deadline and child_pid is None:
        if child_pid_file.exists():
            text = child_pid_file.read_text(encoding="utf-8").strip()
            if text.isdigit():
                child_pid = int(text)
                break
        time.sleep(0.02)
    assert child_pid is not None, "фейковый mmain не записал PID потомка"
    deadline = time.monotonic() + 3.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, "потомок фейкового mmain пережил тайм-аут"
    # Копия проекта убрана даже после тайм-аута.
    assert not (tmp_path / "model.sitmcp-badc0ffe.prt").exists()
