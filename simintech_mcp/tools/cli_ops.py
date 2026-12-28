"""MCP-инструменты офлайн-CLI: конвертация, макросы и headless-расчет.

Все три инструмента идут через общий headless-исполнитель библиотеки
`simintech_api.headless` без COM и работают только с изолированной копией
или временным назначением: исходный проект и sidecar-файлы не изменяются.
Политика режима проверяется до любых побочных действий; активная живая
COM-сессия или занятый профиль дают структурированный отказ, а не ожидание
и не переход на COM. Пути проверяются песочницей записи.
"""

from __future__ import annotations

import os
import tempfile
from typing import Any, Callable, List, Optional, Tuple

from fastmcp.exceptions import ToolError

from .. import cli_engine, runtime, sandbox
from ..app import mcp
from ..execution import workspaces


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
    """Разрешить путь результата: каталог результатов и allowed-корень."""
    project_real = os.path.realpath(project_path)
    source_dir = os.path.dirname(project_real)
    if output_path is None or output_path == "":
        stem, suffix = os.path.splitext(project_path)
        if suffix.lower() == ".prt":
            new_suffix = ".xprt"
        elif suffix.lower() == ".xprt":
            new_suffix = ".prt"
        else:
            new_suffix = ".xprt"
        raw = os.path.join(sandbox.output_root(),
                           os.path.basename(stem) + new_suffix)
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
    if _is_inside(source_dir, target):
        hint = (
            "укажите output_path в каталоге результатов"
            if output_path in (None, "")
            else "выберите каталог вне исходного дерева"
        )
        raise ToolError(
            "Запись в исходное дерево проекта запрещена: "
            f"{source_dir}; {hint}"
        )
    roots = _allowed_write_roots(source_dir)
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


def _failure_message(label: str,
                     result: cli_engine.CliRunResult) -> str:
    exit_text = (str(result.exit_info) if result.exit_info is not None
                 else "нет кода выхода")
    detail = result.error or "операция завершилась неуспешно"
    log = _clip_log(result.log) if result.log else "(пусто)"
    statuses = (
        f"process={result.process_status or '?'}, "
        f"effect={result.effect_status or '?'}, "
        f"cleanup={result.cleanup_status or '?'}"
    )
    if result.publication_status:
        statuses += f", publication={result.publication_status}"
    return (
        f"{label}: неуспех (rc={result.returncode}, {exit_text}; "
        f"{statuses}; opid={result.opid}): {detail}\nЛог:\n{log}"
    )


def _needs_error(result: cli_engine.CliRunResult,
                 *, require_verified: bool,
                 declared_proof: bool = False) -> bool:
    if result.process_status in (
            "failed", "crashed", "timed_out", "cancelled"):
        return True
    if result.effect_status in ("failed", "partial", "unknown"):
        return True
    if result.publication_status in (
            "failed", "published_cleanup_failed"):
        return True
    if result.cleanup_status in ("incomplete", "unknown"):
        return True
    if require_verified and not result.verified:
        return True
    if result.effect_status == "verified" and not result.verified:
        return True
    if (declared_proof and result.effect_status == "unverified"
            and not result.verified):
        return True
    return False


def _run_engine(label: str, call: Callable[..., cli_engine.CliRunResult],
                *args: Any, require_verified: bool = False,
                declared_proof: bool = False,
                **kwargs: Any) -> cli_engine.CliRunResult:
    try:
        result = call(*args, **kwargs)
    except ToolError:
        raise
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
    if _needs_error(
            result, require_verified=require_verified,
            declared_proof=declared_proof):
        raise ToolError(_failure_message(label, result))
    return result


def _result_lines(result: cli_engine.CliRunResult) -> List[str]:
    exit_text = (str(result.exit_info) if result.exit_info is not None
                 else "нет кода выхода")
    lines: List[str] = [
        f"opid: {result.opid}",
        f"Код возврата: {result.returncode} ({exit_text})",
        (f"Статус: process={result.process_status or '?'}, "
         f"effect={result.effect_status or '?'}, "
         f"cleanup={result.cleanup_status or '?'}"),
    ]
    if result.publication_status:
        lines.append(f"Публикация: {result.publication_status}")
    lines.append(
        f"Проверено: {'да (verified)' if result.verified else 'нет (unverified)'}")
    if result.revision_before or result.revision_after:
        lines.append(
            f"Ревизия: {result.revision_before or '?'} -> "
            f"{result.revision_after or '?'}")
    if result.error:
        lines.append(f"Ошибка: {result.error}")
    for warning in result.warnings:
        lines.append(f"Предупреждение: {warning}")
    lines.append(f"Артефакты: {result.artifacts_dir}")
    if result.artifacts:
        lines.append("Файлы артефактов: " + ", ".join(result.artifacts))
    lines.append("Лог:")
    lines.append(_clip_log(result.log) if result.log else "(пусто)")
    return lines


def _record_operation(source_path: str, tool: str,
                      result: cli_engine.CliRunResult) -> None:
    workspaces.registry().record_operation(
        source_path,
        revision_before=result.revision_before,
        revision_after=result.revision_after,
        effect_status=result.effect_status,
        process_status=result.process_status,
        cleanup_status=result.cleanup_status,
        dirty=not result.verified,
        state="clean" if result.verified else "unknown",
        source=tool,
    )


def _workspace_lines(path: str) -> List[str]:
    revision = workspaces.revision_for_path(path)
    if revision is None:
        return []
    return [
        f"Рабочая ревизия: {revision.revision}",
        f"content_hash: {revision.content_hash}",
        "live: unverified (COM не опрашивался)",
    ]


# ─── Инструменты MCP ──────────────────────────────────────────────

@mcp.tool(title="Конвертировать проект через CLI",
          annotations={"readOnlyHint": False})
@runtime.plain_tool
def convert_project(project_path: str,
                    output_path: Optional[str] = None,
                    timeout: float = 300) -> str:
    """Конвертировать проект .prt <-> .xprt без COM через `/saveas`.

    Запускает `mmain.exe /silentmode <копия> /saveas <временный выход>` на
    изолированной копии; результат независимо проверяется парсером
    библиотеки и только затем атомарно публикуется в целевой путь. Исходник
    и sidecar-файлы не изменяются. Цель должна лежать в разрешенном корне
    записи и вне каталога исходника.

    Args:
        project_path: абсолютный путь к существующему `.prt` или `.xprt`;
            пробелы и кавычки недопустимы.
        output_path: путь результата; если не указан, файл создается в
            каталоге результатов (`SIMINTECH_OUTPUT_DIR`) с расширением,
            противоположным исходному.
        timeout: предел ожидания в секундах; при превышении процесс и его
            дерево завершаются библиотекой.
    """
    cli_engine.require_process_launch("convert_project")
    project = _project_path(project_path)
    target = _output_path(project, output_path)
    result = _run_engine(
        "convert_project",
        cli_engine.convert_project,
        project, target, timeout,
        allowed_roots=_allowed_write_roots(os.path.dirname(project)),
        require_verified=True,
    )
    workspace = workspaces.register_published_output(
        target, source="convert_project")
    lines = [
        "Проект конвертирован без COM (CLI /saveas); эффект проверен "
        "(verified).",
        f"Вход: {project}",
        f"Выход: {target}",
    ]
    if workspace is not None:
        lines.extend(_workspace_lines(target))
    lines.extend(_result_lines(result))
    return "\n".join(lines)


@mcp.tool(title="Выполнить макрос через CLI",
          annotations={"readOnlyHint": False})
@runtime.plain_tool
def run_macro_file(project_path: str,
                   macro_text: str,
                   timeout: float = 300,
                   keep_copy: bool = False,
                   marker_path: Optional[str] = None,
                   marker_token: Optional[str] = None,
                   output_path: Optional[str] = None,
                   expected_sha256: str = "",
                   opid: Optional[str] = None) -> str:
    """Выполнить макрос SimInTech в headless-режиме на копии проекта.

    Проект переносится в изолированную рабочую копию задания, макрос
    пишется в файл (cp1251, при необходимости utf-8) и запускается
    `mmain.exe /silentmode /macros <файл>`. Произвольный текст передается
    без автоматического переписывания. Без объявленного проверяемого
    эффекта результат честно помечается `unverified`; доказательство
    принимается только по свежему маркеру с уникальным токеном и opid
    либо по объявленному `output_path`, независимо проверенному по формату
    (`verify_result_file`: структурированные `.xprt/.xml/.json/.pak`);
    текстовый выход без ожиданий остается `unverified`.

    Args:
        project_path: абсолютный путь к существующему `.prt` или `.xprt`.
        macro_text: текст макроса SimInTech (не больше 256 КБ, без NUL).
        timeout: предел ожидания в секундах; при превышении процесс и его
            дерево завершаются.
        keep_copy: оставить рабочую копию проекта и sidecar-файлы после
            прогона.
        marker_path: путь маркера относительно копии проекта (например,
            `marker.txt`); без уникального `marker_token` и явного `opid`
            не принимается.
        marker_token: уникальный токен операции, который макрос записывает
            в поле `TOKEN` маркера.
        output_path: путь выходного файла относительно копии проекта для
            объявления проверяемого результата; подтверждается независимой
            проверкой формата (`verify_result_file`), текстовый выход без
            ожиданий остаётся `unverified`.
        expected_sha256: ожидаемый SHA-256 в поле `SHA256` маркера; пусто -
            хеш не сверяется; задаётся только вместе с `marker_path`.
        opid: уникальный идентификатор операции; обязателен вместе с
            `marker_path`.
    """
    cli_engine.require_process_launch("run_macro_file")
    project = _project_path(project_path)
    result = _run_engine(
        "run_macro_file",
        cli_engine.run_macro,
        project, macro_text, timeout,
        keep_copy=bool(keep_copy),
        marker_path=marker_path,
        marker_token=marker_token,
        output_path=output_path,
        expected_sha256=expected_sha256,
        opid=opid,
        allowed_roots=_allowed_write_roots(os.path.dirname(project)),
        artifacts_root=sandbox.output_root(),
        declared_proof=bool(marker_path or output_path),
    )
    _record_operation(project, "run_macro_file", result)
    copy_state = ""
    if result.copy_path is not None:
        state = "сохранена" if os.path.exists(result.copy_path) else "удалена"
        copy_state = f"Копия проекта: {result.copy_path} ({state})"
    if result.effect_status == "verified":
        heading = ("Макрос выполнен через CLI на копии проекта (без COM); "
                   "эффект подтвержден (verified).")
    else:
        heading = ("Экспертный макрос запущен через CLI на копии проекта "
                   "(без COM); процесс завершен, эффект не подтвержден "
                   "(unverified).")
    lines = [
        heading,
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
                     keep_copy: bool = False,
                     output_paths: Optional[List[str]] = None,
                     expected_lines: Optional[List[str]] = None,
                     expected_text: Optional[str] = None) -> str:
    """Выполнить headless-расчет проекта на копии через CLI (без COM).

    Проект копируется в изолированный каталог задания и запускается
    `mmain.exe /silentmode <copy> [/setparameter endtime <N>] /start /run
    /exitonstop`. Исходный файл не меняется. Код возврата не доказывает
    результат расчета: без объявленных `output_paths`/`expected_lines`/
    `expected_text` эффект остается `unverified`; совпадение свежего
    сохраненного выхода подтверждает формат и содержимое файла. При заданном
    `end_time` одного файла недостаточно: достигнутое время и причина останова
    требуют отдельного валидатора или итогового маркера модели, без них
    результат остается `unverified` и инструмент возвращает ошибку.

    Args:
        project_path: абсолютный путь к существующему `.prt` или `.xprt`.
        end_time: конечное время расчета в секундах; если задано, передается
            как `/setparameter endtime <N>`.
        timeout: предел ожидания в секундах; при превышении дерево процессов
            mmain.exe завершается библиотекой.
        keep_copy: оставить рабочую копию проекта после прогона.
        output_paths: относительные пути выходных файлов внутри копии
            проекта, которые должны быть свежими после расчета.
        expected_lines: ожидаемые строки единственного выходного файла
            (например, строки с модельным временем и значениями).
        expected_text: ожидаемый полный текст единственного выходного файла.
    """
    cli_engine.require_process_launch("run_project_file")
    project = _project_path(project_path)
    result = _run_engine(
        "run_project_file",
        cli_engine.run_project_file,
        project, end_time, timeout,
        keep_copy=bool(keep_copy),
        output_paths=output_paths,
        expected_lines=expected_lines,
        expected_text=expected_text,
        allowed_roots=_allowed_write_roots(os.path.dirname(project)),
        artifacts_root=sandbox.output_root(),
        declared_proof=bool(
            output_paths or expected_lines is not None
            or expected_text is not None),
    )
    _record_operation(project, "run_project_file", result)
    copy_state = ""
    if result.copy_path is not None:
        state = "сохранена" if os.path.exists(result.copy_path) else "удалена"
        copy_state = f"Копия проекта: {result.copy_path} ({state})"
    if result.effect_status == "verified":
        heading = ("Headless-прогон проекта выполнен через CLI на копии "
                   "(без COM); результат подтвержден (verified).")
    else:
        heading = ("Headless-прогон проекта завершен через CLI на копии "
                   "(без COM); эффект расчета не подтвержден (unverified).")
    lines = [
        heading,
        f"Вход: {project}",
    ]
    if end_time is not None:
        lines.append(f"endtime: {end_time}")
    if copy_state:
        lines.append(copy_state)
    lines.extend(_result_lines(result))
    return "\n".join(lines)
