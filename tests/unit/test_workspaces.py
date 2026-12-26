"""Рабочие пространства FileWorkspace/WorkingRevision и кэш снимков."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from simintech_api.headless import (
    CliArtifactError,
    PublicationConflictError,
    WorkspacePolicy,
)
from simintech_api.model_ir import build_model_ir, parse_xprt

from simintech_mcp import model_store
from simintech_mcp.execution import workspaces


XPRT_V1 = (
    "<Header><project><page>"
    "<object><name>`K`</name><class_name>`Константа`</class_name>"
    "<obj_type>`100`</obj_type></object>"
    "</page></project></Header>"
)

XPRT_V2 = (
    "<Header><project><page>"
    "<object><name>`K`</name><class_name>`Константа`</class_name>"
    "<obj_type>`100`</obj_type></object>"
    "<object><name>`G`</name><class_name>`Усилитель`</class_name>"
    "<obj_type>`100`</obj_type></object>"
    "</page></project></Header>"
)


def _policy(tmp_path):
    return WorkspacePolicy(txn_root=str(tmp_path / "ws-txn"))


def _origin(tmp_path, name="model.xprt"):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    return src / name


def _model(text):
    return build_model_ir(xprt=parse_xprt(text.encode("utf-8"),
                                          source_name="model.xprt"))


def test_open_xprt_is_isolated_revision_and_cleanup(tmp_path):
    origin = _origin(tmp_path)
    origin.write_text(XPRT_V1, encoding="utf-8")

    workspace = workspaces.FileWorkspace.open(
        str(origin), policy=_policy(tmp_path), opid="ws1")
    try:
        assert workspace.origin_path == str(origin)
        assert workspace.working_path != str(origin)
        assert Path(workspace.working_path).is_relative_to(
            Path(os.environ["SIMINTECH_TXN_ROOT"])) or \
            Path(workspace.working_path).is_relative_to(
                tmp_path / "ws-txn")
        assert Path(workspace.working_path).is_file()
        assert workspace.snapshot_path == workspace.working_path
        assert workspace.content_hash and workspace.revision
        assert workspace.dirty is False and workspace.state == "clean"
        assert workspace.working_revision().revision == workspace.revision
        assert "model.xprt" in workspace.files

        snapshot = workspace.snapshot()
        assert snapshot == workspace.snapshot_path
        assert workspace.snapshot_bytes() == XPRT_V1.encode("utf-8")
        assert workspace.cached_snapshot() is not None
        root = Path(workspace.root)
        assert root.is_dir()
    finally:
        workspace.cleanup()
    assert not Path(workspace.root).exists()
    assert origin.read_text(encoding="utf-8") == XPRT_V1


def test_prt_workspace_snapshot_must_be_verified_and_cached(tmp_path):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    origin = src / "model.prt"
    origin.write_bytes(b"PRT")
    snapshot_file = tmp_path / "model.xprt"
    snapshot_file.write_text(XPRT_V1, encoding="utf-8")

    workspace = workspaces.FileWorkspace.open(
        str(origin), policy=_policy(tmp_path), opid="ws-prt")
    try:
        assert workspace.snapshot_path is None
        with pytest.raises(Exception):
            workspace.snapshot()
        path = workspace.snapshot(str(snapshot_file))
        assert path == str(snapshot_file)
        assert workspace.snapshot_path == str(snapshot_file)
        cached = workspace.cached_snapshot()
        assert cached == XPRT_V1.encode("utf-8")
        entry = workspaces.snapshot_cache().get(
            workspace.content_hash, workspace.revision)
        assert entry is not None and entry.kind == "xprt"

        broken = tmp_path / "broken.xprt"
        broken.write_text("<Header><project></project></Header>",
                          encoding="utf-8")
        with pytest.raises(CliArtifactError):
            workspace.snapshot(str(broken))
    finally:
        workspace.cleanup()


def test_workspace_revision_tracks_dependencies_and_content(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    origin = src / "model.xprt"
    origin.write_text(XPRT_V1, encoding="utf-8")
    sidecar = src / "model.mgr"
    sidecar.write_bytes(b"MGR1")

    first = workspaces.FileWorkspace.open(
        str(origin), policy=_policy(tmp_path), opid="rev-1")
    try:
        sidecar.write_bytes(b"MGR2")
        second = workspaces.FileWorkspace.open(
            str(origin), policy=_policy(tmp_path), opid="rev-2")
        try:
            assert first.content_hash == second.content_hash
            assert first.dependency_hash != second.dependency_hash
            assert first.revision != second.revision
            assert set(second.files) >= {"model.xprt", "model.mgr"}
        finally:
            second.cleanup()
    finally:
        first.cleanup()


def test_publish_updates_revision_invalidates_views_and_keeps_unbound(
        tmp_path, monkeypatch):
    origin = _origin(tmp_path)
    origin.write_text(XPRT_V1, encoding="utf-8")
    workspace = workspaces.FileWorkspace.open(
        str(origin), policy=_policy(tmp_path), opid="pub-1")
    old_revision = workspace.revision
    old_content = workspace.content_hash
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(tmp_path / "ws-txn"))
    workspace.snapshot()
    assert workspaces.snapshot_cache().get(old_content, old_revision)

    model = _model(XPRT_V1)
    unbound_ref = model_store.store(model, bound=False)
    bound_ref = model_store.store(model, bound=True)
    generation_before = model_store.generation()

    Path(workspace.working_path).write_text(XPRT_V2, encoding="utf-8")
    workspace.mark_dirty()
    assert workspace.dirty and workspace.state == "dirty"

    published = workspace.publish()
    try:
        assert Path(published.path) == origin
        assert origin.read_text(encoding="utf-8") == XPRT_V2
        assert workspace.origin_path == str(origin)
        assert workspace.dirty is False and workspace.state == "clean"
        assert workspace.revision != old_revision
        assert workspace.content_hash == published.fingerprint.sha256
        assert workspaces.snapshot_cache().get(
            old_content, old_revision) is None
        assert workspace.snapshot_path is None
        assert model_store.generation() > generation_before
        # Исторический снимок bound=False не ломается, привязанный снят.
        assert model_store.get(unbound_ref).bound is False
        model_store.require_fresh(model_store.get(unbound_ref))
        with pytest.raises(Exception):
            model_store.get(bound_ref)
    finally:
        workspace.cleanup()
        model_store.clear()


def test_publish_conflict_and_failure_mark_unknown(tmp_path):
    origin = _origin(tmp_path)
    origin.write_text(XPRT_V1, encoding="utf-8")
    workspace = workspaces.FileWorkspace.open(
        str(origin), policy=_policy(tmp_path), opid="pub-conflict")
    try:
        Path(workspace.working_path).write_text(XPRT_V2, encoding="utf-8")
        with pytest.raises(PublicationConflictError):
            workspace.publish(expected_revision="не-та")
        assert workspace.dirty and workspace.state == "unknown"

        workspace2 = workspaces.FileWorkspace.open(
            str(origin), policy=_policy(tmp_path), opid="pub-origin-changed")
        try:
            origin.write_text(XPRT_V2, encoding="utf-8")
            Path(workspace2.working_path).write_text(
                XPRT_V1, encoding="utf-8")
            with pytest.raises(PublicationConflictError):
                workspace2.publish()
            assert workspace2.dirty and workspace2.state == "unknown"
            assert origin.read_text(encoding="utf-8") == XPRT_V2

            target = tmp_path / "target.xprt"
            target.write_text(XPRT_V1, encoding="utf-8")
            with pytest.raises(PublicationConflictError):
                workspace2.publish(str(target))
            assert target.read_text(encoding="utf-8") == XPRT_V1
        finally:
            workspace2.cleanup()
    finally:
        workspace.cleanup()


def test_registry_published_output_and_load_model_snapshot_cache(
        tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    target = src / "model.xprt"
    target.write_text(XPRT_V1, encoding="utf-8")
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(tmp_path / "ws-txn"))
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    workspaces.registry().clear()

    workspace = workspaces.register_published_output(
        str(target), source="test")
    try:
        assert workspace is not None
        assert workspaces.revision_for_path(str(target)) is not None
        snapshot = workspaces.verified_snapshot_for_path(str(target))
        assert snapshot is not None
        data, revision = snapshot
        assert data == XPRT_V1.encode("utf-8")
        assert revision.content_hash == workspace.content_hash

        from simintech_mcp.tools import model_ir

        loaded = model_ir.load_model(path=str(target))
        loaded_data = json.loads(loaded)
        assert "live=unverified" in loaded
        assert workspace.revision[:16] in loaded

        target.write_text(XPRT_V2, encoding="utf-8")
        assert workspaces.verified_snapshot_for_path(str(target)) is None
        assert workspaces.revision_for_path(str(target)) is None
        assert workspaces.registry().lookup(str(target)) is None

        changed = model_ir.load_model(path=str(target))
        changed_data = json.loads(changed)
        assert "рабочей ревизией" not in changed
        assert workspace.revision[:16] not in changed
        assert "live=unverified" not in changed
        assert changed_data["content_hash"] != loaded_data["content_hash"]
        assert changed_data["counts"]["objects"] == 2
    finally:
        workspaces.registry().clear()

    summary = workspaces.workspace_summary()
    assert summary["count"] == 0
    assert summary["latest"] is None


def test_sidecar_change_invalidates_snapshot_and_revision(
        tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    target = src / "model.xprt"
    target.write_text(XPRT_V1, encoding="utf-8")
    sidecar = src / "model.mgr"
    sidecar.write_bytes(b"MGR1")
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(tmp_path / "ws-txn"))
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    workspaces.registry().clear()

    workspace = workspaces.register_published_output(
        str(target), source="test")
    try:
        assert workspace is not None
        assert workspace.dependency_hash
        revision = workspaces.revision_for_path(str(target))
        assert revision is not None
        assert revision.dependency_hash == workspace.dependency_hash
        assert workspaces.verified_snapshot_for_path(str(target)) is not None
        assert workspaces.registry().lookup(str(target)) is workspace

        sidecar.write_bytes(b"MGR2")
        assert workspace.dependencies_match() is False
        assert workspace.disk_matches(str(target)) is False
        assert workspaces.verified_snapshot_for_path(str(target)) is None
        assert workspaces.revision_for_path(str(target)) is None
        assert workspaces.registry().lookup(str(target)) is None
        assert workspaces.snapshot_cache().get(
            workspace.content_hash, workspace.revision) is None
    finally:
        workspaces.registry().clear()
