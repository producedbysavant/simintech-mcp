"""PageIndex: один скан страницы, O(1) поиск, кэш и инвалидация."""

from __future__ import annotations

import pytest

from simintech_mcp import page_index, session
from simintech_mcp.server import mcp
from simintech_mcp.tools import blocks as block_tools

from _support import _tool_text


class _CountingBlock:
    """Блок, считающий чтения имени и класса (COM-подобные свойства)."""

    def __init__(self, name, block_id, class_name="Усилитель"):
        self._name = name
        self._id = block_id
        self._class_name = class_name
        self.name_reads = 0
        self.class_reads = 0
        self.name_error = False
        self.class_error = False

    @property
    def id(self):
        return self._id

    def get_name(self):
        self.name_reads += 1
        if self.name_error:
            raise RuntimeError("Name не читается")
        return self._name

    @property
    def class_name(self):
        self.class_reads += 1
        if self.class_error:
            raise RuntimeError("ClassName не читается")
        return self._class_name


class _CountingPage:
    def __init__(self, blocks, page_id=11):
        self.id = page_id
        self._blocks = list(blocks)
        self.get_blocks_calls = 0
        self.get_wires_calls = 0

    def get_blocks(self):
        self.get_blocks_calls += 1
        return list(self._blocks)

    def find_block(self, name):
        for block in self._blocks:
            try:
                if block.get_name() == name:
                    return block
            except Exception:                                 # noqa: BLE001
                continue
        return None

    def get_wires(self):
        self.get_wires_calls += 1
        return []


class _CountingProject:
    id = 7

    def __init__(self, page):
        self.page = page

    def get_main_page(self):
        return self.page


@pytest.fixture(autouse=True)
def _clean_cache():
    page_index.clear()
    yield
    page_index.clear()


def test_page_index_builds_in_one_pass_and_caches():
    page = _CountingPage([
        _CountingBlock("k_0", 1),
        _CountingBlock("kx_0", 2),
    ])

    first = page_index.for_page(page)
    second = page_index.for_page(page)

    assert first is second
    assert page.get_blocks_calls == 1
    # Имена читаются при построении индекса ровно по разу на блок.
    assert [block.name_reads for block in page._blocks] == [1, 1]
    # Классы ленивы: до обращения к классу COM-чтения не было.
    assert [block.class_reads for block in page._blocks] == [0, 0]
    block = first.by_name("kx_0")
    assert block.id == 2
    assert first.class_of(block) == "Усилитель"
    assert first.class_of(block) == "Усилитель"
    assert page._blocks[1].class_reads == 1


def test_resolve_is_o1_and_name_wins_over_id():
    by_name = _CountingBlock("2", 99)
    by_id = _CountingBlock("other", 2)
    page = _CountingPage([by_name, by_id])

    index = page_index.for_page(page)
    assert index.resolve("2") is by_name
    assert index.resolve("99") is by_name
    assert index.resolve("2") is by_name
    assert index.resolve("other") is by_id
    for _ in range(10):
        assert index.resolve("2") is by_name
    assert page.get_blocks_calls == 1
    assert [block.name_reads for block in page._blocks] == [1, 1]


def test_block_by_id_and_resolve_block_use_index():
    first = _CountingBlock("k_0", 1)
    second = _CountingBlock("kx_0", 2)
    page = _CountingPage([first, second])

    assert block_tools.block_by_id(page, 2) is second
    assert block_tools.block_by_id(page, 2) is second
    assert block_tools.resolve_block(page, " kx_0 ") is second
    assert block_tools.resolve_block(page, "1") is first
    assert page.get_blocks_calls == 1


def test_ambiguous_names_expose_ids_and_classes():
    to_mem = _CountingBlock("#m1", 12, "В память")
    from_mem = _CountingBlock("#m1", 13, "Из памяти")
    page = _CountingPage([to_mem, from_mem])

    index = page_index.for_page(page)

    assert index.is_ambiguous("#m1")
    assert index.by_name("#m1") is to_mem
    assert index.named("#m1") == (to_mem, from_mem)
    assert index.name_ids("#m1") == (12, 13)
    assert index.name_classes("#m1") == ("В память", "Из памяти")
    assert index.resolve("12") is to_mem
    assert index.resolve("13") is from_mem


def test_unreadable_name_and_class_do_not_break_scan():
    broken_name = _CountingBlock("", 10)
    broken_name.name_error = True
    broken_class = _CountingBlock("gain", 11)
    broken_class.class_error = True
    page = _CountingPage([broken_name, broken_class])

    index = page_index.for_page(page)

    assert index.by_name("") is None
    assert index.by_id(10) is broken_name
    assert index.class_of(broken_class) == ""
    assert index.resolve("11") is broken_class
    assert page.get_blocks_calls == 1


def test_index_invalidates_on_session_mutation():
    old = _CountingBlock("k_0", 1)
    page = _CountingPage([old])
    assert page_index.for_page(page).by_name("k_0") is old

    new = _CountingBlock("kx_0", 2)
    page._blocks.append(new)
    session.mark_mutated()
    rebuilt = page_index.for_page(page)

    assert rebuilt.by_name("kx_0") is new
    assert page.get_blocks_calls == 2


def test_explicit_invalidation_rebuilds_without_generation_change():
    page = _CountingPage([_CountingBlock("k_0", 1)])
    assert page_index.for_page(page).by_id(1) is not None

    page._blocks.append(_CountingBlock("k_1", 2))
    page_index.invalidate(page)
    rebuilt = page_index.for_page(page)

    assert rebuilt.by_id(2) is not None
    assert page.get_blocks_calls == 2


@pytest.mark.anyio
async def test_list_blocks_is_one_scan_and_repeated_call_is_cached(monkeypatch):
    first = _CountingBlock("k_0", 1)
    second = _CountingBlock("kx_0", 2)
    page = _CountingPage([first, second])
    monkeypatch.setattr(session, "_project", _CountingProject(page))
    monkeypatch.setattr(session, "_client", None)

    text = _tool_text(await mcp.call_tool("list_blocks", {}))
    again = _tool_text(await mcp.call_tool("list_blocks", {}))

    assert "k_0" in text and "kx_0" in text
    assert text == again
    assert page.get_blocks_calls == 1, "повторный list_blocks пересканировал страницу"
    assert first.name_reads == 1 and second.name_reads == 1
    assert first.class_reads == 1 and second.class_reads == 1

    page._blocks.append(_CountingBlock("k_1", 3))
    session.mark_mutated()
    await mcp.call_tool("list_blocks", {})
    assert page.get_blocks_calls == 2


def test_wire_ids_are_cached_within_generation():
    page = _CountingPage([])
    index = page_index.for_page(page)
    assert index.wire_ids() == ()
    assert index.wire_ids() == ()
    assert page.get_wires_calls == 1


def test_entry_of_returns_index_row_and_marks_direct_name():
    direct = _CountingBlock("k_0", 1)

    class _Fallback:
        id = 2

        def get_property(self, name):
            return "из_свойства"

    index = page_index.for_page(_CountingPage([direct, _Fallback()]))

    entry = index.entry_of(direct)
    assert entry is not None
    assert entry.block is direct
    assert entry.name_direct is True
    fallback = index.entry_of(index.by_id(2))
    assert fallback is not None
    assert fallback.name_ok is True
    assert fallback.name_direct is False
    assert index.entry_of(object()) is None
