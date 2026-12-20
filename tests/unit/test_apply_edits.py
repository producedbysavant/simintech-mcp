"""Инструмент apply_edits: JSON-список правок, пачки, readback и отказы."""

from __future__ import annotations

import importlib
import json
import re
from typing import Any, Callable, Optional

import pytest
from simintech_api.script_probe import OUTCOME_OK, ContourOutcome

from simintech_mcp import contour_plan, runtime, session
from simintech_mcp.server import mcp
from simintech_mcp.tools.block_script import normalize_script

from _support import _error, _text


@pytest.fixture(scope="module", autouse=True)
def _apply_module():
    """Импортировать модуль инструмента; регистрация живет в tools/__init__."""
    module = importlib.import_module("simintech_mcp.tools.apply_edits")
    yield module


class _Block:
    def __init__(self, name: str, block_id: int, props: Optional[dict] = None,
                 *, center: tuple[float, float] = (0.0, 0.0),
                 ports: int = 0) -> None:
        self._name = name
        self.id = block_id
        self.props = dict(props or {})
        self.center = center
        self.ports = ports

    def get_name(self) -> str:
        return self._name

    def get_property(self, name: str) -> Any:
        return self.props[name]


class _Page:
    def __init__(self, blocks: list[_Block]) -> None:
        self.blocks = {block.get_name(): block for block in blocks}

    def activate(self) -> None:
        pass

    def find_block(self, name: str):
        return self.blocks.get(name)

    def get_blocks(self) -> list[_Block]:
        return list(self.blocks.values())

    def rename(self, old: str, new: str) -> None:
        block = self.blocks.pop(old)
        block._name = new
        self.blocks[new] = block


class _Simulation:
    def __init__(self, state: int) -> None:
        self.state = state

    def get_state(self) -> int:
        return self.state


class _Project:
    def __init__(self, page: _Page, state: int = 0) -> None:
        self.id = 7
        self._page = page
        self._simulation = _Simulation(state)

    def get_main_page(self) -> _Page:
        return self._page

    def simulation(self) -> _Simulation:
        return self._simulation


class _Client:
    def get_process_id(self) -> int:
        return 4242


def _eval_literal(expr: str) -> str:
    parts = [part.strip() for part in expr.split(" + ")]
    out: list[str] = []
    for part in parts:
        if part.startswith('"') and part.endswith('"'):
            out.append(part[1:-1])
        elif part == "chr(34)":
            out.append('"')
        elif part == "chr(13)":
            out.append("\r")
        elif part == "chr(10)":
            out.append("\n")
        else:
            raise AssertionError(f"не разобрали литерал: {part!r}")
    return "".join(out)


def _number(text: str) -> int | float:
    text = text.strip()
    try:
        return int(text)
    except ValueError:
        return float(text)


def _install(monkeypatch, page: _Page, *, state: int = 0,
             reject: Optional[Callable[[int, str, str], bool]] = None
             ) -> list[str]:
    """Подменить мост контура интерпретатором сгенерированного тела.

    Возвращает список тел в порядке вызовов. Интерпретатор применяет
    операции к фейковой странице и пишет readback теми же маркерами, что и
    среда.
    """
    monkeypatch.setattr(session, "_client", _Client())
    monkeypatch.setattr(session, "_project", _Project(page, state))
    calls: list[str] = []

    def by_id(block_id: int) -> Optional[_Block]:
        return next((block for block in page.blocks.values()
                     if block.id == block_id), None)

    def fake(body: str, *, failed: str):
        calls.append(body)
        token_match = re.search(r'tk = "([A-Za-z0-9]+)\|"', body)
        assert token_match, "тело без метки токена"
        token = token_match.group(1)
        lines: list[str] = []
        block: Optional[_Block] = None
        cur_name = ""
        text_source: Optional[tuple[str, int, str]] = None
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith("tk = ") or not stripped:
                continue
            match = re.match(r"b = (\d+);", stripped)
            if match:
                block = by_id(int(match.group(1)))
                continue
            if block is None:
                continue
            match = re.match(r'cur = getpropasstring\(b, "Name"\);', stripped)
            if match:
                cur_name = block.get_name()
                continue
            match = re.match(
                r'if cur = (.+?) then setpropasstring\(b, "Name", '
                r'(.+?)\);', stripped)
            if match:
                old = _eval_literal(match.group(1))
                new = _eval_literal(match.group(2))
                allow = reject(block.id, old, new) if reject is not None \
                    else True
                if cur_name == old and allow:
                    page.rename(block.get_name(), new)
                continue
            match = re.match(
                r'setprop\(b, "([^"]+)", ([^)]+)\);', stripped)
            if match:
                block.props[match.group(1)] = _number(match.group(2))
                continue
            match = re.match(
                r'setpropformula\(b, "([^"]+)", (.+)\);', stripped)
            if match:
                block.props[match.group(1)] = _eval_literal(match.group(2))
                text_source = ("formula", block.id, match.group(1))
                continue
            match = re.match(
                r'setpropasstring\(b, "([^"]+)", (.+)\);', stripped)
            if match:
                block.props[match.group(1)] = normalize_script(
                    _eval_literal(match.group(2)))
                text_source = ("string", block.id, match.group(1))
                continue
            match = re.match(
                r'setobjpoint\(b, 1, \(([^,]+), ([^)]+)\)\);', stripped)
            if match:
                block.center = (_number(match.group(1)),
                                _number(match.group(2)))
                continue
            if stripped == "initobject(b);":
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|B\|" \+ cur\);', stripped)
            if match:
                lines.append(f"{token}|{match.group(1)}|B|{cur_name}")
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|A\|" \+ '
                r'getpropasstring\(b, "Name"\)\);', stripped)
            if match:
                lines.append(f"{token}|{match.group(1)}|A|"
                             f"{block.get_name()}")
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|V"\);', stripped)
            if match:
                index = match.group(1)
                lines.append(f"{token}|{index}|V")
                if text_source is not None:
                    kind, block_id, prop = text_source
                    target = by_id(block_id)
                    value = str(target.get_property(prop)) \
                        if target is not None else ""
                    if kind == "string":
                        value = value.replace("\r\n", "\n")
                    lines.extend(value.split("\n"))
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|E"\);', stripped)
            if match:
                lines.append(f"{token}|{match.group(1)}|E")
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|Y\|" \+ '
                r'getpropasstring\(b, "([^"]+)"\)\);', stripped)
            if match:
                value = block.get_property(match.group(2))
                lines.append(f"{token}|{match.group(1)}|Y|{value}")
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|Y\|" \+ '
                r'inttostr\(getblockportcount\(b\)\)\);', stripped)
            if match:
                lines.append(f"{token}|{match.group(1)}|Y|{block.ports}")
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|P\|" .*', stripped)
            if match:
                x, y = block.center
                lines.append(
                    f"{token}|{match.group(1)}|P|{x:g},{y:g}")
                continue
            match = re.match(
                r'writelnutf8\(fid, tk \+ "(\d+)\|Y\|OK"\);', stripped)
            if match:
                lines.append(f"{token}|{match.group(1)}|Y|OK")
                continue
        return ContourOutcome(OUTCOME_OK, lines), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    return calls


@pytest.mark.anyio
async def test_apply_edits_batches_operations_in_one_contour(monkeypatch):
    page = _Page([
        _Block("kx_0", 3, {"a": "0"}),
        _Block("Port_0", 5, {"PortNames": "old\r\n"}, ports=1),
    ])
    calls = _install(monkeypatch, page)
    edits = [
        {"op": "set_prop", "block": "kx_0", "name": "a", "value": 5},
        {"op": "set_formula", "block": "3", "name": "a", "value": "10"},
        {"op": "set_as_string", "block": "Port_0", "name": "PortNames",
         "value": "in\nout\n"},
        {"op": "set_position", "block": "kx_0", "x": 100, "y": 50},
        {"op": "resolve_block", "block": "kx_0"},
        {"op": "init_object", "block": "Port_0"},
    ]

    text = _text(await mcp.call_tool(
        "apply_edits", {"edits": json.dumps(edits)}))

    assert len(calls) == 1
    assert "Пачек контура: 1" in text
    assert "модельное время" in text
    assert "применены" in text
    assert page.find_block("kx_0").props["a"] == 5
    assert page.find_block("Port_0").props["PortNames"] == "in\r\nout\r\n"
    assert page.find_block("kx_0").center == (100.0, 50.0)


@pytest.mark.anyio
async def test_apply_edits_chunks_by_script_budget(monkeypatch):
    page = _Page([_Block("kx_0", 3, {})])
    calls = _install(monkeypatch, page)
    edits = [
        {"op": "set_as_string", "block": "kx_0", "name": f"P{index}",
         "value": "x" * 2000}
        for index in range(3)
    ]

    text = _text(await mcp.call_tool(
        "apply_edits", {"edits": json.dumps(edits)}))

    assert len(calls) >= 2
    assert f"Пачек контура: {len(calls)}" in text
    for index in range(3):
        assert len(page.find_block("kx_0").props[f"P{index}"]) == 2000


@pytest.mark.anyio
async def test_apply_edits_renames_swap_in_staged_batches(monkeypatch):
    page = _Page([_Block("a", 1), _Block("b", 2)])
    calls = _install(monkeypatch, page)
    edits = [
        {"op": "rename", "block": "a", "new_name": "b"},
        {"op": "rename", "block": "b", "new_name": "a"},
    ]

    text = _text(await mcp.call_tool(
        "apply_edits", {"edits": json.dumps(edits)}))

    assert len(calls) == 1
    assert page.find_block("a").id == 2
    assert page.find_block("b").id == 1
    assert "rename" in text


@pytest.mark.anyio
async def test_apply_edits_refuses_missing_block_before_contour(monkeypatch):
    page = _Page([_Block("kx_0", 3, {"a": "0"})])
    calls = _install(monkeypatch, page)
    edits = [{"op": "set_prop", "block": "nope", "name": "a", "value": 1}]

    text = await _error("apply_edits", {"edits": json.dumps(edits)})

    assert "не найдены" in text
    assert calls == []
    assert page.find_block("kx_0").props["a"] == "0"


@pytest.mark.anyio
async def test_apply_edits_reports_failed_readback(monkeypatch):
    page = _Page([_Block("a", 1)])
    calls = _install(monkeypatch, page,
                     reject=lambda _id, _old, new: new != "b")
    edits = [{"op": "rename", "block": "a", "new_name": "b"}]

    text = await _error("apply_edits", {"edits": json.dumps(edits)})

    assert len(calls) == 1
    assert "не полностью" in text
    assert "ОШИБКА" in text
    assert page.find_block("a") is not None


@pytest.mark.anyio
async def test_apply_edits_refuses_when_project_running(monkeypatch):
    page = _Page([_Block("kx_0", 3, {"a": "0"})])
    calls = _install(monkeypatch, page, state=3)
    edits = [{"op": "set_prop", "block": "kx_0", "name": "a", "value": 1}]

    text = await _error("apply_edits", {"edits": json.dumps(edits)})

    assert "не в остановленном состоянии" in text
    assert calls == []


@pytest.mark.anyio
async def test_apply_edits_validates_json_and_ops(monkeypatch):
    page = _Page([_Block("kx_0", 3, {"a": "0"})])
    _install(monkeypatch, page)

    assert "JSON" in await _error("apply_edits", {"edits": "{"})
    assert "неизвестная операция" in await _error(
        "apply_edits", {"edits": json.dumps([{"op": "nope"}])})
    assert "блоки не найдены" in await _error(
        "apply_edits", {"edits": json.dumps([
            {"op": "rename", "block": "a", "new_name": "b"}])})


@pytest.mark.anyio
async def test_apply_edits_tool_contract(_apply_module):
    tool = await mcp.get_tool("apply_edits")

    assert tool is not None
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert getattr(tool.fn, runtime.MUTATES_PROJECT_MARK, False)


@pytest.mark.anyio
async def test_apply_edits_rename_refuses_occupied_name(monkeypatch):
    """Новое имя, занятое вне карты, отвергается до контура."""
    page = _Page([_Block("a", 1), _Block("b", 2)])
    calls = _install(monkeypatch, page)
    edits = [{"op": "rename", "block": "a", "new_name": "b"}]

    text = await _error("apply_edits", {"edits": json.dumps(edits)})

    assert "уже занято" in text
    assert "id=2" in text
    assert calls == []


@pytest.mark.anyio
async def test_apply_edits_prefers_name_over_numeric_id(monkeypatch):
    """Блок с числовым именем адресуется по имени, а не по совпавшему id."""
    named_five = _Block("5", 99, {"a": "0"})
    by_id = _Block("other", 5, {"a": "0"})
    page = _Page([named_five, by_id])
    calls = _install(monkeypatch, page)
    edits = [{"op": "set_prop", "block": "5", "name": "a", "value": 7}]

    text = _text(await mcp.call_tool(
        "apply_edits", {"edits": json.dumps(edits)}))

    assert "применены" in text
    assert len(calls) == 1
    assert named_five.props["a"] == 7
    assert by_id.props["a"] == "0"


@pytest.mark.anyio
async def test_apply_edits_scan_ignores_stale_shared_cache(monkeypatch):
    """Планирование правок строит свежий индекс и не зависит от кэша."""
    from simintech_mcp import page_index

    page = _Page([_Block("old", 1, {"a": "0"})])
    calls = _install(monkeypatch, page)
    page_index.for_page(page)
    page.rename("old", "new")
    edits = [{"op": "set_prop", "block": "new", "name": "a", "value": 4}]

    text = _text(await mcp.call_tool(
        "apply_edits", {"edits": json.dumps(edits)}))

    assert "применены" in text
    assert len(calls) == 1
    assert page.find_block("new").props["a"] == 4
