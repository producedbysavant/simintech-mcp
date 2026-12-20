"""Безопасный headless-раннер mmain.exe без обязательного COM.

Модуль запускает `mmain.exe /silentmode` на копии проекта рядом с исходником
(`<stem>.sitmcp-<opid>.prt`) вместе с существующими `.mgr`/`.db`, проверяет
аргументы и пути до запуска, собирает логи и артефакты, декодирует вывод
Windows-кодировок и классифицирует коды выхода Windows/NTSTATUS.

Успех определяется артефактом или маркером, а не только кодом возврата:
`mstarter` возвращает 0 до исполнения, а `mmain.exe` может завершиться
`0xC0000005`/`0xC000041D` уже после записи результата. Поэтому ненулевой
аварийный код при готовом артефакте дает успех с предупреждением, а нулевой
код без артефакта - отказ.

Модуль опирается только на стандартную библиотеку: реальный `mmain.exe` в
unit-тестах не запускается, а низкоуровневый запуск подменяется
`run_callable` или `DEFAULT_RUNNER`.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, cast


# ─── Исключения ───────────────────────────────────────────────────

class CliError(Exception):
    """Ошибка CLI-движка: запуск, проверка или артефакт."""


class CliValidationError(CliError, ValueError):
    """Аргумент, имя или путь небезопасны для командной строки mmain.exe."""


class MmainNotFoundError(CliError, FileNotFoundError):
    """Исполняемый файл mmain.exe не найден."""


class CliTimeoutError(CliError, TimeoutError):
    """mmain.exe не завершился за отведенное время."""

    def __init__(self, message: str, *, stdout: str = "", stderr: str = "",
                 command: Sequence[str] = ()) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.command = tuple(command)
        super().__init__(message)


class CliArtifactError(CliError):
    """Ожидаемый артефакт или маркер не создан (или не обновлен)."""


def _require_process_launch(operation: str) -> None:
    """Барьер режима до поиска mmain.exe, копирования и любого Popen.

    Проверка срабатывает и при прямом вызове движка, а не только в
    MCP-инструменте: в режиме ``file`` запуск SimInTech запрещён, а при
    активной живой COM-сессии общий профиль занят чужим процессом.
    """
    from .execution import (
        PolicyRefusal,
        PolicyRefusalInfo,
        current_policy,
        require_process_launch,
    )

    require_process_launch(operation)
    try:
        from . import session as _session
        client = _session.current_client()
    except Exception:                                         # noqa: BLE001
        client = None
    if client is not None:
        policy = current_policy()
        raise PolicyRefusal(PolicyRefusalInfo(
            code="process_conflict_with_com_session",
            mode=policy.mode.value,
            operation=operation,
            requested="process",
            reason=("запуск CLI запрещён при активной COM-сессии: общий "
                    "профиль SimInTech уже используется живым процессом"),
            hint=("Завершите живую сессию (`disconnect`) или работайте с "
                  "файловыми инструментами без запуска mmain.exe."),
        ))


# ─── Коды выхода ──────────────────────────────────────────────────

@dataclass(frozen=True)
class ExitCodeInfo:
    """Разобранный код возврата процесса."""

    code: int
    name: str
    description: str
    ok: bool
    crash: bool

    @property
    def is_success(self) -> bool:
        return self.ok

    @property
    def is_crash(self) -> bool:
        return self.crash

    def __str__(self) -> str:
        return self.description


#: Известные коды NTSTATUS и обычные коды возврата.
_EXIT_CODES: Dict[int, Tuple[str, str, bool, bool]] = {
    0x00000000: ("ok", "успешное завершение (0)", True, False),
    0x00000001: ("error", "ошибка общего вида (код 1)", False, False),
    0xC0000005: (
        "access_violation",
        "нарушение доступа (Access Violation, 0xC0000005)",
        False,
        True,
    ),
    0xC000041D: (
        "fatal_callback",
        "фатальное исключение обратного вызова (0xC000041D)",
        False,
        True,
    ),
    0xC0000409: (
        "stack_buffer_overrun",
        "переполнение буфера стека (0xC0000409)",
        False,
        True,
    ),
    0xC000000D: (
        "invalid_parameter",
        "неверный параметр (0xC000000D)",
        False,
        True,
    ),
    0xC000001D: (
        "illegal_instruction",
        "недопустимая инструкция (0xC000001D)",
        False,
        True,
    ),
    0xC0000135: (
        "dll_not_found",
        "не найдена библиотека DLL (0xC0000135)",
        False,
        True,
    ),
    0xC0000142: (
        "dll_init_failed",
        "сбой инициализации DLL (0xC0000142)",
        False,
        True,
    ),
    0x80000003: (
        "breakpoint",
        "аварийная точка останова (0x80000003)",
        False,
        True,
    ),
    0xE0434352: (
        "dotnet_exception",
        "исключение .NET (0xE0434352)",
        False,
        True,
    ),
}


def _normalize_exit_code(returncode: int) -> int:
    """Привести код к unsigned 32 битам (Windows может отдать знаковый)."""
    return int(returncode) & 0xFFFFFFFF


def classify_exit_code(returncode: int) -> ExitCodeInfo:
    """Классифицировать код возврата mmain.exe, включая NTSTATUS-аварии."""
    code = _normalize_exit_code(returncode)
    known = _EXIT_CODES.get(code)
    if known is not None:
        name, description, ok, crash = known
        return ExitCodeInfo(code=code, name=name, description=description,
                            ok=ok, crash=crash)
    if code == 0:
        return ExitCodeInfo(
            code=0, name="ok",
            description="успешное завершение (0)", ok=True, crash=False)
    if code >= 0x80000000:
        return ExitCodeInfo(
            code=code, name=f"ntstatus_{code:08x}",
            description=f"аварийный код NTSTATUS {code:#010x}",
            ok=False, crash=True)
    return ExitCodeInfo(
        code=code, name=f"exit_{code}",
        description=f"ненулевой код возврата {code}",
        ok=False, crash=False)


# ─── Декодирование вывода ─────────────────────────────────────────

_COMMON_TEXT = set(
    "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789 .,:;!?-+*/=()[]{}\"'"
    "\n\r\t"
)


def _decode_score(text: str) -> int:
    return sum(1 for ch in text if ch in _COMMON_TEXT)


def decode_output(data: Any) -> str:
    """Декодировать вывод mmain.exe: UTF-8, затем cp1251 или cp866.

    UTF-8 проверяется первым: многобайтовые последовательности UTF-8 почти
    всегда неверны как cp1251/cp866. Между cp1251 и cp866 выбор идет по
    правдоподобию текста: обе однобайтовые кодировки декодируют одни и те же
    байты, но неверная дает редкие знаки вместо букв.
    """
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    raw = bytes(data)
    try:
        return raw.decode("utf-8")
    except (UnicodeDecodeError, LookupError):
        pass
    variants: List[Tuple[int, str]] = []
    for encoding in ("cp1251", "cp866"):
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            text = raw.decode(encoding, errors="replace")
        variants.append((_decode_score(text), text))
    # При равном счете предпочтение отдается cp1251 (родная кодировка
    # русской Windows и справки SimInTech).
    if variants[0][0] >= variants[1][0]:
        return variants[0][1]
    return variants[1][1]


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return str(value).encode("utf-8")


# ─── Проверка аргументов и имен ───────────────────────────────────

_SAFE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_OPID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: Максимальная длина текста макроса (защита от случайной огромной записи).
MAX_MACRO_BYTES = 256 * 1024

#: Кавычки, которые mmain.exe или оболочка могут понять как синтаксис.
_QUOTES = ("\"", "'", "`")


def _is_number(text: str) -> bool:
    try:
        value = float(text.replace(",", "."))
    except (TypeError, ValueError):
        return False
    return math.isfinite(value)


def _check_common(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise CliValidationError(f"{name}: ожидается непустая строка")
    for ch in value:
        if ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
            raise CliValidationError(
                f"{name}: пробелы и управляющие символы недопустимы "
                f"для mmain.exe: {value!r}")
        if ch in _QUOTES:
            raise CliValidationError(
                f"{name}: кавычки недопустимы для mmain.exe: {value!r}")
    return value


def validate_arg(value: str, name: str = "arg", *,
                 option_like: bool = False) -> str:
    """Проверить значение аргумента командной строки mmain.exe.

    Пробелы, кавычки и управляющие символы запрещены: mmain.exe разбирает
    собственную командную строку, и такой символ превратил бы значение в
    дополнительные опции. При `option_like=True` запрещены ведущие `/` и
    `-`, кроме чисел (отрицательное число опцией не является).
    """
    text = _check_common(value, name)
    if option_like and text.startswith(("/", "-")) and not _is_number(text):
        raise CliValidationError(
            f"{name}: значение не должно начинаться с '/' или '-' "
            f"(будет принято за опцию mmain.exe): {value!r}")
    return text


def validate_path_arg(value: str, name: str = "path") -> str:
    """Проверить путь-аргумент mmain.exe: пробелы и кириллица допустимы.

    mmain.exe получает аргументы списком и сам разбирает командную строку;
    кавычки, переводы строк и управляющие символы запрещены, а обычные
    пробелы и кириллица в именах проектов допустимы (как в STT).
    """
    if not value:
        raise CliValidationError(f"{name}: ожидается непустая строка")
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127:
            raise CliValidationError(
                f"{name}: управляющие символы недопустимы: {value!r}")
        if ch in _QUOTES:
            raise CliValidationError(
                f"{name}: кавычки недопустимы: {value!r}")
    return value


def validate_name(value: str, name: str = "name") -> str:
    """Проверить безопасное ASCII-имя параметра или проекта."""
    text = _check_common(value, name)
    if not _SAFE_NAME_RE.fullmatch(text):
        raise CliValidationError(
            f"{name}: недопустимое имя {value!r}; разрешены латиница, "
            f"цифры и символы _ . -")
    return text


def validate_opid(opid: object) -> str:
    """Проверить идентификатор операции: безопасные ASCII-символы."""
    if not isinstance(opid, str) or not _OPID_RE.fullmatch(opid):
        raise CliValidationError(
            f"opid: ожидаются латиница, цифры, '_' или '-' (до 64 символов), "
            f"получено {opid!r}")
    return opid


def validate_positive_number(value: Any, name: str = "value") -> float:
    """Проверить конечное положительное число (для timeout и end_time)."""
    if isinstance(value, bool):
        raise CliValidationError(f"{name}: ожидается число, не bool")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise CliValidationError(
            f"{name}: ожидается число, получено {value!r}") from exc
    if not math.isfinite(number) or number <= 0:
        raise CliValidationError(
            f"{name}: ожидается конечное положительное число, "
            f"получено {value!r}")
    return number


def format_number(value: float) -> str:
    """Компактная запись числа для /setparameter без лишних нулей."""
    if float(value).is_integer():
        return str(int(value))
    return repr(float(value))


# ─── Поиск mmain.exe ──────────────────────────────────────────────

def _default_mmain_candidates(platform: Optional[str] = None) -> List[str]:
    current = platform or sys.platform
    if current == "win32":
        return [r"C:\SimInTech64\bin\mmain.exe"]
    return ["/mnt/c/SimInTech64/bin/mmain.exe"]


def _resolve_mmain_candidate(
        value: str,
        exists: Callable[[str], bool]) -> Optional[str]:
    if not value:
        return None
    if exists(value):
        return value
    if os.path.isdir(value):
        for suffix in ("mmain.exe", os.path.join("bin", "mmain.exe")):
            candidate = os.path.join(value, suffix)
            if exists(candidate):
                return candidate
    return None


def find_mmain(
        explicit: Optional[str] = None,
        *,
        env: Optional[Mapping[str, str]] = None,
        platform: Optional[str] = None,
        exists: Optional[Callable[[str], bool]] = None,
        candidate_paths: Optional[Sequence[str]] = None,
) -> str:
    """Найти mmain.exe: явный путь, переменные среды, стандартные места.

    Порядок поиска: `explicit`; `SIMINTECH_MMAIN` (файл или каталог);
    `SIMINTECH_PATH` и `SIMINTECH` (корень поставки, `mmain.exe` или
    `bin/mmain.exe`); затем стандартные пути Windows и WSL
    (`/mnt/c/SimInTech64/bin/mmain.exe`).
    """
    is_file = exists or os.path.isfile
    environment: Mapping[str, str] = env if env is not None else os.environ

    if explicit:
        found = _resolve_mmain_candidate(explicit, is_file)
        if found is None:
            raise MmainNotFoundError(
                f"mmain.exe не найден по явному пути: {explicit}")
        return os.path.abspath(found)

    for variable in ("SIMINTECH_MMAIN", "SIMINTECH_PATH", "SIMINTECH"):
        raw = (environment.get(variable) or "").strip()
        found = _resolve_mmain_candidate(raw, is_file)
        if found is not None:
            return os.path.abspath(found)

    candidates = list(candidate_paths) if candidate_paths is not None \
        else _default_mmain_candidates(platform)
    for candidate in candidates:
        if is_file(candidate):
            return os.path.abspath(candidate)

    checked = ", ".join(candidates) if candidates else "нет кандидатов"
    raise MmainNotFoundError(
        f"mmain.exe не найден. Укажите путь явно или задайте "
        f"SIMINTECH_MMAIN/SIMINTECH_PATH/SIMINTECH. Проверено: {checked}")


def _resolve_mmain_for_run(
        mmain_path: Optional[str],
        env: Optional[Mapping[str, str]],
        run_callable: Optional["RunCallable"],
) -> str:
    if mmain_path is not None:
        if run_callable is not None:
            return mmain_path
        return find_mmain(mmain_path, env=env)
    if run_callable is not None:
        try:
            return find_mmain(env=env)
        except MmainNotFoundError:
            return "mmain.exe"
    return find_mmain(env=env)


# ─── Процессы и таймаут ───────────────────────────────────────────

@dataclass(frozen=True)
class ProcessOutput:
    """Сырой результат дочернего процесса."""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


#: Тип подменяемого запуска: `(cmd, timeout=...)` -> CompletedProcess/ProcessOutput.
RunCallable = Callable[..., Any]

#: Точка запуска по умолчанию; тесты подменяют ее или передают run_callable.
DEFAULT_RUNNER: Optional[RunCallable] = None

_ERROR_MODE_SET = False


def set_error_mode() -> None:
    """Подавить окна WER и критические ошибки Windows для дочерних процессов."""
    global _ERROR_MODE_SET
    if sys.platform != "win32" or _ERROR_MODE_SET:
        return
    try:
        import ctypes

        windll: Any = getattr(ctypes, "windll", None)
        if windll is None:
            return
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
        _ERROR_MODE_SET = True
    except Exception:                                          # noqa: BLE001
        pass


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Завершить только дерево своего процесса, не трогая чужие."""
    pid = proc.pid
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
        except Exception:                                      # noqa: BLE001
            pass
        try:
            proc.kill()
        except Exception:                                      # noqa: BLE001
            pass
    else:
        try:
            # start_new_session=True делает pgid равным pid потомка.
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except Exception:                                  # noqa: BLE001
                pass
    try:
        proc.communicate(timeout=5)
    except Exception:                                          # noqa: BLE001
        try:
            proc.wait(timeout=5)
        except Exception:                                      # noqa: BLE001
            pass


def _run_process(
        cmd: Sequence[str],
        *,
        timeout: float,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str] = None,
) -> ProcessOutput:
    """Запустить процесс с таймаутом и убийством дерева при превышении."""
    set_error_mode()
    popen_kwargs: Dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
        "cwd": cwd,
        "env": dict(env) if env is not None else None,
    }
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if creationflags:
            popen_kwargs["creationflags"] = creationflags
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = cast(
            subprocess.Popen[bytes],
            subprocess.Popen(list(cmd), **popen_kwargs))
    except OSError as exc:
        raise CliError(
            f"не удалось запустить {cmd[0]!r}: {type(exc).__name__}: {exc}"
        ) from exc
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        partial_out = _as_bytes(exc.output)
        partial_err = _as_bytes(exc.stderr)
        raise CliTimeoutError(
            f"тайм-аут {timeout:g} с: mmain.exe не завершился, "
            f"дерево процессов завершено",
            stdout=decode_output(partial_out),
            stderr=decode_output(partial_err),
            command=tuple(str(item) for item in cmd),
        ) from exc
    return ProcessOutput(
        returncode=int(proc.returncode),
        stdout=_as_bytes(stdout),
        stderr=_as_bytes(stderr),
    )


def _call_runner(
        runner: RunCallable,
        cmd: Sequence[str],
        timeout: float,
        env: Optional[Mapping[str, str]],
        cwd: Optional[str] = None,
) -> Any:
    """Вызвать подменяемый запуск, передавая только поддержанные kwargs."""
    kwargs: Dict[str, Any] = {"timeout": timeout}
    try:
        parameters = inspect.signature(runner).parameters
        accepts_var_kw = any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in parameters.values())
        if accepts_var_kw or "env" in parameters:
            kwargs["env"] = env
        if cwd is not None and (accepts_var_kw or "cwd" in parameters):
            kwargs["cwd"] = cwd
    except (TypeError, ValueError):
        pass
    try:
        return runner(cmd, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise CliTimeoutError(
            f"тайм-аут {timeout:g} с: {type(exc).__name__}: "
            f"mmain.exe не завершился",
            stdout=decode_output(exc.output),
            stderr=decode_output(exc.stderr),
            command=tuple(str(item) for item in cmd),
        ) from exc


def _coerce_output(raw: Any, cmd: Sequence[str]) -> ProcessOutput:
    if isinstance(raw, ProcessOutput):
        return raw
    returncode = getattr(raw, "returncode", None)
    if returncode is None:
        raise CliError(
            f"run_callable вернул объект без returncode: {type(raw).__name__}")
    return ProcessOutput(
        returncode=int(returncode),
        stdout=_as_bytes(getattr(raw, "stdout", b"")),
        stderr=_as_bytes(getattr(raw, "stderr", b"")),
    )


def _execute(
        cmd: Sequence[str],
        timeout: float,
        *,
        run_callable: Optional[RunCallable],
        env: Optional[Mapping[str, str]],
        cwd: Optional[str] = None,
) -> ProcessOutput:
    runner = run_callable if run_callable is not None else DEFAULT_RUNNER
    if runner is None:
        raw: Any = _run_process(cmd, timeout=timeout, env=env, cwd=cwd)
    else:
        raw = _call_runner(runner, cmd, timeout, env, cwd=cwd)
    return _coerce_output(raw, cmd)


# ─── Копия проекта и артефакты ────────────────────────────────────

@dataclass(frozen=True)
class StagedCopy:
    """Копия проектного пакета `<stem>.sitmcp-<opid>` рядом с исходником."""

    source_path: str
    copy_path: str
    opid: str
    sidecars: Tuple[str, ...]
    artifacts_dir: str

    @property
    def source(self) -> str:
        return self.source_path

    @property
    def copy(self) -> str:
        return self.copy_path


def generate_opid() -> str:
    """Уникальный идентификатор операции (8 шестнадцатеричных символов)."""
    return secrets.token_hex(4)


def _txn_root() -> str:
    raw = (os.environ.get("SIMINTECH_MCP_TXN_DIR") or "").strip()
    if raw:
        return raw
    local_appdata = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_appdata:
        return os.path.join(local_appdata, "simintech-mcp", "txn")
    return os.path.join(tempfile.gettempdir(), "simintech-mcp", "txn")


def default_artifacts_dir(opid: str) -> str:
    """Каталог артефактов транзакции для данного opid."""
    validate_opid(opid)
    return os.path.join(_txn_root(), opid)


def _prepare_artifacts(
        opid: Optional[str],
        artifacts_dir: Optional[str],
) -> Tuple[str, str]:
    if opid is None:
        opid = generate_opid()
    validate_opid(opid)
    directory = artifacts_dir or default_artifacts_dir(opid)
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        raise CliError(
            f"не удалось создать каталог артефактов {directory!r}: {exc}"
        ) from exc
    return opid, directory


def stage_project_copy(
        project_path: str,
        *,
        opid: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
) -> StagedCopy:
    """Сделать копию проекта `<stem>.sitmcp-<opid>.prt` и `.mgr`/`.db`.

    Копия лежит рядом с исходником, чтобы относительные ссылки проекта
    работали. Исходные файлы не меняются.
    """
    validate_path_arg(project_path, "project_path")
    source = os.path.abspath(project_path)
    if not os.path.isfile(source):
        raise CliValidationError(
            f"project_path: файл проекта не найден: {project_path}")

    directory = os.path.dirname(source)
    stem, suffix = os.path.splitext(os.path.basename(source))
    if not suffix:
        suffix = ".prt"

    if opid is None:
        for _ in range(32):
            candidate = generate_opid()
            candidate_path = os.path.join(
                directory, f"{stem}.sitmcp-{candidate}{suffix}")
            if not os.path.exists(candidate_path):
                opid = candidate
                break
        else:
            raise CliError("не удалось подобрать уникальный opid для копии")
    validate_opid(opid)
    copy_path = os.path.join(directory, f"{stem}.sitmcp-{opid}{suffix}")
    if os.path.exists(copy_path):
        raise CliError(
            f"копия проекта уже существует: {copy_path}; выберите другой opid")

    _opid, artifacts = _prepare_artifacts(opid, artifacts_dir)
    created: List[str] = []
    sidecars: List[str] = []
    try:
        shutil.copy2(source, copy_path)
        created.append(copy_path)
        base = f"{stem}.sitmcp-{opid}"
        for extension in (".mgr", ".db"):
            source_side = os.path.join(directory, f"{stem}{extension}")
            dest_side = os.path.join(directory, f"{base}{extension}")
            if os.path.isfile(source_side):
                shutil.copy2(source_side, dest_side)
                created.append(dest_side)
                sidecars.append(dest_side)
    except OSError as exc:
        for path in created:
            try:
                os.remove(path)
            except OSError:
                pass
        raise CliError(
            f"не удалось подготовить копию проекта: {type(exc).__name__}: "
            f"{exc}") from exc

    return StagedCopy(
        source_path=source,
        copy_path=copy_path,
        opid=opid,
        sidecars=tuple(sidecars),
        artifacts_dir=artifacts,
    )


def cleanup_staged(staged: StagedCopy, *,
                   keep_copy: bool = False) -> Tuple[str, ...]:
    """Удалить только свои файлы копии `<stem>.sitmcp-<opid>.*`.

    Шаблон имени и то, что файл лежит рядом с исходником, проверяются до
    удаления. Чужие файлы, исходник и артефакты не трогаются.
    """
    if keep_copy:
        return ()
    source_dir = os.path.dirname(os.path.abspath(staged.source_path))
    candidates = [staged.copy_path, *staged.sidecars]
    removed: List[str] = []
    marker = f".sitmcp-{staged.opid}."
    for path in candidates:
        absolute = os.path.abspath(path)
        name = os.path.basename(absolute)
        if os.path.dirname(absolute) != source_dir:
            continue
        if marker not in name:
            continue
        if os.path.islink(absolute) or not os.path.isfile(absolute):
            continue
        try:
            os.remove(absolute)
            removed.append(absolute)
        except OSError:
            pass
    return tuple(removed)


def _file_state(
        path: str, *, want_hash: bool = True
) -> Optional[Tuple[int, int, Optional[str]]]:
    """Состояние файла для проверки, что артефакт действительно создан."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    digest: Optional[str] = None
    try:
        with open(path, "rb") as handle:
            stat = os.fstat(handle.fileno())
            if want_hash:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        pass
    return (stat.st_mtime_ns, stat.st_size, digest)


def _artifact_created(path: str,
                      before: Optional[Tuple[int, int, Optional[str]]]
                      ) -> bool:
    """Появился ли артефакт и изменился ли он относительно состояния до."""
    try:
        stat = os.stat(path)
    except OSError:
        return False
    if not os.path.isfile(path) or stat.st_size <= 0:
        return False
    if before is None:
        return True
    if stat.st_mtime_ns != before[0] or stat.st_size != before[1]:
        return True
    after = _file_state(path, want_hash=True)
    return (after is not None and before[2] is not None
            and after[2] != before[2])


def _combine_logs(stdout: str, stderr: str) -> str:
    if stderr:
        return (stdout + "\n" if stdout else "") + stderr
    return stdout


def _write_logs(artifacts_dir: str, stdout: str, stderr: str) -> None:
    combined = _combine_logs(stdout, stderr)
    for name, content in (
            ("stdout.log", stdout),
            ("stderr.log", stderr),
            ("mmain.log", combined)):
        path = os.path.join(artifacts_dir, name)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
        except OSError:
            pass


def _write_manifest(artifacts_dir: str, payload: Dict[str, Any]) -> Optional[str]:
    path = os.path.join(artifacts_dir, "manifest.json")
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except OSError:
        return None
    return path


def _list_artifacts(artifacts_dir: str) -> Tuple[str, ...]:
    try:
        names = sorted(os.listdir(artifacts_dir))
    except OSError:
        return ()
    result: List[str] = []
    for name in names:
        path = os.path.join(artifacts_dir, name)
        if os.path.isfile(path):
            result.append(path)
    return tuple(result)


def _write_macro_file(path: str, macro_text: str) -> str:
    """Записать макрос в cp1251 (родная кодировка SimInTech), иначе UTF-8."""
    try:
        raw = macro_text.encode("cp1251")
    except UnicodeEncodeError:
        raw = macro_text.encode("utf-8")
    try:
        with open(path, "wb") as handle:
            handle.write(raw)
    except OSError as exc:
        raise CliError(
            f"не удалось записать файл макроса {path!r}: {exc}") from exc
    return path


# ─── Сборка команд ────────────────────────────────────────────────

def build_macro_command(mmain_path: str, macro_path: str) -> List[str]:
    validate_path_arg(macro_path, "macro_path")
    return [mmain_path, "/silentmode", "/macros", macro_path]


def build_save_as_command(mmain_path: str, project_path: str,
                          output_path: str) -> List[str]:
    validate_path_arg(project_path, "project_path")
    validate_path_arg(output_path, "output_path")
    return [mmain_path, "/silentmode", project_path, "/saveas", output_path,
            "/close", "/exit"]


def build_run_project_command(
        mmain_path: str,
        project_path: str,
        end_time: Optional[float] = None,
) -> List[str]:
    validate_path_arg(project_path, "project_path")
    command = [mmain_path, "/silentmode", project_path]
    if end_time is not None:
        number = validate_positive_number(end_time, "end_time")
        command.extend(["/setparameter", "endtime", format_number(number)])
    command.extend(["/start", "/run", "/exitonstop"])
    return command


# ─── Результат запуска ────────────────────────────────────────────

@dataclass(frozen=True)
class CliRunResult:
    """Итог одного headless-запуска: код, логи, артефакты и предупреждения."""

    operation: str
    ok: bool
    returncode: Optional[int]
    exit_info: Optional[ExitCodeInfo]
    stdout: str
    stderr: str
    log: str
    command: Tuple[str, ...]
    opid: str
    artifacts_dir: str
    artifacts: Tuple[str, ...]
    error: str = ""
    warnings: Tuple[str, ...] = ()
    copy_path: Optional[str] = None
    sidecars: Tuple[str, ...] = ()
    macro_path: Optional[str] = None
    output_path: Optional[str] = None
    marker_path: Optional[str] = None
    timed_out: bool = False
    duration_s: float = 0.0
    staged: Optional[StagedCopy] = None

    @property
    def code(self) -> Optional[int]:
        return self.returncode

    @property
    def success(self) -> bool:
        return self.ok

    @property
    def output(self) -> str:
        return self.log


def _manifest_payload(
        result_kwargs: Dict[str, Any],
        command: Sequence[str],
        opid: str,
        duration_s: float,
        output: Optional[ProcessOutput],
        exit_info: Optional[ExitCodeInfo],
) -> Dict[str, Any]:
    return {
        "schema": "simintech-cli-run/1",
        "operation": result_kwargs.get("operation"),
        "opid": opid,
        "command": list(command),
        "returncode": None if output is None else output.returncode,
        "exit_name": None if exit_info is None else exit_info.name,
        "exit_description": None if exit_info is None else exit_info.description,
        "duration_s": duration_s,
        "ok": result_kwargs.get("ok"),
        "error": result_kwargs.get("error", ""),
        "warnings": list(result_kwargs.get("warnings", ())),
        "copy_path": result_kwargs.get("copy_path"),
        "output_path": result_kwargs.get("output_path"),
        "marker_path": result_kwargs.get("marker_path"),
    }


def ensure_closeapp(macro_text: str) -> str:
    """Добавить `closeapp;` перед последним `end;`, если его ещё нет.

    Без `closeapp` процесс mmain.exe после макроса остаётся жив
    (живой замер: automation/macros.md), и headless-вызов упирается в
    таймаут. Чужой закрывающий вызов не дублируется.
    """
    if "closeapp" in macro_text.lower():
        return macro_text
    stripped = macro_text.rstrip()
    if not stripped.endswith("end;"):
        return macro_text
    return stripped[:-4] + "closeapp;\nend;"


# ─── run_macro ────────────────────────────────────────────────────

def run_macro(
        project_path: str,
        macro_text: str,
        timeout: float = 300,
        *,
        opid: Optional[str] = None,
        mmain_path: Optional[str] = None,
        keep_copy: bool = False,
        artifacts_dir: Optional[str] = None,
        marker_path: Optional[str] = None,
        run_callable: Optional[RunCallable] = None,
        env: Optional[Mapping[str, str]] = None,
) -> CliRunResult:
    """Выполнить макрос SimInTech через `mmain.exe /silentmode /macros`.

    Макрос записывается в файл (cp1251 или utf-8); проект копируется рядом с
    исходником и после прогона удаляется, если `keep_copy=False`. Если задан
    `marker_path`, исход определяется наличием маркера: ненулевой аварийный
    код при созданном маркере дает успех с предупреждением, а нулевой код без
    маркера - отказ.
    """
    _require_process_launch("run_macro_file")
    timeout_s = validate_positive_number(timeout, "timeout")
    validate_path_arg(project_path, "project_path")
    if "\x00" in macro_text:
        raise CliValidationError("macro_text: NUL-символ недопустим")
    if len(macro_text.encode("utf-8")) > MAX_MACRO_BYTES:
        raise CliValidationError(
            f"macro_text: длина больше {MAX_MACRO_BYTES} байт")
    if marker_path is not None:
        validate_path_arg(marker_path, "marker_path")

    mmain = _resolve_mmain_for_run(mmain_path, env, run_callable)
    staged = stage_project_copy(
        project_path, opid=opid, artifacts_dir=artifacts_dir)
    if "{project}" in macro_text:
        macro_text = macro_text.replace(
            "{project}", staged.copy_path.replace("\\", "/"))
    macro_text = ensure_closeapp(macro_text)
    macro_path = os.path.join(staged.artifacts_dir, "macro.txt")
    _write_macro_file(macro_path, macro_text)
    command = build_macro_command(mmain, macro_path)
    cwd = os.path.dirname(os.path.abspath(staged.copy_path)) or None

    started = time.monotonic()
    try:
        output = _execute(command, timeout_s, run_callable=run_callable,
                          env=env, cwd=cwd)
    finally:
        cleanup_staged(staged, keep_copy=keep_copy)
    duration_s = time.monotonic() - started

    exit_info = classify_exit_code(output.returncode)
    stdout = decode_output(output.stdout)
    stderr = decode_output(output.stderr)
    _write_logs(staged.artifacts_dir, stdout, stderr)
    combined = _combine_logs(stdout, stderr)
    warnings: List[str] = []
    error = ""
    ok = exit_info.ok

    if marker_path is not None:
        marker_ok = os.path.isfile(marker_path) and \
            os.path.getsize(marker_path) > 0
        if marker_ok:
            ok = True
            if not exit_info.ok:
                warnings.append(
                    f"код возврата {exit_info}, но маркер создан: "
                    f"успех определен по артефакту")
        else:
            ok = False
            error = f"маркер не создан: {marker_path}"
            if not exit_info.ok:
                error += f"; {exit_info}"
    elif not exit_info.ok:
        error = f"mmain.exe завершился с ошибкой: {exit_info}"

    result = CliRunResult(
        operation="run_macro",
        ok=ok,
        returncode=output.returncode,
        exit_info=exit_info,
        stdout=stdout,
        stderr=stderr,
        log=combined,
        command=tuple(command),
        opid=staged.opid,
        artifacts_dir=staged.artifacts_dir,
        artifacts=(),
        error=error,
        warnings=tuple(warnings),
        copy_path=staged.copy_path,
        sidecars=staged.sidecars,
        macro_path=macro_path,
        marker_path=marker_path,
        duration_s=duration_s,
        staged=staged,
    )
    payload = _manifest_payload(
        {
            "operation": result.operation,
            "ok": result.ok,
            "error": result.error,
            "warnings": result.warnings,
            "copy_path": result.copy_path,
            "marker_path": result.marker_path,
        },
        command, staged.opid, duration_s, output, exit_info)
    _write_manifest(staged.artifacts_dir, payload)
    artifacts = _list_artifacts(staged.artifacts_dir)
    return replace(result, artifacts=artifacts)


# ─── convert_project / save_as ────────────────────────────────────

def _convert_project_impl(
        operation: str,
        project_path: str,
        output_path: str,
        timeout: float,
        *,
        opid: Optional[str],
        mmain_path: Optional[str],
        artifacts_dir: Optional[str],
        run_callable: Optional[RunCallable],
        env: Optional[Mapping[str, str]],
) -> CliRunResult:
    _require_process_launch(operation)
    timeout_s = validate_positive_number(timeout, "timeout")
    validate_path_arg(project_path, "project_path")
    validate_path_arg(output_path, "output_path")
    source_abs = os.path.abspath(project_path)
    output_abs = os.path.abspath(output_path)
    if not os.path.isfile(source_abs):
        raise CliValidationError(
            f"project_path: файл проекта не найден: {project_path}")
    if os.path.normcase(source_abs) == os.path.normcase(output_abs):
        raise CliValidationError(
            "output_path: нельзя записывать результат поверх исходного "
            "проекта")
    parent = os.path.dirname(output_abs) or "."
    if not os.path.isdir(parent):
        raise CliValidationError(
            f"output_path: каталог назначения не существует: {parent}")
    if os.path.isdir(output_abs):
        raise CliValidationError(
            f"output_path: путь указывает на каталог: {output_path}")

    opid_value, artifact_dir = _prepare_artifacts(opid, artifacts_dir)
    mmain = _resolve_mmain_for_run(mmain_path, env, run_callable)
    command = build_save_as_command(
        mmain, source_abs, output_abs)
    before = _file_state(output_abs, want_hash=True) \
        if os.path.exists(output_abs) else None

    started = time.monotonic()
    output = _execute(command, timeout_s, run_callable=run_callable, env=env)
    duration_s = time.monotonic() - started

    exit_info = classify_exit_code(output.returncode)
    stdout = decode_output(output.stdout)
    stderr = decode_output(output.stderr)
    _write_logs(artifact_dir, stdout, stderr)
    combined = _combine_logs(stdout, stderr)
    warnings: List[str] = []
    error = ""
    artifact_ok = _artifact_created(output_abs, before)
    if artifact_ok:
        ok = True
        if not exit_info.ok:
            warnings.append(
                f"код возврата {exit_info}, но артефакт {output_abs} "
                f"создан: успех определен по артефакту")
    else:
        ok = False
        error = f"артефакт не создан или не обновлен: {output_abs}"
        if not exit_info.ok:
            error += f"; {exit_info}"

    result = CliRunResult(
        operation=operation,
        ok=ok,
        returncode=output.returncode,
        exit_info=exit_info,
        stdout=stdout,
        stderr=stderr,
        log=combined,
        command=tuple(command),
        opid=opid_value,
        artifacts_dir=artifact_dir,
        artifacts=(),
        error=error,
        warnings=tuple(warnings),
        output_path=output_abs,
        duration_s=duration_s,
    )
    payload = _manifest_payload(
        {
            "operation": result.operation,
            "ok": result.ok,
            "error": result.error,
            "warnings": result.warnings,
            "output_path": result.output_path,
        },
        command, opid_value, duration_s, output, exit_info)
    _write_manifest(artifact_dir, payload)
    return replace(result, artifacts=_list_artifacts(artifact_dir))


def convert_project(
        project_path: str,
        output_path: str,
        timeout: float = 300,
        *,
        opid: Optional[str] = None,
        mmain_path: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
        run_callable: Optional[RunCallable] = None,
        env: Optional[Mapping[str, str]] = None,
) -> CliRunResult:
    """Конвертировать проект через `mmain.exe /silentmode <prt> /saveas <out>`.

    Успех проверяется по появлению или обновлению выходного файла: нулевой
    код возврата без артефакта - отказ, аварийный код после записи артефакта -
    успех с предупреждением.
    """
    return _convert_project_impl(
        "convert_project", project_path, output_path, timeout,
        opid=opid, mmain_path=mmain_path, artifacts_dir=artifacts_dir,
        run_callable=run_callable, env=env)


def save_as(
        project_path: str,
        output_path: str,
        timeout: float = 300,
        *,
        opid: Optional[str] = None,
        mmain_path: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
        run_callable: Optional[RunCallable] = None,
        env: Optional[Mapping[str, str]] = None,
) -> CliRunResult:
    """Синоним `convert_project` для команды `/saveas`."""
    return _convert_project_impl(
        "save_as", project_path, output_path, timeout,
        opid=opid, mmain_path=mmain_path, artifacts_dir=artifacts_dir,
        run_callable=run_callable, env=env)


# ─── run_project_file ─────────────────────────────────────────────

def run_project_file(
        project_path: str,
        end_time: Optional[float] = None,
        timeout: float = 300,
        *,
        opid: Optional[str] = None,
        mmain_path: Optional[str] = None,
        keep_copy: bool = False,
        artifacts_dir: Optional[str] = None,
        run_callable: Optional[RunCallable] = None,
        env: Optional[Mapping[str, str]] = None,
) -> CliRunResult:
    """Открыть копию проекта и выполнить расчет в headless-режиме.

    Команда: `/silentmode <copy> [/setparameter endtime <N>] /start /run
    /exitonstop`. Результат расчета по файлу не проверяется: код возврата
    не доказывает успешный расчет, поэтому в предупреждениях это сказано.
    """
    _require_process_launch("run_project_file")
    timeout_s = validate_positive_number(timeout, "timeout")
    validate_path_arg(project_path, "project_path")
    if end_time is not None:
        end_time = validate_positive_number(end_time, "end_time")

    mmain = _resolve_mmain_for_run(mmain_path, env, run_callable)
    staged = stage_project_copy(
        project_path, opid=opid, artifacts_dir=artifacts_dir)
    command = build_run_project_command(mmain, staged.copy_path, end_time)

    started = time.monotonic()
    try:
        output = _execute(command, timeout_s, run_callable=run_callable,
                          env=env)
    finally:
        cleanup_staged(staged, keep_copy=keep_copy)
    duration_s = time.monotonic() - started

    exit_info = classify_exit_code(output.returncode)
    stdout = decode_output(output.stdout)
    stderr = decode_output(output.stderr)
    _write_logs(staged.artifacts_dir, stdout, stderr)
    combined = _combine_logs(stdout, stderr)
    warnings = [
        "артефакты расчета не проверены: код возврата не доказывает "
        "успешный результат расчета",
    ]
    error = ""
    ok = exit_info.ok
    if not ok:
        error = f"mmain.exe завершился с ошибкой: {exit_info}"

    result = CliRunResult(
        operation="run_project_file",
        ok=ok,
        returncode=output.returncode,
        exit_info=exit_info,
        stdout=stdout,
        stderr=stderr,
        log=combined,
        command=tuple(command),
        opid=staged.opid,
        artifacts_dir=staged.artifacts_dir,
        artifacts=(),
        error=error,
        warnings=tuple(warnings),
        copy_path=staged.copy_path,
        sidecars=staged.sidecars,
        duration_s=duration_s,
        staged=staged,
    )
    payload = _manifest_payload(
        {
            "operation": result.operation,
            "ok": result.ok,
            "error": result.error,
            "warnings": result.warnings,
            "copy_path": result.copy_path,
        },
        command, staged.opid, duration_s, output, exit_info)
    payload["end_time"] = end_time
    _write_manifest(staged.artifacts_dir, payload)
    return replace(result, artifacts=_list_artifacts(staged.artifacts_dir))
