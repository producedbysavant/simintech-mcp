"""Тонкий MCP-адаптер над общим headless-исполнителем `simintech_api`.

Единый путь запуска `mmain.exe` живёт в библиотеке
`simintech_api.headless`: там аренда профиля, Job Object/группа процессов,
рабочая копия, журнал, независимая проверка результата и публикация. Здесь
остаются только совместимый публичный API прежнего движка, перевод
результатов и ошибок в вид MCP и шов подмены процесса для unit-тестов.
Собственного `subprocess`/Popen, профильного замка или Job-кода в модуле нет.
"""

from __future__ import annotations

import inspect
import json
import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, cast

from simintech_api import headless as _headless
from simintech_api.headless import (
    MAX_MACRO_BYTES,
    PACKMACROS_STATUS,
    PACKMACROS_WARNING,
    PROJMACROS_STATUS,
    PROJMACROS_WARNING,
    SILENT_MODE,
    CleanupError,
    CleanupStatus,
    CliArtifactError,
    CliError,
    CliTimeoutError,
    CliValidationError,
    ConvertProjectRequest,
    EffectStatus,
    ExecutionLimits,
    ExitCodeInfo,
    HeadlessConfig,
    HeadlessExecutor,
    HeadlessError,
    JournalError,
    MacroToken,
    MmainNotFoundError,
    OperationResult,
    OwnershipUnknownError,
    ProcessLaunchError,
    ProcessOutcome,
    ProcessStatus,
    ProfileBusyError,
    ReconciliationRequiredError,
    RunMacroRequest,
    RunProjectRequest,
    SaveAsRequest,
    SpawnRequest,
    StagedTree,
    WorkspacePolicy,
    build_generate_code_command,
    build_load_restart_command,
    build_macro_command,
    build_open_project_command,
    build_pack_macro_command,
    build_project_macro_command,
    build_run_project_command,
    build_run_step_command,
    build_save_as_command,
    build_save_restart_command,
    classify_exit_code,
    decode_output,
    default_artifacts_dir as _headless_default_artifacts_dir,
    find_mmain,
    format_number,
    generate_opid,
    validate_arg,
    validate_macro_text,
    validate_name,
    validate_opid,
    validate_path_arg,
    validate_positive_number,
    verify_result_file,
)
from simintech_api.headless.process import ProcessRunner
from simintech_api.headless.workspace import is_within

from .execution.workspaces import default_workspace_policy

#: Шов подмены конфигурации исполнителя для unit-тестов: значения
#: `HeadlessConfig` (например, `process_factory`, `platform`,
#: `mutex_backend`, `profile_owner_file`, `txn_root`). В production пуст.
_CONFIG_OVERRIDES: Dict[str, Any] = {}

#: Прежний шов запуска: `(cmd, timeout=...) -> CompletedProcess/ProcessOutput`.
DEFAULT_RUNNER: Optional[Callable[..., Any]] = None

#: Общий токен отмены активных CLI-запусков при закрытии stdio сервера.
_CANCEL_EVENT = threading.Event()
_ACTIVE_COND = threading.Condition()
_active_runs = 0


def cancel_active_runs() -> None:
    """Отменить активные CLI-операции при остановке сервера."""
    _CANCEL_EVENT.set()


def reset_cancel_for_tests() -> None:
    """Сбросить общий токен отмены между тестами."""
    _CANCEL_EVENT.clear()


def active_run_count() -> int:
    with _ACTIVE_COND:
        return _active_runs


def wait_active_runs(timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _ACTIVE_COND:
        while _active_runs > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _ACTIVE_COND.wait(remaining)
        return True


class _CombinedCancel:
    """Токен отмены запроса вместе с общим токеном закрытия сервера."""

    def __init__(self, token: Optional[Any] = None) -> None:
        self._token = token

    def is_set(self) -> bool:
        if _CANCEL_EVENT.is_set():
            return True
        token = self._token
        if token is None:
            return False
        checker = getattr(token, "is_set", None)
        if callable(checker):
            return bool(checker())
        if callable(token):
            return bool(token())
        return bool(token)


# ─── Барьер режима и поиск mmain ──────────────────────────────────

def _require_process_launch(operation: str) -> None:
    """Барьер режима до поиска mmain.exe, копирования и любого запуска."""
    from .execution import (
        PolicyRefusal,
        PolicyRefusalInfo,
        current_policy,
        require_process_launch,
    )

    require_process_launch(operation)
    try:
        from . import session as _session
        client: Any = cast(Any, _session.current_client())  # pyright: ignore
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


def require_process_launch(operation: str) -> None:
    """Публичная проверка барьера для обработчиков MCP."""
    _require_process_launch(operation)


def _has_fake_process(
        run_callable: Optional[Callable[..., Any]]) -> bool:
    return (
        run_callable is not None
        or DEFAULT_RUNNER is not None
        or _CONFIG_OVERRIDES.get("run_callable") is not None
        or _CONFIG_OVERRIDES.get("process_factory") is not None
    )


def _resolve_mmain_for_run(
        mmain_path: Optional[str],
        env: Optional[Mapping[str, str]],
        run_callable: Optional[Callable[..., Any]],
) -> str:
    fake = _has_fake_process(run_callable)
    if mmain_path is not None:
        if fake:
            return mmain_path
        return find_mmain(mmain_path, env=env)
    if fake:
        try:
            return find_mmain(env=env)
        except MmainNotFoundError:
            return "mmain.exe"
    return find_mmain(env=env)


def _profile_busy_refusal(operation: str, exc: BaseException) -> Any:
    """Перевести `ProfileBusyError` библиотеки в отказ политики MCP."""
    from .execution import (
        PolicyRefusal,
        PolicyRefusalInfo,
        current_policy,
    )

    policy = current_policy()
    return PolicyRefusal(PolicyRefusalInfo(
        code="profile_busy",
        mode=policy.mode.value,
        operation=operation,
        requested="process",
        reason=str(exc),
        hint=("Дождитесь завершения клиента, удерживающего профиль "
              "SimInTech; чужой процесс и его замок не трогаются."),
    ))


# ─── Каталоги артефактов и совместимые данные результата ──────────

def default_artifacts_dir(opid: str) -> str:
    """Каталог артефактов транзакции для данного opid."""
    validate_opid(opid)
    return os.path.join(_headless_default_artifacts_dir(), opid)


def _artifacts_root(artifacts_dir: Optional[str],
                    artifacts_root: Optional[str] = None) -> str:
    if artifacts_root:
        return os.path.abspath(artifacts_root)
    if artifacts_dir:
        return os.path.abspath(artifacts_dir)
    return _headless_default_artifacts_dir()


def _log_dir_for(opid: str, artifacts_dir: Optional[str]) -> str:
    if artifacts_dir:
        return os.path.abspath(artifacts_dir)
    return default_artifacts_dir(opid)


@dataclass(frozen=True)
class StagedCopy:
    """Совместимое описание рабочей копии перед запуском.

    Копия изолирована в уникальном каталоге задания библиотеки; поля
    сохраняют прежние имена для вызывающих.
    """

    source_path: str
    copy_path: str
    opid: str
    sidecars: Tuple[str, ...]
    artifacts_dir: str
    tree: Optional[StagedTree] = field(
        default=None, repr=False, compare=False)

    @property
    def source(self) -> str:
        return self.source_path

    @property
    def copy(self) -> str:
        return self.copy_path


def _staged_sidecars(staged: StagedTree) -> Tuple[str, ...]:
    result: List[str] = []
    for item in staged.fingerprints:
        if item.role != "sidecar":
            continue
        parts = [part for part in item.relative_path.split("/") if part]
        if parts:
            result.append(os.path.join(staged.tree_root, *parts))
    return tuple(result)


def stage_project_copy(
        project_path: str,
        *,
        opid: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
        policy: Optional[WorkspacePolicy] = None,
) -> StagedCopy:
    """Сделать изолированную рабочую копию проекта через библиотеку."""
    validate_path_arg(project_path, "project_path")
    source = os.path.abspath(project_path)
    if not os.path.isfile(source):
        raise CliValidationError(
            f"project_path: файл проекта не найден: {project_path}")
    chosen_policy = (
        policy if policy is not None else default_workspace_policy())
    staged = _headless.stage_project_copy(
        source, opid=opid or "", policy=chosen_policy)
    return StagedCopy(
        source_path=staged.source_path,
        copy_path=staged.project_path,
        opid=staged.workspace_id,
        sidecars=_staged_sidecars(staged),
        artifacts_dir=_log_dir_for(staged.workspace_id, artifacts_dir),
        tree=staged,
    )


def cleanup_staged(staged: Any, *,
                   keep_copy: bool = False) -> Tuple[str, ...]:
    """Удалить только собственный каталог рабочей копии."""
    if keep_copy:
        return ()
    if isinstance(staged, StagedCopy):
        removed = tuple(
            path for path in (staged.copy_path, *staged.sidecars)
            if os.path.exists(path))
        if staged.tree is not None:
            _headless.cleanup_staged(staged.tree)
        return removed
    if isinstance(staged, StagedTree):
        _headless.cleanup_staged(staged)
    return ()


# ─── Совместимый результат запуска ────────────────────────────────

@dataclass(frozen=True)
class CliRunResult:
    """Итог одного headless-запуска в совместимом с MCP виде."""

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
    process_status: str = ""
    effect_status: str = ""
    publication_status: str = ""
    cleanup_status: str = ""
    verified: bool = False
    revision_before: str = ""
    revision_after: str = ""
    pid: Optional[int] = None

    @property
    def code(self) -> Optional[int]:
        return self.returncode

    @property
    def success(self) -> bool:
        return self.ok

    @property
    def output(self) -> str:
        return self.log


def ensure_closeapp(macro_text: str) -> str:
    """Добавить `closeapp;` перед последним `end;`, если его ещё нет.

    Совместимый помощник для явной подготовки текста. Произвольный
    экспертный макрос автоматически не переписывается.
    """
    if "closeapp" in macro_text.lower():
        return macro_text
    stripped = macro_text.rstrip()
    if not stripped.endswith("end;"):
        return macro_text
    return stripped[:-4] + "closeapp;\nend;"


# ─── Подмена процесса (только unit-тесты) и обёртка библиотеки ────

def _capture_before(
        spawn_request: SpawnRequest,
        sink: Dict[str, Any],
        log_dir: str,
        staged_basename: str,
) -> None:
    argv = tuple(str(item) for item in spawn_request.argv)
    sink["command"] = argv
    sink["cwd"] = spawn_request.cwd
    if log_dir:
        try:
            os.makedirs(log_dir, exist_ok=True)
        except OSError:
            pass
    if "/macros" in argv:
        index = argv.index("/macros") + 1
        if index < len(argv):
            source_macro = argv[index]
            sink["macro_source_path"] = source_macro
            if log_dir:
                try:
                    with open(source_macro, "rb") as handle:
                        data = handle.read()
                    dest = os.path.join(log_dir, "macro.txt")
                    with open(dest, "wb") as handle:
                        handle.write(data)
                    sink["macro_path"] = dest
                except OSError:
                    pass
    if staged_basename and spawn_request.cwd:
        stem, _ext = os.path.splitext(staged_basename)
        sidecars: List[str] = []
        for suffix in (".mgr", ".db"):
            candidate = os.path.join(spawn_request.cwd, stem + suffix)
            if os.path.isfile(candidate):
                sidecars.append(candidate)
        sink["sidecars"] = tuple(sidecars)
        if "/macros" in argv:
            sink["copy_path"] = os.path.join(
                spawn_request.cwd, staged_basename)
        elif len(argv) > 2:
            sink["copy_path"] = argv[2]


def _capture_after(outcome: ProcessOutcome, sink: Dict[str, Any]) -> None:
    sink["stdout"] = outcome.stdout or ""
    sink["stderr"] = outcome.stderr or ""
    if outcome.identity is not None:
        sink["pid"] = outcome.identity.pid


def _legacy_runner_callable(
        runner: Callable[..., Any],
        sink: Dict[str, Any],
        log_dir: str,
        staged_basename: str,
) -> Callable[[SpawnRequest], ProcessOutcome]:
    def call(spawn_request: SpawnRequest) -> ProcessOutcome:
        _capture_before(spawn_request, sink, log_dir, staged_basename)
        cmd = list(spawn_request.argv)
        kwargs: Dict[str, Any] = {"timeout": spawn_request.timeout_s}
        try:
            parameters = inspect.signature(runner).parameters
            accepts_var_kw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD
                for param in parameters.values())
            if accepts_var_kw or "env" in parameters:
                kwargs["env"] = spawn_request.env
            if spawn_request.cwd is not None and (
                    accepts_var_kw or "cwd" in parameters):
                kwargs["cwd"] = spawn_request.cwd
        except (TypeError, ValueError):
            pass
        try:
            raw = runner(cmd, **kwargs)
        except Exception as exc:                               # noqa: BLE001
            if isinstance(exc, TimeoutError) or (
                    type(exc).__name__ == "TimeoutExpired"):
                partial_out = decode_output(getattr(exc, "output", b""))
                partial_err = decode_output(getattr(exc, "stderr", b""))
                outcome = ProcessOutcome(
                    returncode=None,
                    stdout=partial_out,
                    stderr=partial_err,
                    timed_out=True,
                    cleanup_status=CleanupStatus.CONFIRMED,
                    warnings=(
                        f"тайм-аут {spawn_request.timeout_s:g} с: "
                        f"процесс не завершился",),
                )
                _capture_after(outcome, sink)
                return outcome
            raise
        if isinstance(raw, ProcessOutcome):
            outcome = raw
        else:
            returncode = getattr(raw, "returncode", None)
            if returncode is None:
                raise CliError(
                    "run_callable вернул объект без returncode: "
                    f"{type(raw).__name__}")
            outcome = ProcessOutcome(
                returncode=int(returncode),
                stdout=decode_output(getattr(raw, "stdout", b"")),
                stderr=decode_output(getattr(raw, "stderr", b"")),
                cleanup_status=CleanupStatus.CONFIRMED,
            )
        _capture_after(outcome, sink)
        return outcome

    return call


def _capturing_callable(
        inner: Callable[[SpawnRequest], Any],
        sink: Dict[str, Any],
        log_dir: str,
        staged_basename: str,
        *,
        require_outcome: bool = True,
) -> Callable[[SpawnRequest], ProcessOutcome]:
    def call(spawn_request: SpawnRequest) -> ProcessOutcome:
        _capture_before(spawn_request, sink, log_dir, staged_basename)
        raw = inner(spawn_request)
        if isinstance(raw, ProcessOutcome):
            outcome = raw
        elif not require_outcome:
            outcome = ProcessOutcome(
                returncode=getattr(raw, "returncode", None),
                stdout=decode_output(getattr(raw, "stdout", b"")),
                stderr=decode_output(getattr(raw, "stderr", b"")),
                cleanup_status=CleanupStatus.CONFIRMED,
            )
        else:
            raise CliValidationError(
                "run_callable должен вернуть ProcessOutcome")
        _capture_after(outcome, sink)
        return outcome

    return call


def _process_runner_callable(
        sink: Dict[str, Any],
        log_dir: str,
        staged_basename: str,
        config: HeadlessConfig,
        cancel: Optional[Any] = None,
) -> Callable[[SpawnRequest], ProcessOutcome]:
    runner = ProcessRunner(
        platform=config.platform,
        kernel32=config.kernel32,
        process_factory=config.process_factory,
        clock=config.clock,
        sleep=config.sleep,
        identity_provider=config.identity_provider,
        group_kill=config.group_kill,
        group_alive=config.group_alive,
    )

    def call(spawn_request: SpawnRequest) -> ProcessOutcome:
        _capture_before(spawn_request, sink, log_dir, staged_basename)
        outcome = runner.run(spawn_request, cancel=cancel)
        _capture_after(outcome, sink)
        return outcome

    return call


def _build_config(
        *,
        mmain: str,
        timeout_s: float,
        artifacts_root: str,
        env: Optional[Mapping[str, str]],
        keep_staged: bool,
        allowed_roots: Sequence[str],
        legacy_runner: Optional[Callable[..., Any]],
        sink: Dict[str, Any],
        log_dir: str,
        staged_basename: str,
        cancel: Optional[Any] = None,
) -> HeadlessConfig:
    overrides = dict(_CONFIG_OVERRIDES)
    limits = overrides.pop("limits", None)
    if limits is None:
        limits = ExecutionLimits(timeout_s=timeout_s)
    policy = overrides.pop("workspace_policy", None)
    if policy is None:
        policy = default_workspace_policy(allowed_roots=allowed_roots)
    elif allowed_roots and not policy.allowed_roots:
        policy = replace(
            policy, allowed_roots=tuple(str(item) for item in allowed_roots))
    fields: Dict[str, Any] = {
        "mmain_path": mmain,
        "artifacts_dir": artifacts_root,
        "limits": limits,
        "workspace_policy": policy,
        "env": env,
        "owner_kind": "cli",
        "keep_staged": bool(keep_staged),
        "overwrite": True,
        "wait_timeout_ms": 0,
    }
    known = set(HeadlessConfig.__dataclass_fields__)
    unknown = sorted(key for key in overrides if key not in known)
    if unknown:
        raise CliValidationError(
            f"неизвестные настройки headless: {', '.join(unknown)}")
    fields.update(overrides)
    config = HeadlessConfig(**fields)
    if config.run_callable is not None:
        wrapped = _capturing_callable(
            config.run_callable, sink, log_dir, staged_basename)
    elif legacy_runner is not None:
        wrapped = _legacy_runner_callable(
            legacy_runner, sink, log_dir, staged_basename)
    elif DEFAULT_RUNNER is not None and "run_callable" not in overrides:
        wrapped = _legacy_runner_callable(
            DEFAULT_RUNNER, sink, log_dir, staged_basename)
    else:
        wrapped = _process_runner_callable(
            sink, log_dir, staged_basename, config,
            cancel=_CombinedCancel(cancel))
    return replace(config, run_callable=wrapped)


def _run_headless(
        operation: str,
        request: Any,
        *,
        mmain: str,
        timeout_s: float,
        artifacts_root: str,
        env: Optional[Mapping[str, str]],
        keep_staged: bool,
        allowed_roots: Sequence[str],
        legacy_runner: Optional[Callable[..., Any]],
        log_dir: str,
        staged_basename: str,
        sink: Dict[str, Any],
) -> OperationResult:
    cancel = getattr(request, "cancel", None)
    config = _build_config(
        mmain=mmain,
        timeout_s=timeout_s,
        artifacts_root=artifacts_root,
        env=env,
        keep_staged=keep_staged,
        allowed_roots=allowed_roots,
        legacy_runner=legacy_runner,
        sink=sink,
        log_dir=log_dir,
        staged_basename=staged_basename,
        cancel=cancel,
    )
    global _active_runs
    with _ACTIVE_COND:
        _active_runs += 1
    try:
        try:
            executor = HeadlessExecutor(config)
            result = executor.run(request)
        except ProfileBusyError as exc:
            raise _profile_busy_refusal(operation, exc) from exc
        except ReconciliationRequiredError as exc:
            raise CliError(
                f"сверка журнала требуется перед новой записью: {exc}") \
                from exc
        except CliError:
            raise
        except (JournalError, OwnershipUnknownError, CleanupError,
                ProcessLaunchError, HeadlessError) as exc:
            raise CliError(str(exc)) from exc
    finally:
        with _ACTIVE_COND:
            _active_runs = max(0, _active_runs - 1)
            _ACTIVE_COND.notify_all()
    if result.process_status is ProcessStatus.TIMED_OUT:
        stdout = str(sink.get("stdout") or "")
        stderr = str(sink.get("stderr") or "")
        _write_logs(log_dir, stdout, stderr)
        cleanup = result.cleanup_status.value
        confirmed = result.cleanup_status in (
            CleanupStatus.CONFIRMED, CleanupStatus.NOT_REQUIRED)
        if confirmed:
            timeout_text = (
                f"тайм-аут {timeout_s:g} с: mmain.exe не завершился; "
                f"процесс остановлен, очистка подтверждена "
                f"(cleanup={cleanup}, opid={result.opid})")
        else:
            timeout_text = (
                f"тайм-аут {timeout_s:g} с: mmain.exe не завершился; "
                f"очистка не подтверждена (cleanup={cleanup}, "
                f"opid={result.opid}), проверьте журнал и профиль")
        raise CliTimeoutError(
            timeout_text,
            stdout=stdout,
            stderr=stderr,
            command=tuple(sink.get("command") or ()),
            opid=result.opid,
            cleanup_status=cleanup,
        )
    if (result.process_status is ProcessStatus.NOT_STARTED
            and result.effect_status is EffectStatus.FAILED
            and result.error.startswith("не удалось запустить")):
        raise CliError(result.error)
    return result


def _combine_log(stdout: str, stderr: str) -> str:
    if stderr:
        return (stdout + "\n" if stdout else "") + stderr
    return stdout


def _write_logs(log_dir: str, stdout: str, stderr: str) -> Tuple[str, ...]:
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        return ()
    combined = _combine_log(stdout, stderr)
    paths: List[str] = []
    for name, content in (
            ("stdout.log", stdout),
            ("stderr.log", stderr),
            ("mmain.log", combined)):
        path = os.path.join(log_dir, name)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(content)
            paths.append(path)
        except OSError:
            pass
    return tuple(paths)


def _write_manifest(log_dir: str, payload: Dict[str, Any]) -> Optional[str]:
    try:
        os.makedirs(log_dir, exist_ok=True)
    except OSError:
        return None
    path = os.path.join(log_dir, "manifest.json")
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except OSError:
        return None
    return path


def _existing_paths(paths: Sequence[str]) -> Tuple[str, ...]:
    seen: List[str] = []
    for path in paths:
        if path and os.path.isfile(path) and path not in seen:
            seen.append(path)
    return tuple(seen)


def _finalize_result(
        operation: str,
        op_result: OperationResult,
        *,
        sink: Dict[str, Any],
        log_dir: str,
        output_path: Optional[str] = None,
        marker_path: Optional[str] = None,
        extra_warnings: Sequence[str] = (),
        normalize_error: Optional[Callable[[str, OperationResult], str]] = None,
) -> CliRunResult:
    stdout = str(sink.get("stdout") or "")
    stderr = str(sink.get("stderr") or "")
    command = tuple(str(item) for item in (sink.get("command") or ()))
    exit_info = op_result.exit_info
    error = op_result.error or ""
    if normalize_error is not None:
        error = normalize_error(error, op_result)
    if (exit_info is not None and not exit_info.ok
            and str(exit_info) not in error):
        error = f"{error}; {exit_info}" if error else str(exit_info)
    warnings: List[str] = list(op_result.warnings)
    for item in extra_warnings:
        if item not in warnings:
            warnings.append(item)
    if (operation == "run_project_file"
            and op_result.process_status is ProcessStatus.COMPLETED
            and op_result.effect_status is not EffectStatus.VERIFIED):
        note = ("артефакты и модельное время расчёта не проверены: "
                "эффект unverified")
        if not any("не проверен" in item.lower() for item in warnings):
            warnings.append(note)
    if (marker_path and op_result.effect_status is EffectStatus.FAILED
            and "маркер" not in error.lower()):
        error = (f"маркер не подтверждён: {error}" if error
                 else "маркер не подтверждён")
    if (operation in ("convert_project", "save_as")
            and not op_result.verified
            and "артефакт" not in error.lower()):
        error = (
            f"артефакт не опубликован или не подтверждён: {error}"
            if error else "артефакт не опубликован или не подтверждён")

    timed_out = op_result.process_status is ProcessStatus.TIMED_OUT
    copy_path = sink.get("copy_path")
    sidecars = tuple(sink.get("sidecars") or ())
    macro_path = sink.get("macro_path")
    log_paths = _write_logs(log_dir, stdout, stderr)
    base_artifacts = [
        str(item.path) for item in op_result.artifacts
        if getattr(item, "path", "")
    ]
    prelim_artifacts = _existing_paths(
        list(base_artifacts) + list(log_paths))
    result = CliRunResult(
        operation=operation,
        ok=bool(op_result.verified),
        returncode=op_result.returncode,
        exit_info=exit_info,
        stdout=stdout,
        stderr=stderr,
        log=_combine_log(stdout, stderr),
        command=command,
        opid=op_result.opid,
        artifacts_dir=log_dir,
        artifacts=prelim_artifacts,
        error=error,
        warnings=tuple(warnings),
        copy_path=str(copy_path) if copy_path else None,
        sidecars=sidecars,
        macro_path=str(macro_path) if macro_path else None,
        output_path=output_path,
        marker_path=marker_path,
        timed_out=timed_out,
        duration_s=float(op_result.timings.total_s),
        process_status=op_result.process_status.value,
        effect_status=op_result.effect_status.value,
        publication_status=op_result.publication_status.value,
        cleanup_status=op_result.cleanup_status.value,
        verified=bool(op_result.verified),
        revision_before=op_result.revision_before,
        revision_after=op_result.revision_after,
        pid=op_result.pid,
    )
    manifest_payload = {
        "schema": "simintech-cli-run/1",
        "protocol": "simintech-headless/1",
        "operation": result.operation,
        "opid": result.opid,
        "command": list(result.command),
        "returncode": result.returncode,
        "exit_name": exit_info.name if exit_info is not None else None,
        "exit_description": (
            exit_info.description if exit_info is not None else None),
        "process_status": result.process_status,
        "effect_status": result.effect_status,
        "publication_status": result.publication_status,
        "cleanup_status": result.cleanup_status,
        "verified": result.verified,
        "ok": result.ok,
        "error": result.error,
        "warnings": list(result.warnings),
        "copy_path": result.copy_path,
        "output_path": result.output_path,
        "marker_path": result.marker_path,
        "revision_before": result.revision_before,
        "revision_after": result.revision_after,
        "pid": result.pid,
        "timings": op_result.timings.as_dict(),
        "duration_s": result.duration_s,
    }
    manifest_path = _write_manifest(log_dir, manifest_payload)
    all_artifacts = list(prelim_artifacts)
    if manifest_path:
        all_artifacts.append(manifest_path)
    return replace(result, artifacts=_existing_paths(all_artifacts))


# ─── Общие проверки путей ─────────────────────────────────────────

def _validate_source_file(project_path: str, label: str) -> str:
    validate_path_arg(project_path, label)
    source = os.path.abspath(project_path)
    if not os.path.isfile(source):
        raise CliValidationError(
            f"{label}: файл проекта не найден: {project_path}")
    return source


def _validate_convert_paths(project_path: str, output_path: str
                            ) -> Tuple[str, str]:
    source_abs = _validate_source_file(project_path, "project_path")
    validate_path_arg(output_path, "output_path")
    output_abs = os.path.abspath(output_path)
    if os.path.normcase(source_abs) == os.path.normcase(output_abs):
        raise CliValidationError(
            "output_path: нельзя записывать результат поверх исходного "
            "проекта")
    if is_within(output_abs, os.path.dirname(source_abs)):
        raise CliValidationError(
            "output_path: запись в исходное дерево проекта запрещена; "
            "укажите каталог результатов вне каталога исходника")
    parent = os.path.dirname(output_abs) or "."
    if not os.path.isdir(parent):
        raise CliValidationError(
            f"output_path: каталог назначения не существует: {parent}")
    if os.path.isdir(output_abs):
        raise CliValidationError(
            f"output_path: путь указывает на каталог: {output_path}")
    suffix = os.path.splitext(output_abs)[1].lower()
    if suffix not in (".prt", ".xprt"):
        raise CliValidationError(
            f"output_path: цель преобразования должна быть .prt или "
            f".xprt, получено {suffix!r}")
    return source_abs, output_abs


def _allowed_policy_roots(
        allowed_roots: Optional[Sequence[str]]) -> Tuple[str, ...]:
    return tuple(str(item) for item in (allowed_roots or ()) if item)


# ─── run_macro ────────────────────────────────────────────────────

def _validate_expert_output(path: str) -> bool:
    """Независимая проверка формата объявленного выхода экспертного макроса."""
    try:
        check = verify_result_file(path)
    except Exception:                                          # noqa: BLE001
        return False
    return bool(check.ok and check.verified)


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
        marker_token: Optional[str] = None,
        output_path: Optional[str] = None,
        expected_sha256: str = "",
        run_callable: Optional[Callable[..., Any]] = None,
        env: Optional[Mapping[str, str]] = None,
        allowed_roots: Optional[Sequence[str]] = None,
        artifacts_root: Optional[str] = None,
        cancel: Optional[Any] = None,
) -> CliRunResult:
    """Выполнить экспертный макрос через общий headless-исполнитель.

    Произвольный текст макроса передаётся библиотеке без переписывания
    подстановками. Без объявленного доказательства (свежий маркер с
    уникальным токеном/opid или объявленный ``output_path``, независимо
    проверенный ``verify_result_file``) результат остаётся ``unverified``.
    """
    _require_process_launch("run_macro_file")
    timeout_s = validate_positive_number(timeout, "timeout")
    validate_path_arg(project_path, "project_path")
    if "\x00" in macro_text:
        raise CliValidationError("macro_text: NUL-символ недопустим")
    if len(macro_text.encode("utf-8")) > MAX_MACRO_BYTES:
        raise CliValidationError(
            f"macro_text: длина больше {MAX_MACRO_BYTES} байт")
    validate_macro_text(macro_text)
    if not macro_text:
        raise CliValidationError("macro_text: пустой текст макроса")
    if marker_path is not None:
        validate_path_arg(marker_path, "marker_path")
        if not marker_token:
            raise CliValidationError(
                "marker_path: маркер без уникального marker_token не "
                "принимается как доказательство")
        MacroToken(token=marker_token)
        if not opid:
            raise CliValidationError(
                "marker_path: нужен явный уникальный opid, чтобы макрос мог "
                "записать его в маркер")
    elif marker_token:
        raise CliValidationError(
            "marker_token указан без marker_path")
    if output_path is not None:
        validate_path_arg(output_path, "output_path")
    if expected_sha256:
        if not marker_path:
            raise CliValidationError(
                "expected_sha256: без marker_path ожидаемый хеш не "
                "проверяется и не принимается как доказательство")
        if (len(expected_sha256) != 64
                or any(ch not in "0123456789abcdefABCDEF"
                       for ch in expected_sha256)):
            raise CliValidationError(
                "expected_sha256: ожидается SHA-256 из 64 hex-символов")
    source_abs = _validate_source_file(project_path, "project_path")
    opid_value = validate_opid(opid) if opid else generate_opid()
    log_dir = _log_dir_for(opid_value, artifacts_dir)
    artifacts_root_value = _artifacts_root(artifacts_dir, artifacts_root)
    mmain = _resolve_mmain_for_run(mmain_path, env, run_callable)
    request = RunMacroRequest(
        source_path=source_abs,
        macro_text=macro_text,
        marker_path=marker_path or "",
        marker_token=marker_token or "",
        output_path=output_path or "",
        expected_sha256=expected_sha256,
        opid=opid_value,
        keep_staged=bool(keep_copy),
        env=env,
        cancel=cancel,
        validator=(
            _validate_expert_output if output_path is not None else None),
    )
    sink: Dict[str, Any] = {}
    result = _run_headless(
        "run_macro",
        request,
        mmain=mmain,
        timeout_s=timeout_s,
        artifacts_root=artifacts_root_value,
        env=env,
        keep_staged=bool(keep_copy),
        allowed_roots=_allowed_policy_roots(allowed_roots),
        legacy_runner=run_callable,
        log_dir=log_dir,
        staged_basename=os.path.basename(source_abs),
        sink=sink,
    )
    return _finalize_result(
        "run_macro",
        result,
        sink=sink,
        log_dir=log_dir,
        output_path=output_path,
        marker_path=marker_path,
    )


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
        run_callable: Optional[Callable[..., Any]],
        env: Optional[Mapping[str, str]],
        allowed_roots: Optional[Sequence[str]],
        artifacts_root: Optional[str],
        cancel: Optional[Any] = None,
) -> CliRunResult:
    _require_process_launch(operation)
    timeout_s = validate_positive_number(timeout, "timeout")
    source_abs, output_abs = _validate_convert_paths(
        project_path, output_path)
    opid_value = validate_opid(opid) if opid else generate_opid()
    log_dir = _log_dir_for(opid_value, artifacts_dir)
    artifacts_root_value = _artifacts_root(artifacts_dir, artifacts_root)
    mmain = _resolve_mmain_for_run(mmain_path, env, run_callable)
    if operation == "save_as":
        request: Any = SaveAsRequest(
            source_path=source_abs,
            output_path=output_abs,
            opid=opid_value,
            publish=True,
            overwrite=True,
            keep_staged=False,
            env=env,
            cancel=cancel,
        )
    else:
        request = ConvertProjectRequest(
            source_path=source_abs,
            target_path=output_abs,
            opid=opid_value,
            publish=True,
            overwrite=True,
            keep_staged=False,
            env=env,
            cancel=cancel,
        )
    sink: Dict[str, Any] = {}
    result = _run_headless(
        operation,
        request,
        mmain=mmain,
        timeout_s=timeout_s,
        artifacts_root=artifacts_root_value,
        env=env,
        keep_staged=False,
        allowed_roots=_allowed_policy_roots(allowed_roots),
        legacy_runner=run_callable,
        log_dir=log_dir,
        staged_basename="",
        sink=sink,
    )
    return _finalize_result(
        operation,
        result,
        sink=sink,
        log_dir=log_dir,
        output_path=output_abs,
    )


def convert_project(
        project_path: str,
        output_path: str,
        timeout: float = 300,
        *,
        opid: Optional[str] = None,
        mmain_path: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
        run_callable: Optional[Callable[..., Any]] = None,
        env: Optional[Mapping[str, str]] = None,
        allowed_roots: Optional[Sequence[str]] = None,
        artifacts_root: Optional[str] = None,
        cancel: Optional[Any] = None,
) -> CliRunResult:
    """Конвертировать проект через `/saveas` на изолированной копии.

    Результат независимо проверяется библиотекой (`.xprt` - структура XML,
    `.prt` - двоичная шапка) и только потом атомарно публикуется.
    """
    return _convert_project_impl(
        "convert_project", project_path, output_path, timeout,
        opid=opid, mmain_path=mmain_path, artifacts_dir=artifacts_dir,
        run_callable=run_callable, env=env, allowed_roots=allowed_roots,
        artifacts_root=artifacts_root, cancel=cancel)


def save_as(
        project_path: str,
        output_path: str,
        timeout: float = 300,
        *,
        opid: Optional[str] = None,
        mmain_path: Optional[str] = None,
        artifacts_dir: Optional[str] = None,
        run_callable: Optional[Callable[..., Any]] = None,
        env: Optional[Mapping[str, str]] = None,
        allowed_roots: Optional[Sequence[str]] = None,
        artifacts_root: Optional[str] = None,
        cancel: Optional[Any] = None,
) -> CliRunResult:
    """Синоним `convert_project` для команды `/saveas`."""
    return _convert_project_impl(
        "save_as", project_path, output_path, timeout,
        opid=opid, mmain_path=mmain_path, artifacts_dir=artifacts_dir,
        run_callable=run_callable, env=env, allowed_roots=allowed_roots,
        artifacts_root=artifacts_root, cancel=cancel)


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
        output_paths: Optional[Sequence[str]] = None,
        expected_lines: Optional[Sequence[str]] = None,
        expected_text: Optional[str] = None,
        run_callable: Optional[Callable[..., Any]] = None,
        env: Optional[Mapping[str, str]] = None,
        allowed_roots: Optional[Sequence[str]] = None,
        artifacts_root: Optional[str] = None,
        cancel: Optional[Any] = None,
) -> CliRunResult:
    """Открыть копию проекта и выполнить расчёт в headless-режиме.

    Эффект подтверждается только свежим сохранённым выходом с совпавшим
    ожиданием; без объявленного выхода результат честно ``unverified``.
    """
    _require_process_launch("run_project_file")
    timeout_s = validate_positive_number(timeout, "timeout")
    source_abs = _validate_source_file(project_path, "project_path")
    if end_time is not None:
        end_time = validate_positive_number(end_time, "end_time")
    paths = tuple(str(item) for item in (output_paths or ()))
    lines = (
        tuple(str(item) for item in expected_lines)
        if expected_lines is not None else None)
    opid_value = validate_opid(opid) if opid else generate_opid()
    log_dir = _log_dir_for(opid_value, artifacts_dir)
    artifacts_root_value = _artifacts_root(artifacts_dir, artifacts_root)
    mmain = _resolve_mmain_for_run(mmain_path, env, run_callable)
    request = RunProjectRequest(
        source_path=source_abs,
        end_time=end_time,
        output_paths=paths,
        expected_text=expected_text,
        expected_lines=lines,
        opid=opid_value,
        keep_staged=bool(keep_copy),
        env=env,
        cancel=cancel,
    )
    sink: Dict[str, Any] = {}
    result = _run_headless(
        "run_project_file",
        request,
        mmain=mmain,
        timeout_s=timeout_s,
        artifacts_root=artifacts_root_value,
        env=env,
        keep_staged=bool(keep_copy),
        allowed_roots=_allowed_policy_roots(allowed_roots),
        legacy_runner=run_callable,
        log_dir=log_dir,
        staged_basename=os.path.basename(source_abs),
        sink=sink,
    )
    return _finalize_result(
        "run_project_file",
        result,
        sink=sink,
        log_dir=log_dir,
    )


__all__ = [
    "CliArtifactError",
    "CliError",
    "CliRunResult",
    "CliTimeoutError",
    "CliValidationError",
    "DEFAULT_RUNNER",
    "ExitCodeInfo",
    "MAX_MACRO_BYTES",
    "MmainNotFoundError",
    "PACKMACROS_STATUS",
    "PACKMACROS_WARNING",
    "PROJMACROS_STATUS",
    "PROJMACROS_WARNING",
    "SILENT_MODE",
    "StagedCopy",
    "build_generate_code_command",
    "build_load_restart_command",
    "build_macro_command",
    "build_open_project_command",
    "build_pack_macro_command",
    "build_project_macro_command",
    "build_run_project_command",
    "build_run_step_command",
    "build_save_as_command",
    "build_save_restart_command",
    "classify_exit_code",
    "cleanup_staged",
    "convert_project",
    "decode_output",
    "default_artifacts_dir",
    "ensure_closeapp",
    "find_mmain",
    "format_number",
    "generate_opid",
    "require_process_launch",
    "run_macro",
    "run_project_file",
    "save_as",
    "stage_project_copy",
    "validate_arg",
    "validate_macro_text",
    "validate_name",
    "validate_opid",
    "validate_path_arg",
    "validate_positive_number",
]
