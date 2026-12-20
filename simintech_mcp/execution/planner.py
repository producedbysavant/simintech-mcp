"""Маршруты инструментов до диспетчеризации.

Здесь одним местом перечислены все зарегистрированные инструменты и их
маршруты: файловый, пассивный, CLI-процесс или живой COM. Проверка режима
идёт до ``_stuck_gate``, preflight, ``_COM_EXECUTOR.submit`` и тела
инструмента, поэтому строгий режим отказывает до побочных эффектов.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, FrozenSet, Mapping, Optional, Sequence, Tuple


class RouteKind(str, Enum):
    """Маршрут инструмента."""

    FILE = "file"
    PASSIVE = "passive"
    CLI = "cli"
    COM = "com"


@dataclass(frozen=True)
class RoutePlan:
    """Проверенный план для одного вызова инструмента."""

    tool: str
    kind: RouteKind
    variant: str = ""
    reason: str = ""


#: Локальные файловые операции и чистые вычисления (plain_tool).
FILE_LOCAL_TOOLS: FrozenSet[str] = frozenset({
    "create_pack",
    "forget_experiment",
    "get_language_function",
    "get_model_manifest",
    "help_text",
    "inspect_project_file",
    "project_network_role",
    "query_model",
    "read_output_file",
    "record_experiment",
    "search_language_functions",
    "summarize_output_file",
})

#: Инструменты, запускающие mmain.exe в headless-режиме (plain_tool).
CLI_PROCESS_TOOLS: FrozenSet[str] = frozenset({
    "convert_project",
    "run_macro_file",
    "run_project_file",
})

#: Пассивные инструменты: не создают клиента и не поднимают интерфейс.
PASSIVE_TOOLS: FrozenSet[str] = frozenset({
    "doctor",
    "status",
})

#: Инструменты с COM-маршрутом при любых аргументах.
COM_ONLY_TOOLS: FrozenSet[str] = frozenset({
    "add_block",
    "apply_edits",
    "audit_routing",
    "build_and_verify",
    "build_model",
    "check_model_layout",
    "close_pack",
    "close_project",
    "connect",
    "connect_branch",
    "connect_ports",
    "create_project",
    "disconnect",
    "disconnect_wire",
    "export_model_text",
    "export_signal_db",
    "fit_port_blocks",
    "fit_value_labels",
    "fit_view",
    "format_model",
    "get_block_params",
    "get_block_script",
    "get_page_script",
    "get_project_config",
    "get_signal",
    "get_time",
    "import_model_text",
    "inject_submodel_script",
    "insert_signals",
    "inspect_model",
    "inspect_submodel",
    "layout_place",
    "list_annotations",
    "list_blocks",
    "list_pack_projects",
    "list_signals",
    "list_wires",
    "open_pack",
    "open_project",
    "pack_run",
    "pack_step",
    "pack_stop",
    "reload_project",
    "remove_block",
    "remove_signals",
    "rename_block",
    "rename_blocks",
    "run",
    "run_page_script",
    "save_project",
    "save_screenshot",
    "select_pack_project",
    "set_block_center",
    "set_block_param",
    "set_block_script",
    "set_block_size",
    "set_calc_time",
    "set_page_script",
    "set_project_config",
    "set_signal",
    "simulate",
    "step",
    "stop",
})

#: Инструменты с файловым и COM-вариантом: безопасный вариант зависит от args.
VARIANT_TOOLS: FrozenSet[str] = frozenset({"load_model"})


def all_tool_names() -> FrozenSet[str]:
    """Перечень всех маршрутизируемых инструментов (81 имя)."""
    return (FILE_LOCAL_TOOLS | CLI_PROCESS_TOOLS | PASSIVE_TOOLS
            | COM_ONLY_TOOLS | VARIANT_TOOLS)


def _path_argument(args: Sequence[Any],
                   kwargs: Mapping[str, Any]) -> Optional[str]:
    if "path" in kwargs:
        value = kwargs.get("path")
    elif args:
        value = args[0]
    else:
        value = ""
    return value if isinstance(value, str) else None


def plan_tool(tool: str, args: Sequence[Any] = (),
              kwargs: Optional[Mapping[str, Any]] = None
              ) -> Optional[RoutePlan]:
    """Вернуть маршрут инструмента или ``None`` для неизвестного имени."""
    options: Mapping[str, Any] = kwargs or {}
    if tool in FILE_LOCAL_TOOLS:
        return RoutePlan(tool=tool, kind=RouteKind.FILE, variant="local")
    if tool in CLI_PROCESS_TOOLS:
        return RoutePlan(tool=tool, kind=RouteKind.CLI, variant="cli_process")
    if tool == "status":
        return RoutePlan(tool=tool, kind=RouteKind.PASSIVE,
                         variant="passive_status")
    if tool == "doctor":
        return RoutePlan(tool=tool, kind=RouteKind.PASSIVE,
                         variant="passive_doctor")
    if tool == "load_model":
        path = _path_argument(args, options)
        if path and path.strip():
            return RoutePlan(tool=tool, kind=RouteKind.FILE,
                             variant="file_snapshot")
        return RoutePlan(
            tool=tool,
            kind=RouteKind.COM,
            variant="live_project",
            reason="пустой path требует текущий проект через COM",
        )
    if tool in COM_ONLY_TOOLS:
        return RoutePlan(tool=tool, kind=RouteKind.COM, variant="com_live")
    return None


def tool_inventory() -> Tuple[str, ...]:
    """Отсортированный перечень известных маршрутов для проверки полноты."""
    return tuple(sorted(all_tool_names()))
