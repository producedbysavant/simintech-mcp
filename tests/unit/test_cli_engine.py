"""Совместимый API CLI-адаптера над simintech_api.headless."""

from __future__ import annotations

import ast
import os
import stat
import sys
import time
import zlib
from pathlib import Path

import pytest

from simintech_mcp import cli_engine, execution


VALID_XPRT = (
    "<Header><project><page><object>"
    "<name>`G`</name><class_name>`Усилитель`</class_name>"
    "</object></page></project></Header>"
)


def _binary_prt(visible=1,
                payload=b"<Header><project><page/></project></Header>",
                *, declared=135):
    header = bytearray(declared)
    header[0:4] = declared.to_bytes(4, "little")
    header[4] = 0
    header[5] = 0
    header[6] = 1
    header[7] = 1
    header[8] = visible
    return zlib.compress(bytes(header) + payload, 9)


VALID_PRT = _binary_prt()


def _fake_result(cmd, *, returncode=0, stdout=b"", stderr=b""):
    class _Done:
        pass

    done = _Done()
    done.returncode = returncode
    done.stdout = stdout
    done.stderr = stderr
    return done


def _touch_fresh(path):
    """Сделать mtime заведомо новее отметки старта операции.

    На ФС с грубым временем и при быстром fake-раннере mtime файла может
    оказаться чуть раньше `time_ns`, снятого до запуска процесса.
    """
    target = Path(path)
    stamp = time.time_ns() + 1_000_000_000
    os.utime(target, ns=(stamp, stamp))


def _project(tmp_path, name="model.prt", *, src=None):
    folder = Path(src) if src is not None else tmp_path / "src"
    folder.mkdir(parents=True, exist_ok=True)
    project = folder / name
    project.write_bytes(VALID_PRT if name.lower().endswith(".prt")
                        else VALID_XPRT.encode("utf-8"))
    return project


def _out_dir(tmp_path, name="out"):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _marker_text(token, opid, project_name="model.prt",
                 output_name="out.bin", sha=None):
    digest = sha or ("c" * 64)
    return (
        f"TOKEN={token}\n"
        f"OPID={opid}\n"
        "STATUS=ok\n"
        f"PROJECT={project_name}\n"
        f"OUTPUT={output_name}\n"
        f"SHA256={digest}\n"
        "END_MARKER\n"
    )


class _BusyBackend:
    def supported(self):
        return True

    def create(self, name):
        return 1

    def wait(self, handle, timeout_ms):
        return 0x102

    def release(self, handle):
        return True

    def close(self, handle):
        pass


def _use_txn(tmp_path, monkeypatch, name):
    root = tmp_path / name
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(root))
    return root


# ─── Поиск mmain.exe и проверки аргументов ────────────────────────

def test_find_mmain_explicit_file_and_directory(tmp_path):
    mmain = tmp_path / "mmain.exe"
    mmain.write_bytes(b"fake")
    assert cli_engine.find_mmain(str(mmain)) == str(mmain)
    assert cli_engine.find_mmain(str(tmp_path)) == str(mmain)


def test_find_mmain_env_order_and_missing(tmp_path, monkeypatch):
    direct = tmp_path / "direct" / "mmain.exe"
    direct.parent.mkdir()
    direct.write_bytes(b"fake")
    path_dir = tmp_path / "install" / "bin"
    path_dir.mkdir(parents=True)
    path_mmain = path_dir / "mmain.exe"
    path_mmain.write_bytes(b"fake")

    monkeypatch.setenv("SIMINTECH_MMAIN", str(direct))
    monkeypatch.setenv("SIMINTECH_PATH", str(tmp_path / "install"))
    assert cli_engine.find_mmain(env=os.environ) == str(direct)
    monkeypatch.delenv("SIMINTECH_MMAIN")
    assert cli_engine.find_mmain(env=os.environ) == str(path_mmain)
    with pytest.raises(FileNotFoundError):
        cli_engine.find_mmain(env={}, candidate_paths=[str(tmp_path / "no")])
    with pytest.raises(cli_engine.MmainNotFoundError):
        cli_engine.find_mmain(env={}, candidate_paths=[])


@pytest.mark.parametrize("bad", [
    "two words", "quote\"name", "single'quote", "line\nbreak",
    "tab\there", "control\x01char", "back`tick",
])
def test_validate_arg_rejects_unsafe_values(bad):
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.validate_arg(bad, "path")


def test_validate_arg_name_and_number_rules():
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.validate_arg("/close", "value", option_like=True)
    assert cli_engine.validate_arg("-2.5", "value",
                                   option_like=True) == "-2.5"
    assert cli_engine.validate_name("endtime") == "endtime"
    for bad in ("", "a b", "имя", "../x", "a-b;c"):
        with pytest.raises(cli_engine.CliValidationError):
            cli_engine.validate_name(bad)


def test_decode_output_and_exit_codes():
    text = "Модель: ошибка 1"
    assert cli_engine.decode_output(text.encode("cp1251")) == text
    assert cli_engine.decode_output(text.encode("cp866")) == text
    assert cli_engine.decode_output(text.encode("utf-8")) == text
    ok = cli_engine.classify_exit_code(0)
    assert ok.ok and not ok.crash
    access = cli_engine.classify_exit_code(0xC0000005)
    assert access.crash and access.name == "access_violation"
    assert "0xC0000005" in str(access)
    assert cli_engine.classify_exit_code(-1073741819).name == \
        "access_violation"
    assert not cli_engine.classify_exit_code(1).ok


# ─── Копия проекта и очистка ──────────────────────────────────────

def test_stage_copy_is_isolated_with_sidecars_and_cleanup(tmp_path):
    project = _project(tmp_path)
    src = project.parent
    (src / "model.mgr").write_text("mgr-data", encoding="utf-8")
    (src / "model.db").write_text("db-data", encoding="utf-8")
    other = src / "other.prt"
    other.write_bytes(b"other")

    staged = cli_engine.stage_project_copy(
        str(project), opid="a1b2c3d4",
        artifacts_dir=str(_out_dir(tmp_path, "art")))

    copy_path = Path(staged.copy_path)
    assert staged.opid == "a1b2c3d4"
    assert copy_path.is_file()
    assert copy_path.read_bytes() == VALID_PRT
    assert copy_path != project
    assert copy_path.is_relative_to(Path(os.environ["SIMINTECH_TXN_ROOT"]))
    names = {Path(item).name for item in staged.sidecars}
    assert {"model.mgr", "model.db"} <= names
    assert project.read_bytes() == VALID_PRT
    assert other.read_bytes() == b"other"

    cli_engine.cleanup_staged(staged)
    assert not copy_path.exists()
    for side in staged.sidecars:
        assert not Path(side).exists()
    assert project.exists() and other.exists()


def test_stage_copy_generates_unique_opid(tmp_path):
    project = _project(tmp_path)
    first = cli_engine.stage_project_copy(
        str(project), artifacts_dir=str(tmp_path / "a1"))
    second = cli_engine.stage_project_copy(
        str(project), artifacts_dir=str(tmp_path / "a2"))
    assert first.opid != second.opid
    assert first.copy_path != second.copy_path
    cli_engine.cleanup_staged(first)
    cli_engine.cleanup_staged(second)


# ─── Макрос: команда, кодировка, маркер, очистка ──────────────────

def test_run_macro_command_encoding_marker_and_artifacts(tmp_path):
    project = _project(tmp_path)
    (project.parent / "model.mgr").write_text("mgr", encoding="utf-8")
    token = "token-deadbeef-01"
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        captured["timeout"] = timeout
        captured["cwd"] = kwargs.get("cwd")
        macro_path = cmd[-1]
        with open(macro_path, "rb") as handle:
            captured["macro_bytes"] = handle.read()
        cwd = kwargs.get("cwd")
        target = Path(cwd) / "marker.txt"
        target.write_text(
            _marker_text(token, "deadbeef", project_name="model.prt"),
            encoding="utf-8")
        return _fake_result(cmd, returncode=0, stdout=b"done")

    macro_text = "initialization\n// Проверка\nend;"
    result = cli_engine.run_macro(
        str(project), macro_text, timeout=12,
        opid="deadbeef", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"),
        marker_path="marker.txt", marker_token=token,
        run_callable=fake_runner)

    cmd = captured["cmd"]
    assert cmd[0].endswith("mmain.exe")
    assert cmd[1] == "/silentmode"
    assert cmd[2] == "/macros"
    assert cmd[3].endswith("macro.txt")
    assert captured["timeout"] == 12
    # Экспертный текст не переписывается подстановками.
    assert captured["macro_bytes"] == macro_text.encode("cp1251")
    assert result.verified is True and result.ok is True
    assert result.effect_status == "verified"
    assert result.process_status == "completed"
    assert result.returncode == 0
    assert result.stdout == "done"
    assert result.macro_path is not None
    assert os.path.isfile(result.macro_path)
    assert "mmain.log" in " ".join(result.artifacts)
    assert any(path.endswith("manifest.json") for path in result.artifacts)
    assert os.path.isfile(os.path.join(result.artifacts_dir, "mmain.log"))
    assert not Path(result.copy_path).exists()
    assert project.exists()


def test_run_macro_keep_copy_keeps_staged_files_and_is_unverified(tmp_path):
    project = _project(tmp_path)
    (project.parent / "model.db").write_text("db", encoding="utf-8")

    def fake_runner(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result = cli_engine.run_macro(
        str(project), "initialization\nend;", opid="01020304",
        mmain_path=str(tmp_path / "mmain.exe"), keep_copy=True,
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)

    assert result.process_status == "completed"
    assert result.effect_status == "unverified"
    assert result.verified is False and result.ok is False
    assert Path(result.copy_path).exists()
    assert (Path(result.copy_path).parent / "model.db").exists()
    assert any("экспертный" in item for item in result.warnings)


def test_run_macro_marker_rejects_crash_missing_stale_and_foreign(
        tmp_path, monkeypatch):
    project = _project(tmp_path)
    token = "token-01020304-aa"

    def crash_with_marker(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "marker.txt").write_text(
            _marker_text(token, "abc001"),
            encoding="utf-8")
        return _fake_result(cmd, returncode=0xC0000005)

    _use_txn(tmp_path, monkeypatch, "txn-crash")
    result = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art1"), marker_path="marker.txt",
        marker_token=token, opid="abc001",
        run_callable=crash_with_marker)
    assert result.process_status == "crashed"
    assert result.effect_status == "partial"
    assert result.verified is False and result.ok is False
    assert "0xC0000005" in result.error

    _use_txn(tmp_path, monkeypatch, "txn-missing")

    def ok_without_marker(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result2 = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), marker_path="marker.txt",
        marker_token=token, opid="abc002",
        run_callable=ok_without_marker)
    assert result2.effect_status == "failed"
    assert result2.ok is False
    assert "маркер" in result2.error.lower()

    _use_txn(tmp_path, monkeypatch, "txn-foreign")

    def foreign_marker(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "marker.txt").write_text(
            _marker_text("token-foreign-ff", "abc003"),
            encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    result3 = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art3"), marker_path="marker.txt",
        marker_token=token, opid="abc003",
        run_callable=foreign_marker)
    assert result3.effect_status == "failed"
    assert result3.ok is False

    _use_txn(tmp_path, monkeypatch, "txn-stale")

    def stale_marker(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        marker = cwd / "marker.txt"
        marker.write_text(_marker_text(token, "abc004"), encoding="utf-8")
        old = time.time_ns() - 10_000_000_000
        os.utime(marker, ns=(old, old))
        return _fake_result(cmd, returncode=0)

    result4 = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art4"), marker_path="marker.txt",
        marker_token=token, opid="abc004",
        run_callable=stale_marker)
    assert result4.effect_status == "failed"
    assert result4.ok is False
    assert "устар" in result4.error.lower()

    _use_txn(tmp_path, monkeypatch, "txn-empty")

    def empty_marker(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "marker.txt").write_text("", encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    result5 = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art5"), marker_path="marker.txt",
        marker_token=token, opid="abc005",
        run_callable=empty_marker)
    assert result5.effect_status == "failed"
    assert result5.ok is False
    assert "маркер" in result5.error.lower()


def test_run_macro_output_proof_uses_format_validator(tmp_path, monkeypatch):
    project = _project(tmp_path)

    def structured(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        time.sleep(0.01)
        (cwd / "out.xprt").write_text(VALID_XPRT, encoding="utf-8")
        _touch_fresh(cwd / "out.xprt")
        return _fake_result(cmd, returncode=0)

    result = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art1"), run_callable=structured,
        output_path="out.xprt")
    assert result.process_status == "completed"
    assert result.effect_status == "verified"
    assert result.verified is True and result.ok is True
    assert any(Path(item).name == "out.xprt" for item in result.artifacts)

    _use_txn(tmp_path, monkeypatch, "txn-txt")

    def plain_text(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        time.sleep(0.01)
        (cwd / "out.txt").write_text("plain", encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    text_result = cli_engine.run_macro(
        str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), run_callable=plain_text,
        output_path="out.txt")
    assert text_result.process_status == "completed"
    assert text_result.effect_status == "unverified"
    assert text_result.verified is False and text_result.ok is False


def test_run_macro_expected_sha256_requires_marker(tmp_path):
    project = _project(tmp_path)
    calls = []

    def runner(cmd, timeout=None, **kwargs):
        calls.append(cmd)
        return _fake_result(cmd, returncode=0)

    with pytest.raises(cli_engine.CliValidationError) as excinfo:
        cli_engine.run_macro(
            str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"), run_callable=runner,
            expected_sha256="a" * 64)
    assert "marker_path" in str(excinfo.value)
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.run_macro(
            str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"), run_callable=runner,
            marker_path="marker.txt", marker_token="token-12345678",
            opid="abc999", expected_sha256="not-a-sha")
    assert calls == []


def test_run_macro_marker_requires_token_and_opid_before_process(tmp_path):
    project = _project(tmp_path)
    calls = []

    def runner(cmd, timeout=None, **kwargs):
        calls.append(cmd)
        return _fake_result(cmd, returncode=0)

    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.run_macro(
            str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"), marker_path="marker.txt",
            run_callable=runner)
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.run_macro(
            str(project), "macro", mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"), marker_path="marker.txt",
            marker_token="token-12345678", run_callable=runner)
    assert calls == []


def test_timeout_from_runner_raises_timeout_error(tmp_path):
    project = _project(tmp_path)

    class _Timeout(Exception):
        pass

    _Timeout.__name__ = "TimeoutExpired"

    def slow_runner(cmd, timeout=None, **kwargs):
        raise _Timeout("slow")

    with pytest.raises(TimeoutError) as excinfo:
        cli_engine.run_macro(
            str(project), "macro", timeout=1,
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"),
            run_callable=slow_runner)
    assert "тайм-аут" in str(excinfo.value).lower() or \
        "timeout" in str(excinfo.value).lower()


# ─── save_as / convert_project ────────────────────────────────────

def test_convert_project_stages_copies_and_publishes_verified(tmp_path):
    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        staged_out = cmd[cmd.index("/saveas") + 1]
        assert "model.xprt" in staged_out
        assert staged_out != str(out)
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        _touch_fresh(staged_out)
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), opid="11112222",
        mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"),
        run_callable=fake_runner)

    cmd = captured["cmd"]
    assert cmd[0].endswith("mmain.exe")
    assert cmd[1] == "/silentmode"
    assert cmd[3] == "/saveas"
    assert "/close" in cmd and "/exit" in cmd
    assert cmd[2] != str(project)
    assert result.verified is True and result.ok is True
    assert result.publication_status == "published"
    assert result.output_path == str(out)
    assert result.returncode == 0
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == VALID_XPRT
    assert os.path.isfile(os.path.join(result.artifacts_dir, "mmain.log"))
    assert project.read_bytes() == VALID_PRT


def test_convert_project_false_success_and_invalid_artifact_fail(tmp_path):
    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"

    def ok_without_output(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=ok_without_output)
    assert result.ok is False and result.verified is False
    assert "артефакт" in result.error.lower()
    assert not out.exists()

    out.write_text("stale", encoding="utf-8")

    def leaves_stale(cmd, timeout=None, **kwargs):
        return _fake_result(cmd, returncode=0)

    result2 = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), run_callable=leaves_stale)
    assert result2.ok is False
    assert "артефакт" in result2.error.lower()
    assert out.read_text(encoding="utf-8") == "stale"

    def corrupt_artifact(cmd, timeout=None, **kwargs):
        staged_out = cmd[cmd.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write("<project/>")
        return _fake_result(cmd, returncode=0)

    out3 = _out_dir(tmp_path, "out3") / "bad.xprt"
    result3 = cli_engine.convert_project(
        str(project), str(out3), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art3"),
        run_callable=corrupt_artifact)
    assert result3.ok is False
    assert result3.publication_status != "published"
    assert not out3.exists()

    def garbage_prt(cmd, timeout=None, **kwargs):
        staged_out = cmd[cmd.index("/saveas") + 1]
        with open(staged_out, "wb") as handle:
            handle.write(b"not-a-project")
        return _fake_result(cmd, returncode=0)

    out4 = _out_dir(tmp_path, "out4") / "bad.prt"
    result4 = cli_engine.convert_project(
        str(project), str(out4), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art4"),
        run_callable=garbage_prt)
    assert result4.ok is False
    assert result4.publication_status != "published"
    assert not out4.exists()


def test_convert_project_crash_after_write_is_partial_not_published(
        tmp_path):
    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"

    def crash_after_write(cmd, timeout=None, **kwargs):
        staged_out = cmd[cmd.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        _touch_fresh(staged_out)
        return _fake_result(cmd, returncode=0xC000041D)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=crash_after_write)
    assert result.process_status == "crashed"
    assert result.effect_status == "partial"
    assert result.publication_status == "not_published"
    assert result.verified is False and result.ok is False
    assert not out.exists()
    assert "0xC000041D" in result.error


def test_convert_project_concurrent_target_change_is_not_overwritten(
        tmp_path):
    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"

    def concurrent(cmd, timeout=None, **kwargs):
        staged_out = cmd[cmd.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        _touch_fresh(staged_out)
        out.write_text("concurrent-writer", encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=concurrent)
    assert result.verified is False
    assert result.publication_status == "failed"
    assert out.read_text(encoding="utf-8") == "concurrent-writer"
    assert project.read_bytes() == VALID_PRT


def test_convert_project_rejects_bad_targets(tmp_path):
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
    with pytest.raises(cli_engine.CliValidationError):
        cli_engine.convert_project(
            str(project), str(project.parent / "near.xprt"),
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"),
            run_callable=lambda cmd, timeout=None, **kw: _fake_result(cmd))


def test_convert_project_allows_space_and_cyrillic_paths(tmp_path):
    source_dir = tmp_path / "модель с пробелом"
    source_dir.mkdir()
    project = source_dir / "модель проба.prt"
    project.write_bytes(VALID_PRT)
    out_dir = tmp_path / "выход проба"
    out_dir.mkdir()
    out = out_dir / "выход проба.xprt"
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        staged_out = cmd[cmd.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        _touch_fresh(staged_out)
        return _fake_result(cmd, returncode=0)

    result = cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)
    assert result.ok is True
    assert out.is_file()
    assert str(out) not in captured["cmd"]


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
    (project.parent / "model.mgr").write_text("mgr", encoding="utf-8")
    captured = {}

    def fake_runner(cmd, timeout=None, **kwargs):
        captured["cmd"] = list(cmd)
        copy_path = Path(cmd[2])
        assert copy_path.is_file()
        assert copy_path != project
        assert copy_path.is_relative_to(
            Path(os.environ["SIMINTECH_TXN_ROOT"]))
        assert (copy_path.parent / "model.mgr").exists()
        remembered = copy_path
        captured["copy"] = remembered
        return _fake_result(cmd, returncode=0, stdout=b"calc ok")

    result = cli_engine.run_project_file(
        str(project), end_time=2.5, timeout=40, opid="55667788",
        mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner)

    cmd = captured["cmd"]
    assert cmd[0].endswith("mmain.exe")
    assert cmd[1] == "/silentmode"
    assert cmd[3:] == [
        "/setparameter", "endtime", "2.5", "/start", "/run", "/exitonstop"]
    assert result.process_status == "completed"
    assert result.effect_status == "unverified"
    assert result.verified is False and result.ok is False
    assert result.returncode == 0
    assert result.copy_path == str(captured["copy"])
    assert not captured["copy"].exists()
    assert result.warnings and any(
        "не проверен" in item.lower() for item in result.warnings)
    assert "calc ok" in result.log


def test_run_project_file_verifies_output_and_time_lines(tmp_path):
    project = _project(tmp_path)

    def fake_runner(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "out.txt").write_text("t=0 y=1\nt=10 y=2\n",
                                     encoding="utf-8")
        _touch_fresh(cwd / "out.txt")
        return _fake_result(cmd, returncode=0)

    result = cli_engine.run_project_file(
        str(project), end_time=10, mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=fake_runner,
        output_paths=("out.txt",),
        expected_lines=("t=0 y=1", "t=10 y=2"))
    assert result.process_status == "completed"
    assert result.effect_status == "unverified"
    assert result.verified is False
    assert "время" in result.error
    stored = [Path(item) for item in result.artifacts
              if Path(item).name == "out.txt"]
    assert stored and stored[0].is_file()
    assert "y=2" in stored[0].read_text(encoding="utf-8")

    without_end_time = cli_engine.run_project_file(
        str(project), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), run_callable=fake_runner,
        output_paths=("out.txt",),
        expected_lines=("t=0 y=1", "t=10 y=2"))
    assert without_end_time.effect_status == "verified"
    assert without_end_time.verified is True


def test_run_project_file_mismatched_or_stale_output_is_unverified(tmp_path):
    project = _project(tmp_path)

    def wrong_lines(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        time.sleep(0.01)
        (cwd / "out.txt").write_text("t=0 y=1\nt=10 y=99\n",
                                     encoding="utf-8")
        return _fake_result(cmd, returncode=0)

    result = cli_engine.run_project_file(
        str(project), end_time=10, mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art1"), run_callable=wrong_lines,
        output_paths=("out.txt",),
        expected_lines=("t=0 y=1", "t=10 y=2"))
    assert result.process_status == "completed"
    assert result.effect_status == "unverified"
    assert result.ok is False
    assert "не совпадают" in result.error

    def stale_output(cmd, timeout=None, **kwargs):
        cwd = Path(kwargs.get("cwd"))
        out = cwd / "out.txt"
        out.write_text("t=0 y=1\n", encoding="utf-8")
        old = time.time_ns() - 10_000_000_000
        os.utime(out, ns=(old, old))
        return _fake_result(cmd, returncode=0)

    result2 = cli_engine.run_project_file(
        str(project), end_time=10, mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art2"), run_callable=stale_output,
        output_paths=("out.txt",), expected_lines=("t=0 y=1",))
    assert result2.effect_status == "unverified"
    assert result2.ok is False
    assert "устарев" in result2.error.lower()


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
    assert result.process_status == "crashed"
    assert result.exit_info is not None and result.exit_info.crash
    assert "0xC0000005" in result.error


# ─── Делегирование, профиль и отсутствие своего subprocess ────────

def test_cli_engine_delegates_to_library_executor(monkeypatch, tmp_path):
    from simintech_api.headless import HeadlessExecutor

    calls = []
    original_run = HeadlessExecutor.run

    def spy(self, request):
        calls.append(type(request).__name__)
        return original_run(self, request)

    monkeypatch.setattr(HeadlessExecutor, "run", spy)
    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"

    def runner(cmd, timeout=None, **kwargs):
        staged_out = cmd[cmd.index("/saveas") + 1]
        with open(staged_out, "w", encoding="utf-8") as handle:
            handle.write(VALID_XPRT)
        _touch_fresh(staged_out)
        return _fake_result(cmd, returncode=0)

    cli_engine.convert_project(
        str(project), str(out), mmain_path=str(tmp_path / "mmain.exe"),
        artifacts_dir=str(tmp_path / "art"), run_callable=runner)
    assert calls == ["ConvertProjectRequest"]


def test_cli_engine_has_no_own_subprocess_or_process_code():
    source = Path(cli_engine.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "subprocess", "cli_engine импортирует subprocess"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "subprocess", "cli_engine импортирует subprocess"
    for forbidden in ("subprocess.Popen", "Popen(", "os.killpg",
                      "CreateJobObject", "WaitForSingleObject"):
        assert forbidden not in source


def test_cli_engine_refuses_busy_profile_without_process(monkeypatch,
                                                         tmp_path):
    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"
    calls = []
    monkeypatch.setitem(cli_engine._CONFIG_OVERRIDES,
                        "mutex_backend", _BusyBackend())

    def runner(cmd, timeout=None, **kwargs):
        calls.append(cmd)
        return _fake_result(cmd, returncode=0)

    with pytest.raises(execution.PolicyRefusal) as excinfo:
        cli_engine.convert_project(
            str(project), str(out),
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"), run_callable=runner)
    assert excinfo.value.code == "profile_busy"
    assert calls == []
    assert not out.exists()


def test_cli_engine_refuses_when_journal_requires_reconciliation(
        tmp_path, monkeypatch):
    from simintech_api.headless import OperationIntent, OperationJournal

    project = _project(tmp_path)
    out = _out_dir(tmp_path) / "model.xprt"
    txn = tmp_path / "txn-block"
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(txn))
    journal = OperationJournal(str(txn))
    journal.write_intent(OperationIntent(
        opid="blocked-op", method="convert_project",
        context="convert_project:model.prt", modifying=True))
    calls = []

    def runner(cmd, timeout=None, **kwargs):
        calls.append(cmd)
        return _fake_result(cmd, returncode=0)

    with pytest.raises(cli_engine.CliError) as excinfo:
        cli_engine.convert_project(
            str(project), str(out),
            mmain_path=str(tmp_path / "mmain.exe"),
            artifacts_dir=str(tmp_path / "art"), run_callable=runner)
    assert "сверка" in str(excinfo.value).lower()
    assert calls == []
    assert not out.exists()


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
    assert result.process_status == "completed"
    assert result.stdout.strip() == "Привет"


@pytest.mark.skipif(sys.platform == "win32",
                    reason="POSIX process group kill")
def test_default_runner_timeout_stops_process_tree_and_cleans(tmp_path):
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
    workspaces_root = Path(os.environ["SIMINTECH_TXN_ROOT"]) / "workspaces"
    assert not workspaces_root.exists() or not any(workspaces_root.iterdir())


def test_process_runner_receives_cancel_token_and_shutdown(monkeypatch):
    import threading

    captured = {}

    class _FakeRunner:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def run(self, spawn_request, cancel=None):
            captured["cancel"] = cancel
            set_now = bool(cancel is not None and cancel.is_set())
            return cli_engine.ProcessOutcome(
                returncode=None,
                cancelled=set_now,
                cleanup_status=cli_engine.CleanupStatus.CONFIRMED,
            )

    monkeypatch.setattr(cli_engine, "ProcessRunner", _FakeRunner)
    cli_engine.reset_cancel_for_tests()
    token = threading.Event()
    config = cli_engine.HeadlessConfig(mmain_path="mmain.exe", platform="linux")
    callable_ = cli_engine._process_runner_callable(
        {}, str(Path(os.environ.get("SIMINTECH_TXN_ROOT", "."))), "model.prt",
        config, cancel=cli_engine._CombinedCancel(token))
    request = cli_engine.SpawnRequest(
        argv=("mmain.exe", "/exit"), timeout_s=1.0, poll_interval_s=0.01,
        terminate_grace_s=0.1)
    outcome = callable_(request)
    assert outcome.cancelled is False
    assert captured["cancel"].is_set() is False
    token.set()
    outcome2 = callable_(request)
    assert outcome2.cancelled is True
    token.clear()
    cli_engine.cancel_active_runs()
    try:
        assert captured["cancel"].is_set() is True
    finally:
        cli_engine.reset_cancel_for_tests()


def test_timeout_error_reports_cleanup_and_opid(tmp_path, monkeypatch):
    project = _project(tmp_path)

    class _FakeExecutor:
        def __init__(self, config):
            self.config = config

        def run(self, request):
            return cli_engine.OperationResult(
                opid="op-timeout",
                process_status=cli_engine.ProcessStatus.TIMED_OUT,
                cleanup_status=cli_engine.CleanupStatus.UNKNOWN,
                error="timeout",
            )

    monkeypatch.setattr(cli_engine, "HeadlessExecutor", _FakeExecutor)
    mmain = tmp_path / "mmain.exe"
    mmain.write_bytes(b"fake")
    with pytest.raises(cli_engine.CliTimeoutError) as excinfo:
        cli_engine.run_macro(
            str(project), "macro", timeout=1,
            mmain_path=str(mmain), artifacts_dir=str(tmp_path / "art"),
            run_callable=lambda *args, **kwargs: None)
    text = str(excinfo.value)
    assert "очистка не подтверждена" in text
    assert "cleanup=unknown" in text
    assert "opid=op-timeout" in text
    assert excinfo.value.opid == "op-timeout"
    assert excinfo.value.cleanup_status == "unknown"
