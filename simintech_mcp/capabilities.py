"""Возможности операций и выбор среды исполнения (COM, CLI, файл).

Модуль описывает, какая операция на каком бэкенде допустима и при каких
условиях выбор запрещен. Правила из проектной спецификации:

* живая COM-сессия с несохраненными правками запрещает CLI (CLI читает диск,
  а не память живого проекта);
* идущий расчет (`state != 0`) запрещает контурный прогон;
* изменившийся исходный файл (`file_changed`) запрещает CLI по устаревшему
  снимку файла;
* для изменяющих операций нет молчаливого перехода на другой механизм:
  недоступность основного бэкенда - отказ, а не тихая подмена;
* `TDataDescriptor` и пошаговый живой контроль остаются COM-only.

Модуль не зависит от COM, Windows и MCP: контекст приходит снаружи, а
результат выбора - значение `Backend`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Dict, FrozenSet, Mapping, Optional, Sequence, Tuple, Union


# ─── Типы ─────────────────────────────────────────────────────────

#: Предел длины скрипта страницы, измеренный на поставке SimInTech.
PAGE_SCRIPT_BUDGET_CHARS = 5000

#: Схема отчета возможностей.
REPORT_SCHEMA = "simintech-capabilities/1"


class Backend(str, Enum):
    """Среда или механизм выполнения операции."""

    COM_LIVE = "com_live"
    CLI_HEADLESS = "cli_headless"
    FILE_ONLY = "file_only"
    CONTOUR = "contour"
    PAGE_SCRIPT = "page_script"
    MACRO = "macro"

    #: Псевдонимы коротких имен (то же значение, что и выше).
    COM = "com_live"
    CLI = "cli_headless"
    FILE = "file_only"


@dataclass(frozen=True)
class OperationCapability:
    """Паспорт одной операции: на каких средах и с какими ограничениями."""

    operation: str
    backends: Tuple[Backend, ...]
    live_required: bool = False
    live_allowed: bool = True
    requires_stopped: bool = False
    shifts_model_time: bool = False
    resets_model_time: bool = False
    writes_model: bool = False
    script_budget_chars: Optional[int] = None
    needs_license: bool = False
    com_only_reason: Optional[str] = None
    limitations: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Принимаем и строки, и перечисления: реестр пишется компактно, а
        # вызывающие тесты могут передать обычные строковые литералы.
        object.__setattr__(
            self,
            "backends",
            tuple(Backend(item) for item in self.backends),
        )
        object.__setattr__(self, "limitations", tuple(self.limitations))


@dataclass(frozen=True)
class CapabilityContext:
    """Состояние живой сессии, файла и доступных сред на момент выбора."""

    live: bool = False
    dirty: bool = False
    state: int = 0
    file_changed: bool = False
    com_available: bool = True
    cli_available: bool = True
    file_available: bool = True
    contour_available: bool = True
    page_script_available: bool = True
    desktop_available: bool = True
    license_available: bool = True
    profile_busy: bool = False
    installation_version: str = ""
    available_backends: Optional[FrozenSet[Backend]] = None

    def is_backend_available(self, backend: Backend) -> bool:
        """Доступна ли среда в этом контексте (без правил безопасности)."""
        if self.available_backends is not None:
            return backend in self.available_backends
        if backend is Backend.FILE_ONLY:
            return self.file_available
        desktop_dependent = backend in (
            Backend.COM_LIVE,
            Backend.CLI_HEADLESS,
            Backend.CONTOUR,
            Backend.PAGE_SCRIPT,
            Backend.MACRO,
        )
        if desktop_dependent and not self.desktop_available:
            return False
        if backend is Backend.COM_LIVE:
            return self.com_available
        if backend is Backend.CLI_HEADLESS:
            return self.cli_available
        if backend is Backend.CONTOUR:
            return self.contour_available and self.com_available
        if backend is Backend.PAGE_SCRIPT:
            return self.page_script_available and self.com_available
        if backend is Backend.MACRO:
            return self.cli_available
        return False


@dataclass(frozen=True)
class CapabilityRequest:
    """Запрос выбора: операция, желаемый бэкенд и необязательный контекст."""

    operation: str
    backend: Optional[Backend] = None
    context: Optional[CapabilityContext] = None


class CapabilityError(Exception):
    """Выбор среды невозможен или запрошенный бэкенд запрещен."""

    def __init__(self, message: str, *, operation: str = "",
                 reasons: Sequence[str] = ()) -> None:
        self.operation = operation
        self.reasons = tuple(reasons)
        super().__init__(message)


# ─── Реестр операций ──────────────────────────────────────────────

_CONT = PAGE_SCRIPT_BUDGET_CHARS
_LIVE_READ_LIMITS = (
    "контурный путь сдвигает модельное время",
    "file_only не видит несохраненных правок живого проекта",
)


def _cap(operation: str, backends: Sequence[Backend],
         **kwargs: Any) -> OperationCapability:
    return OperationCapability(
        operation=operation,
        backends=tuple(backends),
        **kwargs,
    )


OPERATIONS: Dict[str, OperationCapability] = {
    # Чтения живой модели: снимок COM, контурный обход или файл.
    "get_block_params": _cap(
        "get_block_params",
        (Backend.COM_LIVE, Backend.CONTOUR, Backend.FILE_ONLY),
        limitations=_LIVE_READ_LIMITS,
    ),
    "inspect_model": _cap(
        "inspect_model",
        (Backend.COM_LIVE, Backend.CONTOUR, Backend.FILE_ONLY),
        limitations=_LIVE_READ_LIMITS,
    ),
    "list_blocks": _cap(
        "list_blocks",
        (Backend.COM_LIVE, Backend.CONTOUR, Backend.FILE_ONLY),
        limitations=_LIVE_READ_LIMITS,
    ),
    "list_wires": _cap(
        "list_wires",
        (Backend.COM_LIVE, Backend.CONTOUR, Backend.FILE_ONLY),
        limitations=_LIVE_READ_LIMITS,
    ),
    # Контурные чтения: выполняются перезапуском скрипта, поэтому сдвигают
    # модельное время (так же, как отмечено в контракте поверхности).
    "check_model_layout": _cap(
        "check_model_layout",
        (Backend.CONTOUR, Backend.COM_LIVE, Backend.FILE_ONLY),
        shifts_model_time=True,
        script_budget_chars=_CONT,
        limitations=(
            "контурный путь сдвигает модельное время",
            "при state != 0 контур запрещен, чтение уходит на COM",
        ),
    ),
    "audit_routing": _cap(
        "audit_routing",
        (Backend.CONTOUR, Backend.COM_LIVE, Backend.FILE_ONLY),
        shifts_model_time=True,
        script_budget_chars=_CONT,
        limitations=(
            "контурный путь сдвигает модельное время",
            "при state != 0 контур запрещен, чтение уходит на COM",
        ),
    ),
    "export_model_text": _cap(
        "export_model_text",
        (Backend.CONTOUR, Backend.COM_LIVE, Backend.FILE_ONLY),
        shifts_model_time=True,
        script_budget_chars=_CONT,
        limitations=(
            "контурный путь сдвигает модельное время",
            "при state != 0 контур запрещен, чтение уходит на COM",
        ),
    ),
    # Изменяющие операции: основной путь - контур, молчаливого перехода нет.
    "layout_place": _cap(
        "layout_place",
        (Backend.CONTOUR, Backend.COM_LIVE),
        live_required=True,
        requires_stopped=True,
        shifts_model_time=True,
        writes_model=True,
        script_budget_chars=_CONT,
        limitations=(
            "запрещена при идущем расчете (state != 0)",
            "контурный прогон сдвигает модельное время",
        ),
    ),
    "rename_blocks": _cap(
        "rename_blocks",
        (Backend.CONTOUR, Backend.COM_LIVE),
        live_required=True,
        requires_stopped=True,
        shifts_model_time=True,
        writes_model=True,
        script_budget_chars=_CONT,
        limitations=(
            "запрещена при идущем расчете (state != 0)",
            "пачки ограничены бюджетом скрипта страницы",
        ),
    ),
    "signal_table": _cap(
        "signal_table",
        (Backend.CONTOUR, Backend.COM_LIVE),
        live_required=True,
        requires_stopped=True,
        shifts_model_time=True,
        writes_model=True,
        script_budget_chars=_CONT,
        limitations=(
            "запрещена при идущем расчете (state != 0)",
            "запись идет одним контуром по снимку",
        ),
    ),
    "apply_edits": _cap(
        "apply_edits",
        (Backend.CONTOUR, Backend.COM_LIVE),
        live_required=True,
        requires_stopped=True,
        shifts_model_time=True,
        writes_model=True,
        script_budget_chars=_CONT,
        limitations=(
            "запрещена при идущем расчете (state != 0)",
            "создание и removeprimitiv в одном прогоне запрещены",
        ),
    ),
    "import_model_text": _cap(
        "import_model_text",
        (Backend.CONTOUR, Backend.COM_LIVE),
        live_required=True,
        requires_stopped=True,
        shifts_model_time=True,
        writes_model=True,
        script_budget_chars=_CONT,
        limitations=(
            "запрещена при идущем расчете (state != 0)",
            "пачки ограничены бюджетом скрипта страницы",
        ),
    ),
    # Расчёт: живой пошаговый контроль остается COM, офлайн идет через CLI.
    "run": _cap(
        "run",
        (Backend.COM_LIVE,),
        live_required=True,
        shifts_model_time=True,
        com_only_reason="step-by-step live control (GetProjectTime polling)",
        limitations=(
            "пошаговый внешний контроль живого проекта только через COM",
            "офлайн-прогон доступен как simulate или run_project_file",
        ),
    ),
    "step": _cap(
        "step",
        (Backend.COM_LIVE,),
        live_required=True,
        shifts_model_time=True,
        com_only_reason="step-by-step live control (GetProjectTime polling)",
        limitations=("пошаговый шаг живого проекта только через COM",),
    ),
    "stop": _cap(
        "stop",
        (Backend.COM_LIVE,),
        live_required=True,
        com_only_reason="step-by-step live control (GetProjectTime polling)",
        limitations=("останов живого расчета только через COM",),
    ),
    "get_time": _cap(
        "get_time",
        (Backend.COM_LIVE,),
        live_required=True,
        com_only_reason="step-by-step live control (GetProjectTime polling)",
        limitations=("опрос модельного времени живого проекта только через COM",),
    ),
    "simulate": _cap(
        "simulate",
        (Backend.COM_LIVE,),
        live_required=True,
        shifts_model_time=True,
        resets_model_time=True,
        limitations=(
            "живой расчет и пошаговый контроль идут через COM",
            "офлайн-прогон файла отдельным инструментом run_project_file",
        ),
    ),
    # Офлайн CLI-операции, COM не нужен.
    "convert_project": _cap(
        "convert_project",
        (Backend.CLI_HEADLESS,),
        requires_stopped=True,
        limitations=(
            "CLI /saveas работает только с файлом и копией, не с живым проектом",
            "кавычки и управляющие символы в пути запрещены; пробелы "
            "допустимы после живой пробы",
            "не запускается рядом с грязной живой COM-сессией",
        ),
    ),
    "run_project_file": _cap(
        "run_project_file",
        (Backend.CLI_HEADLESS,),
        requires_stopped=True,
        shifts_model_time=True,
        resets_model_time=True,
        limitations=(
            "расчет идет на копии проекта, исходный файл не меняется",
            "код возврата не доказывает результат расчета",
            "нет интерактивного рабочего стола: desktop_unavailable",
        ),
    ),
    "run_macro_file": _cap(
        "run_macro_file",
        (Backend.CLI_HEADLESS, Backend.MACRO),
        requires_stopped=True,
        shifts_model_time=True,
        resets_model_time=True,
        writes_model=True,
        limitations=(
            "макрос исполняется на копии проекта",
            "исход макроса проверяется по артефактам, а не только по rc",
            "имена, пробелы и кавычки в путях проверяются до запуска",
        ),
    ),
    "run_pack_file": _cap(
        "run_pack_file",
        (Backend.CLI_HEADLESS,),
        requires_stopped=True,
        shifts_model_time=True,
        resets_model_time=True,
        limitations=(
            "файловый пакет .pak идет через /start /run /exitonstop",
            "живой пакет не поддерживается CLI",
        ),
    ),
    "generate_code": _cap(
        "generate_code",
        (Backend.CLI_HEADLESS,),
        requires_stopped=True,
        needs_license=True,
        limitations=(
            "для /gencode нужна лицензия на кодогенерацию",
            "без лицензии среда дает понятный отказ",
        ),
    ),
    # Сигналы TDataDescriptor: VT_RECORD и массивы только через COM.
    "get_signal": _cap(
        "get_signal",
        (Backend.COM_LIVE,),
        live_required=True,
        com_only_reason="TDataDescriptor",
        limitations=("TDataDescriptor и массивы доступны только через COM",),
    ),
    "set_signal": _cap(
        "set_signal",
        (Backend.COM_LIVE,),
        live_required=True,
        writes_model=True,
        com_only_reason="TDataDescriptor",
        limitations=("TDataDescriptor и массивы доступны только через COM",),
    ),
    # Живой проект и его файлы.
    "save_project": _cap(
        "save_project",
        (Backend.COM_LIVE,),
        live_required=True,
        com_only_reason="live project save",
        limitations=(
            "сохранение грязного живого проекта: FormShow и атомарная замена",
            "конвертация файла отдельно делается convert_project через CLI",
        ),
    ),
    "screenshot": _cap(
        "screenshot",
        (Backend.CONTOUR, Backend.COM_LIVE),
        shifts_model_time=True,
        script_budget_chars=_CONT,
        limitations=(
            "снимок живого окна принадлежит процессу",
            "офлайн-снимок возможен только контуром или по снимку",
        ),
    ),
}

#: Синонимы имен операций, встречающиеся в старых инструментах.
OPERATION_ALIASES: Dict[str, str] = {
    "save_screenshot": "screenshot",
}

#: Псевдонимы реестра для внешних импортов.
CAPABILITIES = OPERATIONS
REGISTRY = OPERATIONS


def get_capability(operation: str) -> OperationCapability:
    """Вернуть паспорт операции; неизвестная операция - отказ."""
    key = OPERATION_ALIASES.get(operation, operation)
    try:
        return OPERATIONS[key]
    except KeyError as exc:
        raise CapabilityError(
            f"неизвестная операция capabilities: {operation!r}",
            operation=operation,
        ) from exc


# ─── Контекст и правила безопасности ──────────────────────────────

def _coerce_context(
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]],
        overrides: Mapping[str, Any]) -> CapabilityContext:
    if context is None:
        base = CapabilityContext()
    elif isinstance(context, CapabilityContext):
        base = context
    else:
        try:
            base = CapabilityContext(**dict(context))
        except (TypeError, ValueError) as exc:
            raise CapabilityError(f"некорректный контекст: {exc}") from exc
    if overrides:
        try:
            base = replace(base, **dict(overrides))
        except TypeError as exc:
            raise CapabilityError(
                f"некорректное поле контекста: {exc}") from exc
    return base


def _safe_backend(value: Union[Backend, str], operation: str) -> Backend:
    try:
        return value if isinstance(value, Backend) else Backend(value)
    except ValueError as exc:
        raise CapabilityError(
            f"{operation}: неизвестный бэкенд {value!r}",
            operation=operation) from exc


def backend_block_reasons(
        operation: Union[str, OperationCapability],
        backend: Union[Backend, str],
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
) -> Tuple[str, ...]:
    """Причины, по которым бэкенд запрещен операции в данном контексте.

    Пустой кортеж означает, что бэкенд допустим. Функция полезна и для
    объяснения отказа, и для отчета `unsupported_for_cli`.
    """
    cap = operation if isinstance(operation, OperationCapability) \
        else get_capability(operation)
    name = cap.operation
    target = _safe_backend(backend, name)
    ctx = _coerce_context(context, {})
    reasons: list[str] = []

    if target not in cap.backends:
        allowed = ", ".join(item.value for item in cap.backends)
        reasons.append(
            f"{name}: бэкенд {target.value} не объявлен (доступны: {allowed})")
    if cap.com_only_reason and target is not Backend.COM_LIVE:
        reasons.append(f"{name}: COM-only ({cap.com_only_reason})")
    if cap.needs_license and not ctx.license_available:
        reasons.append(f"{name}: требуется лицензия SimInTech")

    if not ctx.is_backend_available(target):
        if target is Backend.FILE_ONLY and not ctx.file_available:
            reasons.append(f"{name}: файловый доступ недоступен")
        elif not ctx.desktop_available:
            reasons.append(
                f"{name}: desktop_unavailable (нет интерактивного сеанса)")
        elif target is Backend.CONTOUR and not ctx.contour_available:
            reasons.append(f"{name}: контурный бэкенд недоступен")
        elif target is Backend.PAGE_SCRIPT and not ctx.page_script_available:
            reasons.append(f"{name}: скриптовый бэкенд недоступен")
        elif target in (Backend.CLI_HEADLESS, Backend.MACRO) \
                and not ctx.cli_available:
            reasons.append(f"{name}: CLI недоступен")
        else:
            reasons.append(f"{name}: бэкенд {target.value} недоступен")

    if cap.live_required and target in (
            Backend.CLI_HEADLESS, Backend.FILE_ONLY):
        reasons.append(
            f"{name}: live_required, CLI и файл не видят живого проекта")

    if target is Backend.CLI_HEADLESS:
        if ctx.live and ctx.dirty:
            reasons.append(
                f"{name}: live+dirty, CLI запрещен для несохраненных "
                f"правок живой сессии")
        if ctx.file_changed:
            reasons.append(
                f"{name}: file_changed, CLI запрещен по устаревшему файлу")
        if ctx.profile_busy:
            reasons.append(
                f"{name}: profile_busy, профиль SimInTech занят другой "
                f"сессией")
    if target is Backend.MACRO:
        if ctx.live and ctx.dirty:
            reasons.append(f"{name}: live+dirty, макрос запрещен")
        if ctx.file_changed:
            reasons.append(f"{name}: file_changed, макрос запрещен")
        if ctx.profile_busy:
            reasons.append(f"{name}: profile_busy, профиль занят")

    if target is Backend.CONTOUR and ctx.state != 0:
        reasons.append(
            f"{name}: state={ctx.state}, контурный прогон запрещен при "
            f"идущем расчете")

    if cap.requires_stopped and ctx.state != 0 and target in (
            Backend.COM_LIVE, Backend.CONTOUR, Backend.PAGE_SCRIPT):
        reasons.append(
            f"{name}: операция требует остановленного проекта "
            f"(state={ctx.state})")

    return tuple(reasons)


def select_backend(
        operation: Optional[Union[str, CapabilityRequest,
                                  OperationCapability]] = None,
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
        *,
        request: Optional[Union[str, CapabilityRequest,
                                OperationCapability]] = None,
        backend: Optional[Union[Backend, str]] = None,
        **context_fields: Any) -> Backend:
    """Выбрать бэкенд для операции с учетом состояния и правил безопасности.

    Принимает имя операции, `CapabilityRequest` или `OperationCapability`.
    Контекст можно передать объектом `CapabilityContext`, словарем или
    именованными полями. Для чтений допустим переход на следующий доступный
    бэкенд; для изменяющих операций (`writes_model`) недоступность
    предпочтительного механизма означает отказ без молчаливой подмены.

    Raises:
        CapabilityError: операция неизвестна, бэкенд не объявлен или
            запрещен правилами контекста.
    """
    requested: Optional[Union[Backend, str]] = backend
    ctx_arg = context
    op_arg = operation if operation is not None else request
    if op_arg is None:
        raise CapabilityError("не указана операция для выбора бэкенда")
    op_value: Union[str, CapabilityRequest, OperationCapability] = op_arg
    if isinstance(op_value, CapabilityContext):
        # Допускаем обратный порядок аргументов: (context, operation).
        if isinstance(context, str):
            ctx_arg = op_value
            op_value = context
        else:
            raise CapabilityError("не указана операция для выбора бэкенда")

    if isinstance(op_value, CapabilityRequest):
        cap = get_capability(op_value.operation)
        if requested is None:
            requested = op_value.backend
        if ctx_arg is None and op_value.context is not None:
            ctx_arg = op_value.context
    elif isinstance(op_value, OperationCapability):
        cap = op_value
    else:
        cap = get_capability(op_value)

    ctx = _coerce_context(ctx_arg, context_fields)

    if requested is not None:
        target = _safe_backend(requested, cap.operation)
        reasons = backend_block_reasons(cap, target, ctx)
        if reasons:
            raise CapabilityError(
                f"бэкенд {target.value} запрещен для {cap.operation}: "
                + "; ".join(reasons),
                operation=cap.operation, reasons=reasons)
        return target

    if not cap.backends:
        raise CapabilityError(
            f"{cap.operation}: не объявлено ни одного бэкенда",
            operation=cap.operation)

    primary = cap.backends[0]
    primary_reasons = backend_block_reasons(cap, primary, ctx)
    if not primary_reasons:
        return primary

    if cap.writes_model:
        raise CapabilityError(
            f"{cap.operation}: изменяющая операция не может тихо перейти "
            f"на другой бэкенд; {primary.value} запрещен: "
            + "; ".join(primary_reasons),
            operation=cap.operation, reasons=primary_reasons)

    # Чтения могут перейти на следующий бэкенд с указанием происхождения.
    all_reasons: list[str] = list(primary_reasons)
    for candidate in cap.backends[1:]:
        reasons = backend_block_reasons(cap, candidate, ctx)
        if not reasons:
            return candidate
        all_reasons.extend(reasons)
    raise CapabilityError(
        f"{cap.operation}: нет доступного бэкенда: " + "; ".join(all_reasons),
        operation=cap.operation, reasons=all_reasons)


def select_simulation_engine(
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
        **context_fields: Any) -> Backend:
    """Выбрать движок расчёта: офлайн CLI по умолчанию, живой COM при
    несохраненных правках или недоступности CLI."""
    return select_backend("simulate", context, **context_fields)


def unsupported_for_cli(
        operation: Optional[str] = None,
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
) -> Tuple[str, ...]:
    """Операции, недоступные CLI, или причины недоступности одной операции.

    Без аргумента возвращает отсортированные имена операций, у которых CLI
    вообще не объявлен. С именем операции возвращает причины, по которым
    CLI для нее сейчас запрещен; пустой кортеж означает поддержку.
    """
    if operation is None:
        return tuple(sorted(
            name for name, cap in OPERATIONS.items()
            if Backend.CLI_HEADLESS not in cap.backends))
    cap = get_capability(operation)
    ctx = _coerce_context(context, {})
    reasons = list(backend_block_reasons(cap, Backend.CLI_HEADLESS, ctx))
    if Backend.CLI_HEADLESS not in cap.backends:
        allowed = ", ".join(item.value for item in cap.backends)
        prefix = (f"{cap.operation}: CLI не объявлен (доступны: {allowed})")
        if cap.com_only_reason:
            prefix += f"; COM-only: {cap.com_only_reason}"
        if not any(item.startswith(f"{cap.operation}:") for item in reasons):
            reasons.insert(0, prefix)
    return tuple(reasons)


# ─── Отчет возможностей ───────────────────────────────────────────

def _context_payload(ctx: CapabilityContext) -> Dict[str, Any]:
    available = [
        backend.value for backend in Backend
        if ctx.is_backend_available(backend)
    ]
    return {
        "live": ctx.live,
        "dirty": ctx.dirty,
        "state": ctx.state,
        "file_changed": ctx.file_changed,
        "com_available": ctx.com_available,
        "cli_available": ctx.cli_available,
        "file_available": ctx.file_available,
        "contour_available": ctx.contour_available,
        "page_script_available": ctx.page_script_available,
        "desktop_available": ctx.desktop_available,
        "license_available": ctx.license_available,
        "profile_busy": ctx.profile_busy,
        "installation_version": ctx.installation_version,
        "available_backends": available,
    }


def _operation_payload(cap: OperationCapability,
                       ctx: CapabilityContext) -> Dict[str, Any]:
    selected: Optional[str] = None
    selection_error = ""
    try:
        selected = select_backend(cap, ctx).value
    except CapabilityError as exc:
        selection_error = str(exc)
    cli_reasons = list(backend_block_reasons(cap, Backend.CLI_HEADLESS, ctx))
    if Backend.CLI_HEADLESS not in cap.backends:
        cli_supported = False
        if not cli_reasons:
            cli_reasons.append(
                f"{cap.operation}: CLI не объявлен (доступны: "
                + ", ".join(item.value for item in cap.backends) + ")")
        if cap.com_only_reason:
            cli_reasons.append(f"COM-only: {cap.com_only_reason}")
    else:
        cli_supported = not cli_reasons
    return {
        "operation": cap.operation,
        "backends": [item.value for item in cap.backends],
        "selected_backend": selected,
        "selection_error": selection_error,
        "live_required": cap.live_required,
        "live_allowed": cap.live_allowed,
        "requires_stopped": cap.requires_stopped,
        "shifts_model_time": cap.shifts_model_time,
        "resets_model_time": cap.resets_model_time,
        "writes_model": cap.writes_model,
        "script_budget_chars": cap.script_budget_chars,
        "needs_license": cap.needs_license,
        "com_only_reason": cap.com_only_reason,
        "limitations": list(cap.limitations),
        "cli_supported": cli_supported,
        "cli_block_reasons": cli_reasons,
    }


def capabilities_structure(
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Структурированный отчет: операции, выбранные среды и причины."""
    ctx = _coerce_context(context, {})
    operations = {
        name: _operation_payload(OPERATIONS[name], ctx)
        for name in sorted(OPERATIONS)
    }
    return {
        "schema": REPORT_SCHEMA,
        "installation_version": ctx.installation_version,
        "context": _context_payload(ctx),
        "com_only": sorted(
            name for name, cap in OPERATIONS.items() if cap.com_only_reason),
        "cli_operations": sorted(
            name for name, cap in OPERATIONS.items()
            if Backend.CLI_HEADLESS in cap.backends),
        "unsupported_for_cli": list(unsupported_for_cli()),
        "operations": operations,
    }


def _format_report(data: Dict[str, Any]) -> str:
    ctx = data["context"]
    lines = [
        REPORT_SCHEMA,
        f"Установка: {data['installation_version'] or 'не определена'}",
        "Доступные среды: "
        + (", ".join(ctx["available_backends"]) or "нет"),
        "Состояние: "
        f"live={ctx['live']}, dirty={ctx['dirty']}, state={ctx['state']}, "
        f"file_changed={ctx['file_changed']}, "
        f"desktop_available={ctx['desktop_available']}, "
        f"license_available={ctx['license_available']}, "
        f"profile_busy={ctx['profile_busy']}",
        f"COM-only: {', '.join(data['com_only']) or 'нет'}",
        f"CLI-операции: {', '.join(data['cli_operations']) or 'нет'}",
        f"Операции ({len(data['operations'])}):",
    ]
    for name, item in data["operations"].items():
        selected = item["selected_backend"] or "нет"
        flags: list[str] = []
        if item["live_required"]:
            flags.append("live_required")
        if item["requires_stopped"]:
            flags.append("requires_stopped")
        if item["shifts_model_time"]:
            flags.append("shifts_model_time")
        if item["resets_model_time"]:
            flags.append("resets_model_time")
        if item["writes_model"]:
            flags.append("writes_model")
        if item["needs_license"]:
            flags.append("needs_license")
        if item["script_budget_chars"] is not None:
            flags.append(f"budget={item['script_budget_chars']}")
        if item["com_only_reason"]:
            flags.append(f"COM-only={item['com_only_reason']}")
        flags_text = (" [" + ", ".join(flags) + "]") if flags else ""
        line = (
            f"  {name}: backends={','.join(item['backends'])}; "
            f"выбран={selected}; cli={'да' if item['cli_supported'] else 'нет'}"
            f"{flags_text}"
        )
        lines.append(line)
        if not item["cli_supported"] and item["cli_block_reasons"]:
            lines.append(
                "    CLI запрещен: " + "; ".join(item["cli_block_reasons"]))
        if item["selection_error"]:
            lines.append("    выбор: " + item["selection_error"])
        for limitation in item["limitations"]:
            lines.append("    ограничение: " + limitation)
    return "\n".join(lines)


def capabilities_report(
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
        *,
        as_dict: bool = False,
        format: Optional[str] = None,
) -> Union[str, Dict[str, Any]]:
    """Отчет о возможностях: текст по умолчанию, словарь или JSON.

    Args:
        context: состояние сессии и доступных сред.
        as_dict: вернуть структуру словарем вместо текста.
        format: `"text"`, `"dict"`/`"structure"` или `"json"`.
    """
    data = capabilities_structure(context)
    mode = (format or "").strip().lower()
    if as_dict or mode in ("dict", "structure", "object"):
        return data
    if mode == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    if mode and mode != "text":
        raise CapabilityError(f"неизвестный формат отчета: {format!r}")
    return _format_report(data)
