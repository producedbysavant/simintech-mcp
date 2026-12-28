"""P01: все 86 инструментов, варианты, discovery, ресурсы и baseline ответов."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from typing import Any, Dict, List

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import (
    cli_engine,
    capabilities as caps,
    execution,
    resources,
    runtime,
    session,
    surface,
)
from simintech_mcp.server import mcp
from simintech_mcp.tools import (
    files,
    help as help_tools,
    project as project_tools,
    workflows,
)

from _support import _text, _write_skill, all_tools


STRICT_MODES = [
    pytest.param("cli", "", id="cli"),
    pytest.param("file", "", id="file"),
    pytest.param("auto", "", id="auto"),
    pytest.param("", "1", id="no-com"),
]

EXTERNAL_SUBMODEL_XPRT = (
    "<Header><project><page>\n"
    "  <object>\n"
    "    <name>`U`</name>\n"
    "    <class_name>`ЭЦД2 - Источник напряжения`</class_name>\n"
    "    <obj_type>`102`</obj_type>\n"
    "    <filename>`ecd/ist/x.prt`</filename>\n"
    "    <ports><port><name>`us`</name><mode>`0`</mode></port></ports>\n"
    "  </object>\n"
    "</page></project></Header>"
)

#: Заморозка поверхности и отчёта на ревизии Task 7.
BASELINE_CAPABILITIES = {
    "schema": "simintech-capabilities/1",
    "tools": 86,
    "routes": 92,
    "statuses": {"verified": 18, "unverified": 74, "unsupported": 0},
    "decorators": {"com_threaded": 62, "plain_tool": 17,
                   "workflow_tool": 7},
    "operations": 26,
    "aliases": 26,
    "visible_search": 19,
    "catalog": 86,
}

#: Заморозка ответов репрезентативных сценариев (подстроки или точный текст).
BASELINE_RESPONSES = {
    "status_file": {
        "must": ["Режим исполнения: file", "Платформа:",
                 "Активной сессии нет"],
    },
    "doctor_passive_file": {
        "must": ["[OK] mode: file", "[WARN] com", "[WARN] license",
                 "лицензия не проверена", "[WARN] profile"],
    },
    "help_text_file": {
        "must": ["Режим исполнения:", "SIMINTECH_MCP_BACKEND",
                 "doctor(connect=True)", "simintech://capabilities",
                 "tools/list"],
    },
    "read_output_file_exact": "out.txt: строк 3\n0 1.5\n1 2.5\n2 3.5",
    "summarize_output_file_must": [
        "out.txt: точек 3, колонок 2",
        "min 1.5 при t=0, max 3.5 при t=2, среднее 2.5",
    ],
    "search_tools_names": [
        "remove_block", "apply_edits", "disconnect_wire", "connect",
        "connect_ports",
    ],
    "call_tool_add_block_error": "COM запрещён",
    "resource_status_must": ["Режим исполнения: file", "Активной сессии нет"],
    "resource_blocks_must": ["COM запрещён", "load_model"],
    "resource_capabilities_must": [
        "simintech-capabilities/1", "Режим исполнения: file",
        "tools (инструменты, 86)", "routes (маршруты, 92)",
    ],
    "resource_skills_must": ["sample-skill"],
}

#: Заморозка счётчиков вызовов: в строгих сценариях всё ноль, кроме
#: разрешённого локального поиска mmain.exe в пассивном doctor.
BASELINE_COUNTERS = {
    "find_mmain_default": 0,
    "doctor_passive_find_mmain": 1,
}


class _StrictGuard:
    """Перехват COM, процессов, executor, ScriptBridge и session-гейтов."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mp = monkeypatch
        self.violations: List[str] = []
        self.counts: Dict[str, int] = {}

    def _zero(self, target: Any, attr: str, label: str) -> None:
        self.counts.setdefault(label, 0)
        violations = self.violations
        counts = self.counts

        def boom(*args: Any, **kwargs: Any) -> Any:
            counts[label] = counts.get(label, 0) + 1
            violations.append(label)
            raise AssertionError(f"запрещённый вызов: {label}")

        self.mp.setattr(target, attr, boom)

    def _watch(self, target: Any, attr: str, label: str) -> None:
        original = getattr(target, attr)
        self.counts.setdefault(label, 0)
        counts = self.counts

        def counted(*args: Any, **kwargs: Any) -> Any:
            counts[label] = counts.get(label, 0) + 1
            return original(*args, **kwargs)

        self.mp.setattr(target, attr, counted)

    def install(self) -> "_StrictGuard":
        import simintech_api

        self._zero(simintech_api.COMClient, "connect", "COMClient.connect")
        self._zero(simintech_api.COMClient, "__init__", "COMClient.__init__")
        self._zero(simintech_api.ScriptBridge, "__init__",
                   "ScriptBridge.__init__")
        try:
            import comtypes.client as comtypes_client
        except ImportError:                                    # pragma: no cover
            pass
        else:
            self._zero(comtypes_client, "CreateObject", "CreateObject")
        self._zero(runtime._COM_EXECUTOR, "submit", "executor.submit")
        self._zero(cli_engine, "DEFAULT_RUNNER", "cli_engine.DEFAULT_RUNNER")
        self._zero(subprocess, "Popen", "subprocess.Popen")
        self._zero(subprocess, "run", "subprocess.run")
        self._zero(os, "system", "os.system")
        self._zero(workflows, "get_mmain_pids", "get_mmain_pids")
        self._zero(session, "ensure_client", "session.ensure_client")
        self._zero(session, "ensure_project", "session.ensure_project")
        self._zero(session, "ensure_pack", "session.ensure_pack")
        self._watch(cli_engine, "find_mmain", "find_mmain")
        return self


def _set_env(monkeypatch: pytest.MonkeyPatch, backend: str,
             no_com: str) -> None:
    if backend:
        monkeypatch.setenv(execution.BACKEND_ENV, backend)
    else:
        monkeypatch.delenv(execution.BACKEND_ENV, raising=False)
    if no_com:
        monkeypatch.setenv(execution.NO_COM_ENV, no_com)
    else:
        monkeypatch.delenv(execution.NO_COM_ENV, raising=False)


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_pack", None)
    monkeypatch.setattr(session, "_project_path", None)
    execution.clear_probe()
    yield
    execution.clear_probe()


def _expected_counters(guard: _StrictGuard, overrides: Dict[str, int]) -> None:
    for label, count in guard.counts.items():
        expected = overrides.get(label, 0)
        assert count == expected, (label, count, expected)


@pytest.mark.anyio
@pytest.mark.parametrize("backend,no_com", STRICT_MODES)
async def test_strict_discovery_and_resources_leave_zero_forbidden_calls(
        monkeypatch, tmp_path, backend, no_com):
    _set_env(monkeypatch, backend, no_com)
    _write_skill(tmp_path, "sample-skill",
                 "---\nname: sample-skill\ndescription: проба\n---\n"
                 "# Проба\n")
    monkeypatch.setenv("SIMINTECH_SKILLS_DIR", str(tmp_path))
    guard = _StrictGuard(monkeypatch).install()

    found = json.loads(_text(await mcp.call_tool(
        "search_tools", {"query": "connect two blocks with a wire"})))
    assert any(item["name"] == "connect" for item in found)

    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool("call_tool", {
            "name": "add_block", "arguments": {"class_name": "Константа"}})
    assert "COM запрещён" in str(excinfo.value)

    help_result = _text(await mcp.call_tool(
        "call_tool", {"name": "help_text", "arguments": {}}))
    assert "tools/list" in help_result

    # Прямой вызов скрытого инструмента мимо discovery-трансформов.
    tool = await mcp.get_tool("add_block")
    assert tool is not None
    with pytest.raises(execution.PolicyRefusal) as refusal:
        tool.fn(class_name="Константа")
    assert refusal.value.code == "com_forbidden_by_mode"

    resources_text = {
        "status": await _read_resource("simintech://status"),
        "blocks": await _read_resource("simintech://project/blocks"),
        "caps": await _read_resource("simintech://capabilities"),
        "caps_text": await _read_resource("simintech://capabilities/text"),
        "caps_json": await _read_resource("simintech://capabilities/json"),
        "caps_structure": await _read_resource(
            "simintech://capabilities/structure"),
        "caps_bad": await _read_resource("simintech://capabilities/xml"),
        "skills": await _read_resource("simintech://skills"),
    }
    assert "COM запрещён" in resources_text["blocks"]
    assert "load_model" in resources_text["blocks"]
    assert "simintech-capabilities/1" in resources_text["caps"]
    assert resources_text["caps_text"] == resources_text["caps"]
    assert "ERROR" in resources_text["caps_bad"]
    assert "schema" in resources_text["caps_structure"]
    caps_data = json.loads(resources_text["caps_json"])
    assert caps_data["schema"] == "simintech-capabilities/1"
    assert len(caps_data["tools"]) == 86
    assert len(caps_data["routes"]) == 92
    assert "sample-skill" in resources_text["skills"]
    assert tools_count(await all_tools()) == 86
    assert guard.violations == []
    _expected_counters(guard, {})


def tools_count(tools: List[Any]) -> int:
    return len(tools)


async def _read_resource(uri: str) -> str:
    result = await mcp.read_resource(uri)
    return result.contents[0].content


@pytest.mark.anyio
@pytest.mark.parametrize("backend,no_com", STRICT_MODES)
async def test_strict_variant_routes_refuse_or_stay_file(
        monkeypatch, tmp_path, backend, no_com):
    """Варианты args в строгих режимах не дают побочных эффектов."""
    _set_env(monkeypatch, backend, no_com)
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    guard = _StrictGuard(monkeypatch).install()
    policy = execution.current_policy()
    mode = policy.mode.value
    missing_xprt = str(tmp_path / "missing.xprt")
    missing_prt = str(tmp_path / "missing.prt")
    missing_model = str(tmp_path / "missing.prt")

    with pytest.raises(ToolError) as xprt_error:
        from simintech_mcp.tools import model_ir
        model_ir.load_model(path=missing_xprt)
    assert not isinstance(xprt_error.value, execution.PolicyRefusal)

    with pytest.raises(execution.PolicyRefusal) as live_error:
        from simintech_mcp.tools import model_ir
        model_ir.load_model(path="")
    assert live_error.value.code == "com_forbidden_by_mode"

    passive_doctor = workflows.doctor()
    assert "[OK] mode:" in passive_doctor
    assert guard.violations == []
    guard.violations.clear()
    if mode == "auto":
        with pytest.raises(execution.PolicyRefusal) as active_error:
            workflows.doctor(connect=True)
        assert active_error.value.code == "route_unverified_by_mode"
    else:
        active_doctor = workflows.doctor(connect=True)
        assert "[BLOCKED] com" in active_doctor

    from simintech_mcp.tools import submodel
    with pytest.raises(ToolError) as sub_xprt:
        submodel.inspect_submodel(path=missing_xprt)
    assert not isinstance(sub_xprt.value, execution.PolicyRefusal)
    with pytest.raises(execution.PolicyRefusal) as sub_prt:
        submodel.inspect_submodel(path=missing_prt)
    assert sub_prt.value.code == "com_forbidden_by_mode"
    with pytest.raises(ToolError) as sub_snapshot:
        submodel.inspect_submodel(model_ref="missing", address="S")
    assert not isinstance(sub_snapshot.value, execution.PolicyRefusal)

    bad_path = tmp_path / "sub.txt"
    bad_path.write_text("x", encoding="utf-8")
    with pytest.raises(ToolError) as sub_bad:
        submodel.inspect_submodel(path=str(bad_path))
    assert not isinstance(sub_bad.value, execution.PolicyRefusal)
    assert "ожидается .prt, .xprt или .xml" in str(sub_bad.value)

    # Внешняя библиотечная субмодель снимка требует COM: политика отказывает
    # до обработчика, guard не видит ни session.ensure_client, ни COM.
    from simintech_mcp import model_store
    model_store.clear()
    (tmp_path / "external.xprt").write_text(
        EXTERNAL_SUBMODEL_XPRT, encoding="utf-8")
    loaded_ext = json.loads(model_ir.load_model(path="external.xprt"))
    with pytest.raises(execution.PolicyRefusal) as lib_error:
        submodel.inspect_submodel(
            model_ref=loaded_ext["model_ref"], address="main::U")
    assert lib_error.value.code == "com_forbidden_by_mode"
    model_store.clear()

    from simintech_mcp.tools import cli_ops
    if mode == "file":
        with pytest.raises(execution.PolicyRefusal) as cli_err:
            cli_ops.convert_project(project_path=missing_model)
        assert cli_err.value.code == "process_forbidden_by_mode"
    elif mode == "auto":
        with pytest.raises(execution.PolicyRefusal) as cli_err:
            cli_ops.convert_project(project_path=missing_model)
        assert cli_err.value.code == "route_unverified_by_mode"
    else:
        with pytest.raises(ToolError) as cli_err:
            cli_ops.convert_project(project_path=missing_model)
        assert not isinstance(cli_err.value, execution.PolicyRefusal)

    with pytest.raises(ToolError) as role_err:
        project_tools.project_network_role()
    assert not isinstance(role_err.value, execution.PolicyRefusal)
    assert guard.violations == []
    # Пассивный doctor ищет mmain без запуска; активный в строгом режиме
    # тоже называет путь установки, но политика отклоняет COM до подключения.
    # В auto активный вариант отклоняется до тела инструмента.
    _expected_counters(guard, {"find_mmain": 1 if mode == "auto" else 2})


def test_library_submodel_runs_on_com_executor_in_com_mode(
        monkeypatch, tmp_path):
    _set_env(monkeypatch, "com", "")
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    install = tmp_path / "install"
    target = install / "bin" / "include_mvtu" / "ecd" / "ist" / "x.prt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"prt")
    monkeypatch.setenv("SIMINTECH_PATH", str(install))
    (tmp_path / "external.xprt").write_text(
        EXTERNAL_SUBMODEL_XPRT, encoding="utf-8")
    from simintech_mcp import model_store
    from simintech_mcp.tools import model_ir, submodel

    model_store.clear()
    loaded = json.loads(model_ir.load_model(path="external.xprt"))
    threads: List[str] = []

    def fake_ensure_client() -> Any:
        threads.append(threading.current_thread().name)
        raise RuntimeError("COM остановлен в тесте")

    monkeypatch.setattr(session, "current_project", lambda: None)
    monkeypatch.setattr(session, "opened_from", lambda: None)
    monkeypatch.setattr(session, "ensure_client", fake_ensure_client)

    with pytest.raises(ToolError):
        submodel.inspect_submodel(
            model_ref=loaded["model_ref"], address="main::U")
    model_store.clear()
    assert threads
    assert threads[0].startswith("simintech-com")


def test_strict_report_routes_match_runtime_modes():
    for backend, no_com in (("cli", ""), ("file", ""), ("auto", ""),
                            ("", "1")):
        env = {}
        if backend:
            env[execution.BACKEND_ENV] = backend
        if no_com:
            env[execution.NO_COM_ENV] = no_com
        policy = execution.parse_policy(env)
        data = caps.capabilities_structure(
            policy.capability_context(), mode=policy)
        assert data["summary"]["available_now"] < 92
        for route in data["routes"].values():
            if route["backend"] == "com_live":
                assert not route["available_now"], route["id"]
            if route["backend"] == "cli_headless":
                if policy.mode is execution.ExecutionMode.FILE:
                    assert route["blocked_by_mode_code"] == \
                        "process_forbidden_by_mode"
                    assert not route["available_now"]
                elif policy.mode is execution.ExecutionMode.AUTO:
                    assert route["blocked_by_mode_code"] == \
                        "route_unverified_by_mode"
                    assert not route["available_now"]
        if policy.mode is execution.ExecutionMode.AUTO:
            assert all(
                route["status"] == "verified"
                for route in data["routes"].values()
                if route["available_now"])


@pytest.mark.anyio
async def test_baseline_responses_and_counter_freeze(
        monkeypatch, tmp_path):
    """Заморозка текущих ответов и счётчиков репрезентативных сценариев."""
    data = caps.capabilities_structure()
    summary = data["summary"]
    assert data["schema"] == BASELINE_CAPABILITIES["schema"]
    assert summary["tools"] == BASELINE_CAPABILITIES["tools"]
    assert summary["routes"] == BASELINE_CAPABILITIES["routes"]
    assert summary["statuses"] == BASELINE_CAPABILITIES["statuses"]
    assert summary["decorators"] == BASELINE_CAPABILITIES["decorators"]
    assert len(data["operations"]) == BASELINE_CAPABILITIES["operations"]
    assert len(data["aliases"]) == BASELINE_CAPABILITIES["aliases"]
    assert len(await mcp.list_tools()) == \
        BASELINE_CAPABILITIES["visible_search"]
    assert len(await surface.catalog_tools(mcp)) == \
        BASELINE_CAPABILITIES["catalog"]

    output_dir = tmp_path / "out"
    output_dir.mkdir()
    (output_dir / "out.txt").write_text(
        "0 1.5\n1 2.5\n2 3.5\n", encoding="utf-8")
    skills_dir = tmp_path / "skills"
    _write_skill(skills_dir, "sample-skill",
                 "---\nname: sample-skill\ndescription: проба\n---\n")

    with monkeypatch.context() as mp:
        _set_env(mp, "file", "")
        mp.setenv("SIMINTECH_OUTPUT_DIR", str(output_dir))
        mp.setenv("SIMINTECH_SKILLS_DIR", str(skills_dir))
        guard = _StrictGuard(mp).install()
        status_text = project_tools.status()
        help_text = help_tools.help_text()
        read_text = files.read_output_file("out.txt")
        summary_text = files.summarize_output_file("out.txt")
        for needle in BASELINE_RESPONSES["status_file"]["must"]:
            assert needle in status_text, needle
        for needle in BASELINE_RESPONSES["help_text_file"]["must"]:
            assert needle in help_text, needle
        assert read_text == BASELINE_RESPONSES["read_output_file_exact"]
        for needle in BASELINE_RESPONSES["summarize_output_file_must"]:
            assert needle in summary_text, needle
        assert guard.violations == []
        _expected_counters(
            guard, {"find_mmain": BASELINE_COUNTERS["find_mmain_default"]})
        assert guard.counts["find_mmain"] == 0

    with monkeypatch.context() as mp:
        _set_env(mp, "file", "")
        guard = _StrictGuard(mp).install()
        doctor_text = workflows.doctor()
        for needle in BASELINE_RESPONSES["doctor_passive_file"]["must"]:
            assert needle in doctor_text, needle
        assert guard.violations == []
        _expected_counters(
            guard,
            {"find_mmain": BASELINE_COUNTERS[
                "doctor_passive_find_mmain"]})
        assert guard.counts["find_mmain"] == 1

    with monkeypatch.context() as mp:
        _set_env(mp, "file", "")
        guard = _StrictGuard(mp).install()
        found = json.loads(_text(await mcp.call_tool(
            "search_tools", {"query": "connect two blocks with a wire"})))
        assert [item["name"] for item in found] == \
            BASELINE_RESPONSES["search_tools_names"]
        with pytest.raises(ToolError) as excinfo:
            await mcp.call_tool("call_tool", {
                "name": "add_block",
                "arguments": {"class_name": "Константа"}})
        assert BASELINE_RESPONSES["call_tool_add_block_error"] in \
            str(excinfo.value)
        assert guard.violations == []
        _expected_counters(guard, {})

    with monkeypatch.context() as mp:
        _set_env(mp, "file", "")
        mp.setenv("SIMINTECH_SKILLS_DIR", str(skills_dir))
        guard = _StrictGuard(mp).install()
        assert all(
            needle in resources.resource_status()
            for needle in BASELINE_RESPONSES["resource_status_must"])
        assert all(
            needle in resources.resource_project_blocks()
            for needle in BASELINE_RESPONSES["resource_blocks_must"])
        caps_text = resources.resource_capabilities()
        assert all(
            needle in caps_text
            for needle in BASELINE_RESPONSES["resource_capabilities_must"])
        caps_json = json.loads(resources.resource_capabilities_format("json"))
        assert caps_json["summary"]["statuses"] == \
            BASELINE_CAPABILITIES["statuses"]
        assert all(
            needle in resources.resource_skills()
            for needle in BASELINE_RESPONSES["resource_skills_must"])
        assert guard.violations == []
        _expected_counters(guard, {})
