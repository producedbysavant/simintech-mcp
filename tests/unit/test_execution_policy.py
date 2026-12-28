"""Политика исполнения: режимы, маршруты, пассивная диагностика и аренда замка."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, List

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import (
    cli_engine,
    com_mutex,
    execution,
    resources,
    runtime,
    session,
)
from simintech_mcp.tools import cli_ops, project as project_tools
from simintech_mcp.tools import model_ir, workflows

from _support import _OwnedClientStub, _write_skill


@pytest.fixture(autouse=True)
def _execution_env(monkeypatch):
    """Каждый тест начинает с чистого окружения режима и сброшенной пробы."""
    monkeypatch.delenv(execution.BACKEND_ENV, raising=False)
    monkeypatch.delenv(execution.NO_COM_ENV, raising=False)
    execution.clear_probe()
    yield
    execution.clear_probe()


def _set_env(monkeypatch, *, backend: str = "",
             no_com: str = "") -> None:
    if backend:
        monkeypatch.setenv(execution.BACKEND_ENV, backend)
    else:
        monkeypatch.delenv(execution.BACKEND_ENV, raising=False)
    if no_com:
        monkeypatch.setenv(execution.NO_COM_ENV, no_com)
    else:
        monkeypatch.delenv(execution.NO_COM_ENV, raising=False)


class _Guard:
    """Перехват COM, процесса и executor: любая попытка - нарушение."""

    def __init__(self, monkeypatch) -> None:
        self.monkeypatch = monkeypatch
        self.violations: List[str] = []

    def patch(self, target: Any, attr: str, label: str) -> None:
        violations = self.violations

        def boom(*args: Any, **kwargs: Any) -> Any:
            violations.append(label)
            raise AssertionError(f"запрещённый вызов: {label}")

        self.monkeypatch.setattr(target, attr, boom)

    def install(self) -> "_Guard":
        import simintech_api

        self.patch(simintech_api.COMClient, "connect", "COMClient.connect")
        self.patch(simintech_api.COMClient, "__init__", "COMClient.__init__")
        self.patch(simintech_api.ScriptBridge, "__init__",
                   "ScriptBridge.__init__")
        try:
            import comtypes.client as comtypes_client
        except ImportError:                                    # pragma: no cover
            pass
        else:
            self.patch(comtypes_client, "CreateObject", "CreateObject")
        self.patch(runtime._COM_EXECUTOR, "submit", "executor.submit")
        self.patch(cli_engine, "DEFAULT_RUNNER", "cli_engine.DEFAULT_RUNNER")
        self.patch(subprocess, "Popen", "subprocess.Popen")
        self.patch(subprocess, "run", "subprocess.run")
        return self


# ─── Режимы и конфигурация ────────────────────────────────────────


def test_default_mode_is_transitional_com():
    policy = execution.parse_policy({})

    assert policy.mode is execution.ExecutionMode.COM
    assert policy.com_allowed is True
    assert policy.strict is False
    assert policy.cli_process_allowed is True
    assert "переходный com" in policy.describe()


def test_mode_values_are_normalized():
    for raw, expected in (
        (" CLI ", execution.ExecutionMode.CLI),
        ("Auto", execution.ExecutionMode.AUTO),
        ("file", execution.ExecutionMode.FILE),
        (" COM ", execution.ExecutionMode.COM),
    ):
        policy = execution.parse_policy({"SIMINTECH_MCP_BACKEND": raw})
        assert policy.mode is expected


def test_explicit_auto_is_strict_and_allows_cli_not_com():
    policy = execution.parse_policy({"SIMINTECH_MCP_BACKEND": "auto"})

    assert policy.mode is execution.ExecutionMode.AUTO
    assert policy.com_allowed is False
    assert policy.cli_process_allowed is True
    assert policy.com_refusal("create_project") is not None
    assert policy.process_refusal("convert_project") is None


def test_cli_and_file_strictness():
    cli = execution.parse_policy({"SIMINTECH_MCP_BACKEND": "cli"})
    file = execution.parse_policy({"SIMINTECH_MCP_BACKEND": "file"})

    assert cli.com_allowed is False and cli.cli_process_allowed is True
    assert file.com_allowed is False and file.cli_process_allowed is False
    assert file.process_refusal("convert_project") is not None


def test_no_com_values_true_false_and_errors():
    for value in ("1", "true", "YES", " on "):
        policy = execution.parse_policy({"SIMINTECH_MCP_NO_COM": value})
        assert policy.mode is execution.ExecutionMode.CLI
        assert policy.com_allowed is False
    for value in ("0", "false", "no", "off"):
        policy = execution.parse_policy({
            "SIMINTECH_MCP_BACKEND": "com",
            "SIMINTECH_MCP_NO_COM": value,
        })
        assert policy.mode is execution.ExecutionMode.COM
    with pytest.raises(execution.PolicyConfigurationError):
        execution.parse_policy({"SIMINTECH_MCP_NO_COM": "maybe"})


def test_no_com_combinations():
    assert execution.parse_policy({
        "SIMINTECH_MCP_BACKEND": "file",
        "SIMINTECH_MCP_NO_COM": "1",
    }).mode is execution.ExecutionMode.FILE
    auto_no_com = execution.parse_policy({
        "SIMINTECH_MCP_BACKEND": "auto",
        "SIMINTECH_MCP_NO_COM": "1",
    })
    assert auto_no_com.mode is execution.ExecutionMode.AUTO
    assert auto_no_com.no_com is True
    assert auto_no_com.com_allowed is False
    assert execution.parse_policy({
        "SIMINTECH_MCP_BACKEND": "cli",
        "SIMINTECH_MCP_NO_COM": "1",
    }).mode is execution.ExecutionMode.CLI
    with pytest.raises(execution.PolicyConfigurationError) as excinfo:
        execution.parse_policy({
            "SIMINTECH_MCP_BACKEND": "com",
            "SIMINTECH_MCP_NO_COM": "1",
        })
    assert "NO_COM" in str(excinfo.value)
    with pytest.raises(execution.PolicyConfigurationError):
        execution.parse_policy({"SIMINTECH_MCP_BACKEND": "bogus"})


def test_config_error_on_first_policy_access_and_no_com(monkeypatch):
    _set_env(monkeypatch, backend="bogus")
    guard = _Guard(monkeypatch).install()

    with pytest.raises(execution.PolicyConfigurationError):
        execution.current_policy()
    with pytest.raises(execution.PolicyConfigurationError):
        project_tools.status()
    assert guard.violations == []


def test_refusal_has_structured_reason():
    _policy = execution.parse_policy({"SIMINTECH_MCP_BACKEND": "cli"})
    info = _policy.com_refusal("create_project", "нужен живой проект")
    assert info is not None

    refusal = execution.PolicyRefusal(info)

    assert refusal.code == "com_forbidden_by_mode"
    assert refusal.mode == "cli"
    assert refusal.operation == "create_project"
    assert refusal.requested == "com"
    assert "живой проект" in refusal.reason
    assert "SIMINTECH_MCP_BACKEND=com" in refusal.hint
    assert refusal.info.as_dict()["code"] == "com_forbidden_by_mode"


def test_capability_context_follows_mode():
    strict = execution.parse_policy({"SIMINTECH_MCP_BACKEND": "cli"})
    ctx = strict.capability_context()
    assert ctx.com_available is False
    assert ctx.cli_available is True
    assert ctx.file_available is True
    assert ctx.contour_available is False
    assert ctx.page_script_available is False

    file_policy = execution.parse_policy({"SIMINTECH_MCP_BACKEND": "file"})
    file_ctx = file_policy.capability_context()
    assert file_ctx.cli_available is False
    assert file_ctx.com_available is False

    com_policy = execution.parse_policy({})
    assert com_policy.capability_context().com_available is True


# ─── Маршруты всех инструментов ───────────────────────────────────


@pytest.mark.anyio
async def test_route_inventory_matches_registered_tools():
    from simintech_mcp.server import mcp
    from simintech_mcp import surface

    registered = {tool.name for tool in await surface.catalog_tools(mcp)}
    assert execution.all_tool_names() == registered
    assert len(registered) == 81


def test_planner_variants():
    assert execution.plan_tool("status").kind is execution.RouteKind.PASSIVE
    assert execution.plan_tool("doctor").kind is execution.RouteKind.PASSIVE
    assert execution.plan_tool("help_text").kind is execution.RouteKind.FILE
    assert execution.plan_tool("convert_project").kind is execution.RouteKind.CLI
    assert execution.plan_tool("create_project").kind is execution.RouteKind.COM
    assert execution.plan_tool(
        "load_model", kwargs={"path": "m.xprt"}
    ).kind is execution.RouteKind.FILE
    assert execution.plan_tool(
        "load_model", kwargs={"path": ""}
    ).kind is execution.RouteKind.COM
    assert execution.plan_tool("unknown_tool") is None


# ─── Runtime: отказ до тела, гейта и executor ─────────────────────


@pytest.mark.parametrize("backend,no_com", [
    ("cli", ""), ("file", ""), ("auto", ""), ("", "1"),
])
def test_com_threaded_refuses_before_preflight_and_executor(
        monkeypatch, backend, no_com):
    _set_env(monkeypatch, backend=backend, no_com=no_com)
    guard = _Guard(monkeypatch).install()
    calls: List[str] = []

    def preflight() -> None:
        calls.append("preflight")

    @runtime.com_threaded(preflight=preflight)
    def sample_tool() -> str:
        calls.append("body")
        return "ok"

    with pytest.raises(execution.PolicyRefusal) as excinfo:
        sample_tool()

    assert excinfo.value.code == "com_forbidden_by_mode"
    assert calls == []
    assert guard.violations == []


def test_policy_runs_before_stuck_gate(monkeypatch):
    _set_env(monkeypatch, backend="cli")
    from concurrent.futures import Future

    future: Future[Any] = Future()
    monkeypatch.setattr(runtime, "_stuck_call",
                        runtime._StuckCall("slow", 0.0, future))
    guard = _Guard(monkeypatch).install()
    calls: List[str] = []

    @runtime.com_threaded(rescue=True)
    def rescue_tool() -> str:
        calls.append("body")
        return "ok"

    with pytest.raises(execution.PolicyRefusal):
        rescue_tool()
    assert calls == []
    assert guard.violations == []
    monkeypatch.setattr(runtime, "_stuck_call", None)


def test_plain_tool_cli_route_denied_in_file(monkeypatch):
    _set_env(monkeypatch, backend="file")
    guard = _Guard(monkeypatch).install()
    called: List[str] = []
    monkeypatch.setattr(
        cli_engine, "convert_project",
        lambda *args, **kwargs: called.append("engine"))

    with pytest.raises(execution.PolicyRefusal) as excinfo:
        cli_ops.convert_project(project_path="x.prt")

    assert excinfo.value.code == "process_forbidden_by_mode"
    assert called == []
    assert guard.violations == []


def test_workflow_build_model_denied_before_body(monkeypatch):
    _set_env(monkeypatch, backend="cli")
    guard = _Guard(monkeypatch).install()
    called: List[str] = []
    monkeypatch.setattr(
        workflows, "create_project",
        lambda *args, **kwargs: called.append("create").__str__())
    monkeypatch.setattr(
        workflows, "import_model_text",
        lambda *args, **kwargs: called.append("import").__str__())

    with pytest.raises(execution.PolicyRefusal):
        workflows.build_model(model_text='k: (type = "Константа")')

    assert called == []
    assert guard.violations == []


def test_workflow_load_model_file_variant_allowed_in_strict(
        monkeypatch, tmp_path):
    _set_env(monkeypatch, backend="cli")
    guard = _Guard(monkeypatch).install()
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))

    with pytest.raises(ToolError) as excinfo:
        model_ir.load_model(path=str(tmp_path / "missing.xprt"))

    assert not isinstance(excinfo.value, execution.PolicyRefusal)
    assert guard.violations == []

    with pytest.raises(execution.PolicyRefusal):
        model_ir.load_model(path="")


def test_doctor_variant_allowed_in_strict_without_com(monkeypatch):
    _set_env(monkeypatch, backend="file")
    guard = _Guard(monkeypatch).install()

    def boom() -> None:
        guard.violations.append("ensure_client")
        raise AssertionError("doctor не должен подключаться")

    monkeypatch.setattr(session, "ensure_client", boom)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(session, "current_client", lambda: None)

    text = workflows.doctor()
    blocked = workflows.doctor(connect=True)

    assert "[OK] mode: file" in text
    assert "[WARN] com" in text
    assert "[WARN] license" in text
    assert "не проверена" in text
    assert "[BLOCKED] com" in blocked
    assert "заблокирована" in blocked
    assert guard.violations == []


def test_doctor_default_passive_even_in_com(monkeypatch):
    _set_env(monkeypatch, backend="com")
    guard = _Guard(monkeypatch).install()

    def boom(*args: Any, **kwargs: Any) -> str:
        guard.violations.append("ensure_client")
        raise AssertionError("пассивный doctor не подключается")

    monkeypatch.setattr(session, "ensure_client", boom)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(session, "current_client", lambda: None)

    text = workflows.doctor()

    assert "[OK] mode: com" in text
    assert "проверка подключения пропущена" in text
    assert guard.violations == []


def test_doctor_active_com_probe_runs_on_com_thread(monkeypatch):
    """Активная проверка doctor идёт через пул simintech-com, не в caller."""
    import threading

    _set_env(monkeypatch, backend="com")
    probe_threads: List[str] = []

    class _ThreadCheckingClient(_OwnedClientStub):
        def get_process_id(self) -> int:
            probe_threads.append(threading.current_thread().name)
            return super().get_process_id()

    def ensure_on_com_thread() -> _ThreadCheckingClient:
        probe_threads.append(threading.current_thread().name)
        return _ThreadCheckingClient(pid=55)

    monkeypatch.setattr(session, "ensure_client", ensure_on_com_thread)
    monkeypatch.setattr(session, "current_client", lambda: None)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)

    text = workflows.doctor(connect=True)

    assert "[OK] com" in text
    assert len(probe_threads) == 2
    assert all(name.startswith("simintech-com") for name in probe_threads)
    assert probe_threads[0] == probe_threads[1]
    assert probe_threads[0] != threading.current_thread().name


def test_doctor_active_com_probe_records_last_probe(monkeypatch):
    _set_env(monkeypatch, backend="com")
    monkeypatch.setattr(session, "ensure_client",
                        lambda: _OwnedClientStub(pid=55))
    monkeypatch.setattr(session, "current_client", lambda: None)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)

    active = workflows.doctor(connect=True)
    passive = workflows.doctor()

    assert "[OK] com" in active
    assert "PID=55" in active
    assert "[OK] last_probe" in passive


# ─── Session guards ───────────────────────────────────────────────


@pytest.mark.parametrize("backend,no_com", [
    ("cli", ""), ("file", ""), ("auto", ""), ("", "1"),
])
def test_session_guards_refuse_before_com(monkeypatch, backend, no_com):
    _set_env(monkeypatch, backend=backend, no_com=no_com)
    guard = _Guard(monkeypatch).install()
    probes: List[str] = []

    class _Client:
        def get_process_id(self) -> int:
            probes.append("probe")
            return 1

    monkeypatch.setattr(com_mutex, "acquire",
                        lambda *args, **kwargs: probes.append("mutex"))
    monkeypatch.setattr(session, "_client", _Client())
    monkeypatch.setattr(session, "_project", object())
    monkeypatch.setattr(session, "_pack", object())

    for call in (session.ensure_client, session.ensure_project,
                 session.ensure_pack):
        with pytest.raises(execution.PolicyRefusal):
            call()

    assert probes == []
    assert guard.violations == []
    assert session.current_client() is session._client
    assert session.current_project() is session._project
    assert session.current_pack() is session._pack


def test_session_guard_hint_lists_modes(monkeypatch):
    _set_env(monkeypatch, backend="file")

    with pytest.raises(execution.PolicyRefusal) as excinfo:
        session.ensure_client()

    text = str(excinfo.value)
    assert "file" in text
    assert "SIMINTECH_MCP_BACKEND=cli" in text
    assert "SIMINTECH_MCP_BACKEND=com" in text


# ─── Пассивный status ─────────────────────────────────────────────


def test_status_is_passive_and_does_not_touch_executor(monkeypatch):
    _set_env(monkeypatch, backend="cli")
    guard = _Guard(monkeypatch).install()
    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_pack", None)

    text = project_tools.status()

    assert "cli" in text
    assert "Активной сессии нет" in text
    assert guard.violations == []


def test_status_reads_live_session_without_probe(monkeypatch):
    _set_env(monkeypatch, backend="com")
    guard = _Guard(monkeypatch).install()
    client = _OwnedClientStub(pid=99)
    monkeypatch.setattr(session, "_client", client)

    text = project_tools.status()

    assert "PID=99" in text
    assert "ownership=owned" in text
    assert client.probes == 0
    assert guard.violations == []


# ─── Ресурсы в строгих режимах ────────────────────────────────────


@pytest.mark.parametrize("backend,no_com", [
    ("cli", ""), ("file", ""), ("auto", ""), ("", "1"),
])
def test_resources_are_passive_in_strict_modes(
        monkeypatch, tmp_path, backend, no_com):
    _set_env(monkeypatch, backend=backend, no_com=no_com)
    guard = _Guard(monkeypatch).install()
    _write_skill(tmp_path, "simintech-model-building",
                 "---\nname: simintech-model-building\n"
                 "description: сборка\n---\n# Сборка\n")
    monkeypatch.setenv("SIMINTECH_SKILLS_DIR", str(tmp_path))

    status_text = resources.resource_status()
    blocks_text = resources.resource_project_blocks()
    caps_text = resources.resource_capabilities()
    skills_text = resources.resource_skills()

    assert "Активной сессии нет" in status_text
    assert "недоступен" in blocks_text
    assert "COM запрещён" in blocks_text
    assert "load_model" in blocks_text
    assert "simintech-capabilities/1" in caps_text
    assert "Режим исполнения" in caps_text
    assert "simintech-model-building" in skills_text
    assert guard.violations == []


def test_resource_policy_config_errors_become_text(monkeypatch):
    _set_env(monkeypatch, backend="bogus")

    assert "ERROR" in resources.resource_capabilities()
    assert "ERROR" in resources.resource_project_blocks()
    assert "недоступен" in resources.resource_status()


# ─── Barrier CLI-движка ───────────────────────────────────────────


def test_cli_engine_refuses_process_in_file_before_mmain(
        monkeypatch, tmp_path):
    _set_env(monkeypatch, backend="file")
    project = tmp_path / "model.prt"
    project.write_bytes(b"PRT")
    out = tmp_path / "model.xprt"
    calls: List[str] = []

    def record(name: str) -> Any:
        def inner(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"нельзя вызывать {name}")
        return inner

    monkeypatch.setattr(cli_engine, "find_mmain", record("find_mmain"))
    monkeypatch.setattr(cli_engine, "stage_project_copy",
                        record("stage_project_copy"))
    monkeypatch.setattr(cli_engine, "HeadlessExecutor",
                        record("HeadlessExecutor"))

    for call in (
        lambda: cli_engine.convert_project(str(project), str(out)),
        lambda: cli_engine.save_as(str(project), str(out)),
        lambda: cli_engine.run_macro(str(project), "closeapp;\nend;"),
        lambda: cli_engine.run_project_file(str(project)),
    ):
        with pytest.raises(execution.PolicyRefusal) as excinfo:
            call()
        assert excinfo.value.code == "process_forbidden_by_mode"

    assert calls == []


@pytest.mark.parametrize("backend,no_com", [
    ("cli", ""), ("", "1"),
])
def test_cli_route_allowed_with_fake_runner_no_com(
        monkeypatch, tmp_path, backend, no_com):
    _set_env(monkeypatch, backend=backend, no_com=no_com)
    guard = _Guard(monkeypatch).install()
    monkeypatch.setattr(session, "_client", None)
    src = tmp_path / "src"
    src.mkdir()
    project = src / "model.prt"
    import zlib

    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[6:8] = b"\x01\x01"
    header[8] = 1
    project.write_bytes(zlib.compress(
        bytes(header) + b"<Header><project><page/></project></Header>", 9))
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = out_dir / "model.xprt"
    calls: List[List[str]] = []

    def runner(cmd: List[str], timeout: Any = None, **kwargs: Any) -> Any:
        calls.append(list(cmd))
        target = cmd[cmd.index("/saveas") + 1]
        Path(target).write_text(
            "<Header><project><page/></project></Header>",
            encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(cli_engine, "DEFAULT_RUNNER", runner)
    monkeypatch.setattr(cli_engine, "find_mmain", lambda *a, **k: "mmain.exe")

    text = cli_ops.convert_project(
        project_path=str(project), output_path=str(out))

    assert "Проект конвертирован" in text
    assert "verified" in text
    assert out.is_file()
    assert calls and "/saveas" in calls[0]
    assert str(out) not in calls[0]
    assert guard.violations == []
    assert "DEFAULT_RUNNER" not in guard.violations


def test_cli_route_unverified_refused_in_auto_before_process(
        monkeypatch, tmp_path):
    """Явный auto не исполняет unverified CLI-маршрут и не уходит в COM."""
    _set_env(monkeypatch, backend="auto")
    guard = _Guard(monkeypatch).install()
    monkeypatch.setattr(session, "_client", None)
    project = tmp_path / "model.prt"
    project.write_bytes(b"PRT")
    out = tmp_path / "model.xprt"
    probes: List[str] = []

    def no_mmain(*args: Any, **kwargs: Any) -> str:
        probes.append("find_mmain")
        raise AssertionError("mmain.exe не должен искаться в auto")

    monkeypatch.setattr(cli_engine, "find_mmain", no_mmain)

    with pytest.raises(execution.PolicyRefusal) as excinfo:
        cli_ops.convert_project(
            project_path=str(project), output_path=str(out))

    assert excinfo.value.code == "route_unverified_by_mode"
    assert "unverified" in str(excinfo.value)
    assert probes == []
    assert not out.exists()
    assert guard.violations == []


def test_cli_refused_with_active_com_session(monkeypatch, tmp_path):
    _set_env(monkeypatch, backend="cli")
    project = tmp_path / "model.prt"
    project.write_bytes(b"PRT")
    out = tmp_path / "model.xprt"
    monkeypatch.setattr(session, "_client", object())
    monkeypatch.setattr(cli_engine, "find_mmain",
                        lambda *a, **k: pytest.fail("find_mmain не должен "
                                                    "вызываться"))

    with pytest.raises(execution.PolicyRefusal) as excinfo:
        cli_engine.convert_project(str(project), str(out))

    assert excinfo.value.code == "process_conflict_with_com_session"
    assert not out.exists()


# ─── Аренда замка и disconnect ────────────────────────────────────


class _ShutdownClient:
    def __init__(self, *, result: bool = True,
                 error: Exception | None = None,
                 pid: int | None = 777) -> None:
        self.session_pid = pid
        self.result = result
        self.error = error
        self.shutdown_calls = 0

    def shutdown(self) -> bool:
        self.shutdown_calls += 1
        events.append("shutdown")
        if self.error is not None:
            raise self.error
        return self.result


events: List[str] = []


def _install_disconnect(monkeypatch, client: _ShutdownClient,
                        release_result: str = "released"):
    events.clear()
    monkeypatch.setattr(session, "_client", client)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_pack", None)
    monkeypatch.setattr(session, "_project_path", None)
    original_clear = session.clear_client

    def clear_spy(*, release_lock: bool = True) -> None:
        events.append(f"clear:{release_lock}")
        original_clear(release_lock=release_lock)

    def release_spy() -> str:
        events.append("release")
        return release_result

    monkeypatch.setattr(session, "clear_client", clear_spy)
    monkeypatch.setattr(com_mutex, "release", release_spy)


def test_disconnect_releases_lock_after_shutdown(monkeypatch):
    client = _ShutdownClient(result=True, pid=777)
    _install_disconnect(monkeypatch, client)

    text = project_tools.disconnect()

    assert events == ["clear:False", "shutdown", "release"]
    assert "PID 777" in text
    assert session.current_client() is None


def test_disconnect_keeps_lock_when_process_survives(monkeypatch):
    client = _ShutdownClient(result=False, pid=777)
    _install_disconnect(monkeypatch, client)

    text = project_tools.disconnect()

    assert events == ["clear:False", "shutdown"]
    assert "всё ещё жив" in text
    assert "Замок COM-сессии оставлен" in text
    assert session.current_client() is None


def test_disconnect_keeps_lock_on_shutdown_error(monkeypatch):
    client = _ShutdownClient(error=RuntimeError("нет связи"))
    _install_disconnect(monkeypatch, client)

    text = project_tools.disconnect()

    assert events == ["clear:False", "shutdown"]
    assert "завершить не удалось" in text
    assert "Замок COM-сессии оставлен" in text


def test_disconnect_keeps_lock_when_shutdown_false_without_pid(monkeypatch):
    client = _ShutdownClient(result=False, pid=None)
    _install_disconnect(monkeypatch, client)

    text = project_tools.disconnect()

    assert events == ["clear:False", "shutdown"]
    assert "Замок COM-сессии оставлен" in text
    assert "Сессия завершена" not in text
    assert session.current_client() is None


def test_disconnect_reports_release_not_owner(monkeypatch):
    client = _ShutdownClient(result=True, pid=777)
    _install_disconnect(monkeypatch, client, release_result="not-owner")

    text = project_tools.disconnect()

    assert events == ["clear:False", "shutdown", "release"]
    assert "не отпущен" in text


def test_disconnect_repeat_is_safe(monkeypatch):
    client = _ShutdownClient(result=False, pid=777)
    _install_disconnect(monkeypatch, client)
    monkeypatch.setattr(com_mutex, "is_held", lambda: True)

    first = project_tools.disconnect()
    second = project_tools.disconnect()

    assert "Замок COM-сессии оставлен" in first
    assert "Без изменений" in second
    assert "Замок COM-сессии остаётся" in second
    assert client.shutdown_calls == 1
    assert events == ["clear:False", "shutdown"]


def test_disconnect_cleans_stale_profile_files(monkeypatch):
    _set_env(monkeypatch, backend="com")
    from simintech_mcp import profile_diag

    monkeypatch.setattr(session, "current_client", lambda: None)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(profile_diag, "lock_diagnostics", lambda: {
        "mutex_held": False, "stale_files": True, "owner_pid": 99999,
        "owner_alive": False, "cleanup_status": "active",
        "owner_file_exists": True, "state_file_exists": True,
    })
    monkeypatch.setattr(
        profile_diag, "cleanup_stale_profile_files",
        lambda: ("sitECRT-com-session.owner",
                 "sitECRT-com-session.state.json"))

    text = project_tools.disconnect()

    assert "устаревшие файлы замка профиля" in text
    assert "sitECRT-com-session.owner" in text


def test_doctor_reports_foreign_profile_lock(monkeypatch):
    _set_env(monkeypatch, backend="com")
    from simintech_mcp import profile_diag

    monkeypatch.setattr(session, "current_client", lambda: None)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(profile_diag, "lock_diagnostics", lambda: {
        "mutex_held": True, "stale_files": False, "owner_pid": 4242,
        "owner_kind": "com", "owner_opid": "", "acquired_at": 1.0,
        "cleanup_status": "active", "cleanup_error": None,
        "owner_alive": True, "owner_file_exists": True,
        "state_file_exists": True, "holder": "foreign",
    })

    text = workflows.doctor()

    assert "[WARN] profile" in text
    assert "PID=4242" in text
    assert "занят другим живым процессом" in text
    assert "чужой процесс не тронут" in text.lower()


def test_doctor_installation_not_verified_without_launch(monkeypatch):
    _set_env(monkeypatch, backend="cli")
    guard = _Guard(monkeypatch).install()

    def missing(*args: Any, **kwargs: Any) -> str:
        raise cli_engine.MmainNotFoundError("mmain.exe не найден")

    monkeypatch.setattr(cli_engine, "find_mmain", missing)
    monkeypatch.setattr(session, "ensure_client",
                        lambda: pytest.fail("doctor не должен подключаться"))
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(session, "current_client", lambda: None)

    text = workflows.doctor()

    assert "[WARN] installation" in text
    assert "не проверено" in text
    assert "лицензия не проверена" in text
    assert guard.violations == []


def test_ensure_client_refuses_busy_profile_before_create(monkeypatch):
    from simintech_api.headless import ProfileBusyError

    _set_env(monkeypatch, backend="com")
    guard = _Guard(monkeypatch).install()
    monkeypatch.setattr(session, "_client", None)

    class _BusyClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.created = True

        def connect(self) -> Any:
            raise ProfileBusyError(holder_pid=4242)

    monkeypatch.setattr(session, "COMClient", _BusyClient)

    with pytest.raises(ToolError, match="занята другим клиентом") as excinfo:
        session.ensure_client()

    assert "4242" in str(excinfo.value)
    assert guard.violations == []
    assert session.current_client() is None


# ─── shutdown_server без COM ──────────────────────────────────────


class _ShutdownExecutor:
    def __init__(self) -> None:
        self.submits = 0
        self.shutdown_args: Any = None

    def submit(self, fn: Any) -> Any:
        self.submits += 1
        raise AssertionError("пассивный выход не должен отправлять в COM")

    def shutdown(self, wait: bool = True,
                 cancel_futures: bool = False) -> None:
        self.shutdown_args = (wait, cancel_futures)


def test_shutdown_server_is_passive_without_com(monkeypatch):
    executor = _ShutdownExecutor()
    exits: List[int] = []
    monkeypatch.setattr(runtime, "_COM_EXECUTOR", executor)
    monkeypatch.setattr(runtime, "_exit_process", exits.append)
    monkeypatch.setattr(session, "current_client", lambda: None)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(com_mutex, "is_held", lambda: False)

    runtime.shutdown_server()

    assert executor.submits == 0
    assert executor.shutdown_args == (False, True)
    assert exits == [0]


# ─── server.main: валидация и пассивный старт ─────────────────────


def test_main_rejects_invalid_mode_before_transport(monkeypatch):
    from simintech_mcp import server as server_module

    _set_env(monkeypatch, backend="bogus")
    calls: List[str] = []

    class FakeMCP:
        def run(self, **kwargs: Any) -> None:
            calls.append("run")

    monkeypatch.setattr(server_module, "mcp", FakeMCP())
    monkeypatch.setattr(server_module.stdio, "isolate_stdout",
                        lambda: calls.append("isolate"))

    with pytest.raises(execution.PolicyConfigurationError):
        server_module.main()

    assert calls == []


def test_main_strict_starts_and_stops_without_com(monkeypatch):
    from simintech_mcp import server as server_module

    _set_env(monkeypatch, backend="cli")
    calls: List[str] = []
    executor = _ShutdownExecutor()

    class FakeMCP:
        def run(self, **kwargs: Any) -> None:
            calls.append(f"run:{kwargs.get('transport')}")

    monkeypatch.setattr(server_module, "mcp", FakeMCP())
    monkeypatch.setattr(server_module.stdio, "isolate_stdout",
                        lambda: calls.append("isolate"))
    monkeypatch.setattr(runtime, "_COM_EXECUTOR", executor)
    monkeypatch.setattr(runtime, "_exit_process",
                        lambda code: calls.append(f"exit:{code}"))
    monkeypatch.setattr(session, "current_client", lambda: None)
    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "current_pack", lambda: None)
    monkeypatch.setattr(com_mutex, "is_held", lambda: False)

    server_module.main()

    assert calls == ["isolate", "run:stdio", "exit:0"]
    assert executor.submits == 0
