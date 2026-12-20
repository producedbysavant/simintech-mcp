"""MCP-инструменты офлайн-CLI: convert_project, run_macro_file, run_project_file."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import cli_engine
from simintech_mcp.server import mcp


CLI_TOOLS = ("convert_project", "run_macro_file", "run_project_file")

VALID_XPRT = (
    "<Header><project><page><object>"
    "<name>`G`</name><class_name>`Усилитель`</class_name>"
    "</object></page></project></Header>"
)


def _binary_prt():
    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[6] = 1
    header[7] = 1
    header[8] = 1
    return zlib.compress(
        bytes(header) + b"<Header><project><page/></project></Header>", 9)


VALID_PRT = _binary_prt()


@pytest.fixture(scope="module", autouse=True)
def cli_ops_module():
    """Импортировать cli_ops на время модуля и убрать только свои имена."""
    provider = mcp._local_provider
    before = set(provider._components)
    from simintech_mcp.tools import cli_ops
    yield cli_ops
    added = set(provider._components) - before
    for key in added:
        if key.startswith("tool:") and key.endswith("@"):
            name = key[len("tool:"):-1]
            try:
                provider.remove_tool(name)
            except Exception:                                  # noqa: BLE001
                pass


def _text(result):
    if isinstance(result, (list, tuple)) and result:
        return getattr(result[0], "text", str(result[0]))
    content = getattr(result, "content", None)
    if content:
        return getattr(content[0], "text", str(content[0]))
    return str(result)


async def _call(tool, arguments):
    return _text(await mcp.call_tool(tool, arguments))


async def _call_error(tool, arguments):
    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool(tool, arguments)
    return str(excinfo.value)


def _make_project(tmp_path, name="model.prt"):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    project = src / name
    project.write_bytes(VALID_PRT if name.lower().endswith(".prt")
                        else VALID_XPRT.encode("utf-8"))
    return project


def _out_dir(tmp_path, name="out"):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@pytest.fixture
def results_dir(tmp_path, monkeypatch):
    folder = tmp_path / "results"
    folder.mkdir()
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(folder))
    return folder


@pytest.fixture
def fake_engine(tmp_path, monkeypatch):
    """Фейковый mmain: подменены поиск и запуск, реальный процесс не идет."""
    mmain = tmp_path / "mmain.exe"
    mmain.write_bytes(b"fake")
    state = {"calls": [], "behaviour": None, "macro_bytes": b"",
             "cwds": []}

    def runner(cmd, timeout=None, **kwargs):
        state["calls"].append(list(cmd))
        state["cwds"].append(kwargs.get("cwd"))
        index = cmd.index("/macros") + 1 if "/macros" in cmd else None
        if index is not None:
            with open(cmd[index], "rb") as handle:
                state["macro_bytes"] = handle.read()
        behaviour = state["behaviour"]
        if behaviour is not None:
            return behaviour(cmd, timeout, kwargs)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(
        cli_engine, "find_mmain", lambda *args, **kwargs: str(mmain))
    monkeypatch.setattr(cli_engine, "DEFAULT_RUNNER", runner)
    return state


def _write_converted(cmd, *, returncode=0, stdout=b"", stderr=b""):
    out = Path(cmd[cmd.index("/saveas") + 1])
    if out.suffix.lower() == ".prt":
        out.write_bytes(VALID_PRT)
    else:
        out.write_text(VALID_XPRT, encoding="utf-8")
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def _write_marker(cwd, token, opid, *, project="model.prt"):
    marker = Path(cwd) / "marker.txt"
    marker.write_text(
        f"TOKEN={token}\n"
        f"OPID={opid}\n"
        "STATUS=ok\n"
        f"PROJECT={project}\n"
        "OUTPUT=out.bin\n"
        f"SHA256={'d' * 64}\n"
        "END_MARKER\n",
        encoding="utf-8",
    )


# ─── Регистрация и аннотации ──────────────────────────────────────

@pytest.mark.anyio
async def test_cli_tools_registered_with_title_and_annotations(cli_ops_module):
    for name in CLI_TOOLS:
        tool = await mcp.get_tool(name)
        assert tool is not None, name
        assert tool.title, name
        annotations = tool.annotations
        assert annotations is not None, name
        assert annotations.read_only_hint is False, name


# ─── convert_project ──────────────────────────────────────────────

@pytest.mark.anyio
async def test_convert_project_default_output_and_log(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: _write_converted(
        cmd, stdout="готово".encode("cp1251"))

    text = await _call("convert_project", {"project_path": str(project)})

    out = results_dir / "model.xprt"
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == VALID_XPRT
    assert str(out) in text
    assert "Код возврата: 0" in text
    assert "готово" in text
    assert "verified" in text
    assert "Рабочая ревизия:" in text
    assert project.read_bytes() == VALID_PRT
    cmd = fake_engine["calls"][0]
    assert "/silentmode" in cmd
    assert "/saveas" in cmd
    staged_out = cmd[cmd.index("/saveas") + 1]
    assert staged_out != str(out)
    assert staged_out.endswith("model.xprt")


@pytest.mark.anyio
async def test_convert_project_explicit_output_and_xprt_to_prt(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path, "model.xprt")
    out_dir = _out_dir(tmp_path)
    output = out_dir / "restored.prt"
    fake_engine["behaviour"] = lambda cmd, timeout, kw: _write_converted(cmd)

    text = await _call("convert_project", {
        "project_path": str(project), "output_path": str(output)})

    assert output.is_file()
    assert output.read_bytes() == VALID_PRT
    assert str(output) in text
    # По умолчанию .xprt конвертируется в .prt в каталоге результатов.
    project2 = _make_project(tmp_path, "other.xprt")
    fake_engine["behaviour"] = lambda cmd, timeout, kw: _write_converted(cmd)
    text2 = await _call("convert_project", {"project_path": str(project2)})
    assert str(results_dir / "other.prt") in text2
    assert (results_dir / "other.prt").is_file()


@pytest.mark.anyio
async def test_convert_project_false_success_is_tool_error(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0, b"", b""))

    error = await _call_error("convert_project",
                              {"project_path": str(project)})
    assert "артефакт" in error.lower()
    assert not (results_dir / "model.xprt").exists()


@pytest.mark.anyio
async def test_convert_project_crash_after_artifact_not_published(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: _write_converted(
        cmd, returncode=0xC0000005)

    error = await _call_error("convert_project",
                              {"project_path": str(project)})
    assert "0xC0000005" in error or "Access Violation" in error
    assert "артефакт" in error.lower()
    assert not (results_dir / "model.xprt").exists()


@pytest.mark.anyio
async def test_convert_project_timeout_is_tool_error(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)

    def timeout_runner(cmd, timeout, kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    fake_engine["behaviour"] = timeout_runner
    error = await _call_error("convert_project", {
        "project_path": str(project), "timeout": 5})
    assert "тайм" in error.lower()


@pytest.mark.anyio
async def test_convert_project_missing_mmain_is_tool_error(
        tmp_path, results_dir, monkeypatch):
    project = _make_project(tmp_path)

    def missing(*args, **kwargs):
        raise cli_engine.MmainNotFoundError("mmain.exe не найден")

    monkeypatch.setattr(cli_engine, "find_mmain", missing)
    error = await _call_error("convert_project",
                              {"project_path": str(project)})
    assert "mmain" in error.lower()


# ─── Песочница путей ──────────────────────────────────────────────

@pytest.mark.anyio
async def test_path_sandbox_rejects_unsafe_targets(
        tmp_path, results_dir, fake_engine, cli_ops_module, monkeypatch):
    project = _make_project(tmp_path)

    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir(exist_ok=True)
    monkeypatch.setattr(
        cli_ops_module, "_allowed_write_roots",
        lambda project_dir: (os.path.realpath(project_dir),))
    error = await _call_error("convert_project", {
        "project_path": str(project),
        "output_path": str(outside / "out.xprt")})
    assert "запрещ" in error.lower() or "каталог" in error.lower()

    bad = tmp_path / 'bad"name.prt'
    error_quote = await _call_error("convert_project",
                                    {"project_path": str(bad)})
    assert "кавыч" in error_quote.lower() or "недопуст" in error_quote.lower()

    error_same = await _call_error("convert_project", {
        "project_path": str(project), "output_path": str(project)})
    assert "исходн" in error_same.lower() or "проект" in error_same.lower()

    error_tree = await _call_error("convert_project", {
        "project_path": str(project),
        "output_path": str(project.parent / "near.xprt")})
    assert "исходн" in error_tree.lower()

    error_dir = await _call_error("convert_project", {
        "project_path": str(project),
        "output_path": str(tmp_path / "no-dir" / "out.xprt")})
    assert "каталог" in error_dir.lower()

    error_proj_dir = await _call_error("convert_project",
                                       {"project_path": str(tmp_path)})
    assert "файл" in error_proj_dir.lower()
    error_proj_missing = await _call_error("convert_project", {
        "project_path": str(tmp_path / "absent.prt")})
    assert "файл" in error_proj_missing.lower()


# ─── run_macro_file ───────────────────────────────────────────────

@pytest.mark.anyio
async def test_run_macro_file_copies_runs_and_reports(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    (project.parent / "model.mgr").write_text("mgr", encoding="utf-8")
    staged_seen = {}

    def behaviour(cmd, timeout, kwargs):
        cwd = Path(kwargs.get("cwd"))
        assert cwd.is_dir()
        assert (cwd / "model.prt").is_file()
        assert (cwd / "model.prt") != project
        assert (cwd / "model.mgr").is_file()
        staged_seen["copy"] = str(cwd / "model.prt")
        return subprocess.CompletedProcess(
            cmd, 0, "макрос выполнен".encode("cp1251"), b"")

    fake_engine["behaviour"] = behaviour
    macro_text = "initialization\n// Проверка\nend;"
    text = await _call("run_macro_file", {
        "project_path": str(project), "macro_text": macro_text,
        "keep_copy": True})

    copy = staged_seen["copy"]
    match = re.search(r"opid: (\S+)", text)
    assert match is not None
    assert match.group(1) in text
    assert "Код возврата: 0" in text
    assert "макрос выполнен" in text
    assert "macro.txt" in text
    assert "unverified" in text
    assert "эффект не подтвержден" in text
    assert fake_engine["macro_bytes"] == macro_text.encode("cp1251")
    cmd = fake_engine["calls"][0]
    assert cmd[1] == "/silentmode"
    assert cmd[2] == "/macros"
    assert Path(copy).exists()
    assert (Path(copy).parent / "model.mgr").exists()
    assert project.read_bytes() == VALID_PRT


@pytest.mark.anyio
async def test_run_macro_file_marker_token_verifies_effect(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    token = "token-face0001"

    def behaviour(cmd, timeout, kwargs):
        _write_marker(kwargs.get("cwd"), token, "face0001")
        return subprocess.CompletedProcess(cmd, 0, b"done", b"")

    fake_engine["behaviour"] = behaviour
    text = await _call("run_macro_file", {
        "project_path": str(project),
        "macro_text": "initialization\nend;",
        "marker_path": "marker.txt",
        "marker_token": token,
        "opid": "face0001",
    })
    assert "verified" in text
    assert "эффект подтвержден" in text
    assert "Проверено: да (verified)" in text


@pytest.mark.anyio
async def test_run_macro_file_output_proof_verifies_structured_output(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)

    def behaviour(cmd, timeout, kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "out.xprt").write_text(VALID_XPRT, encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    fake_engine["behaviour"] = behaviour
    text = await _call("run_macro_file", {
        "project_path": str(project),
        "macro_text": "initialization\nend;",
        "output_path": "out.xprt",
    })
    assert "verified" in text
    assert "эффект подтвержден" in text
    assert "out.xprt" in text
    error = await _call_error("run_macro_file", {
        "project_path": str(project),
        "macro_text": "initialization\nend;",
        "expected_sha256": "a" * 64,
    })
    assert "marker_path" in error
    assert "expected_sha256" in error


@pytest.mark.anyio
async def test_run_macro_file_rejects_foreign_marker_and_missing_token(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)

    def behaviour(cmd, timeout, kwargs):
        _write_marker(kwargs.get("cwd"), "token-other-99", "face0002")
        return subprocess.CompletedProcess(cmd, 0, b"done", b"")

    fake_engine["behaviour"] = behaviour
    error = await _call_error("run_macro_file", {
        "project_path": str(project),
        "macro_text": "initialization\nend;",
        "marker_path": "marker.txt",
        "marker_token": "token-face0002",
        "opid": "face0002",
    })
    assert "маркер" in error.lower()
    assert fake_engine["calls"]
    before = len(fake_engine["calls"])
    error2 = await _call_error("run_macro_file", {
        "project_path": str(project),
        "macro_text": "initialization\nend;",
        "marker_path": "marker.txt",
    })
    assert ("marker_token" in error2.lower()
            or "opid" in error2.lower())
    assert len(fake_engine["calls"]) == before


@pytest.mark.anyio
async def test_run_macro_file_removes_copy_by_default(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0, b"done", b""))

    text = await _call("run_macro_file", {
        "project_path": str(project), "macro_text": "initialization\nend;"})
    assert "удалена" in text.lower()
    assert project.exists()


@pytest.mark.anyio
async def test_run_macro_file_crash_and_timeout_are_tool_errors(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0xC0000005, b"", b""))
    error = await _call_error("run_macro_file", {
        "project_path": str(project), "macro_text": "macro"})
    assert "0xC0000005" in error or "Access Violation" in error

    def timeout_runner(cmd, timeout, kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    fake_engine["behaviour"] = timeout_runner
    error2 = await _call_error("run_macro_file", {
        "project_path": str(project), "macro_text": "macro", "timeout": 1})
    assert "тайм" in error2.lower()


@pytest.mark.anyio
async def test_run_macro_file_validates_macro_text(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    error = await _call_error("run_macro_file", {
        "project_path": str(project), "macro_text": "bad\x00macro"})
    assert "nul" in error.lower() or "недопуст" in error.lower()


# ─── run_project_file ─────────────────────────────────────────────

@pytest.mark.anyio
async def test_run_project_file_command_copy_and_warning(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    (project.parent / "model.db").write_text("db", encoding="utf-8")

    def behaviour(cmd, timeout, kwargs):
        copy = Path(cmd[2])
        assert copy != project
        assert copy.is_relative_to(
            Path(os.environ["SIMINTECH_TXN_ROOT"]))
        assert copy.is_file()
        side = copy.parent / "model.db"
        assert side.is_file()
        return subprocess.CompletedProcess(
            cmd, 0, "расчет завершен".encode("cp1251"), b"")

    fake_engine["behaviour"] = behaviour
    text = await _call("run_project_file", {
        "project_path": str(project), "end_time": 5, "keep_copy": True})

    assert "Код возврата: 0" in text
    assert "расчет завершен" in text
    assert "не проверен" in text.lower()
    assert "unverified" in text
    cmd = fake_engine["calls"][0]
    assert cmd[1] == "/silentmode"
    assert cmd[3:] == [
        "/setparameter", "endtime", "5", "/start", "/run", "/exitonstop"]
    assert Path(cmd[2]).exists()
    assert project.read_bytes() == VALID_PRT


@pytest.mark.anyio
async def test_run_project_file_verifies_output_lines(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)

    def behaviour(cmd, timeout, kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "out.txt").write_text("0 1\n10 2\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, b"ok", b"")

    fake_engine["behaviour"] = behaviour
    text = await _call("run_project_file", {
        "project_path": str(project),
        "output_paths": ["out.txt"],
        "expected_lines": ["0 1", "10 2"]})
    assert "verified" in text
    assert "результат подтвержден" in text
    match = re.search(r"Файлы артефактов: (.*out\.txt)", text)
    assert match is not None
    saved = Path(match.group(1).split(", ")[0].strip())
    assert saved.is_file()
    assert "10 2" in saved.read_text(encoding="utf-8")

    error = await _call_error("run_project_file", {
        "project_path": str(project), "end_time": 10,
        "output_paths": ["out.txt"],
        "expected_lines": ["0 1", "10 2"]})
    assert "unverified" in error
    assert "время" in error
    assert "ошибка инструмента" in error.lower() or "неуспех" in error


@pytest.mark.anyio
async def test_run_project_file_without_end_time_and_cleanup(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0, b"ok", b""))
    text = await _call("run_project_file", {"project_path": str(project)})
    assert "удалена" in text.lower()
    workspaces_root = Path(os.environ["SIMINTECH_TXN_ROOT"]) / "workspaces"
    assert not workspaces_root.exists() or not any(workspaces_root.iterdir())
    cmd = fake_engine["calls"][0]
    assert cmd[-3:] == ["/start", "/run", "/exitonstop"]
    assert "/setparameter" not in cmd


@pytest.mark.anyio
async def test_run_project_file_crash_timeout_and_bad_end_time(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0xC000041D, b"", b"crash"))
    error = await _call_error("run_project_file",
                              {"project_path": str(project)})
    assert "0xC000041D" in error

    error_bad = await _call_error("run_project_file", {
        "project_path": str(project), "end_time": -1})
    assert "end_time" in error_bad or "положительн" in error_bad.lower()

    def timeout_runner(cmd, timeout, kwargs):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    fake_engine["behaviour"] = timeout_runner
    error_timeout = await _call_error("run_project_file", {
        "project_path": str(project), "timeout": 1})
    assert "тайм" in error_timeout.lower()


@pytest.mark.anyio
async def test_run_project_file_expected_lines_mismatch_is_tool_error(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)

    def behaviour(cmd, timeout, kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "out.txt").write_text("0 1\n10 2\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    fake_engine["behaviour"] = behaviour
    error = await _call_error("run_project_file", {
        "project_path": str(project), "end_time": 10,
        "output_paths": ["out.txt"],
        "expected_lines": ["0 1", "10 3"],
    })
    assert "не совпадают" in error
    assert "unverified" in error


@pytest.mark.anyio
async def test_run_project_file_source_change_partial_is_tool_error(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    sidecar = project.parent / "model.mgr"
    sidecar.write_text("original", encoding="utf-8")

    def behaviour(cmd, timeout, kwargs):
        cwd = Path(kwargs.get("cwd"))
        (cwd / "out.txt").write_text("0 1\n10 2\n", encoding="utf-8")
        sidecar.write_text("changed", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    fake_engine["behaviour"] = behaviour
    error = await _call_error("run_project_file", {
        "project_path": str(project), "end_time": 10,
        "output_paths": ["out.txt"],
        "expected_lines": ["0 1", "10 2"],
    })
    assert "partial" in error
    assert "изменил" in error or "зависимост" in error


@pytest.mark.anyio
async def test_run_macro_file_missing_declared_output_is_tool_error(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0, b"", b""))

    error = await _call_error("run_macro_file", {
        "project_path": str(project),
        "macro_text": "initialization\nend;",
        "output_path": "out.xprt",
    })
    assert "out.xprt" in error or "не найден" in error.lower()
    assert "unverified" in error or "failed" in error


@pytest.mark.anyio
async def test_keep_copy_and_no_real_mmain_used(
        tmp_path, results_dir, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout, kw: (
        subprocess.CompletedProcess(cmd, 0, b"ok", b""))
    text = await _call("run_project_file", {
        "project_path": str(project), "keep_copy": True,
        "end_time": 1})
    assert "сохранена" in text.lower()
    match = re.search(r"Копия проекта: (.*?) \(", text)
    assert match is not None
    copy = Path(match.group(1))
    assert copy.is_file()
    assert copy.is_relative_to(Path(os.environ["SIMINTECH_TXN_ROOT"]))
    assert fake_engine["calls"]
    for cmd in fake_engine["calls"]:
        assert cmd[0].endswith("mmain.exe")
    assert sys.platform
