"""Чистая геометрия терминальных блоков и планировщик привязки."""

from __future__ import annotations

import pytest

from simintech_mcp.port_layout import (
    BlockGeometry,
    plan_terminals,
    port_offset,
    port_y,
    spec_levels,
    validate_auto_terminals,
)
from simintech_mcp.rules import (
    TERMINAL_CLASSES,
    TERMINAL_GAP,
    TERMINAL_Y_TOLERANCE,
)
from simintech_mcp.specs import BlockSpec, ModelSpec, WireSpec


def _geom(key, class_name, center=(0.0, 0.0), size=(64.0, 32.0),
          in_ports=0, out_ports=0):
    return BlockGeometry(
        key=key, class_name=class_name, center=center, size=size,
        in_ports=in_ports, out_ports=out_ports)


def test_terminal_classes_and_gap_constants():
    assert "Порт входа" in TERMINAL_CLASSES
    assert "В память" in TERMINAL_CLASSES
    assert "Чтение из списка сигналов" in TERMINAL_CLASSES
    assert "ВМ - СИТ - Запись данных" in TERMINAL_CLASSES
    assert TERMINAL_GAP == 16.0
    assert TERMINAL_Y_TOLERANCE == 0.5


def test_port_positions_match_grid_formula():
    assert port_offset(64.0, 0, 4) == pytest.approx(-24.0)
    assert port_offset(64.0, 1, 4) == pytest.approx(-8.0)
    assert port_offset(64.0, 2, 4) == pytest.approx(8.0)
    assert port_offset(64.0, 3, 4) == pytest.approx(24.0)
    for k in range(4):
        expected = -32.0 + 8.0 + k * 16.0
        assert port_y(0.0, 64.0, k, 4) == pytest.approx(expected)


def test_left_terminal_aligns_to_input_port():
    main = _geom("m", "Субмодель", center=(100.0, 50.0),
                 size=(64.0, 64.0), in_ports=4, out_ports=8)
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(72.0, 16.0), out_ports=1)
    plan = plan_terminals(
        {"m": main, "t": term},
        [("t", 0, "m", 2)],
        ["t"],
    )
    assert not plan.issues
    move = plan.placements[0]
    assert move.side == "left"
    assert move.main == "m"
    assert move.x == pytest.approx(100.0 - 32.0 - 16.0 - 36.0)
    assert move.y == pytest.approx(50.0 + 8.0)


def test_right_terminal_aligns_to_output_port():
    main = _geom("m", "Усилитель", center=(0.0, 0.0),
                 size=(60.0, 40.0), in_ports=1, out_ports=2)
    term = _geom("t", "В память", center=(0.0, 0.0),
                 size=(80.0, 16.0), in_ports=1)
    plan = plan_terminals(
        {"m": main, "t": term},
        [("m", 1, "t", 0)],
        ["t"],
    )
    assert not plan.issues
    move = plan.placements[0]
    assert move.side == "right"
    assert move.x == pytest.approx(30.0 + 16.0 + 40.0)
    assert move.y == pytest.approx(10.0)


def test_multiport_terminal_aligned_by_connected_port():
    main = _geom("m", "Субмодель", center=(0.0, 0.0),
                 size=(64.0, 64.0), in_ports=4, out_ports=4)
    term = _geom("t", "Запись в список сигналов", center=(50.0, 50.0),
                 size=(96.0, 32.0), in_ports=2)
    # main:out:2 = +8; t:in:1 при H=32, N=2 = +8 => центр = 0.
    plan = plan_terminals(
        {"m": main, "t": term},
        [("m", 2, "t", 1)],
        ["t"],
    )
    assert not plan.issues
    move = plan.placements[0]
    assert move.side == "right"
    assert move.x == pytest.approx(32.0 + 16.0 + 48.0)
    assert move.y == pytest.approx(0.0)


def test_consistent_multiport_wires_give_one_center():
    main = _geom("m", "Субмодель", center=(0.0, 0.0),
                 size=(64.0, 64.0), in_ports=4, out_ports=4)
    term = _geom("t", "Порт выхода", center=(0.0, 0.0),
                 size=(64.0, 32.0), in_ports=2)
    # main:out:0 (-24) -> term:in:0 (-8): центр терминала -24 - (-8) = -16.
    # main:out:1 (-8) -> term:in:1 (+8): центр терминала -8 - 8 = -16.
    plan = plan_terminals(
        {"m": main, "t": term},
        [("m", 0, "t", 0), ("m", 1, "t", 1)],
        ["t"],
    )
    assert not plan.issues
    assert plan.placements[0].y == pytest.approx(-16.0)


def test_conflicting_multiport_wires_report_conflict():
    main = _geom("m", "Субмодель", center=(0.0, 0.0),
                 size=(64.0, 64.0), in_ports=4, out_ports=4)
    term = _geom("t", "Порт выхода", center=(0.0, 0.0),
                 size=(64.0, 16.0), in_ports=2)
    # Шаг портов main 16 px, терминала 8 px: одним центром не совместить.
    plan = plan_terminals(
        {"m": main, "t": term},
        [("m", 0, "t", 0), ("m", 1, "t", 1)],
        ["t"],
    )
    assert plan.placements == ()
    assert [issue.code for issue in plan.issues] == ["conflict"]


def test_multiple_main_blocks_report_issue():
    m1 = _geom("m1", "Усилитель", center=(0.0, 0.0),
               size=(60.0, 40.0), in_ports=1, out_ports=1)
    m2 = _geom("m2", "Усилитель", center=(0.0, 0.0),
               size=(60.0, 40.0), in_ports=1, out_ports=1)
    term = _geom("t", "Чтение из списка сигналов", center=(0.0, 0.0),
                 size=(96.0, 32.0), out_ports=2)
    plan = plan_terminals(
        {"m1": m1, "m2": m2, "t": term},
        [("t", 0, "m1", 0), ("t", 1, "m2", 0)],
        ["t"],
    )
    assert plan.placements == ()
    assert [issue.code for issue in plan.issues] == ["multiple_mains"]


def test_missing_wire_reports_no_main():
    main = _geom("m", "Усилитель", center=(100.0, 100.0),
                 size=(60.0, 40.0), in_ports=1, out_ports=1)
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(64.0, 16.0), out_ports=1)
    plan = plan_terminals({"m": main, "t": term}, [], ["t"])
    assert plan.placements == ()
    assert plan.issues[0].code == "no_main"


def test_mixed_direction_reports_issue():
    main = _geom("m", "Субмодель", center=(0.0, 0.0),
                 size=(64.0, 64.0), in_ports=2, out_ports=2)
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(64.0, 32.0), in_ports=1, out_ports=1)
    plan = plan_terminals(
        {"m": main, "t": term},
        [("t", 0, "m", 0), ("m", 0, "t", 0)],
        ["t"],
    )
    assert plan.placements == ()
    assert [issue.code for issue in plan.issues] == ["mixed_direction"]


def test_bad_port_index_reports_bad_port_without_division():
    main = _geom("m", "Субмодель", center=(0.0, 0.0),
                 size=(64.0, 64.0), in_ports=0)
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(64.0, 16.0), out_ports=1)
    plan = plan_terminals({"m": main, "t": term},
                          [("t", 0, "m", 0)], ["t"])
    assert plan.issues[0].code == "bad_port"


def test_unknown_geometry_is_reported():
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(64.0, 16.0), out_ports=1)
    plan = plan_terminals({"t": term}, [("t", 0, "missing", 0)], ["t"])
    assert plan.issues[0].code == "missing_geometry"


def test_terminal_not_in_keys_is_not_moved():
    main = _geom("m", "Субмодель", center=(0.0, 0.0),
                 size=(64.0, 64.0), in_ports=2, out_ports=2)
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(64.0, 16.0), out_ports=1)
    plan = plan_terminals({"m": main, "t": term},
                          [("t", 0, "m", 0)], [])
    assert plan.placements == () and plan.issues == ()


def test_spec_levels_walks_nested_subsystem():
    spec = ModelSpec(blocks=[
        BlockSpec(name="Main", type="Субмодель", points=[(0.0, 0.0)],
                  subsystem=ModelSpec(
                      blocks=[
                          BlockSpec(name="T", type="Порт входа"),
                          BlockSpec(name="G", type="Усилитель",
                                    points=[(100.0, 0.0)]),
                      ],
                      wires=[WireSpec(src="T:out:0", dst="G:in:0")],
                  )),
    ])
    levels = spec_levels(spec)
    assert [level.path for level in levels] == [(), ("main",)]
    nested = levels[1]
    assert nested.blocks["t"].class_name == "Порт входа"
    assert nested.blocks["t"].points_given is False
    assert nested.wires == (("t", 0, "g", 0),)


def test_validate_auto_terminals_requires_main_wire():
    spec = ModelSpec(blocks=[
        BlockSpec(name="m", type="Константа", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[])
    problems = validate_auto_terminals(spec, include_top=True)
    assert problems and "t" in problems[0]


def test_validate_auto_terminals_accepts_terminal_with_main_wire():
    spec = ModelSpec(blocks=[
        BlockSpec(name="m", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="m:in:0")])
    assert validate_auto_terminals(spec, include_top=True) == []


def test_validate_auto_terminals_ignores_explicit_terminal():
    spec = ModelSpec(blocks=[
        BlockSpec(name="m", type="Константа", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа", points=[(10.0, 10.0)]),
    ], wires=[])
    assert validate_auto_terminals(spec, include_top=True) == []


def test_validate_auto_terminals_skips_top_when_excluded():
    spec = ModelSpec(blocks=[
        BlockSpec(name="m", type="Константа"),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[])
    assert validate_auto_terminals(spec, include_top=False) == []


def test_validate_auto_terminals_rejects_terminal_peer():
    """Терминал с явными points не становится «главным блоком» для авто."""
    spec = ModelSpec(blocks=[
        BlockSpec(name="p", type="Порт выхода", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="p:in:0")])
    problems = validate_auto_terminals(spec, include_top=True)
    assert problems and "t" in problems[0]


def test_validate_auto_terminals_reports_multiple_mains():
    spec = ModelSpec(blocks=[
        BlockSpec(name="m1", type="Усилитель", points=[(0.0, 0.0)]),
        BlockSpec(name="m2", type="Усилитель", points=[(100.0, 0.0)]),
        BlockSpec(name="t", type="Чтение из списка сигналов"),
    ], wires=[
        WireSpec(src="t:out:0", dst="m1:in:0"),
        WireSpec(src="t:out:1", dst="m2:in:0"),
    ])
    problems = validate_auto_terminals(spec, include_top=True)
    assert problems and "несколькими" in problems[0]


def test_validate_auto_terminals_reports_mixed_direction():
    spec = ModelSpec(blocks=[
        BlockSpec(name="m", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[
        WireSpec(src="t:out:0", dst="m:in:0"),
        WireSpec(src="m:out:0", dst="t:in:0"),
    ])
    problems = validate_auto_terminals(spec, include_top=True)
    assert problems and "источник" in problems[0]


def test_validate_auto_terminals_checks_nested_level():
    spec = ModelSpec(blocks=[
        BlockSpec(name="sub", type="Субмодель", subsystem=ModelSpec(
            blocks=[
                BlockSpec(name="m", type="Усилитель"),
                BlockSpec(name="t", type="Порт входа"),
            ],
            wires=[],
        )),
    ])
    problems = validate_auto_terminals(spec, include_top=False)
    assert problems and "субмодель" in problems[0]


def test_plan_ignores_terminal_terminal_wire_for_linked_terminal():
    main = _geom("m", "Усилитель", center=(0.0, 0.0),
                 size=(60.0, 40.0), in_ports=1, out_ports=1)
    term = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(72.0, 16.0), out_ports=1)
    other = _geom("e", "Порт выхода", center=(0.0, 0.0),
                  size=(72.0, 16.0), in_ports=1)
    plan = plan_terminals(
        {"m": main, "t": term, "e": other},
        [("t", 0, "m", 0), ("e", 0, "t", 0)],
        ["t", "e"], move_keys=["t"],
    )
    assert not plan.issues
    assert plan.placements and plan.placements[0].key == "t"


def test_plan_does_not_move_explicit_terminal():
    main = _geom("m", "Усилитель", center=(100.0, 100.0),
                 size=(60.0, 40.0), in_ports=1, out_ports=1)
    auto = _geom("t", "Порт входа", center=(0.0, 0.0),
                 size=(72.0, 16.0), out_ports=1)
    explicit = _geom("p", "Порт выхода", center=(500.0, 500.0),
                     size=(72.0, 16.0), in_ports=1)
    plan = plan_terminals(
        {"m": main, "t": auto, "p": explicit},
        [("t", 0, "m", 0), ("p", 0, "m", 0)],
        ["t", "p"], move_keys=["t"],
    )
    assert [p.key for p in plan.placements] == ["t"]


def test_validate_auto_terminals_respects_active_paths():
    spec = ModelSpec(blocks=[
        BlockSpec(name="sub", type="Субмодель", subsystem=ModelSpec(
            blocks=[BlockSpec(name="t", type="Порт входа")],
            wires=[],
        )),
    ])
    assert validate_auto_terminals(spec, active_paths=set()) == []
    problems = validate_auto_terminals(spec, active_paths={("sub",)})
    assert problems and "субмодель" in problems[0]


def test_port_offset_rejects_zero_count_and_bad_index():
    with pytest.raises(ValueError):
        port_offset(64.0, 0, 0)
    with pytest.raises(ValueError):
        port_offset(64.0, 4, 4)
    with pytest.raises(ValueError):
        port_offset(64.0, -1, 2)
