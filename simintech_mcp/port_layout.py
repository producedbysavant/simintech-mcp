"""Чистая геометрия терминальных блоков и расчёт их координат.

Терминальные блоки (порт-блоки, память, списки сигналов, ВМ-СИТ) ставятся
по горизонтали подключённого порта главного блока. Правило распределения
портов то же, что у `rules.grid_height`: при `N` портах стороны высотой `H`
порт `k` стоит на `H*(2k+1)/(2N)` от верхнего края. Смещение относительно
центра блока равно `port_offset(height, k, N)`.

Модуль не знает COM: он принимает готовые факты геометрии и провода, а
возвращает план перемещений или замечания. COM-обвязка живёт в
`tools/terminal_layout.py`, интеграция в раскладке и `build_model` - в
`tools/layout.py` и `tools/workflows.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Optional

from .rules import (
    TERMINAL_CLASSES,
    TERMINAL_GAP,
    TERMINAL_Y_TOLERANCE,
)
from .specs import ModelSpec, parse_endpoint

#: Предел вложенности обхода `subsystem` в спецификации (как у фитов).
MAX_SPEC_DEPTH = 8


@dataclass(frozen=True)
class BlockGeometry:
    """Геометрия блока: центр, габарит и число портов по сторонам."""
    key: str
    class_name: str
    center: tuple[float, float]
    size: tuple[float, float]
    in_ports: int
    out_ports: int


@dataclass(frozen=True)
class TerminalLink:
    """Один провод между терминалом и главным блоком."""
    terminal: str
    main: str
    side: Literal["left", "right"]
    terminal_index: int
    main_index: int
    wire: tuple[str, int, str, int]


@dataclass(frozen=True)
class TerminalPlacement:
    """Итоговое положение терминального блока и его связи с главным."""
    key: str
    x: float
    y: float
    side: Literal["left", "right"]
    main: str
    links: tuple[TerminalLink, ...]


@dataclass(frozen=True)
class TerminalIssue:
    """Причина, по которой терминал не размещён автоматически."""
    key: str
    code: str
    message: str


@dataclass(frozen=True)
class TerminalPlan:
    """Результат планирования: размещения и замечания."""
    placements: tuple[TerminalPlacement, ...]
    issues: tuple[TerminalIssue, ...]


@dataclass(frozen=True)
class SpecBlock:
    """Блок уровня спецификации: ключ, класс и наличие явных points."""
    key: str
    class_name: str
    points_given: bool


@dataclass(frozen=True)
class SpecLevel:
    """Уровень спецификации: путь субмоделей, блоки и провода."""
    path: tuple[str, ...]
    label: str
    blocks: dict[str, SpecBlock]
    wires: tuple[tuple[str, int, str, int], ...]


def port_offset(height: float, index: int, count: int) -> float:
    """Смещение порта от центра блока по вертикали.

    `index` с нуля; при `count <= 0` или индексе вне диапазона - `ValueError`:
    без портов формулы нет, деление на ноль здесь недопустимо.
    """
    if count <= 0:
        raise ValueError("число портов должно быть положительным")
    if not 0 <= index < count:
        raise ValueError(
            f"индекс порта {index} вне диапазона 0..{count - 1}")
    return -height / 2.0 + height * (2 * index + 1) / (2 * count)


def port_y(center_y: float, height: float, index: int, count: int) -> float:
    """Абсолютная Y-координата порта `index` из `count` на стороне."""
    return center_y + port_offset(height, index, count)


def _parse_endpoint(value: str, expected_kind: str) -> tuple[str, int]:
    name, index = parse_endpoint(value, expected_kind)
    return name.lower(), index


def spec_levels(spec: ModelSpec) -> list[SpecLevel]:
    """Уровни ModelSpec с вложенными `subsystem` в порядке обхода.

    Путь уровня - кортеж имён субмоделей в нижнем регистре от корня; у
    главного уровня путь пустой. Провода каждого уровня разобраны в
    адресацию `(src_key, out_index, dst_key, in_index)`, имена - в нижнем
    регистре, как их приводит `createmodel`.
    """
    levels: list[SpecLevel] = []

    def walk(level: ModelSpec, path: tuple[str, ...], label: str,
             depth: int = 0) -> None:
        blocks: dict[str, SpecBlock] = {}
        for block in level.blocks:
            key = block.name.lower()
            blocks[key] = SpecBlock(
                key=key,
                class_name=block.type,
                points_given=block.points is not None,
            )
        wires: list[tuple[str, int, str, int]] = []
        for wire in level.wires:
            src, out_index = _parse_endpoint(wire.src, "out")
            dst, in_index = _parse_endpoint(wire.dst, "in")
            wires.append((src, out_index, dst, in_index))
        levels.append(SpecLevel(
            path=path, label=label, blocks=blocks, wires=tuple(wires)))
        if depth >= MAX_SPEC_DEPTH:
            return
        for block in level.blocks:
            if block.subsystem is None:
                continue
            child_key = block.name.lower()
            walk(
                block.subsystem,
                path + (child_key,),
                f"{label} -> субмодель «{child_key}»",
                depth + 1,
            )

    walk(spec, (), "главная")
    return levels


def auto_terminal_blocks(level: SpecLevel) -> dict[str, SpecBlock]:
    """Терминальные блоки уровня без явных `points`: их координаты считает сервер."""
    return {
        key: block for key, block in level.blocks.items()
        if block.class_name in TERMINAL_CLASSES and not block.points_given
    }


def terminal_block_keys(level: SpecLevel) -> set[str]:
    """Все терминальные блоки уровня, включая блоки с явными `points`."""
    return {
        key for key, block in level.blocks.items()
        if block.class_name in TERMINAL_CLASSES
    }


def validate_auto_terminals(
        spec: ModelSpec, *, include_top: bool = True,
        active_paths: Optional[set[tuple[str, ...]]] = None) -> list[str]:
    """Проверить терминальные блоки без `points` до импорта.

    Каждому такому блоку нужен провод к не-терминальному блоку того же
    уровня: без него координаты неоткуда считать. Провода в обе стороны или
    к разным главным блокам тоже отвергаются: один терминал не может стоять
    одновременно слева и справа или привязан к двум разным блокам.

    Возвращает список проблем; пустой список - спецификация допустима.
    """
    problems: list[str] = []
    for level in spec_levels(spec):
        if active_paths is not None:
            if level.path not in active_paths:
                continue
        elif not level.path and not include_top:
            continue
        auto = auto_terminal_blocks(level)
        if not auto:
            continue
        terminals_all = terminal_block_keys(level)
        links: dict[str, list[tuple[str, str]]] = {
            key: [] for key in auto}
        for src, _out, dst, _inn in level.wires:
            src_auto = src in auto
            dst_auto = dst in auto
            if src_auto and dst not in terminals_all:
                links[src].append(("left", dst))
            elif dst_auto and src not in terminals_all:
                links[dst].append(("right", src))
        for key in auto:
            found = links[key]
            if not found:
                problems.append(
                    f"{level.label}: терминальный блок «{key}» без points не "
                    f"имеет провода к не-терминальному блоку: задайте points "
                    f"или добавьте провод")
                continue
            sides = sorted({side for side, _main in found})
            mains = sorted({main for _side, main in found})
            if len(sides) > 1:
                problems.append(
                    f"{level.label}: терминальный блок «{key}» подключён и "
                    f"как источник, и как приёмник: один блок нельзя "
                    f"поставить одновременно слева и справа")
            elif len(mains) > 1:
                problems.append(
                    f"{level.label}: терминальный блок «{key}» связан с "
                    f"несколькими главными блоками: {', '.join(mains)}")
    return problems


def _format_wire(wire: tuple[str, int, str, int]) -> str:
    src, out_index, dst, in_index = wire
    return f"{src}:out:{out_index} -> {dst}:in:{in_index}"


def plan_terminals(
        geometry: Mapping[str, BlockGeometry],
        wires: Sequence[tuple[str, int, str, int]],
        terminal_keys: Sequence[str],
        *,
        move_keys: Optional[Sequence[str]] = None,
        gap: float = TERMINAL_GAP,
        tolerance: float = TERMINAL_Y_TOLERANCE,
) -> TerminalPlan:
    """Рассчитать координаты терминальных блоков по фактической геометрии.

    `wires` - провода уровня в адресации `(src, out_index, dst, in_index)`.
    `terminal_keys` - все терминальные блоки уровня (включая блоки с явными
    `points`): провод к любому из них не считается проводом к главному блоку.
    `move_keys` - какие терминалы перемещать (по умолчанию все
    `terminal_keys`); блоки вне `move_keys` в плане не участвуют.

    Учитываются только провода, у которых ровно один конец - терминал, а
    второй - не-терминальный блок. Для каждого перемещаемого терминала все
    его провода к главному блоку должны давать один и тот же центр в пределах
    `tolerance`: иначе многопортовый терминал нельзя совместить со всеми
    подключёнными портами одним положением.
    """
    terminals = list(dict.fromkeys(terminal_keys))
    known_terminals = set(terminals)
    moved_keys = list(dict.fromkeys(
        terminals if move_keys is None else move_keys))
    moved_set = set(moved_keys)
    links_by: dict[str, list[TerminalLink]] = {key: [] for key in moved_keys}
    terminal_peers: dict[str, list[str]] = {key: [] for key in moved_keys}

    for src, out_index, dst, in_index in wires:
        src_terminal = src in known_terminals
        dst_terminal = dst in known_terminals
        if src_terminal and dst_terminal:
            if src in moved_set:
                terminal_peers[src].append(dst)
            if dst in moved_set:
                terminal_peers[dst].append(src)
            continue
        if not src_terminal and not dst_terminal:
            continue
        if src_terminal:
            term, main = src, dst
            side: Literal["left", "right"] = "left"
            term_index, main_index = out_index, in_index
        else:
            term, main = dst, src
            side = "right"
            term_index, main_index = in_index, out_index
        if term not in moved_set:
            continue
        links_by[term].append(TerminalLink(
            terminal=term,
            main=main,
            side=side,
            terminal_index=term_index,
            main_index=main_index,
            wire=(src, out_index, dst, in_index),
        ))

    placements: list[TerminalPlacement] = []
    issues: list[TerminalIssue] = []
    for key in moved_keys:
        links = links_by[key]
        if not links:
            peers = sorted(set(terminal_peers[key]))
            tail = (f" (связан только с терминальными блоками: "
                    f"{', '.join(peers)})" if peers else "")
            issues.append(TerminalIssue(
                key=key, code="no_main",
                message=(f"терминальный блок «{key}»: нет провода к "
                         f"не-терминальному блоку{tail}")))
            continue
        missing = [
            link for link in links
            if link.terminal not in geometry or link.main not in geometry]
        if missing:
            names = ", ".join(sorted({
                name for link in missing
                for name in (link.terminal, link.main)
                if name not in geometry}))
            issues.append(TerminalIssue(
                key=key, code="missing_geometry",
                message=(f"терминальный блок «{key}»: геометрия не "
                         f"прочитана для {names}")))
            continue
        mains = list(dict.fromkeys(link.main for link in links))
        sides = list(dict.fromkeys(link.side for link in links))
        if len(sides) > 1:
            issues.append(TerminalIssue(
                key=key, code="mixed_direction",
                message=(f"терминальный блок «{key}»: провода требуют "
                         f"поставить его и слева, и справа")))
            continue
        if len(mains) > 1:
            issues.append(TerminalIssue(
                key=key, code="multiple_mains",
                message=(f"терминальный блок «{key}»: связан с несколькими "
                         f"главными блоками: {', '.join(mains)}")))
            continue

        term_geom = geometry[key]
        main_geom = geometry[mains[0]]
        side_lit: Literal["left", "right"] = (
            "left" if sides[0] == "left" else "right")
        candidates: list[tuple[float, float]] = []
        bad_port: str | None = None
        for link in links:
            if side_lit == "left":
                main_count = main_geom.in_ports
                term_count = term_geom.out_ports
            else:
                main_count = main_geom.out_ports
                term_count = term_geom.in_ports
            if (main_count <= 0 or not 0 <= link.main_index < main_count
                    or term_count <= 0
                    or not 0 <= link.terminal_index < term_count):
                bad_port = (
                    f"провод {_format_wire(link.wire)}: у главного блока "
                    f"портов на стороне {main_count}, индекс "
                    f"{link.main_index}; у терминала портов {term_count}, "
                    f"индекс {link.terminal_index}")
                break
            try:
                main_port = port_y(
                    main_geom.center[1], main_geom.size[1],
                    link.main_index, main_count)
                term_offset = port_offset(
                    term_geom.size[1], link.terminal_index, term_count)
            except ValueError as exc:
                bad_port = f"провод {_format_wire(link.wire)}: {exc}"
                break
            cy = main_port - term_offset
            if side_lit == "left":
                cx = (main_geom.center[0] - main_geom.size[0] / 2.0 - gap
                      - term_geom.size[0] / 2.0)
            else:
                cx = (main_geom.center[0] + main_geom.size[0] / 2.0 + gap
                      + term_geom.size[0] / 2.0)
            candidates.append((cx, cy))
        if bad_port is not None:
            issues.append(TerminalIssue(
                key=key, code="bad_port",
                message=f"терминальный блок «{key}»: {bad_port}"))
            continue
        ys = [cy for _cx, cy in candidates]
        if max(ys) - min(ys) > tolerance:
            details = "; ".join(
                f"{_format_wire(link.wire)} -> y={cy:g}"
                for link, (_cx, cy) in zip(links, candidates))
            issues.append(TerminalIssue(
                key=key, code="conflict",
                message=(f"терминальный блок «{key}»: провода дают разные "
                         f"координаты ({details}); одним положением порты "
                         f"не совместить")))
            continue
        placements.append(TerminalPlacement(
            key=key,
            x=candidates[0][0],
            y=sum(ys) / len(ys),
            side=side_lit,
            main=main_geom.key,
            links=tuple(links),
        ))
    return TerminalPlan(placements=tuple(placements), issues=tuple(issues))
