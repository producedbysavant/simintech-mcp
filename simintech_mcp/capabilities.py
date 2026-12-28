"""Возможности операций и выбор среды исполнения (COM, CLI, файл).

Модуль описывает, какая операция на каком бэкенде допустима и при каких
условиях выбор запрещен, а отчёт ``simintech-capabilities/1`` связывает
старые 26 операций с явным реестром маршрутов всех 86 инструментов
(``route_manifest.py``). Статусы ``verified/unverified/unsupported`` не
завышаются, а блокировка режимом хранится отдельно от ``unsupported``.
Правила из проектной спецификации:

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

from . import route_manifest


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
    #: Инструменты MCP, реально покрывающие операцию (explicit mapping).
    mcp_tools: Tuple[str, ...] = ()
    #: Есть ли зарегистрированный MCP-обработчик операции.
    implemented: bool = True
    #: Будущая операция без MCP-входа (не вызываемый инструмент).
    planned: bool = False

    def __post_init__(self) -> None:
        # Принимаем и строки, и перечисления: реестр пишется компактно, а
        # вызывающие тесты могут передать обычные строковые литералы.
        object.__setattr__(
            self,
            "backends",
            tuple(Backend(item) for item in self.backends),
        )
        object.__setattr__(self, "limitations", tuple(self.limitations))
        object.__setattr__(self, "mcp_tools", tuple(self.mcp_tools))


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
    project_open: Optional[bool] = None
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
    if "mcp_tools" not in kwargs:
        tools = route_manifest.LEGACY_OPERATION_TOOLS.get(operation)
        if tools is not None:
            kwargs["mcp_tools"] = tools
            if not tools:
                kwargs.setdefault("implemented", False)
                kwargs.setdefault("planned", True)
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
    "insert_signals": "signal_table",
    "remove_signals": "signal_table",
}

#: Явные соответствия старых 26 ключей OPERATIONS инструментам MCP.
LEGACY_OPERATION_TOOLS: Dict[str, Tuple[str, ...]] = (
    route_manifest.LEGACY_OPERATION_TOOLS)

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
        mode: Optional[str] = None,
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

    if mode is not None and str(mode).strip().lower() == "auto":
        # Строгий auto выбирает только verified маршруты file/CLI/passive:
        # COM запрещён, unverified и несмонтированный обработчик не
        # исполняются и не подменяются COM.
        ctx = replace(ctx, com_available=False, contour_available=False,
                      page_script_available=False)
        status = route_manifest.legacy_operation_status(cap.operation)
        if status != route_manifest.STATUS_VERIFIED:
            raise CapabilityError(
                f"{cap.operation}: режим auto исполняет только verified "
                f"маршруты; статус операции {status}",
                operation=cap.operation,
                reasons=(
                    f"{cap.operation}: маршрут имеет статус {status} "
                    f"(auto принимает только verified)",))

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
    """Выбрать движок расчёта для операции ``simulate``.

    Фактический порядок один: ``simulate`` объявлен COM-only
    (``Backend.COM_LIVE``), а его живой маршрут до Windows-пробы P12 имеет
    статус ``unverified``. Офлайн-прогон файла выполняет отдельный
    инструмент ``run_project_file`` (``cli_headless``), а не этот выборщик.
    """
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

#: Поля контекста, которые без явного запроса неизвестны и не выдаются за True.
_UNKNOWN_CONTEXT_FIELDS = (
    "live", "dirty", "state", "file_changed", "project_open",
    "desktop_available", "license_available", "profile_busy",
    "installation_version",
)

#: Живые COM-инструменты, которым не нужен уже открытый текущий проект.
_PROJECT_INDEPENDENT_LIVE_TOOLS = frozenset({
    "create_project", "open_project",
})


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
        "project_open": ctx.project_open,
        "installation_version": ctx.installation_version,
        "available_backends": available,
    }


def _policy_from_mode(mode: Any) -> Tuple[Optional[Any], Optional[str]]:
    """Получить политику Task 1 по явному режиму или из окружения (пассивно)."""
    try:
        from .execution import mode as mode_module
        if isinstance(mode, str):
            value = mode.strip().lower()
            if not value:
                return None, "пустой режим исполнения"
            policy = mode_module.parse_policy({
                mode_module.BACKEND_ENV: value})
            return policy, None
        if mode is not None:
            return mode, None
        return mode_module.current_policy(), None
    except Exception as exc:                                   # noqa: BLE001
        return None, str(exc)


def _mode_value(policy: Optional[Any]) -> Optional[str]:
    if policy is None:
        return None
    raw = getattr(policy, "mode", None)
    value = getattr(raw, "value", raw)
    return None if value is None else str(value)


def _mode_payload(policy: Optional[Any],
                  error: Optional[str]) -> Dict[str, Any]:
    if policy is None:
        return {
            "mode": None,
            "source": "error",
            "describe": "режим исполнения недоступен",
            "error": error or "режим не определён",
            "com_allowed": None,
            "strict": None,
            "cli_process_allowed": None,
            "file_allowed": None,
            "auto_verified_only": True,
        }
    return {
        "mode": _mode_value(policy),
        "source": str(getattr(policy, "source", "")),
        "describe": str(policy.describe()),
        "error": None,
        "com_allowed": bool(policy.com_allowed),
        "strict": bool(policy.strict),
        "cli_process_allowed": bool(policy.cli_process_allowed),
        "file_allowed": bool(policy.file_allowed),
        "auto_verified_only": True,
    }


def _derive_context_payload(
        policy: Optional[Any]
) -> Tuple[Dict[str, Any], Optional[CapabilityContext]]:
    """Контекст отчёта без явного запроса: известен только режим Task 1.

    Доступность сред берётся из политики режима; состояние живой сессии,
    лицензия, рабочий стол и профиль остаются ``None`` (неизвестны), а не
    выдаются за ``True``. Возвращается также контекст для старого выбора
    операций (совместимость полей ``operations``).
    """
    if policy is not None:
        base = policy.capability_context()
        payload: Dict[str, Any] = _context_payload(base)
        for key in _UNKNOWN_CONTEXT_FIELDS:
            if key == "installation_version":
                payload[key] = ""
            else:
                payload[key] = None
        payload["available_backends"] = [
            backend.value for backend in Backend
            if base.is_backend_available(backend)]
        payload["source"] = "policy"
        payload["unknown_fields"] = list(_UNKNOWN_CONTEXT_FIELDS)
        payload["mode"] = _mode_value(policy)
        return payload, base
    payload = {
        key: None for key in (
            "live", "dirty", "state", "file_changed", "com_available",
            "cli_available", "file_available", "contour_available",
            "page_script_available", "desktop_available",
            "license_available", "profile_busy",
        )
    }
    payload["installation_version"] = ""
    payload["available_backends"] = []
    payload["source"] = "unknown"
    payload["unknown_fields"] = list(_UNKNOWN_CONTEXT_FIELDS) + [
        "com_available", "cli_available", "file_available",
        "contour_available", "page_script_available",
    ]
    payload["mode"] = None
    return payload, None


def _explicit_context_payload(
        ctx: CapabilityContext, policy: Optional[Any]) -> Dict[str, Any]:
    payload = _context_payload(ctx)
    payload["source"] = "explicit"
    payload["unknown_fields"] = []
    payload["mode"] = _mode_value(policy)
    return payload


def _context_block_reasons(
        variant: route_manifest.RouteVariant,
        context_values: Mapping[str, Any]) -> Tuple[str, ...]:
    """Причины блокировки маршрута по известным значениям контекста."""
    reasons: list[str] = []
    backend = variant.backend
    if backend == route_manifest.BACKEND_COM:
        if context_values.get("com_available") is False:
            reasons.append("com_available=False")
        if context_values.get("desktop_available") is False:
            reasons.append("desktop_unavailable")
    elif backend == route_manifest.BACKEND_CLI:
        if context_values.get("cli_available") is False:
            reasons.append("cli_available=False")
        if context_values.get("desktop_available") is False:
            reasons.append("desktop_unavailable")
        if (context_values.get("live") is True
                and context_values.get("dirty") is True):
            reasons.append("live+dirty")
        if context_values.get("profile_busy") is True:
            reasons.append("profile_busy")
        if context_values.get("file_changed") is True:
            reasons.append("file_changed")
    elif backend == route_manifest.BACKEND_FILE:
        if context_values.get("file_available") is False:
            reasons.append("file_available=False")
    state = context_values.get("state")
    if "state" in variant.required_contexts and state not in (None, 0):
        reasons.append(f"state={state}")
    if ("license" in variant.required_contexts
            and context_values.get("license_available") is False):
        reasons.append("license_unavailable")
    if ("live" in variant.required_contexts
            and context_values.get("live") is False):
        reasons.append("live=False")
    tool_name = variant.id.split(":", 1)[0]
    project_open = context_values.get("project_open")
    if (backend == route_manifest.BACKEND_COM
            and "live" in variant.required_contexts
            and tool_name not in _PROJECT_INDEPENDENT_LIVE_TOOLS):
        if project_open is False:
            reasons.append("project_open=False")
        elif project_open is None:
            reasons.append("project_open=unknown")
    return tuple(reasons)


def _unverified_auto_reason(variant: route_manifest.RouteVariant) -> str:
    return (
        "режим auto исполняет только verified file/CLI/passive маршруты; "
        f"{variant.id} имеет статус {variant.status}")


def _variant_mode_block(
        variant: route_manifest.RouteVariant,
        policy: Optional[Any],
        mode_error: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Код и причина блокировки режимом (отдельно от статуса unsupported)."""
    if policy is None:
        if mode_error:
            return (
                "mode_config_error",
                f"режим исполнения недоступен: {mode_error}")
        return None, None
    if variant.backend == route_manifest.BACKEND_COM:
        # doctor(connect=True) исполняется как пассивный вход с внутренней
        # проверкой политики, поэтому в auto отказ приходит до тела как
        # route_unverified_by_mode, а не com_forbidden_by_mode.
        if (_mode_value(policy) == "auto"
                and variant.id == "doctor:active"
                and variant.status != route_manifest.STATUS_VERIFIED):
            return ("route_unverified_by_mode",
                    _unverified_auto_reason(variant))
        info = policy.com_refusal(
            variant.id,
            "маршрут требует COM; живая Windows-проба P12 не выполнялась")
        if info is not None:
            return info.code, info.reason
        return None, None
    if variant.backend == route_manifest.BACKEND_CLI:
        info = policy.process_refusal(
            variant.id,
            "CLI headless; живая Windows-проба P03-P05 не выполнялась")
        if info is not None:
            return info.code, info.reason
        if _mode_value(policy) == "auto" \
                and variant.status != route_manifest.STATUS_VERIFIED:
            return ("route_unverified_by_mode",
                    _unverified_auto_reason(variant))
        return None, None
    if _mode_value(policy) == "auto" \
            and variant.status != route_manifest.STATUS_VERIFIED:
        return ("route_unverified_by_mode", _unverified_auto_reason(variant))
    return None, None


def _variant_payload(
        route: route_manifest.ToolRoute,
        variant: route_manifest.RouteVariant,
        policy: Optional[Any],
        mode_error: Optional[str],
        context_values: Mapping[str, Any]) -> Dict[str, Any]:
    block_code, block_reason = _variant_mode_block(
        variant, policy, mode_error)
    context_blocks = _context_block_reasons(variant, context_values)
    allowed_by_mode = block_reason is None
    available_now = (
        allowed_by_mode
        and variant.status != route_manifest.STATUS_UNSUPPORTED
        and not context_blocks
    )
    return {
        "id": variant.id,
        "tool": route.name,
        "operation": route.operation,
        "condition": variant.condition,
        "backend": variant.backend,
        "route_kind": variant.route_kind,
        "status": variant.status,
        "evidence": variant.evidence,
        "limitations": list(variant.limitations),
        "required_contexts": list(variant.required_contexts),
        "unsupported": variant.status == route_manifest.STATUS_UNSUPPORTED,
        "blocked_by_mode": block_reason,
        "blocked_by_mode_code": block_code,
        "blocked_by_context": list(context_blocks),
        "allowed_by_mode": allowed_by_mode,
        "available_now": available_now,
    }


def _tool_payload(
        route: route_manifest.ToolRoute,
        variants: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    available = [item["id"] for item in variants if item["available_now"]]
    blocked = {
        item["id"]: item["blocked_by_mode"]
        for item in variants if item["blocked_by_mode"]
    }
    return {
        "name": route.name,
        "decorator": route.decorator,
        "handler": route.handler,
        "operation": route.operation,
        "effect": route.effect,
        "read_only": route.read_only,
        "destructive": route.destructive,
        "mutates_project": route.mutates_project,
        "status": route.status,
        "variants": list(variants),
        "variant_ids": [item["id"] for item in variants],
        "available_variants": available,
        "available_now": bool(available),
        "blocked_by_mode": blocked,
    }


def _operation_payload(cap: OperationCapability,
                       ctx: CapabilityContext,
                       *,
                       mode_name: Optional[str] = None,
                       selection_ctx: Optional[CapabilityContext] = None,
                       mode_error: Optional[str] = None) -> Dict[str, Any]:
    selected: Optional[str] = None
    selection_error = ""
    if not cap.implemented or cap.planned:
        selection_error = (
            "операция без MCP-обработчика (будущая, не вызываемый инструмент)")
    elif selection_ctx is None:
        selection_error = (
            "режим исполнения недоступен: " + (mode_error or "не определён"))
    else:
        try:
            selected = select_backend(
                cap, selection_ctx, mode=mode_name).value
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
    tools = list(cap.mcp_tools)
    route_statuses = {
        name: sorted({variant.status for variant in
                      route_manifest.TOOL_ROUTES[name].variants})
        for name in tools if name in route_manifest.TOOL_ROUTES
    }
    actual_backends = sorted({
        variant.backend
        for name in tools if name in route_manifest.TOOL_ROUTES
        for variant in route_manifest.TOOL_ROUTES[name].variants
    })
    planned = bool(cap.planned or not cap.implemented)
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
        "mcp_tools": tools,
        "implemented": bool(cap.implemented) and not planned,
        "planned": planned,
        "status": route_manifest.legacy_operation_status(cap.operation),
        "route_statuses": route_statuses,
        "actual_backends": actual_backends,
    }


def capabilities_structure(
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
        *,
        mode: Optional[Any] = None,
) -> Dict[str, Any]:
    """Структурированный отчет: режим, инструменты, маршруты и операции."""
    policy, mode_error = _policy_from_mode(mode)
    mode_name = _mode_value(policy)
    mode_info = _mode_payload(policy, mode_error)
    if context is None:
        context_info, selection_ctx = _derive_context_payload(policy)
        ctx_for_ops = selection_ctx if selection_ctx is not None \
            else CapabilityContext()
    else:
        ctx_obj = _coerce_context(context, {})
        context_info = _explicit_context_payload(ctx_obj, policy)
        selection_ctx = ctx_obj
        ctx_for_ops = ctx_obj

    routes_payload: Dict[str, Any] = {}
    tools_payload: Dict[str, Any] = {}
    for name in sorted(route_manifest.TOOL_ROUTES):
        route = route_manifest.TOOL_ROUTES[name]
        variant_payloads: list[Dict[str, Any]] = []
        for variant in route.variants:
            payload = _variant_payload(
                route, variant, policy, mode_error, context_info)
            routes_payload[variant.id] = payload
            variant_payloads.append(payload)
        tools_payload[name] = _tool_payload(route, variant_payloads)

    operations = {
        name: _operation_payload(
            OPERATIONS[name], ctx_for_ops,
            mode_name=mode_name,
            selection_ctx=selection_ctx,
            mode_error=mode_error,
        )
        for name in sorted(OPERATIONS)
    }
    status_counts = {
        route_manifest.STATUS_VERIFIED: 0,
        route_manifest.STATUS_UNVERIFIED: 0,
        route_manifest.STATUS_UNSUPPORTED: 0,
    }
    for item in routes_payload.values():
        status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
    decorator_counts: Dict[str, int] = {}
    effect_counts: Dict[str, int] = {}
    for route in route_manifest.TOOL_ROUTES.values():
        decorator_counts[route.decorator] = (
            decorator_counts.get(route.decorator, 0) + 1)
        effect_counts[route.effect] = effect_counts.get(route.effect, 0) + 1
    aliases = {
        name: list(tools)
        for name, tools in sorted(route_manifest.LEGACY_OPERATION_TOOLS.items())
    }
    return {
        "schema": REPORT_SCHEMA,
        "installation_version": ctx_for_ops.installation_version,
        "mode": mode_info,
        "declared": {
            "operations": sorted(OPERATIONS),
            "operation_count": len(OPERATIONS),
            "tool_count": len(route_manifest.TOOL_ROUTES),
            "aliases": len(aliases),
        },
        "summary": {
            "tools": len(tools_payload),
            "routes": len(routes_payload),
            "statuses": status_counts,
            "decorators": decorator_counts,
            "effects": effect_counts,
            "available_now": sum(
                1 for item in routes_payload.values()
                if item["available_now"]),
        },
        "context": context_info,
        "tools": tools_payload,
        "routes": routes_payload,
        "aliases": aliases,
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
    mode = data.get("mode", {})
    summary = data.get("summary", {})
    lines = [
        REPORT_SCHEMA,
        "Режим исполнения: "
        + (mode.get("describe") or "не определён"),
        f"Установка: {data['installation_version'] or 'не определена'}",
        "Доступные среды: "
        + (", ".join(ctx.get("available_backends") or []) or "нет"),
        "Состояние: "
        f"live={ctx.get('live')}, dirty={ctx.get('dirty')}, "
        f"state={ctx.get('state')}, "
        f"file_changed={ctx.get('file_changed')}, "
        f"desktop_available={ctx.get('desktop_available')}, "
        f"license_available={ctx.get('license_available')}, "
        f"profile_busy={ctx.get('profile_busy')}",
        f"COM-only: {', '.join(data['com_only']) or 'нет'}",
        f"CLI-операции: {', '.join(data['cli_operations']) or 'нет'}",
    ]
    if summary:
        statuses = summary.get("statuses", {})
        lines.extend([
            f"Инструменты: {summary.get('tools')}; маршруты: "
            f"{summary.get('routes')}; verified="
            f"{statuses.get('verified', 0)}, unverified="
            f"{statuses.get('unverified', 0)}, unsupported="
            f"{statuses.get('unsupported', 0)}; доступно сейчас="
            f"{summary.get('available_now', 0)}",
            f"tools (инструменты, {summary.get('tools')}):",
        ])
        for name, item in data.get("tools", {}).items():
            lines.append(
                f"  {name}: {item['decorator']}; {item['handler']}; "
                f"эффект={item['effect']}; статус={item['status']}; "
                f"доступно={'да' if item['available_now'] else 'нет'}; "
                f"маршруты={','.join(item.get('variant_ids', []))}")
        lines.append(f"routes (маршруты, {len(data.get('routes', {}))}):")
        for route_id, route in data.get("routes", {}).items():
            tail = ""
            if route.get("blocked_by_mode"):
                tail += f"; blocked_by_mode={route['blocked_by_mode']}"
            if route.get("blocked_by_context"):
                tail += ("; blocked_by_context="
                         + ", ".join(route["blocked_by_context"]))
            lines.append(
                f"  {route_id}: backend={route['backend']}; "
                f"kind={route['route_kind']}; статус={route['status']}; "
                f"доступно={'да' if route['available_now'] else 'нет'}"
                f"{tail}")
    lines.append(f"operations (операции, {len(data['operations'])}):")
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
        if item.get("planned"):
            flags.append("planned")
        flags_text = (" [" + ", ".join(flags) + "]") if flags else ""
        line = (
            f"  {name}: backends={','.join(item['backends'])}; "
            f"выбран={selected}; cli={'да' if item['cli_supported'] else 'нет'}"
            f"; статус={item.get('status', '')}"
            f"; tools={','.join(item.get('mcp_tools', [])) or 'нет'}"
            f"{flags_text}"
        )
        lines.append(line)
        if item["selection_error"]:
            lines.append("    выбор: " + item["selection_error"])
        if not item["cli_supported"] and item["cli_block_reasons"]:
            lines.append(
                "    CLI запрещен: " + "; ".join(item["cli_block_reasons"]))
        for limitation in item["limitations"]:
            lines.append("    ограничение: " + limitation)
    aliases = data.get("aliases", {})
    if aliases:
        lines.append(f"aliases (алиасы операций, {len(aliases)}):")
        for name, tools in aliases.items():
            lines.append(
                f"  {name}: {', '.join(tools) or 'нет MCP-обработчика'}")
    return "\n".join(lines)


def capabilities_report(
        context: Optional[Union[CapabilityContext, Mapping[str, Any]]] = None,
        *,
        as_dict: bool = False,
        format: Optional[str] = None,
        mode: Optional[Any] = None,
) -> Union[str, Dict[str, Any]]:
    """Отчет о возможностях: текст по умолчанию, словарь или JSON.

    Args:
        context: состояние сессии и доступных сред.
        as_dict: вернуть структуру словарем вместо текста.
        format: `"text"`, `"dict"`/`"structure"` или `"json"`.
        mode: режим исполнения Task 1 (строка или политика) для честной
            блокировки маршрутов; без него читается текущий режим окружения.
    """
    data = capabilities_structure(context, mode=mode)
    mode_format = (format or "").strip().lower()
    if as_dict or mode_format in ("dict", "structure", "object"):
        return data
    if mode_format == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    if mode_format and mode_format != "text":
        raise CapabilityError(f"неизвестный формат отчета: {format!r}")
    return _format_report(data)
