"""COM-обвязка авторазмещения терминальных блоков (без реального COM)."""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError
from simintech_api.exceptions import PortError

from simintech_mcp import session
from simintech_mcp.specs import BlockSpec, ModelSpec, WireSpec
from simintech_mcp.tools import terminal_layout


class _FakeBlock:
    """Блок с геометрией, портами и записью set_center."""

    _next_id = 1

    def __init__(self, name, class_name, center=(0.0, 0.0),
                 size=(60.0, 40.0), in_ports=0, out_ports=0):
        self.id = _FakeBlock._next_id
        _FakeBlock._next_id += 1
        self._name = name
        self.class_name = class_name
        self.center = tuple(center)
        self.size = tuple(size)
        self.in_ports = in_ports
        self.out_ports = out_ports
        self.moved_to = []

    def _require_page(self):
        page = getattr(self, "page", None)
        if page is not None and _FakePage.current is not page:
            raise RuntimeError(
                f"блок {self._name} прочитан с чужой активной страницы")

    def get_name(self):
        self._require_page()
        return self._name

    def get_points(self):
        self._require_page()
        cx, cy = self.center
        return f"[({cx:g} , {cy:g}), ({cx + 16:g} , {cy:g})]"

    def get_size(self):
        self._require_page()
        return self.size

    def get_in_port_count(self):
        self._require_page()
        return self.in_ports

    def get_port_count(self):
        self._require_page()
        return self.in_ports + self.out_ports

    def get_out_port(self, index):
        self._require_page()
        if 0 <= index < self.out_ports:
            return object()
        raise PortError("нет выходного порта")

    def set_center(self, x, y):
        self._require_page()
        self.center = (x, y)
        self.moved_to.append((x, y))
        return self


class _FakeWire:
    def __init__(self):
        self.normalized = 0

    def normalize(self):
        self.normalized += 1
        return self


class _FakePage:
    current = None

    def __init__(self, blocks, wires=None, label="page", log=None):
        self._blocks = list(blocks)
        self._wires = list(wires or [])
        self.id = id(self)
        self.activations = 0
        self._label = label
        self._log = log
        for block in self._blocks:
            block.page = self

    def activate(self):
        _FakePage.current = self
        self.activations += 1
        if self._log is not None:
            self._log.append(self._label)
        return self

    def get_blocks(self):
        self.activate()
        return list(self._blocks)

    def get_wires(self):
        return list(self._wires)


class _FakeProject:
    def __init__(self, main_page, subpages=None):
        self._main = main_page
        self._subpages = dict(subpages or {})
        self.repaints = 0
        self.subpage_requests = []

    def get_main_page(self):
        return self._main

    def submodel_page(self, block_id):
        self.subpage_requests.append(block_id)
        if block_id not in self._subpages:
            raise RuntimeError(f"нет страницы субмодели {block_id}")
        return self._subpages[block_id]

    def repaint(self):
        self.repaints += 1
        return self


def _install(monkeypatch, project):
    monkeypatch.setattr(session, "_project", project)


def test_place_spec_terminals_moves_terminal_and_repaints(monkeypatch):
    main = _FakeBlock("main", "Субмодель", center=(0.0, 0.0),
                      size=(64.0, 64.0), in_ports=4, out_ports=8)
    terminal = _FakeBlock("in_0", "Порт входа", center=(0.0, 0.0),
                          size=(72.0, 16.0), out_ports=1)
    page = _FakePage([main, terminal])
    project = _FakeProject(page)
    _install(monkeypatch, project)

    spec = ModelSpec(
        blocks=[
            BlockSpec(name="main", type="Субмодель",
                      points=[(0.0, 0.0)]),
            BlockSpec(name="in_0", type="Порт входа"),
        ],
        wires=[WireSpec(src="in_0:out:0", dst="main:in:0")],
    )
    text = terminal_layout.place_spec_terminals(spec, include_top=True)

    assert terminal.center == pytest.approx((-84.0, -24.0))
    assert project.repaints == 1
    assert "in_0" in text
    assert "Терминальные блоки" in text


def test_place_spec_terminals_nested_subsystem(monkeypatch):
    sub_block = _FakeBlock("sub", "Субмодель", center=(0.0, 0.0),
                           size=(64.0, 32.0))
    top_page = _FakePage([sub_block])
    inner_main = _FakeBlock("g", "Усилитель", center=(100.0, 50.0),
                            size=(60.0, 40.0), in_ports=1, out_ports=1)
    inner_out = _FakeBlock("out_0", "Порт выхода",
                           center=(0.0, 0.0), size=(72.0, 16.0),
                           in_ports=1)
    inner_page = _FakePage([inner_main, inner_out])
    project = _FakeProject(top_page, {sub_block.id: inner_page})
    _install(monkeypatch, project)

    spec = ModelSpec(blocks=[
        BlockSpec(
            name="sub", type="Субмодель", points=[(0.0, 0.0)],
            subsystem=ModelSpec(
                blocks=[
                    BlockSpec(name="g", type="Усилитель",
                              points=[(100.0, 50.0)]),
                    BlockSpec(name="out_0", type="Порт выхода"),
                ],
                wires=[WireSpec(src="g:out:0", dst="out_0:in:0")],
            ),
        ),
    ])
    text = terminal_layout.place_spec_terminals(spec, include_top=True)

    assert inner_out.center == pytest.approx((182.0, 50.0))
    assert project.subpage_requests == [sub_block.id]
    assert project.repaints == 1
    assert "out_0" in text
    assert "субмодель" in text


def test_place_spec_terminals_missing_wire_raises(monkeypatch):
    main = _FakeBlock("main", "Константа", center=(0.0, 0.0))
    terminal = _FakeBlock("t", "Порт входа", out_ports=1)
    _install(monkeypatch, _FakeProject(_FakePage([main, terminal])))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Константа", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ])
    with pytest.raises(ToolError, match="нет провода"):
        terminal_layout.place_spec_terminals(spec, include_top=True)


def test_place_spec_terminals_missing_block_raises(monkeypatch):
    main = _FakeBlock("main", "Субмодель", in_ports=1, out_ports=1)
    page = _FakePage([main])
    _install(monkeypatch, _FakeProject(page))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])
    with pytest.raises(ToolError, match="не найден"):
        terminal_layout.place_spec_terminals(spec, include_top=True)


def test_place_spec_terminals_conflict_raises(monkeypatch):
    main = _FakeBlock("main", "Субмодель", center=(0.0, 0.0),
                      size=(64.0, 64.0), in_ports=4, out_ports=4)
    terminal = _FakeBlock("t", "Порт выхода", center=(0.0, 0.0),
                          size=(64.0, 16.0), in_ports=2)
    _install(monkeypatch, _FakeProject(_FakePage([main, terminal])))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт выхода"),
    ], wires=[
        WireSpec(src="main:out:0", dst="t:in:0"),
        WireSpec(src="main:out:1", dst="t:in:1"),
    ])
    with pytest.raises(ToolError, match="разные"):
        terminal_layout.place_spec_terminals(spec, include_top=True)


def test_place_spec_terminals_no_auto_returns_empty_without_project(
        monkeypatch):
    def fail():
        raise AssertionError("COM не должен вызываться")

    monkeypatch.setattr(session, "ensure_project", fail)
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа", points=[(10.0, 10.0)]),
    ])
    assert terminal_layout.place_spec_terminals(spec, include_top=True) == ""


def test_place_spec_terminals_include_top_false_skips_top(monkeypatch):
    top_main = _FakeBlock("main", "Субмодель", size=(64.0, 64.0),
                          in_ports=2, out_ports=2)
    top_term = _FakeBlock("t", "Порт входа", size=(72.0, 16.0),
                          out_ports=1)
    sub_block = _FakeBlock("sub", "Субмодель", size=(64.0, 32.0))
    log = []
    top_page = _FakePage([top_main, top_term, sub_block], label="main",
                         log=log)
    inner_main = _FakeBlock("g", "Усилитель", center=(100.0, 50.0),
                            size=(60.0, 40.0), in_ports=1, out_ports=1)
    inner_out = _FakeBlock("out_0", "Порт выхода", size=(72.0, 16.0),
                           in_ports=1)
    inner_page = _FakePage([inner_main, inner_out], label="sub", log=log)
    project = _FakeProject(top_page, {sub_block.id: inner_page})
    _install(monkeypatch, project)
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
        BlockSpec(
            name="sub", type="Субмодель",
            subsystem=ModelSpec(
                blocks=[
                    BlockSpec(name="g", type="Усилитель",
                              points=[(100.0, 50.0)]),
                    BlockSpec(name="out_0", type="Порт выхода"),
                ],
                wires=[WireSpec(src="g:out:0", dst="out_0:in:0")],
            ),
        ),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])

    terminal_layout.place_spec_terminals(spec, include_top=False)

    assert top_term.moved_to == [], "верхний терминал не должен двигаться"
    assert inner_out.center == pytest.approx((182.0, 50.0))
    assert log and log[-1] == "main", "главная страница должна остаться активной"


def test_place_spec_terminals_fails_atomically(monkeypatch):
    top_main = _FakeBlock("main", "Субмодель", size=(64.0, 64.0),
                          in_ports=2, out_ports=2)
    top_term = _FakeBlock("t", "Порт входа", size=(72.0, 16.0),
                          out_ports=1)
    sub_block = _FakeBlock("sub", "Субмодель", size=(64.0, 32.0))
    top_page = _FakePage([top_main, top_term, sub_block])
    inner_main = _FakeBlock("g", "Субмодель", size=(64.0, 64.0),
                            in_ports=4, out_ports=4)
    inner_out = _FakeBlock("out_0", "Порт выхода", size=(64.0, 16.0),
                           in_ports=2)
    inner_page = _FakePage([inner_main, inner_out])
    project = _FakeProject(top_page, {sub_block.id: inner_page})
    _install(monkeypatch, project)
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
        BlockSpec(
            name="sub", type="Субмодель",
            subsystem=ModelSpec(
                blocks=[
                    BlockSpec(name="g", type="Субмодель",
                              points=[(0.0, 0.0)]),
                    BlockSpec(name="out_0", type="Порт выхода"),
                ],
                wires=[
                    WireSpec(src="g:out:0", dst="out_0:in:0"),
                    WireSpec(src="g:out:1", dst="out_0:in:1"),
                ],
            ),
        ),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])

    with pytest.raises(ToolError, match="разные"):
        terminal_layout.place_spec_terminals(spec, include_top=True)
    assert top_term.moved_to == [], "до ошибки другого уровня ничего не сдвинуто"
    assert inner_out.moved_to == [], "вложенный терминал тоже не сдвинут"


def test_place_spec_terminals_reports_unreadable_points(monkeypatch):
    main = _FakeBlock("main", "Субмодель", in_ports=1, out_ports=1)
    term = _FakeBlock("t", "Порт входа", out_ports=1)

    def fail_points():
        raise RuntimeError("COM сбой")

    main.get_points = fail_points
    _install(monkeypatch, _FakeProject(_FakePage([main, term])))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])
    with pytest.raises(ToolError, match="Points"):
        terminal_layout.place_spec_terminals(spec, include_top=True)


def test_page_index_disambiguates_same_name_by_class(monkeypatch):
    to_mem = _FakeBlock("cell", "В память", in_ports=1)
    from_mem = _FakeBlock("cell", "Из памяти", out_ports=1)
    page = _FakePage([to_mem, from_mem])
    _install(monkeypatch, _FakeProject(page))
    index = terminal_layout._PageIndex(page)

    found_to, problem_to = index.find("cell", "В память")
    found_from, problem_from = index.find("cell", "Из памяти")
    bad, problem_bad = index.find("cell", "Порт входа")

    assert problem_to is None and found_to is to_mem
    assert problem_from is None and found_from is from_mem
    assert bad is None and problem_bad and "неоднозначен" in problem_bad


def test_page_index_rejects_single_block_other_class(monkeypatch):
    main = _FakeBlock("main", "Константа")
    page = _FakePage([main])
    _install(monkeypatch, _FakeProject(page))
    index = terminal_layout._PageIndex(page)

    block, problem = index.find("main", "Субмодель")

    assert block is None
    assert problem and "класс «Константа»" in problem


def test_place_spec_terminals_reports_wrong_actual_class(monkeypatch):
    main = _FakeBlock("main", "Константа")
    term = _FakeBlock("t", "Порт входа", out_ports=1)
    _install(monkeypatch, _FakeProject(_FakePage([main, term])))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])
    with pytest.raises(ToolError, match="класс"):
        terminal_layout.place_spec_terminals(spec, include_top=True)


def test_place_spec_terminals_apply_failure_has_own_prefix(monkeypatch):
    main = _FakeBlock("main", "Субмодель", in_ports=1, out_ports=1)
    term = _FakeBlock("t", "Порт входа", out_ports=1)

    def fail_center(x, y):
        raise RuntimeError("COM сбой записи")

    term.set_center = fail_center
    _install(monkeypatch, _FakeProject(_FakePage([main, term])))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])
    with pytest.raises(ToolError,
                       match="Применение координат терминалов"):
        terminal_layout.place_spec_terminals(spec, include_top=True)


def test_place_spec_terminals_normalizes_wires(monkeypatch):
    wire = _FakeWire()
    main = _FakeBlock("main", "Субмодель", in_ports=1, out_ports=1)
    term = _FakeBlock("t", "Порт входа", out_ports=1)
    page = _FakePage([main, term], wires=[wire])
    _install(monkeypatch, _FakeProject(page))
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])
    terminal_layout.place_spec_terminals(spec, include_top=True)
    assert wire.normalized >= 1


def test_place_spec_terminals_moves_top_and_nested_with_include_top(
        monkeypatch):
    top_main = _FakeBlock("main", "Субмодель", size=(64.0, 64.0),
                          in_ports=2, out_ports=2)
    top_term = _FakeBlock("t", "Порт входа", size=(72.0, 16.0),
                          out_ports=1)
    sub_block = _FakeBlock("sub", "Субмодель", size=(64.0, 32.0))
    log = []
    top_page = _FakePage([top_main, top_term, sub_block], label="main",
                         log=log)
    inner_main = _FakeBlock("g", "Усилитель", center=(100.0, 50.0),
                            size=(60.0, 40.0), in_ports=1, out_ports=1)
    inner_out = _FakeBlock("out_0", "Порт выхода", size=(72.0, 16.0),
                           in_ports=1)
    inner_page = _FakePage([inner_main, inner_out], label="sub", log=log)
    project = _FakeProject(top_page, {sub_block.id: inner_page})
    _install(monkeypatch, project)
    spec = ModelSpec(blocks=[
        BlockSpec(name="main", type="Субмодель", points=[(0.0, 0.0)]),
        BlockSpec(name="t", type="Порт входа"),
        BlockSpec(
            name="sub", type="Субмодель",
            subsystem=ModelSpec(
                blocks=[
                    BlockSpec(name="g", type="Усилитель",
                              points=[(100.0, 50.0)]),
                    BlockSpec(name="out_0", type="Порт выхода"),
                ],
                wires=[WireSpec(src="g:out:0", dst="out_0:in:0")],
            ),
        ),
    ], wires=[WireSpec(src="t:out:0", dst="main:in:0")])

    terminal_layout.place_spec_terminals(
        spec, include_top=True, active_paths={(), ("sub",)})

    assert top_term.center == pytest.approx((-84.0, -16.0))
    assert inner_out.center == pytest.approx((182.0, 50.0))
    assert log and log[-1] == "main"
