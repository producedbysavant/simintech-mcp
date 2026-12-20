"""Пакетное применение правок блоков одним или несколькими контурами.

Инструмент принимает JSON-строку списка правок и выполняет их через
`contour_plan.run_batch`: несколько операций одной пачкой идут в один скрипт
страницы, пачки режутся по бюджету длины скрипта. В режиме метаданных расчёт
не запускается, но модельное время сбрасывается; проект обязан быть
остановлен.

Поддерживаемые операции (`op`):

* `set_prop` - `block`, `name`, `value` (число/логическое значение);
* `set_formula` - `block`, `name`, `value` (строка формулы);
* `set_as_string` - `block`, `name`, `value` (строка свойства);
* `set_position` - `block`, `x`, `y` (центр блока);
* `resolve_block` - `block` (проверка адресации, без записи);
* `rename` - `block`, `new_name`;
* `init_object` - `block` (пересборка пинов);
* `normalize_wire` - `wire_id` или `wire_ids` (список id линий).

Блок адресуется именем на текущей странице (главной странице проекта) или
числовым id. Поиск идёт по свежему `PageIndex` на этапе планирования: один
скан страницы, без зависимости от общего кэша между вызовами. Результат
каждой записи подтверждается readback внутри контура; расхождение считается
ошибкой. При ошибке текст отказа содержит отчёт по применённым и
невыполненным правкам.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from fastmcp.exceptions import ToolError

from .. import runtime, session
from ..app import mcp
from ..page_index import PageIndex
from ..contour_plan import (
    ContourOp,
    ContourPlanError,
    InitObject,
    NormalizeWire,
    OpResult,
    Rename,
    SetPosition,
    SetProp,
    SetPropAsString,
    SetPropFormula,
    BatchResult,
    run_batch,
)

#: Предел числа правок за вызов.
MAX_EDITS = 512

#: Допустимые имена операций списка.
KNOWN_OPS = frozenset({
    "set_prop",
    "set_formula",
    "set_as_string",
    "set_position",
    "resolve_block",
    "rename",
    "init_object",
    "normalize_wire",
})


@dataclass
class _EditPlan:
    """Разобранная правка: исходный индекс, блок и операция контура."""

    index: int
    kind: str
    block_token: str = ""
    block_id: Optional[int] = None
    block_name: str = ""
    op: Optional[ContourOp] = None
    note: str = ""


@dataclass
class _ExecEntry:
    """Операция к запуску и её место в списке правок."""

    edit_index: int
    stage: str
    op: ContourOp


@dataclass
class _EditOutcome:
    """Итог одной правки для отчёта."""

    plan: _EditPlan
    ok: bool
    status: str
    before: Optional[str] = None
    after: Optional[str] = None
    detail: str = ""


def _token_text(value: Any, what: str) -> str:
    if isinstance(value, bool):
        raise ToolError(f"{what}: ожидается имя блока или числовой id.")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    raise ToolError(f"{what}: ожидается непустое имя блока или числовой id.")


def _property_name(item: Dict[str, Any], index: int) -> str:
    name = item.get("name", item.get("property"))
    if not isinstance(name, str) or not name.strip():
        raise ToolError(
            f"правка [{index}]: поле name должно быть непустой строкой.")
    return name


def _numeric_value(value: Any, index: int, name: str) -> float | int | bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        text = value.strip().replace(",", ".")
        try:
            parsed = float(text)
        except ValueError:
            raise ToolError(
                f"правка [{index}] {name}: значение {value!r} не число; "
                "для текста используйте set_as_string.") from None
        if "." not in text and "e" not in text.lower():
            return int(text)
        return parsed
    raise ToolError(
        f"правка [{index}] {name}: значение должно быть числом, "
        f"получено {value!r}.")


def _new_name(item: Dict[str, Any], index: int, old: str) -> str:
    raw = item.get("new_name", item.get("value"))
    if not isinstance(raw, str):
        raise ToolError(
            f"правка [{index}]: поле new_name должно быть строкой.")
    new = raw.strip()
    if not new:
        raise ToolError(
            f"правка [{index}]: новое имя для '{old}' пусто.")
    if "\n" in new or "\r" in new:
        raise ToolError(
            f"правка [{index}]: новое имя для '{old}' содержит перевод "
            "строки: имя блока - одна строка.")
    return new


def _wire_ids(item: Dict[str, Any], index: int) -> Tuple[int, ...]:
    raw = item.get("wire_ids")
    if raw is None:
        raw = item.get("wires")
    if raw is None:
        raw = item.get("wire_id", item.get("wire"))
    if raw is None:
        raise ToolError(
            f"правка [{index}] normalize_wire: нет wire_id или wire_ids.")
    if isinstance(raw, list):
        values: List[Any] = cast(List[Any], raw)  # type: ignore[redundant-cast]
    elif isinstance(raw, tuple):
        values = list(
            cast(Tuple[Any, ...], raw))  # type: ignore[redundant-cast]
    else:
        values = [raw]
    ids: List[int] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, str) and value.strip().isdecimal():
                value = int(value.strip())
            else:
                raise ToolError(
                    f"правка [{index}] normalize_wire: id линии должен "
                    f"быть целым, получено {value!r}.")
        if value <= 0:
            raise ToolError(
                f"правка [{index}] normalize_wire: id линии должен быть "
                f"положительным, получено {value}.")
        ids.append(int(value))
    if not ids:
        raise ToolError(
            f"правка [{index}] normalize_wire: список линий пуст.")
    return tuple(ids)


def _parse_edits(edits: str) -> List[Dict[str, Any]]:
    if not edits.strip():
        raise ToolError(
            "edits пуст: передайте JSON-список правок, например "
            '[{"op":"set_prop","block":"kx_0","name":"a","value":5}].')
    try:
        data = json.loads(edits)
    except json.JSONDecodeError as exc:
        raise ToolError(
            f"edits не разобран как JSON: {exc}. Ожидается список объектов "
            'вида {"op":"set_prop","block":"...","name":"...",'
            '"value":...}.') from exc
    if not isinstance(data, list):
        raise ToolError(
            "edits должен быть JSON-списком объектов, получено "
            f"{type(data).__name__}.")
    raw_items = cast(List[Any], data)  # type: ignore[redundant-cast]
    if not raw_items:
        raise ToolError("edits пуст: список правок не содержит ни одного "
                        "элемента.")
    if len(raw_items) > MAX_EDITS:
        raise ToolError(
            f"правок {len(raw_items)} больше предела {MAX_EDITS} за вызов; "
            "разбейте работу на части.")
    items: List[Dict[str, Any]] = []
    for index, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ToolError(
                f"правка [{index}]: ожидается JSON-объект, получено "
                f"{type(item).__name__}.")
        items.append(cast(Dict[str, Any], item))  # type: ignore[redundant-cast]
    return items


def _plan_edits(
        items: Sequence[Dict[str, Any]], page: Any
) -> Tuple[List[_EditPlan], PageIndex, List[str]]:
    index = PageIndex(page)
    names = [entry.name for entry in index.entries if entry.name]
    plans: List[_EditPlan] = []
    missing: List[str] = []
    for edit_index, item in enumerate(items):
        if edit_index >= MAX_EDITS:
            break
        raw_op = item.get("op")
        if not isinstance(raw_op, str) or raw_op not in KNOWN_OPS:
            raise ToolError(
                f"правка [{edit_index}]: неизвестная операция {raw_op!r}. "
                f"Допустимые: {', '.join(sorted(KNOWN_OPS))}.")
        op_name = raw_op
        if op_name == "normalize_wire":
            ids = _wire_ids(item, edit_index)
            plans.append(_EditPlan(
                index=edit_index, kind=op_name,
                op=NormalizeWire(ids)))
            continue
        block_token = _token_text(
            item.get("block"),
            f"правка [{edit_index}] {op_name}.block")
        target = index.resolve(block_token)
        if target is None:
            missing.append(f"[{edit_index}] {block_token!r}")
            continue
        block_id = index.id_of(target)
        block_name = index.name_of(target)
        if block_id is None:
            raise ToolError(
                f"правка [{edit_index}] {op_name}: у блока {block_token!r} "
                "не прочитан числовой id.")
        plan = _EditPlan(
            index=edit_index, kind=op_name, block_token=block_token,
            block_id=block_id, block_name=block_name)
        if op_name == "set_prop":
            name = _property_name(item, edit_index)
            if "value" not in item:
                raise ToolError(
                    f"правка [{edit_index}] set_prop: нет поля value.")
            prop_value = _numeric_value(item["value"], edit_index, "set_prop")
            plan.op = SetProp(block_id, name, prop_value)
        elif op_name == "set_formula":
            name = _property_name(item, edit_index)
            formula_value = item.get("value", item.get("formula"))
            if not isinstance(formula_value, str):
                raise ToolError(
                    f"правка [{edit_index}] set_formula: поле value должно "
                    "быть строкой формулы.")
            plan.op = SetPropFormula(block_id, name, formula_value)
        elif op_name == "set_as_string":
            name = _property_name(item, edit_index)
            string_value = item.get("value")
            if not isinstance(string_value, str):
                raise ToolError(
                    f"правка [{edit_index}] set_as_string: поле value должно "
                    "быть строкой.")
            plan.op = SetPropAsString(block_id, name, string_value)
        elif op_name == "set_position":
            if "x" not in item or "y" not in item:
                raise ToolError(
                    f"правка [{edit_index}] set_position: нужны оба поля x "
                    "и y.")
            if isinstance(item["x"], bool) or isinstance(item["y"], bool):
                raise ToolError(
                    f"правка [{edit_index}] set_position: координаты должны "
                    "быть числами, не логическими значениями.")
            x = _numeric_value(item["x"], edit_index, "set_position.x")
            y = _numeric_value(item["y"], edit_index, "set_position.y")
            plan.op = SetPosition(block_id, float(x), float(y))
        elif op_name == "resolve_block":
            plan.note = f"id={block_id}, имя={block_name!r}"
        elif op_name == "rename":
            new = _new_name(item, edit_index, block_name)
            if new == block_name:
                plan.note = f"имя уже '{block_name}': запись не нужна"
            else:
                plan.op = Rename(block_id, block_name, new)
        elif op_name == "init_object":
            plan.op = InitObject(block_id)
        plans.append(plan)
    if missing:
        raise ToolError(
            "блоки не найдены на главной странице: " + ", ".join(missing)
            + ". Имена сверьте через `list_blocks`; правки не начаты.")
    return plans, index, names


def _rename_checks(plans: Sequence[_EditPlan], index: PageIndex) -> None:
    renames = [plan for plan in plans
               if isinstance(plan.op, Rename)]
    if not renames:
        return
    rename_ids = {plan.block_id for plan in renames if plan.block_id}
    seen: Dict[str, int] = {}
    for plan in renames:
        assert isinstance(plan.op, Rename)
        if plan.op.new in seen:
            raise ToolError(
                f"новое имя '{plan.op.new}' назначено двум блокам "
                f"(правки [{seen[plan.op.new]}] и [{plan.index}]): карта "
                "неоднозначна.")
        seen[plan.op.new] = plan.index
        for block_id in index.name_ids(plan.op.new):
            if block_id not in rename_ids:
                raise ToolError(
                    f"новое имя '{plan.op.new}' уже занято блоком "
                    f"id={block_id}: переименование в занятое имя "
                    "отвергается. Освободите имя или выберите другое.")


def _build_exec(plans: Sequence[_EditPlan], names: Sequence[str]
                ) -> List[_ExecEntry]:
    renames = [plan for plan in plans if isinstance(plan.op, Rename)]
    if len(renames) <= 1:
        entries: List[_ExecEntry] = []
        for plan in plans:
            if plan.op is not None:
                entries.append(_ExecEntry(plan.index, "", plan.op))
        return entries
    existing = set(names)
    for plan in renames:
        assert isinstance(plan.op, Rename)
        existing.add(plan.op.new)
    stage_values: List[Tuple[_EditPlan, Rename, Rename]] = []
    for offset, plan in enumerate(renames):
        assert isinstance(plan.op, Rename)
        temp = f"__edits_{uuid.uuid4().hex[:8]}_{offset}"
        while temp in existing:
            temp = f"__edits_{uuid.uuid4().hex[:8]}_{offset}"
        existing.add(temp)
        stage_values.append((
            plan,
            Rename(plan.block_id or 0, plan.op.old, temp),
            Rename(plan.block_id or 0, temp, plan.op.new)))
    entries = []
    for plan in plans:
        if plan.op is not None and not isinstance(plan.op, Rename):
            entries.append(_ExecEntry(plan.index, "", plan.op))
    for plan, temp_op, _final in stage_values:
        entries.append(_ExecEntry(plan.index, "temp", temp_op))
    for plan, _temp_op, final_op in stage_values:
        entries.append(_ExecEntry(plan.index, "final", final_op))
    return entries


def _outcome_for_edit(plan: _EditPlan,
                      results: Dict[int, OpResult],
                      exec_positions: Dict[int, List[Tuple[str, int]]]
                      ) -> _EditOutcome:
    if plan.op is None:
        detail = plan.note or "операция чтения/проверки"
        return _EditOutcome(plan=plan, ok=True, status="ok",
                            after=plan.note, detail=detail)
    positions = exec_positions.get(plan.index, [])
    stage_results: List[Tuple[str, OpResult]] = []
    for stage, position in positions:
        found = results.get(position)
        if found is not None:
            stage_results.append((stage, found))
    if not stage_results:
        return _EditOutcome(
            plan=plan, ok=False, status="not-run",
            detail="операция не запускалась")
    if len(stage_results) == 1:
        item = stage_results[0][1]
        return _EditOutcome(
            plan=plan, ok=item.ok, status=item.status,
            before=item.before, after=item.after,
            detail=item.detail)
    temp_items = [item for stage, item in stage_results
                  if stage == "temp"]
    final_items = [item for stage, item in stage_results
                   if stage == "final"]
    if not temp_items or not final_items:
        first = stage_results[0][1]
        return _EditOutcome(
            plan=plan, ok=False, status=first.status,
            before=first.before, after=first.after,
            detail=first.detail or "переименование не завершено")
    temp_result = temp_items[0]
    final_result = final_items[0]
    ok = temp_result.ok and final_result.ok
    if temp_result.ok and final_result.ok:
        detail = final_result.detail
    elif not temp_result.ok:
        detail = f"шаг 1: {temp_result.detail or temp_result.status}"
    else:
        detail = f"шаг 2: {final_result.detail or final_result.status}"
    return _EditOutcome(
        plan=plan, ok=ok,
        status="ok" if ok else (temp_result.status
                                if not temp_result.ok
                                else final_result.status),
        before=temp_result.before,
        after=final_result.after if final_result.after is not None
        else temp_result.after,
        detail=detail)


def _short(value: Optional[str], limit: int = 80) -> str:
    if value is None:
        return ""
    compact = value.replace("\r\n", "\\n").replace("\n", "\\n")
    if len(compact) <= limit:
        return compact
    return compact[:limit - 3] + "..."


def _format_report(outcomes: Sequence[_EditOutcome],
                   batch_result: Optional[BatchResult]) -> str:
    applied = sum(1 for item in outcomes if item.ok)
    failed = len(outcomes) - applied
    batches = batch_result.contour_calls if batch_result is not None else 0
    head = (f"Правки применены: {applied} из {len(outcomes)}."
            if not failed else
            f"Правки применены не полностью: успешно {applied}, "
            f"ошибок {failed}, всего {len(outcomes)}.")
    lines = [
        head,
        f"Пачек контура: {batches}.",
        "Режим метаданных: расчёт не запускался, модельное время сброшено.",
    ]
    if batch_result is not None:
        for batch in batch_result.batches:
            outcome = batch.outcome_kind
            extra = f"; {batch.error}" if batch.error else ""
            lines.append(
                f"  пачка {batch.index + 1}: {outcome}, операций "
                f"{len(batch.results)}{extra}")
        if batch_result.error and not failed:
            lines.append(f"  Ошибка контура: {batch_result.error}")
    for item in outcomes:
        plan = item.plan
        block = (f"'{plan.block_name}' (id={plan.block_id})"
                 if plan.block_id is not None else
                 (f"'{plan.block_token}'" if plan.block_token else ""))
        mark = "ok" if item.ok else "ОШИБКА"
        detail = f"; {item.detail}" if item.detail and not item.ok else ""
        shown = ""
        if item.after is not None and item.after != plan.note:
            shown = f"; прочитано {_short(item.after)!r}"
        lines.append(
            f"  [{plan.index}] {plan.kind} {block}: {mark} "
            f"{item.status}{detail}{shown}")
    return "\n".join(lines)


@mcp.tool(title="Применить правки блоков", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def apply_edits(edits: str) -> str:
    """Применить список правок блоков одним или несколькими контурами.

    `edits` - JSON-строка списка объектов. Операции:

    * `{"op":"set_prop","block":"kx_0","name":"a","value":5}` - числовое или
      логическое «Значение» свойства;
    * `{"op":"set_formula","block":"kx_0","name":"a","value":"10"}` -
      «Формула» свойства;
    * `{"op":"set_as_string","block":"PortInput_0","name":"PortNames",`
      `"value":"in\\r\\n"}` - строковое свойство;
    * `{"op":"set_position","block":"kx_0","x":200,"y":100}` - центр блока;
    * `{"op":"resolve_block","block":"kx_0"}` - проверить адресацию блока;
    * `{"op":"rename","block":"f3","new_name":"f4"}` - переименовать блок;
    * `{"op":"init_object","block":"Signal_Block_0"}` - пересобрать пины;
    * `{"op":"normalize_wire","wire_id":12}` - трассировать линию (или
      `wire_ids` списком).

    **Меньше COM-вызовов.** Страница перечисляется один раз для поиска
    блоков; несколько операций идут одной пачкой в теле скрипта страницы
    (пачки по бюджету длины скрипта). Каждая запись подтверждается чтением
    свойства внутри того же прогона: расхождение - ошибка, а не «записано».

    **Режим метаданных.** Расчёт не запускается и роста модельного времени
    никто не ждёт, но **модельное время сбрасывается**. Проект обязан быть
    остановлен; при идущем расчёте отказ приходит до записи.

    **Опасные сочетания.** Создание модели и `removeprimitiv` этим списком
    не выполняются, а их сочетание в одном прогоне запрещено. Если хотя бы
    одна правка не подтверждена, инструмент отказывает и называет, что
    успело примениться: сверьте блоки через `list_blocks`.

    Args:
        edits: JSON-строка списка объектов правок; у каждого есть поле `op`
            и аргументы своей операции (`block`/`name`/`value`/`x`/`y`/
            `new_name`/`wire_id`/`wire_ids`), как в примерах выше.
    """
    items = _parse_edits(edits)
    project = session.ensure_project()
    page = project.get_main_page()
    plans, index, names = _plan_edits(items, page)
    _rename_checks(plans, index)
    try:
        exec_entries = _build_exec(plans, names)
        exec_ops = [entry.op for entry in exec_entries]
        batch_result: Optional[BatchResult] = None
        if exec_ops:
            batch_result = run_batch(
                exec_ops, project=project,
                token_label="apply_edits", what="Правки",
                failed="пакетная правка правок контуром не выполнена",
                unsure="пакетная правка не подтверждена",
                project_note=("Проект мог измениться частично: сверьте "
                              "состояние блоков через `list_blocks`."))
    except ContourPlanError as exc:
        raise ToolError(f"правки не применены: {exc}") from exc
    results_by_position: Dict[int, OpResult] = {}
    if batch_result is not None:
        for result in batch_result.results:
            results_by_position[result.index] = result
    exec_positions: Dict[int, List[Tuple[str, int]]] = {}
    for position, entry in enumerate(exec_entries):
        exec_positions.setdefault(entry.edit_index, []).append(
            (entry.stage, position))
    outcomes = [
        _outcome_for_edit(plan, results_by_position, exec_positions)
        for plan in plans
    ]
    report = _format_report(outcomes, batch_result)
    all_ok = (all(item.ok for item in outcomes)
              and (batch_result is None or batch_result.ok))
    if not all_ok:
        if batch_result is not None:
            contour_errors = [batch.error for batch in batch_result.batches
                              if batch.error]
            if contour_errors:
                report += "\nОшибка контура: " + "; ".join(contour_errors)
        raise ToolError(report)
    return report
