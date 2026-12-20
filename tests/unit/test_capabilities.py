"""Реестр возможностей и выбор бэкенда: кому CLI, кому живой COM."""

from __future__ import annotations

import pytest

from simintech_mcp import capabilities as caps


REQUIRED_OPERATIONS = {
    "get_block_params", "inspect_model", "list_blocks", "list_wires",
    "check_model_layout", "audit_routing", "layout_place", "rename_blocks",
    "signal_table", "run", "simulate", "convert_project", "run_project_file",
    "run_macro_file", "apply_edits", "get_signal", "set_signal",
    "save_project", "screenshot", "export_model_text", "import_model_text",
}


def test_backend_values_are_stable():
    values = {backend.value for backend in caps.Backend}
    assert {"com_live", "cli_headless", "file_only", "contour",
            "page_script"} <= values
    assert caps.Backend("com_live") is caps.Backend.COM_LIVE
    assert caps.Backend.COM == caps.Backend.COM_LIVE


def test_registry_contains_required_operations():
    missing = REQUIRED_OPERATIONS - set(caps.OPERATIONS)
    assert not missing, f"нет операций: {sorted(missing)}"


def test_every_operation_is_consistent():
    for name, cap in caps.OPERATIONS.items():
        assert cap.operation == name
        assert cap.backends, f"{name}: пустой список бэкендов"
        assert len(set(cap.backends)) == len(cap.backends)
        if cap.com_only_reason:
            assert cap.backends == (caps.Backend.COM_LIVE,), name
        if cap.live_required:
            assert caps.Backend.CLI_HEADLESS not in cap.backends
            assert caps.Backend.FILE_ONLY not in cap.backends
        if cap.script_budget_chars is not None:
            assert 0 < cap.script_budget_chars <= 5000, name


def test_com_only_tdata_descriptor():
    for name in ("get_signal", "set_signal"):
        cap = caps.get_capability(name)
        assert cap.com_only_reason == "TDataDescriptor"
        assert cap.backends == (caps.Backend.COM_LIVE,)


def test_com_only_step_by_step_live_control():
    cap = caps.get_capability("run")
    assert cap.com_only_reason
    assert "live" in cap.com_only_reason.lower()
    assert cap.live_required is True
    assert cap.backends == (caps.Backend.COM_LIVE,)


def test_cli_only_operations_use_cli():
    for name in ("convert_project", "run_project_file", "run_macro_file"):
        cap = caps.get_capability(name)
        assert caps.Backend.CLI_HEADLESS in cap.backends
        assert caps.Backend.COM_LIVE not in cap.backends


def test_default_selection_prefers_declared_backend():
    assert caps.select_backend("convert_project") is caps.Backend.CLI_HEADLESS
    assert caps.select_backend("run") is caps.Backend.COM_LIVE
    assert caps.select_backend("layout_place") is caps.Backend.CONTOUR


def test_live_and_dirty_forbids_cli():
    ctx = caps.CapabilityContext(live=True, dirty=True)
    assert caps.select_backend("simulate", ctx) is caps.Backend.COM_LIVE
    reasons = caps.unsupported_for_cli("convert_project", ctx)
    assert reasons and any("live+dirty" in item for item in reasons)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("convert_project", ctx)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("simulate", ctx, backend=caps.Backend.CLI_HEADLESS)


def test_running_model_forbids_contour():
    ctx = caps.CapabilityContext(state=1)
    reasons = caps.backend_block_reasons("check_model_layout",
                                         caps.Backend.CONTOUR, ctx)
    assert any("state" in item for item in reasons)
    # Чтение может уйти на COM с указанием происхождения.
    assert caps.select_backend(
        "check_model_layout", ctx) is caps.Backend.COM_LIVE
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("check_model_layout", ctx,
                            backend=caps.Backend.CONTOUR)


def test_running_model_blocks_stopped_mutating_operation():
    ctx = caps.CapabilityContext(state=3)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("layout_place", ctx)


def test_changed_file_forbids_cli_on_stale_copy():
    ctx = caps.CapabilityContext(file_changed=True)
    assert caps.unsupported_for_cli("convert_project", ctx)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("convert_project", ctx)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("run_macro_file", ctx)


def test_no_silent_fallback_for_mutating_operation():
    ctx = caps.CapabilityContext(contour_available=False)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("layout_place", ctx)
    # Явный выбор разрешен, если бэкенд исправен.
    ctx_ok = caps.CapabilityContext(com_available=False,
                                    contour_available=False)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("layout_place", ctx_ok)


def test_read_falls_back_when_preferred_unavailable():
    ctx = caps.CapabilityContext(contour_available=False)
    assert caps.select_backend("check_model_layout", ctx) is \
        caps.Backend.COM_LIVE
    no_com = caps.CapabilityContext(com_available=False)
    assert caps.select_backend("get_block_params", no_com) is \
        caps.Backend.FILE_ONLY


def test_desktop_unavailable_leaves_only_file_reads():
    ctx = caps.CapabilityContext(desktop_available=False)
    assert caps.select_backend("get_block_params", ctx) is \
        caps.Backend.FILE_ONLY
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("convert_project", ctx)
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("run", ctx)


def test_profile_busy_forbids_cli():
    ctx = caps.CapabilityContext(profile_busy=True)
    reasons = caps.unsupported_for_cli("run_project_file", ctx)
    assert any("profile_busy" in item for item in reasons)


def test_license_required_operation_refuses_without_license():
    ctx = caps.CapabilityContext(license_available=False)
    assert caps.get_capability("generate_code").needs_license is True
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("generate_code", ctx)


def test_unsupported_for_cli_lists_operations_and_reasons():
    names = caps.unsupported_for_cli()
    assert "get_signal" in names
    assert "save_project" in names
    assert "convert_project" not in names
    assert caps.unsupported_for_cli("convert_project") == ()
    reasons = caps.unsupported_for_cli("get_signal")
    assert reasons and any("TDataDescriptor" in item for item in reasons)


def test_request_object_and_context_mapping():
    request = caps.CapabilityRequest(
        operation="convert_project",
        backend=caps.Backend.CLI_HEADLESS)
    ctx = {"live": True, "dirty": True}
    with pytest.raises(caps.CapabilityError):
        caps.select_backend(request, ctx)
    ctx_clean = caps.CapabilityContext()
    assert caps.select_backend(request, ctx_clean) is caps.Backend.CLI_HEADLESS
    assert caps.select_backend("run", {"live": True}) is caps.Backend.COM_LIVE


def test_unknown_operation_and_backend_refused():
    with pytest.raises(caps.CapabilityError):
        caps.get_capability("нет_такой_операции")
    with pytest.raises(caps.CapabilityError):
        caps.select_backend("run", backend=caps.Backend.CLI_HEADLESS)
    with pytest.raises(caps.CapabilityError):
        caps.get_capability("__missing__")


def test_simulation_engine_selector():
    assert caps.select_simulation_engine(
        caps.CapabilityContext()) is caps.Backend.COM_LIVE
    live_ctx = caps.CapabilityContext(live=True, dirty=True)
    assert caps.select_simulation_engine(live_ctx) is caps.Backend.COM_LIVE


def test_capabilities_report_text_and_structure():
    ctx = caps.CapabilityContext(
        installation_version="2.26.6.23",
        live=True, dirty=True,
        profile_busy=False)
    text = caps.capabilities_report(ctx)
    assert isinstance(text, str)
    assert "simintech-capabilities/1" in text
    assert "convert_project" in text
    assert "2.26.6.23" in text
    assert "live+dirty" in text

    data = caps.capabilities_report(ctx, as_dict=True)
    assert isinstance(data, dict)
    assert data["schema"] == "simintech-capabilities/1"
    assert data["installation_version"] == "2.26.6.23"
    ops = data["operations"]
    assert "get_signal" in ops
    assert ops["get_signal"]["com_only_reason"] == "TDataDescriptor"
    assert ops["convert_project"]["cli_supported"] is False
    assert data["context"]["live"] is True
    assert data["context"]["dirty"] is True

    json_text = caps.capabilities_report(ctx, format="json")
    assert isinstance(json_text, str)
    assert '"schema"' in json_text
    structure = caps.capabilities_structure(ctx)
    assert structure["operations"]["run"]["backends"] == ["com_live"]


def test_capability_normalizes_string_backends_and_limitations():
    cap = caps.OperationCapability(
        operation="probe",
        backends=("cli_headless",),
        limitations=["только чтение"],
    )
    assert cap.backends == (caps.Backend.CLI_HEADLESS,)
    assert cap.limitations == ("только чтение",)
