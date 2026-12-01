"""Выгрузка конечных автоматов: карты, состояния, объекты и переходы.

ModelIR собирается прямо из dataclasses: COM и реальный `.prt` не нужны.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from simintech_api.constants import FSM_BLOCK_RECORDS
from simintech_api.model_ir import (
    Container,
    ContainerKind,
    ModelIR,
    ModelMeta,
    ModelObject,
    ModelPort,
    ModelWire,
    ObjectKind,
    PortDirection,
    Property,
    ScriptInfo,
    SourceKind,
    WireEnd,
    WireEndKind,
    WireKind,
)

from simintech_mcp import model_store
from simintech_mcp.server import mcp
from simintech_mcp.tools.model_ir import _object_props

from _support import _error, _text

MAP_CLASS = FSM_BLOCK_RECORDS["карта"]
STATE_CLASS = FSM_BLOCK_RECORDS["состояние"]


def setup_function():
    model_store.clear()


def _prop(name: str, value: str = "", text_value: str = "",
          script_hash: str = "") -> Property:
    return Property(name=name, value=value, section="props",
                    text_value=text_value, script_hash=script_hash)


def _port(object_id: str, index: int, name: str,
          direction: PortDirection) -> ModelPort:
    return ModelPort(id=f"{object_id}:{index}", object_id=object_id,
                     index=index, name=name, direction=direction)


def _object(object_id: str, address: str, container_id: str, name: str,
            class_name: str, order: int,
            ports: tuple[ModelPort, ...] = (),
            props: dict[str, Property] | None = None,
            scripts: dict[str, ScriptInfo] | None = None) -> ModelObject:
    return ModelObject(
        id=object_id, address=address, container_id=container_id, name=name,
        class_name=class_name, obj_type="100", order=order,
        kind=ObjectKind.BLOCK, props=props or {}, scripts=scripts or {},
        ports=ports)


def _container(container_id: str, address: str, kind: ContainerKind,
               name: str, parent_object_id: str = "", order: int = 0,
               object_ids: tuple[str, ...] = (),
               wire_ids: tuple[str, ...] = (),
               script_hash: str = "") -> Container:
    return Container(
        id=container_id, address=address, kind=kind, name=name, order=order,
        parent_object_id=parent_object_id, object_ids=object_ids,
        wire_ids=wire_ids, script_hash=script_hash)


def _wire(wire_id: str, address: str, container_id: str,
          source: str, sink: str, order: int = 0) -> ModelWire:
    return ModelWire(
        id=wire_id, address=address, container_id=container_id, order=order,
        name=wire_id, kind=WireKind.WIRE,
        start=WireEnd(kind=WireEndKind.PORT, object_id=source,
                      port_index=1, resolved=True),
        end=WireEnd(kind=WireEndKind.PORT, object_id=sink,
                    port_index=0, resolved=True))


def _model() -> ModelIR:
    map_obj = _object(
        "map1", "main::MAP", "c0", "MAP", MAP_CLASS, 0,
        props={"name": _prop("name", "Автомат"),
               "period": _prop("period", "0.01")})
    first = _object(
        "s1", "main/MAP::S1", "c1", "S1", STATE_CLASS, 0,
        props={"id": _prop("id", "1"),
               "caption": _prop("caption", text_value="Состояние 1")},
        scripts={"initialization": ScriptInfo(
            slot="initialization", section="initialization", present=True,
            sha256="sha-init")})
    second = _object(
        "s2", "main/MAP::S2", "c1", "S2", STATE_CLASS, 1,
        props={"id": _prop("id", "2")})
    condition = _object(
        "cond", "main/MAP/S1::COND", "c2", "COND",
        "Сравнивающее устройство", 0,
        ports=(_port("cond", 0, "u", PortDirection.IN),
               _port("cond", 1, "y", PortDirection.OUT)),
        props={"expression": _prop("expression", "x > 0")})
    selection = _object(
        "select", "main/MAP::StateSelection1", "c1", "StateSelection1",
        "Блок выбора состояний", 2,
        ports=(_port("select", 0, "out", PortDirection.OUT),))
    wire = _wire("w1", "main/MAP::W1", "c1", "s1", "s2")

    containers = (
        _container("c0", "main", ContainerKind.PROJECT, "main",
                   object_ids=("map1",)),
        _container("c1", "main/MAP", ContainerKind.SUBMODEL, "MAP",
                   parent_object_id="map1",
                   object_ids=("s1", "s2", "select"),
                   wire_ids=("w1",)),
        _container("c2", "main/MAP/S1", ContainerKind.SUBMODEL, "S1",
                   parent_object_id="s1", object_ids=("cond",),
                   script_hash="sha-page"),
        _container("c3", "main/MAP/S2", ContainerKind.SUBMODEL, "S2",
                   parent_object_id="s2"),
    )
    meta = ModelMeta(
        ir_schema="1.0", primary_source=SourceKind.XPRT,
        source_set=(SourceKind.XPRT,), source_hashes={},
        structure_hash="structure-hash", content_hash="content-hash")
    return ModelIR(meta=meta, containers=containers,
                   objects=(map_obj, first, second, condition, selection),
                   wires=(wire,))


def test_object_props_merges_params_and_props():
    """custom_params идут первыми, props важнее при совпадении имён."""
    obj = SimpleNamespace(
        params={"default_state": _prop("default_state", "S1"),
                "state_counter": _prop("state_counter", text_value="4"),
                "plain": "raw",
                "shared": _prop("shared", "from-params")},
        props={"shared": _prop("shared", "from-props"),
               "is_default": _prop("is_default", "1")})

    assert _object_props(obj, True) == {
        "default_state": "S1",
        "state_counter": "4",
        "plain": "raw",
        "shared": "from-props",
        "is_default": "1",
    }
    assert _object_props(obj, False) == {}


def test_object_props_works_without_params_field():
    """Старый пин без ModelObject.params не должен падать с AttributeError."""
    obj = SimpleNamespace(props={"name": _prop("name", "K")})
    assert _object_props(obj, True) == {"name": "K"}


async def _query(ref: str, arguments: dict | None = None) -> dict:
    result = await mcp.call_tool(
        "query_model", {"model_ref": ref, "query": "state_machines",
                        "arguments": arguments or {}})
    return json.loads(_text(result))


@pytest.mark.anyio
async def test_state_machines_full_shape():
    ref = model_store.store(_model(), bound=False)
    data = await _query(ref)

    assert data["query"] == "state_machines"
    assert data["scope"] == "full_model"
    assert data["model_hash"] == "structure-hash"
    assert data["model_ref"] == ref
    assert data["unknown"] == []
    assert data["truncated"] is False
    evidence = data["evidence"]
    assert evidence["items_total"] == 1
    assert evidence["unknown_total"] == 0
    assert evidence["states_total"] == 2
    assert evidence["sources"] == ["xprt"]
    assert "coverage" in evidence
    assert "containers" in evidence["coverage"]

    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["address"] == "main::MAP"
    assert item["name"] == "MAP"
    assert item["class_name"] == MAP_CLASS
    assert item["container"] == "main"
    assert item["page"] == "main/MAP"
    assert item["props"]["name"] == "Автомат"
    assert item["props"]["period"] == "0.01"
    assert item["truncated"] is False

    # Объект уровня карты вне состояний виден в `objects`, но не в `states`.
    assert [obj["address"] for obj in item["objects"]] == [
        "main/MAP::StateSelection1"]
    selection = item["objects"][0]
    assert selection["name"] == "StateSelection1"
    assert selection["class_name"] == "Блок выбора состояний"
    assert selection["kind"] == "block"
    assert selection["ports"] == [
        {"index": 0, "name": "out", "direction": "out"}]

    assert [state["address"] for state in item["states"]] == [
        "main/MAP::S1", "main/MAP::S2"]
    assert "main/MAP::StateSelection1" not in {
        state["address"] for state in item["states"]}
    first, second = item["states"]
    assert first["name"] == "S1"
    assert first["class_name"] == STATE_CLASS
    assert first["props"]["id"] == "1"
    # Пустой `value` заменяется на `text_value`.
    assert first["props"]["caption"] == "Состояние 1"

    assert len(first["objects"]) == 1
    condition = first["objects"][0]
    assert condition["address"] == "main/MAP/S1::COND"
    assert condition["name"] == "COND"
    assert condition["class_name"] == "Сравнивающее устройство"
    assert condition["kind"] == "block"
    assert condition["ports"] == [
        {"index": 0, "name": "u", "direction": "in"},
        {"index": 1, "name": "y", "direction": "out"},
    ]
    assert second["objects"] == []

    assert first["transitions"] == [{
        "from": "main/MAP::S1", "to": "main/MAP::S2",
        "wire": "main/MAP::W1", "class_name": ""}]
    assert second["transitions"] == first["transitions"]

    assert item["wires"] == [{
        "address": "main/MAP::W1",
        "from": "main/MAP::S1",
        "to": "main/MAP::S2",
        "kind": "wire",
        "class_name": "",
    }]

    packed = json.dumps(data, ensure_ascii=False)
    assert "<object" not in packed and "<?xml" not in packed
    assert "sha-init" not in packed and "sha-page" not in packed


@pytest.mark.anyio
async def test_address_filter_accepts_map_and_container():
    ref = model_store.store(_model(), bound=False)

    by_map = await _query(ref, {"address": "main::MAP"})
    assert by_map["evidence"]["items_total"] == 1
    assert len(by_map["items"]) == 1

    by_container = await _query(ref, {"address": "main/MAP"})
    assert by_container["items"][0]["address"] == "main::MAP"

    missing = await _query(ref, {"address": "main::OTHER"})
    assert missing["items"] == []
    assert missing["evidence"]["items_total"] == 0
    assert missing["truncated"] is False


@pytest.mark.anyio
async def test_include_props_false_hides_values():
    ref = model_store.store(_model(), bound=False)
    data = await _query(ref, {"include_props": False})

    item = data["items"][0]
    assert item["props"] == {}
    assert item["states"][0]["props"] == {}
    assert data["evidence"]["include_props"] is False
    assert "Автомат" not in json.dumps(data, ensure_ascii=False)


@pytest.mark.anyio
async def test_no_state_machines_is_empty_not_error():
    obj = _object("k", "main::K", "c0", "K", "Константа", 0)
    meta = ModelMeta(
        ir_schema="1.0", primary_source=SourceKind.XPRT,
        source_set=(SourceKind.XPRT,), source_hashes={},
        structure_hash="h", content_hash="c")
    model = ModelIR(
        meta=meta,
        containers=(_container("c0", "main", ContainerKind.PROJECT, "main",
                               object_ids=("k",)),),
        objects=(obj,))
    ref = model_store.store(model, bound=False)

    data = await _query(ref)
    assert data["items"] == []
    assert data["evidence"]["items_total"] == 0
    assert data["evidence"]["unknown_total"] == 0
    assert data["evidence"]["sources"] == ["xprt"]
    assert "coverage" in data["evidence"]
    assert data["truncated"] is False
    assert data["unknown"] == []


@pytest.mark.anyio
async def test_limit_truncates_states_wires_and_objects():
    map_obj = _object("map1", "main::MAP", "c0", "MAP", MAP_CLASS, 0)
    states = []
    for index in range(3):
        states.append(_object(
            f"s{index}", f"main/MAP::S{index}", "c1", f"S{index}",
            STATE_CLASS, index))
    objects = [
        _object("a", "main/MAP/S0::A", "c2", "A", "Усилитель", 0),
        _object("b", "main/MAP/S0::B", "c2", "B", "Усилитель", 1),
        _object("sel0", "main/MAP::SEL0", "c1", "SEL0",
                "Блок выбора состояний", 3),
        _object("sel1", "main/MAP::SEL1", "c1", "SEL1",
                "Блок выбора состояний", 4),
    ]
    wires = (
        _wire("w1", "main/MAP::W1", "c1", "s0", "s1", 0),
        _wire("w2", "main/MAP::W2", "c1", "s1", "s2", 1),
    )
    containers = (
        _container("c0", "main", ContainerKind.PROJECT, "main",
                   object_ids=("map1",)),
        _container("c1", "main/MAP", ContainerKind.SUBMODEL, "MAP",
                   parent_object_id="map1",
                   object_ids=("s0", "s1", "s2", "sel0", "sel1"),
                   wire_ids=("w1", "w2")),
        _container("c2", "main/MAP/S0", ContainerKind.SUBMODEL, "S0",
                   parent_object_id="s0", object_ids=("a", "b")),
    )
    meta = ModelMeta(
        ir_schema="1.0", primary_source=SourceKind.XPRT,
        source_set=(SourceKind.XPRT,), source_hashes={},
        structure_hash="h", content_hash="c")
    model = ModelIR(meta=meta, containers=containers,
                    objects=(map_obj, *states, *objects), wires=wires)
    ref = model_store.store(model, bound=False)

    data = await _query(ref, {"limit": 1})
    item = data["items"][0]
    assert len(item["states"]) == 1
    assert len(item["states"][0]["objects"]) == 1
    assert len(item["states"][0]["transitions"]) == 1
    assert len(item["wires"]) == 1
    assert len(item["objects"]) == 1
    assert item["objects"][0]["address"] == "main/MAP::SEL0"
    assert item["truncated"] is True
    assert data["truncated"] is True
    assert data["evidence"]["states_total"] == 3
    assert data["evidence"]["wires_total"] == 2


@pytest.mark.anyio
async def test_limit_out_of_range_is_rejected():
    ref = model_store.store(_model(), bound=False)
    text = await _error("query_model", {
        "model_ref": ref, "query": "state_machines",
        "arguments": {"limit": 0}})
    assert "1..200" in text
