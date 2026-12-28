"""Си-блоки: свойства через addproperty, «Внешняя DLL» и сборка gcc.

COM и mmain не нужны: контур подменяется на `c_blocks.run_metadata`, как в
`test_rename_tools.py`, а компилятор - на `subprocess.run`, который создаёт
DLL и возвращает исход. Проверяется контракт инструментов: какой языковой
вызов уходит телу, что читается обратно и как выглядит отказ.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from simintech_api.script_probe import OUTCOME_OK, ContourOutcome

from simintech_mcp import session
from simintech_mcp.server import mcp
from simintech_mcp.tools import c_blocks

from _support import _FakePage, _StateStub, _error, _text


class _PortInfo:
    def __init__(self, mode: int, side: int = 0) -> None:
        self.mode = mode
        self.side = side


class _Port:
    """Порт подделки: режим 0/1 и сторона 0 (слева) или 1 (справа)."""

    def __init__(self, mode: int, side: int = 0) -> None:
        self.mode = mode
        self.side = side

    def get_info(self) -> _PortInfo:
        return _PortInfo(self.mode, self.side)


class _Block:
    """Блок-адресат: имя, id, свойства и порты; сбой задаётся `fail_on`."""

    def __init__(self, name: str, block_id: int,
                 class_name: str = "Усилитель") -> None:
        self._name = name
        self.id = block_id
        self.class_name = class_name
        self.props: dict[str, object] = {}
        self.fail_on: str | None = None
        self.fail_init = False
        self.inited = False
        self.ports: list[_Port] = []

    def get_name(self) -> str:
        return self._name

    def set_property(self, name: str, value: object):
        if name == self.fail_on:
            raise RuntimeError(f"COM отверг свойство {name}")
        self.props[name] = value
        return self

    def init(self):
        if self.fail_init:
            raise RuntimeError("COM отверг InitBlock")
        self.inited = True
        return self

    def get_port_count(self) -> int:
        return len(self.ports)

    def get_block_port(self, index: int) -> _Port:
        return self.ports[index]


class _PortClient:
    """COM-клиент подделки: `SetPortCount` добавляет порт с нужным режимом."""

    def __init__(self, block: _Block) -> None:
        self.block = block
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def call(self, name: str, *args: object) -> int:
        self.calls.append((name, args))
        if name == "SetPortCount":
            _block_id, count, mode, _type, side = args
            count = int(count)
            del self.block.ports[count:]
            while len(self.block.ports) < count:
                self.block.ports.append(_Port(int(mode), int(side)))
        return 0


class _NoopPortClient:
    """COM-клиент, который принимает вызовы, но порты не меняет."""

    def __init__(self, block: _Block) -> None:
        self.block = block
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def call(self, name: str, *args: object) -> int:
        self.calls.append((name, args))
        return 0


class _LeftSideClient:
    """`SetPortCount` создаёт порт с режимом, но сторону держит слева."""

    def __init__(self, block: _Block) -> None:
        self.block = block

    def call(self, name: str, *args: object) -> int:
        if name == "SetPortCount":
            _block_id, count, mode, _type, _side = args
            while len(self.block.ports) < int(count):
                self.block.ports.append(_Port(int(mode), 0))
        return 0


class _Page(_FakePage):
    """Страница с созданием блоков: «Внешняя DLL» получает свой id и имя."""

    def __init__(self, blocks=None) -> None:
        super().__init__(blocks or {})
        self.create_calls: list[tuple[str, float, float]] = []

    def create_block(self, class_name: str, x: float, y: float):
        block = _Block(f"dll_{len(self._created)}",
                       block_id=100 + len(self._created),
                       class_name=class_name)
        self._created.append(block)
        self.create_calls.append((class_name, x, y))
        return block


class _Project:
    def __init__(self, page: _Page, state: int = 0) -> None:
        self.page = page
        self.id = 7
        self._simulation = _StateStub(state)

    def get_main_page(self) -> _Page:
        return self.page

    def simulation(self) -> _StateStub:
        return self._simulation


class _Client:
    def get_process_id(self) -> int:
        return 4242


def _install(monkeypatch, page: _Page) -> None:
    monkeypatch.setattr(session, "_client", _Client())
    monkeypatch.setattr(session, "_project", _Project(page))


def _fake_metadata(monkeypatch, answer: str = "2"):
    """Подменить контур: вернуть прочитанное значение между маркерами."""
    calls = []

    def fake(body: str, *, failed: str):
        calls.append((body, failed))
        begin = re.search(r'writelnutf8\(fid, "(CP[0-9a-f]+_BEGIN)"\)', body)
        end = re.search(r'writelnutf8\(fid, "(CP[0-9a-f]+_END)"\)', body)
        assert begin and end, "тело без маркеров добавления свойства"
        lines = [begin.group(1), answer, end.group(1)]
        return ContourOutcome(OUTCOME_OK, lines), ""

    monkeypatch.setattr(c_blocks, "run_metadata", fake)
    return calls


@pytest.mark.anyio
async def test_add_block_property_uses_addproperty_and_reads_value(monkeypatch):
    page = _Page({"k_0": _Block("k_0", 7)})
    _install(monkeypatch, page)
    calls = _fake_metadata(monkeypatch, "2")

    text = _text(await mcp.call_tool(
        "add_block_property", {"block": "k_0", "name": "w", "value": 2}))

    assert "w" in text and "прочитано '2'" in text
    body = calls[0][0]
    assert 'addproperty(7, -1, 0, "w", "", "", 2);' in body
    assert 'getpropasstring(7, "w")' in body
    assert "addparameter" not in body


@pytest.mark.anyio
async def test_add_block_property_parameter_uses_addparameter(monkeypatch):
    page = _Page({"k_0": _Block("k_0", 7)})
    _install(monkeypatch, page)
    calls = _fake_metadata(monkeypatch, "1.5")

    text = _text(await mcp.call_tool(
        "add_block_property",
        {"block": "k_0", "name": "alpha", "kind": "parameter",
         "dt_type": 12, "index": 3, "value": 1.5}))

    assert "parameter 'alpha'" in text
    body = calls[0][0]
    assert 'addparameter(7, 3, 12, "alpha"' in body
    assert "addproperty" not in body


@pytest.mark.anyio
async def test_add_block_property_rejects_unknown_dt_type(monkeypatch):
    page = _Page({"k_0": _Block("k_0", 7)})
    _install(monkeypatch, page)

    text = await _error(
        "add_block_property", {"block": "k_0", "name": "w", "dt_type": 26})

    assert "dt_type=26 неизвестен" in text


@pytest.mark.anyio
async def test_add_block_property_rejects_unknown_kind(monkeypatch):
    page = _Page({"k_0": _Block("k_0", 7)})
    _install(monkeypatch, page)

    text = await _error(
        "add_block_property", {"block": "k_0", "name": "w", "kind": "field"})

    assert "kind='field'" in text


@pytest.mark.anyio
async def test_c_block_embed_creates_block_ports_and_properties(monkeypatch):
    page = _Page({})
    _install(monkeypatch, page)
    calls = _fake_metadata(monkeypatch, "2")
    seen: dict[str, tuple[int, int]] = {}

    def fake_ports(target, *, inputs: int, outputs: int, what: str) -> str:
        seen["ports"] = (inputs, outputs)
        return f"{inputs} входов, {outputs} выходов"

    monkeypatch.setattr(c_blocks, "_set_ports_once", fake_ports)

    text = _text(await mcp.call_tool(
        "c_block_embed",
        {"dll": "example.dll", "component": "a1", "nport": 2,
         "outdims": "1 1", "out_ports": 2, "x": 10, "y": 20,
         "properties": {"w": 2}, "allow_unsafe": True}))

    assert page.create_calls == [("Внешняя DLL", 10.0, 20.0)]
    block = page._created[0]
    assert block.props["dllnames"] == "example.dll"
    assert block.props["componentnames"] == "a1"
    assert block.props["nport"] == 2
    assert block.props["outdims"] == "[1, 1]"
    assert block.props["nthread"] == 1
    assert block.inited is True
    assert seen["ports"] == (2, 2)
    assert "w=2" in text and "Скриптовые переменные" in text
    assert "2 входов, 2 выходов" in text
    assert "Соедините" in text
    body = calls[0][0]
    assert 'addproperty(100, -1, 0, "w", "w", "", 2);' in body


def test_outdims_string_becomes_simintech_array():
    """Строка `1 1` через COM читается как `1`; массив сохраняет оба элемента."""
    assert c_blocks._outdims_literal("1 1") == "[1, 1]"
    assert c_blocks._outdims_literal("[1, 2, 3]") == "[1, 2, 3]"
    assert c_blocks._outdims_literal("") == ""


def test_outdims_rejects_non_positive_dimension():
    with pytest.raises(ToolError) as exc:
        c_blocks._outdims_literal("1, 0")
    assert "не целое > 0" in str(exc.value)


def test_outdims_rejects_superscript_digit():
    """`str.isdigit()` истинен для '²', но int('²') падает; отказ - ToolError."""
    with pytest.raises(ToolError) as exc:
        c_blocks._outdims_literal("²")
    assert "не целое" in str(exc.value)


@pytest.mark.parametrize("bad", ["[1, 0]", "[1, 1", "1, [2]"])
def test_outdims_rejects_malformed_array(bad):
    with pytest.raises(ToolError):
        c_blocks._outdims_literal(bad)


@pytest.mark.anyio
async def test_c_block_embed_refuses_without_allow_unsafe(tmp_path):
    text = await _error(
        "c_block_embed", {"dll": str(tmp_path / "example.dll")})

    assert "allow_unsafe=True" in text


@pytest.mark.parametrize("bad", [
    "example.exe",
    (chr(92) * 2) + "server" + chr(92) + "share" + chr(92) + "example.dll",
    chr(92) + "server" + chr(92) + "share" + chr(92) + "example.dll",
    chr(92) + "/" + "server" + "/" + "share" + "/" + "example.dll",
    "/" + "server" + "/" + "share" + "/" + "example.dll",
    "CON.dll",
    r"..\outside.dll",
    "nested/../outside.dll",
])
def test_dll_reference_rejects_unsafe_paths(bad):
    with pytest.raises(ToolError):
        c_blocks._dll_reference(bad)


@pytest.mark.parametrize("bad", [
    "NUL.tar.gz.dll",
    "CON.foo.dll",
    "COM1.x.dll",
    "aux .dll",
])
def test_dll_reference_rejects_multidot_device_names(bad):
    """Windows считает устройством имя до первой точки, а не последнюю основу."""
    with pytest.raises(ToolError):
        c_blocks._dll_reference(bad)


def test_dll_path_rejects_device_name(tmp_path):
    with pytest.raises(ToolError):
        c_blocks._dll_path(str(tmp_path), "NUL")


def test_outdims_caps_dimension_count():
    with pytest.raises(ToolError) as exc:
        c_blocks._outdims_literal("1 " * 65)
    assert "больше предела" in str(exc.value)


@pytest.mark.anyio
async def test_c_block_embed_caps_properties(monkeypatch):
    page = _Page({})
    _install(monkeypatch, page)
    properties = {f"p{i}": 1 for i in range(65)}

    text = await _error(
        "c_block_embed",
        {"dll": "example.dll", "properties": properties,
         "allow_unsafe": True})

    assert "больше предела 64" in text
    assert page._created == []


@pytest.mark.anyio
async def test_c_block_embed_rejects_outdims_count_mismatch(monkeypatch):
    page = _Page({})
    _install(monkeypatch, page)

    text = await _error(
        "c_block_embed",
        {"dll": "example.dll", "outdims": "[1, 1]", "out_ports": 3,
         "allow_unsafe": True})

    assert "Число выходов должно совпадать" in text
    assert page._created == []


@pytest.mark.anyio
async def test_c_block_embed_infers_outputs_from_outdims(monkeypatch):
    page = _Page({})
    _install(monkeypatch, page)
    seen = {}

    def fake_ports(target, *, inputs: int, outputs: int, what: str) -> str:
        seen["ports"] = (inputs, outputs)
        return f"{inputs} входов, {outputs} выходов"

    monkeypatch.setattr(c_blocks, "_set_ports_once", fake_ports)

    await mcp.call_tool("c_block_embed",
                        {"dll": "example.dll", "outdims": "[1, 2]",
                         "allow_unsafe": True})

    assert seen["ports"] == (0, 2)
    assert page._created[0].props["outdims"] == "[1, 2]"


@pytest.mark.anyio
async def test_c_block_embed_creates_scalar_outdims(monkeypatch):
    page = _Page({})
    _install(monkeypatch, page)
    monkeypatch.setattr(c_blocks, "_set_ports_once",
                        lambda target, *, inputs, outputs, what:
                        f"{inputs} входов, {outputs} выходов")

    await mcp.call_tool("c_block_embed",
                        {"dll": "example.dll", "out_ports": 2,
                         "allow_unsafe": True})

    assert page._created[0].props["outdims"] == "[1, 1]"


def test_set_ports_once_creates_inputs_then_outputs(monkeypatch):
    block = _Block("dll", 100)
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    note = c_blocks._set_ports_once(block, inputs=2, outputs=1,
                                    what="блок 'dll'")

    assert note == "2 входов, 1 выходов"
    assert client.calls == [
        ("SetPortCount", (100, 1, 0, 0, 0)),
        ("SetPortCount", (100, 2, 0, 0, 0)),
        ("SetPortCount", (100, 3, 1, 0, 1)),
    ]
    assert [port.get_info().mode for port in block.ports] == [0, 0, 1]
    assert [port.get_info().side for port in block.ports] == [0, 0, 1]


def _wire(wire_id: int) -> object:
    """Подделка линии реестра: `forget_wire` читает только `id`."""
    return SimpleNamespace(id=wire_id)


def test_set_ports_once_grows_without_resetting_existing_ports(monkeypatch):
    """Рост не сбрасывает блок до одного порта: линии прежних входов живы."""
    block = _Block("dll", 100)
    block.ports = [_Port(0), _Port(0)]
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    note = c_blocks._set_ports_once(block, inputs=3, outputs=1,
                                    what="блок 'dll'")

    assert client.calls == [
        ("SetPortCount", (100, 3, 0, 0, 0)),
        ("SetPortCount", (100, 4, 1, 0, 1)),
    ]
    assert [port.get_info().mode for port in block.ports] == [0, 0, 0, 1]
    assert note == "3 входов, 1 выходов"


def test_set_ports_once_shrinks_and_forgets_removed_wires(monkeypatch):
    block = _Block("dll", 100)
    block.ports = [_Port(0), _Port(0), _Port(0)]
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)
    monkeypatch.setattr(session, "WIRES", [
        (_wire(1), "src", 0, "dll", 0),
        (_wire(2), "src", 0, "dll", 2),
    ])

    note = c_blocks._set_ports_once(block, inputs=1, outputs=0,
                                    what="блок 'dll'")

    assert client.calls == [("SetPortCount", (100, 1, 0, 0, 0))]
    assert [record[0].id for record in session.WIRES] == [1]
    assert "Сняты записи реестра о линиях удалённых портов: 1" in note


def test_set_ports_once_rejects_total_mismatch(monkeypatch):
    """Режимы совпали, но лишний порт остался: успеха быть не должно."""
    block = _Block("dll", 100)
    block.ports = [_Port(0), _Port(0), _Port(2)]
    client = _NoopPortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    with pytest.raises(ToolError) as exc:
        c_blocks._set_ports_once(block, inputs=2, outputs=0, what="блок 'dll'")

    assert "получено" in str(exc.value)
    assert "3 портов" in str(exc.value)


def test_set_ports_once_notes_wrong_side(monkeypatch):
    block = _Block("dll", 100)
    monkeypatch.setattr(c_blocks.session, "ensure_client",
                        lambda: _LeftSideClient(block))

    note = c_blocks._set_ports_once(block, inputs=0, outputs=1,
                                    what="блок 'dll'")

    assert "сторон" in note.lower()


def test_set_ports_once_keeps_existing_output_when_growing(monkeypatch):
    """Существующий выход сохраняется: недостающий вход добавляется в конец."""
    block = _Block("dll", 100)
    block.ports = [_Port(1, 1)]
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)
    monkeypatch.setattr(session, "WIRES", [
        (_wire(5), "dll", 0, "dst", 0),
    ])

    note = c_blocks._set_ports_once(block, inputs=1, outputs=1,
                                    what="блок 'dll'")

    assert client.calls == [("SetPortCount", (100, 2, 0, 0, 0))]
    assert [port.get_info().mode for port in block.ports] == [1, 0]
    assert len(session.WIRES) == 1
    assert "Сняты" not in note


def test_set_ports_once_refuses_mode_conversion(monkeypatch):
    """Смена роли существующего порта отвергается до COM."""
    block = _Block("dll", 100)
    block.ports = [_Port(1, 1), _Port(1, 1)]
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    with pytest.raises(ToolError) as exc:
        c_blocks._set_ports_once(block, inputs=1, outputs=1, what="блок 'dll'")

    assert "Смена роли" in str(exc.value)
    assert client.calls == []


@pytest.mark.anyio
async def test_c_block_ports_sets_nport_and_recreates_ports(monkeypatch):
    block = _Block("dll", 100)
    page = _Page({"dll": block})
    _install(monkeypatch, page)
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    text = _text(await mcp.call_tool(
        "c_block_ports", {"block": "dll", "inputs": 1, "outputs": 1}))

    assert block.props["nport"] == 1
    assert block.inited is True
    assert [port.get_info().mode for port in block.ports] == [0, 1]
    assert "1 входов, 1 выходов" in text
    assert "Каждый вход соедините" in text


@pytest.mark.anyio
async def test_c_block_ports_rejects_out_of_range(monkeypatch):
    block = _Block("dll", 100)
    page = _Page({"dll": block})
    _install(monkeypatch, page)

    text = await _error(
        "c_block_ports", {"block": "dll", "inputs": -1, "outputs": 1})

    assert "вне пределов" in text


@pytest.mark.anyio
async def test_c_block_ports_reports_init_failure_after_nport_written(
        monkeypatch):
    """`init` упал после записи nport: сообщение не вправе говорить "не записан"."""
    block = _Block("dll", 100)
    block.fail_init = True
    page = _Page({"dll": block})
    _install(monkeypatch, page)

    text = await _error(
        "c_block_ports", {"block": "dll", "inputs": 1, "outputs": 1})

    assert "nport=1 записан, но InitBlock не выполнен" in text
    assert "nport=1 не записан" not in text
    assert block.ports == []


@pytest.mark.anyio
async def test_c_block_ports_writes_outdims(monkeypatch):
    block = _Block("dll", 100)
    page = _Page({"dll": block})
    _install(monkeypatch, page)
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    text = _text(await mcp.call_tool(
        "c_block_ports",
        {"block": "dll", "inputs": 1, "outputs": 2, "outdims": "[1, 3]"}))

    assert block.props["outdims"] == "[1, 3]"
    assert "1 входов, 2 выходов" in text


@pytest.mark.anyio
async def test_c_block_ports_rejects_outdims_mismatch(monkeypatch):
    block = _Block("dll", 100)
    page = _Page({"dll": block})
    _install(monkeypatch, page)

    text = await _error(
        "c_block_ports",
        {"block": "dll", "inputs": 1, "outputs": 2, "outdims": "[1]"})

    assert "совпадать" in text
    assert "outdims" not in block.props


@pytest.mark.anyio
async def test_c_block_ports_warns_when_outdims_missing(monkeypatch):
    block = _Block("dll", 100)
    page = _Page({"dll": block})
    _install(monkeypatch, page)
    client = _PortClient(block)
    monkeypatch.setattr(c_blocks.session, "ensure_client", lambda: client)

    text = _text(await mcp.call_tool(
        "c_block_ports", {"block": "dll", "inputs": 1, "outputs": 2}))

    assert "outdims" in text


@pytest.mark.anyio
async def test_c_block_embed_reports_configuration_failure(monkeypatch):
    page = _Page({})
    _install(monkeypatch, page)
    page.create_block = _failing_create(page)

    text = await _error("c_block_embed",
                        {"dll": "example.dll", "allow_unsafe": True})

    assert "настроить его не удалось" in text
    assert "Внешняя DLL" in text
    assert "Блок остался на схеме" in text


def _failing_create(page: _Page):
    """Создать блок, который отвергает `nport`: сбой уже после постановки."""
    def create(class_name, x, y):
        block = _Block("dll_fail", block_id=101, class_name=class_name)
        block.fail_on = "nport"
        page._created.append(block)
        return block
    return create


def _make_workspace(tmp_path: Path):
    """Подготовленный C-проект MinGW_DLL и существующий «компилятор»."""
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "src" / "example.c").write_text(
        "int f(void) { return 0; }\n", encoding="utf-8")
    (root / "src" / "example.def").write_text(
        "EXPORTS\nf\n", encoding="utf-8")
    (root / "src" / "prog.h").write_text("\n", encoding="utf-8")
    gcc = tmp_path / "gcc.exe"
    gcc.write_text("", encoding="utf-8")
    return root, gcc


@pytest.mark.anyio
async def test_c_block_build_refuses_without_allow_unsafe(tmp_path):
    text = await _error(
        "c_block_build",
        {"workspace": str(tmp_path / "none"), "name": "example"})

    assert "allow_unsafe=True" in text


@pytest.mark.anyio
async def test_c_block_build_requires_example_c(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()

    text = await _error(
        "c_block_build",
        {"workspace": str(root), "name": "example", "allow_unsafe": True})

    assert "src/example.c" in text


@pytest.mark.anyio
async def test_c_block_build_rejects_path_in_name(monkeypatch, tmp_path):
    """Имя DLL не должно выводить запись за пределы workspace."""
    root, gcc = _make_workspace(tmp_path)
    monkeypatch.setenv("SIMINTECH_GCC", str(gcc))

    text = await _error(
        "c_block_build",
        {"workspace": str(root), "name": "../outside", "allow_unsafe": True})

    assert "только имя файла без пути" in text
    assert not (tmp_path / "outside.dll").exists()


@pytest.mark.anyio
async def test_c_block_build_runs_gcc_and_checks_dll(monkeypatch, tmp_path):
    root, gcc = _make_workspace(tmp_path)
    monkeypatch.setenv("SIMINTECH_GCC", str(gcc))
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["cwd"] = kwargs.get("cwd")
        dll = cmd[cmd.index("-o") + 1]
        Path(dll).write_bytes(b"fake dll")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = _text(await mcp.call_tool(
        "c_block_build",
        {"workspace": str(root), "name": "example", "allow_unsafe": True}))

    assert "Собрано" in text and "8 байт" in text
    assert seen["cwd"] == str(root)
    assert "-shared" in seen["cmd"]
    assert str(root / "example.dll") in text


@pytest.mark.anyio
async def test_c_block_build_decodes_windows_console_bytes(monkeypatch,
                                                           tmp_path):
    """gcc на Windows отдаёт cp1251: вывод не должен ронять инструмент."""
    root, gcc = _make_workspace(tmp_path)
    monkeypatch.setenv("SIMINTECH_GCC", str(gcc))

    def fake_run(cmd, **kwargs):
        dll = cmd[cmd.index("-o") + 1]
        Path(dll).write_bytes(b"fake dll")
        return subprocess.CompletedProcess(
            cmd, 0, stdout="собрано".encode("cp1251"), stderr=b"")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = _text(await mcp.call_tool(
        "c_block_build",
        {"workspace": str(root), "name": "example", "allow_unsafe": True}))

    assert "Собрано" in text and "собрано" in text


@pytest.mark.anyio
async def test_c_block_build_reports_gcc_tail(monkeypatch, tmp_path):
    root, gcc = _make_workspace(tmp_path)
    monkeypatch.setenv("SIMINTECH_GCC", str(gcc))

    def fake_run(cmd, **kwargs):
        head = "x" * 2500
        return subprocess.CompletedProcess(
            cmd, 1, stdout=head, stderr="error: boom")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = await _error(
        "c_block_build",
        {"workspace": str(root), "name": "example", "allow_unsafe": True})

    assert "gcc вернул 1" in text
    assert "Хвост вывода" in text
    assert "error: boom" in text
    # Хвост ограничен 2000 символами: начало длинного вывода не попадает.
    assert "x" * 2500 not in text


def test_console_decodes_utf8_output():
    assert c_blocks._console("собрано\n".encode("utf-8")) == "собрано\n"


@pytest.mark.anyio
async def test_c_block_build_removes_stale_dll_before_build(
        monkeypatch, tmp_path):
    """Прежний DLL удаляется до сборки, как `del /q` в шаблоне вендора."""
    root, gcc = _make_workspace(tmp_path)
    stale = root / "example.dll"
    stale.write_bytes(b"stale")
    monkeypatch.setenv("SIMINTECH_GCC", str(gcc))

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = await _error(
        "c_block_build",
        {"workspace": str(root), "name": "example", "allow_unsafe": True})

    assert "нет" in text
    assert not stale.exists()


@pytest.mark.anyio
async def test_c_block_build_removes_partial_dll_on_failure(
        monkeypatch, tmp_path):
    root, gcc = _make_workspace(tmp_path)
    monkeypatch.setenv("SIMINTECH_GCC", str(gcc))

    def fake_run(cmd, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = await _error(
        "c_block_build",
        {"workspace": str(root), "name": "example", "allow_unsafe": True})

    assert "gcc вернул 1" in text
    assert not (root / "example.dll").exists()


def _make_codegen(tmp_path: Path):
    root = tmp_path / "codegen"
    root.mkdir()
    prt = root / "demo.prt"
    prt.write_text("project\n", encoding="utf-8")
    conf = root / "config.alt"
    conf.write_text("config\n", encoding="utf-8")
    mmain = tmp_path / "mmain.exe"
    mmain.write_text("", encoding="utf-8")
    return root, prt, conf, mmain


@pytest.mark.anyio
async def test_c_block_generate_runs_headless_recipe(monkeypatch, tmp_path):
    root, prt, conf, mmain = _make_codegen(tmp_path)
    monkeypatch.setenv("SIMINTECH_MMAIN", str(mmain))
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        if "/gencode" in cmd:
            src = root / "src"
            src.mkdir()
            (src / "demo.dll").write_bytes(b"fake dll")
        return subprocess.CompletedProcess(cmd, 3221225477,
                                           stdout="ok\n", stderr="")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = _text(await mcp.call_tool(
        "c_block_generate",
        {"project": str(prt), "config": str(conf), "allow_unsafe": True}))

    assert seen[0] == [str(mmain), "//cgloadconfig", str(conf),
                       "/close", "/exit"]
    assert seen[1] == [str(mmain), str(prt), "/start", "/silentmode",
                       "/gencode", "/close", "/exit"]
    assert "Сгенерировано" in text
    assert "demo.dll" in text
    assert "0xC0000005 на завершении ожидаем" in text


@pytest.mark.anyio
async def test_c_block_generate_reports_missing_dll(monkeypatch, tmp_path):
    _root, prt, conf, mmain = _make_codegen(tmp_path)
    monkeypatch.setenv("SIMINTECH_MMAIN", str(mmain))

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 3221225477,
                                           stdout="boom\n", stderr="")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = await _error(
        "c_block_generate",
        {"project": str(prt), "config": str(conf), "allow_unsafe": True})

    assert "свежей DLL" in text
    assert "boom" in text


def test_generated_dll_uses_default_list_name(tmp_path):
    """`default.list` не даёт принять чужую свежую DLL за результат."""
    import time

    root = tmp_path / "codegen"
    root.mkdir()
    (root / "default.list").write_text("wanted\n", encoding="utf-8")
    (root / "wanted.dll").write_bytes(b"wanted")
    (root / "other.dll").write_bytes(b"other")
    newer = time.time() + 5
    (root / "other.dll").touch()
    import os
    os.utime(root / "other.dll", (newer, newer))

    found = c_blocks._generated_dll(str(root), time.time() - 10)

    assert found is not None and found.endswith("wanted.dll")


@pytest.mark.anyio
async def test_c_block_generate_rejects_unexpected_exit_code(
        monkeypatch, tmp_path):
    root, prt, conf, mmain = _make_codegen(tmp_path)
    monkeypatch.setenv("SIMINTECH_MMAIN", str(mmain))

    def fake_run(cmd, **kwargs):
        if "/gencode" in cmd:
            src = root / "src"
            src.mkdir()
            (src / "demo.dll").write_bytes(b"fake dll")
        return subprocess.CompletedProcess(cmd, 5, stdout="", stderr="bad")

    monkeypatch.setattr(c_blocks.subprocess, "run", fake_run)

    text = await _error(
        "c_block_generate",
        {"project": str(prt), "config": str(conf), "allow_unsafe": True})

    assert "неожиданный код" in text
    assert "demo.dll" in text


@pytest.mark.anyio
async def test_c_block_generate_refuses_without_allow_unsafe(tmp_path):
    _root, prt, _conf, _mmain = _make_codegen(tmp_path)

    text = await _error("c_block_generate", {"project": str(prt)})

    assert "allow_unsafe=True" in text
