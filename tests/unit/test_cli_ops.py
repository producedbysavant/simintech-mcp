"""MCP-инструменты офлайн-CLI: convert_project, run_macro_file, run_project_file."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import cli_engine
from simintech_mcp.server import mcp


CLI_TOOLS = ("convert_project", "run_macro_file", "run_project_file")


@pytest.fixture(scope="module", autouse=True)
def cli_ops_module():
    """Импортировать cli_ops на время модуля и убрать только свои имена.

    Интегратор может зарегистрировать эти инструменты в `tools/__init__.py`;
    тогда снимок до импорта уже содержит их, и уборка ничего не трогает.
    """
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
    project = tmp_path / name
    project.write_bytes(b"PRT-DATA")
    return project


@pytest.fixture
def fake_engine(tmp_path, monkeypatch):
    """Фейковый mmain: подменены поиск и запуск, реальный процесс не идет."""
    mmain = tmp_path / "mmain.exe"
    mmain.write_bytes(b"fake")
    state = {"calls": [], "behaviour": None, "macro_bytes": b""}

    def runner(cmd, timeout=None, **kwargs):
        state["calls"].append(list(cmd))
        index = cmd.index("/macros") + 1 if "/macros" in cmd else None
        if index is not None:
            with open(cmd[index], "rb") as handle:
                state["macro_bytes"] = handle.read()
        behaviour = state["behaviour"]
        if behaviour is not None:
            return behaviour(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(
        cli_engine, "find_mmain", lambda *args, **kwargs: str(mmain))
    monkeypatch.setattr(cli_engine, "DEFAULT_RUNNER", runner)
    return state


def _write_output(cmd, *, returncode=0, stdout=b"", stderr=b""):
    out = cmd[cmd.index("/saveas") + 1]
    with open(out, "w", encoding="utf-8") as handle:
        handle.write("<project/>")
    return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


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
async def test_convert_project_default_output_and_log(tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: _write_output(
        cmd, stdout="готово".encode("cp1251"))

    text = await _call("convert_project", {"project_path": str(project)})

    out = tmp_path / "model.xprt"
    assert out.is_file()
    assert str(out) in text
    assert "Код возврата: 0" in text
    assert "готово" in text
    assert project.read_bytes() == b"PRT-DATA"
    cmd = fake_engine["calls"][0]
    assert "/silentmode" in cmd
    assert "/saveas" in cmd
    assert cmd[cmd.index("/saveas") + 1] == str(out)


@pytest.mark.anyio
async def test_convert_project_explicit_output_and_xprt_to_prt(
        tmp_path, fake_engine):
    project = _make_project(tmp_path, "model.xprt")
    output = tmp_path / "restored.prt"
    fake_engine["behaviour"] = lambda cmd, timeout: _write_output(cmd)

    text = await _call("convert_project", {
        "project_path": str(project), "output_path": str(output)})

    assert output.is_file()
    assert str(output) in text
    # По умолчанию .xprt конвертируется в .prt.
    project2 = _make_project(tmp_path, "other.xprt")
    fake_engine["behaviour"] = lambda cmd, timeout: _write_output(cmd)
    text2 = await _call("convert_project", {"project_path": str(project2)})
    assert str(tmp_path / "other.prt") in text2


@pytest.mark.anyio
async def test_convert_project_false_success_is_tool_error(
        tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: subprocess.CompletedProcess(
        cmd, 0, b"", b"")

    error = await _call_error("convert_project",
                              {"project_path": str(project)})
    assert "артефакт" in error.lower()


@pytest.mark.anyio
async def test_convert_project_crash_after_artifact_reports_warning(
        tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: _write_output(
        cmd, returncode=0xC0000005)

    text = await _call("convert_project", {"project_path": str(project)})
    assert (tmp_path / "model.xprt").is_file()
    assert "0xC0000005" in text
    assert "предупрежд" in text.lower()


@pytest.mark.anyio
async def test_convert_project_timeout_is_tool_error(tmp_path, fake_engine):
    project = _make_project(tmp_path)

    def timeout_runner(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    fake_engine["behaviour"] = timeout_runner
    error = await _call_error("convert_project", {
        "project_path": str(project), "timeout": 5})
    assert "тайм" in error.lower()


@pytest.mark.anyio
async def test_convert_project_missing_mmain_is_tool_error(
        tmp_path, monkeypatch):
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
        tmp_path, fake_engine, cli_ops_module, monkeypatch):
    project = _make_project(tmp_path)

    # Выход за пределы разрешенных корней записи.
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir(exist_ok=True)
    monkeypatch.setattr(
        cli_ops_module, "_allowed_write_roots",
        lambda project_dir: (os.path.realpath(project_dir),))
    error = await _call_error("convert_project", {
        "project_path": str(project),
        "output_path": str(outside / "out.xprt")})
    assert "запрещ" in error.lower() or "каталог" in error.lower()

    # Кавычки в путях запрещены (пробелы и кириллица допустимы).
    bad = tmp_path / 'bad"name.prt'
    error_quote = await _call_error("convert_project",
                                    {"project_path": str(bad)})
    assert "кавыч" in error_quote.lower() or "недопуст" in error_quote.lower()

    # Выход поверх исходного проекта.
    error_same = await _call_error("convert_project", {
        "project_path": str(project), "output_path": str(project)})
    assert "исходн" in error_same.lower() or "проект" in error_same.lower()

    # Выход в несуществующий каталог.
    error_dir = await _call_error("convert_project", {
        "project_path": str(project),
        "output_path": str(tmp_path / "no-dir" / "out.xprt")})
    assert "каталог" in error_dir.lower()

    # Проект - каталог или не существует.
    error_proj_dir = await _call_error("convert_project",
                                       {"project_path": str(tmp_path)})
    assert "файл" in error_proj_dir.lower()
    error_proj_missing = await _call_error("convert_project", {
        "project_path": str(tmp_path / "absent.prt")})
    assert "файл" in error_proj_missing.lower()


# ─── run_macro_file ───────────────────────────────────────────────

@pytest.mark.anyio
async def test_run_macro_file_copies_runs_and_reports(tmp_path, fake_engine):
    project = _make_project(tmp_path)
    (tmp_path / "model.mgr").write_text("mgr", encoding="utf-8")

    staged_seen = {}

    def behaviour(cmd, timeout):
        copies = list(tmp_path.glob("model.sitmcp-*.prt"))
        assert len(copies) == 1, copies
        copy = str(copies[0])
        assert os.path.exists(copy)
        assert os.path.exists(copy[:-4] + ".mgr")
        staged_seen["copy"] = copy
        return subprocess.CompletedProcess(
            cmd, 0, "макрос выполнен".encode("cp1251"), b"")

    fake_engine["behaviour"] = behaviour
    macro_text = "initialization\n// Проверка\nend;"
    text = await _call("run_macro_file", {
        "project_path": str(project), "macro_text": macro_text,
        "keep_copy": True})

    copy = staged_seen["copy"]
    opid = os.path.basename(copy).split(".sitmcp-")[1].split(".")[0]
    assert opid in text
    assert "Код возврата: 0" in text
    assert "макрос выполнен" in text
    assert "macro.txt" in text
    assert b"closeapp;" in fake_engine["macro_bytes"]
    assert fake_engine["macro_bytes"].startswith("initialization".encode("cp1251"))
    cmd = fake_engine["calls"][0]
    assert cmd[1] == "/silentmode"
    assert cmd[2] == "/macros"
    assert os.path.exists(copy)
    assert os.path.exists(copy[:-4] + ".mgr")
    assert project.read_bytes() == b"PRT-DATA"


@pytest.mark.anyio
async def test_run_macro_file_removes_copy_by_default(tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: subprocess.CompletedProcess(
        cmd, 0, b"done", b"")

    text = await _call("run_macro_file", {
        "project_path": str(project), "macro_text": "initialization\nend;"})
    assert "удалена" in text.lower()
    staged = list(tmp_path.glob("*.sitmcp-*.prt"))
    assert staged == []
    assert project.exists()


@pytest.mark.anyio
async def test_run_macro_file_crash_and_timeout_are_tool_errors(
        tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: subprocess.CompletedProcess(
        cmd, 0xC0000005, b"", b"")
    error = await _call_error("run_macro_file", {
        "project_path": str(project), "macro_text": "macro"})
    assert "0xC0000005" in error or "Access Violation" in error

    def timeout_runner(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    fake_engine["behaviour"] = timeout_runner
    error2 = await _call_error("run_macro_file", {
        "project_path": str(project), "macro_text": "macro", "timeout": 1})
    assert "тайм" in error2.lower()


@pytest.mark.anyio
async def test_run_macro_file_validates_macro_text(tmp_path, fake_engine):
    project = _make_project(tmp_path)
    error = await _call_error("run_macro_file", {
        "project_path": str(project), "macro_text": "bad\x00macro"})
    assert "nul" in error.lower() or "недопуст" in error.lower()


# ─── run_project_file ─────────────────────────────────────────────

@pytest.mark.anyio
async def test_run_project_file_command_copy_and_warning(
        tmp_path, fake_engine):
    project = _make_project(tmp_path)
    (tmp_path / "model.db").write_text("db", encoding="utf-8")

    def behaviour(cmd, timeout):
        copy = cmd[2]
        assert ".sitmcp-" in os.path.basename(copy)
        assert os.path.exists(copy)
        side = copy[:-4] + ".db"
        assert os.path.exists(side)
        return subprocess.CompletedProcess(
            cmd, 0, "расчет завершен".encode("cp1251"), b"")

    fake_engine["behaviour"] = behaviour
    text = await _call("run_project_file", {
        "project_path": str(project), "end_time": 5, "keep_copy": True})

    assert "Код возврата: 0" in text
    assert "расчет завершен" in text
    assert "не проверен" in text.lower()
    cmd = fake_engine["calls"][0]
    assert cmd[1] == "/silentmode"
    assert ".sitmcp-" in os.path.basename(cmd[2])
    assert cmd[3:] == [
        "/setparameter", "endtime", "5", "/start", "/run", "/exitonstop"]
    assert os.path.exists(cmd[2])
    assert project.read_bytes() == b"PRT-DATA"


@pytest.mark.anyio
async def test_run_project_file_without_end_time_and_cleanup(
        tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: subprocess.CompletedProcess(
        cmd, 0, b"ok", b"")
    text = await _call("run_project_file", {"project_path": str(project)})
    assert "удалена" in text.lower()
    assert list(tmp_path.glob("*.sitmcp-*.prt")) == []
    cmd = fake_engine["calls"][0]
    assert cmd[-3:] == ["/start", "/run", "/exitonstop"]
    assert "/setparameter" not in cmd


@pytest.mark.anyio
async def test_run_project_file_crash_timeout_and_bad_end_time(
        tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: subprocess.CompletedProcess(
        cmd, 0xC000041D, b"", b"crash")
    error = await _call_error("run_project_file",
                              {"project_path": str(project)})
    assert "0xC000041D" in error

    error_bad = await _call_error("run_project_file", {
        "project_path": str(project), "end_time": -1})
    assert "end_time" in error_bad or "положительн" in error_bad.lower()

    def timeout_runner(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout or 1)

    fake_engine["behaviour"] = timeout_runner
    error_timeout = await _call_error("run_project_file", {
        "project_path": str(project), "timeout": 1})
    assert "тайм" in error_timeout.lower()


@pytest.mark.anyio
async def test_keep_copy_and_no_real_mmain_used(tmp_path, fake_engine):
    project = _make_project(tmp_path)
    fake_engine["behaviour"] = lambda cmd, timeout: subprocess.CompletedProcess(
        cmd, 0, b"ok", b"")
    await _call("run_project_file", {
        "project_path": str(project), "keep_copy": True,
        "end_time": 1})
    staged = list(tmp_path.glob("*.sitmcp-*.prt"))
    assert len(staged) == 1
    # Каждый вызов пошел через подмененный запуск, а не реальный mmain.
    assert fake_engine["calls"]
    for cmd in fake_engine["calls"]:
        assert cmd[0].endswith("mmain.exe")
    assert sys.platform  # тест не зависит от реального mmain
