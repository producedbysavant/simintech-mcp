"""Служба политики исполнения: проверки, маршруты, пробы и состояние сессии.

Модуль не трогает COM: он только читает политику режима, маршрут
инструмента и пассивные поля состояния сессии. Импорт ``session`` ленивый,
чтобы не создать цикл ``session -> execution``.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, cast

from .. import route_manifest
from .mode import (
    ExecutionMode,
    ExecutionPolicy,
    PolicyConfigurationError,
    PolicyRefusal,
    PolicyRefusalInfo,
    current_policy,
    validate_configuration,
)
from .planner import RouteKind, RoutePlan, plan_tool


@dataclass(frozen=True)
class ProbeRecord:
    """Последняя выполненная активная проба окружения."""

    operation: str
    mode: str
    ok: bool
    detail: str
    at: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "operation": self.operation,
            "mode": self.mode,
            "ok": self.ok,
            "detail": self.detail,
            "at": self.at,
        }


_last_probe_record: Optional[ProbeRecord] = None
_PROBE_LOCK = threading.Lock()


def record_probe(operation: str, ok: bool, detail: str,
                 *, mode: Optional[str] = None) -> ProbeRecord:
    """Запомнить исход активной пробы для пассивного ``doctor``."""
    global _last_probe_record
    policy_mode = mode or current_policy().mode.value
    record = ProbeRecord(
        operation=operation,
        mode=policy_mode,
        ok=ok,
        detail=detail[:500],
        at=time.strftime("%Y-%m-%dT%H:%M:%S"),
    )
    with _PROBE_LOCK:
        _last_probe_record = record
    return record


def last_probe() -> Optional[ProbeRecord]:
    """Последняя проба или ``None``, если активных проб ещё не было."""
    with _PROBE_LOCK:
        return _last_probe_record


def clear_probe() -> None:
    """Забыть последнюю пробу (для тестов и явного сброса)."""
    global _last_probe_record
    with _PROBE_LOCK:
        _last_probe_record = None


def _unverified_auto_refusal(plan: RoutePlan,
                             policy: ExecutionPolicy) -> PolicyRefusal:
    status = plan.status or "неизвестен"
    detail = (
        f"маршрут {plan.route_id or plan.variant} имеет статус {status}; "
        f"режим auto исполняет только verified файловые, CLI и пассивные "
        f"маршруты и не подменяет его COM")
    hint = (
        "Задайте SIMINTECH_MCP_BACKEND=cli для явного CLI-режима или "
        "SIMINTECH_MCP_BACKEND=com для живой сессии; статус маршрута "
        "появится в simintech://capabilities после стендовой пробы.")
    info = PolicyRefusalInfo(
        code="route_unverified_by_mode",
        mode=policy.mode.value,
        operation=plan.tool,
        requested=plan.kind.value,
        reason=detail,
        hint=hint,
    )
    return PolicyRefusal(info)


def _check_auto_verified(plan: RoutePlan,
                         policy: ExecutionPolicy) -> None:
    if policy.mode is not ExecutionMode.AUTO:
        return
    if plan.status != route_manifest.STATUS_VERIFIED:
        raise _unverified_auto_refusal(plan, policy)


def enforce_plan(plan: RoutePlan, policy: ExecutionPolicy) -> None:
    """Проверить план маршрута против политики и отказать до эффектов."""
    if plan.kind in (RouteKind.FILE, RouteKind.PASSIVE):
        _check_auto_verified(plan, policy)
        return
    if plan.kind is RouteKind.CLI:
        info = policy.process_refusal(plan.tool, plan.reason)
        if info is not None:
            raise PolicyRefusal(info)
        _check_auto_verified(plan, policy)
        return
    info = policy.com_refusal(plan.tool, plan.reason)
    if info is not None:
        raise PolicyRefusal(info)


def enforce_tool_route(tool: str, args: Sequence[Any] = (),
                       kwargs: Optional[Mapping[str, Any]] = None, *,
                       default_kind: RouteKind = RouteKind.COM
                       ) -> RoutePlan:
    """Разрешить вызов инструмента по режиму до его тела."""
    policy = current_policy()
    plan = plan_tool(tool, args, kwargs)
    if plan is None:
        plan = RoutePlan(tool=tool, kind=default_kind, variant="default")
    enforce_plan(plan, policy)
    return plan


def com_refusal_info(operation: str,
                     reason: str = "") -> Optional[PolicyRefusalInfo]:
    """Структурированная причина запрета COM или ``None``."""
    return current_policy().com_refusal(operation, reason)


def process_refusal_info(operation: str,
                         reason: str = "") -> Optional[PolicyRefusalInfo]:
    """Структурированная причина запрета запуска процесса или ``None``."""
    return current_policy().process_refusal(operation, reason)


def require_com(operation: str, reason: str = "") -> ExecutionPolicy:
    """Отказать по политике, если COM запрещён; вернуть политику."""
    policy = current_policy()
    info = policy.com_refusal(operation, reason)
    if info is not None:
        raise PolicyRefusal(info)
    return policy


def require_process_launch(operation: str,
                           reason: str = "") -> ExecutionPolicy:
    """Отказать по политике, если запуск SimInTech запрещён."""
    policy = current_policy()
    info = policy.process_refusal(operation, reason)
    if info is not None:
        raise PolicyRefusal(info)
    return policy


def capability_context(**overrides: Any) -> Any:
    """Контекст ``capabilities`` с доступностью сред по текущему режиму."""
    return current_policy().capability_context(**overrides)


def _ownership_value(ownership: Any) -> Optional[str]:
    if ownership is None:
        return None
    value = getattr(ownership, "value", ownership)
    return str(value)


def workspace_snapshot() -> Dict[str, Any]:
    """Пассивная сводка рабочих ревизий без COM и без запуска процессов."""
    from . import workspaces

    return workspaces.workspace_summary()


def session_snapshot() -> Dict[str, Any]:
    """Пассивное состояние сессии без пробного COM-вызова."""
    from .. import com_mutex, session

    client: Any = cast(Any, session.current_client())  # pyright: ignore
    project: Any = cast(Any, session.current_project())  # pyright: ignore
    pack: Any = cast(Any, session.current_pack())  # pyright: ignore
    try:
        project_label = session.project_label()
    except Exception:                                         # noqa: BLE001
        project_label = ""
    try:
        pack_label = session.pack_label()
    except Exception:                                         # noqa: BLE001
        pack_label = ""
    try:
        degraded = session.com_degraded()
    except Exception:                                         # noqa: BLE001
        degraded = None
    try:
        unsaved = session.unsaved_changes()
    except Exception:                                         # noqa: BLE001
        unsaved = False
    held = False
    try:
        held = session.profile_lock_held()
    except Exception:                                         # noqa: BLE001
        try:
            held = com_mutex.is_held()
        except Exception:                                     # noqa: BLE001
            held = False
    return {
        "has_client": client is not None,
        "client_pid": (getattr(client, "session_pid", None)
                       if client is not None else None),
        "ownership": (_ownership_value(getattr(client, "ownership", None))
                      if client is not None else None),
        "connected": (getattr(client, "connected", None)
                      if client is not None else None),
        "has_project": project is not None,
        "project_label": project_label,
        "has_pack": pack is not None,
        "pack_label": pack_label,
        "opened_from": session.opened_from() if project is not None else None,
        "unsaved": bool(unsaved),
        "degraded": degraded,
        "lock_held": held,
        "profile_lock": _profile_lock_diagnostics(),
    }


def _profile_lock_diagnostics() -> Dict[str, Any]:
    try:
        from .. import profile_diag
        return profile_diag.lock_diagnostics()
    except Exception:                                          # noqa: BLE001
        return {}


__all__ = [
    "ExecutionPolicy",
    "PolicyConfigurationError",
    "PolicyRefusal",
    "PolicyRefusalInfo",
    "ProbeRecord",
    "RouteKind",
    "RoutePlan",
    "capability_context",
    "clear_probe",
    "com_refusal_info",
    "current_policy",
    "enforce_plan",
    "enforce_tool_route",
    "last_probe",
    "process_refusal_info",
    "record_probe",
    "require_com",
    "require_process_launch",
    "session_snapshot",
    "validate_configuration",
    "workspace_snapshot",
]
