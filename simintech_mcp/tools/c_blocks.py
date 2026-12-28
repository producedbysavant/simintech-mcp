"""Блоки на Си: свойства загрузчика, порты, сборка и кодогенерация.

Вендорский путь: контакты в проекте кодогенерации задают внешние переменные
DLL (`input:N`/`out:N`), генератор делает DLL, а блок «Внешняя DLL»
загружает её в рабочем проекте. Здесь собраны операции, которых не хватало
агенту:

* `add_block_property` - добавить свойство или параметр блока через
  `addproperty`/`addparameter` в режиме метаданных;
* `c_block_ports` - создать порты загрузчика через `SetPortCount`;
* `c_block_embed` - поставить «Внешняя DLL», заполнить свойства и порты;
* `c_block_build` - собрать подготовленный C-проект разрешённым компилятором;
* `c_block_generate` - headless `//cgloadconfig` и `/gencode` штатным mmain.

Контакты задают **имена** внешних переменных, но не создают порты блока
«Внешняя DLL»: порты появляются только через `SetPortCount`. Живой замер
08.12.2026: каждый входной порт обязан быть соединён, иначе `ProjectStart`
остаётся в состоянии 0 без сообщения об ошибке.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Dict, List, Optional, Tuple

from fastmcp.exceptions import ToolError
from simintech_api import Block, Page
from simintech_api.cli_runner import CLIAdapter

from .. import runtime, session
from ..app import mcp
from .block_script import runtime_literal
from .blocks import missing_block, resolve_block
from .page_script import (activate_or_refuse, refuse_contour_failure,
                          require_stopped, run_metadata)


#: Предел портов одного вызова: каждый порт - отдельный COM-вызов
#: `SetPortCount`, и сотня портов занимает поток надолго.
MAX_C_BLOCK_PORTS = 64

#: Предел переменных слоя в одном `c_block_embed`: каждая переменная - один
#: прогон моста, и словарь на сотни имён занял бы COM-поток надолго.
MAX_C_BLOCK_PROPERTIES = 64

#: `mmain.exe` падает на завершении с 0xC0000005 даже после успешной
#: команды. Ориентир - артефакты, а не код возврата.
MMAIN_TEARDOWN_CRASH = 3221225477

#: Зарезервированные имена устройств Windows. Проверяются по основе до первой
#: точки: `NUL.tar.gz` и `CON.foo.dll` равны устройствам `NUL` и `CON`.
DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)})


#: Типы данных `addproperty`/`addparameter` из справки SimInTech.
DT_TYPES = {
    0: "вещественное", 1: "целое", 2: "двоичное", 3: "цвет",
    4: "строка", 5: "массив", 6: "растровое изображение", 7: "шрифт",
    8: "текст", 9: "стиль линии", 10: "стиль заливки", 11: "формат числа",
    12: "целый массив", 13: "матрица", 14: "точка", 15: "перечисление",
    16: "имя файла", 17: "имя файла базы данных", 18: "произвольные данные",
    19: "составной тип", 20: "множество", 21: "комплексное",
    22: "комплексный вектор", 23: "комплексная матрица",
    24: "внешний тип данных", 25: "команда управления",
}


def _literal(text: str) -> str:
    return runtime_literal(text)


def _value(value: float) -> str:
    return format(float(value), ".17g")


def _outdims_parts(text: str) -> List[str]:
    """Разобрать размерности из строки или массива SimInTech."""
    value = text.strip()
    if not value:
        return []
    if value.startswith("["):
        if not value.endswith("]"):
            raise ToolError(f"outdims={text!r}: нет закрывающей скобки.")
        value = value[1:-1].strip()
        if "[" in value or "]" in value:
            raise ToolError(f"outdims={text!r}: вложенные массивы не нужны.")
    elif "[" in value or "]" in value:
        raise ToolError(f"outdims={text!r}: скобки непарные.")
    parts = [part for part in re.split(r"[\s,]+", value) if part]
    if not parts:
        raise ToolError(f"outdims={text!r}: не разобрать размерности.")
    if len(parts) > MAX_C_BLOCK_PORTS:
        raise ToolError(
            f"outdims={text!r}: {len(parts)} размерностей больше предела "
            f"{MAX_C_BLOCK_PORTS}.")
    for part in parts:
        # `str.isdigit()` истинен для '²' и других Unicode-цифр, но `int('²')`
        # падает. Размерность SimInTech - только ASCII-цифры.
        if not (part.isascii() and part.isdigit()) or int(part) < 1:
            raise ToolError(
                f"outdims={text!r}: размерность {part!r} не целое > 0.")
    return parts


def _outdims_literal(text: str) -> str:
    """`outdims` в стиле SimInTech: массив `[1, 1]`, а не строка `1 1`.

    Живой замер 08.12.2026: `set_property("outdims", "1 1")` читается обратно
    как `1`, и загрузчик отдаёт нули. Массив из двух элементов работает;
    число элементов обязано совпадать с числом выходных переменных DLL.
    """
    parts = _outdims_parts(text)
    if not parts:
        return ""
    return "[" + ", ".join(parts) + "]"


def _add_property_once(page: Page, target: Block, *, name: str, caption: str,
                       formula: str, value: float, dt_type: int, kind: str,
                       index: int, what: str) -> str:
    if dt_type not in DT_TYPES:
        raise ToolError(
            f"{what}: dt_type={dt_type} неизвестен. Допустимо 0..25; "
            "0 - вещественное, 1 - целое, 4 - строка, 12 - целый массив.")
    if kind not in ("property", "parameter"):
        raise ToolError(
            f"{what}: kind={kind!r}; допустимо 'property' или 'parameter'.")
    activate_or_refuse(page, action=f"{what}: свойство не добавлено")
    token = "CP" + os.urandom(6).hex()
    begin = f"{token}_BEGIN"
    end = f"{token}_END"
    fn = "addproperty" if kind == "property" else "addparameter"
    body = (
        f'{fn}({int(target.id)}, {int(index)}, {int(dt_type)}, '
        f'{_literal(name)}, {_literal(caption)}, {_literal(formula)}, '
        f"{_value(value)});\n"
        f'writelnutf8(fid, "{begin}");\n'
        f'writelnutf8(fid, getpropasstring({int(target.id)}, {_literal(name)}));\n'
        f'writelnutf8(fid, "{end}");\n'
    )
    outcome, _restored = run_metadata(
        body, failed=f"{what}: {kind} '{name}' не добавлен")
    refuse_contour_failure(
        outcome, failed=f"{what}: {kind} не добавлен",
        unsure=f"{what}: {kind} не подтверждён",
        project_note=(f"Проект уже изменён: {kind} '{name}' мог добавиться. "
                      "Сверьте свойства через `get_block_params`."))
    read = _between(outcome.lines, begin, end)
    if read is None:
        raise ToolError(
            f"{what}: {kind} '{name}' добавлен без подтверждения: в ответе "
            "нет пары маркеров. Сверьте свойства через `get_block_params`.")
    return read.strip()


def _device_name(name: str) -> bool:
    """Имя зарезервированного устройства Windows.

    Windows сопоставляет устройство по основе до первой точки и отбрасывает
    хвостовые пробелы и точки: `NUL.tar.gz`, `CON.foo.dll` и `aux ` - те же
    устройства, что `NUL`, `CON` и `AUX`.
    """
    return name.split(".", 1)[0].rstrip(" .").upper() in DEVICE_NAMES


def _dll_path(root: str, name: str) -> str:
    """Путь DLL внутри workspace: `name` - только имя файла, без пути.

    `name` приходит от агента; `../x` или `C:\\x` увели бы запись за пределы
    рабочей папки. Проверяются и разделители Windows, и итоговый realpath:
    символическая ссылка тоже не должна вывести DLL наружу.
    """
    if (not name or name in (".", "..")
            or os.path.basename(name) != name
            or any(ch in name for ch in ("/", "\\", ":", "\x00"))):
        raise ToolError(
            f"name={name!r}: допустимо только имя файла без пути и "
            "разделителей. DLL всегда пишется в workspace.")
    if _device_name(name):
        raise ToolError(
            f"name={name!r}: зарезервированное имя устройства Windows.")
    dll = os.path.join(root, name + ".dll")
    parent = os.path.dirname(os.path.realpath(dll))
    if os.path.normcase(parent) != os.path.normcase(root):
        raise ToolError(
            f"name={name!r} выводит DLL за пределы workspace: {root!r}.")
    return dll


def _dll_reference(dll: str) -> str:
    """Проверить ссылку на DLL до записи в загрузчик.

    Загрузчик исполнит DLL в процессе mmain. Поэтому ссылка не должна быть
    UNC-путем, не должна содержать `..` и должна указывать на `.dll`.
    Абсолютный путь разрешён: его выбирает вызывающий, а запуск все равно
    требует `allow_unsafe=True`.
    """
    value = dll.strip()
    if not value or any(ord(ch) < 32 for ch in value):
        raise ToolError("dll: пустая ссылка или управляющий символ в пути.")
    if not value.lower().endswith(".dll"):
        raise ToolError(f"dll={dll!r}: ожидается файл с расширением .dll.")
    normalized = value.replace("/", "\\")
    if normalized.startswith("\\\\"):
        raise ToolError(f"dll={dll!r}: UNC и сетевые пути не принимаются.")
    if normalized.startswith("\\"):
        raise ToolError(f"dll={dll!r}: путь от корня диска не принимается.")
    parts = [part for part in normalized.split("\\") if part]
    if not parts or any(part == ".." for part in parts):
        raise ToolError(f"dll={dll!r}: переход через `..` запрещён.")
    drive = parts[0]
    if drive.endswith(":"):
        if len(drive) != 2 or not drive[0].isalpha():
            raise ToolError(f"dll={dll!r}: неверный диск в пути.")
    elif ":" in value:
        raise ToolError(f"dll={dll!r}: двоеточие допустимо только в имени диска.")
    if _device_name(parts[-1]):
        raise ToolError(f"dll={dll!r}: зарезервированное имя устройства.")
    return value


def _between(lines: List[str], begin: str, end: str) -> Optional[str]:
    try:
        start = lines.index(begin)
    except ValueError:
        return None
    try:
        stop = lines.index(end, start + 1)
    except ValueError:
        return None
    return "\n".join(lines[start + 1:stop])


def _port_limits(inputs: int, outputs: int, what: str) -> None:
    for label, value in (("входов", inputs), ("выходов", outputs)):
        if not 0 <= value <= MAX_C_BLOCK_PORTS:
            raise ToolError(
                f"{what}: {label} {value} вне пределов 0.."
                f"{MAX_C_BLOCK_PORTS}.")


def _read_ports(target: Block, total: int) -> Tuple[List[int], List[int]]:
    """Режимы и стороны всех портов блока по общему индексу."""
    modes: List[int] = []
    sides: List[int] = []
    for index in range(total):
        info = target.get_block_port(index).get_info()
        modes.append(int(info.mode))
        sides.append(int(info.side))
    return modes, sides


def _set_ports_once(target: Block, *, inputs: int, outputs: int,
                    what: str) -> str:
    """Довести порты до `inputs` входов и `outputs` выходов без сброса блока.

    `SetPortCount` принимает **общее** число портов, а `DefaultMode` задаёт
    режим только новым портам. Прежний цикл с `SetPortCount(1)` срезал уже
    созданные порты до одного и молча терял их линии. Здесь прежние порты
    сохраняются: недостающие добавляются в конец, лишние снимаются одним
    вызовом с уменьшением. Смена роли существующего порта не поддержана:
    такой запрос отвергается до COM, а не пересобирает блок вслепую.

    Линии удалённых портов снимаются из `session.WIRES`, иначе расстановка
    работала бы по связям, которых в модели уже нет.
    """
    _port_limits(inputs, outputs, what)
    wanted_total = inputs + outputs
    client = session.ensure_client()
    try:
        name = str(target.get_name())
    except Exception:                                            # noqa: BLE001
        name = ""
    try:
        current_total = int(target.get_port_count())
        modes, _sides = _read_ports(target, current_total)
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"{what}: порты не прочитаны ({type(exc).__name__}: {exc}); "
            "порты не менялись.") from exc
    actual_in = modes.count(0)
    actual_out = modes.count(1)
    note = ""
    try:
        if current_total == wanted_total:
            if (actual_in, actual_out) != (inputs, outputs):
                raise ToolError(
                    f"{what}: сейчас {actual_in} входов и {actual_out} "
                    f"выходов, а запрошено {inputs} и {outputs}. Смена роли "
                    "существующего порта не поддержана: пересоберите блок "
                    "(`c_block_embed`) или снимите лишние порты отдельным "
                    "прогоном.")
        elif current_total < wanted_total:
            other = current_total - actual_in - actual_out
            need_in = inputs - actual_in
            need_out = outputs - actual_out
            if other or need_in < 0 or need_out < 0:
                raise ToolError(
                    f"{what}: сейчас {actual_in} входов и {actual_out} "
                    f"выходов (портов {current_total}), запрошено {inputs} и "
                    f"{outputs}. Добавлением портов это не исправить: смена "
                    "роли существующего порта не поддержана, пересоберите "
                    "блок (`c_block_embed`).")
            index = current_total
            for _ in range(need_in):
                index += 1
                client.call("SetPortCount", int(target.id), index, 0, 0, 0)
            for _ in range(need_out):
                index += 1
                client.call("SetPortCount", int(target.id), index, 1, 0, 1)
        else:
            kept = modes[:wanted_total]
            if (kept.count(0), kept.count(1)) != (inputs, outputs):
                raise ToolError(
                    f"{what}: уменьшение до {wanted_total} портов удалило бы "
                    f"порты не тех ролей (сейчас {actual_in} входов и "
                    f"{actual_out} выходов, запрошено {inputs} и {outputs}). "
                    "Пересоберите блок (`c_block_embed`).")
            if wanted_total == 0:
                raise ToolError(
                    f"{what}: удаление всех портов не поддержано; оставьте "
                    "хотя бы один порт или пересоберите блок.")
            client.call("SetPortCount", int(target.id), wanted_total, 0, 0, 0)
            removed = [record for record in session.WIRES
                       if (record[3] == name and record[4] >= inputs)
                       or (record[1] == name and record[2] >= outputs)]
            forgotten = 0
            seen: set[int] = set()
            for record in removed:
                wire_id = getattr(record[0], "id", None)
                if wire_id is None:
                    continue
                wire_id = int(wire_id)
                if wire_id in seen:
                    continue
                seen.add(wire_id)
                try:
                    session.forget_wire(wire_id)
                    forgotten += 1
                except Exception:                                # noqa: BLE001
                    continue
            if forgotten:
                note = (f" Сняты записи реестра о линиях удалённых портов: "
                        f"{forgotten}.")
    except ToolError:
        raise
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"{what}: порты не созданы ({type(exc).__name__}: {exc}). "
            "Блок мог остаться с частью портов; сверьте через "
            "`get_block_params`.") from exc
    try:
        total = int(target.get_port_count())
        final_modes, final_sides = _read_ports(target, total)
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"{what}: порты не перечитаны ({type(exc).__name__}: {exc}); "
            "сверьте блок через `get_block_params`.") from exc
    final_in = final_modes.count(0)
    final_out = final_modes.count(1)
    if total != wanted_total or (final_in, final_out) != (inputs, outputs):
        raise ToolError(
            f"{what}: запрошено {inputs} входов и {outputs} выходов, "
            f"получено {final_in} и {final_out} ({total} портов). Сверьте "
            "блок и повторите; неподключённый вход оставит расчёт в "
            "состоянии 0.")
    wrong_side = 0
    for mode, side in zip(final_modes, final_sides):
        if (mode == 0 and side != 0) or (mode == 1 and side != 1):
            wrong_side += 1
    if wrong_side:
        note += (f" Сторона {wrong_side} порт(ов) не вход-слева/выход-справа: "
                 "среда не применила DefaultSide, сверьте раскладку.")
    return f"{final_in} входов, {final_out} выходов{note}"


@mcp.tool(title="Добавить свойство блока",
          annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def add_block_property(
    block: str,
    name: str,
    value: float = 0.0,
    caption: str = "",
    formula: str = "",
    dt_type: int = 0,
    kind: str = "property",
    index: int = -1,
) -> str:
    """Добавить переменную языкового слоя через `addproperty`/`addparameter`.

    Это **не** редактор свойств блока: `get_block_params` добавленное имя не
    показывает, а после `save`/`reopen` оно теряется. Живой замер 08.12.2026:
    `addproperty` и `addparameter` читаются внутри прогона, но параметром
    блока не становятся. Для параметра C-блока объявляйте `property:*` в
    `ext_vars_names` DLL и пересоберите её; для штатного свойства используйте
    редактор блока.

    Args:
        block: имя блока или id на главной странице.
        name: имя переменной.
        value: текущее значение (вещественное).
        caption: подпись в редакторе.
        formula: формула, если нужна.
        dt_type: тип данных 0..25 (0 - вещественное, 1 - целое).
        kind: `property` или `parameter`.
        index: позиция в списке; `-1` - в конец.
    """
    project = session.ensure_project()
    page = project.get_main_page()
    target = resolve_block(page, block)
    if target is None:
        return missing_block(block)
    require_stopped(project, "add_block_property", name)
    read = _add_property_once(
        page, target, name=name, caption=caption, formula=formula,
        value=value, dt_type=dt_type, kind=kind, index=index,
        what=f"блок '{target.get_name()}'")
    return (f"Блок '{target.get_name()}' (id={target.id}): {kind} '{name}' "
            f"добавлен, прочитано {read!r}. Это переменная языкового слоя, "
            "а не параметр блока: `get_block_params` её не покажет, а "
            "`save`/`reopen` потеряет.")


@mcp.tool(title="Порты DLL-блока", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def c_block_ports(block: str, inputs: int, outputs: int,
                  outdims: str = "") -> str:
    """Создать или поправить порты блока «Внешняя DLL».

    Свойства `nport` и `outdims` сами порты не создают: живой замер
    08.12.2026 показал, что нужен `SetPortCount`. Загрузчик связывает порты
    с внешними переменными DLL по порядку: входы с `input:0`, `input:1`,
    выходы с `out:0`, `out:1`. Имена портов на это не влияют.

    **Число элементов `outdims` равно числу выходов**, иначе загрузчик отдаёт
    нули. Если `outdims` не задан, а выходы есть, ответ об этом напоминает.

    **Каждый вход обязан быть соединён.** Неподключённый вход оставляет
    `ProjectStart` в состоянии 0 без сообщения, и расчёт молча не идёт.

    Args:
        block: имя блока или id на главной странице.
        inputs: число входных портов, 0..64.
        outputs: число выходных портов, 0..64.
        outdims: размерности выходов, например `[1, 1]`; число элементов
            должно совпадать с `outputs`.
    """
    project = session.ensure_project()
    page = project.get_main_page()
    target = resolve_block(page, block)
    if target is None:
        return missing_block(block)
    what = f"блок '{target.get_name()}'"
    _port_limits(inputs, outputs, what)
    dims = _outdims_parts(outdims)
    if dims and len(dims) != outputs:
        raise ToolError(
            f"outdims={outdims!r}: {len(dims)} размерностей, а outputs="
            f"{outputs}. Число выходов должно совпадать.")
    outdims_value = _outdims_literal(outdims) if dims else ""
    require_stopped(project, "c_block_ports", "Порты")
    activate_or_refuse(page, action="c_block_ports: порты не созданы")
    try:
        target.set_property("nport", inputs)
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"{what} (id={target.id}): nport={inputs} не записан "
            f"({type(exc).__name__}: {exc}); порты не менялись."
        ) from exc
    if outdims_value:
        try:
            target.set_property("outdims", outdims_value)
        except Exception as exc:                                  # noqa: BLE001
            raise ToolError(
                f"{what} (id={target.id}): outdims={outdims_value!r} не "
                f"записан ({type(exc).__name__}: {exc}); порты не менялись."
            ) from exc
    try:
        target.init()
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"{what} (id={target.id}): nport={inputs} записан, но InitBlock "
            f"не выполнен ({type(exc).__name__}: {exc}); пины не менялись. "
            "Перечитайте параметр и пины и повторите."
        ) from exc
    note = _set_ports_once(target, inputs=inputs, outputs=outputs, what=what)
    tail = ""
    if outputs and not dims:
        tail = (f" outdims не задан: его элементов должно быть столько же, "
                f"сколько выходов ({outputs}), иначе загрузчик отдаст нули.")
    return (f"Блок '{target.get_name()}' (id={target.id}): {note}.{tail} "
            "Каждый вход соедините с источником, иначе расчёт останется в "
            "состоянии 0.")


@mcp.tool(title="Встроить DLL-блок", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def c_block_embed(
    dll: str,
    component: str = "a1",
    nport: int = 0,
    outdims: str = "",
    out_ports: int = 0,
    x: float = 0.0,
    y: float = 0.0,
    properties: Optional[Dict[str, float]] = None,
    allow_unsafe: bool = False,
) -> str:
    """Поставить блок «Внешняя DLL», заполнить свойства и создать порты.

    Контакты проекта кодогенерации задают **имена** внешних переменных DLL
    (`input:N`/`out:N`), но порты блока «Внешняя DLL» сами не появляются:
    нужен `SetPortCount`. Инструмент создаёт `nport` входов и `out_ports`
    выходов. Каждый вход после вставки обязан быть соединён, иначе расчёт
    останется в состоянии 0 без сообщения.

    **DLL исполняется в процессе mmain.** Без `allow_unsafe=True` инструмент
    отказывает.

    Args:
        dll: имя или путь загружаемой DLL с расширением `.dll`; UNC-пути и
            переходы через `..` отвергаются.
        component: имя компонента (`componentnames`).
        nport: число входных портов (свойство `nport`), 0..64.
        outdims: размерности выходов, например `[1, 1]`; число элементов
            должно совпадать с числом выходных переменных DLL. Если массив
            задан, а `out_ports=0`, число выходов берётся из массива.
        out_ports: число выходных портов, 0..64. Если массив не задан,
            создаются скалярные выходы `[1, ...]`.
        x: X-координата блока.
        y: Y-координата блока.
        properties: переменные языкового слоя через `addproperty`, например
            `{"w": 2}`, не более 64 имён. Это **не** параметры блока:
            `get_block_params` их не покажет, после `save`/`reopen` они
            теряются. Для параметра C-блока объявляйте `property:*` в
            `ext_vars_names` DLL.
        allow_unsafe: явное разрешение на подключение DLL, которая
            исполнится в mmain.
    """
    if not allow_unsafe:
        raise ToolError(
            "c_block_embed подключает DLL, которая исполнится в mmain. "
            "Повторите с allow_unsafe=True, если это осознанное действие.")
    dll = _dll_reference(dll)
    if properties is not None and len(properties) > MAX_C_BLOCK_PROPERTIES:
        raise ToolError(
            f"properties: {len(properties)} имён больше предела "
            f"{MAX_C_BLOCK_PROPERTIES} за вызов.")
    dims = _outdims_parts(outdims)
    if dims:
        if out_ports and len(dims) != out_ports:
            raise ToolError(
                f"outdims={outdims!r}: {len(dims)} размерностей, а "
                f"out_ports={out_ports}. Число выходов должно совпадать.")
        if not out_ports:
            out_ports = len(dims)
    _port_limits(nport, out_ports, "c_block_embed")
    if dims:
        outdims_value = _outdims_literal(outdims)
    elif out_ports:
        dims = ["1"] * out_ports
        outdims_value = "[" + ", ".join(dims) + "]"
    else:
        outdims_value = ""
    project = session.ensure_project()
    page = project.get_main_page()
    require_stopped(project, "c_block_embed", "Внешняя DLL")
    block = page.create_block("Внешняя DLL", float(x), float(y))
    try:
        block.set_property("dllnames", dll)
        block.set_property("componentnames", component)
        block.set_property("nport", nport)
        if outdims_value:
            block.set_property("outdims", outdims_value)
        block.set_property("nthread", 1)
        block.init()
        ports = _set_ports_once(block, inputs=nport, outputs=out_ports,
                                what=f"блок '{block.get_name()}'")
        notes: List[str] = []
        for name, value in (properties or {}).items():
            read = _add_property_once(
                page, block, name=name, caption=name, formula="",
                value=float(value), dt_type=0, kind="property", index=-1,
                what=f"блок '{block.get_name()}'")
            notes.append(f"{name}={read}")
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"Блок «Внешняя DLL» создан ({block.get_name()}, id={block.id}), "
            f"но настроить его не удалось: {exc}. Блок остался на схеме; "
            "проверьте свойства через `get_block_params`.") from exc
    tail = (f" Скриптовые переменные (не параметры блока): "
            f"{', '.join(notes)}." if notes else "")
    return (f"Встроен «Внешняя DLL»: '{block.get_name()}' (id={block.id}), "
            f"dll={dll!r}, component={component!r}, {ports}.{tail} Соедините "
            "каждый вход, иначе расчёт останется в состоянии 0.")


@mcp.tool(title="Собрать C-блок", annotations={"readOnlyHint": False})
@runtime.plain_tool
def c_block_build(
    workspace: str,
    name: str,
    arch: str = "x64",
    allow_unsafe: bool = False,
) -> str:
    """Собрать DLL из подготовленного C-проекта разрешённым компилятором.

    Это **выполнение кода**: компилятор запускается с правами пользователя.
    Без `allow_unsafe=True` инструмент отказывает. В `workspace` ожидаются
    `src/example.c`, `src/example.def` и заголовки/включаемые файлы; шаблон
    берётся из `C:\\SimInTech64\\bin\\CodeTemplates\\MinGW_DLL`.

    Args:
        workspace: каталог C-проекта.
        name: имя выходной DLL без расширения.
        arch: `x64` или `x86`.
        allow_unsafe: явное разрешение на запуск компилятора.
    """
    if not allow_unsafe:
        raise ToolError(
            "c_block_build запускает компилятор и собирает код, который затем "
            "исполнится в mmain. Повторите с allow_unsafe=True, если это "
            "осознанное действие.")
    root = os.path.realpath(workspace)
    if not os.path.isdir(root):
        raise ToolError(f"workspace не каталог: {workspace!r}")
    for rel in ("src/example.c", "src/example.def", "src/prog.h"):
        if not os.path.isfile(os.path.join(root, rel)):
            raise ToolError(
                f"в workspace нет {rel}: нужен подготовленный проект "
                "MinGW_DLL (example.c, example.def, prog.h).")
    if arch not in ("x64", "x86"):
        raise ToolError("arch: допустимо 'x64' или 'x86'.")
    gcc = os.path.abspath(os.environ.get("SIMINTECH_GCC") or (
        r"C:\SimInTech64\mingw64\bin\gcc.exe" if arch == "x64"
        else r"C:\SimInTech64\mingw\bin\gcc.exe"))
    if not os.path.isfile(gcc):
        raise ToolError(f"компилятор не найден: {gcc!r}; задайте SIMINTECH_GCC.")
    dll = _dll_path(root, name)
    stale = _remove_output(dll)
    if stale is not None:
        raise ToolError(
            f"прежний {dll!r} не удалён ({stale}); сборка не начата, старый "
            "DLL остался на месте.")
    cmd = [gcc, "-shared", "-o", dll, "-m64" if arch == "x64" else "-m32",
           "-s", os.path.join("src", "example.c"),
           os.path.join("src", "example.def"),
           "-Wl,--add-stdcall-alias", "-fpic", "-fpack-struct=1",
           "-Wconversion"]
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(gcc) + os.pathsep + env.get("PATH", "")
    try:
        proc = subprocess.run(cmd, cwd=root, env=env, capture_output=True,
                              timeout=180)
    except OSError as exc:
        raise ToolError(
            f"компилятор не запущен: {exc}."
            + _partial_note(_remove_output(dll))) from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError(
            "сборка не завершилась за 180 с."
            + _partial_note(_remove_output(dll))) from exc
    output = (_console(proc.stdout) + _console(proc.stderr)).strip()
    if proc.returncode != 0:
        tail = output[-2000:] if output else "без сообщений"
        raise ToolError(
            f"gcc вернул {proc.returncode}. Хвост вывода:\n{tail}"
            + _partial_note(_remove_output(dll)))
    if not os.path.isfile(dll):
        raise ToolError(f"gcc завершился успешно, но {dll!r} нет.")
    return (f"Собрано: {dll} ({os.path.getsize(dll)} байт, {arch}). "
            f"Вывод gcc: {output[-500:] if output else 'без сообщений'}")


def _remove_output(path: str) -> Optional[str]:
    """Удалить прежний или частичный DLL; вернуть причину, если не вышло."""
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _partial_note(problem: Optional[str]) -> str:
    """Приписка об оставшемся после сбоя DLL (пусто, если файла нет)."""
    if problem is None:
        return ""
    return f" Частичный DLL удалить не удалось: {problem}."


def _console(blob: object) -> str:
    """Вывод процесса строкой: UTF-8, затем кодировки `CLIAdapter._decode`.

    gcc под Windows отдаёт cp1251, mmain - cp1251 или cp866. Общий декодер
    CLI-адаптера не копируется: одна копия порядка кодировок на проект.
    """
    if blob is None:
        return ""
    if isinstance(blob, str):
        return blob
    if isinstance(blob, (bytes, bytearray)):
        data = bytes(blob)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            # CLI-адаптер не выставляет декодер публично, а своя копия порядка
            # кодировок разошлась бы с ним (находка ревью PR #302).
            return CLIAdapter._decode(data)  # pyright: ignore[reportPrivateUsage]
    return str(blob)


def _mmain_run(command: List[str], cwd: str,
               timeout: int) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["PATH"] = os.path.dirname(os.path.abspath(command[0])) + os.pathsep \
        + env.get("PATH", "")
    try:
        return subprocess.run(command, cwd=cwd, env=env, capture_output=True,
                              timeout=timeout)
    except OSError as exc:
        raise ToolError(f"mmain не запущен: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ToolError(
            f"mmain не завершился за {timeout} с: {command[1]!r}. Процесс "
            "снят по таймауту; проверьте, не остался ли mmain.exe."
        ) from exc


def _newest_dll(root: str, since: float) -> Optional[str]:
    """Самая свежая DLL под `root`, изменённая после `since`."""
    newest: Optional[tuple[float, str]] = None
    for base, _dirs, files in os.walk(root):
        for file in files:
            if not file.lower().endswith(".dll"):
                continue
            path = os.path.join(base, file)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime + 1.0 < since:
                continue
            if newest is None or mtime > newest[0]:
                newest = (mtime, path)
    return newest[1] if newest is not None else None


def _generated_dll(root: str, since: float) -> Optional[str]:
    """DLL по свежему `default.list`, иначе самая свежая DLL.

    `default.list` пишет генератор. Он называет модуль, поэтому проверка не
    принимает чужую DLL, случайно обновлённую в том же каталоге.
    """
    for base, _dirs, files in os.walk(root):
        if "default.list" not in files:
            continue
        listing = os.path.join(base, "default.list")
        try:
            if os.path.getmtime(listing) + 1.0 < since:
                continue
            with open(listing, encoding="utf-8", errors="replace") as handle:
                names = [line.strip() for line in handle if line.strip()]
        except OSError:
            continue
        for name in names:
            if (os.path.basename(name) != name
                    or any(ch in name for ch in ("/", "\\", ":"))):
                continue
            candidate = os.path.join(base, name + ".dll")
            try:
                if (os.path.isfile(candidate)
                        and os.path.getmtime(candidate) + 1.0 >= since):
                    return candidate
            except OSError:
                continue
    return _newest_dll(root, since)


@mcp.tool(title="Сгенерировать DLL проекта",
          annotations={"readOnlyHint": False})
@runtime.plain_tool
def c_block_generate(
    project: str,
    config: Optional[str] = None,
    allow_unsafe: bool = False,
    timeout: int = 180,
) -> str:
    """Сгенерировать DLL из проекта кодогенерации штатным `mmain.exe`.

    Это **выполнение кода проекта**: страничные скрипты `.prt` исполняются с
    правами пользователя. Без `allow_unsafe=True` инструмент отказывает.
    Команды повторяют живой рецепт 08.12.2026: `//cgloadconfig <config>` и
    затем `<project> /start /silentmode /gencode /close /exit`.

    `mmain.exe` падает на завершении с `0xC0000005` даже после успешной
    генерации. Поэтому успех определяется по свежей DLL, а не по коду
    возврата; неожиданный код возврата отвергается.

    Args:
        project: путь к `.prt` проекта кодогенерации.
        config: путь к `.alt`; без него конфиг не загружается.
        allow_unsafe: явное разрешение на запуск mmain и скриптов проекта.
        timeout: предел одного запуска mmain в секундах, 10..600.
    """
    if not allow_unsafe:
        raise ToolError(
            "c_block_generate запускает mmain.exe и исполняет скрипты "
            "проекта. Повторите с allow_unsafe=True, если это осознанное "
            "действие.")
    if not 10 <= timeout <= 600:
        raise ToolError(f"timeout={timeout}: допустимо 10..600 с.")
    prt = os.path.realpath(project)
    if not os.path.isfile(prt) or not prt.lower().endswith(".prt"):
        raise ToolError(f"project не .prt файл: {project!r}")
    conf: Optional[str] = None
    if config:
        conf = os.path.realpath(config)
        if not os.path.isfile(conf):
            raise ToolError(f"config не найден: {config!r}")
    mmain = os.path.abspath(
        os.environ.get("SIMINTECH_MMAIN") or r"C:\SimInTech64\bin\mmain.exe")
    if not os.path.isfile(mmain):
        raise ToolError(
            f"mmain.exe не найден: {mmain!r}; задайте SIMINTECH_MMAIN.")
    cwd = os.path.dirname(prt)
    started = time.time()
    codes: List[int] = []
    tails: List[str] = []
    if conf:
        load = _mmain_run([mmain, "//cgloadconfig", conf, "/close", "/exit"],
                          cwd, timeout)
        codes.append(int(load.returncode))
        tails.append("loadconfig: " +
                     (_console(load.stdout) +
                      _console(load.stderr)).strip())
    gen = _mmain_run([mmain, prt, "/start", "/silentmode", "/gencode",
                      "/close", "/exit"], cwd, timeout)
    codes.append(int(gen.returncode))
    tails.append("gencode: " + (_console(gen.stdout) +
                                _console(gen.stderr)).strip())
    dll = _generated_dll(cwd, started)
    shown = ", ".join(str(code) for code in codes)
    tail_text = " | ".join(part for part in tails if part)
    if dll is None:
        raise ToolError(
            f"mmain завершился (коды {shown}), но свежей DLL в {cwd!r} нет. "
            f"Вывод: {tail_text[-2000:] or 'без сообщений'}")
    unexpected = [code for code in codes
                  if code not in (0, MMAIN_TEARDOWN_CRASH, -1073741819)]
    if unexpected:
        raise ToolError(
            f"mmain вернул неожиданный код {unexpected}; DLL {dll!r} могла "
            f"быть неполной. Вывод: {tail_text[-2000:] or 'без сообщений'}")
    return (f"Сгенерировано: {dll} ({os.path.getsize(dll)} байт). Коды "
            f"mmain: {shown} (0xC0000005 на завершении ожидаем). "
            f"Вывод: {tail_text[-1000:] or 'без сообщений'}")
