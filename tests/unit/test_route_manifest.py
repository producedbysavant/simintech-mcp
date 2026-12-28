"""Реестр маршрутов 86 инструментов, честный отчёт возможностей и алиасы."""

from __future__ import annotations

import importlib
import json
import re
from pathlib import Path
from typing import Dict

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import (
    capabilities as caps,
    execution,
    route_manifest as rm,
    runtime,
    session,
)
from simintech_mcp.tools import project as project_tools

from _support import all_tools


REQUIRED_SECTIONS = {
    "schema", "mode", "tools", "routes", "aliases", "context", "operations",
}

OLD_OPERATION_KEYS = {
    "get_block_params", "inspect_model", "list_blocks", "list_wires",
    "check_model_layout", "audit_routing", "export_model_text", "layout_place",
    "rename_blocks", "signal_table", "apply_edits", "import_model_text", "run",
    "step", "stop", "get_time", "simulate", "convert_project",
    "run_project_file", "run_macro_file", "run_pack_file", "generate_code",
    "get_signal", "set_signal", "save_project", "screenshot",
}

EXACT_LEGACY_KEYS = OLD_OPERATION_KEYS - {
    "signal_table", "run_pack_file", "generate_code", "screenshot",
}

REQUIRED_VARIANTS = {
    "load_model:file_path", "load_model:live_project",
    "doctor:passive", "doctor:active",
    "inspect_submodel:snapshot", "inspect_submodel:library",
    "inspect_submodel:file_xprt", "inspect_submodel:file_invalid",
    "inspect_submodel:file_prt",
    "project_network_role:file",
    "convert_project:cli", "run_macro_file:cli", "run_project_file:cli",
    "build_model:live_project", "simulate:live_project",
    "build_and_verify:live_project", "inspect_model:live_project",
}

OLD_OPERATION_FIELDS = {
    "operation", "backends", "selected_backend", "selection_error",
    "live_required", "live_allowed", "requires_stopped",
    "shifts_model_time", "resets_model_time", "writes_model",
    "script_budget_chars", "needs_license", "com_only_reason",
    "limitations", "cli_supported", "cli_block_reasons",
}

INNER_SUBMODEL_XPRT = (
    "<Header><project><page>\n"
    "  <object>\n"
    "    <name>`SM`</name>\n"
    "    <class_name>`ЭП - ИНВ - Инвертор`</class_name>\n"
    "    <obj_type>`102`</obj_type>\n"
    "    <ports><port><name>`PWM`</name><mode>`0`</mode></port></ports>\n"
    "    <page>\n"
    "      <object><name>`G`</name><class_name>`Усилитель`</class_name>\n"
    "        <obj_type>`100`</obj_type>\n"
    "        <ports><port><name>`outport`</name><mode>`1`</mode></port>\n"
    "          <port><name>`inport`</name><mode>`0`</mode></port></ports>\n"
    "      </object>\n"
    "    </page>\n"
    "  </object>\n"
    "</page></project></Header>"
)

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


@pytest.mark.anyio
async def test_manifest_covers_all_86_registered_tools():
    tools = await all_tools()
    registered = {tool.name for tool in tools}
    assert len(registered) == 86
    assert set(rm.TOOL_ROUTES) == registered
    assert set(rm.tool_names()) == registered
    assert len(rm.TOOL_ROUTES) == 86


@pytest.mark.anyio
async def test_manifest_decorator_distribution_matches_runtime_marks():
    tools = await all_tools()
    by_name = {tool.name: tool for tool in tools}
    counts: Dict[str, int] = {}
    for name, route in rm.TOOL_ROUTES.items():
        tool = by_name[name]
        fn = tool.fn
        if getattr(fn, runtime.WORKFLOW_MARK, False):
            actual = "workflow_tool"
        elif getattr(fn, runtime.COM_THREAD_MARK, None) is True:
            actual = "com_threaded"
        elif getattr(fn, runtime.COM_THREAD_MARK, None) is False:
            actual = "plain_tool"
        else:
            actual = "unknown"
        assert route.decorator == actual, name
        counts[actual] = counts.get(actual, 0) + 1
    assert counts == {"com_threaded": 62, "plain_tool": 17,
                      "workflow_tool": 7}


@pytest.mark.anyio
async def test_every_handler_exists_and_matches_registered_tool_fn():
    tools = await all_tools()
    by_name = {tool.name: tool for tool in tools}
    for name, route in rm.TOOL_ROUTES.items():
        module_name, attr = route.handler.rsplit(".", 1)
        module = importlib.import_module(module_name)
        assert hasattr(module, attr), route.handler
        assert getattr(module, attr) is by_name[name].fn, name
        assert route.operation == name, name


def test_manifest_variants_and_statuses_are_consistent():
    assert set(rm.ROUTE_KINDS) == set(rm.BACKENDS)
    seen_ids: set[str] = set()
    statuses: Dict[str, int] = {status: 0 for status in rm.STATUSES}
    for name, route in rm.TOOL_ROUTES.items():
        assert route.effect in rm.EFFECTS, name
        assert route.decorator in rm.DECORATORS
        assert route.variants, name
        for variant in route.variants:
            assert variant.id not in seen_ids, variant.id
            seen_ids.add(variant.id)
            assert variant.id.startswith(name + ":"), variant.id
            assert variant.backend in rm.BACKENDS
            assert variant.status in rm.STATUSES
            assert variant.route_kind == rm.ROUTE_KINDS[variant.backend]
            assert variant.evidence.strip(), variant.id
            assert variant.limitations, variant.id
            assert set(variant.required_contexts) <= set(
                rm.REQUIRED_CONTEXTS)
            statuses[variant.status] += 1
    assert len(seen_ids) == 92
    assert statuses == {"verified": 18, "unverified": 74, "unsupported": 0}


def test_statuses_are_not_inflated():
    for _route, variant in rm.iter_variants():
        if variant.status == rm.STATUS_VERIFIED:
            assert variant.backend in {
                rm.BACKEND_FILE, rm.BACKEND_PASSIVE}, variant.id
            assert "P01" in variant.evidence or "tests/unit/" in variant.evidence
        if variant.backend in {rm.BACKEND_COM, rm.BACKEND_CLI}:
            assert variant.status != rm.STATUS_VERIFIED, variant.id
        if variant.backend == rm.BACKEND_CLI:
            assert variant.status == rm.STATUS_UNVERIFIED, variant.id
            assert "Windows" in variant.evidence, variant.id
        if variant.backend == rm.BACKEND_COM:
            assert variant.status == rm.STATUS_UNVERIFIED, variant.id
            assert "Windows" in variant.evidence, variant.id


def test_evidence_references_exist_and_name_protocol():
    root = Path(__file__).resolve().parents[2]
    for _route, variant in rm.iter_variants():
        assert re.search(r"\bP\d\d\b", variant.evidence), variant.id
        refs = re.findall(
            r"tests/unit/[A-Za-z0-9_]+\.py(?:::[A-Za-z0-9_]+)?",
            variant.evidence)
        assert refs, variant.id
        for ref in refs:
            if "::" in ref:
                path_text, func = ref.split("::", 1)
                path = root / path_text
                assert path.is_file(), ref
                text = path.read_text(encoding="utf-8")
                assert re.search(r"def\s+" + re.escape(func) + r"\b", text), ref
            else:
                assert (root / ref).is_file(), ref


def test_required_variant_coverage():
    ids = {variant.id for _route, variant in rm.iter_variants()}
    assert REQUIRED_VARIANTS <= ids, sorted(REQUIRED_VARIANTS - ids)


def test_required_contexts_and_variants_selection():
    assert rm.resolve_variant("load_model", kwargs={"path": "a.xprt"}).id \
        == "load_model:file_path"
    assert rm.resolve_variant("load_model", kwargs={"path": ""}).id \
        == "load_model:live_project"
    assert rm.resolve_variant("load_model").id == "load_model:live_project"
    assert rm.resolve_variant("load_model", ("a.xprt",)).id \
        == "load_model:file_path"
    assert rm.resolve_variant("doctor").id == "doctor:passive"
    assert rm.resolve_variant("doctor", kwargs={"connect": True}).id \
        == "doctor:active"
    assert rm.resolve_variant("doctor", (True,)).id == "doctor:active"
    assert rm.resolve_variant(
        "inspect_submodel", kwargs={"path": "C:/x/sub.xprt"}).id \
        == "inspect_submodel:file_xprt"
    assert rm.resolve_variant(
        "inspect_submodel", kwargs={"path": "C:/x/sub.prt"}).id \
        == "inspect_submodel:file_prt"
    assert rm.resolve_variant(
        "inspect_submodel", kwargs={"path": "C:/x/sub.txt"}).id \
        == "inspect_submodel:file_invalid"
    assert rm.resolve_variant(
        "inspect_submodel",
        kwargs={"model_ref": "r", "address": "S"}).id \
        == "inspect_submodel:snapshot"
    assert rm.route_status("convert_project") == "unverified"
    assert rm.resolve_variant("unknown_tool") is None


def test_planner_kinds_follow_manifest_variants(tmp_path):
    from simintech_mcp.execution import planner
    xprt = str(tmp_path / "sub.xprt")
    prt = str(tmp_path / "sub.prt")
    assert planner.plan_tool(
        "load_model", kwargs={"path": xprt}).kind is planner.RouteKind.FILE
    assert planner.plan_tool(
        "load_model", kwargs={"path": ""}).kind is planner.RouteKind.COM
    assert planner.plan_tool(
        "inspect_submodel", kwargs={"path": xprt}).kind is planner.RouteKind.FILE
    assert planner.plan_tool(
        "inspect_submodel", kwargs={"path": prt}).kind is planner.RouteKind.COM
    invalid_plan = planner.plan_tool(
        "inspect_submodel", kwargs={"path": str(tmp_path / "sub.txt")})
    assert invalid_plan.kind is planner.RouteKind.FILE
    assert invalid_plan.route_id == "inspect_submodel:file_invalid"
    assert planner.plan_tool(
        "inspect_submodel",
        kwargs={"model_ref": "r", "address": "S"}).kind is planner.RouteKind.FILE
    assert planner.plan_tool(
        "convert_project").kind is planner.RouteKind.CLI
    assert planner.plan_tool(
        "convert_project").status == "unverified"
    assert planner.plan_tool("help_text").status == "verified"
    assert planner.plan_tool("status").status == "verified"


def test_inspect_submodel_snapshot_vs_library_and_file_invalid(
        monkeypatch, tmp_path):
    from simintech_mcp import model_store
    from simintech_mcp.execution import planner
    from simintech_mcp.tools import model_ir, submodel

    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("SIMINTECH_MCP_BACKEND", "file")
    model_store.clear()
    try:
        (tmp_path / "inner.xprt").write_text(
            INNER_SUBMODEL_XPRT, encoding="utf-8")
        loaded = json.loads(model_ir.load_model(path="inner.xprt"))
        internal_ref = loaded["model_ref"]
        internal = rm.resolve_variant(
            "inspect_submodel",
            kwargs={"model_ref": internal_ref, "address": "main::SM"})
        assert internal.id == "inspect_submodel:snapshot"
        internal_plan = planner.plan_tool(
            "inspect_submodel",
            kwargs={"model_ref": internal_ref, "address": "main::SM"})
        assert internal_plan.kind is planner.RouteKind.FILE
        assert internal_plan.status == "verified"
        assert internal_plan.route_id == "inspect_submodel:snapshot"

        (tmp_path / "external.xprt").write_text(
            EXTERNAL_SUBMODEL_XPRT, encoding="utf-8")
        loaded_ext = json.loads(model_ir.load_model(path="external.xprt"))
        external_ref = loaded_ext["model_ref"]
        library = rm.resolve_variant(
            "inspect_submodel",
            kwargs={"model_ref": external_ref, "address": "main::U"})
        assert library.id == "inspect_submodel:library"
        library_plan = planner.plan_tool(
            "inspect_submodel",
            kwargs={"model_ref": external_ref, "address": "main::U"})
        assert library_plan.kind is planner.RouteKind.COM
        assert library_plan.status == "unverified"
        assert library_plan.variant == "library"
        assert library_plan.route_id == "inspect_submodel:library"

        bad_ext = tmp_path / "sub.txt"
        bad_ext.write_text("x", encoding="utf-8")
        invalid = rm.resolve_variant(
            "inspect_submodel", kwargs={"path": str(bad_ext)})
        assert invalid.id == "inspect_submodel:file_invalid"
        with pytest.raises(ToolError) as exc:
            submodel.inspect_submodel(path=str(bad_ext))
        assert not isinstance(exc.value, execution.PolicyRefusal)
        assert "ожидается .prt, .xprt или .xml" in str(exc.value)
    finally:
        model_store.clear()


def test_doctor_active_auto_report_and_planner_agree():
    from simintech_mcp.execution import planner

    auto = execution.parse_policy({execution.BACKEND_ENV: "auto"})
    report = caps.capabilities_structure(
        auto.capability_context(), mode=auto)
    route = report["routes"]["doctor:active"]
    plan = planner.plan_tool("doctor", kwargs={"connect": True})
    assert plan.kind is planner.RouteKind.PASSIVE
    assert plan.route_id == "doctor:active"
    assert plan.variant == "active"
    assert plan.status == "unverified"
    with pytest.raises(execution.PolicyRefusal) as exc:
        execution.enforce_plan(plan, auto)
    assert exc.value.code == route["blocked_by_mode_code"] == \
        "route_unverified_by_mode"

    for mode in ("cli", "file"):
        policy = execution.parse_policy({execution.BACKEND_ENV: mode})
        data = caps.capabilities_structure(
            policy.capability_context(), mode=policy)
        assert data["routes"]["doctor:active"]["blocked_by_mode_code"] == \
            "com_forbidden_by_mode"
        assert planner.plan_tool(
            "doctor", kwargs={"connect": True}).kind is \
            planner.RouteKind.PASSIVE


def test_legacy_26_operation_keys_have_explicit_mapping():
    assert set(caps.OPERATIONS) == OLD_OPERATION_KEYS
    assert set(caps.LEGACY_OPERATION_TOOLS) == OLD_OPERATION_KEYS
    assert set(rm.LEGACY_OPERATION_TOOLS) == OLD_OPERATION_KEYS
    for key in EXACT_LEGACY_KEYS:
        assert caps.LEGACY_OPERATION_TOOLS[key] == (key,), key
        assert caps.OPERATIONS[key].mcp_tools == (key,), key
        assert caps.OPERATIONS[key].implemented is True
    assert caps.LEGACY_OPERATION_TOOLS["screenshot"] == ("save_screenshot",)
    assert caps.OPERATIONS["screenshot"].mcp_tools == ("save_screenshot",)
    assert caps.LEGACY_OPERATION_TOOLS["signal_table"] == (
        "insert_signals", "remove_signals")
    assert caps.OPERATIONS["signal_table"].mcp_tools == (
        "insert_signals", "remove_signals")
    for key in ("run_pack_file", "generate_code"):
        assert caps.LEGACY_OPERATION_TOOLS[key] == ()
        cap = caps.OPERATIONS[key]
        assert cap.mcp_tools == ()
        assert cap.implemented is False
        assert cap.planned is True
        assert key not in rm.TOOL_ROUTES
    assert caps.get_capability("save_screenshot").operation == "screenshot"
    assert caps.get_capability("insert_signals").operation == "signal_table"
    assert caps.get_capability("remove_signals").operation == "signal_table"


def test_select_simulation_engine_docstring_matches_behavior():
    doc = caps.select_simulation_engine.__doc__ or ""
    assert "COM-only" in doc
    assert "офлайн CLI по умолчанию" not in doc
    assert caps.select_simulation_engine(caps.CapabilityContext()) is \
        caps.Backend.COM_LIVE


def test_capabilities_structure_sections_and_counts():
    data = caps.capabilities_structure()
    assert REQUIRED_SECTIONS <= set(data)
    assert data["schema"] == caps.REPORT_SCHEMA
    assert data["summary"]["tools"] == 86
    assert data["summary"]["routes"] == 92
    assert data["summary"]["statuses"] == {
        "verified": 18, "unverified": 74, "unsupported": 0}
    assert data["summary"]["decorators"] == {
        "com_threaded": 62, "plain_tool": 17, "workflow_tool": 7}
    assert len(data["tools"]) == 86
    assert len(data["routes"]) == 92
    assert len(data["aliases"]) == 26
    assert len(data["operations"]) == 26
    assert data["aliases"]["screenshot"] == ["save_screenshot"]
    assert data["aliases"]["signal_table"] == [
        "insert_signals", "remove_signals"]
    assert data["aliases"]["run_pack_file"] == []
    assert data["aliases"]["generate_code"] == []
    assert data["mode"]["mode"] == "com"
    assert data["declared"]["tool_count"] == 86
    assert data["declared"]["operation_count"] == 26


def test_report_context_without_explicit_request_is_unknown_not_true():
    data = caps.capabilities_structure()
    ctx = data["context"]
    assert ctx["source"] == "policy"
    for field in ("live", "dirty", "state", "file_changed",
                  "desktop_available", "license_available",
                  "profile_busy"):
        assert ctx[field] is None, field
    assert "live" in ctx["unknown_fields"]
    assert ctx["file_available"] is True
    assert ctx["com_available"] is True
    assert "com_live" in ctx["available_backends"]


def test_report_context_explicit_preserves_old_fields():
    ctx = caps.CapabilityContext(
        installation_version="2.26.6.23", live=True, dirty=True,
        profile_busy=False)
    data = caps.capabilities_structure(ctx)
    assert data["installation_version"] == "2.26.6.23"
    assert data["context"]["source"] == "explicit"
    assert data["context"]["live"] is True
    assert data["context"]["dirty"] is True
    assert data["context"]["unknown_fields"] == []
    ops = data["operations"]
    assert OLD_OPERATION_FIELDS <= set(ops["get_signal"])
    assert ops["get_signal"]["com_only_reason"] == "TDataDescriptor"
    assert ops["convert_project"]["cli_supported"] is False
    assert ops["screenshot"]["mcp_tools"] == ["save_screenshot"]
    assert ops["signal_table"]["mcp_tools"] == [
        "insert_signals", "remove_signals"]
    assert ops["run_pack_file"]["selected_backend"] is None
    assert ops["run_pack_file"]["planned"] is True
    assert ops["run_pack_file"]["status"] == "unsupported"
    assert ops["get_signal"]["status"] == "unverified"
    assert ops["get_signal"]["actual_backends"] == ["com_live"]


def test_report_text_json_structure_are_consistent():
    ctx = caps.CapabilityContext(
        installation_version="2.26.6.23", live=True, dirty=True,
        profile_busy=False)
    structure = caps.capabilities_structure(ctx)
    json_text = caps.capabilities_report(ctx, format="json")
    assert isinstance(json_text, str)
    assert json.loads(json_text) == structure
    as_struct = caps.capabilities_report(ctx, format="structure")
    assert as_struct == structure
    assert caps.capabilities_report(ctx, as_dict=True) == structure

    text = caps.capabilities_report(ctx)
    assert isinstance(text, str)
    for needle in (
        "simintech-capabilities/1", "Режим исполнения:", "2.26.6.23",
        "convert_project", "live+dirty", "tools (инструменты, 86)",
        "routes (маршруты, 92)", "aliases (алиасы операций, 26)",
        "operations (операции, 26)", "load_model:file_path",
        "doctor:active", "inspect_submodel:file_xprt",
    ):
        assert needle in text, needle


@pytest.mark.parametrize("mode", ["cli", "file", "auto"])
def test_report_blocked_by_mode_separate_from_unsupported(mode):
    policy = execution.parse_policy({execution.BACKEND_ENV: mode})
    data = caps.capabilities_structure(
        policy.capability_context(), mode=policy)
    for route in data["routes"].values():
        if route["backend"] == "com_live":
            assert route["blocked_by_mode"], route["id"]
            if mode == "auto" and route["id"] == "doctor:active":
                assert route["blocked_by_mode_code"] == \
                    "route_unverified_by_mode", route["id"]
            else:
                assert route["blocked_by_mode_code"] in {
                    "com_forbidden_by_mode", "mode_config_error"}, route["id"]
            assert route["available_now"] is False, route["id"]
        elif route["backend"] == "cli_headless":
            if mode == "file":
                assert route["blocked_by_mode_code"] == \
                    "process_forbidden_by_mode", route["id"]
                assert route["available_now"] is False
            elif mode == "auto":
                assert route["blocked_by_mode_code"] == \
                    "route_unverified_by_mode", route["id"]
                assert route["available_now"] is False
            else:
                assert route["blocked_by_mode"] is None, route["id"]
        else:
            assert route["blocked_by_mode"] is None, route["id"]
        assert route["unsupported"] is (
            route["status"] == rm.STATUS_UNSUPPORTED)
    if mode == "auto":
        for route in data["routes"].values():
            if route["available_now"]:
                assert route["status"] == rm.STATUS_VERIFIED, route["id"]
                assert route["backend"] in {"file_only", "passive"}, \
                    route["id"]
        assert data["operations"]["get_signal"]["selected_backend"] is None
        assert data["operations"]["convert_project"]["selected_backend"] \
            is None


def test_auto_backend_selection_refuses_unverified_and_com():
    ctx = caps.CapabilityContext()
    for operation in sorted(caps.OPERATIONS):
        with pytest.raises(caps.CapabilityError) as excinfo:
            caps.select_backend(operation, ctx, mode="auto")
        assert "auto" in str(excinfo.value)


def test_network_role_reads_dbconf_without_com(monkeypatch, tmp_path):
    source = tmp_path / "model.prt"
    source.write_bytes(b"PRT")
    (tmp_path / "model.dblocalconf").write_text(
        "<?xml version='1.0' encoding='utf-8'?>"
        "<Header><dbconfig><srvenable>`1`</srvenable>"
        "<remenable>`0`</remenable><sync>`1`</sync>"
        "<srvport>`19000`</srvport></dbconfig></Header>",
        encoding="utf-8")
    monkeypatch.setattr(session, "opened_from", lambda: str(source))

    text = project_tools.project_network_role()

    assert "Роль узла: сервер" in text
    assert "Синхронизация модельного времени: да" in text
    assert "Порт приёма данных: 19000" in text


def test_network_role_without_opened_file_is_an_error(monkeypatch):
    monkeypatch.setattr(session, "opened_from", lambda: None)
    with pytest.raises(ToolError):
        project_tools.project_network_role()


def test_report_blocks_live_com_routes_without_live_or_project():
    policy = execution.parse_policy({execution.BACKEND_ENV: "com"})
    no_live = caps.capabilities_structure(
        caps.CapabilityContext(live=False, project_open=False),
        mode=policy)
    route_no_live = no_live["routes"]["get_block_params:live"]
    assert route_no_live["available_now"] is False
    assert "live=False" in route_no_live["blocked_by_context"]
    assert "project_open=False" in route_no_live["blocked_by_context"]

    live_no_project = caps.capabilities_structure(
        caps.CapabilityContext(live=True, project_open=False),
        mode=policy)
    assert live_no_project["routes"]["get_block_params:live"][
        "available_now"] is False
    assert live_no_project["routes"]["create_project:live"][
        "available_now"] is True
    assert live_no_project["routes"]["open_project:live"][
        "available_now"] is True

    unknown_project = caps.capabilities_structure(
        caps.CapabilityContext(live=True), mode=policy)
    route_unknown = unknown_project["routes"]["get_block_params:live"]
    assert route_unknown["available_now"] is False
    assert "project_open=unknown" in route_unknown["blocked_by_context"]
