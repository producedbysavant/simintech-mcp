"""MCP-инструменты офлайн-CLI: конвертация, макросы и headless-расчет.

Все три инструмента идут через `mmain.exe /silentmode` без COM и работают
только с копией или выходным файлом: исходный проект не меняется. Пути
проверяются песочницей: mmain.exe не принимает пробелы, кавычки и
управляющие символы, а запись разрешена только в существующие каталоги
внутри разумных корней (каталог проекта, текущий каталог, временный каталог,
каталог результатов и `SIMINTECH_CLI_ROOTS`).
"""

from __future__ import annotations

import os
import tempfile
from typing import Any, Callable, List, Optional, Tuple

from fastmcp.exceptions import ToolError

from .. import cli_engine, runtime, sandbox
from ..app import mcp


#: Сколько символов лога показывать в ответе инструмента.
MAX_TOOL_LOG_CHARS = 4000

#: Переменная окружения с дополнительными корнями записи (через os.pathsep).
CLI_ROOTS_ENV = "SIMINTECH_CLI_ROOTS"


# ─── Песочница путей ──────────────────────────────────────────────

def _is_inside(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def _allowed_write_roots(project_dir: str) -> Tuple[str, ...]:
    """Корни, внутри которых разрешена запись результатов CLI."""
    candidates = [
        project_dir,
        os.getcwd(),
        tempfile.gettempdir(),
    ]
    try:
        candidates.append(sandbox.output_root())
    except Exception:                                          # noqa: BLE001
        pass
    extra = (os.environ.get(CLI_ROOTS_ENV) or "").strip()
    if extra:
        candidates.extend(item for item in extra.split(os.pathsep) if item)
    roots: List[str] = []
    for item in candidates:
        if not item:
            continue
        real = os.path.realpath(os.path.abspath(item))
        if os.path.isdir(real) and real not in roots:
            roots.append(real)
    return tuple(roots)


def _project_path(path: str) -> str:
    """Проверить путь проекта: существующий файл .prt/.xprt без кавычек."""
    try:
        cli_engine.validate_path_arg(path, "project_path")
    except cli_engine.CliError as exc:
        raise ToolError(f"Некорректный путь проекта: {exc}") from exc
    resolved = os.path.realpath(os.path.abspath(path))
    if not os.path.isfile(resolved):
        raise ToolError(f"Файл проекта не найден: {path}")
    suffix = os.path.splitext(resolved)[1].lower()
    if suffix not in (".prt", ".xprt"):
        raise ToolError(
            f"Ожидается файл проекта .prt или .xprt, получено: {path}")
    return resolved


def _output_path(project_path: str, output_path: Optional[str]) -> str:
    """Разрешить путь результата: существующий каталог и allowed-корень."""
    if output_path is None or output_path == "":
        stem, suffix = os.path.splitext(project_path)
        if suffix.lower() == ".prt":
            new_suffix = ".xprt"
        elif suffix.lower() == ".xprt":
            new_suffix = ".prt"
        else:
            new_suffix = ".xprt"
        raw = stem + new_suffix
    else:
        try:
            cli_engine.validate_path_arg(output_path, "output_path")
        except cli_engine.CliError as exc:
            raise ToolError(f"Некорректный путь назначения: {exc}") from exc
        raw = output_path

    absolute = os.path.abspath(raw)
    parent = os.path.dirname(absolute) or os.curdir
    if not os.path.isdir(parent):
        raise ToolError(
            f"Каталог назначения не существует: {parent}")
    parent_real = os.path.realpath(parent)
    base = os.path.basename(absolute)
    if not base:
        raise ToolError(f"Некорректное имя выходного файла: {output_path}")
    target = os.path.join(parent_real, base)
    if os.path.islink(target):
        raise ToolError(
            f"Путь назначения является символической ссылкой: {target}")
    if os.path.isdir(target):
        raise ToolError(
            f"Путь назначения указывает на каталог: {target}")
    project_real = os.path.realpath(project_path)
    same = os.path.normcase(project_real) == os.path.normcase(target)
    if not same and os.path.exists(target):
        try:
            same = os.path.samefile(project_real, target)
        except OSError:
            same = False
    if same:
        raise ToolError(
            "Нельзя писать результат поверх исходного проекта: "
            f"{project_real}")
    roots = _allowed_write_roots(os.path.dirname(project_real))
    if not any(_is_inside(root, target) for root in roots):
        raise ToolError(
            f"Запись запрещена: каталог {parent_real} вне разрешенных "
            f"границ ({', '.join(roots)})")
    return target


# ─── Оформление ответа и ошибок ───────────────────────────────────

def _clip_log(log: str) -> str:
    if len(log) <= MAX_TOOL_LOG_CHARS:
        return log
    return "... (начало лога опущено)\n" + log[-MAX_TOOL_LOG_CHARS:]


def _run_engine(label: str, call: Callable[..., cli_engine.CliRunResult],
                *args: Any, **kwargs: Any) -> cli_engine.CliRunResult:
    try:
        result = call(*args, **kwargs)
    except cli_engine.CliTimeoutError as exc:
        partial = ""
        if exc.stdout or exc.stderr:
            partial = "\nЛог:\n" + _clip_log(
                (exc.stdout + "\n" + exc.stderr).strip())
        raise ToolError(f"{label}: тайм-аут CLI: {exc}{partial}") from exc
    except cli_engine.MmainNotFoundError as exc:
        raise ToolError(f"{label}: mmain.exe не найден: {exc}") from exc
    except cli_engine.CliValidationError as exc:
        raise ToolError(
            f"{label}: некорректные параметры CLI: {exc}") from exc
    except cli_engine.CliError as exc:
        raise ToolError(f"{label}: ошибка CLI: {exc}") from exc
    if not result.ok:
        exit_text = (str(result.exit_info) if result.exit_info is not None
                     else "нет кода выхода")
        detail = result.error or "операция завершилась неуспешно"
        log = _clip_log(result.log) if result.log else "(пусто)"
        raise ToolError(
            f"{label}: неуспех (rc={result.returncode}, {exit_text}): "
            f"{detail}\nЛог:\n{log}")
    return result


def _result_lines(result: cli_engine.CliRunResult) -> List[str]:
    exit_text = (str(result.exit_info) if result.exit_info is not None
                 else "нет кода выхода")
    lines: List[str] = [
        f"opid: {result.opid}",
        f"Код возврата: {result.returncode} ({exit_text})",
    ]
    for warning in result.warnings:
        lines.append(f"Предупреждение: {warning}")
    lines.append(f"Артефакты: {result.artifacts_dir}")
    if result.artifacts:
        lines.append("Файлы артефактов: " + ", ".join(result.artifacts))
    lines.append("Лог:")
    lines.append(_clip_log(result.log) if result.log else "(пусто)")
    return lines


# ─── Инструменты MCP ──────────────────────────────────────────────

@mcp.tool(title="Конвертировать проект через CLI",
          annotations={"readOnlyHint": False})
@runtime.plain_tool
def convert_project(project_path: str,
                    output_path: Optional[str] = None,
                    timeout: float = 300) -> str:
    """Конвертировать проект .prt <-> .xprt без COM через `/saveas`.

    Запускает `mmain.exe /silentmode <project> /saveas <output>` и проверяет,
    что выходной файл действительно создан или обновлен: нулевой код возврата
    без артефакта считается отказом, аварийный код после записи файла -
    успехом с предупреждением. Исходный проект не изменяется; пробелы,
    кавычки и управляющие символы в путях запрещены (mmain.exe разбирает
    командную строку сам).

    Args:
        project_path: абсолютный путь к существующему `.prt` или `.xprt`;
            пробелы и кавычки недопустимы.
        output_path: путь результата; если не указан, рядом с исходником
            меняется расширение (`.prt` -> `.xprt`, `.xprt` -> `.prt`).
        timeout: предел ожидания в секундах; при превышении дерево процессов
            mmain.exe завершается.
    """
    project = _project_path(project_path)
    target = _output_path(project, output_path)
    result = _run_engine(
        "convert_project",
        cli_engine.convert_project,
        project, target, timeout,
    )
    lines = [
        "Проект конвертирован без COM (CLI /saveas).",
        f"Вход: {project}",
        f"Выход: {target}",
        *_result_lines(result),
    ]
    return "\n".join(lines)


@mcp.tool(title="Выполнить макрос через CLI",
          annotations={"readOnlyHint": False})
@runtime.plain_tool
def run_macro_file(project_path: str,
                   macro_text: str,
                   timeout: float = 300,
                   keep_copy: bool = False) -> str:
    """Выполнить макрос SimInTech в headless-режиме на копии проекта.

    Проект копируется рядом с исходником как `<stem>.sitmcp-<opid>.prt`
    вместе с существующими `.mgr`/`.db`, макрос пишется в файл (cp1251, при
    необходимости utf-8) и запускается `mmain.exe /silentmode /macros <файл>`.
    Исходный проект не меняется. Возвращаются код возврата, лог и пути
    артефактов (файл макроса, stdout/stderr/mmain.log, manifest.json); копия
    удаляется после прогона, если `keep_copy=False`.

    В тексте макроса можно использовать `{project}`: он будет заменен на путь
    к копии проекта.

    Args:
        project_path: абсолютный путь к существующему `.prt` или `.xprt`.
        macro_text: текст макроса SimInTech (не больше 256 КБ, без NUL).
        timeout: предел ожидания в секундах; при превышении процесс и его
            дерево завершаются.
        keep_copy: оставить копию проекта и sidecar-файлы после прогона.
    """
    project = _project_path(project_path)
    result = _run_engine(
        "run_macro_file",
        cli_engine.run_macro,
        project, macro_text, timeout,
        keep_copy=bool(keep_copy),
    )
    copy_state = ""
    if result.copy_path is not None:
        state = "сохранена" if os.path.exists(result.copy_path) else "удалена"
        copy_state = f"Копия проекта: {result.copy_path} ({state})"
    lines = [
        "Макрос выполнен через CLI на копии проекта (без COM).",
        f"Вход: {project}",
    ]
    if copy_state:
        lines.append(copy_state)
    if result.macro_path is not None:
        lines.append(f"Файл макроса: {result.macro_path}")
    lines.extend(_result_lines(result))
    return "\n".join(lines)


@mcp.tool(title="Запустить проект через CLI",
          annotations={"readOnlyHint": False})
@runtime.plain_tool
def run_project_file(project_path: str,
                     end_time: Optional[float] = None,
                     timeout: float = 300,
                     keep_copy: bool = False) -> str:
    """Выполнить headless-расчет проекта на копии через CLI (без COM).

    Копирует проект рядом с исходником (`<stem>.sitmcp-<opid>.prt` с
    `.mgr`/`.db`) и запускает `mmain.exe /silentmode <copy> [/setparameter
    endtime <N>] /start /run /exitonstop`. Исходный файл не меняется.
    Возвращает код возврата, лог и предупреждение о том, что артефакты
    расчета не проверены: код возврата не доказывает успешный расчет.

    Args:
        project_path: абсолютный путь к существующему `.prt` или `.xprt`.
        end_time: конечное время расчета в секундах; если задано, передается
            как `/setparameter endtime <N>`.
        timeout: предел ожидания в секундах; при превышении дерево процессов
            mmain.exe завершается.
        keep_copy: оставить копию проекта после прогона.
    """
    project = _project_path(project_path)
    result = _run_engine(
        "run_project_file",
        cli_engine.run_project_file,
        project, end_time, timeout,
        keep_copy=bool(keep_copy),
    )
    copy_state = ""
    if result.copy_path is not None:
        state = "сохранена" if os.path.exists(result.copy_path) else "удалена"
        copy_state = f"Копия проекта: {result.copy_path} ({state})"
    lines = [
        "Headless-прогон проекта выполнен через CLI на копии (без COM).",
        f"Вход: {project}",
    ]
    if end_time is not None:
        lines.append(f"endtime: {end_time}")
    if copy_state:
        lines.append(copy_state)
    lines.extend(_result_lines(result))
    return "\n".join(lines)
