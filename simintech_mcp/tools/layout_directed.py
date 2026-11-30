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
    """Ребро графа раскладки по фактическим колонкам."""

    index: int
    src: str
    dst: str
    kind: str
    span: int


@dataclass(frozen=True)
class Analysis:
    """Итог разбора: рёбра, колонки, блоки, нижний канал, границы."""

    edges: Tuple[EdgeInfo, ...]
    layer_of: Dict[str, int]
    layers: int
    blocks: int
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


def classify_links(
        links: Sequence[Tuple[str, str]],
        centers: Mapping[str, Tuple[float, float]],
        aliases: Mapping[str, str]) -> Tuple[List[EdgeInfo], Dict[str, int], int]:
    """Классифицировать рёбра раскладки по фактическим X.

    Берутся именно рёбра графа, по которому `LayeredPlacer` считал слои
    (`links`): они уже без повторов и с разрешёнными ветвями. Пары с
    индексами портов (`wire_pairs`) для этого не годятся: ветвь в них
    отсутствует, параллельные провода считаются несколькими связями, и
    отчёт расходился бы с фактическим каналом раскладчика.

    Рёбра с неизвестным блоком пропускаются: они не участвуют в раскладке.
    """
    layer_of, layers = layer_indices(centers)
    edges: List[EdgeInfo] = []
    for index, (src_name, dst_name) in enumerate(links, 1):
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
        edges.append(EdgeInfo(index, src, dst, kind, span))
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
        links: Sequence[Tuple[str, str]],
        aliases: Mapping[str, str],
        back_channel: float) -> Analysis:
    """Один проход: рёбра графа, колонки, нижний канал, границы."""
    edges, layer_of, layers = classify_links(links, centers, aliases)
    back_count = sum(1 for edge in edges if edge.kind == "back")
    lane = max(float(back_channel), float(WIRE_PITCH * back_count))
    return Analysis(tuple(edges), layer_of, layers, len(centers), lane,
                    bounds_of(centers, sizes))


def _names(edges: Sequence[EdgeInfo], limit: int = 10) -> str:
    shown = ", ".join(f"{edge.src}->{edge.dst}" for edge in edges[:limit])
    more = f" и ещё {len(edges) - limit}" if len(edges) > limit else ""
    return shown + more


def format_report(analysis: Analysis, problems: Any,
                  known: int | None, total: int | None,
                  duplicates: Sequence[str] = ()) -> str:
    """Текст directed-отчёта: что гарантировано, что проверять снимком.

    `problems` - метрики маршрутов по связям с известными портами или
    `None`, если их не удалось посчитать. Утверждение о чистом
    предсказании печатается только вместе с метриками: без них оно было
    бы обещанием без проверки.

    `duplicates` - имена блоков, встречающиеся на странице больше одного
    раза. Отчёт называет связи только именами, поэтому при повторах
    предупреждает: пара может относиться к любому из одноимённых блоков.
    """
    lines = ["", "Направленная раскладка (mode=directed):"]
    if not analysis.blocks:
        lines.append("Блоков для раскладки нет: расставлять нечего.")
        return "\n".join(lines)
    edges = analysis.edges
    forward = [edge for edge in edges if edge.kind == "forward"]
    long_edges = [edge for edge in edges if edge.kind == "long"]
    back = [edge for edge in edges if edge.kind == "back"]
    within = [edge for edge in edges if edge.kind == "within"]
    lines.append(
        f"Колонок: {analysis.layers}; связей: вперёд {len(forward)}, "
        f"длинных {len(long_edges)}, обратных {len(back)}, "
        f"внутриколоночных {len(within)}.")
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
            f"Обратный канал: {analysis.back_channel:g} px ниже блоков; "
            f"обратных связей: {len(back)}. Канал зарезервирован, маршрут "
            f"рисует среда.")
    left, top, _right, _bottom = analysis.bounds
    positive = left >= 0 and top >= 0
    lines.append(
        f"Границы блоков: левый {left:g}, верхний {top:g}; "
        + ("координаты положительные." if positive else
           "ВНИМАНИЕ: есть отрицательные координаты: блок может не "
           "рисоваться за листом."))
    if duplicates:
        shown = ", ".join(sorted(duplicates)[:10])
        more = (" и ещё " + str(len(duplicates) - 10)
                if len(duplicates) > 10 else "")
        lines.append(
            f"ВНИМАНИЕ: одноимённые блоки: {shown}{more}; связи названы "
            f"только именами, пара может относиться к любому из них.")
    if problems is None:
        lines.append(
            "Метрики маршрутов: не считались: нет читаемых портов для "
            "известных связей; форму линий проверяйте снимком "
            "(`save_screenshot`).")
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
            "Предсказание чисто у прямых связей без названных пересечений "
            "и попаданий; длинные, обратные и внутриколоночные проверяйте "
            "снимком (`save_screenshot`).")
    lines.append(
        "Провода не пересоздавались: `NormalizeWire` заполняет пустые "
        "маршруты, но не перестраивает заполненные. Петли и возвраты "
        "лечатся пересозданием линий, а не раскладкой.")
    return "\n".join(lines)
