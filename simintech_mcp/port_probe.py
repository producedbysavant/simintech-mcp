"""Низкоуровневый опрос портов блока через COM и API.

`Block.get_in_port`/`get_out_port` на промахе зовут `BlockAfterEdit`
(пересоздание портов), поэтому чтение не должно ходить через них, когда
есть живой COM-клиент: перебираются сырые `GetInPort`/`GetOutPort`. Без
клиента (подделки в тестах) остаётся API-путь с различением промаха по
`PortError`. Хелпер один на подсчёт портов блоков (`read_port_counts`) и
preflight связей (`raw_port_id`, `port_exists`, `port_count`,
`endpoint_error`).
"""

from __future__ import annotations

from typing import Any, Optional

from simintech_api.exceptions import PortError


def as_port_id(value: Any) -> int:
    """COM-значение в int: comtypes может вернуть вариант с `.value`."""
    if hasattr(value, "value"):
        value = value.value
    return int(value)


def raw_port_id(block: Any, method: str, index: int) -> Optional[int]:
    """Id порта через сырой COM-вызов; None, если клиента нет.

    В отличие от `Block.get_out_port`, сырой `GetOutPort` не вызывает
    `BlockAfterEdit`: preflight только читает и не трогает порты.
    """
    client = getattr(block, "client", None)
    if client is None:
        return None
    return as_port_id(client.call(method, block.id, index))


def port_exists(block: Any, index: int, output: bool) -> bool:
    """Есть ли направленный порт с таким индексом, без мутаций."""
    method = "GetOutPort" if output else "GetInPort"
    raw = raw_port_id(block, method, index)
    if raw is not None:
        return raw != 0
    getter = block.get_out_port if output else block.get_in_port
    try:
        getter(index)
        return True
    except PortError:
        return False


def port_count(block: Any, output: bool) -> Optional[int]:
    """Сколько направленных портов; None, если счёт прочитать нельзя."""
    try:
        total = int(block.get_port_count())
        return sum(1 for index in range(total)
                   if port_exists(block, index, output))
    except Exception:                                        # noqa: BLE001
        return None


def raw_port_count(block: Any, method: str) -> Optional[int]:
    """Число портов через сырой COM-перебор; None - клиента нет.

    `Block.get_in_port`/`get_out_port` на промахе зовут `BlockAfterEdit`
    (пересоздание портов), то есть **чтение** правила высоты правила бы
    сцену. Сырой `GetInPort`/`GetOutPort` только читает (тот же приём, что
    у preflight проводов в `raw_port_id`).
    """
    client = getattr(block, "client", None)
    if client is None:
        return None
    try:
        total = int(block.get_port_count())
    except Exception:                                        # noqa: BLE001
        return None
    found = 0
    for index in range(total + 1):
        try:
            port_id = raw_port_id(block, method, index)
        except Exception:                                    # noqa: BLE001
            break
        if port_id is None or port_id == 0:
            break
        found += 1
    return found


def read_port_counts(block: Any) -> tuple[int, int]:
    """Число входных и выходных портов блока; исключение - не читается.

    Отдельного счётчика в API нет (как у `get_in_port_count`), поэтому
    порты перебираются. При живом клиенте перебор идёт сырым COM и сцену не
    трогает; без клиента (подделки в тестах) - через API, где промах
    различается по `PortError`, а прочий сбой пробрасывается: «не читается»
    и «нет портов» здесь не одно и то же.
    """
    raw_in = raw_port_count(block, "GetInPort")
    raw_out = raw_port_count(block, "GetOutPort")
    if raw_in is not None and raw_out is not None:
        return raw_in, raw_out
    in_ports = int(block.get_in_port_count())
    out_ports = 0
    for index in range(int(block.get_port_count()) + 1):
        try:
            block.get_out_port(index)
        except PortError:
            break
        out_ports += 1
    return in_ports, out_ports


def endpoint_error(block: Any, name: str, index: int,
                   output: bool) -> Optional[str]:
    """Почему порт не годится для `connect`; None: годится."""
    if port_exists(block, index, output):
        return None
    kind = "выходных" if output else "входных"
    detail = f"у блока {name!r} нет {kind} портов с индексом {index}"
    count = port_count(block, output)
    if count is None:
        detail += f"; количество {kind} портов прочитать не удалось"
    else:
        detail += f"; доступно {kind} портов: {count} (индексы 0-based"
        if count:
            detail += f", допустимо 0..{count - 1}"
        detail += ")"
    detail += ("; если порт ненаправленный или электрический, используйте "
               "connect_ports")
    return detail
