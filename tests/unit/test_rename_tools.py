"""Переименование блоков: карта, временные имена и откат.

Мост подделывается: настоящий требует Windows и живого `mmain.exe`. Проверяется
контракт инструмента: какие имена он принимает, в каком порядке меняет и что
делает при сбое посередине.
"""

from __future__ import annotations

import re

import pytest
from fastmcp.exceptions import ToolError
from simintech_api.script_probe import OUTCOME_OK, ContourOutcome

from simintech_mcp import session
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


def _fake_metadata(monkeypatch, answer):
    """Подменить мост: вернуть имя из тела, как это делает среда."""
    calls = []

    def fake(body: str, *, failed: str):
        calls.append((body, failed))
        begin = re.search(r'writelnutf8\(fid, "(RN[0-9a-f]+_BEGIN)"\)', body)
        end = re.search(r'writelnutf8\(fid, "(RN[0-9a-f]+_END)"\)', body)
        assert begin and end, "тело без маркеров переименования"
        lines = [begin.group(1), answer, end.group(1)]
        return ContourOutcome(OUTCOME_OK, lines), ""

    monkeypatch.setattr(rename, "run_metadata", fake)
    return calls


@pytest.mark.anyio
async def test_rename_block_changes_name_through_metadata_bridge(monkeypatch):
    page = _Page([_Block("f3", 1)])
    _install(monkeypatch, page)
    _fake_metadata(monkeypatch, "f4")

    text = _text(await mcp.call_tool(
        "rename_block", {"block": "f3", "new_name": "f4"}))

    assert "f3" in text and "f4" in text
    assert "модельное время" in text


@pytest.mark.anyio
async def test_rename_block_refuses_occupied_name(monkeypatch):
    page = _Page([_Block("f3", 1), _Block("f4", 2)])
    _install(monkeypatch, page)

    text = await _error("rename_block", {"block": "f3", "new_name": "f4"})

    assert "уже занято" in text


def test_rename_once_addresses_block_by_id_not_name(monkeypatch):
    """Тело адресует блок по id: имя не уникально у пары памяти."""
    page = _Page([_Block("f3", 7)])
    calls = _fake_metadata(monkeypatch, "f4")

    rename._rename_once(page, 7, "f3", "f4", what="блок 'f3'")

    body = calls[0][0]
    assert "obj = 7;" in body
    assert "findobjectbyname" not in body


def test_rename_once_refuses_stale_name(monkeypatch):
    """Имя не совпало с ожидаемым до записи: блок не переименовывается."""
    page = _Page([_Block("f3", 7)])
    _fake_metadata(monkeypatch, "STALE")

    with pytest.raises(ToolError) as exc:
        rename._rename_once(page, 7, "f3", "f4", what="блок 'f3'")

    assert "имя изменилось" in str(exc.value)


def test_rename_once_rejects_unconfirmed_name(monkeypatch):
    page = _Page([_Block("f3", 1)])
    _fake_metadata(monkeypatch, "f3")

    with pytest.raises(ToolError) as exc:
        rename._rename_once(page, 1, "f3", "f4", what="блок 'f3'")

    assert "не подтверждено" in str(exc.value)


@pytest.mark.anyio
async def test_rename_blocks_uses_temporary_names_for_swap(monkeypatch):
    page = _Page([_Block("f3", 1), _Block("f4", 2)])
    _install(monkeypatch, page)
    order = []

    def fake_once(page_arg, block_id, old, new, *, what):
        order.append((old, new))
        page_arg.rename(old, new)

    monkeypatch.setattr(rename, "_rename_once", fake_once)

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

    def fake_once(page_arg, block_id, old, new, *, what):
        assert block_id == 5
        page_arg.rename(old, new)

    monkeypatch.setattr(rename, "_rename_once", fake_once)

    text = _text(await mcp.call_tool(
        "rename_blocks", {"mapping": {"5": "new"}}))

    assert "actual -> new" in text
    assert "5 -> new" not in text


@pytest.mark.anyio
async def test_rename_blocks_rolls_back_after_failure(monkeypatch):
    page = _Page([_Block("a", 1), _Block("b", 2)])
    _install(monkeypatch, page)
    calls = []

    def fake_once(page_arg, block_id, old, new, *, what):
        calls.append((old, new))
        # Сбой на конечном имени второго блока: первый уже мог получить "b".
        if old.startswith("__rename_") and new == "c":
            raise ToolError("среда отвергла имя")
        page_arg.rename(old, new)

    monkeypatch.setattr(rename, "_rename_once", fake_once)

    text = await _error("rename_blocks", {"mapping": {"a": "b", "b": "c"}})

    assert "Переименование не завершено" in text
    assert "Откат выполнен" in text
    assert page.find_block("a") is not None
    assert page.find_block("b") is not None
    assert not any(name.startswith("__rename_") for name in page.blocks)
