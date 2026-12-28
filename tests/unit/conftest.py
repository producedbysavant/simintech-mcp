"""Настройка тестов до импорта проверяемого пакета.

Путь к корню репозитория добавляется здесь, а не в каждом тест-модуле: pytest
импортирует `conftest.py` раньше, чем собирает модули, поэтому к моменту
`import simintech_mcp` путь уже на месте. Без этого пакет брался бы из
editable-установки, то есть из другого чекаута, и тесты проверяли бы не тот код.

Туда же добавляется `scripts/`: `check_pins.py` — инструмент сборки, а не часть
пакета, но его проверяет `test_check_pins.py`.
"""

import os
import sys

import pytest


class _InMemoryMutexBackend:
    """Тестовый бэкенд аренды профиля: без Win32-мьютекса и чужих процессов."""

    def __init__(self) -> None:
        self.owner = None
        self.waits = 0
        self.releases = 0

    def supported(self) -> bool:
        return True

    def create(self, name: str):
        del name
        return 1

    def wait(self, handle: int, timeout_ms: int) -> int:
        del handle, timeout_ms
        self.waits += 1
        if self.owner is not None:
            return 0x102
        self.owner = 1
        return 0x0

    def release(self, handle: int) -> bool:
        del handle
        self.releases += 1
        self.owner = None
        return True

    def close(self, handle: int) -> None:
        del handle


_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))


@pytest.fixture(autouse=True)
def _clear_experiment_ledger():
    """Ledger живёт в процессе: каждый тест начинает с пустого состояния."""
    from simintech_mcp import experiment_ledger

    experiment_ledger.clear()
    yield
    experiment_ledger.clear()


@pytest.fixture(autouse=True)
def _clear_session_file_stamps():
    """Отпечатки файлов проекта: состояние процесса, каждый тест с чистого."""
    from simintech_mcp import session

    previous = session._project_stamp
    session._known_stamps.clear()
    yield
    session._known_stamps.clear()
    session._project_stamp = previous


@pytest.fixture(autouse=True)
def _isolate_cli_headless(tmp_path, tmp_path_factory, monkeypatch):
    """CLI/headless операции тестов не трогают общие каталоги и мьютекс."""
    txn_root = tmp_path_factory.mktemp("txn")
    artifacts_root = tmp_path_factory.mktemp("artifacts")
    monkeypatch.setenv("SIMINTECH_TXN_ROOT", str(txn_root))
    monkeypatch.setenv("SIMINTECH_ARTIFACTS_DIR", str(artifacts_root))
    from simintech_mcp import cli_engine
    from simintech_mcp.execution import workspaces
    from simintech_api.headless import profile as profile_mod

    previous_overrides = dict(cli_engine._CONFIG_OVERRIDES)
    cli_engine._CONFIG_OVERRIDES.update({
        "mutex_backend": _InMemoryMutexBackend(),
        "profile_owner_file": str(tmp_path / "profile.owner"),
        "profile_state_file": str(tmp_path / "profile.state.json"),
        # В unit-тестах не опрашиваем реальные процессы системы: внешние
        # сканеры (wmic/tasklist/powershell) зависят от машины и запрещены
        # сторожами subprocess в тестах политики.
        "process_lister": lambda: (),
    })
    previous_owner = profile_mod._process_owner
    profile_mod._process_owner = None
    workspaces.registry().clear()
    yield
    workspaces.registry().clear()
    profile_mod._process_owner = previous_owner
    cli_engine._CONFIG_OVERRIDES.clear()
    cli_engine._CONFIG_OVERRIDES.update(previous_overrides)


@pytest.fixture(autouse=True)
def _disable_rescue_process_exit(monkeypatch, tmp_path):
    """Фоновый выход сервера после rescue не должен завершать pytest."""
    from simintech_mcp import profile_diag, runtime
    from simintech_api.headless import profile as profile_mod

    monkeypatch.setattr(runtime, "_rescue_exit_enabled", False)
    monkeypatch.setattr(runtime, "_rescue_exit_scheduled", False)
    # Диагностика замка в тестах не должна читать или удалять реальные
    # %TEMP%-файлы работающего сервера.
    lock_root = tmp_path / "profile-lock"
    monkeypatch.setattr(
        profile_mod, "OWNER_FILE", str(lock_root.with_suffix(".owner")))
    monkeypatch.setattr(
        profile_mod, "STATE_FILE", str(lock_root.with_suffix(".state.json")))
    monkeypatch.setattr(profile_diag, "_probe_mutex", lambda: False)
    monkeypatch.setattr(profile_diag, "_pid_alive", lambda pid: None)
    yield
    active = runtime._active_call
    if active is not None:
        try:
            active.future.result(timeout=2.0)
        except Exception:                                  # noqa: BLE001
            pass
    runtime._active_call = None
    runtime._stuck_call = None
