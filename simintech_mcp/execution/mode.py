"""Режим исполнения сервера и политика запрета COM и запуска процессов.

Переменные окружения:

* ``SIMINTECH_MCP_BACKEND=auto|cli|file|com``. Если не задана, действует
  переходное значение ``com`` ради совместимости с ещё не мигрированными
  COM-инструментами. Явный ``auto`` строгий: только доказанные файловые,
  CLI и пассивные маршруты, COM не запускается.
* ``SIMINTECH_MCP_NO_COM``: истинные значения ``1/true/yes/on`` включают
  строгий запрет COM, ложные ``0/false/no/off`` его выключают; любое другое
  значение это ошибка конфигурации. С ``com`` сочетание запрещено; с ``file``
  сохраняется более строгий ``file``; с ``auto`` сохраняется строгий ``auto``
  (ограничение только сужает разрешения, а не открывает CLI-маршруты); с
  ``cli`` и значением по умолчанию даёт ``cli``.

Неизвестный backend и некорректный ``NO_COM`` дают явную ошибку при проверке
конфигурации и при первом обращении к политике, без запуска COM.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Mapping, Optional

from fastmcp.exceptions import ToolError


BACKEND_ENV = "SIMINTECH_MCP_BACKEND"
NO_COM_ENV = "SIMINTECH_MCP_NO_COM"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


class ExecutionMode(str, Enum):
    """Режим выбора маршрута исполнения."""

    AUTO = "auto"
    CLI = "cli"
    FILE = "file"
    COM = "com"


@dataclass(frozen=True)
class PolicyRefusalInfo:
    """Структурированная причина отказа политики."""

    code: str
    mode: str
    operation: str
    requested: str
    reason: str
    hint: str

    def as_dict(self) -> Dict[str, str]:
        return {
            "code": self.code,
            "mode": self.mode,
            "operation": self.operation,
            "requested": self.requested,
            "reason": self.reason,
            "hint": self.hint,
        }

    def format(self) -> str:
        head = f"Инструмент «{self.operation}»" if self.operation else "Операция"
        text = f"{head} недоступен: {self.reason}"
        if self.hint:
            text += f"\n{self.hint}"
        return text


class PolicyRefusal(ToolError):
    """Отказ политики исполнения с машинно-читаемой причиной."""

    def __init__(self, info: PolicyRefusalInfo, *,
                 message: Optional[str] = None) -> None:
        self.info = info
        self.code = info.code
        self.mode = info.mode
        self.operation = info.operation
        self.requested = info.requested
        self.reason = info.reason
        self.hint = info.hint
        super().__init__(message if message is not None else info.format())


class PolicyConfigurationError(ToolError, ValueError):
    """Некорректная конфигурация режима исполнения."""

    def __init__(self, reason: str, *, operation: str = "",
                 hint: str = "") -> None:
        self.code = "config_invalid"
        self.operation = operation
        self.reason = reason
        self.hint = hint
        text = f"Ошибка конфигурации исполнения: {reason}"
        if hint:
            text += f"\n{hint}"
        super().__init__(text)

    def as_dict(self) -> Dict[str, str]:
        return {
            "code": self.code,
            "operation": self.operation,
            "reason": self.reason,
            "hint": self.hint,
        }


def _parse_no_com(raw: Optional[str]) -> bool:
    if raw is None:
        return False
    value = raw.strip().lower()
    if not value:
        return False
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise PolicyConfigurationError(
        f"{NO_COM_ENV}={raw!r} не распознано. Истинные значения: "
        "1, true, yes, on; ложные: 0, false, no, off.",
        operation="configuration",
        hint="Исправьте переменную окружения или удалите её.",
    )


@dataclass(frozen=True)
class ExecutionPolicy:
    """Разрешённые маршруты для текущего режима."""

    mode: ExecutionMode
    source: str
    backend_raw: Optional[str] = None
    no_com: bool = False

    @property
    def com_allowed(self) -> bool:
        """Разрешён ли живой COM (только режим ``com``)."""
        return self.mode is ExecutionMode.COM

    @property
    def strict(self) -> bool:
        """Строгий режим запрещает COM."""
        return not self.com_allowed

    @property
    def cli_process_allowed(self) -> bool:
        """Разрешён ли запуск CLI-инструментов SimInTech (не в ``file``)."""
        return self.mode is not ExecutionMode.FILE

    @property
    def file_allowed(self) -> bool:
        """Локальные файловые операции и чистые вычисления разрешены всегда."""
        return True

    def describe(self) -> str:
        """Краткое человекочитаемое описание режима и разрешённых маршрутов."""
        if self.mode is ExecutionMode.AUTO:
            routes = ("только verified файловые, CLI и пассивные маршруты; "
                      "COM запрещён")
        elif self.mode is ExecutionMode.CLI:
            routes = "файлы и CLI headless; COM запрещён"
        elif self.mode is ExecutionMode.FILE:
            routes = ("только локальные файловые операции и вычисления; "
                      "запуск SimInTech и COM запрещены")
        else:
            routes = ("файлы, CLI и живой COM для переходной совместимости")
        return f"{self.mode.value} ({routes}); источник: {self.source}"

    def com_refusal(self, operation: str,
                    reason: str = "") -> Optional[PolicyRefusalInfo]:
        """Причина отказа для COM-маршрута или ``None``, если он разрешён."""
        if self.com_allowed:
            return None
        if self.mode is ExecutionMode.FILE:
            hint = ("Доступны только локальные файловые операции и чистые "
                    "вычисления. Для CLI задайте SIMINTECH_MCP_BACKEND=cli "
                    "или auto, для живого COM: SIMINTECH_MCP_BACKEND=com.")
        elif self.mode is ExecutionMode.AUTO:
            hint = ("Режим auto разрешает только verified файловые, CLI и "
                    "пассивные маршруты. Для живого COM задайте "
                    "SIMINTECH_MCP_BACKEND=com, для явного CLI: "
                    "SIMINTECH_MCP_BACKEND=cli.")
        else:
            hint = ("Доступны файловые операции, CLI-инструменты (headless) и "
                    "пассивная диагностика. Для живого COM задайте "
                    "SIMINTECH_MCP_BACKEND=com.")
        detail = (f"COM запрещён в режиме исполнения «{self.mode.value}»"
                  + (f" ({self.source})" if self.source else ""))
        if reason:
            detail += f"; {reason}"
        return PolicyRefusalInfo(
            code="com_forbidden_by_mode",
            mode=self.mode.value,
            operation=operation,
            requested="com",
            reason=detail,
            hint=hint,
        )

    def process_refusal(self, operation: str,
                        reason: str = "") -> Optional[PolicyRefusalInfo]:
        """Причина отказа для запуска процесса SimInTech или ``None``."""
        if self.cli_process_allowed:
            return None
        detail = (f"запуск SimInTech запрещён в режиме исполнения "
                  f"«{self.mode.value}» ({self.source})")
        if reason:
            detail += f"; {reason}"
        return PolicyRefusalInfo(
            code="process_forbidden_by_mode",
            mode=self.mode.value,
            operation=operation,
            requested="process",
            reason=detail,
            hint=("Доступны только локальные файловые операции и чистые "
                  "вычисления. Для CLI-запуска задайте "
                  "SIMINTECH_MCP_BACKEND=cli или auto, для COM: "
                  "SIMINTECH_MCP_BACKEND=com."),
        )

    def capability_context(self, **overrides: Any) -> Any:
        """Контекст для ``capabilities``: доступные среды по режиму."""
        from ..capabilities import CapabilityContext

        base: Dict[str, Any] = {
            "com_available": self.com_allowed,
            "cli_available": self.cli_process_allowed,
            "file_available": True,
            "contour_available": self.com_allowed,
            "page_script_available": self.com_allowed,
        }
        base.update(overrides)
        return CapabilityContext(**base)


def parse_policy(environ: Optional[Mapping[str, str]] = None) -> ExecutionPolicy:
    """Разобрать и проверить режим исполнения из окружения."""
    env = os.environ if environ is None else environ
    raw_backend = env.get(BACKEND_ENV)
    backend = (raw_backend or "").strip().lower()
    no_com = _parse_no_com(env.get(NO_COM_ENV))

    if backend == "":
        backend_value: Optional[str] = None
    elif backend in {item.value for item in ExecutionMode}:
        backend_value = backend
    else:
        allowed = ", ".join(item.value for item in ExecutionMode)
        raise PolicyConfigurationError(
            f"{BACKEND_ENV}={raw_backend!r} не распознано. Допустимы: "
            f"{allowed}.",
            operation="configuration",
            hint="Исправьте значение переменной окружения.",
        )

    if backend_value == ExecutionMode.COM.value:
        if no_com:
            raise PolicyConfigurationError(
                f"режим com несовместим с {NO_COM_ENV}=1: COM одновременно "
                "разрешён и запрещён.",
                operation="configuration",
                hint="Уберите SIMINTECH_MCP_NO_COM или задайте "
                     "SIMINTECH_MCP_BACKEND=cli/file.",
            )
        return ExecutionPolicy(
            mode=ExecutionMode.COM,
            source=f"{BACKEND_ENV}=com",
            backend_raw=raw_backend,
            no_com=False,
        )

    if backend_value == ExecutionMode.FILE.value:
        return ExecutionPolicy(
            mode=ExecutionMode.FILE,
            source=f"{BACKEND_ENV}=file",
            backend_raw=raw_backend,
            no_com=no_com,
        )

    if backend_value == ExecutionMode.AUTO.value:
        if no_com:
            return ExecutionPolicy(
                mode=ExecutionMode.AUTO,
                source=f"{BACKEND_ENV}=auto и {NO_COM_ENV}=1",
                backend_raw=raw_backend,
                no_com=True,
            )
        return ExecutionPolicy(
            mode=ExecutionMode.AUTO,
            source=f"{BACKEND_ENV}=auto",
            backend_raw=raw_backend,
            no_com=False,
        )

    if backend_value == ExecutionMode.CLI.value:
        return ExecutionPolicy(
            mode=ExecutionMode.CLI,
            source=(f"{BACKEND_ENV}=cli"
                    + (" и " + NO_COM_ENV + "=1" if no_com else "")),
            backend_raw=raw_backend,
            no_com=no_com,
        )

    if no_com:
        return ExecutionPolicy(
            mode=ExecutionMode.CLI,
            source=f"{NO_COM_ENV}=1",
            backend_raw=raw_backend,
            no_com=True,
        )
    return ExecutionPolicy(
        mode=ExecutionMode.COM,
        source="по умолчанию (переходный com)",
        backend_raw=raw_backend,
        no_com=False,
    )


def current_policy() -> ExecutionPolicy:
    """Действующая политика; ошибка конфигурации всплывает при обращении."""
    return parse_policy(os.environ)


def validate_configuration() -> ExecutionPolicy:
    """Явная проверка конфигурации при старте сервера."""
    return current_policy()
