"""Типизированный план контура: тело, пачки, readback и запреты."""

from __future__ import annotations

import re

import pytest
from fastmcp.exceptions import ToolError
from simintech_api.script_probe import (
    OUTCOME_NOT_COMPILED,
    OUTCOME_OK,
    ContourOutcome,
)

from simintech_mcp import contour_plan
from simintech_mcp.contour_plan import (
    CreateModel,
    InitObject,
    NormalizeWire,
    Rename,
    RemovePrimitive,
    SetPosition,
    SetProp,
    SetPropAsString,
    SetPropFormula,
    build_batch_body,
    chunk_ops,
    run_batch,
    staged_rename_ops,
)


def _token_of(body: str) -> str:
    found = re.search(r'tk = "([A-Za-z0-9]+)\|"', body)
    assert found, f"в теле нет метки токена: {body!r}"
    return found.group(1)


def _parse_rename_body(body: str, token: str) -> list[str]:
    """Ответ тела переименования: B old и A new для каждой операции."""
    lines: list[str] = []
    pattern = re.compile(
        r'b = (\d+);\n'
        r'cur = getpropasstring\(b, "Name"\);\n'
        r'writelnutf8\(fid, tk \+ "(\d+)\|B\|" \+ cur\);\n'
        r'if cur = "(.+?)" then setpropasstring\(b, "Name", "(.+?)"\);\n'
        r'writelnutf8\(fid, tk \+ "\2\|A\|" \+ '
        r'getpropasstring\(b, "Name"\)\);'
    )
    for match in pattern.finditer(body):
        index, old, new = match.group(2), match.group(3), match.group(4)
        lines += [f"{token}|{index}|B|{old}", f"{token}|{index}|A|{new}"]
    return lines


class _State:
    def __init__(self, value: int) -> None:
        self.value = value

    def get_state(self) -> int:
        return self.value


class _Project:
    def __init__(self, state: int = 0) -> None:
        self._state = _State(state)

    def simulation(self) -> _State:
        return self._state


def test_body_escapes_strings_and_uses_readback_frames():
    value = 'a"b\r\nc\u2028d'
    body = build_batch_body(
        [SetPropAsString(3, "PortNames", value)], token="CPT")

    assert 'tk = "CPT|";' in body
    assert 'setpropasstring(b, "PortNames", ' in body
    assert "chr(34)" in body
    assert "chr(13) + chr(10)" in body
    assert 'writelnutf8(fid, tk + "0|V");' in body
    assert 'writelnutf8(fid, tk + "0|E");' in body
    assert 'getpropasstring(b, "PortNames")' in body


def test_formula_is_built_before_value_for_same_property():
    body = build_batch_body(
        [SetProp(3, "a", 5), SetPropFormula(3, "a", "10")], token="CPT")

    formula = body.index("setpropformula(b, \"a\", \"10\")")
    value = body.index('setprop(b, "a", 5)')
    assert formula < value, body


def test_create_and_remove_in_one_run_is_rejected_before_write():
    ops = [CreateModel('x: (type="Константа");'), RemovePrimitive(1)]

    with pytest.raises(contour_plan.ContourPlanError) as exc:
        build_batch_body(ops, token="CPT")
    assert "removeprimitiv" in str(exc.value)

    with pytest.raises(contour_plan.ContourPlanError):
        chunk_ops(ops, 4500)


def test_chunk_ops_respects_budget_and_keeps_order():
    ops = [Rename(index, f"f{index}", f"g{index}")
           for index in range(1, 12)]
    chunks = chunk_ops(ops, 300)

    assert len(chunks) > 1
    for chunk in chunks:
        assert len(build_batch_body(chunk)) <= 300
    flat = [op for chunk in chunks for op in chunk]
    assert [op.block_id for op in flat] == [op.block_id for op in ops]

    with pytest.raises(contour_plan.ContourPlanError) as exc:
        chunk_ops([SetPropAsString(1, "x", "y" * 1000)], 300)
    assert "не помещается" in str(exc.value)


def test_oversized_operation_is_rejected_before_any_contour(monkeypatch):
    calls: list[str] = []

    def fake(body: str, *, failed: str):
        calls.append(body)
        return ContourOutcome(OUTCOME_OK, []), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    with pytest.raises(contour_plan.ContourPlanError):
        run_batch([SetPropAsString(1, "x", "y" * 1000)], budget=300)
    assert calls == []


def test_run_batch_confirms_numeric_and_rename_readback(monkeypatch):
    calls: list[str] = []

    def fake(body: str, *, failed: str):
        calls.append(body)
        token = _token_of(body)
        lines: list[str] = []
        numeric = re.compile(
            r'b = (\d+);\nsetprop\(b, "([^"]+)", (\d+)\);\n'
            r'writelnutf8\(fid, tk \+ "(\d+)\|Y\|" \+ '
            r'getpropasstring\(b, "([^"]+)"\)\);'
        )
        for match in numeric.finditer(body):
            lines.append(
                f"{token}|{match.group(4)}|Y|{match.group(3)}")
        lines += _parse_rename_body(body, token)
        return ContourOutcome(OUTCOME_OK, lines), "old-script"

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    ops = [SetProp(3, "a", 5), SetProp(3, "b", 7),
           Rename(4, "f3", "f4")]
    result = run_batch(ops)

    assert result.ok
    assert result.applied_count == 3
    assert result.contour_calls == 1
    assert result.batches[0].restored_script == "old-script"
    assert [item.status for item in result.results] == ["ok"] * 3
    assert result.results[2].before == "f3"
    assert result.results[2].after == "f4"
    assert len(calls) == 1


def test_run_batch_parses_text_frames_and_position(monkeypatch):
    ops = [
        SetPropFormula(3, "a", "10"),
        SetPropAsString(3, "PortNames", "in\r\nout\r\n"),
        SetPosition(3, 10.5, 20.0),
        InitObject(3),
        NormalizeWire.of(9, 10),
    ]

    def fake(body: str, *, failed: str):
        token = _token_of(body)
        lines = [
            f"{token}|0|V", "10", f"{token}|0|E",
            f"{token}|1|V", "in", "out", "", f"{token}|1|E",
            f"{token}|2|P|10.5,20",
            f"{token}|3|Y|2",
            f"{token}|4|Y|OK",
        ]
        return ContourOutcome(OUTCOME_OK, lines), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    result = run_batch(ops)

    assert result.ok, result
    assert result.results[0].after == "10"
    assert result.results[1].after == "in\nout\n"
    assert result.results[2].after == "10.5,20"
    assert result.results[3].after == "2"
    assert result.results[4].after == "OK"


@pytest.mark.parametrize("before,after,status", [
    ("f9", "f9", "stale"),
    ("f3", "f3", "failed"),
    ("f3", "f4", "ok"),
])
def test_run_batch_reports_rename_status(monkeypatch, before, after, status):
    def fake(body: str, *, failed: str):
        token = _token_of(body)
        return ContourOutcome(OUTCOME_OK, [
            f"{token}|0|B|{before}",
            f"{token}|0|A|{after}",
        ]), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    result = run_batch([Rename(4, "f3", "f4")])

    assert result.results[0].status == status
    assert result.ok is (status == "ok")


def test_run_batch_reports_contour_failure_without_raising(monkeypatch):
    def fake(body: str, *, failed: str):
        return ContourOutcome(OUTCOME_NOT_COMPILED, []), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    result = run_batch([SetProp(3, "a", 5)])

    assert not result.ok
    assert result.batches[0].outcome_kind == OUTCOME_NOT_COMPILED
    assert "не собралось" in result.error
    assert result.results[0].status == "not-run"


def test_run_batch_metadata_mode_and_stopped_gate(monkeypatch):
    seen: list[str] = []

    def fake_meta(body: str, *, failed: str):
        seen.append("metadata")
        token = _token_of(body)
        return ContourOutcome(OUTCOME_OK, [f"{token}|0|Y|5"]), ""

    def fake_contour(body: str, *, failed: str):
        seen.append("contour")
        return ContourOutcome(OUTCOME_OK, []), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake_meta)
    monkeypatch.setattr(contour_plan, "run_contour", fake_contour)

    result = run_batch([SetProp(3, "a", 5)], project=_Project(0))
    assert result.ok
    assert seen == ["metadata"]

    with pytest.raises(ToolError) as exc:
        run_batch([SetProp(3, "a", 5)], project=_Project(3))
    assert "не в остановленном состоянии" in str(exc.value)
    assert seen == ["metadata"]


def test_staged_rename_31_blocks_fit_three_contours(monkeypatch):
    calls: list[str] = []

    def fake(body: str, *, failed: str):
        calls.append(body)
        token = _token_of(body)
        return ContourOutcome(OUTCOME_OK,
                              _parse_rename_body(body, token)), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    entries = [(index + 1, f"f{index}", f"g{index}")
               for index in range(31)]
    temps = [f"__rename_test_{index}" for index in range(31)]
    ops = staged_rename_ops(entries, temps)

    assert len(ops) == 62
    assert all(isinstance(op, Rename) for op in ops)
    assert [op.new for op in ops[:31]] == temps
    assert [op.new for op in ops[31:]] == [f"g{i}" for i in range(31)]

    result = run_batch(ops)
    assert result.ok
    assert len(calls) <= 3
    assert result.contour_calls == len(calls)


def test_run_batch_stops_after_failed_chunk(monkeypatch):
    calls: list[str] = []

    def fake(body: str, *, failed: str):
        calls.append(body)
        token = _token_of(body)
        if len(calls) == 1:
            return ContourOutcome(
                OUTCOME_OK, _parse_rename_body(body, token)), ""
        # Вторая пачка: имя не подтвердилось.
        lines = []
        for match in re.finditer(r'writelnutf8\(fid, tk \+ "(\d+)\|B\|"',
                                 body):
            index = match.group(1)
            lines += [f"{token}|{index}|B|f1",
                      f"{token}|{index}|A|f1"]
        return ContourOutcome(OUTCOME_OK, lines), ""

    monkeypatch.setattr(contour_plan, "run_metadata", fake)
    long_old = "f" + "x" * 120
    long_new = "g" + "x" * 120
    ops = [Rename(index, long_old, long_new) for index in range(1, 5)]
    chunks = chunk_ops(ops, 500)
    assert len(chunks) >= 3

    result = run_batch(ops, budget=500)

    assert not result.ok
    assert len(calls) == 2
    statuses = [item.status for item in result.results]
    assert statuses[0] == "ok"
    assert statuses[1] == "stale"
    assert all(status == "not-run" for status in statuses[2:])
