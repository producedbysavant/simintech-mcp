"""COM-обвязка авторазмещения терминальных блоков в `build_model`.

Чистый расчёт живёт в `simintech_mcp.port_layout`; здесь - чтение
фактической геометрии страниц (главной и вложенных `subsystem` по путям
спецификации), применение перемещений через `set_center`, один `repaint` и
нормализация затронутых страниц. Модуль не регистрирует MCP-инструменты:
поверхность инструментов не меняется и является внутренним помощником
`build_model`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Optional

from fastmcp.exceptions import ToolError

from .. import runtime, session
from ..port_layout import (
    BlockGeometry,
    SpecBlock,
    SpecLevel,
    TerminalIssue,
    TerminalPlacement,
    auto_terminal_blocks,
    plan_terminals,
    spec_levels,
)
from ..rules import TERMINAL_CLASSES
from ..specs import ModelSpec
from .blocks import read_port_counts
from .layout import normalize_page_wires
from .layout_geometry import first_point
from .page_script import return_main_active


@dataclass
class _Application:
    level: SpecLevel
    placement: TerminalPlacement
    block: Any


class _PageIndex:
    """Блоки страницы, проиндексированные по имени один раз на страницу.

    `Page.get_blocks()` активирует страницу и читает имя каждого блока через
    COM; повторный линейный поиск по ключам давал K*N вызовов. Индекс
    строится один раз при обходе уровня, поэтому поиск по ключу дешёвый.
    """

    def __init__(self, page: Any):
        self.blocks = list(page.get_blocks())
        self._by_name: dict[str, list[Any]] = {}
        for block in self.blocks:
            key = _block_name(block).strip().lower()
            self._by_name.setdefault(key, []).append(block)

    def find(self, key: str,
             class_name: str) -> tuple[Optional[Any], Optional[str]]:
        """Найти блок по имени (нижний регистр) и классу.

        При совпадении имени у нескольких блоков класс различает их (пара
        «В память»/«Из памяти»); если и класс не снял неоднозначность, это
        ошибка, а не молчаливый выбор первого.
        """
        matches = self._by_name.get(key, [])
        if not matches:
            tail = f" [{class_name}]" if class_name else ""
            return None, f"блок «{key}»{tail} не найден"
        exact = [
            block for block in matches
            if class_name and _block_class(block) == class_name]
        if len(exact) == 1:
            return exact[0], None
        if len(matches) == 1 and not exact:
            return matches[0], None
        ids = ", ".join(str(getattr(block, "id", "?")) for block in matches)
        return None, f"блок «{key}» неоднозначен: кандидаты id {ids}"


def _block_name(block: Any) -> str:
    try:
        return str(block.get_name())
    except Exception:                                         # noqa: BLE001
        return ""


def _block_class(block: Any) -> str:
    try:
        return str(block.class_name).strip()
    except Exception:                                         # noqa: BLE001
        return ""


def _geometry(block: Any, key: str) -> tuple[Optional[BlockGeometry],
                                             Optional[str]]:
    try:
        center = first_point(block.get_points())
    except Exception as exc:                                  # noqa: BLE001
        return None, (f"блок «{key}»: центр из Points не читается "
                      f"({type(exc).__name__}: {exc})")
    if center is None:
        return None, f"блок «{key}»: центр из Points не читается"
    try:
        raw_size = block.get_size()
        size = (float(raw_size[0]), float(raw_size[1]))
    except Exception as exc:                                  # noqa: BLE001
        return None, (f"блок «{key}»: размер не читается "
                      f"({type(exc).__name__}: {exc})")
    try:
        in_ports, out_ports = read_port_counts(block)
    except Exception as exc:                                  # noqa: BLE001
        return None, (f"блок «{key}»: число портов не читается "
                      f"({type(exc).__name__}: {exc})")
    return BlockGeometry(
        key=key,
        class_name=_block_class(block),
        center=center,
        size=size,
        in_ports=in_ports,
        out_ports=out_ports,
    ), None


def _issue_text(level: SpecLevel, issue: TerminalIssue) -> str:
    return f"{level.label}: {issue.message}"


def _side_word(placement: TerminalPlacement) -> str:
    return "слева" if placement.side == "left" else "справа"


def _report(applications: Sequence[_Application],
            notes: Sequence[str]) -> str:
    lines = [f"Терминальные блоки: размещено {len(applications)}."]
    for item in applications:
        placement = item.placement
        actual = _block_name(item.block) or placement.key
        link = placement.links[0]
        src, out_index, dst, in_index = link.wire
        lines.append(
            f"  {item.level.label}: {actual}: "
            f"({placement.x:g}, {placement.y:g}) {_side_word(placement)} от "
            f"«{placement.main}», провод {src}:out:{out_index} -> "
            f"{dst}:in:{in_index}")
    lines.extend(notes)
    return "\n".join(lines)


@runtime.com_threaded
def place_spec_terminals(spec: ModelSpec, *,
                         include_top: bool = True) -> str:
    """Разместить терминалы без `points` по фактической геометрии.

    Обходит уровни `ModelSpec` (главная страница и вложенные `subsystem`).
    Уровни с `points` у терминалов не трогаются. Планирование всех уровней
    завершается до первого `set_center`: любая проблема (нет провода,
    конфликт многопортового терминала, не найден блок, геометрия не
    читается) - `ToolError` без частичного применения. Сбой COM уже на
    записи координат или перерисовке не откатывается: применённые
    координаты остаются, главная страница возвращается активной.
    """
    levels = spec_levels(spec)
    levels_by_path = {level.path: level for level in levels}
    selected: list[tuple[SpecLevel, dict[str, SpecBlock]]] = []
    needed_paths: set[tuple[str, ...]] = {()}
    for level in levels:
        if not level.path and not include_top:
            continue
        auto = auto_terminal_blocks(level)
        if not auto:
            continue
        selected.append((level, auto))
        for depth in range(1, len(level.path) + 1):
            needed_paths.add(level.path[:depth])
    if not selected:
        return ""

    applications: list[_Application] = []
    notes: list[str] = []
    main_page: Any = None
    error: Optional[BaseException] = None
    try:
        project = session.ensure_project()
        main_page = project.get_main_page()
        pages: dict[tuple[str, ...], Any] = {(): main_page}
        indexes: dict[tuple[str, ...], _PageIndex] = {
            (): _PageIndex(main_page)}
        for level in levels:
            if level.path not in needed_paths or not level.path:
                continue
            parent_path = level.path[:-1]
            parent_level = levels_by_path[parent_path]
            parent_key = level.path[-1]
            parent_spec = parent_level.blocks[parent_key]
            parent_index = indexes.get(parent_path)
            if parent_index is None:
                raise ToolError(
                    f"Координаты терминалов не рассчитаны: страница уровня "
                    f"«{parent_level.label}» не открыта")
            sub_block, problem = parent_index.find(
                parent_key, parent_spec.class_name)
            if sub_block is None:
                raise ToolError(
                    f"Координаты терминалов не рассчитаны: "
                    f"{parent_level.label}: {problem}")
            try:
                page = project.submodel_page(sub_block.id)
            except Exception as exc:                          # noqa: BLE001
                raise ToolError(
                    f"Координаты терминалов не рассчитаны: "
                    f"{parent_level.label}: страница субмодели «{parent_key}» "
                    f"не открывается ({type(exc).__name__}: {exc})") from exc
            pages[level.path] = page
            indexes[level.path] = _PageIndex(page)

        for level, auto in selected:
            index = indexes.get(level.path)
            if index is None:
                raise ToolError(
                    f"Координаты терминалов не рассчитаны: "
                    f"{level.label}: страница уровня не открыта")
            terminals_all = {
                key for key, block in level.blocks.items()
                if block.class_name in TERMINAL_CLASSES}
            needed: list[str] = list(auto)
            for src, _out, dst, _inn in level.wires:
                if (src in auto and dst not in terminals_all
                        and dst not in needed):
                    needed.append(dst)
                elif (dst in auto and src not in terminals_all
                        and src not in needed):
                    needed.append(src)
            geometry: dict[str, BlockGeometry] = {}
            by_key: dict[str, Any] = {}
            for key in needed:
                info = level.blocks.get(key)
                class_name = info.class_name if info is not None else ""
                block, problem = index.find(key, class_name)
                if block is None:
                    raise ToolError(
                        f"Координаты терминалов не рассчитаны: "
                        f"{level.label}: {problem}")
                facts, problem = _geometry(block, key)
                if facts is None:
                    raise ToolError(
                        f"Координаты терминалов не рассчитаны: "
                        f"{level.label}: {problem}")
                geometry[key] = facts
                by_key[key] = block
            plan = plan_terminals(
                geometry,
                level.wires,
                terminal_keys=[
                    key for key in level.blocks
                    if key in terminals_all],
                move_keys=list(auto),
            )
            if plan.issues:
                details = "; ".join(
                    _issue_text(level, issue) for issue in plan.issues)
                raise ToolError(
                    f"Координаты терминалов не рассчитаны: {details}")
            for placement in plan.placements:
                applications.append(_Application(
                    level=level,
                    placement=placement,
                    block=by_key[placement.key],
                ))

        affected: dict[tuple[str, ...], Any] = {}
        for item in applications:
            affected[item.level.path] = pages[item.level.path]
        order = list(affected)
        for path in order:
            page = pages[path]
            try:
                page.activate()
            except Exception as exc:                          # noqa: BLE001
                raise ToolError(
                    f"Координаты терминалов не рассчитаны: страница уровня "
                    f"«{path}» не активируется "
                    f"({type(exc).__name__}: {exc})") from exc
            for item in applications:
                if item.level.path == path:
                    item.block.set_center(
                        item.placement.x, item.placement.y)
        if applications:
            try:
                main_page.activate()
            except Exception as exc:                          # noqa: BLE001
                notes.append(
                    f"главную страницу перед перерисовкой не удалось "
                    f"сделать активной ({type(exc).__name__}: {exc})")
            project.repaint()
            for path in order:
                try:
                    normalize_page_wires(affected[path])
                except Exception as exc:                      # noqa: BLE001
                    notes.append(
                        f"нормализация проводов уровня «{path or 'главная'}» "
                        f"не выполнена ({type(exc).__name__}: {exc})")
    except Exception as exc:                                  # noqa: BLE001
        error = exc
    finally:
        if main_page is not None:
            return_main_active(main_page, notes)
    if error is not None:
        if isinstance(error, ToolError):
            message = str(error)
            if notes:
                message += " " + " ".join(notes)
            raise ToolError(message) from error
        raise error
    return _report(applications, notes)
