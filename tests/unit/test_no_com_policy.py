"""P01: отсутствие скрытого COM и запуска процессов в строгих режимах."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import (
    cli_engine,
    execution,
    runtime,
    session,
)
from simintech_mcp.server import mcp
from simintech_mcp.tools import help as help_tools
from simintech_mcp.tools import model_ir, workflows

from _support import _text, all_tools


STRICT_MODES = [
    pytest.param("cli", "", id="cli"),
    pytest.param("file", "", id="file"),
    pytest.param("auto", "", id="auto"),
    pytest.param("", "1", id="no-com"),
]


def _set_env(monkeypatch, backend: str, no_com: str) -> None:
    if backend:
        monkeypatch.setenv(execution.BACKEND_ENV, backend)
    else:
        monkeypatch.delenv(execution.BACKEND_ENV, raising=False)
    if no_com:
        monkeypatch.setenv(execution.NO_COM_ENV, no_com)
    else:
        monkeypatch.delenv(execution.NO_COM_ENV, raising=False)


def _install_guard(monkeypatch) -> List[str]:
    violations: List[str] = []

    def boom(label: str) -> Any:
        def inner(*args: Any, **kwargs: Any) -> Any:
            violations.append(label)
            raise AssertionError(f"запрещённый вызов: {label}")
        return inner

    def patch(target: Any, attr: str, label: str) -> None:
        monkeypatch.setattr(target, attr, boom(label))

    import simintech_api

    patch(simintech_api.COMClient, "connect", "COMClient.connect")
    patch(simintech_api.COMClient, "__init__", "COMClient.__init__")
    patch(simintech_api.ScriptBridge, "__init__", "ScriptBridge.__init__")
    try:
        import comtypes.client as comtypes_client
    except ImportError:                                        # pragma: no cover
        pass
    else:
        patch(comtypes_client, "CreateObject", "CreateObject")
    patch(runtime._COM_EXECUTOR, "submit", "executor.submit")
    patch(cli_engine, "DEFAULT_RUNNER", "cli_engine.DEFAULT_RUNNER")
    patch(subprocess, "Popen", "subprocess.Popen")
    patch(subprocess, "run", "subprocess.run")
    patch(os, "system", "os.system")
    patch(workflows, "get_mmain_pids", "get_mmain_pids")
    return violations


@pytest.fixture(autouse=True)
def _clean_session(monkeypatch):
    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_pack", None)
    monkeypatch.setattr(session, "_project_path", None)
    execution.clear_probe()
    yield
    execution.clear_probe()


def _schema_value(name: str, schema: Dict[str, Any], tmp_path: Path) -> Any:
    variants = schema.get("anyOf")
    if variants:
        for item in variants:
            if item.get("type") != "null":
                return _schema_value(name, item, tmp_path)
    typ = schema.get("type")
    if typ == "string":
        if name in ("path", "project_path", "output_path"):
            return str(tmp_path / "missing.prt")
        return "x"
    if typ == "integer":
        return 0
    if typ == "number":
        return 0.0
    if typ == "boolean":
        return False
    if typ == "array":
        return []
    if typ == "object":
        return {}
    return "x"


def _required_args(tool: Any, tmp_path: Path) -> Dict[str, Any]:
    schema = tool.parameters or {}
    properties = schema.get("properties") or {}
    result: Dict[str, Any] = {}
    for name in schema.get("required", []):
        result[name] = _schema_value(name, properties.get(name, {}), tmp_path)
    return result


@pytest.mark.anyio
@pytest.mark.parametrize("backend,no_com", STRICT_MODES)
async def test_all_81_tools_no_com_or_process_in_strict_mode(
        monkeypatch, tmp_path, backend, no_com):
    _set_env(monkeypatch, backend, no_com)
    violations = _install_guard(monkeypatch)
    policy = execution.current_policy()

    tools = await all_tools()
    assert len(tools) == 81
    for tool in tools:
        args = _required_args(tool, tmp_path)
        plan = execution.plan_tool(tool.name, kwargs=args)
        assert plan is not None, tool.name
        outcome: Any = None
        error: BaseException | None = None
        try:
            outcome = tool.fn(**args)
        except BaseException as exc:                           # noqa: BLE001
            error = exc
        assert violations == [], f"{tool.name}: {violations}"
        if plan.kind is execution.RouteKind.COM:
            assert isinstance(error, execution.PolicyRefusal), (
                f"{tool.name}: ожидался отказ политики, получено "
                f"{error!r} / {outcome!r}")
            assert error.code == "com_forbidden_by_mode"
        elif (plan.kind is execution.RouteKind.CLI
              and policy.mode is execution.ExecutionMode.FILE):
            assert isinstance(error, execution.PolicyRefusal), tool.name
            assert error.code == "process_forbidden_by_mode"
        elif (plan.kind is execution.RouteKind.CLI
              and policy.mode is execution.ExecutionMode.AUTO):
            assert isinstance(error, execution.PolicyRefusal), tool.name
            assert error.code == "route_unverified_by_mode", tool.name
        elif plan.kind is execution.RouteKind.PASSIVE:
            assert error is None and isinstance(outcome, str), tool.name
            assert outcome
        else:
            assert not isinstance(error, execution.PolicyRefusal), (
                f"{tool.name}: неожиданный отказ политики: {error}")
    assert violations == []


@pytest.mark.anyio
@pytest.mark.parametrize("backend,no_com", STRICT_MODES)
async def test_load_model_file_variant_stays_available_in_strict(
        monkeypatch, tmp_path, backend, no_com):
    _set_env(monkeypatch, backend, no_com)
    violations = _install_guard(monkeypatch)
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))

    with pytest.raises(ToolError) as excinfo:
        model_ir.load_model(path=str(tmp_path / "missing.xprt"))

    assert not isinstance(excinfo.value, execution.PolicyRefusal)
    assert violations == []

    with pytest.raises(execution.PolicyRefusal):
        model_ir.load_model(path="")


@pytest.mark.anyio
@pytest.mark.parametrize("backend,no_com", STRICT_MODES)
async def test_hidden_search_help_and_docs_do_not_touch_com(
        monkeypatch, tmp_path, backend, no_com):
    _set_env(monkeypatch, backend, no_com)
    violations = _install_guard(monkeypatch)

    found = json.loads(_text(await mcp.call_tool(
        "search_tools", {"query": "connect two blocks with a wire"})))
    assert any(item["name"] == "connect" for item in found)
    assert violations == []

    with pytest.raises(ToolError) as excinfo:
        await mcp.call_tool("add_block", {"class_name": "Константа"})
    assert "COM запрещён" in str(excinfo.value)
    assert violations == []

    help_text = _text(await mcp.call_tool("help_text", {}))
    assert "Режим исполнения" in help_text
    assert "SIMINTECH_MCP_BACKEND" in help_text
    assert "doctor(connect=True)" in help_text
    assert help_tools.help_text() == help_text
    assert violations == []

    from simintech_mcp import tool_docs

    doc = await tool_docs.resource_tool("create_project")
    assert "create_project" in doc
    assert violations == []


@pytest.mark.parametrize("discovery", ["search", "all"])
def test_server_import_and_tools_list_in_discovery_modes(discovery):
    root = Path(__file__).resolve().parents[2]
    code = (
        "import asyncio\n"
        "from simintech_mcp import surface\n"
        "from simintech_mcp.server import mcp\n"
        "async def main():\n"
        "    full = await surface.catalog_tools(mcp)\n"
        "    visible = await mcp.list_tools()\n"
        "    print(len(full), len(visible))\n"
        "asyncio.run(main())\n"
    )
    env = dict(os.environ)
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SIMINTECH_MCP_BACKEND": "cli",
        "SIMINTECH_MCP_DISCOVERY": discovery,
    })
    env.pop("SIMINTECH_MCP_NO_COM", None)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    full, visible = (int(item) for item in result.stdout.strip().split())
    assert full == 81
    if discovery == "all":
        assert visible == 81
    else:
        assert visible < 81


def test_invalid_config_does_not_start_com(monkeypatch):
    monkeypatch.setenv(execution.BACKEND_ENV, "bogus")
    monkeypatch.delenv(execution.NO_COM_ENV, raising=False)
    violations = _install_guard(monkeypatch)

    with pytest.raises(execution.PolicyConfigurationError):
        execution.validate_configuration()

    assert violations == []
