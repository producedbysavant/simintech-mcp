"""Первый сквозной сценарий чтения и расчёта без COM (имитация headless).

Что проверено имитацией (fake headless process + fake mutex backend):
P01 (нет скрытого COM/реального процесса), P02 (единая аренда профиля и
очистка по правилам библиотеки), P03 (изолированная копия, неизменный
источник и атомарная публикация), P05 (снимок .xprt, Model IR, манифест,
запросы и кэш ревизии), P09 (проверка строк и времени результата расчёта).

Живые Windows-пробы P03-P05/P09/P12 с настоящим mmain.exe не выполнялись:
конвертация вендорского .prt, реальный Job Object, расчёт и живой COM
остаются unverified до стендовых прогонов.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from simintech_api.headless import WorkspacePolicy

from simintech_mcp import cli_engine, execution, runtime, session
from simintech_mcp.server import mcp

from _support import _text


MODEL_XPRT = """<Header><project><page>
  <object>
    <name>`K`</name>
    <class_name>`Константа`</class_name>
    <obj_type>`100`</obj_type>
    <ports><port><name>`y`</name><mode>`1`</mode></port></ports>
  </object>
  <object>
    <name>`G`</name>
    <class_name>`Временной график`</class_name>
    <obj_type>`106`</obj_type>
    <ports><port><name>`u`</name><mode>`0`</mode></port></ports>
  </object>
</page></project></Header>"""


def _binary_prt():
    import zlib

    header = bytearray(135)
    header[0:4] = (135).to_bytes(4, "little")
    header[6] = 1
    header[7] = 1
    header[8] = 0
    return zlib.compress(
        bytes(header) + b"<Header><project><page/></project></Header>", 9)


class _FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.native_handle = None
        self.stdout = io.BytesIO(b"ok\n")
        self.stderr = io.BytesIO(b"")
        self._returncode = 0

    def poll(self):
        return self._returncode

    def terminate_suspended(self):
        self._returncode = 1

    def close(self):
        for stream in (self.stdout, self.stderr):
            try:
                stream.close()
            except Exception:                                  # noqa: BLE001
                pass


class _FakeFactory:
    """Фейковый headless-процесс: пишет валидный .xprt и результат расчёта."""

    def __init__(self) -> None:
        self.calls = []

    def spawn(self, request, *, suspended):
        del suspended
        argv = list(request.argv)
        self.calls.append(argv)
        if "/saveas" in argv:
            staged = Path(argv[argv.index("/saveas") + 1])
            assert staged.suffix.lower() == ".xprt"
            time.sleep(0.01)
            staged.write_text(MODEL_XPRT, encoding="utf-8")
        elif "/start" in argv:
            cwd = Path(request.cwd)
            time.sleep(0.01)
            (cwd / "out.txt").write_text(
                "t=0 y=1\nt=10 y=2\n", encoding="utf-8")
        return _FakeProcess(999_000 + len(self.calls))


@pytest.mark.anyio
async def test_first_read_and_run_scenario_without_com(tmp_path, monkeypatch):
    backend_env = execution.BACKEND_ENV
    monkeypatch.setenv(backend_env, "cli")
    results = tmp_path / "results"
    results.mkdir()
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(results))
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(tmp_path / "txn"))
    monkeypatch.setenv("SIMINTECH_CLI_ROOTS", str(tmp_path))
    workspace_policy = WorkspacePolicy(txn_root=str(tmp_path / "txn"))
    monkeypatch.setitem(cli_engine._CONFIG_OVERRIDES, "workspace_policy",
                        workspace_policy)

    violations = []
    counts = {"COMClient.connect": 0, "COMClient.__init__": 0,
              "ScriptBridge.__init__": 0, "executor.submit": 0,
              "subprocess.Popen": 0, "subprocess.run": 0, "os.system": 0,
              "ensure_client": 0, "ensure_project": 0, "ensure_pack": 0}

    def zero(target, attr, label):
        def boom(*args, **kwargs):
            counts[label] = counts.get(label, 0) + 1
            violations.append(label)
            raise AssertionError(f"запрещённый вызов: {label}")
        monkeypatch.setattr(target, attr, boom)

    import simintech_api

    zero(simintech_api.COMClient, "connect", "COMClient.connect")
    zero(simintech_api.COMClient, "__init__", "COMClient.__init__")
    zero(simintech_api.ScriptBridge, "__init__", "ScriptBridge.__init__")
    zero(runtime._COM_EXECUTOR, "submit", "executor.submit")
    zero(subprocess, "Popen", "subprocess.Popen")
    zero(subprocess, "run", "subprocess.run")
    zero(os, "system", "os.system")
    zero(session, "ensure_client", "ensure_client")
    zero(session, "ensure_project", "ensure_project")
    zero(session, "ensure_pack", "ensure_pack")

    factory = _FakeFactory()
    monkeypatch.setitem(cli_engine._CONFIG_OVERRIDES, "process_factory",
                        factory)
    monkeypatch.setitem(cli_engine._CONFIG_OVERRIDES, "platform", "linux")

    src = tmp_path / "src"
    src.mkdir()
    project = src / "model.prt"
    project.write_bytes(_binary_prt())
    (src / "model.mgr").write_bytes(b"MGR-ORIGINAL")
    source_hash = hashlib.sha256(project.read_bytes()).hexdigest()
    sidecar_hash = hashlib.sha256((src / "model.mgr").read_bytes()).hexdigest()

    # 1. Пассивная диагностика без COM и без запуска процесса.
    doctor_text = _text(await mcp.call_tool("doctor", {"connect": False}))
    assert "[OK] mode: cli" in doctor_text
    assert "проверка подключения пропущена" in doctor_text
    assert factory.calls == []

    # 2. Конвертация .prt -> .xprt на изолированной копии.
    convert_text = _text(await mcp.call_tool(
        "convert_project", {"project_path": str(project)}))
    converted = results / "model.xprt"
    assert converted.is_file()
    assert str(converted) in convert_text
    assert "verified" in convert_text
    assert len(factory.calls) == 1
    saveas_argv = factory.calls[0]
    assert saveas_argv[saveas_argv.index("/saveas") + 1] != str(converted)
    assert saveas_argv[2] != str(project)
    assert hashlib.sha256(project.read_bytes()).hexdigest() == source_hash
    assert hashlib.sha256(
        (src / "model.mgr").read_bytes()).hexdigest() == sidecar_hash

    # 3. Чтение снимка через Model IR без COM; повторное чтение кэшировано.
    loaded_text = _text(await mcp.call_tool(
        "load_model", {"path": str(converted)}))
    loaded = json.loads(loaded_text)
    assert loaded["counts"]["objects"] == 2
    assert "live=unverified" in loaded_text
    assert "рабочей ревизией" in loaded_text
    assert len(factory.calls) == 1, "load_model не должен запускать процесс"

    manifest_text = _text(await mcp.call_tool(
        "get_model_manifest",
        {"model_ref": loaded["model_ref"], "budget_tokens": 2000}))
    assert "# Model IR" in manifest_text
    query_text = _text(await mcp.call_tool(
        "query_model",
        {"model_ref": loaded["model_ref"], "query": "inspect_node",
         "arguments": {"node": "main::K"}}))
    inspection = json.loads(query_text)
    assert inspection["items"][0]["address"] == "main::K"
    assert len(factory.calls) == 1

    # 4. Расчёт через CLI с проверкой сохранённых строк результата.
    run_text = _text(await mcp.call_tool("run_project_file", {
        "project_path": str(project),
        "output_paths": ["out.txt"],
        "expected_lines": ["t=0 y=1", "t=10 y=2"],
    }))
    assert "verified" in run_text
    assert "результат подтвержден" in run_text
    assert len(factory.calls) == 2
    assert hashlib.sha256(project.read_bytes()).hexdigest() == source_hash
    output_line = next(
        line for line in run_text.splitlines()
        if line.startswith("Файлы артефактов:"))
    artifact_paths = [
        item.strip() for item in output_line.split(":", 1)[1].split(", ")
    ]
    run_output = next(
        Path(item) for item in artifact_paths
        if Path(item).name == "out.txt")
    assert run_output.is_file()
    assert run_output.is_relative_to(results)

    # 5. Чтение результата тем же файловым слоем.
    read_text = _text(await mcp.call_tool(
        "read_output_file", {"path": str(run_output)}))
    assert "строк 2" in read_text
    assert "t=0 y=1" in read_text
    assert "t=10 y=2" in read_text

    # 6. Свидетельство эксперимента и согласованность хешей/ревизий.
    record_text = _text(await mcp.call_tool("record_experiment", {
        "model_ref": loaded["model_ref"],
        "goal": "проверить сценарий без COM",
        "scenario": {
            "changed": "main::G:0", "from": 10.0, "to": 10.0, "at": 0.0,
        },
        "run": {
            "step": 1.0, "to_time": 10.0, "baseline": "headless-cli",
        },
        "observation": {
            "target": "main::K:0", "changed": True, "first_change_at": 0.0,
        },
    }))
    recorded = json.loads(record_text)
    assert recorded["recorded"] is True
    assert recorded["experiment"]["content_hash"] == loaded["content_hash"]
    assert recorded["experiment"]["structure_hash"] == loaded["model_hash"]

    again = json.loads(_text(await mcp.call_tool(
        "load_model", {"path": str(converted)})))
    assert again["content_hash"] == loaded["content_hash"]
    assert len(factory.calls) == 2, "повторный load_model не запускает процесс"

    from simintech_mcp.execution import workspaces

    revision = workspaces.revision_for_path(str(converted))
    assert revision is not None
    assert revision.content_hash == hashlib.sha256(
        converted.read_bytes()).hexdigest()
    status_text = _text(await mcp.call_tool("status", {}))
    assert "Рабочая ревизия" in status_text
    assert "live=unverified" in status_text
    assert revision.revision in status_text
    doctor_after = _text(await mcp.call_tool("doctor", {"connect": False}))
    assert "[OK] workspace" in doctor_after
    assert "live=unverified" in doctor_after

    # Ноль попыток COM/реального процесса/executor-пула.
    assert violations == []
    assert all(value == 0 for value in counts.values()), counts
    assert len(factory.calls) == 2
    assert hashlib.sha256(
        (src / "model.mgr").read_bytes()).hexdigest() == sidecar_hash
    assert not session.profile_lock_held()
    assert not any(
        threading.current_thread().name.startswith("simintech-com")
        for _ in (0,))
