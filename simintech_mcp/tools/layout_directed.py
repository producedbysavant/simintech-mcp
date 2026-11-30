"""Чистый анализ направленной раскладки: колонки, рёбра, отчёт.

Модуль не трогает COM и не двигает блоки: он получает финальные центры,
размеры и пары концов, классифицирует рёбра по фактической геометрии и
собирает честный отчёт. Направление маршрута среда не отдаёт, поэтому
петли и возвраты здесь только предсказываются, а форма проверяется
снимком.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from ..geometry import WIRE_PITCH

#: Допуск сравнения X: центры на сетке 8 px, полшага достаточно.
X_TOLERANCE = WIRE_PITCH / 2.0


@dataclass(frozen=True)
class EdgeInfo:
    """Ребро таблицы по фактическим колонкам."""

    index: int
    src: str
    dst: str
    out_index: int
    in_index: int
    kind: str
    span: int


@dataclass(frozen=True)
class Analysis:
    """Итог разбора: рёбра, колонки, нижний канал, границы."""

    edges: Tuple[EdgeInfo, ...]
    layer_of: Dict[str, int]
    layers: int
    back_channel: float
    bounds: Tuple[float, float, float, float]


def layer_indices(
        centers: Mapping[str, Tuple[float, float]],
        tolerance: float = X_TOLERANCE) -> Tuple[Dict[str, int], int]:
    """Колонки по X: центры в пределах допуска считаются одной колонкой."""
    layer_of: Dict[str, int] = {}
    anchors: List[float] = []
    for token in sorted(centers, key=lambda name: centers[name][0]):
        x = centers[token][0]
        if not anchors or abs(x - anchors[-1]) > tolerance:
            anchors.append(x)
        layer_of[token] = len(anchors) - 1
    return layer_of, len(anchors)


def classify_pairs(
        pairs: Sequence[Tuple[str, int, str, int]],
        centers: Mapping[str, Tuple[float, float]],
        aliases: Mapping[str, str]) -> Tuple[List[EdgeInfo], Dict[str, int], int]:
    """Классифицировать пары по фактическим X: forward, long, back, within.

    Пары с неизвестным блоком пропускаются: они не участвуют в раскладке.
    """
    layer_of, layers = layer_indices(centers)
    edges: List[EdgeInfo] = []
    for index, (src_name, out_index, dst_name, in_index) in enumerate(
            pairs, 1):
        src = aliases.get(src_name, src_name)
        dst = aliases.get(dst_name, dst_name)
        if src not in centers or dst not in centers:
            continue
        src_x = centers[src][0]
        dst_x = centers[dst][0]
        span = layer_of[dst] - layer_of[src]
        if dst_x < src_x - X_TOLERANCE:
            kind = "back"
        elif abs(dst_x - src_x) <= X_TOLERANCE:
            kind = "within"
        elif span >= 2:
            kind = "long"
        else:
            kind = "forward"
        edges.append(EdgeInfo(index, src, dst, out_index, in_index,
                              kind, span))
    return edges, layer_of, layers


def bounds_of(
        centers: Mapping[str, Tuple[float, float]],
        sizes: Mapping[str, Tuple[float, float]]
) -> Tuple[float, float, float, float]:
    """Левый, верхний, правый и нижний края всех блоков."""
    if not centers:
        return (0.0, 0.0, 0.0, 0.0)
    lefts: List[float] = []
    tops: List[float] = []
    rights: List[float] = []
    bottoms: List[float] = []
    for token, (cx, cy) in centers.items():
        width, height = sizes.get(token, (0.0, 0.0))
        lefts.append(cx - width / 2.0)
        tops.append(cy - height / 2.0)
        rights.append(cx + width / 2.0)
        bottoms.append(cy + height / 2.0)
    return min(lefts), min(tops), max(rights), max(bottoms)


def analyze(
        centers: Mapping[str, Tuple[float, float]],
        sizes: Mapping[str, Tuple[float, float]],
        pairs: Sequence[Tuple[str, int, str, int]],
        aliases: Mapping[str, str],
        back_channel: float) -> Analysis:
    """Один проход: рёбра, колонки, нижний канал, границы."""
    edges, layer_of, layers = classify_pairs(pairs, centers, aliases)
    back_count = sum(1 for edge in edges if edge.kind == "back")
    lane = max(float(back_channel), float(WIRE_PITCH * back_count))
    return Analysis(tuple(edges), layer_of, layers, lane,
                    bounds_of(centers, sizes))


def _names(edges: Sequence[EdgeInfo], limit: int = 10) -> str:
    shown = ", ".join(f"{edge.src}->{edge.dst}" for edge in edges[:limit])
    more = f" и ещё {len(edges) - limit}" if len(edges) > limit else ""
    return shown + more


def format_report(analysis: Analysis, problems: Any,
                  known: int | None, total: int | None) -> str:
    """Текст directed-отчёта: что гарантировано, что проверять снимком."""
    edges = analysis.edges
    forward = [edge for edge in edges if edge.kind == "forward"]
    long_edges = [edge for edge in edges if edge.kind == "long"]
    back = [edge for edge in edges if edge.kind == "back"]
    within = [edge for edge in edges if edge.kind == "within"]
    lines = ["", "Направленная раскладка (mode=directed):"]
    lines.append(
        f"Колонок: {analysis.layers}; связей: {len(forward)} вперёд, "
        f"{len(long_edges)} длинных, {len(back)} обратных, "
        f"{len(within)} внутриколоночных.")
    lines.append(
        "Прямые связи идут слева направо; обратные и внутриколоночные "
        "названы ниже.")
    if long_edges:
        lines.append("Дальние связи: " + _names(long_edges) + ".")
    if back or within:
        lines.append(
            "Не вперёд: " + _names(back + within)
            + "; их маршрут среда ведёт сама.")
    if back:
        lines.append(
            f"Обратный канал: {analysis.back_channel:g} px ниже блоков под "
            f"{len(back)} обратных связей; канал зарезервирован, маршрут "
            f"рисует среда.")
    left, top, _right, _bottom = analysis.bounds
    positive = left >= 0 and top >= 0
    lines.append(
        f"Границы блоков: левый {left:g}, верхний {top:g}; "
        + ("координаты положительные." if positive else
           "ВНИМАНИЕ: есть отрицательные координаты: блок может не "
           "рисоваться за листом."))
    if problems is None:
        lines.append(
            "Метрики маршрутов: не считались: нет читаемых портов для "
            "известных связей.")
    else:
        scope = (f"{known}; линий на странице {total}"
                 if total is not None else f"{known}")
        lines.append(
            f"Метрики маршрутов (известные связи: {scope}): пересечений "
            f"{len(getattr(problems, 'crossings', ()))}; общий трек "
            f"{len(getattr(problems, 'coincident', ()))}; в чужом габарите "
            f"{len(getattr(problems, 'block_hits', ()))}; порядок входов "
            f"{len(getattr(problems, 'port_order', ()))}; канал теснее "
            f"разреза {len(getattr(problems, 'channel_overflow', ()))}; "
            f"вне предсказания {len(getattr(problems, 'unchecked', ()))}.")
    lines.append(
        "Предсказание чисто у прямых связей без названных пересечений и "
        "попаданий; длинные, обратные и внутриколоночные проверяйте "
        "снимком (`save_screenshot`).")
    lines.append(
        "Провода не пересоздавались: `NormalizeWire` заполняет пустые "
        "маршруты, но не перестраивает заполненные. Петли и возвраты "
        "лечатся пересозданием линий, а не раскладкой.")
    return "\n".join(lines)
