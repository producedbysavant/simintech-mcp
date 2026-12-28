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

from .. import route_manifest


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
    #: Идентификатор, статус и среда варианта из route_manifest.
    route_id: str = ""
    status: str = ""
    backend: str = ""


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
    "c_block_build",
    "c_block_generate",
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
    "add_block_property",
    "apply_edits",
    "audit_routing",
    "build_and_verify",
    "build_model",
    "c_block_embed",
    "c_block_ports",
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
VARIANT_TOOLS: FrozenSet[str] = frozenset({"load_model", "inspect_submodel"})


def all_tool_names() -> FrozenSet[str]:
    """Перечень всех маршрутируемых инструментов (86 имён)."""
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


_BACKEND_KINDS = {
    route_manifest.BACKEND_FILE: RouteKind.FILE,
    route_manifest.BACKEND_PASSIVE: RouteKind.PASSIVE,
    route_manifest.BACKEND_CLI: RouteKind.CLI,
    route_manifest.BACKEND_COM: RouteKind.COM,
}


def _with_manifest(plan: RoutePlan, tool: str, args: Sequence[Any],
                   kwargs: Mapping[str, Any]) -> RoutePlan:
    """Дополнить план идентификатором, статусом и средой из реестра."""
    variant = route_manifest.resolve_variant(tool, args, kwargs)
    if variant is None:
        return plan
    return RoutePlan(
        tool=plan.tool,
        kind=plan.kind,
        variant=plan.variant,
        reason=plan.reason,
        route_id=variant.id,
        status=variant.status,
        backend=variant.backend,
    )


def plan_tool(tool: str, args: Sequence[Any] = (),
              kwargs: Optional[Mapping[str, Any]] = None
              ) -> Optional[RoutePlan]:
    """Вернуть маршрут инструмента или ``None`` для неизвестного имени."""
    options: Mapping[str, Any] = kwargs or {}
    if tool in FILE_LOCAL_TOOLS:
        return _with_manifest(
            RoutePlan(tool=tool, kind=RouteKind.FILE, variant="local"),
            tool, args, options)
    if tool in CLI_PROCESS_TOOLS:
        return _with_manifest(
            RoutePlan(tool=tool, kind=RouteKind.CLI, variant="cli_process"),
            tool, args, options)
    if tool == "status":
        return _with_manifest(
            RoutePlan(tool=tool, kind=RouteKind.PASSIVE,
                      variant="passive_status"),
            tool, args, options)
    if tool == "doctor":
        # Оба варианта doctor проходят как пассивный вход: активная проба
        # сама проверяет политику и в строгом cli/file даёт [BLOCKED] com
        # без подключения; в auto unverified статус отказывает до тела.
        variant = route_manifest.resolve_variant(tool, args, options)
        suffix = (variant.id.split(":", 1)[-1]
                  if variant is not None else "passive")
        return _with_manifest(
            RoutePlan(tool=tool, kind=RouteKind.PASSIVE,
                      variant=suffix),
            tool, args, options)
    if tool == "load_model":
        path = _path_argument(args, options)
        if path and path.strip():
            return _with_manifest(
                RoutePlan(tool=tool, kind=RouteKind.FILE,
                          variant="file_snapshot"),
                tool, args, options)
        return _with_manifest(
            RoutePlan(
                tool=tool,
                kind=RouteKind.COM,
                variant="live_project",
                reason="пустой path требует текущий проект через COM",
            ),
            tool, args, options)
    if tool == "inspect_submodel":
        variant = route_manifest.resolve_variant(tool, args, options)
        if variant is None:
            return None
        kind = _BACKEND_KINDS.get(variant.backend, RouteKind.COM)
        reason = ""
        if variant.backend == route_manifest.BACKEND_FILE:
            reason = "встроенная субмодель снимка или файл .xprt/.xml без COM"
        elif variant.status == route_manifest.STATUS_UNVERIFIED:
            reason = f"вариант {variant.id} не подтверждён (unverified)"
        return RoutePlan(
            tool=tool,
            kind=kind,
            variant=variant.id.split(":", 1)[-1],
            reason=reason,
            route_id=variant.id,
            status=variant.status,
            backend=variant.backend,
        )
    if tool in COM_ONLY_TOOLS:
        return _with_manifest(
            RoutePlan(tool=tool, kind=RouteKind.COM, variant="com_live"),
            tool, args, options)
    return None


def tool_inventory() -> Tuple[str, ...]:
    """Отсортированный перечень известных маршрутов для проверки полноты."""
    return tuple(sorted(all_tool_names()))
