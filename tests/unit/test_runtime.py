"""Исполнение инструментов: COM-поток и журнал вызовов."""

from __future__ import annotations

import json
from concurrent.futures import Future

import pytest
from fastmcp.exceptions import ToolError
from simintech_api import ComCallError

from simintech_mcp.server import mcp

from simintech_mcp import runtime, session

from _support import _FakeBlock, _WireProject, _error, _install_fake_project


def test_com_threaded_uses_single_dedicated_thread():
    """Все COM-вызовы идут через один поток.

    COM-объект привязан к апартаменту создавшего его потока; использование
    из другого потока даёт «Объект не подключен к серверу». Проверено на
    реальном SimInTech.
    """
    from simintech_mcp.runtime import com_threaded

    @com_threaded
    def whoami():
        import threading
        return threading.get_ident()

    assert whoami() == whoami() == whoami()


def test_com_threaded_preflight_runs_outside_com_thread():
    """Preflight не занимает единственный COM-поток.

    Проверка пути (`isdir`/`access`) может быть медленной на сетевом диске;
    в COM-потоке она попала бы под общий 120-с таймаут и заблокировала бы
    остальные инструменты.
    """
    import threading

    seen: list[tuple[str, int]] = []

    def preflight() -> None:
        seen.append(("pre", threading.get_ident()))

    @runtime.com_threaded(preflight=preflight)
    def body() -> str:
        seen.append(("body", threading.get_ident()))
        return "ok"

    assert body() == "ok"
    assert [kind for kind, _ in seen] == ["pre", "body"]
    assert seen[0][1] != seen[1][1]


def test_com_threaded_returns_result_and_wraps_errors():
    """Отказ доставляется как `ToolError` — по нему MCP выставляет `isError`.

    Раньше инструменты сообщали об ошибке строкой «ERROR: …», и клиент,
    доверяющий флагу `isError`, видел 100% успеха.
    """
    from simintech_mcp.runtime import com_threaded

    @com_threaded
    def add(a, b):
        return a + b

    @com_threaded
    def boom():
        raise ValueError("нет проекта")

    @com_threaded
    def prose_error():
        return "ERROR: блока нет"

    @com_threaded
    def ok_message():
        return "всё хорошо"

    assert add(2, 3) == 5
    assert ok_message() == "всё хорошо", "обычный текст не должен стать ошибкой"
    with pytest.raises(ToolError, match="нет проекта"):
        boom()
    with pytest.raises(ToolError, match="блока нет"):
        prose_error()


def test_com_threaded_times_out_instead_of_hanging(monkeypatch):
    """Зависание COM даёт отказ, а не молчаливое подвисание сервера."""
    import time as _time

    monkeypatch.setattr(runtime, "COM_CALL_TIMEOUT", 0.05)
    # Зависший future заносится в память runtime (`_stuck_call`, гейт мгновенного
    # отказа): тест убирает за собой — иначе следующие тесты, идущие, пока
    # `slow` ещё спит, получали бы «COM-поток занят».
    monkeypatch.setattr(runtime, "_stuck_call", None)

    @runtime.com_threaded
    def slow():
        _time.sleep(0.3)
        return "поздно"

    with pytest.raises(ToolError, match="не ответил") as excinfo:
        slow()

    # Рецепт обязан быть исполним: одного перезапуска mmain.exe мало — флаг
    # `connected` не отражает живучесть COM, и повтор без `disconnect`
    # подхватил бы тот же мёртвый прокси.
    text = str(excinfo.value)
    assert "mmain.exe" in text
    assert "disconnect" in text


def test_com_threaded_preserves_signature():
    """functools.wraps сохраняет сигнатуру — иначе FastMCP не увидит аргументы."""
    from simintech_mcp.runtime import com_threaded

    @com_threaded
    def sample(name: str, count: int = 1) -> str:
        return name * count

    import inspect
    assert list(inspect.signature(sample).parameters) == ["name", "count"]


def test_mutating_tool_response_names_the_project():
    """Флаг `mutates_project` добавляет к ответу адрес правки (issue #18).

    Проект — скрытое состояние сессии: между «какой открыт» и «куда внесена
    правка» иначе нет ни одной видимой точки, и импорт уходит не в тот проект
    молча (живой случай 01.10.2026).
    """
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(_WireProject({}, project_id=9),
                        source_path=r"C:\w\Model.prt")
    try:
        @runtime.com_threaded(mutates_project=True)
        def tool() -> str:
            return "Правка сделана"

        assert tool() == ("Правка сделана\n"
                          "Изменения внесены в: «Model.prt» (id=9)\n"
                          "Не сохранено: `save_project` запишет, "
                          "`reload_project` откатит.")
    finally:
        session.set_project(prev_project, source_path=prev_path)


def test_plain_response_gets_no_mutation_note():
    """Инструмент без флага хвоста не получает: «внесены» было бы ложью."""

    @runtime.com_threaded
    def tool() -> str:
        return "Чтение сделано"

    assert tool() == "Чтение сделано"


def test_mutation_note_is_empty_without_project():
    """Без проекта хвост пуст, а не «внесены в None»."""
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(None)
    try:
        @runtime.com_threaded(mutates_project=True)
        def tool() -> str:
            return "ok"

        assert tool() == "ok"
    finally:
        session.set_project(prev_project, source_path=prev_path)


def test_log_event_writes_json_lines(monkeypatch, tmp_path):
    """События журнала — по одной JSON-строке на событие."""

    log = tmp_path / "log.jsonl"
    monkeypatch.setenv(runtime.LOG_ENV, str(log))

    runtime.log_event("проверка", ok=True, n=1)

    lines = log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["event"] == "проверка"
    assert record["ok"] is True
    assert record["n"] == 1
    assert "ts" in record


def test_log_event_is_off_without_env(monkeypatch, tmp_path):
    """Без переменной журнал не пишется — поведение по умолчанию."""

    monkeypatch.delenv(runtime.LOG_ENV, raising=False)
    log = tmp_path / "log.jsonl"

    runtime.log_event("не должно записаться")

    assert not log.exists()


def test_log_event_never_writes_to_stdout(monkeypatch, capsys):
    """Журнал идёт в stderr: в stdout живёт JSON-RPC, его засорять нельзя."""

    monkeypatch.setenv(runtime.LOG_ENV, "stderr")

    runtime.log_event("событие", ok=True)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "событие" in captured.err


def test_log_event_survives_unwritable_path(monkeypatch, tmp_path):
    """Недоступный файл журнала не роняет инструмент."""

    monkeypatch.setenv(runtime.LOG_ENV, str(tmp_path / "нет-каталога" / "l.log"))

    runtime.log_event("без падения", ok=True)      # не должно бросить


@pytest.mark.anyio
async def test_tool_call_is_logged(monkeypatch, tmp_path):
    """Вызов инструмента попадает в журнал с длительностью и исходом."""

    log = tmp_path / "log.jsonl"
    monkeypatch.setenv(runtime.LOG_ENV, str(log))
    _install_fake_project(monkeypatch, {"Gain": _FakeBlock("Усилитель")})

    await mcp.call_tool("set_block_param",
                        {"block": "Gain", "param": "a", "value": "2"})

    records = [json.loads(line)
               for line in log.read_text(encoding="utf-8").splitlines()]
    call = [r for r in records if r.get("tool") == "set_block_param"]
    assert call and call[0]["ok"] is True
    assert "ms" in call[0]
    assert call[0]["args"]["param"] == "a"


@pytest.mark.anyio
async def test_failed_tool_call_is_logged(monkeypatch, tmp_path):
    """Отказ тоже попадает в журнал — иначе причина не видна."""

    log = tmp_path / "log.jsonl"
    monkeypatch.setenv(runtime.LOG_ENV, str(log))
    _install_fake_project(monkeypatch, {})

    await _error("get_block_params", {"block": "Нет"})

    records = [json.loads(line)
               for line in log.read_text(encoding="utf-8").splitlines()]
    failed = [r for r in records
              if r.get("tool") == "get_block_params" and not r.get("ok")]
    assert failed and "не найден" in failed[0]["error"]


def test_log_env_off_values_do_not_switch_logging_on(monkeypatch, tmp_path):
    """Выключающие значения переменной журнала действительно выключают его."""

    monkeypatch.chdir(tmp_path)     # мусорный файл не попадёт в репозиторий
    log = tmp_path / "log.jsonl"

    for value in ("1", "true"):
        log.unlink(missing_ok=True)
        monkeypatch.setenv(runtime.LOG_ENV, str(log))
        runtime.log_event("включено", value=value)
        assert log.exists(), value

    log.unlink()
    for value in ("0", "false", "off", "no"):
        monkeypatch.setenv(runtime.LOG_ENV, value)
        runtime.log_event("выключено")
        assert not log.exists(), value


def test_log_stdout_value_goes_to_stderr(monkeypatch, tmp_path, capsys):
    """`SIMINTECH_MCP_LOG=stdout` — это журнал в stderr, а не файл `stdout`.

    В stdout писать нельзя: там JSON-RPC, и одна строка лога рвёт транспорт.
    """

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(runtime.LOG_ENV, "stdout")

    runtime.log_event("проверка", ok=True)

    captured = capsys.readouterr()
    assert "проверка" in captured.err
    assert captured.out == ""
    assert not (tmp_path / "stdout").exists()


# ─── Зависший COM-вызов: мгновенный отказ и спасательный disconnect ──


def test_stuck_com_call_refuses_fast_and_recovers(monkeypatch):
    """Зависший вызов: следующий отказ — мгновенный, после завершения — снова можно.

    Репорт fdd002 08.10.2026: `add_block` залип на 120 с (mmain мёртв), и
    каждый следующий вызов стоял в очереди и падал по своему таймауту.
    Поток один, поэтому зависший future запоминается и вызовы отказывают
    сразу; когда future завершился — гейт снимается.
    """
    import time as _time

    monkeypatch.setattr(runtime, "COM_CALL_TIMEOUT", 0.05)
    monkeypatch.setattr(runtime, "_stuck_call", None)
    # Проба процессов Windows стоит 0.36-0.45 с и делала «мгновенный»
    # отказ негарантированно медленным; проверяется отсутствие очереди,
    # а не скорость опроса процессов.
    monkeypatch.setattr(runtime, "_mmain_state", lambda: "")

    @runtime.com_threaded
    def slow():
        _time.sleep(0.6)
        return "готово"

    @runtime.com_threaded
    def fast():
        return "ок"

    with pytest.raises(ToolError, match="не ответил"):
        slow()
    started = _time.monotonic()
    with pytest.raises(ToolError, match="COM-поток занят"):
        fast()
    assert _time.monotonic() - started < 0.4, "отказ не мгновенный — очередь"

    _time.sleep(0.7)          # slow() досчитался: future завершён
    assert fast() == "ок"     # гейт снят


def test_rescue_bypasses_stuck_executor(monkeypatch):
    """Спасательный вызов не встаёт в очередь за зависшим COM.

    Находка ревью 19.11.2026: rescue шёл в тот же единственный поток и при
    незавершившемся вызове ждал бы вечно. Теперь снимается без COM: сессия
    сбрасывается, свой процесс снимается по PID (здесь клиента нет).
    """
    import time as _time

    monkeypatch.setattr(runtime, "COM_CALL_TIMEOUT", 0.05)
    monkeypatch.setattr(runtime, "_stuck_call", None)
    monkeypatch.setattr(runtime, "_mmain_state", lambda: "")

    @runtime.com_threaded
    def slow():
        _time.sleep(0.5)
        return "готово"

    @runtime.com_threaded(rescue=True)
    def rescue():
        raise AssertionError("спасательный путь не должен идти в COM-поток")

    with pytest.raises(ToolError, match="не ответил"):
        slow()
    started = _time.monotonic()
    text = rescue()
    assert _time.monotonic() - started < 0.3, "спасательный путь ждал очередь"
    assert "без COM" in text
    assert runtime._stuck_call is None


def test_rescue_keeps_lock_held_by_stuck_thread(monkeypatch):
    """Замок зависшего COM-потока спасательный путь не отпускает.

    Windows отпускает мьютекс только из потока-владельца, поэтому сброс
    сессии идёт с `release_lock=False`, а ответ называет оставшийся замок,
    а не выдаёт сброс за освобождение.
    """
    from simintech_mcp import com_mutex, session as _session

    monkeypatch.setattr(runtime, "_stuck_call", object())
    monkeypatch.setattr(_session, "current_client", lambda: None)
    calls = []
    monkeypatch.setattr(_session, "reset_session",
                        lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(com_mutex, "held_by_other_thread", lambda: True)

    text = runtime._force_rescue()

    assert calls == [{"release_lock": False}]
    assert "Замок COM-сессии остаётся" in text
    assert "файл владельца называет PID" in text


def test_rescue_fails_closed_on_reused_pid(monkeypatch):
    from types import SimpleNamespace

    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = SimpleNamespace(
            pid=4242, created_at=10.0, executable="C:\\SimInTech\\mmain.exe")

    calls = []
    monkeypatch.setattr(runtime, "_stuck_call", object())
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda pid, created_at, executable, **kwargs: (
            calls.append((pid, created_at, executable, kwargs)) or False))
    reset_calls = []
    monkeypatch.setattr(
        session, "reset_session",
        lambda **kwargs: reset_calls.append(kwargs))

    text = runtime._force_rescue()

    assert calls and calls[0][0] == 4242
    assert calls[0][1] == 10.0
    assert calls[0][2] == "C:\\SimInTech\\mmain.exe"
    assert "Процесс PID 4242 снят." not in text
    assert "не снят" in text
    assert "переиспользован" in text
    assert reset_calls == [{"release_lock": False}]


def test_rescue_path_only_identity_does_not_terminate(monkeypatch):
    from types import SimpleNamespace

    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = SimpleNamespace(
            pid=4242, created_at=None,
            executable="C:\\SimInTech\\mmain.exe")

    calls = []
    monkeypatch.setattr(runtime, "_stuck_call", object())
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda *args, **kwargs: calls.append(args) or True)
    monkeypatch.setattr(session, "reset_session", lambda **kwargs: None)

    text = runtime._force_rescue()

    assert calls == []
    assert "идентичность процесса не подтверждена" in text
    assert "чужой процесс не трогается" in text


def test_rescue_malformed_identity_does_not_terminate(monkeypatch):
    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = ("not-a-number", "C:\\SimInTech\\mmain.exe")

    calls = []
    monkeypatch.setattr(runtime, "_stuck_call", object())
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda *args, **kwargs: calls.append(args) or True)
    monkeypatch.setattr(session, "reset_session", lambda **kwargs: None)

    text = runtime._force_rescue()

    assert calls == []
    assert "идентичность процесса не подтверждена" in text


def test_rescue_releases_stuck_client_when_future_finishes(monkeypatch):
    from types import SimpleNamespace

    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    cleaned = []

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = SimpleNamespace(
            pid=4242, created_at=10.0,
            executable="C:\\SimInTech\\mmain.exe")

        def shutdown(self):
            cleaned.append("shutdown")

    future = Future()
    monkeypatch.setattr(
        runtime, "_stuck_call",
        runtime._StuckCall(tool="tool", at=0.0, future=future))
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda *args, **kwargs: True)
    monkeypatch.setattr(session, "reset_session", lambda **kwargs: None)

    text = runtime._force_rescue()

    assert "Процесс PID 4242 снят." in text
    assert cleaned == []
    future.set_result(None)
    from time import monotonic, sleep
    deadline = monotonic() + 2.0
    while not cleaned and monotonic() < deadline:
        sleep(0.01)
    assert cleaned == ["shutdown"]


def test_rescue_releases_already_done_client_in_com_thread(monkeypatch):
    """Снятие mmain успело завершить future до привязки callback.

    Тогда `add_done_callback` выполняется в спасательном потоке, а не в
    COM-потоке. Освобождение аренды обязано уйти задачей в COM-поток,
    иначе мьютекс остаётся за мёртвым процессом и сервер завершается с
    Connection closed до ручного реконнекта.
    """
    from types import SimpleNamespace

    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    cleaned = []

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = SimpleNamespace(
            pid=4242, created_at=10.0,
            executable="C:\\SimInTech\\mmain.exe")

        def shutdown(self):
            import threading
            cleaned.append(threading.current_thread().name)

    future = Future()
    future.set_result(None)
    monkeypatch.setattr(
        runtime, "_stuck_call",
        runtime._StuckCall(tool="tool", at=0.0, future=future))
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda *args, **kwargs: True)
    monkeypatch.setattr(session, "reset_session", lambda **kwargs: None)

    text = runtime._force_rescue()

    assert "Процесс PID 4242 снят." in text
    from time import monotonic, sleep
    deadline = monotonic() + 2.0
    while not cleaned and monotonic() < deadline:
        sleep(0.01)
    assert len(cleaned) == 1
    assert cleaned[0].startswith("simintech-com")


def test_rescue_without_process_identity_does_not_terminate(monkeypatch):
    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = None

    calls = []
    monkeypatch.setattr(runtime, "_stuck_call", object())
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda *args, **kwargs: calls.append(args) or True)
    monkeypatch.setattr(session, "reset_session", lambda **kwargs: None)

    text = runtime._force_rescue()

    assert calls == []
    assert "идентичность процесса не подтверждена" in text
    assert "чужой процесс не трогается" in text


def test_rescue_tool_runs_normally_without_stuck_call(monkeypatch):
    """Без зависания спасательный инструмент идёт обычным путём.

    Спасательный путь без COM включается только при зависшем вызове;
    в здоровой сессии `disconnect` работает как раньше.
    """
    monkeypatch.setattr(runtime, "_stuck_call", None)

    @runtime.com_threaded(rescue=True)
    def rescue():
        return "ок"

    assert rescue() == "ок"


def test_disconnect_is_marked_rescue():
    """`disconnect` помечен спасательным (`RESCUE_MARK`) — контракт потока."""
    from simintech_mcp.tools.project import disconnect

    assert getattr(disconnect, runtime.RESCUE_MARK, False), (
        "disconnect без пометки rescue отсекался бы мгновенным отказом, "
        "и зависшая сессия осталась бы без сброса")


def test_workflow_tool_runs_without_taking_com_executor(monkeypatch):
    """Workflow не занимает COM-поток: иначе он ждал бы сам себя."""
    @runtime.workflow_tool
    def workflow():
        return "ok"

    def boom(*args, **kwargs):
        raise AssertionError("workflow занял COM-поток")

    monkeypatch.setattr(runtime._COM_EXECUTOR, "submit", boom)

    assert workflow() == "ok"
    assert getattr(workflow, runtime.WORKFLOW_MARK, False) is True


def test_workflow_tool_converts_error_to_tool_error():
    """Отказ workflow приходит исключением, а не текстом."""
    @runtime.workflow_tool
    def workflow():
        raise ValueError("bad")

    with pytest.raises(ToolError, match="ValueError"):
        workflow()


def test_diagnose_error_names_session_loss():
    """Потеря COM-сессии называет действие, а не только причину."""
    hint = runtime.diagnose_error(
        RuntimeError("Объект не подключен к серверу"))

    assert "disconnect" in hint
    assert "doctor" in hint


# ─── Фатальный сбой: сессия небезопасна ─────────────────────────


def test_com_threaded_refuses_after_fatal_com():
    """После AV COM-инструменты сразу отказывают, а не падают по одному."""
    calls = []

    @runtime.com_threaded
    def tool():
        calls.append("ran")
        return "ok"

    session.mark_com_degraded("CloseProject: E_UNEXPECTED")
    try:
        with pytest.raises(ToolError) as excinfo:
            tool()

        text = str(excinfo.value)
        assert "небезопасна" in text
        assert "disconnect" in text
        assert calls == [], "COM-тело не должно выполняться после AV"
    finally:
        session.clear_com_degraded()


def test_rescue_tool_runs_after_fatal_com():
    """disconnect остаётся исполнимым: иначе сессию не сбросить."""

    @runtime.com_threaded(rescue=True)
    def rescue():
        return "ok"

    session.mark_com_degraded("CloseProject: E_UNEXPECTED")
    try:
        assert rescue() == "ok"
    finally:
        session.clear_com_degraded()


def test_com_threaded_marks_session_degraded_on_fatal_com():
    """Фатальный COM-сбой сам помечает сессию небезопасной."""

    @runtime.com_threaded
    def tool():
        raise ComCallError("CloseProject", hr=-2147418113,
                           message="Разрушительный сбой")

    session.clear_com_degraded()
    try:
        with pytest.raises(ToolError):
            tool()
        assert session.com_degraded() is not None
    finally:
        session.clear_com_degraded()


def test_shutdown_server_releases_on_com_thread_and_exits(monkeypatch):
    """Замок отпускается на COM-потоке, затем процесс завершается."""
    calls = []
    released = []

    class FakeClient:
        def shutdown(self):
            calls.append("client_shutdown")

    class FakeExecutor:
        def submit(self, fn):
            fn()
            future = Future()
            future.set_result(None)
            return future

        def shutdown(self, wait=True, cancel_futures=False):
            calls.append(("shutdown", wait, cancel_futures))

    monkeypatch.setattr(runtime, "_COM_EXECUTOR", FakeExecutor())
    monkeypatch.setattr(runtime, "_exit_process",
                        lambda code: calls.append(("exit", code)))
    monkeypatch.setattr(session, "current_client", lambda: FakeClient())
    monkeypatch.setattr(
        session, "clear_client",
        lambda *, release_lock=True: released.append(release_lock))

    runtime.shutdown_server()

    assert released == [False]
    assert "client_shutdown" in calls
    assert ("shutdown", False, True) in calls
    assert ("exit", 0) in calls


def test_shutdown_server_exits_when_release_hangs(monkeypatch):
    """Зависший COM-поток не оставляет процесс жить без замка."""

    class FakeExecutor:
        def __init__(self):
            self.shutdown_args = None

        def submit(self, fn):
            return Future()  # никогда не завершится

        def shutdown(self, wait=True, cancel_futures=False):
            self.shutdown_args = (wait, cancel_futures)

    executor = FakeExecutor()
    exits = []
    monkeypatch.setattr(runtime, "_COM_EXECUTOR", executor)
    monkeypatch.setattr(runtime, "SHUTDOWN_TIMEOUT", 0.01)
    monkeypatch.setattr(runtime, "_exit_process", exits.append)
    monkeypatch.setattr(session, "current_client", lambda: object())

    runtime.shutdown_server()

    assert exits == [0]
    assert executor.shutdown_args == (False, True)


def test_release_session_on_com_thread_clears_client(monkeypatch):
    released = []
    calls = []

    class FakeClient:
        def shutdown(self):
            calls.append("shutdown")

    monkeypatch.setattr(session, "current_client", lambda: FakeClient())
    monkeypatch.setattr(
        session, "clear_client",
        lambda *, release_lock=True: released.append(release_lock))
    runtime._release_session_on_com_thread()
    assert calls == ["shutdown"]
    assert released == [False]


def test_main_shuts_down_after_transport(monkeypatch):
    from simintech_mcp import server as server_module

    calls = []

    class FakeMCP:
        def run(self, **kwargs):
            calls.append(("run", kwargs))

    monkeypatch.setattr(server_module.stdio, "isolate_stdout", lambda: None)
    monkeypatch.setattr(server_module, "mcp", FakeMCP())
    monkeypatch.setattr(server_module.runtime, "shutdown_server",
                        lambda: calls.append(("shutdown",)))

    server_module.main()

    assert calls == [("run", {"transport": "stdio"}), ("shutdown",)]


def test_main_shuts_down_if_transport_raises(monkeypatch):
    from simintech_mcp import server as server_module

    calls = []

    class BrokenMCP:
        def run(self, **kwargs):
            raise RuntimeError("транспорт упал")

    monkeypatch.setattr(server_module.stdio, "isolate_stdout", lambda: None)
    monkeypatch.setattr(server_module, "mcp", BrokenMCP())
    monkeypatch.setattr(server_module.runtime, "shutdown_server",
                        lambda: calls.append(("shutdown",)))

    with pytest.raises(RuntimeError):
        server_module.main()

    assert calls == [("shutdown",)]


def test_com_timeout_env_is_configurable_and_validated(monkeypatch):
    import time as _time

    @runtime.com_threaded
    def slow():
        _time.sleep(0.3)
        return "поздно"

    @runtime.com_threaded
    def fast():
        return "ok"

    monkeypatch.setenv(runtime.COM_TIMEOUT_ENV, "0.05")
    with pytest.raises(ToolError, match="0.05"):
        slow()
    monkeypatch.setenv(runtime.COM_TIMEOUT_ENV, "not-a-number")
    with pytest.raises(ToolError, match="положительное"):
        fast()
    monkeypatch.setenv(runtime.COM_TIMEOUT_ENV, "-1")
    with pytest.raises(ToolError, match="положительное"):
        fast()


def test_parallel_com_call_refused_while_thread_busy(monkeypatch):
    import threading
    import time as _time

    monkeypatch.setenv(runtime.COM_TIMEOUT_ENV, "5")

    @runtime.com_threaded
    def slow():
        _time.sleep(0.3)
        return "готово"

    @runtime.com_threaded
    def fast():
        return "быстро"

    result = []

    def run_slow():
        result.append(slow())

    thread = threading.Thread(target=run_slow)
    thread.start()
    _time.sleep(0.05)
    started = _time.monotonic()
    with pytest.raises(ToolError, match="параллельные COM-вызовы запрещены"):
        fast()
    assert _time.monotonic() - started < 0.2
    thread.join(timeout=2.0)
    assert result == ["готово"]
    assert fast() == "быстро"


def test_timeout_auto_rescues_owned_session(monkeypatch):
    import time as _time
    from types import SimpleNamespace

    from simintech_api import SessionOwnership
    from simintech_api.utils import processes as processes_mod

    monkeypatch.setenv(runtime.COM_TIMEOUT_ENV, "0.05")
    monkeypatch.setattr(runtime, "_mmain_state", lambda: "")
    killed = []
    reset = []
    shutdowns = []

    class _Client:
        ownership = SessionOwnership.OWNED
        session_pid = 4242
        session_identity = SimpleNamespace(
            pid=4242, created_at=10.0,
            executable="C:\\SimInTech\\mmain.exe")

        def shutdown(self):
            shutdowns.append("shutdown")

    monkeypatch.setattr(runtime, "_stuck_call", None)
    monkeypatch.setattr(session, "current_client", lambda: _Client())
    monkeypatch.setattr(
        processes_mod, "terminate_owned_process",
        lambda *args, **kwargs: killed.append(args) or True)
    monkeypatch.setattr(
        session, "reset_session",
        lambda **kwargs: reset.append(kwargs))

    @runtime.com_threaded
    def slow():
        _time.sleep(0.3)
        return "поздно"

    with pytest.raises(ToolError, match="Автовосстановление") as excinfo:
        slow()
    assert "Процесс PID 4242 снят" in str(excinfo.value)
    assert killed and killed[0][0] == 4242
    assert reset == [{"release_lock": False}]
    _time.sleep(0.4)
    assert shutdowns == ["shutdown"]


def test_stdio_watchdog_loop_calls_close_once():
    import threading

    stop_event = threading.Event()
    calls = []
    answers = iter([False, True])

    def peek():
        return next(answers, True)

    thread = threading.Thread(
        target=runtime._watchdog_loop,
        args=(peek, lambda: calls.append("closed"), stop_event, 0.01))
    thread.start()
    thread.join(timeout=2.0)
    stop_event.set()
    assert not thread.is_alive()
    assert calls == ["closed"]


def test_main_starts_and_stops_stdio_watchdog(monkeypatch):
    from simintech_mcp import server as server_module

    stops = []

    class _Stop:
        def set(self):
            stops.append("set")

    monkeypatch.setattr(server_module.stdio, "isolate_stdout", lambda: None)
    monkeypatch.setattr(
        server_module.runtime, "start_stdio_watchdog", lambda: _Stop())
    monkeypatch.setattr(server_module.runtime, "shutdown_server",
                        lambda: stops.append("shutdown"))
    monkeypatch.setattr(server_module, "mcp", type(
        "_MCP", (), {"run": lambda self, **kwargs: stops.append("run")})())

    server_module.main()

    assert stops == ["run", "set", "shutdown"]


def test_schedule_rescue_exit_only_when_really_stuck(monkeypatch):
    import time as _time

    from simintech_mcp import profile_diag

    monkeypatch.setattr(runtime, "_rescue_exit_enabled", True)
    monkeypatch.setattr(runtime, "_rescue_exit_scheduled", False)
    monkeypatch.setattr(runtime, "RESCUE_EXIT_GRACE", 0.01)
    exits = []
    cleaned = []
    monkeypatch.setattr(runtime, "_exit_process", exits.append)
    monkeypatch.setattr(
        runtime, "_cleanup_own_profile_files",
        lambda: cleaned.append(True))

    future = Future()
    runtime._schedule_rescue_exit(future)
    deadline = _time.monotonic() + 2.0
    while not exits and _time.monotonic() < deadline:
        _time.sleep(0.01)
    assert exits == [0]
    assert cleaned == [True]

    exits.clear()
    cleaned.clear()
    monkeypatch.setattr(runtime, "_rescue_exit_scheduled", False)
    monkeypatch.setattr(
        profile_diag, "lock_diagnostics",
        lambda: {"owner_pid": 99999, "mutex_held": False,
                 "owner_file_exists": False, "state_file_exists": False})
    done = Future()
    done.set_result(None)
    runtime._schedule_rescue_exit(done)
    _time.sleep(0.05)
    assert exits == []
    assert cleaned == []
    assert runtime._rescue_exit_scheduled is False
