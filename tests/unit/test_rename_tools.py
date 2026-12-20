"""Переименование блоков: карта, временные имена, пачки и откат.

Мост подделывается на уровне `contour_plan.run_metadata`: настоящий требует
Windows и живого `mmain.exe`. Проверяется контракт инструмента и пакетного
тела: какие имена он принимает, в каком порядке меняет, сколько контуров
уходит на 31 блок и что делает при сбое посередине.
"""

from __future__ import annotations

import re
from typing import Callable, Optional

import pytest
from fastmcp.exceptions import ToolError
from simintech_api.script_probe import OUTCOME_OK, ContourOutcome

from simintech_mcp import contour_plan, session
from simintech_mcp.server import mcp
from simintech_mcp.tools import rename

from _support import _error, _text


class _Block:
    def __init__(self, name: str, block_id: int) -> None:
        self._name = name
        self.id = block_id

    def get_name(self) -> str:
        return self._name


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
    def get_state(self) -> int:
        return 0


class _Project:
    def __init__(self, page: _Page) -> None:
        self.id = 7
        self._page = page

    def get_main_page(self) -> _Page:
        return self._page

    def simulation(self) -> _Simulation:
        return _Simulation()


class _Client:
    def get_process_id(self) -> int:
        return 4242


def _install(monkeypatch, page: _Page) -> None:
    monkeypatch.setattr(session, "_client", _Client())
    monkeypatch.setattr(session, "_project", _Project(page))


def _eval_literal(expr: str) -> str:
    """Разобрать литерал, собранный `runtime_literal` (имена в тестах просты)."""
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
        elif part.startswith("(") and part.endswith(")"):
            # `runtime_literal` склеивает перевод строки скобками:
            # `(chr(13) + chr(10))` не появляется, но запас на будущее нужен.
            out.append(_eval_literal(part[1:-1]))
        else:
            raise AssertionError(f"не разобрали литерал: {part!r}")
    return "".join(out)


def _scalar_literal(text: str) -> str:
    return '"' + text + '"'


def _fake_metadata(
        monkeypatch, page: _Page,
        *,
        apply_write: Optional[Callable[[int, str, str], bool]] = None
) -> list[str]:
    """Подменить мост: исполнить переименования тела на фейковой странице.

    Возвращает список тел в порядке вызовов. `apply_write` может запретить
    запись (вернуть False): тогда блок остаётся с прежним именем, как при
    молчаливом отказе среды.
    """
    calls: list[str] = []
    pattern = re.compile(
        r'b = (\d+);\n'
        r'cur = getpropasstring\(b, "Name"\);\n'
        r'writelnutf8\(fid, tk \+ "(\d+)\|B\|" \+ cur\);\n'
        r'if cur = (.+?) then setpropasstring\(b, "Name", (.+?)\);\n'
        r'writelnutf8\(fid, tk \+ "\2\|A\|" \+ '
        r'getpropasstring\(b, "Name"\)\);'
    )

    def by_id(block_id: int) -> Optional[_Block]:
        return next((block for block in page.blocks.values()
                     if block.id == block_id), None)

    def fake(body: str, *, failed: str):
        calls.append(body)
        token_match = re.search(r'tk = "([A-Za-z0-9]+)\|"', body)
        assert token_match, "тело без метки токена"
        token = token_match.group(1)
        lines = []
        for match in pattern.finditer(body):
            block_id = int(match.group(1))
            index = match.group(2)
            old = _eval_literal(match.group(3))
            new = _eval_literal(match.group(4))
            block = by_id(block_id)
            if block is None:
                continue
            current = block.get_name()
            lines.append(f"{token}|{index}|B|{current}")
            allow = apply_write(block_id, old, new) \
                if apply_write is not None else True
            if current == old and allow:
                page.rename(current, new)
            lines.append(f"{token}|{index}|A|{block.get_name()}")
        return ContourOutcome(OUTCOME_OK, lines), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    return calls


@pytest.mark.anyio
async def test_rename_block_changes_name_through_metadata_bridge(monkeypatch):
    page = _Page([_Block("f3", 1)])
    _install(monkeypatch, page)
    _fake_metadata(monkeypatch, page)

    text = _text(await mcp.call_tool(
        "rename_block", {"block": "f3", "new_name": "f4"}))

    assert "f3" in text and "f4" in text
    assert "модельное время" in text
    assert page.find_block("f4").id == 1


@pytest.mark.anyio
async def test_rename_block_refuses_occupied_name(monkeypatch):
    page = _Page([_Block("f3", 1), _Block("f4", 2)])
    _install(monkeypatch, page)

    text = await _error("rename_block", {"block": "f3", "new_name": "f4"})

    assert "уже занято" in text


def test_rename_once_addresses_block_by_id_not_name(monkeypatch):
    """Тело адресует блок по id: имя не уникально у пары памяти."""
    page = _Page([_Block("f3", 7)])
    calls = _fake_metadata(monkeypatch, page)

    rename._rename_once(page, 7, "f3", "f4", what="блок 'f3'")

    body = calls[0]
    assert "b = 7;" in body
    assert "findobjectbyname" not in body
    assert page.find_block("f4").id == 7


def test_rename_once_refuses_stale_name(monkeypatch):
    """Имя не совпало с ожидаемым до записи: блок не переименовывается."""
    page = _Page([_Block("f9", 7)])
    _fake_metadata(monkeypatch, page)

    with pytest.raises(ToolError) as exc:
        rename._rename_once(page, 7, "f3", "f4", what="блок 'f3'")

    assert "имя изменилось" in str(exc.value)
    assert page.find_block("f9") is not None


def test_rename_once_rejects_unconfirmed_name(monkeypatch):
    page = _Page([_Block("f3", 1)])
    _fake_metadata(monkeypatch, page, apply_write=lambda *_: False)

    with pytest.raises(ToolError) as exc:
        rename._rename_once(page, 1, "f3", "f4", what="блок 'f3'")

    assert "не подтверждено" in str(exc.value)


@pytest.mark.anyio
async def test_rename_blocks_uses_temporary_names_for_swap(monkeypatch):
    page = _Page([_Block("f3", 1), _Block("f4", 2)])
    _install(monkeypatch, page)
    order: list[tuple[str, str]] = []

    def record(block_id: int, old: str, new: str) -> bool:
        order.append((old, new))
        return True

    _fake_metadata(monkeypatch, page, apply_write=record)

    text = _text(await mcp.call_tool(
        "rename_blocks", {"mapping": {"f3": "f4", "f4": "f5"}}))

    assert "f3 -> f4" in text and "f4 -> f5" in text
    assert len(order) == 4
    # Первый проход: только во временные имена, второй: в конечные.
    assert all(new.startswith("__rename_") for _, new in order[:2])
    assert [new for _, new in order[2:]] == ["f4", "f5"]
    assert page.find_block("f4").id == 1
    assert page.find_block("f5").id == 2


@pytest.mark.anyio
async def test_rename_blocks_reports_actual_name_for_id_key(monkeypatch):
    """Ключ-карты может быть id: в отчёте и откате должно быть имя блока."""
    page = _Page([_Block("actual", 5)])
    _install(monkeypatch, page)
    _fake_metadata(monkeypatch, page)

    text = _text(await mcp.call_tool(
        "rename_blocks", {"mapping": {"5": "new"}}))

    assert "actual -> new" in text
    assert "5 -> new" not in text


@pytest.mark.anyio
async def test_rename_blocks_rolls_back_after_failure(monkeypatch):
    page = _Page([_Block("a", 1), _Block("b", 2)])
    _install(monkeypatch, page)

    def reject_c(_block_id: int, _old: str, new: str) -> bool:
        return new != "c"

    _fake_metadata(monkeypatch, page, apply_write=reject_c)

    text = await _error("rename_blocks", {"mapping": {"a": "b", "b": "c"}})

    assert "Переименование не завершено" in text
    assert "Откат выполнен" in text
    assert page.find_block("a") is not None
    assert page.find_block("b") is not None
    assert not any(name.startswith("__rename_") for name in page.blocks)
    assert not any(name.startswith("__rollback_") for name in page.blocks)


@pytest.mark.anyio
async def test_rename_blocks_31_blocks_fit_three_contours(monkeypatch):
    """Волна 2: 31 блок - не больше трёх прогонов вместо прежних 62."""
    blocks = [_Block(f"f{index}", index + 1) for index in range(31)]
    page = _Page(blocks)
    _install(monkeypatch, page)
    calls: list[str] = []

    original = _fake_metadata(monkeypatch, page)
    # `_fake_metadata` уже подменил run_metadata; обернём его счётчиком.
    fake = contour_plan.run_metadata

    def counted(body: str, *, failed: str):
        calls.append(body)
        return fake(body, failed=failed)

    monkeypatch.setattr(contour_plan, "run_metadata", counted)
    original.clear()

    mapping = {f"f{index}": f"g{index}" for index in range(31)}
    text = _text(await mcp.call_tool("rename_blocks", {"mapping": mapping}))

    assert len(calls) <= 3, f"ожидалось <=3 контуров, вышло {len(calls)}"
    assert "Переименовано 31" in text
    for index in range(31):
        assert page.find_block(f"g{index}").id == index + 1


@pytest.mark.anyio
async def test_rename_blocks_scans_page_once_for_occupancy(monkeypatch):
    """Занятость имён собирается по индексу за один скан страницы."""
    class _CountingPage(_Page):
        def __init__(self, blocks):
            super().__init__(blocks)
            self.scans = 0

        def get_blocks(self):
            self.scans += 1
            return super().get_blocks()

    blocks = [_Block(f"f{index}", index + 1) for index in range(6)]
    page = _CountingPage(blocks)
    _install(monkeypatch, page)
    _fake_metadata(monkeypatch, page)

    text = _text(await mcp.call_tool("rename_blocks", {
        "mapping": {f"f{index}": f"g{index}" for index in range(6)}}))

    assert "Переименовано 6" in text
    assert page.scans == 1
