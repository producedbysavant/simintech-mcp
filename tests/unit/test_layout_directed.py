"""Направленная раскладка: классификация рёбер, границы и отчёт."""

from __future__ import annotations

from simintech_mcp.tools import layout_directed


def _sample():
    centers = {
        "a": (100.0, 100.0),
        "e": (100.0, 300.0),
        "b": (300.0, 100.0),
        "c": (500.0, 100.0),
        "d": (700.0, 100.0),
    }
    sizes = {name: (40.0, 20.0) for name in centers}
    links = [
        ("a", "b"),
        ("b", "c"),
        ("c", "d"),
        ("d", "b"),
        ("a", "d"),
        ("a", "e"),
    ]
    return centers, sizes, links


def test_layers_group_same_x():
    centers, _sizes, _pairs = _sample()
    layer_of, layers = layout_directed.layer_indices(centers)
    assert layers == 4
    assert layer_of["a"] == layer_of["e"] == 0
    assert layer_of["b"] == 1
    assert layer_of["d"] == 3


def test_analyze_classifies_edges():
    centers, sizes, links = _sample()
    analysis = layout_directed.analyze(
        centers, sizes, links, {}, back_channel=0.0)
    kinds = [(edge.src, edge.dst, edge.kind) for edge in analysis.edges]
    assert ("a", "b", "forward") in kinds
    assert ("a", "d", "long") in kinds
    assert ("d", "b", "back") in kinds
    assert ("a", "e", "within") in kinds
    assert analysis.layers == 4
    assert analysis.blocks == 5
    assert analysis.back_channel == 8.0
    assert analysis.bounds == (80.0, 90.0, 720.0, 310.0)


def test_report_names_long_back_bounds_and_no_recreate():
    centers, sizes, links = _sample()
    analysis = layout_directed.analyze(
        centers, sizes, links, {}, back_channel=16.0)
    text = layout_directed.format_report(analysis, None, None, None)
    assert "Направленная раскладка" in text
    assert "вперёд 3, длинных 1, обратных 1, внутриколоночных 1" in text
    assert "a->d" in text
    assert "Обратный канал: 16 px" in text
    assert "координаты положительные" in text
    assert "Провода не пересоздавались" in text
    assert "не считались" in text
    assert chr(0x2014) not in text


def test_report_without_metrics_makes_no_clean_claim():
    """Без метрик отчёт не обещает чистое предсказание.

    Строка «Предсказание чисто…» без посчитанных метрик была обещанием без
    проверки: её место только рядом с числами.
    """
    centers, sizes, links = _sample()
    analysis = layout_directed.analyze(
        centers, sizes, links, {}, back_channel=0.0)

    text = layout_directed.format_report(analysis, None, None, None)

    assert "Предсказание чисто" not in text
    assert "проверяйте снимком" in text


def test_report_counts_problems():
    centers, sizes, links = _sample()
    analysis = layout_directed.analyze(
        centers, sizes, links, {}, back_channel=0.0)

    class _Problems:
        crossings = [1]
        coincident = []
        block_hits = [1, 2]
        port_order = []
        channel_overflow = [1]
        unchecked = [1, 2, 3]

    text = layout_directed.format_report(analysis, _Problems(), 6, 9)
    assert "пересечений 1" in text
    assert "в чужом габарите 2" in text
    assert "канал теснее разреза 1" in text
    assert "вне предсказания 3" in text
    assert "6; линий на странице 9" in text
    assert "Предсказание чисто" in text


def test_report_warns_about_duplicate_names():
    """Одноимённые блоки: отчёт предупреждает, а не выбирает первый молча."""
    centers, sizes, links = _sample()
    analysis = layout_directed.analyze(
        centers, sizes, links, {}, back_channel=0.0)

    text = layout_directed.format_report(analysis, None, None, None,
                                         duplicates=["a", "b"])

    assert "одноимённые блоки" in text
    assert "a, b" in text


def test_report_on_empty_page_says_nothing_to_place():
    """Пустая страница: отчёт не рисует нулевые границы как факт."""
    analysis = layout_directed.analyze({}, {}, [], {}, back_channel=0.0)

    text = layout_directed.format_report(analysis, None, None, None)

    assert "Блоков для раскладки нет" in text
    assert "Границы блоков" not in text
