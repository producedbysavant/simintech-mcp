"""Реестр маршрутов всех 86 инструментов MCP и честных статусов возможностей.

Модуль связывает зарегистрированный инструмент с реальным обработчиком,
канонической операцией, эффектом и вариантами аргументов, меняющими
маршрут. Статусы не завышаются: ``verified`` получают только файловые и
пассивные маршруты, подтверждённые unit-тестами; живые COM-маршруты и
CLI-запуск mmain.exe до стендовых Windows-проб P03-P05/P12 остаются
``unverified``. ``unsupported`` означает принципиально не заявленный или
будущий маршрут без обработчика.

Режим ``auto`` исполняет только ``verified`` маршруты file/CLI/passive и
никогда не подменяет ``unverified`` маршрут COM. Блокировка режимом
(``blocked_by_mode``) хранится отдельно от статуса ``unsupported``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

# ─── Статусы, среды и контексты ───────────────────────────────────

STATUS_VERIFIED = "verified"
STATUS_UNVERIFIED = "unverified"
STATUS_UNSUPPORTED = "unsupported"
STATUSES = (STATUS_VERIFIED, STATUS_UNVERIFIED, STATUS_UNSUPPORTED)

BACKEND_FILE = "file_only"
BACKEND_PASSIVE = "passive"
BACKEND_CLI = "cli_headless"
BACKEND_COM = "com_live"
BACKENDS = (BACKEND_FILE, BACKEND_PASSIVE, BACKEND_CLI, BACKEND_COM)
AUTO_VERIFIED_BACKENDS = frozenset({BACKEND_FILE, BACKEND_PASSIVE, BACKEND_CLI})

ROUTE_KINDS: Dict[str, str] = {
    BACKEND_FILE: "file",
    BACKEND_PASSIVE: "passive",
    BACKEND_CLI: "cli",
    BACKEND_COM: "com",
}
DECORATORS = ("com_threaded", "plain_tool", "workflow_tool")
EFFECTS = ("read", "mutate", "run", "manage", "diagnostic", "file", "cli")
REQUIRED_CONTEXTS = ("live", "dirty", "state", "license", "desktop", "profile_busy")


@dataclass(frozen=True)
class RouteVariant:
    """Один вариант вызова инструмента с собственным маршрутом и статусом."""

    id: str
    condition: str
    backend: str
    status: str
    evidence: str
    limitations: Tuple[str, ...] = ()
    required_contexts: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.backend not in BACKENDS:
            raise ValueError(f"{self.id}: неизвестный бэкенд {self.backend!r}")
        if self.status not in STATUSES:
            raise ValueError(f"{self.id}: неизвестный статус {self.status!r}")
        for item in self.required_contexts:
            if item not in REQUIRED_CONTEXTS:
                raise ValueError(f"{self.id}: неизвестный контекст {item!r}")
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "required_contexts", tuple(self.required_contexts))

    @property
    def route_kind(self) -> str:
        """Вид маршрута Task 1: file, passive, cli или com."""
        return ROUTE_KINDS[self.backend]

    @property
    def unsupported(self) -> bool:
        return self.status == STATUS_UNSUPPORTED


@dataclass(frozen=True)
class ToolRoute:
    """Явная запись инструмента: обработчик, эффект и варианты маршрута."""

    name: str
    decorator: str
    handler: str
    operation: str
    effect: str
    read_only: bool
    destructive: bool
    mutates_project: bool
    variants: Tuple[RouteVariant, ...]

    def __post_init__(self) -> None:
        if self.decorator not in DECORATORS:
            raise ValueError(f"{self.name}: неизвестный декоратор")
        if self.effect not in EFFECTS:
            raise ValueError(f"{self.name}: неизвестный эффект {self.effect!r}")
        object.__setattr__(self, "variants", tuple(self.variants))
        if not self.variants:
            raise ValueError(f"{self.name}: нет ни одного варианта маршрута")
        seen: set[str] = set()
        for variant in self.variants:
            if variant.id in seen:
                raise ValueError(f"{self.name}: повтор варианта {variant.id}")
            seen.add(variant.id)

    def variant(self, variant_id: str) -> Optional[RouteVariant]:
        for item in self.variants:
            if item.id == variant_id:
                return item
        return None

    def variant_by_suffix(self, suffix: str) -> Optional[RouteVariant]:
        for item in self.variants:
            if item.id.endswith(":" + suffix):
                return item
        return None

    @property
    def status(self) -> str:
        """Сводный статус без завышения: любая непроверенная ветка даёт unverified."""
        statuses = {item.status for item in self.variants}
        if statuses == {STATUS_VERIFIED}:
            return STATUS_VERIFIED
        if statuses == {STATUS_UNSUPPORTED}:
            return STATUS_UNSUPPORTED
        return STATUS_UNVERIFIED


#: Старые ключи OPERATIONS и инструменты, которые их фактически покрывают.
#: 22 точных совпадения, screenshot -> save_screenshot, signal_table ->
#: insert_signals и remove_signals; run_pack_file и generate_code пока без
#: MCP-обработчика (будущие операции, не вызываемые инструменты).
LEGACY_OPERATION_TOOLS: Dict[str, Tuple[str, ...]] = {
    "get_block_params": ("get_block_params",),
    "inspect_model": ("inspect_model",),
    "list_blocks": ("list_blocks",),
    "list_wires": ("list_wires",),
    "check_model_layout": ("check_model_layout",),
    "audit_routing": ("audit_routing",),
    "export_model_text": ("export_model_text",),
    "layout_place": ("layout_place",),
    "rename_blocks": ("rename_blocks",),
    "signal_table": ("insert_signals", "remove_signals"),
    "apply_edits": ("apply_edits",),
    "import_model_text": ("import_model_text",),
    "run": ("run",),
    "step": ("step",),
    "stop": ("stop",),
    "get_time": ("get_time",),
    "simulate": ("simulate",),
    "convert_project": ("convert_project",),
    "run_project_file": ("run_project_file",),
    "run_macro_file": ("run_macro_file",),
    "run_pack_file": (),
    "generate_code": (),
    "get_signal": ("get_signal",),
    "set_signal": ("set_signal",),
    "save_project": ("save_project",),
    "screenshot": ("save_screenshot",),
}


# ─── Явный реестр всех 86 инструментов ─────────────────────────────

TOOL_ROUTES: Dict[str, ToolRoute] = {
    "add_block": ToolRoute(
        name="add_block",
        decorator="com_threaded",
        handler="simintech_mcp.tools.blocks.add_block",
        operation="add_block",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="add_block:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_blocks_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "add_block_property": ToolRoute(
        name="add_block_property",
        decorator="com_threaded",
        handler="simintech_mcp.tools.c_blocks.add_block_property",
        operation="add_block_property",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="add_block_property:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_c_blocks_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "добавляет переменную языкового слоя, а не параметр блока",
                    "переменная не сохраняется после save/reopen",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "apply_edits": ToolRoute(
        name="apply_edits",
        decorator="com_threaded",
        handler="simintech_mcp.tools.apply_edits.apply_edits",
        operation="apply_edits",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="apply_edits:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_apply_edits.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "запрещена при идущем расчёте (state != 0)",
                    "создание и removeprimitiv в одном прогоне запрещены",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "audit_routing": ToolRoute(
        name="audit_routing",
        decorator="com_threaded",
        handler="simintech_mcp.tools.check_model.audit_routing",
        operation="audit_routing",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="audit_routing:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_check_model.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "контурный прогон сдвигает модельное время",
                    "бюджет скрипта страницы 5000 знаков",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "build_and_verify": ToolRoute(
        name="build_and_verify",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.system_spec.build_and_verify",
        operation="build_and_verify",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="build_and_verify:live_project",
                condition="живой проект: текущий или создаваемый через COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_build_and_verify.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "build_model": ToolRoute(
        name="build_model",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.workflows.build_model",
        operation="build_model",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="build_model:live_project",
                condition="живой проект: текущий или создаваемый через COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_workflows.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "c_block_build": ToolRoute(
        name="c_block_build",
        decorator="plain_tool",
        handler="simintech_mcp.tools.c_blocks.c_block_build",
        operation="c_block_build",
        effect="cli",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="c_block_build:cli",
                condition="всегда: сборка DLL разрешённым gcc без COM",
                backend="cli_headless",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_c_blocks_tools.py; живая "
                    "Windows-проба P03/P05 не выполнялась"
                ),
                limitations=(
                    "запускает компилятор gcc с allow_unsafe=True",
                    "живой Windows-протокол P03/P05 не выполнялся: unverified",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "c_block_embed": ToolRoute(
        name="c_block_embed",
        decorator="com_threaded",
        handler="simintech_mcp.tools.c_blocks.c_block_embed",
        operation="c_block_embed",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="c_block_embed:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_c_blocks_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "DLL исполняется в процессе mmain.exe",
                    "требует allow_unsafe=True",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "c_block_generate": ToolRoute(
        name="c_block_generate",
        decorator="plain_tool",
        handler="simintech_mcp.tools.c_blocks.c_block_generate",
        operation="c_block_generate",
        effect="cli",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="c_block_generate:cli",
                condition="всегда: mmain //cgloadconfig и /gencode на копии проекта",
                backend="cli_headless",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_c_blocks_tools.py; живая "
                    "Windows-проба P03/P05 не выполнялась"
                ),
                limitations=(
                    "запускает mmain.exe и скрипты проекта с allow_unsafe=True",
                    "живой Windows-протокол P03/P05 не выполнялся: unverified",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "c_block_ports": ToolRoute(
        name="c_block_ports",
        decorator="com_threaded",
        handler="simintech_mcp.tools.c_blocks.c_block_ports",
        operation="c_block_ports",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="c_block_ports:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_c_blocks_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "создаёт порты блока Внешняя DLL через SetPortCount",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "check_model_layout": ToolRoute(
        name="check_model_layout",
        decorator="com_threaded",
        handler="simintech_mcp.tools.check_model.check_model_layout",
        operation="check_model_layout",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="check_model_layout:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_check_model.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "контурный прогон сдвигает модельное время",
                    "бюджет скрипта страницы 5000 знаков",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "close_pack": ToolRoute(
        name="close_pack",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.close_pack",
        operation="close_pack",
        effect="manage",
        read_only=False,
        destructive=True,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="close_pack:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "close_project": ToolRoute(
        name="close_project",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.close_project",
        operation="close_project",
        effect="manage",
        read_only=False,
        destructive=True,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="close_project:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "connect": ToolRoute(
        name="connect",
        decorator="com_threaded",
        handler="simintech_mcp.tools.wires.connect",
        operation="connect",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="connect:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_wires_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "connect_branch": ToolRoute(
        name="connect_branch",
        decorator="com_threaded",
        handler="simintech_mcp.tools.wires.connect_branch",
        operation="connect_branch",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="connect_branch:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_wires_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "connect_ports": ToolRoute(
        name="connect_ports",
        decorator="com_threaded",
        handler="simintech_mcp.tools.wires.connect_ports",
        operation="connect_ports",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="connect_ports:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_wires_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    (
                        "электрические клеммы и произвольные порты по сквозному "
                        "индексу"
                    ),
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "convert_project": ToolRoute(
        name="convert_project",
        decorator="plain_tool",
        handler="simintech_mcp.tools.cli_ops.convert_project",
        operation="convert_project",
        effect="cli",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="convert_project:cli",
                condition=(
                    "всегда: mmain.exe /silentmode <файл> /saveas <выход> на " "копии"
                ),
                backend="cli_headless",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_cli_ops.py; "
                    "tests/unit/test_cli_engine.py; живая Windows-проба P03/P05 "
                    "не выполнялась"
                ),
                limitations=(
                    (
                        "CLI /saveas работает только с файлом и копией, не с живым "
                        "проектом"
                    ),
                    "кавычки и управляющие символы в пути запрещены",
                    "не запускается рядом с грязной живой COM-сессией",
                    "живой Windows-протокол не подтверждён: unverified",
                ),
                required_contexts=(
                    "live",
                    "dirty",
                    "desktop",
                    "profile_busy",
                ),
            ),
        ),
    ),
    "create_pack": ToolRoute(
        name="create_pack",
        decorator="plain_tool",
        handler="simintech_mcp.tools.pack.create_pack",
        operation="create_pack",
        effect="file",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="create_pack:file",
                condition="всегда: запись .pak по существующим файлам проектов без COM",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_pack_tools.py::test_create_pack_writes_and_re"
                    "reads; P01"
                ),
                limitations=(
                    (
                        "пишет файл .pak в разрешённый каталог; проекты проверяются "
                        "до записи"
                    ),
                ),
                required_contexts=(),
            ),
        ),
    ),
    "create_project": ToolRoute(
        name="create_project",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.create_project",
        operation="create_project",
        effect="manage",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="create_project:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "disconnect": ToolRoute(
        name="disconnect",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.disconnect",
        operation="disconnect",
        effect="manage",
        read_only=False,
        destructive=True,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="disconnect:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "profile_busy",
                ),
            ),
        ),
    ),
    "disconnect_wire": ToolRoute(
        name="disconnect_wire",
        decorator="com_threaded",
        handler="simintech_mcp.tools.wires.disconnect_wire",
        operation="disconnect_wire",
        effect="mutate",
        read_only=False,
        destructive=True,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="disconnect_wire:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_wires_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "doctor": ToolRoute(
        name="doctor",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.workflows.doctor",
        operation="doctor",
        effect="diagnostic",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="doctor:passive",
                condition="connect=False (по умолчанию): пассивная диагностика",
                backend="passive",
                status="verified",
                evidence=(
                    "tests/unit/test_execution_policy.py::test_doctor_variant_allo"
                    "wed_in_strict_without_com; "
                    "test_doctor_default_passive_even_in_com; P01"
                ),
                limitations=(
                    "не создаёт COMClient и не поднимает mmain.exe",
                    "лицензия и живая сборка не проверяются",
                ),
                required_contexts=(),
            ),
            RouteVariant(
                id="doctor:active",
                condition="connect=True: активная проверка COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: "
                    "tests/unit/test_execution_policy.py::test_doctor_active_com_p"
                    "robe_runs_on_com_thread; живая Windows-проба P01/P12 не "
                    "выполнялась"
                ),
                limitations=(
                    "в строгом режиме возвращает [BLOCKED] com без подключения",
                    (
                        "активная проба использует COM-поток; живая проба не "
                        "подтверждена"
                    ),
                ),
                required_contexts=(
                    "desktop",
                    "profile_busy",
                ),
            ),
        ),
    ),
    "export_model_text": ToolRoute(
        name="export_model_text",
        decorator="com_threaded",
        handler="simintech_mcp.tools.model_text.export_model_text",
        operation="export_model_text",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="export_model_text:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_model_text.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "контурный прогон сдвигает модельное время",
                    "бюджет скрипта страницы 5000 знаков",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "export_signal_db": ToolRoute(
        name="export_signal_db",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.export_signal_db",
        operation="export_signal_db",
        effect="file",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="export_signal_db:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "fit_port_blocks": ToolRoute(
        name="fit_port_blocks",
        decorator="com_threaded",
        handler="simintech_mcp.tools.fits.fit_port_blocks",
        operation="fit_port_blocks",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="fit_port_blocks:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_fits_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "fit_value_labels": ToolRoute(
        name="fit_value_labels",
        decorator="com_threaded",
        handler="simintech_mcp.tools.fits.fit_value_labels",
        operation="fit_value_labels",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="fit_value_labels:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_fits_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "fit_view": ToolRoute(
        name="fit_view",
        decorator="com_threaded",
        handler="simintech_mcp.tools.layout.fit_view",
        operation="fit_view",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="fit_view:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_layout_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "forget_experiment": ToolRoute(
        name="forget_experiment",
        decorator="plain_tool",
        handler="simintech_mcp.tools.experiments.forget_experiment",
        operation="forget_experiment",
        effect="manage",
        read_only=False,
        destructive=True,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="forget_experiment:file",
                condition="всегда: удаление записи локального журнала экспериментов",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_experiments_tools.py::test_forget_experiment;"
                    " P01"
                ),
                limitations=(
                    "ledger живёт в памяти сервера и очищается при перезапуске",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "format_model": ToolRoute(
        name="format_model",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.workflows.format_model",
        operation="format_model",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="format_model:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_workflows.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "get_block_params": ToolRoute(
        name="get_block_params",
        decorator="com_threaded",
        handler="simintech_mcp.tools.blocks.get_block_params",
        operation="get_block_params",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_block_params:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_blocks_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "get_block_script": ToolRoute(
        name="get_block_script",
        decorator="com_threaded",
        handler="simintech_mcp.tools.block_script.get_block_script",
        operation="get_block_script",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_block_script:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_block_script_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "get_language_function": ToolRoute(
        name="get_language_function",
        decorator="plain_tool",
        handler="simintech_mcp.tools.help.get_language_function",
        operation="get_language_function",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_language_function:file",
                condition="всегда: карточка функции из локального реестра языка",
                backend="file_only",
                status="verified",
                evidence="tests/unit/test_language_tools.py; P01",
                limitations=(
                    (
                        "отвечает по реестру поставки; доступность в контексте "
                        "макроса не измеряется"
                    ),
                ),
                required_contexts=(),
            ),
        ),
    ),
    "get_model_manifest": ToolRoute(
        name="get_model_manifest",
        decorator="plain_tool",
        handler="simintech_mcp.tools.model_ir.get_model_manifest",
        operation="get_model_manifest",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_model_manifest:file",
                condition="всегда: паспорт снимка Model IR из памяти",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_model_ir_tools.py::test_load_file_manifest_an"
                    "d_query; P01"
                ),
                limitations=(
                    "нужен model_ref из load_model; снимок живёт в памяти сервера",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "get_page_script": ToolRoute(
        name="get_page_script",
        decorator="com_threaded",
        handler="simintech_mcp.tools.page_script.get_page_script",
        operation="get_page_script",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_page_script:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_page_script.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "get_project_config": ToolRoute(
        name="get_project_config",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.get_project_config",
        operation="get_project_config",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_project_config:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "get_signal": ToolRoute(
        name="get_signal",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.get_signal",
        operation="get_signal",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_signal:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "TDataDescriptor и массивы доступны только через COM",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "get_time": ToolRoute(
        name="get_time",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.get_time",
        operation="get_time",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="get_time:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "опрос модельного времени живого проекта только через COM",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "help_text": ToolRoute(
        name="help_text",
        decorator="plain_tool",
        handler="simintech_mcp.tools.help.help_text",
        operation="help_text",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="help_text:file",
                condition="всегда: локальная справка без COM",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_surface.py::test_help_text_tool; "
                    "tests/unit/test_surface.py::test_help_text_does_not_use_com_t"
                    "hread; P01"
                ),
                limitations=(
                    "перечень инструментов живёт в tools/list, а не в справке",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "import_model_text": ToolRoute(
        name="import_model_text",
        decorator="com_threaded",
        handler="simintech_mcp.tools.model_text.import_model_text",
        operation="import_model_text",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="import_model_text:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_model_text.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "запрещена при идущем расчёте (state != 0)",
                    "пачки ограничены бюджетом скрипта страницы",
                    "инструмент исполняет декларативный текст модели клиента",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "inject_submodel_script": ToolRoute(
        name="inject_submodel_script",
        decorator="com_threaded",
        handler="simintech_mcp.tools.page_script.inject_submodel_script",
        operation="inject_submodel_script",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="inject_submodel_script:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_page_script.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "инструмент исполняет скрипт встроенного языка клиента",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "insert_signals": ToolRoute(
        name="insert_signals",
        decorator="com_threaded",
        handler="simintech_mcp.tools.signal_table.insert_signals",
        operation="insert_signals",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="insert_signals:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_signal_table.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "запрещена при идущем расчёте (state != 0)",
                    "запись идёт одним контуром по снимку",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "inspect_model": ToolRoute(
        name="inspect_model",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.workflows.inspect_model",
        operation="inspect_model",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="inspect_model:live_project",
                condition="живой проект: текущий или создаваемый через COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_workflows.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "inspect_project_file": ToolRoute(
        name="inspect_project_file",
        decorator="plain_tool",
        handler="simintech_mcp.tools.files.inspect_project_file",
        operation="inspect_project_file",
        effect="file",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="inspect_project_file:file",
                condition="всегда: разбор сохранённого .xprt без COM",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_files_tools.py::test_inspect_project_file_wit"
                    "hout_com; P01"
                ),
                limitations=("файл должен лежать в каталоге результатов",),
                required_contexts=(),
            ),
        ),
    ),
    "inspect_submodel": ToolRoute(
        name="inspect_submodel",
        decorator="com_threaded",
        handler="simintech_mcp.tools.submodel.inspect_submodel",
        operation="inspect_submodel",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="inspect_submodel:snapshot",
                condition="model_ref + address: встроенная субмодель снимка",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_submodel_tools.py::test_inspect_inner_submode"
                    "l_from_snapshot; P01"
                ),
                limitations=(
                    "снимок должен быть свежим",
                    "внешняя библиотечная субмодель выбирает вариант library",
                ),
                required_contexts=(),
            ),
            RouteVariant(
                id="inspect_submodel:library",
                condition=(
                    "model_ref + address: внешняя библиотечная субмодель с "
                    "filename (файл поставки, .prt через COM)"
                ),
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: "
                    "tests/unit/test_submodel_tools.py::test_inspect_external_subm"
                    "odel_without_file_refuses; живая Windows-проба P12 не "
                    "выполнялась"
                ),
                limitations=(
                    (
                        ".xprt разбирается напрямую; .prt открывается средой через "
                        "COM"
                    ),
                    "несохранённые правки и проект из шаблона отвергаются до COM",
                ),
                required_contexts=(
                    "live",
                    "dirty",
                    "desktop",
                    "state",
                ),
            ),
            RouteVariant(
                id="inspect_submodel:file_xprt",
                condition="path .xprt/.xml: чтение напрямую без COM",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_submodel_tools.py::test_inspect_xprt_file_rea"
                    "ds_without_com; P01"
                ),
                limitations=(
                    "путь должен быть абсолютным; файл читается напрямую без COM",
                ),
                required_contexts=(),
            ),
            RouteVariant(
                id="inspect_submodel:file_invalid",
                condition="path с другим расширением: отказ до чтения",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_submodel_tools.py::test_inspect_unknown_extens"
                    "ion_refused_before_read; P01"
                ),
                limitations=(
                    "ожидается .prt, .xprt или .xml; файл не открывается",
                ),
                required_contexts=(),
            ),
            RouteVariant(
                id="inspect_submodel:file_prt",
                condition="path .prt: бинарный проект открывается средой",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: "
                    "tests/unit/test_submodel_tools.py::test_read_prt_takes_snapsh"
                    "ot_and_cleans_up; живая Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "открывает .prt через COM и возвращает прежний проект",
                    (
                        "при несохранённых правках или проекте из шаблона отказ до "
                        "COM"
                    ),
                    "живой Windows-протокол не подтверждён: unverified",
                ),
                required_contexts=(
                    "live",
                    "dirty",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "layout_place": ToolRoute(
        name="layout_place",
        decorator="com_threaded",
        handler="simintech_mcp.tools.layout.layout_place",
        operation="layout_place",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="layout_place:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_layout_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "запрещена при идущем расчёте (state != 0)",
                    "контурный прогон сдвигает модельное время",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "list_annotations": ToolRoute(
        name="list_annotations",
        decorator="com_threaded",
        handler="simintech_mcp.tools.annotations.list_annotations",
        operation="list_annotations",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="list_annotations:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_annotations.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "list_blocks": ToolRoute(
        name="list_blocks",
        decorator="com_threaded",
        handler="simintech_mcp.tools.blocks.list_blocks",
        operation="list_blocks",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="list_blocks:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_blocks_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "list_pack_projects": ToolRoute(
        name="list_pack_projects",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.list_pack_projects",
        operation="list_pack_projects",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="list_pack_projects:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "list_signals": ToolRoute(
        name="list_signals",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.list_signals",
        operation="list_signals",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="list_signals:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "list_wires": ToolRoute(
        name="list_wires",
        decorator="com_threaded",
        handler="simintech_mcp.tools.wires.list_wires",
        operation="list_wires",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="list_wires:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_wires_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "load_model": ToolRoute(
        name="load_model",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.model_ir.load_model",
        operation="load_model",
        effect="read",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="load_model:file_path",
                condition=(
                    "path не пуст: файл .xprt/.xml/.txt/.topology в каталоге "
                    "результатов"
                ),
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_no_com_policy.py::test_load_model_file_varian"
                    "t_stays_available_in_strict; "
                    "tests/unit/test_model_ir_tools.py::test_load_file_manifest_an"
                    "d_query; P01"
                ),
                limitations=(
                    "файл должен лежать в каталоге результатов",
                    "не видит несохранённых правок живого проекта",
                ),
                required_contexts=(),
            ),
            RouteVariant(
                id="load_model:live_project",
                condition=(
                    "path пуст: рабочая ревизия текущего проекта "
                    "(SaveProjectXML/контур)"
                ),
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: "
                    "tests/unit/test_model_ir_tools.py::test_load_current_project_"
                    "warns_when_file_changed; живая Windows-проба P05/P12 не "
                    "выполнялась"
                ),
                limitations=(
                    "требует живой проект и остановленное состояние state=0",
                    (
                        "источники model_text и topology идут контуром и сдвигают "
                        "модельное время"
                    ),
                    "живой Windows-протокол не подтверждён: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "open_pack": ToolRoute(
        name="open_pack",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.open_pack",
        operation="open_pack",
        effect="manage",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="open_pack:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "open_project": ToolRoute(
        name="open_project",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.open_project",
        operation="open_project",
        effect="manage",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="open_project:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "pack_run": ToolRoute(
        name="pack_run",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.pack_run",
        operation="pack_run",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="pack_run:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "pack_step": ToolRoute(
        name="pack_step",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.pack_step",
        operation="pack_step",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="pack_step:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "pack_stop": ToolRoute(
        name="pack_stop",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.pack_stop",
        operation="pack_stop",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="pack_stop:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "project_network_role": ToolRoute(
        name="project_network_role",
        decorator="plain_tool",
        handler="simintech_mcp.tools.project.project_network_role",
        operation="project_network_role",
        effect="file",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="project_network_role:file",
                condition=(
                    "файл .dblocalconf/.dbconf рядом с проектом, открытым из " "файла"
                ),
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_route_manifest.py::"
                    "test_network_role_reads_dbconf_without_com; P01"
                ),
                limitations=(
                    (
                        "читает только файл рядом с проектом; произвольный путь не "
                        "принимается"
                    ),
                    "сеть при анализе не используется",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "query_model": ToolRoute(
        name="query_model",
        decorator="plain_tool",
        handler="simintech_mcp.tools.model_ir.query_model",
        operation="query_model",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="query_model:file",
                condition="всегда: точный запрос к снимку Model IR из памяти",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_model_ir_tools.py::test_semantic_queries; " "P01"
                ),
                limitations=("ответ ограничен 200 элементами с truncated",),
                required_contexts=(),
            ),
        ),
    ),
    "read_output_file": ToolRoute(
        name="read_output_file",
        decorator="plain_tool",
        handler="simintech_mcp.tools.files.read_output_file",
        operation="read_output_file",
        effect="file",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="read_output_file:file",
                condition="всегда: чтение файла результатов в песочнице",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_files_tools.py::test_read_output_file_reads_i"
                    "nside_sandbox; P01"
                ),
                limitations=("читает только каталог результатов",),
                required_contexts=(),
            ),
        ),
    ),
    "record_experiment": ToolRoute(
        name="record_experiment",
        decorator="plain_tool",
        handler="simintech_mcp.tools.experiments.record_experiment",
        operation="record_experiment",
        effect="manage",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="record_experiment:file",
                condition=(
                    "всегда: запись свидетельства в локальный журнал " "экспериментов"
                ),
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_experiments_tools.py::test_record_and_influen"
                    "ce; P01"
                ),
                limitations=(
                    "ledger живёт в памяти сервера и очищается при перезапуске",
                ),
                required_contexts=(),
            ),
        ),
    ),
    "reload_project": ToolRoute(
        name="reload_project",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.reload_project",
        operation="reload_project",
        effect="manage",
        read_only=False,
        destructive=True,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="reload_project:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "remove_block": ToolRoute(
        name="remove_block",
        decorator="com_threaded",
        handler="simintech_mcp.tools.wires.remove_block",
        operation="remove_block",
        effect="mutate",
        read_only=False,
        destructive=True,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="remove_block:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_wires_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "удаление блока только отдельным прогоном",
                    "создание и removeprimitiv в одном прогоне запрещены",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "remove_signals": ToolRoute(
        name="remove_signals",
        decorator="com_threaded",
        handler="simintech_mcp.tools.signal_table.remove_signals",
        operation="remove_signals",
        effect="mutate",
        read_only=False,
        destructive=True,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="remove_signals:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_signal_table.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "запрещена при идущем расчёте (state != 0)",
                    "запись идёт одним контуром по снимку",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "rename_block": ToolRoute(
        name="rename_block",
        decorator="com_threaded",
        handler="simintech_mcp.tools.rename.rename_block",
        operation="rename_block",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="rename_block:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_rename_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    (
                        "COM-путь переименования даёт молчаливый no-op; правка идёт "
                        "скриптом страницы"
                    ),
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "rename_blocks": ToolRoute(
        name="rename_blocks",
        decorator="com_threaded",
        handler="simintech_mcp.tools.rename.rename_blocks",
        operation="rename_blocks",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="rename_blocks:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_rename_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "запрещена при идущем расчёте (state != 0)",
                    "пачки ограничены бюджетом скрипта страницы",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "run": ToolRoute(
        name="run",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.run",
        operation="run",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="run:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "пошаговый внешний контроль живого проекта только через COM",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "run_macro_file": ToolRoute(
        name="run_macro_file",
        decorator="plain_tool",
        handler="simintech_mcp.tools.cli_ops.run_macro_file",
        operation="run_macro_file",
        effect="cli",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="run_macro_file:cli",
                condition="всегда: mmain.exe /silentmode /macros на копии проекта",
                backend="cli_headless",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_cli_ops.py; "
                    "tests/unit/test_cli_engine.py; живая Windows-проба P02-P04 "
                    "не выполнялась"
                ),
                limitations=(
                    "макрос исполняется на копии проекта; исходник не меняется",
                    "исход макроса проверяется по артефактам, а не только по rc",
                    "имена, пробелы и кавычки в путях проверяются до запуска",
                    "живой Windows-протокол не подтверждён: unverified",
                ),
                required_contexts=(
                    "live",
                    "dirty",
                    "desktop",
                    "profile_busy",
                ),
            ),
        ),
    ),
    "run_page_script": ToolRoute(
        name="run_page_script",
        decorator="com_threaded",
        handler="simintech_mcp.tools.page_script.run_page_script",
        operation="run_page_script",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="run_page_script:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_page_script.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "инструмент исполняет скрипт встроенного языка клиента",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "run_project_file": ToolRoute(
        name="run_project_file",
        decorator="plain_tool",
        handler="simintech_mcp.tools.cli_ops.run_project_file",
        operation="run_project_file",
        effect="cli",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="run_project_file:cli",
                condition="всегда: headless-расчёт копии через /start /run /exitonstop",
                backend="cli_headless",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_cli_ops.py; "
                    "tests/unit/test_cli_engine.py; живая Windows-проба P03/P09 "
                    "не выполнялась"
                ),
                limitations=(
                    "расчёт идёт на копии проекта; исходный файл не меняется",
                    "код возврата не доказывает результат расчёта",
                    "нет интерактивного рабочего стола: desktop_unavailable",
                    "живой Windows-протокол не подтверждён: unverified",
                ),
                required_contexts=(
                    "live",
                    "dirty",
                    "desktop",
                    "profile_busy",
                ),
            ),
        ),
    ),
    "save_project": ToolRoute(
        name="save_project",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.save_project",
        operation="save_project",
        effect="manage",
        read_only=False,
        destructive=True,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="save_project:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "сохранение живого проекта: FormShow и атомарная замена",
                    (
                        "конвертация файла отдельно делается convert_project через "
                        "CLI"
                    ),
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "save_screenshot": ToolRoute(
        name="save_screenshot",
        decorator="com_threaded",
        handler="simintech_mcp.tools.screenshot.save_screenshot",
        operation="save_screenshot",
        effect="file",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="save_screenshot:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_screenshot.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "снимок живого окна принадлежит процессу",
                    "офлайн-снимок возможен только контуром или по снимку",
                    "требует живой COM-сессии SimInTech",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "search_language_functions": ToolRoute(
        name="search_language_functions",
        decorator="plain_tool",
        handler="simintech_mcp.tools.help.search_language_functions",
        operation="search_language_functions",
        effect="read",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="search_language_functions:file",
                condition="всегда: поиск по локальному реестру функций языка",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_language_tools.py::test_search_finds_by_name;"
                    " P01"
                ),
                limitations=(
                    (
                        "находит имя в справочнике; измеренная доступность в макросе "
                        "не проверяется"
                    ),
                ),
                required_contexts=(),
            ),
        ),
    ),
    "select_pack_project": ToolRoute(
        name="select_pack_project",
        decorator="com_threaded",
        handler="simintech_mcp.tools.pack.select_pack_project",
        operation="select_pack_project",
        effect="manage",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="select_pack_project:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_pack_tools.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                ),
            ),
        ),
    ),
    "set_block_center": ToolRoute(
        name="set_block_center",
        decorator="com_threaded",
        handler="simintech_mcp.tools.layout.set_block_center",
        operation="set_block_center",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_block_center:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_layout_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_block_param": ToolRoute(
        name="set_block_param",
        decorator="com_threaded",
        handler="simintech_mcp.tools.blocks.set_block_param",
        operation="set_block_param",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_block_param:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_blocks_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "SignalNames пишется контуром; nport пересобирает пины",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_block_script": ToolRoute(
        name="set_block_script",
        decorator="com_threaded",
        handler="simintech_mcp.tools.block_script.set_block_script",
        operation="set_block_script",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_block_script:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_block_script_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_block_size": ToolRoute(
        name="set_block_size",
        decorator="com_threaded",
        handler="simintech_mcp.tools.sizes.set_block_size",
        operation="set_block_size",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_block_size:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_sizes_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_calc_time": ToolRoute(
        name="set_calc_time",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.set_calc_time",
        operation="set_calc_time",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_calc_time:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_page_script": ToolRoute(
        name="set_page_script",
        decorator="com_threaded",
        handler="simintech_mcp.tools.page_script.set_page_script",
        operation="set_page_script",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_page_script:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_page_script.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_project_config": ToolRoute(
        name="set_project_config",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.set_project_config",
        operation="set_project_config",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_project_config:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_project_tools.py; живая Windows-проба "
                    "P12 не выполнялась"
                ),
                limitations=(
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "set_signal": ToolRoute(
        name="set_signal",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.set_signal",
        operation="set_signal",
        effect="mutate",
        read_only=False,
        destructive=False,
        mutates_project=True,
        variants=(
            RouteVariant(
                id="set_signal:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "TDataDescriptor и массивы доступны только через COM",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "simulate": ToolRoute(
        name="simulate",
        decorator="workflow_tool",
        handler="simintech_mcp.tools.workflows.simulate",
        operation="simulate",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="simulate:live_project",
                condition="живой проект: текущий или создаваемый через COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_workflows.py; живая Windows-проба P12 "
                    "не выполнялась"
                ),
                limitations=(
                    "живой расчёт и пошаговый контроль идут через COM",
                    "офлайн-прогон файла отдельным инструментом run_project_file",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "status": ToolRoute(
        name="status",
        decorator="com_threaded",
        handler="simintech_mcp.tools.project.status",
        operation="status",
        effect="diagnostic",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="status:passive",
                condition="всегда: пассивный снимок режима и известной сессии",
                backend="passive",
                status="verified",
                evidence=(
                    "tests/unit/test_execution_policy.py::test_status_is_passive_a"
                    "nd_does_not_touch_executor; "
                    "tests/unit/test_project_tools.py::test_status_is_passive_with"
                    "out_session; P01"
                ),
                limitations=("не опрашивает COM и не создаёт клиента",),
                required_contexts=(),
            ),
        ),
    ),
    "step": ToolRoute(
        name="step",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.step",
        operation="step",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="step:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "пошаговый шаг живого проекта только через COM",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "stop": ToolRoute(
        name="stop",
        decorator="com_threaded",
        handler="simintech_mcp.tools.simulation.stop",
        operation="stop",
        effect="run",
        read_only=False,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="stop:live",
                condition="всегда: живой проект в COM",
                backend="com_live",
                status="unverified",
                evidence=(
                    "unit: tests/unit/test_simulation_tools.py; живая "
                    "Windows-проба P12 не выполнялась"
                ),
                limitations=(
                    "останов живого расчёта только через COM",
                    "требует живой COM-сессии SimInTech и остановленного проекта",
                    "живой Windows-протокол P12 не выполнялся: unverified",
                ),
                required_contexts=(
                    "live",
                    "desktop",
                    "state",
                ),
            ),
        ),
    ),
    "summarize_output_file": ToolRoute(
        name="summarize_output_file",
        decorator="plain_tool",
        handler="simintech_mcp.tools.files.summarize_output_file",
        operation="summarize_output_file",
        effect="file",
        read_only=True,
        destructive=False,
        mutates_project=False,
        variants=(
            RouteVariant(
                id="summarize_output_file:file",
                condition="всегда: сводка файла результатов в песочнице",
                backend="file_only",
                status="verified",
                evidence=(
                    "tests/unit/test_files_tools.py::test_summarize_output_file_st"
                    "ats; P01"
                ),
                limitations=("читает только каталог результатов",),
                required_contexts=(),
            ),
        ),
    ),
}


def get_tool_route(name: str) -> Optional[ToolRoute]:
    """Запись инструмента по имени или ``None`` для неизвестного."""
    return TOOL_ROUTES.get(name)


def tool_names() -> Tuple[str, ...]:
    """Отсортированные имена всех записей реестра."""
    return tuple(sorted(TOOL_ROUTES))


def iter_variants() -> Iterable[Tuple[ToolRoute, RouteVariant]]:
    """Все пары инструмент-вариант в детерминированном порядке."""
    for name in sorted(TOOL_ROUTES):
        route = TOOL_ROUTES[name]
        for variant in route.variants:
            yield route, variant


def legacy_operation_status(operation: str) -> str:
    """Статус старой операции по покрывающим её инструментам."""
    tools = LEGACY_OPERATION_TOOLS.get(operation, ())
    if not tools:
        return STATUS_UNSUPPORTED
    statuses: list[str] = []
    for name in tools:
        route = TOOL_ROUTES.get(name)
        if route is None:
            return STATUS_UNSUPPORTED
        statuses.extend(item.status for item in route.variants)
    if statuses and all(item == STATUS_VERIFIED for item in statuses):
        return STATUS_VERIFIED
    if any(item == STATUS_VERIFIED for item in statuses):
        return STATUS_UNVERIFIED
    if statuses and all(item == STATUS_UNSUPPORTED for item in statuses):
        return STATUS_UNSUPPORTED
    return STATUS_UNVERIFIED


def _inspect_submodel_suffix(model_ref: str, address: str,
                             path: str) -> str:
    """Классифицировать маршрут ``inspect_submodel`` по args и снимку.

    ``.xprt``/``.xml`` читаются файлом, ``.prt`` требует COM, прочее
    расширение отвергается до чтения. В режиме снимка внутренняя субмодель
    (есть контейнер) идёт файловым вариантом ``snapshot``, внешняя
    библиотечная с ``filename`` - вариантом ``library`` (COM, unverified).
    Неизвестный или устаревший снимок и неверный адрес классифицируются как
    ``snapshot``: обработчик откажет до COM и чтения файла.
    """
    if path:
        suffix = os.path.splitext(path.strip())[1].lower()
        if suffix in (".xprt", ".xml"):
            return "file_xprt"
        if suffix == ".prt":
            return "file_prt"
        return "file_invalid"
    if not (model_ref and address):
        return "snapshot"
    try:
        from . import model_store
        from simintech_api.model_ir import ObjectKind

        snapshot = model_store.get(model_ref)
    except Exception:  # noqa: BLE001 - отказ обработчика до COM/файла
        return "snapshot"
    obj = snapshot.model.object_by_address(address)
    if obj is None or obj.kind is not ObjectKind.SUBMODEL:
        return "snapshot"
    container = next(
        (item for item in snapshot.model.containers
         if item.parent_object_id == obj.id), None)
    if container is not None:
        return "snapshot"
    if not obj.filename:
        return "snapshot"
    filename_suffix = os.path.splitext(obj.filename)[1].lower()
    if filename_suffix in (".xprt", ".xml"):
        return "file_xprt"
    return "library"


def _arg(
    args: Sequence[Any],
    kwargs: Mapping[str, Any],
    name: str,
    index: int,
    default: Any = None,
) -> Any:
    if name in kwargs:
        return kwargs[name]
    if index < len(args):
        return args[index]
    return default


def resolve_variant(
    tool: str, args: Sequence[Any] = (), kwargs: Optional[Mapping[str, Any]] = None
) -> Optional[RouteVariant]:
    """Выбрать вариант маршрута по аргументам вызова.

    Возвращает ``None`` для неизвестного инструмента. Правила совпадают с
    `execution.planner` и тестами P01; проверка режима идёт до тела.
    """
    route = TOOL_ROUTES.get(tool)
    if route is None:
        return None
    options: Mapping[str, Any] = kwargs or {}
    if len(route.variants) == 1:
        return route.variants[0]
    if tool == "load_model":
        path = _arg(args, options, "path", 0, "")
        if isinstance(path, str) and path.strip():
            return route.variant_by_suffix("file_path")
        return route.variant_by_suffix("live_project")
    if tool == "doctor":
        connect = _arg(args, options, "connect", 0, False)
        if connect:
            return route.variant_by_suffix("active")
        return route.variant_by_suffix("passive")
    if tool == "inspect_submodel":
        path = _arg(args, options, "path", 2, "")
        model_ref = _arg(args, options, "model_ref", 0, "")
        address = _arg(args, options, "address", 1, "")
        suffix = _inspect_submodel_suffix(
            model_ref if isinstance(model_ref, str) else "",
            address if isinstance(address, str) else "",
            path if isinstance(path, str) else "",
        )
        return route.variant_by_suffix(suffix)
    return route.variants[0]


def route_status(
    tool: str, args: Sequence[Any] = (), kwargs: Optional[Mapping[str, Any]] = None
) -> Optional[str]:
    """Статус выбранного варианта вызова или ``None`` для неизвестного."""
    variant = resolve_variant(tool, args, kwargs)
    return None if variant is None else variant.status


__all__ = [
    "AUTO_VERIFIED_BACKENDS",
    "BACKENDS",
    "BACKEND_CLI",
    "BACKEND_COM",
    "BACKEND_FILE",
    "BACKEND_PASSIVE",
    "DECORATORS",
    "EFFECTS",
    "LEGACY_OPERATION_TOOLS",
    "REQUIRED_CONTEXTS",
    "ROUTE_KINDS",
    "STATUSES",
    "STATUS_UNSUPPORTED",
    "STATUS_UNVERIFIED",
    "STATUS_VERIFIED",
    "TOOL_ROUTES",
    "ToolRoute",
    "RouteVariant",
    "get_tool_route",
    "iter_variants",
    "legacy_operation_status",
    "resolve_variant",
    "route_status",
    "tool_names",
]
