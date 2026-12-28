"""Диагностика общего замка профиля SimInTech без запуска COM.

Замок ``Local\\sitECRT-com-session`` принадлежит общему профилю
``%LOCALAPPDATA%\\DCAD``. Пассивные ``status`` и ``doctor`` должны видеть не
только собственную сессию, но и чужого или устаревшего держателя: иначе
сервер сообщает «активной сессии нет», пока другой процесс держит профиль.

Модуль только читает файлы владельца, проверяет живость PID и кратко
проверяет именованный мьютекс. Устаревшие файлы удаляются отдельной явной
функцией: только если PID держателя мёртв, а мьютекс свободен.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple, cast

from simintech_api.headless import profile as profile_mod


def _pid_alive(pid: Optional[int]) -> Optional[bool]:
    """Жив ли процесс с данным PID; None, если проверить нельзя."""
    if pid is None or int(pid) <= 0:
        return None
    value = int(pid)
    if value == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            from simintech_api.utils import job_object
            handle, error = job_object.open_process_handle(
                value, 0x00100000 | 0x1000)
            if not handle:
                return None if error == 5 else False
            try:
                return bool(job_object.is_handle_alive(handle))
            finally:
                job_object.close_handle(handle)
        except Exception:                                      # noqa: BLE001
            return None
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def _probe_mutex() -> Optional[bool]:
    """Занят ли именованный мьютекс; None, если проверить нельзя.

    Проверка не оставляет владения: если мьютекс свободен, он сразу
    отпускается и закрывается. При занятости WaitForSingleObject с нулевым
    тайм-аутом возвращает WAIT_TIMEOUT и не меняет владельца.
    """
    backend = profile_mod.Win32MutexBackend()
    if not backend.supported():
        return None
    try:
        handle = backend.create(profile_mod.MUTEX_NAME)
        if handle is None:
            return None
        try:
            result = backend.wait(handle, 0)
            if result == profile_mod.WAIT_TIMEOUT:
                return True
            if result in (profile_mod.WAIT_OBJECT_0,
                          profile_mod.WAIT_ABANDONED):
                backend.release(handle)
                return False
            return None
        finally:
            backend.close(handle)
    except Exception:                                          # noqa: BLE001
        return None


def lock_diagnostics() -> Dict[str, Any]:
    """Пассивная сводка владельца замка профиля и устаревших файлов."""
    info = profile_mod.read_owner_state()
    raw_state: Any = info.get("state")
    state: Dict[str, Any] = (
        cast(Dict[str, Any], raw_state) if isinstance(raw_state, dict) else {})
    owner_exists = os.path.exists(profile_mod.OWNER_FILE)
    state_exists = os.path.exists(profile_mod.STATE_FILE)
    pid = info.get("holder_pid")
    owner_pid = int(pid) if isinstance(pid, int) else None
    alive = _pid_alive(owner_pid) if owner_pid is not None else None
    mutex_held = _probe_mutex()
    files_exist = owner_exists or state_exists
    if owner_pid is not None:
        if owner_pid == os.getpid():
            holder = "self"
        elif alive is True:
            holder = "foreign"
        elif alive is False:
            holder = "dead"
        else:
            holder = "unknown"
    elif files_exist:
        holder = "unknown"
    elif mutex_held is True:
        holder = "unknown"
    else:
        holder = "none"
    stale = bool(
        files_exist and mutex_held is False
        and (owner_pid is None or alive is False))
    return {
        "mutex_name": profile_mod.MUTEX_NAME,
        "mutex_held": mutex_held,
        "owner_pid": owner_pid,
        "owner_kind": info.get("holder_kind"),
        "owner_opid": info.get("holder_opid"),
        "acquired_at": info.get("holder_acquired_at"),
        "cleanup_status": (
            state.get("cleanup_status")
            if isinstance(state.get("cleanup_status"), str) else None),
        "cleanup_error": (
            state.get("cleanup_error")
            if isinstance(state.get("cleanup_error"), str) else None),
        "owner_alive": alive,
        "owner_file_exists": owner_exists,
        "state_file_exists": state_exists,
        "holder": holder,
        "stale_files": stale,
    }


def format_lock_status(diagnostics: Dict[str, Any]) -> str:
    """Кратко описать владельца замка для status и doctor."""
    held = diagnostics.get("mutex_held")
    holder = diagnostics.get("holder")
    pid = diagnostics.get("owner_pid")
    alive = diagnostics.get("owner_alive")
    kind = diagnostics.get("owner_kind") or "неизвестен"
    cleanup = diagnostics.get("cleanup_status") or "нет данных"
    if diagnostics.get("stale_files"):
        return (
            f"замок свободен, но файлы владельца устарели: PID "
            f"{pid if pid is not None else 'неизвестен'} не жив, "
            f"cleanup_status={cleanup}; их очистит `disconnect`")
    if held is True:
        where = {
            "self": "этим процессом",
            "foreign": "другим живым процессом",
            "dead": "процессом с мёртвым PID",
            "unknown": "процессом без читаемых файлов владельца",
        }.get(str(holder), "неизвестным процессом")
        return (
            f"занят {where}: PID={pid if pid is not None else '?'}, "
            f"kind={kind}, owner_alive={alive}, cleanup_status={cleanup}")
    if held is False:
        if diagnostics.get("owner_file_exists") or diagnostics.get(
                "state_file_exists"):
            return (
                f"свободен, но есть файлы владельца PID "
                f"{pid if pid is not None else 'неизвестен'} "
                f"(owner_alive={alive}, cleanup_status={cleanup})")
        return "свободен, файлов владельца нет"
    return (
        f"состояние неизвестно (проверка мьютекса недоступна); PID="
        f"{pid if pid is not None else '?'}, kind={kind}, "
        f"owner_alive={alive}, cleanup_status={cleanup}")


def cleanup_stale_profile_files() -> Tuple[str, ...]:
    """Удалить устаревшие owner/state-файлы, только когда мьютекс свободен.

    Возвращает имена удалённых файлов. Живой или неизвестный владелец не
    трогается; при занятом мьютексе файлы также не удаляются.
    """
    diagnostics = lock_diagnostics()
    if not diagnostics.get("stale_files"):
        return ()
    removed: List[str] = []
    owner_path = profile_mod.OWNER_FILE
    state_path = profile_mod.STATE_FILE
    # Повторная проверка прямо перед удалением: не удалить файл нового
    # владельца, успевшего занять профиль между проверкой и удалением.
    owner_pid = _read_int_file(owner_path)
    if owner_pid is not None and _pid_alive(owner_pid) is True:
        return ()
    if os.path.exists(owner_path):
        try:
            os.remove(owner_path)
            removed.append(os.path.basename(owner_path))
        except OSError:
            pass
    state_pid = _read_state_pid(state_path)
    if state_pid is not None and _pid_alive(state_pid) is True:
        return tuple(removed)
    if os.path.exists(state_path):
        try:
            os.remove(state_path)
            removed.append(os.path.basename(state_path))
        except OSError:
            pass
    return tuple(removed)


def cleanup_own_profile_files() -> Tuple[str, ...]:
    """Удалить только файлы владельца с PID текущего процесса.

    Нужно перед аварийным выходом сервера: ОС освободит мьютекс при
    завершении процесса, а файлы не должны указывать на мёртвый PID.
    """
    own = os.getpid()
    removed: List[str] = []
    owner_path = profile_mod.OWNER_FILE
    if _read_int_file(owner_path) == own and os.path.exists(owner_path):
        try:
            os.remove(owner_path)
            removed.append(os.path.basename(owner_path))
        except OSError:
            pass
    state_path = profile_mod.STATE_FILE
    if _read_state_pid(state_path) == own and os.path.exists(state_path):
        try:
            os.remove(state_path)
            removed.append(os.path.basename(state_path))
        except OSError:
            pass
    return tuple(removed)


def _read_int_file(path: str) -> Optional[int]:
    try:
        with open(path, encoding="ascii") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _read_state_pid(path: str) -> Optional[int]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    mapping = cast(Dict[str, Any], data)
    pid = mapping.get("pid")
    return int(pid) if isinstance(pid, int) else None
