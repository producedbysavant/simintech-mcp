"""Батчевые операции контура: типизированный план, сборка тела, readback.

Модуль собирает несколько правок в один скрипт страницы и разбирает ответ
контура. Контур в режиме метаданных (`page_script.run_metadata`): расчёт не
запускается, роста модельного времени никто не ждёт, но модельное время
сбрасывается. Проект перед правкой обязан быть остановлен: гейт
`page_script.require_stopped` вызывается здесь, если передан проект.

Тело идёт в секцию `initialization`, которую добавляет мост
(`ScriptBridge.run_page_script_init`). Внутри тела результат пишется через
дескриптор контура `fid`: строки управления начинаются случайной меткой
токена (`<token>|<номер>|...`), поэтому эхо значений пользователя не путается
с разбором. Значения строк читаются обратно маркерами `V`/`E`: переводы строк
в них допустимы, а подтверждение идёт по фактическому значению, а не по
флагу `setprop*`.

Ограждения до запуска:

* опасное сочетание создания (`createmodel`) и `removeprimitiv` в одном
  прогоне отвергается: вендорская сборка падает на нём access violation;
* длина тела ограничена бюджетом (`SCRIPT_BUDGET_CHARS`, около 5 КБ предел
  скрипта страницы), пачки режутся до первого запуска; слишком большая одна
  операция отвергается до записи;
* строки экранируются `block_script.runtime_literal`, переводы строк
  нормализуются `block_script.normalize_script`.

Порядок `setpropformula` до `setprop` для одной пары «блок, свойство»
обеспечивается построителем: `setprop` под живой формулой маскируется, и
перестановка пары в обратном порядке дала бы молча неверное значение.
"""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass
from typing import (Any, Dict, List, Optional, Sequence, Tuple, Union,
                    cast)

from fastmcp.exceptions import ToolError
from simintech_api.script_probe import (
    OUTCOME_MODEL_NOT_RUNNING,
    OUTCOME_OK,
    ContourOutcome,
)


#: Бюджет тела одного прогона. Предел скрипта страницы около 5 КБ; обвязка
#: моста добавляет около 300 символов, поэтому 4500 оставляют запас.
SCRIPT_BUDGET_CHARS = 4500

#: Предел числа операций в одном вызове: защита COM-потока и памяти.
MAX_BATCH_OPS = 512

#: Метка токена: латиница и цифры, чтобы не требовать экранирования.
_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*")

#: Символы, которые `runtime_literal` превращает в переводы строк.
_BREAKS = re.compile("[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")


class ContourPlanError(ValueError):
    """Отказ плана до запуска контура: опасное сочетание, предел, формат."""


def runtime_literal(text: str) -> str:
    """Литерал рантайма из `block_script` (ленивый импорт без цикла)."""
    from .tools.block_script import runtime_literal as _impl
    return _impl(text)


def normalize_script(text: str) -> str:
    """Нормализация переводов строк `block_script` (ленивый импорт)."""
    from .tools.block_script import normalize_script as _impl
    return _impl(text)


def require_stopped(project: Any, token: str, what: str) -> None:
    """Гейт остановленного проекта из `page_script` (ленивый импорт)."""
    from .tools.page_script import require_stopped as _impl
    _impl(project, token, what)


def refuse_contour_failure(outcome: ContourOutcome, **kwargs: Any) -> None:
    """Маппер несделанных исходов `page_script` (ленивый импорт)."""
    from .tools.page_script import refuse_contour_failure as _impl
    _impl(outcome, **kwargs)


def run_metadata(body: str, *, failed: str) -> Tuple[ContourOutcome, str]:
    """Прогон режима метаданных `page_script` (точка подмены в тестах)."""
    from .tools.page_script import run_metadata as _impl
    return _impl(body, failed=failed)


def run_contour(body: str, *, failed: str) -> Tuple[ContourOutcome, str]:
    """Прогон контура `page_script` (точка подмены в тестах)."""
    from .tools.page_script import run_contour as _impl
    return _impl(body, failed=failed)


@dataclass(frozen=True)
class SetProp:
    """`setprop(block, name, value)` числовым/логическим значением."""

    block_id: int
    name: str
    value: Union[int, float, bool]


@dataclass(frozen=True)
class SetPropFormula:
    """`setpropformula(block, name, formula)` - запись в «Формулу»."""

    block_id: int
    name: str
    formula: str


@dataclass(frozen=True)
class SetPropAsString:
    """`setpropasstring(block, name, value)` - строковое свойство."""

    block_id: int
    name: str
    value: str


@dataclass(frozen=True)
class SetPosition:
    """Перемещение блока: первая точка `setobjpoint` - центр блока."""

    block_id: int
    x: float
    y: float


@dataclass(frozen=True)
class InitObject:
    """`initobject(block)`: пересборка пинов и производных свойств."""

    block_id: int


@dataclass(frozen=True)
class Rename:
    """Переименование блока по id через `setpropasstring("Name")`.

    Перед записью тело читает имя и пишет его только при совпадении с `old`:
    устаревшее имя не перетирается. Readback возвращает имя до и после.
    """

    block_id: int
    old: str
    new: str


@dataclass(frozen=True)
class NormalizeWire:
    """`normalizewire(wire_ids...)`: трассировка линий одним вызовом."""

    wire_ids: Tuple[int, ...]

    def __post_init__(self) -> None:
        # Принимаем и одиночный id, и список: конструктор остаётся удобным
        # для вызывающих, а план хранит кортеж.
        raw: Any = self.wire_ids
        if isinstance(raw, int) and not isinstance(raw, bool):
            raw = (raw,)
        elif isinstance(raw, list):
            raw = tuple(cast(List[Any], raw))  # type: ignore[redundant-cast]
        if not isinstance(raw, tuple):
            raise ContourPlanError(
                "NormalizeWire: нужен id линии или кортеж id.")
        object.__setattr__(self, "wire_ids", raw)

    @classmethod
    def of(cls, *wire_ids: int) -> "NormalizeWire":
        return cls(tuple(wire_ids))


@dataclass(frozen=True)
class RemovePrimitive:
    """`removeprimitiv(block_id)`: снятие объекта отдельным прогоном.

    Сочетание с `CreateModel` в одном прогоне запрещено: среда падает
    access violation. Удаление блока в одном прогоне с созданием не
    допускается построителем.
    """

    block_id: int


@dataclass(frozen=True)
class CreateModel:
    """`createmodel` по декларативному тексту модели."""

    model_text: str


ContourOp = Union[
    SetProp,
    SetPropFormula,
    SetPropAsString,
    SetPosition,
    InitObject,
    Rename,
    NormalizeWire,
    RemovePrimitive,
    CreateModel,
]


@dataclass(frozen=True)
class OpResult:
    """Итог одной операции: статус и фактический readback."""

    index: int
    op: ContourOp
    status: str
    before: Optional[str] = None
    after: Optional[str] = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True)
class BatchRun:
    """Один прогон контура: тело, исход и разобранные результаты."""

    index: int
    token: str
    body: str
    outcome_kind: str
    results: Tuple[OpResult, ...]
    restored_script: str = ""
    error: str = ""


@dataclass(frozen=True)
class BatchResult:
    """Итог `run_batch` по всем пачкам."""

    ok: bool
    batches: Tuple[BatchRun, ...]
    results: Tuple[OpResult, ...]
    error: str = ""

    @property
    def applied(self) -> Tuple[OpResult, ...]:
        return tuple(item for item in self.results if item.ok)

    @property
    def failed(self) -> Tuple[OpResult, ...]:
        return tuple(item for item in self.results if not item.ok)

    @property
    def applied_count(self) -> int:
        return len(self.applied)

    @property
    def contour_calls(self) -> int:
        return len(self.batches)


def new_token(prefix: str = "CP") -> str:
    """Уникальная метка разбора ответа: латиница и цифры."""
    return prefix + uuid.uuid4().hex[:10]


def _check_id(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ContourPlanError(f"{what}: id должен быть положительным целым, "
                               f"получено {value!r}.")
    return value


def _check_prop_name(name: Any) -> str:
    if not isinstance(name, str) or not name:
        raise ContourPlanError(
            f"имя свойства должно быть непустой строкой, получено {name!r}.")
    if "\x00" in name or "\r" in name or "\n" in name:
        raise ContourPlanError(
            f"имя свойства содержит недопустимый символ: {name!r}.")
    return name


def _check_text(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise ContourPlanError(f"{what}: ожидается строка, "
                               f"получено {value!r}.")
    if "\x00" in value:
        raise ContourPlanError(f"{what}: нулевой символ недопустим.")
    return value


def _check_line_text(value: Any, what: str) -> str:
    text = _check_text(value, what)
    if "\r" in text or "\n" in text or _BREAKS.search(text):
        raise ContourPlanError(
            f"{what}: перевод строки недопустим в однострочном значении.")
    if not text:
        raise ContourPlanError(f"{what}: пустое значение недопустимо.")
    return text


def _check_float(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContourPlanError(f"{what}: ожидается число, получено {value!r}.")
    number = float(value)
    if not math.isfinite(number):
        raise ContourPlanError(
            f"{what}: число должно быть конечным, получено {value!r}.")
    return number


def _number_literal(value: Any, what: str) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    number = _check_float(value, what)
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    return f"{number:.12g}"


def _is_create(op: ContourOp) -> bool:
    return isinstance(op, CreateModel)


def _is_remove(op: ContourOp) -> bool:
    return isinstance(op, RemovePrimitive)


def _validate_op(op: ContourOp) -> None:
    if isinstance(op, SetProp):
        _check_id(op.block_id, "SetProp")
        _check_prop_name(op.name)
        if isinstance(op.value, bool):
            return
        if isinstance(op.value, int):
            return
        _check_float(op.value, "SetProp.value")
    elif isinstance(op, SetPropFormula):
        _check_id(op.block_id, "SetPropFormula")
        _check_prop_name(op.name)
        _check_text(op.formula, "SetPropFormula.formula")
    elif isinstance(op, SetPropAsString):
        _check_id(op.block_id, "SetPropAsString")
        _check_prop_name(op.name)
        _check_text(op.value, "SetPropAsString.value")
    elif isinstance(op, SetPosition):
        _check_id(op.block_id, "SetPosition")
        _check_float(op.x, "SetPosition.x")
        _check_float(op.y, "SetPosition.y")
    elif isinstance(op, InitObject):
        _check_id(op.block_id, "InitObject")
    elif isinstance(op, Rename):
        _check_id(op.block_id, "Rename")
        _check_line_text(op.old, "Rename.old")
        _check_line_text(op.new, "Rename.new")
    elif isinstance(op, NormalizeWire):
        if not op.wire_ids:
            raise ContourPlanError(
                "NormalizeWire: нужен хотя бы один id линии.")
        for wire_id in op.wire_ids:
            _check_id(wire_id, "NormalizeWire")
    elif isinstance(op, RemovePrimitive):
        _check_id(op.block_id, "RemovePrimitive")
    else:
        # После остальных ветвей union остаётся CreateModel; проверка нужна
        # только на случай вызова из нетипизированного кода.
        if not isinstance(op, CreateModel):  # pyright: ignore
            raise ContourPlanError(f"неизвестная операция контура: {op!r}.")
        _check_text(op.model_text, "CreateModel.model_text")
        if not op.model_text.strip():
            raise ContourPlanError("CreateModel: текст модели пуст.")


def _validate_ops(ops: Sequence[ContourOp]) -> None:
    if len(ops) > MAX_BATCH_OPS:
        raise ContourPlanError(
            f"операций {len(ops)} больше предела {MAX_BATCH_OPS} за вызов; "
            "разбейте работу на части.")
    for op in ops:
        _validate_op(op)
    if any(_is_create(op) for op in ops) and any(_is_remove(op) for op in ops):
        raise ContourPlanError(
            "создание модели и removeprimitiv в одном прогоне запрещены: "
            "среда падает access violation (замеры 04.10.2026 и 06.10.2026). "
            "Выполните создание и удаление отдельными вызовами.")


def _ordered_with_indices(
        ops: Sequence[ContourOp]) -> List[Tuple[int, ContourOp]]:
    """Упорядочить `setpropformula` до `setprop` для одной пары блок-свойство.

    Остальные операции сохраняют относительный порядок; `setprop` для пары,
    у которой формула встречается позже, откладывается до этой формулы и
    выпускается сразу после неё. Индексы исходного списка сохраняются.
    """
    remaining: Dict[Tuple[int, str], int] = {}
    for op in ops:
        if isinstance(op, SetPropFormula):
            key = (op.block_id, op.name)
            remaining[key] = remaining.get(key, 0) + 1
    if not remaining:
        return list(enumerate(ops))
    ordered: List[Tuple[int, ContourOp]] = []
    deferred: Dict[Tuple[int, str], List[Tuple[int, SetProp]]] = {}
    for index, op in enumerate(ops):
        if isinstance(op, SetProp):
            key = (op.block_id, op.name)
            if remaining.get(key, 0) > 0:
                deferred.setdefault(key, []).append((index, op))
                continue
        if isinstance(op, SetPropFormula):
            key = (op.block_id, op.name)
            ordered.append((index, op))
            remaining[key] = remaining.get(key, 0) - 1
            if remaining[key] == 0:
                ordered.extend(deferred.pop(key, []))
            continue
        ordered.append((index, op))
    for key in list(deferred):
        ordered.extend(deferred[key])
    return ordered


def _string_readback_lines(index: int, getter: str) -> List[str]:
    return [
        f'writelnutf8(fid, tk + "{index}|V");',
        f"writelnutf8(fid, {getter});",
        f'writelnutf8(fid, tk + "{index}|E");',
    ]


def _op_lines(op: ContourOp, index: int) -> List[str]:
    """Строки тела одной операции с маркерами readback."""
    if isinstance(op, SetProp):
        value = _number_literal(op.value, "SetProp.value")
        name = runtime_literal(op.name)
        return [
            f"b = {op.block_id};",
            f"setprop(b, {name}, {value});",
            f"writelnutf8(fid, tk + \"{index}|Y|\" + "
            f"getpropasstring(b, {name}));",
        ]
    if isinstance(op, SetPropFormula):
        name = runtime_literal(op.name)
        formula = runtime_literal(op.formula)
        return [
            f"b = {op.block_id};",
            f"setpropformula(b, {name}, {formula});",
            *_string_readback_lines(index, f"getpropformula(b, {name})"),
        ]
    if isinstance(op, SetPropAsString):
        name = runtime_literal(op.name)
        value = runtime_literal(normalize_script(op.value))
        return [
            f"b = {op.block_id};",
            f"setpropasstring(b, {name}, {value});",
            *_string_readback_lines(index, f"getpropasstring(b, {name})"),
        ]
    if isinstance(op, SetPosition):
        x = _number_literal(op.x, "SetPosition.x")
        y = _number_literal(op.y, "SetPosition.y")
        return [
            f"b = {op.block_id};",
            f"setobjpoint(b, 1, ({x}, {y}));",
            "pt = getobjpoint(b, 1);",
            f"writelnutf8(fid, tk + \"{index}|P|\" + floattostr(real(pt)) + "
            '"," + floattostr(imag(pt)));',
        ]
    if isinstance(op, InitObject):
        return [
            f"b = {op.block_id};",
            "initobject(b);",
            f"writelnutf8(fid, tk + \"{index}|Y|\" + "
            "inttostr(getblockportcount(b)));",
        ]
    if isinstance(op, Rename):
        old = runtime_literal(op.old)
        new = runtime_literal(op.new)
        return [
            f"b = {op.block_id};",
            'cur = getpropasstring(b, "Name");',
            f'writelnutf8(fid, tk + "{index}|B|" + cur);',
            f"if cur = {old} then "
            f'setpropasstring(b, "Name", {new});',
            f'writelnutf8(fid, tk + "{index}|A|" + '
            'getpropasstring(b, "Name"));',
        ]
    if isinstance(op, NormalizeWire):
        args = ", ".join(str(wire_id) for wire_id in op.wire_ids)
        return [
            f"normalizewire({args});",
            f'writelnutf8(fid, tk + "{index}|Y|OK");',
        ]
    if isinstance(op, RemovePrimitive):
        return [
            f"removeprimitiv({op.block_id});",
            f'writelnutf8(fid, tk + "{index}|Y|OK");',
        ]
    if isinstance(op, CreateModel):  # pyright: ignore
        text = op.model_text.strip()
        model = (text if text.startswith("(") and text.endswith(")")
                 else f"(\n{text}\n)")
        return [
            f"const model : {model};",
            "createmodel(getcurrentprojectid, model);",
            f'writelnutf8(fid, tk + "{index}|Y|OK");',
        ]
    raise ContourPlanError(f"неизвестная операция контура: {op!r}.")


def build_batch_body(ops: Sequence[ContourOp], *,
                     token: Optional[str] = None) -> str:
    """Собрать тело `initialization` для пачки операций.

    Возвращается **тело** секции, а не весь скрипт страницы: `initialization`,
    `end;` и обвязку дескриптора `fid` добавляет мост
    (`page_script.run_metadata`/`run_contour`). Пустой список даёт пустую
    строку.

    Маркеры результата используют `token` (по умолчанию случайный); если
    токен задан явно, он должен состоять из латиницы и цифр. Опасные
    сочетания отвергаются `ContourPlanError` до записи.
    """
    ordered = [op for _, op in _ordered_with_indices(ops)]
    if not ordered:
        return ""
    _validate_ops(ordered)
    actual_token = token or new_token()
    if not _TOKEN_RE.fullmatch(actual_token):
        raise ContourPlanError(
            f"токен контура должен состоять из латиницы и цифр: "
            f"{actual_token!r}.")
    lines = [f"tk = \"{actual_token}|\";"]
    for index, op in enumerate(ordered):
        lines.extend(_op_lines(op, index))
    return "\n".join(lines) + "\n"


def _chunk_ordered(
        pairs: Sequence[Tuple[int, ContourOp]], budget: int
) -> List[List[Tuple[int, ContourOp]]]:
    if budget <= 0:
        raise ContourPlanError(
            f"бюджет длины тела должен быть положительным: {budget}.")
    chunks: List[List[Tuple[int, ContourOp]]] = []
    current: List[Tuple[int, ContourOp]] = []
    for pair in pairs:
        candidate = current + [pair]
        body = build_batch_body([op for _, op in candidate])
        if len(body) <= budget:
            current = candidate
            continue
        if not current:
            raise ContourPlanError(
                f"операция {pair[1]!r} не помещается в бюджет {budget} "
                f"символов (тело {len(body)}); правка не начата.")
        chunks.append(current)
        current = [pair]
        single = build_batch_body([pair[1]])
        if len(single) > budget:
            raise ContourPlanError(
                f"операция {pair[1]!r} не помещается в бюджет {budget} "
                f"символов (тело {len(single)}); правка не начата.")
    if current:
        chunks.append(current)
    return chunks


def chunk_ops(ops: Sequence[ContourOp],
              budget: int = SCRIPT_BUDGET_CHARS) -> List[List[ContourOp]]:
    """Разбить операции на пачки, каждая в бюджете `budget` символов.

    Пачки сохраняют порядок операций; `setpropformula` для пары «блок,
    свойство» стоит раньше `setprop` и в пределах общей последовательности.
    Слишком большая одиночная операция отвергается до записи.
    """
    pairs = _ordered_with_indices(ops)
    if not pairs:
        return []
    _validate_ops([op for _, op in pairs])
    return [[op for _, op in chunk]
            for chunk in _chunk_ordered(pairs, budget)]


def staged_rename_ops(
        entries: Sequence[Tuple[int, str, str]],
        temp_names: Sequence[str]) -> List[Rename]:
    """Две фазы переименования: все во временные имена, затем в конечные.

    `entries` - тройки `(block_id, old_name, new_name)`, `temp_names` - их
    временные имена той же длины. Возвращает операции в порядке исполнения:
    сначала все `old -> temp`, потом все `temp -> new`. Такой порядок
    исключает коллизии перестановок (`a -> b`, `b -> a`) и даёт возможность
    откатиться по фактическим именам.
    """
    if len(entries) != len(temp_names):
        raise ContourPlanError(
            "число временных имён не совпадает с числом переименований.")
    first: List[Rename] = []
    second: List[Rename] = []
    for (block_id, old, new), temp in zip(entries, temp_names):
        first.append(Rename(block_id, old, temp))
        second.append(Rename(block_id, temp, new))
    return first + second


def _line_prefix(token: str, index: int) -> str:
    return f"{token}|{index}|"


def _find_text_frame(lines: Sequence[str], prefix: str) -> Optional[str]:
    begin = prefix + "V"
    end = prefix + "E"
    start = None
    for position, line in enumerate(lines):
        if line.strip() == begin:
            start = position
            break
    if start is None:
        return None
    for position in range(start + 1, len(lines)):
        if lines[position].strip() == end:
            return "\n".join(lines[start + 1:position])
    return None


def _find_prefixed(lines: Sequence[str], prefix: str) -> Optional[str]:
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix):]
    return None


def _numbers_equal(text: str, expected: Union[int, float, bool]) -> bool:
    raw = text.strip().replace(",", ".")
    if isinstance(expected, bool):
        if raw.lower() in ("true", "1"):
            return expected is True
        if raw.lower() in ("false", "0"):
            return expected is False
    try:
        actual = float(raw)
    except ValueError:
        return False
    return math.isclose(actual, float(expected), rel_tol=1e-9, abs_tol=1e-9)


def _same_text(actual: str, expected: str) -> bool:
    return normalize_script(actual) == normalize_script(expected)


def _parse_results(
        pairs: Sequence[Tuple[int, ContourOp]], token: str,
        lines: Sequence[str], *, outcome_failed: bool) -> List[OpResult]:
    results: List[OpResult] = []
    for local, (orig_index, op) in enumerate(pairs):
        prefix = _line_prefix(token, local)
        result = _parse_one(op, orig_index, prefix, lines, outcome_failed)
        results.append(result)
    return results


def _parse_one(op: ContourOp, index: int, prefix: str,
               lines: Sequence[str], outcome_failed: bool) -> OpResult:
    if isinstance(op, SetProp):
        after = _find_prefixed(lines, prefix + "Y|")
        if after is None:
            return _missing_result(op, index, outcome_failed)
        if _numbers_equal(after, op.value):
            return OpResult(index, op, "ok", after=after)
        return OpResult(index, op, "mismatch", after=after,
                        detail=f"прочитано {after!r}, ожидалось "
                               f"{op.value!r}")
    if isinstance(op, SetPropFormula):
        after = _find_text_frame(lines, prefix)
        if after is None:
            return _missing_result(op, index, outcome_failed)
        if _same_text(after, op.formula):
            return OpResult(index, op, "ok", after=after)
        return OpResult(index, op, "mismatch", after=after,
                        detail=f"формула не совпала: прочитано {after!r}")
    if isinstance(op, SetPropAsString):
        after = _find_text_frame(lines, prefix)
        if after is None:
            return _missing_result(op, index, outcome_failed)
        if _same_text(after, op.value):
            return OpResult(index, op, "ok", after=after)
        return OpResult(index, op, "mismatch", after=after,
                        detail=f"строка не совпала: прочитано {after!r}")
    if isinstance(op, SetPosition):
        after = _find_prefixed(lines, prefix + "P|")
        if after is None:
            return _missing_result(op, index, outcome_failed)
        parts = after.split(",", 1)
        if len(parts) != 2:
            return OpResult(index, op, "mismatch", after=after,
                            detail=f"координаты не разобраны: {after!r}")
        if (_numbers_equal(parts[0], op.x)
                and _numbers_equal(parts[1], op.y)):
            return OpResult(index, op, "ok", after=after)
        return OpResult(index, op, "mismatch", after=after,
                        detail=f"центр {after!r}, ожидалось "
                               f"({op.x}, {op.y})")
    if isinstance(op, InitObject):
        after = _find_prefixed(lines, prefix + "Y|")
        if after is None:
            return _missing_result(op, index, outcome_failed)
        return OpResult(index, op, "ok", after=after)
    if isinstance(op, Rename):
        before = _find_prefixed(lines, prefix + "B|")
        after = _find_prefixed(lines, prefix + "A|")
        if before is None or after is None:
            return _missing_result(op, index, outcome_failed)
        if before != op.old:
            return OpResult(index, op, "stale", before=before, after=after,
                            detail=f"имя уже изменено: сейчас {before!r}, "
                                   f"ожидалось {op.old!r}")
        if after == op.new:
            return OpResult(index, op, "ok", before=before, after=after)
        return OpResult(index, op, "failed", before=before, after=after,
                        detail=f"имя не подтверждено: запрошено {op.new!r}, "
                               f"после записи {after!r}")
    marker_ops = (NormalizeWire, RemovePrimitive, CreateModel)
    if isinstance(op, marker_ops):  # pyright: ignore
        after = _find_prefixed(lines, prefix + "Y|")
        if after is None:
            return _missing_result(op, index, outcome_failed)
        return OpResult(index, op, "ok", after=after)
    raise ContourPlanError(f"неизвестная операция контура: {op!r}.")


def _missing_result(op: ContourOp, index: int,
                    outcome_failed: bool) -> OpResult:
    if outcome_failed:
        return OpResult(index, op, "not-run",
                        detail="операция не выполнена: тело оборвалось")
    return OpResult(index, op, "no-readback",
                    detail="тело дошло до конца, но подтверждения операции "
                           "в ответе нет")


def _contour_error(outcome: ContourOutcome, *, failed: str,
                   unsure: Optional[str], project_note: str) -> str:
    try:
        refuse_contour_failure(
            outcome, failed=failed, unsure=unsure,
            project_note=project_note)
    except ToolError as exc:
        return str(exc)
    return ""


def _run_one_batch(
        pairs: Sequence[Tuple[int, ContourOp]], *, token: str, mode: str,
        failed: str, unsure: Optional[str], project_note: str,
        timeout: Any = None) -> Tuple[BatchRun, bool, str]:
    del timeout
    ops = [op for _, op in pairs]
    body = build_batch_body(ops, token=token)
    if mode == "metadata":
        outcome, restored = run_metadata(body, failed=failed)
    elif mode == "contour":
        outcome, restored = run_contour(body, failed=failed)
    else:
        raise ContourPlanError(
            f"неизвестный режим контура: {mode!r}; ожидается metadata или "
            "contour.")
    good = outcome.kind in (OUTCOME_OK, OUTCOME_MODEL_NOT_RUNNING)
    error = ""
    if not good:
        error = _contour_error(outcome, failed=failed, unsure=unsure,
                               project_note=project_note)
    results = _parse_results(
        pairs, token, outcome.lines, outcome_failed=not good)
    batch = BatchRun(index=0, token=token, body=body,
                     outcome_kind=outcome.kind, results=tuple(results),
                     restored_script=restored, error=error)
    return batch, good, error


def run_batch(
        ops: Sequence[ContourOp], *,
        budget: int = SCRIPT_BUDGET_CHARS,
        mode: str = "metadata",
        project: Any = None,
        token: Optional[str] = None,
        failed: str = "пакетная правка контуром не выполнена",
        unsure: Optional[str] = "пакетная правка не подтверждена",
        project_note: str = "Проект мог измениться частично: сверьте "
                            "состояние блоков.",
        token_label: str = "batch",
        what: str = "Правки",
        stop_on_error: bool = True) -> BatchResult:
    """Выполнить пачку операций одним или несколькими контурами.

    Режим по умолчанию `metadata`: расчёт не запускается, роста модельного
    времени нет, но **модельное время сбрасывается**. Если передан `project`,
    до запуска проверяется остановленное состояние
    (`page_script.require_stopped`); отказ придёт до записи.

    Операции режутся на пачки по `budget` символов; каждая пачка - отдельный
    прогон с собственным токеном и readback. При первом сбое контура или
    операции (если `stop_on_error`) следующие операции получают статус
    `not-run`. Возвращается `BatchResult` с результатами по исходным индексам
    и списком выполненных пачек; ошибка моста (`ToolError` из
    `run_metadata`/`run_contour`) выходит наружу как есть.
    """
    if token is not None and not _TOKEN_RE.fullmatch(token):
        raise ContourPlanError(
            f"токен контура должен состоять из латиницы и цифр: {token!r}.")
    if mode not in ("metadata", "contour"):
        raise ContourPlanError(
            f"неизвестный режим контура: {mode!r}; ожидается metadata или "
            "contour.")
    pairs = _ordered_with_indices(ops)
    if not pairs:
        return BatchResult(ok=True, batches=(), results=())
    _validate_ops([op for _, op in pairs])
    chunks = _chunk_ordered(pairs, budget)
    if project is not None:
        require_stopped(project, token_label, what)
    results_by_index: Dict[int, OpResult] = {}
    batches: List[BatchRun] = []
    first_error = ""
    stopped = False
    for batch_index, chunk in enumerate(chunks):
        if stopped:
            for orig_index, op in chunk:
                results_by_index[orig_index] = OpResult(
                    orig_index, op, "not-run",
                    detail="операция не выполнена: предыдущая пачка "
                           "завершилась ошибкой")
            continue
        actual_token = token if token is not None else new_token()
        batch, good, error = _run_one_batch(
            chunk, token=actual_token, mode=mode, failed=failed,
            unsure=unsure, project_note=project_note)
        batch = BatchRun(index=batch_index, token=batch.token,
                         body=batch.body, outcome_kind=batch.outcome_kind,
                         results=batch.results,
                         restored_script=batch.restored_script,
                         error=batch.error)
        batches.append(batch)
        for item in batch.results:
            results_by_index[item.index] = item
        if not good:
            first_error = error or failed
            if stop_on_error:
                stopped = True
            continue
        bad = [item for item in batch.results if not item.ok]
        if bad and not first_error:
            first_error = bad[0].detail
        if bad and stop_on_error:
            stopped = True
    results = tuple(
        results_by_index[index]
        for index in sorted(results_by_index)
    )
    ok = bool(results) and all(item.ok for item in results) and not first_error
    return BatchResult(ok=ok, batches=tuple(batches), results=results,
                       error=first_error)


def describe_op_result(result: OpResult) -> str:
    """Короткая строка результата операции для отчёта инструмента."""
    op = result.op
    if isinstance(op, Rename):
        subject = f"rename id={op.block_id}"
    elif isinstance(op, SetProp):
        subject = f"set_prop id={op.block_id} {op.name}"
    elif isinstance(op, SetPropFormula):
        subject = f"set_formula id={op.block_id} {op.name}"
    elif isinstance(op, SetPropAsString):
        subject = f"set_as_string id={op.block_id} {op.name}"
    elif isinstance(op, SetPosition):
        subject = f"set_position id={op.block_id}"
    elif isinstance(op, InitObject):
        subject = f"init_object id={op.block_id}"
    elif isinstance(op, NormalizeWire):
        subject = "normalize_wire " + ",".join(
            str(item) for item in op.wire_ids)
    elif isinstance(op, RemovePrimitive):
        subject = f"remove_primitive id={op.block_id}"
    else:
        subject = "create_model"
    if result.ok:
        tail = (f" (подтверждено: {_short(result.after)})"
                if result.after is not None else "")
        return f"{subject}: ok{tail}"
    detail = f" ({result.detail})" if result.detail else ""
    return f"{subject}: {result.status}{detail}"


def _short(value: Optional[str], limit: int = 80) -> str:
    if value is None:
        return ""
    compact = value.replace("\r\n", "\\n").replace("\n", "\\n")
    if len(compact) <= limit:
        return compact
    return compact[:limit - 3] + "..."


__all__ = [
    "BatchResult",
    "BatchRun",
    "ContourOp",
    "ContourPlanError",
    "CreateModel",
    "InitObject",
    "MAX_BATCH_OPS",
    "NormalizeWire",
    "OpResult",
    "RemovePrimitive",
    "Rename",
    "SCRIPT_BUDGET_CHARS",
    "SetPosition",
    "SetProp",
    "SetPropAsString",
    "SetPropFormula",
    "build_batch_body",
    "chunk_ops",
    "describe_op_result",
    "new_token",
    "run_batch",
    "staged_rename_ops",
]
