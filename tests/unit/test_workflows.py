"""Композиты: порядок вызовов и контракт частичного успеха."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError

from simintech_mcp import session
from simintech_mcp.specs import BlockSpec, ModelSpec, WireSpec
from simintech_mcp.tools import workflows

from _support import _OwnedClientStub, timing, write_diagnostics


def _patch(monkeypatch, calls, name, result):
    def fake(*args, **kwargs):
        calls.append((name, args, kwargs))
        return result
    monkeypatch.setattr(workflows, name, fake)


def test_build_model_spec_imports_blocks_and_connects(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "layout_place", "расставлено")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    text = workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="k_0", type="Константа", props={"a": 2}),
                BlockSpec(name="kx_0", type="Усилитель", props={"a": 3}),
            ],
            wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
        ),
        layout=True,
    )

    imported = [c for c in calls if c[0] == "import_model_text"]
    assert imported, calls
    assert 'type = "wire"' not in imported[0][1][0]
    names = [c[0] for c in calls]
    assert names.index("fit_port_blocks") < names.index("connect"), (
        f"подгонка размеров обязана идти до connect: {names}")
    connects = [c for c in calls if c[0] == "connect"]
    assert connects and connects[0][1][:2] == ("k_0", "kx_0")
    assert "Модель собрана" in text


def test_build_model_requires_exactly_one_source():
    with pytest.raises(ToolError):
        workflows.build_model()
    with pytest.raises(ToolError):
        workflows.build_model(spec=ModelSpec(), model_text="x")


def test_build_model_reports_partial_success(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")

    def fail(*args, **kwargs):
        raise ToolError("порт занят")

    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    monkeypatch.setattr(workflows, "connect", fail)
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    text = workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="k_0", type="Константа"),
                BlockSpec(name="kx_0", type="Усилитель"),
            ],
            wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
        ),
        layout=False,
    )

    assert "Модель собрана частично" in text
    assert "WARNING" in text
    assert "порт занят" in text


def test_build_model_preflight_rejects_ports_before_connect(monkeypatch):
    """Неверный индекс порта отказывает до создания проводов (issue #264)."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints",
           ["у блока 'k_0' нет выходных портов с индексом 1; "
            "доступно выходных портов: 1 (индексы 0-based, допустимо 0..0)"])
    called = []

    def fail_connect(*args, **kwargs):
        called.append(True)
        raise AssertionError("connect не должен вызываться после отказа")

    monkeypatch.setattr(workflows, "connect", fail_connect)
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    with pytest.raises(ToolError, match="0-based"):
        workflows.build_model(
            spec=ModelSpec(
                blocks=[BlockSpec(name="k_0", type="Константа"),
                        BlockSpec(name="kx_0", type="Усилитель")],
                wires=[WireSpec(src="k_0:out:1", dst="kx_0:in:0")],
            ),
            layout=False,
        )

    assert called == [], "build_model создал провод после отказа preflight"


def test_build_model_mixed_points_refuses_before_import(monkeypatch):
    """points у части блоков: отказ до импорта, без свалки в (0,0)."""
    called = []
    monkeypatch.setattr(
        workflows, "create_project",
        lambda *args, **kwargs: called.append("create") or "проект создан")

    with pytest.raises(ToolError, match="points"):
        workflows.build_model(
            spec=ModelSpec(
                blocks=[
                    BlockSpec(name="k_0", type="Константа",
                              points=[(100.0, 100.0)]),
                    BlockSpec(name="kx_0", type="Усилитель"),
                ],
                wires=[],
            ),
            layout=True,
        )

    assert called == [], "смешанные points должны отказывать до импорта"


def test_build_model_list_blocks_failure_keeps_cause(monkeypatch):
    """Сбой list_blocks не выдаётся за неверные имена блоков."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")

    def fail_listing(*args, **kwargs):
        raise ToolError("COM-поток занят")

    monkeypatch.setattr(workflows, "list_blocks", fail_listing)
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    with pytest.raises(ToolError, match="COM-поток занят"):
        workflows.build_model(
            spec=ModelSpec(
                blocks=[BlockSpec(name="k_0", type="Константа"),
                        BlockSpec(name="kx_0", type="Усилитель")],
                wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
            ),
            layout=False,
        )


def test_build_model_preflight_failure_names_com(monkeypatch):
    """Сбой preflight по COM не выдаётся за неверный индекс."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")

    def fail_preflight(*args, **kwargs):
        raise ToolError("COM-поток занят")

    monkeypatch.setattr(workflows, "check_wire_endpoints", fail_preflight)
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    with pytest.raises(ToolError) as excinfo:
        workflows.build_model(
            spec=ModelSpec(
                blocks=[BlockSpec(name="k_0", type="Константа"),
                        BlockSpec(name="kx_0", type="Усилитель")],
                wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
            ),
            layout=False,
        )

    message = str(excinfo.value)
    assert "Проверка портов не выполнена" in message
    assert "0-based" not in message


def test_build_model_with_points_keeps_layout(monkeypatch):
    """points из спеки не перезаписываются раскладкой (issue #265)."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "layout_place", "нормализовано")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    text = workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="k_0", type="Константа",
                          points=[(100.0, 100.0)]),
                BlockSpec(name="kx_0", type="Усилитель",
                          points=[(300.0, 100.0)]),
            ],
            wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
        ),
        layout=True,
    )

    layout = [c for c in calls if c[0] == "layout_place"]
    assert layout and layout[0][2].get("normalize_only") is True
    assert "points" in text


def test_build_model_without_points_uses_layout(monkeypatch):
    """Без points сохраняется прежняя полная раскладка."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "layout_place", "расставлено")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    workflows.build_model(
        spec=ModelSpec(
            blocks=[BlockSpec(name="k_0", type="Константа"),
                    BlockSpec(name="kx_0", type="Усилитель")],
            wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
        ),
        layout=True,
    )

    layout = [c for c in calls if c[0] == "layout_place"]
    assert layout and not layout[0][2].get("normalize_only")


def test_inspect_model_uses_only_read_tools(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)")
    _patch(monkeypatch, calls, "list_wires",
           "Линий связи: 0 (блоков на странице: 1).")

    text = workflows.inspect_model()

    assert [c[0] for c in calls] == ["list_blocks", "list_wires"]
    assert "k_0" in text


def test_simulate_runs_and_summarizes(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "set_calc_time", "время задано")
    _patch(monkeypatch, calls, "run", "расчёт завершён")
    _patch(monkeypatch, calls, "get_time", 1.0)
    _patch(monkeypatch, calls, "read_output_file", "0 1")
    _patch(monkeypatch, calls, "summarize_output_file", "min/max")

    text = workflows.simulate(
        end_time=2.0, to_time=1.0, output_path="out.txt")

    assert [c[0] for c in calls] == [
        "set_calc_time", "run", "get_time", "read_output_file",
        "summarize_output_file"]
    assert "Модельное время: 1" in text


def test_format_model_place_and_check(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "layout_place", "расставлено")
    _patch(monkeypatch, calls, "check_model_layout", "проверено")
    _patch(monkeypatch, calls, "audit_routing", "аудит")

    text = workflows.format_model(mode="place", check=True)

    assert [c[0] for c in calls] == [
        "fit_port_blocks", "layout_place", "check_model_layout",
        "audit_routing"]
    assert "расставлено" in text


def test_format_model_rejects_hires_with_zoom():
    with pytest.raises(ToolError):
        workflows.format_model(hires=True, zoom=1.0)


def _doctor_environment(monkeypatch, tmp_path):
    """Окружение doctor без COM: строки com, каталогов и проекта заданы."""
    monkeypatch.setattr(workflows.session, "ensure_client",
                        lambda: _OwnedClientStub(pid=1))
    monkeypatch.setattr(workflows.sandbox, "safe_output_root",
                        lambda: str(tmp_path))
    monkeypatch.setattr(workflows.skills, "skills_root",
                        lambda: str(tmp_path))
    monkeypatch.setattr(workflows.session, "current_project", lambda: object())
    monkeypatch.setattr(workflows.session, "current_pack", lambda: None)
    monkeypatch.setattr(workflows.session, "current_client", lambda: None)
    monkeypatch.setattr(workflows.session, "opened_from", lambda: None)


def test_doctor_reports_ok(monkeypatch, tmp_path):
    _doctor_environment(monkeypatch, tmp_path)

    text = workflows.doctor(connect=True)

    assert "[OK] com" in text
    assert "[OK] output_dir" in text
    assert "[WARN] pack" in text


def test_doctor_warns_about_parallel_mmain(monkeypatch, tmp_path):
    """Doctor видит второй mmain.exe: ownership своей сессии его не исключает."""
    _doctor_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(workflows.sys, "platform", "win32")
    monkeypatch.setattr(workflows.session, "current_client",
                        lambda: SimpleNamespace(session_pid=100))
    monkeypatch.setattr(workflows, "get_mmain_pids", lambda: {100, 200})

    text = workflows.doctor()

    assert "[WARN] mmain" in text
    assert "200" in text, "чужой PID обязан быть назван"
    assert "close_project" in text, "нужен исполнимый рецепт перечитывания"
    assert "не сохраняйте" in text


def test_doctor_reports_single_mmain(monkeypatch, tmp_path):
    """Один свой процесс: не предупреждение."""
    _doctor_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(workflows.sys, "platform", "win32")
    monkeypatch.setattr(workflows.session, "current_client",
                        lambda: SimpleNamespace(session_pid=100))
    monkeypatch.setattr(workflows, "get_mmain_pids", lambda: {100})

    text = workflows.doctor()

    assert "[OK] mmain" in text
    assert "других процессов" in text


def test_doctor_warns_when_mmain_scan_empty(monkeypatch, tmp_path):
    """Пустой снимок не выдаётся за «других процессов нет»."""
    _doctor_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(workflows.sys, "platform", "win32")
    monkeypatch.setattr(workflows.session, "current_client",
                        lambda: SimpleNamespace(session_pid=100))
    monkeypatch.setattr(workflows, "get_mmain_pids", lambda: set())

    text = workflows.doctor()

    assert "[WARN] mmain" in text
    assert "не прочитан" in text


def test_doctor_warns_when_mmain_scan_fails(monkeypatch, tmp_path):
    """Сбой сканера не выдаётся за отсутствие других экземпляров."""
    _doctor_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(workflows.sys, "platform", "win32")
    monkeypatch.setattr(workflows.session, "current_client",
                        lambda: SimpleNamespace(session_pid=100))

    def fail():
        raise OSError("scanner failed")

    monkeypatch.setattr(workflows, "get_mmain_pids", fail)

    text = workflows.doctor()

    assert "[WARN] mmain" in text
    assert "не прочитан" in text


def test_doctor_warns_when_project_file_changed(monkeypatch, tmp_path):
    """Расхождение отпечатка файла названо до начала работы с моделью."""
    _doctor_environment(monkeypatch, tmp_path)
    source = tmp_path / "m.prt"
    source.write_text("v1", encoding="utf-8")
    monkeypatch.setattr(workflows.session, "opened_from",
                        lambda: str(source))
    monkeypatch.setattr(workflows.session, "file_changed_on_disk",
                        lambda: True)

    text = workflows.doctor()

    assert "[WARN] project_file" in text
    assert "изменён на диске" in text
    assert "reload_project" in text


def test_doctor_reports_unchanged_project_file(monkeypatch, tmp_path):
    """Совпавший отпечаток даёт OK, а не предупреждение."""
    _doctor_environment(monkeypatch, tmp_path)
    source = tmp_path / "m.prt"
    source.write_text("v1", encoding="utf-8")
    monkeypatch.setattr(workflows.session, "opened_from",
                        lambda: str(source))
    monkeypatch.setattr(workflows.session, "file_changed_on_disk",
                        lambda: False)

    text = workflows.doctor()

    assert "[OK] project_file" in text
    assert "не менялся" in text


def test_doctor_warns_when_project_file_stamp_unknown(monkeypatch, tmp_path):
    """Отпечаток не снят: актуальность не выдаётся за проверенную."""
    _doctor_environment(monkeypatch, tmp_path)
    source = tmp_path / "m.prt"
    source.write_text("v1", encoding="utf-8")
    monkeypatch.setattr(workflows.session, "opened_from",
                        lambda: str(source))
    monkeypatch.setattr(workflows.session, "file_changed_on_disk",
                        lambda: None)

    text = workflows.doctor()

    assert "[WARN] project_file" in text
    assert "не снят" in text


def test_build_model_explains_probe_not_running(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text",
           "Вердикт: скрипт отработал, но модель не считает")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    text = workflows.build_model(
        spec=ModelSpec(blocks=[BlockSpec(name="k_0", type="Константа")]),
        layout=False,
    )

    assert "simulate" in text
    assert "пробному контуру" in text


def test_format_model_explains_probe_not_running(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "layout_place", "нормализовано")
    _patch(monkeypatch, calls, "check_model_layout",
           "Контур: скрипт отработал, но модель не считает")
    _patch(monkeypatch, calls, "audit_routing", "аудит")

    text = workflows.format_model(mode="normalize", check=True)

    assert "simulate" in text
    assert "пробному контуру" in text


def test_build_model_refuses_unsaved_current_project(monkeypatch):
    monkeypatch.setattr(workflows.session, "current_project", lambda: object())
    monkeypatch.setattr(workflows.session, "unsaved_changes", lambda: True)

    with pytest.raises(ToolError, match="несохранённые"):
        workflows.build_model(
            spec=ModelSpec(blocks=[BlockSpec(name="k", type="Константа")]),
            new_project=True,
        )


def test_build_model_default_extends_current_project(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k [Константа] (id=1)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    monkeypatch.setattr(workflows.session, "current_project", lambda: object())
    monkeypatch.setattr(workflows.session, "unsaved_changes", lambda: False)

    text = workflows.build_model(
        spec=ModelSpec(blocks=[BlockSpec(name="k", type="Константа")]),
        layout=False,
    )

    assert "используется текущий проект" in text
    assert not [call for call in calls if call[0] == "create_project"]


def test_format_model_sizes_fits_and_normalizes(monkeypatch):
    """mode=sizes: подгонка и NormalizeWire без перемещения блоков."""
    calls = []
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "layout_place", "нормализовано")

    text = workflows.format_model(mode="sizes")

    assert calls[0][0] == "fit_port_blocks"
    assert calls[1][0] == "layout_place"
    assert calls[1][2].get("normalize_only") is True
    assert "подогнано" in text and "нормализовано" in text


def test_format_model_normalize_does_not_fit(monkeypatch):
    """mode=normalize: чистая нормализация, подгонки нет."""
    calls = []
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "layout_place", "нормализовано")

    workflows.format_model(mode="normalize")

    assert [c[0] for c in calls] == ["layout_place"]
    assert calls[0][2].get("normalize_only") is True


def test_format_model_place_warns_on_fit_failure(monkeypatch):
    """Сбой подгонки не отменяет раскладку и виден предупреждением."""
    calls = []
    _patch(monkeypatch, calls, "layout_place", "расставлено")

    def fail(*args, **kwargs):
        raise ToolError("контур не отработал")

    monkeypatch.setattr(workflows, "fit_port_blocks", fail)

    text = workflows.format_model(mode="place")

    assert "WARNING: подгонка размеров не выполнена" in text
    assert "расставлено" in text


def test_build_model_fit_failure_is_warning(monkeypatch):
    """Сбой подгонки при сборке не отменяет connect и раскладку."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k_0 [Константа] (id=1)\n  kx_0 [Усилитель] (id=2)")
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "layout_place", "расставлено")

    def fail(*args, **kwargs):
        raise ToolError("контур не отработал")

    monkeypatch.setattr(workflows, "fit_port_blocks", fail)
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    text = workflows.build_model(
        spec=ModelSpec(
            blocks=[BlockSpec(name="k_0", type="Константа"),
                    BlockSpec(name="kx_0", type="Усилитель")],
            wires=[WireSpec(src="k_0:out:0", dst="kx_0:in:0")],
        ),
        layout=True,
    )

    assert "WARNING: подгонка размеров не выполнена" in text
    names = [c[0] for c in calls]
    assert "connect" in names and "layout_place" in names


def test_build_model_fit_sizes_false_skips_fit(monkeypatch):
    """fit_sizes=False: подгонка не вызывается (явный обход)."""
    calls = []
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  k [Константа] (id=1)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    monkeypatch.setattr(workflows.session, "current_project", lambda: object())

    workflows.build_model(
        spec=ModelSpec(blocks=[BlockSpec(name="k", type="Константа")]),
        layout=False, fit_sizes=False,
    )

    assert not [call for call in calls if call[0] == "fit_port_blocks"]


def test_simulate_reports_absolute_timing(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "run",
           "расчёт завершён\n"
           'timing: {"t_start":1,"t_end":2,"elapsed_ms":1}')
    _patch(monkeypatch, calls, "get_time", 1.0)

    text = workflows.simulate(to_time=1.0)
    data = timing(text)

    assert text.count("timing: ") == 1
    assert data["t_start"] > 1_000_000_000_000
    assert data["elapsed_ms"] >= 0


def test_simulate_error_has_one_timing(monkeypatch):
    def fail(*args, **kwargs):
        raise ToolError("расчёт не дошёл")

    monkeypatch.setattr(workflows, "run", fail)
    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(to_time=1.0)

    message = str(excinfo.value)
    assert message.count("timing: ") == 1
    assert timing(message)["elapsed_ms"] >= 0


def _diag_session(monkeypatch, tmp_path):
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(
        session, "current_client",
        lambda: SimpleNamespace(session_pid=4242))


def test_simulate_reads_step_diagnostics(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fake_run(*args, **kwargs):
        write_diagnostics(tmp_path / "diag.json", status="rejected",
                          reason="ner>0", Nbad=4)
        return "расчёт завершён"

    monkeypatch.setattr(workflows, "run", fake_run)
    calls = []
    _patch(monkeypatch, calls, "get_time", 1.0)

    text = workflows.simulate(to_time=1.0, diagnostics_path="diag.json")

    assert '"status":"rejected"' in text
    assert '"reason":"ner>0"' in text
    assert '"Nbad":4' in text
    assert text.count("timing: ") == 1
    assert timing(text)


def test_simulate_reads_diagnostics_after_steps(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fake_step(count, diagnostics_path=""):
        assert diagnostics_path == "diag.json"
        return (f"шаги: {count}\n\n"
                'solver: {"schema":"solver-step-diagnostics/1","pid":4242,'
                '"t":1.0,"h":0.001,"status":"rejected","reason":"ner>0",'
                '"Nbad":1,"Ngood":0}')

    monkeypatch.setattr(workflows, "step", fake_step)
    calls = []
    _patch(monkeypatch, calls, "get_time", 1.0)

    text = workflows.simulate(step_count=2, diagnostics_path="diag.json")

    assert "шаги: 2" in text
    assert '"status":"rejected"' in text
    assert text.count("solver: ") == 1
    assert timing(text)


def test_simulate_step_failure_does_not_duplicate_log(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fail_step(count, diagnostics_path=""):
        assert diagnostics_path == "diag.json"
        raise ToolError(
            "Время не сдвинулось после 1 шагов (осталось 0.000 с).\n\n"
            'solver: {"schema":"solver-step-diagnostics/1","pid":4242,'
            '"t":0.0,"h":0.001,"status":"rejected","reason":"ner>0",'
            '"Nbad":1,"Ngood":0}')

    monkeypatch.setattr(workflows, "step", fail_step)

    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(step_count=1, diagnostics_path="diag.json")

    message = str(excinfo.value)
    assert message.count("solver: ") == 1
    assert "журнал решателя не запрошен" not in message
    assert timing(message)


def test_simulate_keeps_diagnostics_on_failed_run(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fail(*args, **kwargs):
        write_diagnostics(tmp_path / "diag.json", status="rejected",
                          reason="err>1")
        raise ToolError(
            "расчёт не дошёл\n"
            'timing: {"t_start":1,"t_end":2,"elapsed_ms":1}')

    monkeypatch.setattr(workflows, "run", fail)

    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(to_time=1.0, diagnostics_path="diag.json")

    message = str(excinfo.value)
    assert "не дошёл" in message
    assert '"status":"rejected"' in message
    assert '"reason":"err>1"' in message
    assert message.count("timing: ") == 1


def test_simulate_keeps_diagnostics_when_output_read_fails(
        monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fake_run(*args, **kwargs):
        write_diagnostics(tmp_path / "diag.jsonl", status="rejected",
                          reason="ner>0")
        return "расчёт завершён"

    monkeypatch.setattr(workflows, "run", fake_run)
    calls = []
    _patch(monkeypatch, calls, "get_time", 1.0)

    def fail_output(path):
        raise ToolError("нет out.txt")

    monkeypatch.setattr(workflows, "read_output_file", fail_output)

    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(to_time=1.0, diagnostics_path="diag.jsonl",
                           output_path="out.txt")

    message = str(excinfo.value)
    assert "нет out.txt" in message
    assert '"status":"rejected"' in message
    assert message.count("timing: ") == 1


def test_simulate_explains_accepted_log_on_failed_run(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fail(*args, **kwargs):
        write_diagnostics(tmp_path / "diag.jsonl", status="accepted",
                          reason="accepted")
        raise ToolError(
            "Расчёт не дошёл до 1 с: модельное время 0.000. Частые причины.")

    monkeypatch.setattr(workflows, "run", fail)

    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(to_time=1.0, diagnostics_path="diag.jsonl")

    message = str(excinfo.value)
    assert "принятым шагом" in message
    assert "h<4*hmin" in message
    assert "Точная причина не установлена" in message
    assert '"status":"accepted"' in message
    assert message.count("timing: ") == 1


def test_simulate_accepted_log_without_stall_has_no_stall_note(
        monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fail(*args, **kwargs):
        write_diagnostics(tmp_path / "diag.jsonl", status="accepted",
                          reason="accepted")
        raise ToolError(
            "Расчёт не дошёл до 100 с: модельное время 10.000. "
            "Частые причины: `to_time` больше `endtime`.")

    monkeypatch.setattr(workflows, "run", fail)

    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(to_time=100.0, diagnostics_path="diag.jsonl")

    message = str(excinfo.value)
    assert '"status":"accepted"' in message
    assert "модельное время 10.000" in message
    assert "h<4*hmin" not in message
    assert "Журнал решателя заканчивается" not in message
    assert message.count("timing: ") == 1


def test_simulate_keeps_diagnostics_on_raw_error(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)

    def fail(*args, **kwargs):
        write_diagnostics(tmp_path / "diag.json", status="rejected",
                          reason="ner>0")
        raise RuntimeError("сбой решателя")

    monkeypatch.setattr(workflows, "run", fail)

    with pytest.raises(ToolError) as excinfo:
        workflows.simulate(to_time=1.0, diagnostics_path="diag.json")

    message = str(excinfo.value)
    assert "сбой решателя" in message
    assert '"status":"rejected"' in message
    assert message.count("timing: ") == 1


def test_simulate_reports_missing_diagnostics(monkeypatch, tmp_path):
    _diag_session(monkeypatch, tmp_path)
    calls = []
    _patch(monkeypatch, calls, "run", "расчёт завершён")
    _patch(monkeypatch, calls, "get_time", 1.0)

    text = workflows.simulate(to_time=1.0, diagnostics_path="absent.json")

    assert "WARNING: диагностика шага" in text
    assert "файла нет" in text
    assert "solver: " not in text


def _terminal_listing():
    return ("Блоки:\n"
            "  main [Субмодель] (id=1)\n"
            "  t [Порт входа] (id=2)")


def test_build_model_auto_terminal_with_explicit_main(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks", _terminal_listing())
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals",
           "Терминальные блоки: размещено 1.")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    text = workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="main", type="Субмодель",
                          points=[(0.0, 0.0)]),
                BlockSpec(name="t", type="Порт входа"),
            ],
            wires=[WireSpec(src="t:out:0", dst="main:in:0")],
        ),
        layout=True,
    )

    names = [c[0] for c in calls]
    assert names.index("place_spec_terminals") < names.index("connect")
    layout = [c for c in calls if c[0] == "layout_place"]
    assert layout and layout[0][2].get("normalize_only") is True
    placed = [c for c in calls if c[0] == "place_spec_terminals"]
    assert placed and placed[0][2].get("include_top") is True
    assert "Терминальные блоки" in text


def test_build_model_auto_terminal_without_wire_refuses_before_import(
        monkeypatch):
    called = []
    monkeypatch.setattr(
        workflows, "create_project",
        lambda *args, **kwargs: called.append("create") or "проект создан")

    with pytest.raises(ToolError, match="t"):
        workflows.build_model(
            spec=ModelSpec(
                blocks=[
                    BlockSpec(name="main", type="Субмодель",
                              points=[(0.0, 0.0)]),
                    BlockSpec(name="t", type="Порт входа"),
                ],
                wires=[],
            ),
            layout=True,
        )
    assert called == [], "ошибка терминала должна отказывать до импорта"


def test_build_model_layout_false_places_terminals(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks", _terminal_listing())
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "place_spec_terminals",
           "Терминальные блоки: размещено 1.")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="main", type="Субмодель"),
                BlockSpec(name="t", type="Порт входа"),
            ],
            wires=[WireSpec(src="t:out:0", dst="main:in:0")],
        ),
        layout=False,
    )

    names = [c[0] for c in calls]
    assert "place_spec_terminals" in names
    assert "layout_place" not in names


def test_build_model_full_layout_skips_static_top_terminals(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks", _terminal_listing())
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals", "терминалы")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="main", type="Субмодель"),
                BlockSpec(name="t", type="Порт входа"),
            ],
            wires=[WireSpec(src="t:out:0", dst="main:in:0")],
        ),
        layout=True,
    )

    names = [c[0] for c in calls]
    assert "place_spec_terminals" not in names
    layout = [c for c in calls if c[0] == "layout_place"]
    assert layout and not layout[0][2].get("normalize_only")


def test_build_model_terminal_plan_failure_stops_before_connect(monkeypatch):
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks", _terminal_listing())
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "connect", "соединено")

    def fail_place(*args, **kwargs):
        calls.append(("place_spec_terminals", args, kwargs))
        raise ToolError("терминал t: конфликт")

    monkeypatch.setattr(workflows, "place_spec_terminals", fail_place)
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    with pytest.raises(ToolError, match="конфликт"):
        workflows.build_model(
            spec=ModelSpec(
                blocks=[
                    BlockSpec(name="main", type="Субмодель",
                              points=[(0.0, 0.0)]),
                    BlockSpec(name="t", type="Порт входа"),
                ],
                wires=[WireSpec(src="t:out:0", dst="main:in:0")],
            ),
            layout=True,
        )
    assert not [c for c in calls if c[0] == "connect"]


def test_build_model_nested_auto_called_with_explicit_nested_points(
        monkeypatch):
    nested = ModelSpec(
        blocks=[
            BlockSpec(name="g", type="Усилитель",
                      points=[(100.0, 50.0)]),
            BlockSpec(name="out_0", type="Порт выхода"),
        ],
        wires=[WireSpec(src="g:out:0", dst="out_0:in:0")],
    )
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  sub [Субмодель] (id=1)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals",
           "Терминальные блоки: размещено 1.")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    spec = ModelSpec(blocks=[
        BlockSpec(name="sub", type="Субмодель", subsystem=nested),
    ])
    workflows.build_model(spec=spec, layout=True)

    placed = [c for c in calls if c[0] == "place_spec_terminals"]
    assert placed, "вложенный терминал с явными points уровня обрабатывается"
    assert placed[0][2].get("include_top") is False
    assert placed[0][2].get("active_paths") == {("sub",)}


def test_build_model_nested_without_points_not_auto_aligned(monkeypatch):
    nested = ModelSpec(
        blocks=[
            BlockSpec(name="g", type="Усилитель"),
            BlockSpec(name="out_0", type="Порт выхода"),
        ],
        wires=[WireSpec(src="g:out:0", dst="out_0:in:0")],
    )
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  sub [Субмодель] (id=1)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals", "терминалы")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    spec = ModelSpec(blocks=[
        BlockSpec(name="sub", type="Субмодель", subsystem=nested),
    ])
    workflows.build_model(spec=spec, layout=True)

    assert "place_spec_terminals" not in [c[0] for c in calls]


def test_build_model_full_layout_nested_unconnected_terminal_allowed(
        monkeypatch):
    nested = ModelSpec(blocks=[
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[])
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks",
           "Блоки:\n  sub [Субмодель] (id=1)")
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals", "терминалы")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    spec = ModelSpec(blocks=[
        BlockSpec(name="sub", type="Субмодель", subsystem=nested),
    ])
    workflows.build_model(spec=spec, layout=True)

    assert "place_spec_terminals" not in [c[0] for c in calls]


def test_build_model_full_layout_keeps_unconnected_terminal(monkeypatch):
    """Без явных points (в т.ч. SystemSpec) висячий терминал не отвергается."""
    calls = []
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks", _terminal_listing())
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals", "терминалы")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    workflows.build_model(
        spec=ModelSpec(blocks=[
            BlockSpec(name="main", type="Субмодель"),
            BlockSpec(name="t", type="Порт входа"),
        ], wires=[]),
        layout=True,
    )

    names = [c[0] for c in calls]
    assert "place_spec_terminals" not in names
    layout = [c for c in calls if c[0] == "layout_place"]
    assert layout and not layout[0][2].get("normalize_only")


def test_build_model_explicit_terminal_kept_with_auto_terminal(monkeypatch):
    calls = []
    listing = ("Блоки:\n"
               "  main [Субмодель] (id=1)\n"
               "  t0 [Порт входа] (id=2)\n"
               "  t1 [Порт входа] (id=3)")
    _patch(monkeypatch, calls, "create_project", "проект создан")
    _patch(monkeypatch, calls, "import_model_text", "блоки импортированы")
    _patch(monkeypatch, calls, "list_blocks", listing)
    _patch(monkeypatch, calls, "fit_port_blocks", "подогнано")
    _patch(monkeypatch, calls, "check_wire_endpoints", [])
    _patch(monkeypatch, calls, "connect", "соединено")
    _patch(monkeypatch, calls, "layout_place", "разложено")
    _patch(monkeypatch, calls, "place_spec_terminals",
           "Терминальные блоки: размещено 1.")
    monkeypatch.setattr(workflows.session, "current_project", lambda: None)

    workflows.build_model(
        spec=ModelSpec(
            blocks=[
                BlockSpec(name="main", type="Субмодель",
                          points=[(0.0, 0.0)]),
                BlockSpec(name="t0", type="Порт входа",
                          points=[(50.0, 50.0)]),
                BlockSpec(name="t1", type="Порт входа"),
            ],
            wires=[
                WireSpec(src="t0:out:0", dst="main:in:1"),
                WireSpec(src="t1:out:0", dst="main:in:0"),
            ],
        ),
        layout=True,
    )

    placed = [c for c in calls if c[0] == "place_spec_terminals"]
    assert placed and placed[0][2].get("include_top") is True
    layout = [c for c in calls if c[0] == "layout_place"]
    assert layout and layout[0][2].get("normalize_only") is True
