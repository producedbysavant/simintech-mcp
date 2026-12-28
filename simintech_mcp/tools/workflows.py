"""Композиты: задачи агента, а не отдельные COM-вызовы.

Каждый композит идёт под `runtime.workflow_tool`: сам он в COM-поток не
встаёт, а вложенные инструменты занимают его по очереди. Поэтому workflow
не ждёт собственный future и не упирается в `COM_CALL_TIMEOUT`.
"""

from __future__ import annotations

import os
import platform
import re
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from typing import Dict, List, Literal, Optional

from fastmcp.exceptions import ToolError
from simintech_api.utils.processes import get_mmain_pids

from .. import (
    __version__,
    cli_engine,
    execution,
    runtime,
    sandbox,
    session,
    skills,
    surface,
)
from ..app import mcp
from ..port_layout import (auto_terminal_blocks, spec_levels,
                           validate_auto_terminals)
from ..solver_diagnostics import accepted_stall_note, read_diagnostics_result
from ..specs import (ModelSpec, WireSpec, parse_endpoint,
                     render_model_text)
from .blocks import get_block_params, list_blocks
from .check_model import audit_routing, check_model_layout
from .files import read_output_file, summarize_output_file
from .fits import fit_port_blocks
from .layout import fit_view, layout_place
from .model_text import import_model_text
from .project import create_project, set_calc_time
from .screenshot import save_screenshot
from .simulation import get_time, run, step
from .terminal_layout import place_spec_terminals
from .wires import check_wire_endpoints, connect, list_wires


_BLOCK_LINE_RE = re.compile(
    r"^\s+(?P<name>\S+)\s+\[(?P<cls>[^\]]+)\]\s+\(id=(?P<id>\d+)\)\s*$")

#: Сколько блоков читать с параметрами за один `inspect_model`.
MAX_PARAM_BLOCKS = 50


def _block_names(text: str) -> Dict[str, str]:
    """Карта нижний регистр имени -> фактическое имя из list_blocks."""
    result: Dict[str, str] = {}
    for line in text.splitlines():
        match = _BLOCK_LINE_RE.match(line)
        if match:
            result[match.group("name").lower()] = match.group("name")
    return result


def _parse_endpoint(value: str, expected_kind: str) -> tuple[str, int]:
    try:
        return parse_endpoint(value, expected_kind)
    except ValueError as exc:
        raise ToolError(
            f"конец провода {value!r} должен быть в формате "
            f"имя:{expected_kind}:N") from exc


def _resolve_wire_endpoints(
        wires: List[WireSpec],
        actual: Dict[str, str]) -> tuple[
            List[tuple[WireSpec, str, int, str, int]], List[str]]:
    """Разобрать провода один раз: концы для preflight и connect.

    Оба прохода обязаны видеть одни и те же имена блоков и индексы портов;
    две копии разбора разошлись бы при следующем изменении адресации.
    """
    resolved: List[tuple[WireSpec, str, int, str, int]] = []
    errors: List[str] = []
    for wire in wires:
        try:
            src_name, out_index = _parse_endpoint(wire.src, "out")
            dst_name, in_index = _parse_endpoint(wire.dst, "in")
            src = actual.get(src_name.lower())
            dst = actual.get(dst_name.lower())
            if src is None or dst is None:
                raise ToolError(
                    f"после импорта не найден блок {src_name!r} или "
                    f"{dst_name!r}")
            resolved.append((wire, src, out_index, dst, in_index))
        except ToolError as exc:
            errors.append(f"провод {wire.src} -> {wire.dst}: {exc}")
    return resolved, errors


def _import_notes(result: str) -> List[str]:
    """Результат импорта и пояснение к вердикту пробного контура.

    Контур импорта может не продвинуть модельное время и назвать модель
    не считающей, хотя обычный run считает: это состояние пробы, а не
    приговор модели. Агент не должен считать сборку неудачной.
    """
    notes = [result]
    if "модель не считает" in result:
        notes.append(
            "Примечание: вердикт «модель не считает» относится к пробному "
            "контуру импорта; расчёт проверяется вызовом simulate.")
    return notes


def _project_or_create(project_hint: str, end_time: Optional[float],
                       new_project: bool) -> str:
    if new_project:
        if (session.current_project() is not None
                and session.unsaved_changes()):
            raise ToolError(
                "в текущем проекте есть несохранённые правки; сохраните их "
                "save_project или передайте new_project=False, чтобы "
                "дополнить текущий проект")
        return create_project(project_hint=project_hint, end_time=end_time)
    if session.current_project() is None:
        return create_project(project_hint=project_hint, end_time=end_time)
    if end_time is not None:
        return set_calc_time(end_time)
    return "используется текущий проект"


def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "не установлен"


def _api_version() -> str:
    try:
        import simintech_api
        return str(getattr(simintech_api, "__version__", "unknown"))
    except Exception:                                         # noqa: BLE001
        return "unknown"


@runtime.com_threaded
def _active_com_status() -> str:
    """Активная проверка COM на выделенном COM-потоке.

    `doctor` идёт под `workflow_tool` и сам COM-поток не занимает, поэтому
    создание клиента и `get_process_id` обязаны выполняться внутри
    `@runtime.com_threaded`: иначе прокси создаётся в чужом апартаменте
    (CO_E_OBJNOTCONNECTED или зависание), а обвязка теряет
    `COM_CALL_TIMEOUT` и гейты занятого или небезопасного потока.
    """
    client = session.ensure_client()
    pid = client.get_process_id()
    ownership = getattr(
        getattr(client, "ownership", None), "value",
        getattr(client, "ownership", None))
    return f"SimInTech подключён (PID={pid}, ownership={ownership})"


@mcp.tool(
    title="Диагностика",
    annotations={
        "read_only_hint": True,
        "idempotent_hint": True,
        "open_world_hint": False,
    },
)
@runtime.workflow_tool
def doctor(connect: bool = False) -> str:
    """Пассивно проверить окружение SimInTech и назвать следующие шаги.

    По умолчанию (`connect=False`) диагностика пассивна: не создаёт
    `COMClient`, не подключается и не поднимает `mmain.exe`. Показаны режим
    исполнения, путь установки без запуска (или «не проверено»), пропущенная
    или заблокированная проверка `com`, каталоги результатов и скиллов,
    лицензия со статусом «не проверена», состояние известной живой сессии и
    последняя активная проба, если она была.

    `connect=True` в режиме, запрещающем COM (`cli`, `file`, `auto`,
    `SIMINTECH_MCP_NO_COM=1`), политику не обходит: строка `com` получает
    `BLOCKED`, подключение не выполняется. В режиме `com` активная проверка
    сохранена.

    Кроме версий и каталогов называет две вещи, из-за которых проект в
    памяти может отстать от диска:

    * другие процессы `mmain.exe`: `ownership=owned` подтверждает только
      свою COM-сессию, но не отсутствие экземпляра, в котором человек правит
      тот же файл;
    * расхождение отпечатка файла проекта, снятого при открытии или
      сохранении: файл изменился на диске или пропал.

    Оба случая дают `WARN`, а не отказ: они не блокируют работу, но перед
    чтением требуют переоткрыть проект (`reload_project` или
    `close_project` + `open_project`), а до перечитывания не сохранять
    его из MCP.

    Args:
        connect: True - выполнить активную проверку COM (только в режиме,
            разрешающем COM); False по умолчанию - пассивная диагностика
            без подключения и запуска `mmain.exe`.
    """
    rows: List[tuple[str, str, str]] = []

    def add(name: str, state: str, detail: str) -> None:
        rows.append((name, state, detail))

    policy = execution.current_policy()
    add("mode", "OK", policy.describe())
    add("python", "OK" if sys.version_info >= (3, 11) else "FAIL",
        platform.python_version())
    add("platform", "OK" if sys.platform == "win32" else "FAIL",
        sys.platform)

    try:
        mmain_path = cli_engine.find_mmain()
    except Exception:                                         # noqa: BLE001
        add("installation", "WARN",
            "не проверено: mmain.exe не найден без запуска"
            "; версия сборки не проверена")
    else:
        add("installation", "OK",
            f"mmain: {mmain_path}; версия сборки не проверена "
            f"(запуск не выполнялся)")

    if not connect:
        detail = ("проверка подключения пропущена (connect=False): mmain не "
                  "поднимался")
        if not policy.com_allowed:
            detail += (f"; режим «{policy.mode.value}» запрещает COM")
        add("com", "WARN", detail)
    elif not policy.com_allowed:
        info = policy.com_refusal("doctor")
        reason = info.reason if info is not None else "COM запрещён"
        execution.record_probe("doctor.com", False,
                               f"заблокировано: {reason}",
                               mode=policy.mode.value)
        add("com", "BLOCKED",
            f"активная проверка заблокирована: {reason}. Подключение не "
            "выполнялось, mmain не поднимался.")
    else:
        try:
            status_text = _active_com_status()
        except ToolError as exc:
            execution.record_probe("doctor.com", False, str(exc),
                                   mode=policy.mode.value)
            add("com", "FAIL", str(exc))
        except Exception as exc:                              # noqa: BLE001
            execution.record_probe("doctor.com", False,
                                   f"{type(exc).__name__}: {exc}",
                                   mode=policy.mode.value)
            add("com", "FAIL", f"{type(exc).__name__}: {exc}")
        else:
            execution.record_probe("doctor.com", True, status_text,
                                   mode=policy.mode.value)
            add("com", "OK" if "подключён" in status_text.lower() else "FAIL",
                status_text)

    client = session.current_client()
    if client is not None:
        handle = getattr(client, "job_handle", None)
        error = getattr(client, "job_error", 0)
        if handle:
            add("job", "OK",
                f"процесс в job-объекте (handle={handle}): смерть клиента "
                f"снимет mmain силами ядра")
        elif error:
            add("job", "WARN",
                f"назначение процесса в job отказало (код {error}): уборка "
                f"после аварии клиента не гарантирована")
        else:
            add("job", "WARN",
                "job-объект не назначен: уборка mmain после аварии клиента "
                "не гарантирована")
    if client is not None and sys.platform == "win32" and policy.com_allowed:
        own = client.session_pid
        try:
            pids = get_mmain_pids()
        except Exception:                                     # noqa: BLE001
            pids = set()
        if not pids:
            add("mmain", "WARN",
                "список процессов mmain.exe не прочитан: параллельный "
                "экземпляр не исключён")
        else:
            others = sorted(pid for pid in pids if pid != own)
            if others:
                add("mmain", "WARN",
                    f"наш PID {own if own else 'не назван'}; другие процессы "
                    f"mmain.exe: {', '.join(map(str, others))}. Если человек "
                    "правит тот же файл, перед чтением переоткройте проект "
                    "(`reload_project` или `close_project` + "
                    "`open_project`), а до этого не сохраняйте из MCP.")
            else:
                add("mmain", "OK",
                    f"наш PID {own if own else 'не назван'}; других процессов "
                    "mmain.exe нет")

    root = sandbox.safe_output_root()
    add("output_dir", "OK" if os.path.isdir(root) else "FAIL", root)
    add("output_writable", "OK" if os.access(root, os.W_OK) else "FAIL", root)

    skills_root = skills.skills_root()
    add("skills_dir", "OK" if skills_root else "WARN",
        skills_root or f"не найден; задайте {skills.SKILLS_DIR_ENV}")

    add("license", "WARN",
        "лицензия не проверена: без запуска SimInTech")

    from .. import profile_diag

    lock_info = profile_diag.lock_diagnostics()
    lock_text = profile_diag.format_lock_status(lock_info)
    if client is not None:
        pid = getattr(client, "session_pid", None)
        ownership = getattr(
            getattr(client, "ownership", None), "value",
            getattr(client, "ownership", None))
        add("profile", "OK",
            f"живая сессия есть: PID={pid}, ownership={ownership}, "
            f"connected={getattr(client, 'connected', None)}; замок "
            f"профиля: {lock_text}; опрошено пассивно")
    elif lock_info.get("mutex_held") is True:
        add("profile", "WARN",
            f"активной живой сессии в этом процессе нет, но замок профиля "
            f"{lock_text}; новый COM-запуск будет отвергнут до его "
            f"освобождения. Чужой процесс не тронут.")
    elif lock_info.get("stale_files"):
        add("profile", "WARN",
            f"активной живой сессии нет; {lock_text}; очистить устаревшие "
            f"файлы можно явным `disconnect`")
    else:
        add("profile", "WARN",
            f"активной живой сессии нет; замок профиля: {lock_text}")

    workspace = execution.workspace_snapshot().get("latest")
    if workspace:
        add("workspace", "OK",
            f"{workspace.get('origin_name') or 'файл'}: "
            f"revision={workspace.get('revision') or '?'}, "
            f"content_hash={workspace.get('content_hash') or '?'}, "
            f"dirty={bool(workspace.get('dirty'))}, "
            f"state={workspace.get('state') or 'clean'}, "
            f"live={workspace.get('live', 'unverified')}")
    else:
        add("workspace", "WARN",
            "рабочих пространств нет; live-состояние: unverified")
    project = session.current_project()
    add("project", "OK" if project is not None else "WARN",
        "проект открыт" if project is not None else "проекта нет")
    source = session.opened_from() if project is not None else None
    if source:
        changed = session.file_changed_on_disk()
        if changed is True:
            add("project_file", "WARN",
                f"файл «{source}» изменён на диске после открытия или больше "
                "не доступен: проект в памяти может быть устаревшим. "
                "Переоткройте его (`reload_project` или `close_project` + "
                "`open_project`) перед чтением; не сохраняйте из MCP до "
                "перечитывания.")
        elif changed is False:
            add("project_file", "OK",
                f"файл не менялся с открытия: {source}")
        else:
            add("project_file", "WARN",
                f"отпечаток файла «{source}» не снят: актуальность не "
                "проверена")
    pack = session.current_pack()
    add("pack", "OK" if pack is not None else "WARN",
        "пакет открыт" if pack is not None else "пакета нет")

    probe = execution.last_probe()
    if probe is not None:
        add("last_probe", "OK" if probe.ok else "WARN",
            f"{probe.operation} ({probe.mode}) в {probe.at}: {probe.detail}")

    add("fastmcp", "OK", _package_version("fastmcp"))
    add("simintech_api", "OK", _api_version())
    add("simintech_mcp", "OK", __version__)
    add("discovery", "OK", surface.discovery_mode())

    failed = [row[0] for row in rows if row[1] == "FAIL"]
    warned = [row[0] for row in rows if row[1] == "WARN"]
    blocked = [row[0] for row in rows if row[1] == "BLOCKED"]
    lines = ["Диагностика simintech-mcp:", ""]
    for name, state, detail in rows:
        lines.append(f"  [{state}] {name}: {detail}")
    lines.append("")
    if failed:
        lines.append("FAIL: " + ", ".join(failed))
        lines.append("Следующий шаг: прочитайте detail и выполните "
                     "рекомендацию; для COM это disconnect и повтор.")
    elif warned or blocked:
        if blocked:
            lines.append("BLOCKED: " + ", ".join(blocked))
        if warned:
            lines.append("WARN: " + ", ".join(warned))
        lines.append("Сервер работоспособен; предупреждения не блокируют "
                     "сборку модели.")
    else:
        lines.append("Все проверки пройдены.")
    return "\n".join(lines)


@mcp.tool(
    title="Собрать модель",
    annotations={
        "read_only_hint": False,
        "destructive_hint": False,
        "idempotent_hint": False,
        "open_world_hint": False,
    },
)
@runtime.workflow_tool(mutates_project=True)
def build_model(spec: Optional[ModelSpec] = None,
                model_text: str = "",
                project_hint: str = "model",
                end_time: Optional[float] = None,
                new_project: bool = False,
                layout: bool = True,
                fit_sizes: bool = True,
                check: bool = False,
                screenshot: bool = False) -> str:
    """Собрать модель из ModelSpec или декларативного текста.

    Для spec верхнеуровневые провода создаются connect по фактическим
    портам; провода внутри субмоделей идут текстом и требуют снимка.
    Для model_text провода импортируются текстом: это быстрый, но менее
    надёжный путь, о чём ответ предупреждает.

    fit_sizes=True (по умолчанию) подгоняет габариты блоков до раскладки:
    у nport-классов высота 16 px на вход, у порт-блоков ширина по подписям
    и высота по строкам. Подгонка идёт после импорта и, в ветке spec, до
    connect: провода создаются по фактическим портам. Сбой подгонки не
    отменяет сборку, а даёт WARNING. layout=False не переставляет блоки;
    подгонка размеров при этом выполняется и при смене ширины может
    сдвинуть центр на ΔX, чтобы сохранить пин.

    По умолчанию new_project=False: модель дополняет текущий проект, а при
    его отсутствии создаёт новый. new_project=True закрывает текущий проект;
    при несохранённых правках вызов отказывает, пока их не сохранить.

    Если `points` заданы у блоков спецификации, `layout=True` не
    переставляет их: координаты остаются из спеки, а линии только
    нормализуются. У терминальных классов (порт-блоки, «В память»/«Из
    памяти», списки сигналов, ВМ-СИТ) `points` можно не задавать в
    авто-режиме (заданы `points` у блоков уровня или `layout=False`): сервер
    рассчитает координаты по фактическим портам главного блока и проводам.
    Порт `k` из `N` главного блока высотой `H` с центром `cy_main`:
    `Y_main = (cy_main - H/2) + H*(2k+1)/(2N)`; центр терминала
    `cy_term = Y_main - port_offset(h_term, j, M)`, где `port_offset` -
    смещение подключённого порта терминала от его центра (у однопортового
    0). X отсчитывается от краёв блоков с зазором `TERMINAL_GAP`; явные
    `points` терминала сохраняются. Терминал без `points` в авто-режиме
    обязан иметь провод к не-терминальному блоку, иначе вызов отказывает до
    импорта. Если `points` заданы у части не-терминальных блоков, вызов тоже
    отказывает до импорта. Вложенные `subsystem` обходятся по путям уровней,
    если на их уровне заданы `points` (или `layout=False`). Без явных `points`
    раскладка идёт `layout_place`, который сам привязывает подключённые
    терминалы; при `layout=False` терминалы ставятся относительно
    фактического положения главного блока.

    Args:
        spec: ModelSpec - модель блоками и проводами; ровно один источник
            вместе с `model_text`.
        model_text: декларативный текст модели; провода импортируются
            текстом, а не через `connect`.
        project_hint: имя нового проекта, если проект создаётся.
        end_time: конечное время расчёта нового проекта.
        new_project: True - закрыть текущий проект и начать чистую модель;
            при несохранённых правках вызов отказывает.
        layout: False - не переставлять блоки; линии всё равно
            нормализуются.
        fit_sizes: подгонять габариты блоков до connect и раскладки.
        check: выполнить проверку оформления после сборки.
        screenshot: сохранить снимок схемы после сборки.
    """
    if (spec is None) == (not model_text.strip()):
        raise ToolError(
            "нужен ровно один источник: spec или model_text")
    explicit_any = False
    top_auto_active = False
    active_paths: set[tuple[str, ...]] = set()
    if spec is not None:
        levels = spec_levels(spec)
        auto_top = set(auto_terminal_blocks(levels[0]))
        non_auto = [
            block for block in spec.blocks
            if block.name.lower() not in auto_top
        ]
        if layout:
            pointed = [block for block in non_auto if block.points]
            if pointed and len(pointed) != len(non_auto):
                raise ToolError(
                    "points заданы не для всех блоков: раскладка либо "
                    "сохранит координаты и оставит остальные блоки на месте "
                    "импорта, либо перезапишет points. Терминальные блоки "
                    "могут не задавать points (координаты рассчитает "
                    "сервер); остальным задайте points или layout=False.")
        explicit_any = any(block.points for block in spec.blocks)
        top_auto_active = bool(auto_top) and (explicit_any or not layout)
        nested_active: set[tuple[str, ...]] = {
            level.path for level in levels
            if level.path and auto_terminal_blocks(level)
            and (not layout or any(
                block.points_given for block in level.blocks.values()))
        }
        active_paths = set(nested_active)
        if top_auto_active:
            active_paths.add(())
        problems = validate_auto_terminals(
            spec, active_paths=active_paths)
        if problems:
            raise ToolError(
                "Терминальные блоки без points: "
                + "; ".join(problems)
                + ". Задайте points или добавьте провод "
                  "терминальный_блок:out:N -> главный:in:K (или "
                  "главный:out:J -> терминальный_блок:in:N).")

    notes: List[str] = []
    notes.append(_project_or_create(project_hint, end_time, new_project))

    def fit_sizes_note() -> None:
        """Подогнать габариты до connect/раскладки; сбой - предупреждение."""
        if not fit_sizes:
            return
        try:
            notes.append(fit_port_blocks())
        except ToolError as exc:
            notes.append(f"WARNING: подгонка размеров не выполнена: {exc}")

    failed_wires = 0
    if spec is not None:
        blocks_text = render_model_text(spec, include_wires=False)
        notes.extend(_import_notes(import_model_text(blocks_text)))
        fit_sizes_note()
        listing_error: Optional[ToolError] = None
        try:
            listing = list_blocks(limit=0)
        except ToolError as exc:
            listing = ""
            listing_error = exc
            notes.append(f"WARNING: список блоков не прочитан: {exc}")
        if listing_error is not None and spec.wires:
            raise ToolError(
                f"Список блоков не прочитан: {listing_error}. Провода не "
                f"проверялись и не создавались; восстановите COM и повторите "
                f"build_model.") from listing_error
        actual = _block_names(listing)
        resolved, preflight = _resolve_wire_endpoints(spec.wires, actual)
        if resolved and not preflight:
            try:
                preflight = check_wire_endpoints([
                    (src, out_index, dst, in_index)
                    for _wire, src, out_index, dst, in_index in resolved
                ])
            except ToolError as exc:
                raise ToolError(
                    f"Проверка портов не выполнена: {exc}. Провода не "
                    f"создавались; повторите после восстановления COM."
                ) from exc
        if preflight:
            raise ToolError(
                "Сборка остановлена до создания проводов: "
                + "; ".join(preflight)
                + ". Блоки созданы, провода не создавались. Проверьте имена "
                  "блоков и индексы портов (0-based), затем повторите "
                  "build_model.")
        if active_paths:
            try:
                placed = place_spec_terminals(
                    spec, include_top=top_auto_active,
                    active_paths=active_paths)
            except ToolError as exc:
                detail = str(exc)
                if detail.startswith("Применение координат терминалов"):
                    tail = (
                        " Блоки созданы, верхнеуровневые провода не "
                        "создавались; часть координат могла примениться, "
                        "повторите build_model после восстановления COM.")
                else:
                    if not detail.startswith(
                            "Координаты терминалов не рассчитаны"):
                        detail = (
                            f"Координаты терминалов не рассчитаны: {detail}")
                    tail = (
                        " Блоки созданы, верхнеуровневые провода не "
                        "создавались (провода внутри subsystem созданы "
                        "импортом текста); задайте points терминальным "
                        "блокам или исправьте провода.")
                raise ToolError(f"{detail}.{tail}") from exc
            if placed:
                notes.append(placed)
        connected = 0
        failed_wires = 0
        for wire, src, out_index, dst, in_index in resolved:
            try:
                connect(src, dst, out_index=out_index, in_index=in_index)
                connected += 1
            except ToolError as exc:
                failed_wires += 1
                notes.append(
                    f"WARNING: провод {wire.src} -> {wire.dst}: {exc}")
        notes.append(
            f"Соединено проводов: {connected} из {len(spec.wires)}")
    else:
        notes.extend(_import_notes(import_model_text(model_text)))
        fit_sizes_note()
        notes.append(
            "WARNING: провода из текста могут получить неверную геометрию; "
            "для надёжной сборки используйте spec.")

    if layout:
        try:
            if spec is not None and explicit_any:
                notes.append(layout_place(normalize_only=True))
                notes.append(
                    "Раскладка не пересчитывалась: у блоков заданы points; "
                    "координаты сохранены, линии нормализованы.")
            else:
                notes.append(layout_place())
        except ToolError as exc:
            notes.append(f"WARNING: раскладка не выполнена: {exc}")
    if check:
        try:
            notes.append(check_model_layout())
        except ToolError as exc:
            notes.append(f"WARNING: проверка не выполнена: {exc}")
    if screenshot:
        try:
            notes.append(save_screenshot(format="png", fit=True))
        except ToolError as exc:
            notes.append(f"WARNING: снимок не сделан: {exc}")

    head = ("Модель собрана." if failed_wires == 0
            else "Модель собрана частично.")
    return head + "\n\n" + "\n\n".join(notes)


@mcp.tool(
    title="Обзор модели",
    annotations={
        "read_only_hint": True,
        "idempotent_hint": True,
        "open_world_hint": False,
    },
)
@runtime.workflow_tool
def inspect_model(include_params: bool = False, limit: int = 200) -> str:
    """Показать блоки, линии и, при необходимости, параметры.

    Ответ - текст: список блоков с id и классами, сводка линий и, при
    `include_params=True`, параметры блоков из каталога. Расчёт не
    запускается; страница не меняется.

    Args:
        include_params: True - добавить параметры блоков (для первых
            `MAX_PARAM_BLOCKS`).
        limit: сколько блоков показать; `0` - все, как у `list_blocks`.
    """
    listing = list_blocks(limit=limit)
    wire_text = list_wires()
    wire_summary = wire_text.split("Идентификаторы:", 1)[0].strip()
    parts = [listing, wire_summary]
    if include_params:
        names = list(_block_names(listing).values())[:MAX_PARAM_BLOCKS]
        if len(names) == MAX_PARAM_BLOCKS:
            parts.append(
                f"Параметры показаны для первых {MAX_PARAM_BLOCKS} блоков; "
                f"остальные читайте get_block_params по имени.")
        for name in names:
            try:
                parts.append(get_block_params(name))
            except ToolError as exc:
                parts.append(f"WARNING: параметры {name}: {exc}")
    return "\n\n".join(parts)


def _looks_like_stall(message: str) -> bool:
    """Отказ по стоячему времени, а не по именованной причине.

    У `run` сообщение «Расчёт не дошёл до …» бывает и при `to_time` больше
    `endtime`, и при COM-таймауте. Признак stall - явный текст `step` или
    нулевое фактическое время в отказе `run`.
    """
    return ("Время не сдвинулось" in message
            or ("Расчёт не дошёл до" in message
                and "модельное время 0.000" in message))


@mcp.tool(
    title="Расчёт и результат",
    annotations={
        "read_only_hint": False,
        "destructive_hint": False,
        "idempotent_hint": False,
        "open_world_hint": False,
    },
)
@runtime.workflow_tool(timed=True)
def simulate(to_time: Optional[float] = None,
             end_time: Optional[float] = None,
             step_count: Optional[int] = None,
             output_path: str = "",
             summary: bool = True,
             diagnostics_path: str = "") -> str:
    """Задать время, запустить расчёт или шаги, прочитать результат.

    `diagnostics_path` - необязательный журнал JSON Lines диагностики шага
    внешнего решателя в каталоге результатов (схема
    `solver-step-diagnostics/1`). MCP читает хвост и берёт последний исход
    `accepted`/`rejected`; записи `call`/`entry` - вход в `im_run`, не
    исход. Журнал читается и при успехе, и при отказе расчёта; значения
    показываются только если он принадлежит процессу mmain текущей сессии
    и обновлён этим прогоном. Иначе ответ несёт `WARNING` без подстановки
    догадки. Для диагностики шага задавайте `to_time` или `step_count`: при
    неблокирующем запуске (без `to_time`) ответ может прийти до первого
    шага.

    Ответ оканчивается одной машинной строкой
    `timing: {"t_start":...,"t_end":...,"elapsed_ms":...}` для всего
    workflow. Вложенный `run` свой хвост не оставляет. При
    `diagnostics_path` перед ней стоит строка `solver: {...}`.

    Args:
        to_time: расчёт до момента времени (блокирующий запуск); без него
            запуск неблокирующий.
        end_time: конечное время расчёта (`endtime`), пишется до запуска.
        step_count: вместо `to_time` - выполнить указанное число шагов.
        output_path: файл результата, который прочитать после расчёта.
        summary: True - свести прочитанный результат к числам.
        diagnostics_path: журнал диагностики шага внешнего решателя
            (схема `solver-step-diagnostics/1`) в каталоге результатов.
    """
    parts: List[str] = []
    if end_time is not None:
        parts.append(set_calc_time(end_time))
    run_started = time.time()
    try:
        if step_count is not None:
            parts.append(step(step_count, diagnostics_path=diagnostics_path))
        else:
            parts.append(runtime.strip_timing(run(to_time=to_time)))
    except Exception as exc:
        if not diagnostics_path:
            raise
        if step_count is not None:
            # step уже прочитал журнал и сформулировал сообщение.
            raise ToolError(runtime.strip_timing(str(exc))) from exc
        diagnostics = read_diagnostics_result(diagnostics_path, run_started)
        message = runtime.strip_timing(str(exc))
        if _looks_like_stall(message):
            if diagnostics.status == "accepted":
                message += "\n\n" + accepted_stall_note(diagnostics)
            elif diagnostics.status == "rejected":
                message += "\n\nЖурнал решателя: отказ шага."
            elif diagnostics.status in ("call", "entry"):
                message += "\n\nЖурнал решателя: вход в im_run без исхода."
        raise ToolError(f"{message}\n\n{diagnostics.text}") from exc
    parts.append(f"Модельное время: {get_time():g} с")
    if diagnostics_path and step_count is None:
        parts.append(read_diagnostics_result(diagnostics_path, run_started).text)
    if output_path:
        try:
            parts.append(read_output_file(output_path))
            if summary:
                parts.append(summarize_output_file(output_path))
        except ToolError as exc:
            if not diagnostics_path:
                raise
            context = "\n\n".join(parts)
            raise ToolError(f"{exc}\n\n{context}") from exc
    return "\n\n".join(parts)


@mcp.tool(
    title="Оформление модели",
    annotations={
        "read_only_hint": False,
        "destructive_hint": False,
        "idempotent_hint": False,
        "open_world_hint": False,
    },
)
@runtime.workflow_tool(mutates_project=True)
def format_model(
        mode: Literal["place", "normalize", "sizes", "fit",
                      "screenshot"] = "place",
        check: bool = False,
        screenshot: bool = False,
        hires: bool = False,
        zoom: Optional[float] = None) -> str:
    """Подогнать размеры, разложить, нормализовать, вписать кадр и проверить.

    Режимы:

    * `place` (по умолчанию) - подгонка габаритов (`fit_port_blocks`), затем
      раскладка и `NormalizeWire`; сбой подгонки - предупреждение, раскладка
      всё равно выполняется;
    * `sizes` - подгонка габаритов и нормализация линий без расстановки;
      при смене ширины центр может сдвинуться на ΔX, чтобы сохранить пин;
      сбой подгонки - отказ;
    * `normalize` - только нормализация линий, без подгонки и перемещения;
    * `fit` - вписать кадр (`fit_view`), а не размеры блоков;
    * `screenshot` - снимок схемы.

    Правило размеров: `simintech://guides/block-sizing`.

    Args:
        mode: что сделать: `place` - подгонка и раскладка; `sizes` -
            подгонка и нормализация; `normalize` - только линии; `fit` -
            вписать кадр; `screenshot` - снимок схемы.
        check: выполнить проверку оформления и добавить отчёт.
        screenshot: сохранить снимок схемы после операции.
        hires: снимок на максимальном полотне (с `zoom` не сочетается).
        zoom: масштаб плиток для снимка крупным планом (с `hires` не
            сочетается).
    """
    if hires and zoom is not None:
        raise ToolError("hires и zoom не сочетаются")
    parts: List[str] = []
    if mode == "place":
        try:
            parts.append(fit_port_blocks())
        except ToolError as exc:
            parts.append(f"WARNING: подгонка размеров не выполнена: {exc}")
        parts.append(layout_place())
    elif mode == "sizes":
        parts.append(fit_port_blocks())
        parts.append(layout_place(normalize_only=True))
    elif mode == "normalize":
        parts.append(layout_place(normalize_only=True))
    elif mode == "fit":
        parts.append(fit_view())
    else:
        screenshot = True
    if check:
        try:
            checked = check_model_layout()
            parts.append(checked)
            if "модель не считает" in checked:
                parts.append(
                    "Примечание: «модель не считает» относится к пробному "
                    "контуру проверки; расчёт проверяется вызовом simulate.")
        except ToolError as exc:
            parts.append(f"WARNING: проверка оформления не выполнена: {exc}")
        try:
            parts.append(audit_routing())
        except ToolError as exc:
            parts.append(f"WARNING: аудит маршрутов не выполнен: {exc}")
    if screenshot:
        parts.append(save_screenshot(
            format="png", fit=True, hires=hires, zoom=zoom))
    return "\n\n".join(parts)
