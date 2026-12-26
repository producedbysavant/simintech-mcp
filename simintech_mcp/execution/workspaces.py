"""Файловые рабочие пространства и рабочие ревизии без COM.

`FileWorkspace` описывает одну рабочую ревизию файла проекта:

* ``origin_path`` - исходный файл на диске; не меняется до явной публикации;
* ``working_path`` - изолированная копия в уникальном каталоге задания
  (копирование рядом с исходником не считается изоляцией);
* ``snapshot_path`` - снимок ``.xprt`` этой ревизии (для ``.xprt`` рабочая
  копия сама является снимком, для ``.prt`` снимок задаётся явно);
* ``revision``/``content_hash`` - SHA-256 содержимого проекта и манифеста
  зависимостей; ``mtime_ns`` и ``size`` остаются подсказкой;
* ``dirty``/``state`` - признак неопубликованной работы и состояние
  (``clean``, ``dirty`` или ``unknown`` после сбоя публикации).

Снимок кэшируется по паре ``(content_hash, revision)``: повторное чтение той
же ревизии не перечитывает файл с диска, а после подтверждённой публикации
кэш и связанные представления (``project_snapshot``, ``model_store``,
``page_index``) инвалидируются. При сбое публикации состояние ревизии
становится ``dirty``/``unknown``. Исторические снимки ``bound=False`` не
затрагиваются.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from simintech_api.headless import (
    CliArtifactError,
    OperationWorkspace,
    PublicationConflictError,
    PublicationResult,
    StagedTree,
    WorkspaceError,
    WorkspacePolicy,
    compute_fingerprint,
    generate_opid,
    publish_file,
    validate_opid,
    verify_result_file,
)
from simintech_api.headless.workspace import Fingerprint, fingerprint_optional

#: Предел размера кэшируемого снимка.
MAX_SNAPSHOT_BYTES = 640 * 1024 * 1024
#: Сколько ревизий снимков помним.
MAX_CACHED_SNAPSHOTS = 8
#: Сколько рабочих пространств держим в реестре.
MAX_REGISTERED_WORKSPACES = 4


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _same_path(first: str, second: str) -> bool:
    return _path_key(first) == _path_key(second)


def _combine_revision(content_hash: str, dependency_hash: str) -> str:
    """Ревизия так же, как у библиотечной рабочей копии."""
    return hashlib.sha256(
        f"{content_hash}:{dependency_hash}".encode("ascii")
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class WorkingRevision:
    """Неизменяемое описание ревизии файла проекта."""

    revision: str
    content_hash: str
    dependency_hash: str = ""
    size: int = 0
    mtime_ns: Optional[int] = None
    files: Tuple[str, ...] = ()
    dirty: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "revision": self.revision,
            "content_hash": self.content_hash,
            "dependency_hash": self.dependency_hash,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "files": list(self.files),
            "dirty": self.dirty,
        }


@dataclass(frozen=True, slots=True)
class CachedSnapshot:
    """Закэшированный снимок одной ревизии."""

    content_hash: str
    revision: str
    kind: str
    data: bytes


class SnapshotCache:
    """LRU-кэш снимков по паре ``(content_hash, revision)``."""

    def __init__(self, max_entries: int = MAX_CACHED_SNAPSHOTS) -> None:
        self._max_entries = max(1, int(max_entries))
        self._items: "OrderedDict[Tuple[str, str], CachedSnapshot]" = (
            OrderedDict())
        self._lock = threading.RLock()

    def put(self, content_hash: str, revision: str, data: bytes,
            *, kind: str = "xprt") -> None:
        if not content_hash or not revision:
            return
        if len(data) > MAX_SNAPSHOT_BYTES:
            return
        key = (content_hash, revision)
        with self._lock:
            self._items[key] = CachedSnapshot(
                content_hash=content_hash, revision=revision,
                kind=kind, data=bytes(data))
            self._items.move_to_end(key)
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)

    def get(self, content_hash: str, revision: str
            ) -> Optional[CachedSnapshot]:
        key = (content_hash, revision)
        with self._lock:
            item = self._items.get(key)
            if item is not None:
                self._items.move_to_end(key)
            return item

    def invalidate(self, *, content_hash: str = "",
                   revision: str = "") -> int:
        removed = 0
        with self._lock:
            for key in list(self._items):
                key_hash, key_rev = key
                if content_hash and key_hash != content_hash:
                    continue
                if revision and key_rev != revision:
                    continue
                self._items.pop(key, None)
                removed += 1
        return removed

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


_SNAPSHOT_CACHE = SnapshotCache()


def snapshot_cache() -> SnapshotCache:
    """Общий кэш снимков (для диагностики и тестов)."""
    return _SNAPSHOT_CACHE


def invalidate_views() -> None:
    """Обесценить представления, связанные с записанной ревизией.

    Затрагиваются только привязанные к живому проекту снимки: исторические
    ``bound=False`` записи ``model_store`` остаются доступными.
    """
    try:
        from .. import model_store, page_index, project_snapshot, session
    except Exception:                                          # noqa: BLE001
        return
    try:
        session.bump_generation()
    except Exception:                                          # noqa: BLE001
        pass
    try:
        project_snapshot.clear_cache()
    except Exception:                                          # noqa: BLE001
        pass
    try:
        page_index.clear()
    except Exception:                                          # noqa: BLE001
        pass
    try:
        model_store.bump_generation()
        model_store.invalidate_project()
    except Exception:                                          # noqa: BLE001
        pass


def default_workspace_policy(
    *, allowed_roots: Sequence[str] = (),
) -> WorkspacePolicy:
    """Политика по умолчанию с учетом старой переменной корня транзакций."""
    legacy = (os.environ.get("SIMINTECH_MCP_TXN_DIR") or "").strip()
    kwargs: Dict[str, Any] = {
        "allowed_roots": tuple(str(item) for item in allowed_roots if item),
    }
    if legacy:
        kwargs["txn_root"] = legacy
    return WorkspacePolicy(**kwargs)


class FileWorkspace:
    """Рабочая ревизия файла проекта: изолированная копия и снимок."""

    def __init__(
        self,
        *,
        origin_path: str,
        working_path: str,
        snapshot_path: Optional[str],
        revision: WorkingRevision,
        opid: str,
        root: str,
        token: str,
        staged: StagedTree,
        origin_fingerprint: Fingerprint,
        workspace: OperationWorkspace,
        state: str = "clean",
        dirty: bool = False,
        cache: Optional[SnapshotCache] = None,
    ) -> None:
        self.origin_path: str = origin_path
        self.working_path: str = working_path
        self.snapshot_path = snapshot_path
        self.revision = revision.revision
        self.content_hash = revision.content_hash
        self.dependency_hash = revision.dependency_hash
        self.size = revision.size
        self.mtime_ns = revision.mtime_ns
        self.files = revision.files
        self.dirty = bool(dirty or revision.dirty)
        self.state = state
        self.opid = opid
        self.root = root
        self.token = token
        self._staged = staged
        self._origin_fingerprint: Fingerprint = origin_fingerprint
        self._workspace: OperationWorkspace = workspace
        self._policy: WorkspacePolicy = workspace.policy
        self._fingerprints: Tuple[Fingerprint, ...] = tuple(
            staged.fingerprints)
        self._cache = cache if cache is not None else _SNAPSHOT_CACHE

    @classmethod
    def open(
        cls,
        source_path: str,
        *,
        opid: str = "",
        policy: Optional[WorkspacePolicy] = None,
        token_factory: Optional[Any] = None,
        snapshot_path: Optional[str] = None,
        cache: Optional[SnapshotCache] = None,
    ) -> "FileWorkspace":
        """Открыть файл проекта как изолированную рабочую ревизию."""
        chosen_policy = (
            policy if policy is not None else default_workspace_policy())
        chosen_opid = validate_opid(opid) if opid else generate_opid()
        workspace = OperationWorkspace.create(
            chosen_opid,
            policy=chosen_policy,
            token_factory=token_factory,
            source_paths=(source_path,),
        )
        try:
            staged: StagedTree = workspace.stage(source_path)
        except BaseException:
            try:
                workspace.cleanup()
            except Exception:                                  # noqa: BLE001
                pass
            raise
        main = staged.main_fingerprint
        revision = WorkingRevision(
            revision=staged.base_revision or _combine_revision(
                main.sha256, staged.dependency_manifest_sha256),
            content_hash=main.sha256,
            dependency_hash=staged.dependency_manifest_sha256,
            size=main.size,
            mtime_ns=main.mtime_ns,
            files=tuple(item.relative_path for item in staged.fingerprints),
            dirty=False,
        )
        suffix = os.path.splitext(staged.project_path)[1].lower()
        resolved_snapshot: Optional[str] = None
        if snapshot_path:
            resolved_snapshot = os.path.abspath(snapshot_path)
        elif suffix == ".xprt":
            resolved_snapshot = staged.project_path
        return cls(
            origin_path=os.path.abspath(source_path),
            working_path=staged.project_path,
            snapshot_path=resolved_snapshot,
            revision=revision,
            opid=chosen_opid,
            root=staged.root,
            token=staged.token,
            staged=staged,
            origin_fingerprint=main,
            workspace=workspace,
            cache=cache,
        )

    def dependencies_match(self) -> bool:
        """Совпадают ли зависимости (sidecar/конфиги/субмодели) на диске."""
        for item in self._fingerprints:
            if item.role == "project":
                continue
            current = fingerprint_optional(
                item.path, relative_path=item.relative_path, role=item.role)
            if current is None:
                return False
            if not current.content_matches(item) or current.size != item.size:
                return False
        return True

    def origin_matches(self, current: Fingerprint) -> bool:
        """Совпадает ли текущий файл и зависимости с основой открытия."""
        if not (
                current.content_matches(self._origin_fingerprint)
                and current.size == self._origin_fingerprint.size):
            return False
        return self.dependencies_match()

    def disk_matches(self, path: Optional[str] = None) -> bool:
        """Совпадает ли файл на диске и все зависимости с ревизией."""
        candidate = self.origin_path if path is None else path
        try:
            current = fingerprint_optional(candidate)
        except Exception:                                      # noqa: BLE001
            return False
        if current is None:
            return False
        return self.origin_matches(current)

    def working_revision(self) -> WorkingRevision:
        return WorkingRevision(
            revision=self.revision,
            content_hash=self.content_hash,
            dependency_hash=self.dependency_hash,
            size=self.size,
            mtime_ns=self.mtime_ns,
            files=self.files,
            dirty=self.dirty,
        )

    def stage(self) -> WorkingRevision:
        """Заново перенести исходник в изолированную копию."""
        old_revision = self.revision
        old_content = self.content_hash
        try:
            self._workspace.cleanup()
        except Exception:                                      # noqa: BLE001
            pass
        workspace = OperationWorkspace.create(
            self.opid,
            policy=self._policy,
            source_paths=(self.origin_path,),
        )
        try:
            staged: StagedTree = workspace.stage(self.origin_path)
        except BaseException:
            try:
                workspace.cleanup()
            except Exception:                                  # noqa: BLE001
                pass
            raise
        main: Fingerprint = staged.main_fingerprint
        self._workspace = workspace
        self.root = staged.root
        self.token = staged.token
        self._staged = staged
        self.working_path = str(staged.project_path)
        self.content_hash = main.sha256
        self.dependency_hash = staged.dependency_manifest_sha256
        self.revision = staged.base_revision or _combine_revision(
            main.sha256, staged.dependency_manifest_sha256)
        self.size = main.size
        self.mtime_ns = main.mtime_ns
        self.files = tuple(item.relative_path for item in staged.fingerprints)
        self._origin_fingerprint = main
        self._fingerprints = tuple(staged.fingerprints)
        self.dirty = False
        self.state = "clean"
        suffix = os.path.splitext(self.working_path)[1].lower()
        self.snapshot_path = (
            self.working_path if suffix == ".xprt" else None)
        self._cache.invalidate(content_hash=old_content, revision=old_revision)
        return self.working_revision()

    def snapshot(
        self,
        path: Optional[str] = None,
        *,
        expected_kind: Optional[str] = None,
        not_before_ns: Optional[int] = None,
    ) -> str:
        """Подтвердить и вернуть путь снимка ``.xprt`` этой ревизии."""
        if path is not None:
            candidate = os.path.abspath(path)
            suffix = os.path.splitext(candidate)[1].lower().lstrip(".")
            kind = expected_kind or suffix or "xprt"
            check = verify_result_file(
                candidate, expected_kind=kind,
                not_before_ns=not_before_ns,
            )
            if not check.ok:
                raise CliArtifactError(
                    f"снимок не подтверждён: {check.error or 'ошибка'}")
            self.snapshot_path = candidate
            data = self._read_snapshot_bytes(candidate)
            self._cache.put(
                self.content_hash, self.revision, data, kind=kind)
            return candidate
        if not self.snapshot_path:
            raise WorkspaceError(
                "снимок .xprt не задан для этой рабочей ревизии")
        cached = self._cache.get(self.content_hash, self.revision)
        if cached is not None:
            return self.snapshot_path
        current: str = self.snapshot_path
        if not os.path.isfile(current):
            raise CliArtifactError("файл снимка отсутствует")
        return self.snapshot(current)

    def snapshot_bytes(self) -> bytes:
        """Вернуть байты снимка из кэша или подтвердить и прочитать его."""
        cached = self._cache.get(self.content_hash, self.revision)
        if cached is not None:
            return cached.data
        path: str = self.snapshot()
        data = self._read_snapshot_bytes(path)
        self._cache.put(self.content_hash, self.revision, data)
        return data

    def cached_snapshot(self) -> Optional[bytes]:
        """Закэшированные байты снимка текущей ревизии, если есть."""
        cached = self._cache.get(self.content_hash, self.revision)
        return None if cached is None else cached.data

    def _read_snapshot_bytes(self, path: str) -> bytes:
        try:
            info = os.stat(path)
        except OSError as exc:
            raise CliArtifactError(
                f"снимок не прочитан: {type(exc).__name__}") from exc
        if not os.path.isfile(path):
            raise CliArtifactError("снимок не является файлом")
        if info.st_size > MAX_SNAPSHOT_BYTES:
            raise CliArtifactError(
                f"снимок больше предела {MAX_SNAPSHOT_BYTES} байт")
        try:
            with open(path, "rb") as handle:
                return handle.read(MAX_SNAPSHOT_BYTES + 1)
        except OSError as exc:
            raise CliArtifactError(
                f"снимок не прочитан: {type(exc).__name__}") from exc

    def publish(
        self,
        target_path: Optional[str] = None,
        *,
        overwrite: bool = False,
        expected_revision: Optional[str] = None,
    ) -> PublicationResult:
        """Атомарно опубликовать рабочую копию и обесценить представления."""
        if expected_revision and expected_revision != self.revision:
            self.dirty = True
            self.state = "unknown"
            raise PublicationConflictError(
                "ревизия рабочей копии не совпадает с ожидаемой")
        target = (
            os.path.abspath(target_path)
            if target_path else self.origin_path
        )
        old_content = self.content_hash
        old_revision = self.revision
        try:
            if _same_path(target, self.origin_path):
                current_origin = fingerprint_optional(self.origin_path)
                if current_origin is None or not (
                        current_origin.content_matches(
                            self._origin_fingerprint)
                        and current_origin.size == self._origin_fingerprint.size):
                    raise PublicationConflictError(
                        "исходный файл изменён конкурентно после открытия")
                expected_target: Optional[Fingerprint] = (
                    self._origin_fingerprint)
                use_overwrite = True
            else:
                expected_target = fingerprint_optional(target)
                use_overwrite = bool(overwrite)
            working: str = self.working_path
            published = publish_file(
                working,
                target,
                expected_target=expected_target,
                overwrite=use_overwrite,
            )
        except BaseException:
            self.dirty = True
            self.state = "unknown"
            raise
        self.origin_path = os.path.abspath(published.path)
        self._origin_fingerprint = published.fingerprint
        self.content_hash = published.fingerprint.sha256
        self.size = published.fingerprint.size
        self.mtime_ns = published.fingerprint.mtime_ns
        self.revision = _combine_revision(
            self.content_hash, self.dependency_hash)
        self.dirty = False
        self.state = "clean"
        self.snapshot_path = None
        self._cache.invalidate(
            content_hash=old_content, revision=old_revision)
        invalidate_views()
        return published

    def mark_dirty(self, *, unknown: bool = False) -> None:
        """Отметить неопубликованную работу или неизвестный исход записи."""
        self.dirty = True
        self.state = "unknown" if unknown else "dirty"

    def cleanup(self) -> None:
        """Удалить собственный каталог задания."""
        self._workspace.cleanup()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "origin_path": self.origin_path,
            "origin_name": os.path.basename(self.origin_path),
            "working_path": self.working_path,
            "snapshot_path": self.snapshot_path,
            "opid": self.opid,
            "revision": self.revision,
            "content_hash": self.content_hash,
            "dependency_hash": self.dependency_hash,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "dirty": self.dirty,
            "state": self.state,
            "live": "unverified",
            "cached_snapshot": self.cached_snapshot() is not None,
        }


class WorkspaceRegistry:
    """Небольшой реестр рабочих пространств и последних операций."""

    def __init__(self, max_workspaces: int = MAX_REGISTERED_WORKSPACES):
        self._max = max(1, int(max_workspaces))
        self._lock = threading.RLock()
        self._workspaces: List[FileWorkspace] = []
        self._by_path: Dict[str, FileWorkspace] = {}
        self._latest: Optional[FileWorkspace] = None
        self._operations: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

    def register(self, workspace: FileWorkspace) -> FileWorkspace:
        with self._lock:
            if workspace in self._workspaces:
                self._workspaces.remove(workspace)
            evicted: List[FileWorkspace] = []
            while len(self._workspaces) >= self._max:
                old = self._workspaces.pop(0)
                self._remove_keys(old)
                if old is not workspace:
                    evicted.append(old)
            self._workspaces.append(workspace)
            for path in (workspace.origin_path, workspace.working_path,
                         workspace.snapshot_path):
                if path:
                    self._by_path[_path_key(path)] = workspace
            self._latest = workspace
        for old in evicted:
            try:
                old.cleanup()
            except Exception:                                  # noqa: BLE001
                pass
        return workspace

    def lookup(self, path: str) -> Optional[FileWorkspace]:
        if not path:
            return None
        with self._lock:
            workspace = self._by_path.get(_path_key(path))
            if workspace is not None:
                return workspace
            raw_key = os.path.normcase(os.path.abspath(path))
            return self._by_path.get(raw_key)

    def _remove_keys(self, workspace: FileWorkspace) -> None:
        for key, value in list(self._by_path.items()):
            if value is workspace:
                self._by_path.pop(key, None)

    def invalidate_path(self, path: str, *, cleanup: bool = True) -> None:
        """Убрать пространства, связанные с путём (например, перезаписанным)."""
        key = _path_key(path)
        stale: List[FileWorkspace] = []
        with self._lock:
            workspace = self._by_path.get(key)
            if workspace is None:
                return
            self._remove_keys(workspace)
            if workspace in self._workspaces:
                self._workspaces.remove(workspace)
            if self._latest is workspace:
                self._latest = (
                    self._workspaces[-1] if self._workspaces else None)
            _SNAPSHOT_CACHE.invalidate(
                content_hash=workspace.content_hash,
                revision=workspace.revision)
            stale.append(workspace)
        if cleanup:
            for item in stale:
                try:
                    item.cleanup()
                except Exception:                              # noqa: BLE001
                    pass

    def record_operation(
        self,
        origin_path: str,
        *,
        revision_before: str = "",
        revision_after: str = "",
        effect_status: str = "",
        process_status: str = "",
        cleanup_status: str = "",
        dirty: bool = False,
        state: str = "clean",
        source: str = "",
    ) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "origin_path": os.path.abspath(origin_path),
            "origin_name": os.path.basename(origin_path),
            "revision_before": revision_before,
            "revision_after": revision_after,
            "revision": revision_after or revision_before,
            "content_hash": revision_after or revision_before,
            "effect_status": effect_status,
            "process_status": process_status,
            "cleanup_status": cleanup_status,
            "dirty": bool(dirty),
            "state": state,
            "source": source,
            "live": "unverified",
        }
        with self._lock:
            key = _path_key(origin_path)
            self._operations.pop(key, None)
            self._operations[key] = record
            while len(self._operations) > MAX_REGISTERED_WORKSPACES:
                self._operations.popitem(last=False)
        return dict(record)

    def latest(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._latest is not None:
                summary = self._latest.to_dict()
                summary["source"] = "workspace"
                return summary
            if self._operations:
                return dict(next(reversed(self._operations.values())))
            return None

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            workspaces = [item.to_dict() for item in self._workspaces]
            operations = [dict(item) for item in self._operations.values()]
            latest = None
            if self._latest is not None:
                latest = self._latest.to_dict()
                latest["source"] = "workspace"
            elif operations:
                latest = dict(operations[-1])
            return {
                "count": len(workspaces),
                "workspaces": workspaces,
                "operations": operations,
                "latest": latest,
            }

    def clear(self) -> None:
        with self._lock:
            workspaces = list(self._workspaces)
            self._workspaces.clear()
            self._by_path.clear()
            self._latest = None
            self._operations.clear()
        for workspace in workspaces:
            try:
                workspace.cleanup()
            except Exception:                                  # noqa: BLE001
                pass
        _SNAPSHOT_CACHE.clear()


_WORKSPACES = WorkspaceRegistry()


def registry() -> WorkspaceRegistry:
    """Общий реестр рабочих пространств."""
    return _WORKSPACES


def open_workspace(
    source_path: str,
    *,
    opid: str = "",
    policy: Optional[WorkspacePolicy] = None,
    token_factory: Optional[Any] = None,
    snapshot_path: Optional[str] = None,
    cache: Optional[SnapshotCache] = None,
) -> FileWorkspace:
    """Открыть файл проекта как рабочую ревизию."""
    return FileWorkspace.open(
        source_path, opid=opid, policy=policy,
        token_factory=token_factory, snapshot_path=snapshot_path,
        cache=cache)


def register_published_output(
    path: str, *, source: str = "cli_convert",
) -> Optional[FileWorkspace]:
    """Запомнить подтверждённый результат CLI как новую рабочую ревизию.

    Ошибка регистрации не отменяет уже подтверждённый результат: рабочее
    пространство здесь вспомогательное и влияет только на кэш снимка.
    """
    try:
        resolved = os.path.abspath(path)
        if not os.path.isfile(resolved):
            return None
        registry().invalidate_path(resolved, cleanup=True)
        workspace = FileWorkspace.open(resolved)
        suffix: str = os.path.splitext(
            str(workspace.working_path))[1].lower()
        if suffix == ".xprt":
            workspace.snapshot()
        registry().register(workspace)
        registry().record_operation(
            resolved,
            revision_before="",
            revision_after=workspace.revision,
            effect_status="verified",
            process_status="completed",
            cleanup_status="confirmed",
            dirty=False,
            state="clean",
            source=source,
        )
        return workspace
    except Exception:                                          # noqa: BLE001
        return None


def verified_snapshot_for_path(
    path: str,
) -> Optional[Tuple[bytes, WorkingRevision]]:
    """Снимок зарегистрированной ревизии файла, если основа не изменилась."""
    if not path:
        return None
    resolved = os.path.abspath(path)
    workspace = registry().lookup(resolved)
    if workspace is None:
        return None
    if os.path.splitext(resolved)[1].lower() != ".xprt":
        return None
    try:
        current = compute_fingerprint(resolved)
    except Exception:                                          # noqa: BLE001
        registry().invalidate_path(resolved, cleanup=True)
        return None
    if not workspace.origin_matches(current):
        registry().invalidate_path(resolved, cleanup=True)
        return None
    try:
        data = workspace.snapshot_bytes()
    except Exception:                                          # noqa: BLE001
        return None
    return data, workspace.working_revision()


def revision_for_path(path: str) -> Optional[WorkingRevision]:
    """Рабочая ревизия зарегистрированного пути, если основа не изменилась."""
    if not path:
        return None
    resolved = os.path.abspath(path)
    workspace = registry().lookup(resolved)
    if workspace is None:
        return None
    if not workspace.disk_matches(resolved):
        registry().invalidate_path(resolved, cleanup=True)
        return None
    return workspace.working_revision()


def workspace_summary() -> Dict[str, Any]:
    """Пассивная сводка рабочих ревизий для статуса и диагностики."""
    return registry().summary()


__all__ = [
    "CachedSnapshot",
    "FileWorkspace",
    "MAX_CACHED_SNAPSHOTS",
    "MAX_REGISTERED_WORKSPACES",
    "MAX_SNAPSHOT_BYTES",
    "SnapshotCache",
    "WorkingRevision",
    "WorkspaceRegistry",
    "default_workspace_policy",
    "invalidate_views",
    "open_workspace",
    "register_published_output",
    "registry",
    "revision_for_path",
    "snapshot_cache",
    "verified_snapshot_for_path",
    "workspace_summary",
]
