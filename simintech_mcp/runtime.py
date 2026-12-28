"""Исполнение инструментов: COM-поток, контракт отказа, журнал вызовов.

Три вещи, которые обязан разделять каждый инструмент:

* **COM привязан к потоку.** Все обращения к COM идут через один выделенный
  поток (`_COM_EXECUTOR`, `max_workers=1`): FastMCP выполняет синхронные
  инструменты в пуле и чередует потоки, а чужой поток даёт
  `CO_E_OBJNOTCONNECTED`. Параллелить COM нельзя — `max_workers=1` здесь не
  запас, а условие работоспособности.
* **Отказ приходит как `isError`, а не текстом.** `_call_guarded` превращает и
  исключение, и строку `"ERROR: …"` в `ToolError`: только по исключению MCP
  выставляет `isError`. Инструмент, вернувший отказ текстом, выглядит для
  клиента успехом.
* **Журнал — только в stderr или файл.** stdout занят JSON-RPC, и одна строка
  лога рвёт транспорт.
"""

from __future__ import annotations

import functools
import json
import math
import os
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from types import FunctionType
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple, cast

from fastmcp.exceptions import ToolError

from . import execution


# ─── Поток для COM ────────────────────────────────────────────────

# COM-объект привязан к апартаменту создавшего его потока. Использование его
# из другого потока даёт «Объект не подключен к серверу» (CO_E_OBJNOTCONNECTED),
# а то и зависание. FastMCP выполняет синхронные инструменты в пуле потоков и
# чередует их, поэтому все обращения к COM идут через ОДИН выделенный поток:
# клиент и проект создаются и используются в нём же.
_COM_EXECUTOR = ThreadPoolExecutor(max_workers=1,
                                   thread_name_prefix="simintech-com")

#: Сколько ждать освобождения замка на COM-потоке при выходе сервера.
#: Больше суммы grace/kill-ожиданий библиотечного shutdown (5 + 2 с):
#: иначе исправный shutdown не успевал бы снять аренду и файлы владельца,
#: а os._exit оставлял бы в Temp диагностику активного мёртвого PID.
SHUTDOWN_TIMEOUT = 8.0

#: Точка выхода процесса: подменяется в тестах, чтобы не убить pytest.
_exit_process = os._exit


def _release_session_on_com_thread() -> None:
    """Освободить замок COM-сессии из потока-владельца.

    Мьютекс Windows отпускается только владеющим потоком, а владелец:
    единственный поток `_COM_EXECUTOR`. При живой OWNED-сессии выполняется
    библиотечный `shutdown()`: он завершает свой процесс по идентичности и
    отпускает аренду профиля только после подтверждённой очистки. Простое
    забывание клиента оставляло аренду и state/owner-файлы после os._exit,
    и следующий сервер видел занятый профиль или устаревшую диагностику.
    """
    try:
        from . import session
        client = session.current_client()
        if client is None:
            session.clear_client(release_lock=False)
            return
        shutdown = getattr(client, "shutdown", None)
        if callable(shutdown):
            try:
                shutdown()
            except Exception:                              # noqa: BLE001
                pass
        session.clear_client(release_lock=False)
    except Exception:                                      # noqa: BLE001
        pass


def _com_session_active() -> bool:
    """Есть ли живая COM-сессия или взятый замок, требующие освобождения.

    Пассивный выход не трогает COM-пул: если сессия и замок не создавались
    (строгий режим, только файловые и пассивные инструменты), задание в
    `_COM_EXECUTOR` не отправляется.
    """
    try:
        from . import session as _session
        current_client: Any = cast(Any, _session.current_client())  # pyright: ignore
        current_project: Any = cast(Any, _session.current_project())  # pyright: ignore
        current_pack: Any = cast(Any, _session.current_pack())  # pyright: ignore
        if (current_client is not None
                or current_project is not None
                or current_pack is not None):
            return True
    except Exception:                                         # noqa: BLE001
        pass
    try:
        from . import session as _session_lock
        if _session_lock.profile_lock_held():
            return True
    except Exception:                                         # noqa: BLE001
        pass
    try:
        from . import com_mutex
        if com_mutex.is_held():
            return True
    except Exception:                                         # noqa: BLE001
        pass
    return False


def shutdown_server() -> None:
    """Освободить замок и завершить процесс после закрытия транспорта.

    Без этого непустой пул COM-потока удерживает процесс: переподключение
    клиента оставляло осиротевший сервер, и его мьютекс запирал следующий
    (замер 02.12.2026: семь серверов, замок держал старый PID).

    Если COM-сессия и замок не использовались, задание в COM-пул не
    отправляется: пассивный выход завершает процесс без COM. При живой
    сессии замок пытается отпустить владеющий поток, но не дольше
    `SHUTDOWN_TIMEOUT`. Если поток занят зависшим COM-вызовом, отпустить
    мьютекс из другого потока нельзя; тогда процесс завершается, и мьютекс
    освобождает система.
    """
    try:
        from . import cli_engine as _cli_engine
        _cli_engine.cancel_active_runs()
        _cli_engine.wait_active_runs(5.0)
    except Exception:                                      # noqa: BLE001
        pass
    future: Optional["Future[Any]"] = None
    if _com_session_active():
        try:
            future = _COM_EXECUTOR.submit(_release_session_on_com_thread)
        except RuntimeError:
            future = None
        if future is not None:
            try:
                future.result(timeout=SHUTDOWN_TIMEOUT)
            except Exception:                              # noqa: BLE001
                pass
    _COM_EXECUTOR.shutdown(wait=False, cancel_futures=True)
    _cleanup_own_profile_files()
    _exit_process(0)


#: Предел ожидания ответа COM-вызова. Без него подвисание COM останавливает
#: сервер целиком: транспорт перестаёт отвечать, и клиент не получает даже
#: отказа. Переопределяется переменной SIMINTECH_MCP_COM_TIMEOUT (секунды).
COM_CALL_TIMEOUT = 120.0

#: Как часто watchdog проверяет закрытие stdin со стороны клиента.
STDIO_WATCHDOG_INTERVAL = 1.0


def _watchdog_loop(
    peek: Callable[[], bool],
    on_close: Callable[[], None],
    stop_event: threading.Event,
    interval: float,
) -> None:
    """Периодически проверять закрытие stdin и один раз вызвать on_close."""
    while not stop_event.wait(max(0.01, float(interval))):
        try:
            closed = bool(peek())
        except Exception:                                  # noqa: BLE001
            closed = False
        if not closed:
            continue
        try:
            on_close()
        except Exception:                                  # noqa: BLE001
            _exit_process(0)
        return


def _stdin_peer_closed() -> bool:
    """Закрыт ли stdin-канал со стороны клиента (Windows named pipe)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import msvcrt

        stream = sys.stdin
        if stream is None:
            return True
        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.PeekNamedPipe.restype = ctypes.c_int
        kernel32.PeekNamedPipe.argtypes = (
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        available = ctypes.c_uint32(0)
        ok = kernel32.PeekNamedPipe(
            handle, None, 0, None, ctypes.byref(available), None)
        if ok:
            return False
        error = ctypes.get_last_error()
        # ERROR_BROKEN_PIPE (109), ERROR_NO_DATA/NO_PROCESS_ON_OTHER_END
        # (232/233): клиент закрыл свой конец канала.
        return error in (109, 232, 233)
    except Exception:                                      # noqa: BLE001
        return False


def start_stdio_watchdog(
    *, interval: float = STDIO_WATCHDOG_INTERVAL,
    on_close: Optional[Callable[[], None]] = None,
) -> Optional[threading.Event]:
    """Следить за stdin в отдельном потоке, пока сервер жив.

    Нужен на случай, когда единственный рабочий поток или цикл событий
    заблокирован COM-вызовом: обычный транспорт не успевает заметить EOF, и
    процесс сервера остаётся сиротой вместе с mmain.exe и замком профиля.
    При закрытии канала выполняется shutdown_server (или переданный
    обработчик), который освобождает аренду и завершает процесс.
    """
    if sys.platform != "win32":
        return None
    stop_event = threading.Event()

    def close_handler() -> None:
        if on_close is not None:
            on_close()
        else:
            shutdown_server()

    thread = threading.Thread(
        target=_watchdog_loop,
        args=(_stdin_peer_closed, close_handler, stop_event, interval),
        name="simintech-stdio-watchdog",
        daemon=True,
    )
    thread.start()
    return stop_event


#: Префикс, которым инструменты исторически помечали отказ в тексте ответа.
ERROR_PREFIX = "ERROR:"

#: Метка на обёртке инструмента: `True` — вызов идёт через COM-поток
#: (`com_threaded`), `False` — без него (`plain_tool`). Наличия `__wrapped__`
#: для проверки мало: инструмент, ошибочно помеченный `plain_tool`, обёрнут
#: ровно так же, но COM-вызов из чужого потока даёт `CO_E_OBJNOTCONNECTED`, а
#: на Linux-тестах (COM нет вовсе) не проявляется. Метку ставит сам декоратор,
#: поэтому тест поверхности читает фактически применённый, а не любой.
COM_THREAD_MARK = "_simintech_com_threaded"

#: Метка мутирующего инструмента: `True` — к успешному ответу обвязка
#: добавляет адрес правки («Изменения внесены в: …»,
#: `session.mutation_note`). Метку ставит декоратор по флагу
#: `mutates_project`, поэтому тест поверхности видит фактический контракт:
#: забытый флаг вернул бы слепые ответы — ровно дыра issue #18 (импорт ушёл
#: не в тот проект, а ответ не назвал, куда именно).
MUTATES_PROJECT_MARK = "_simintech_mutates_project"

#: Метка спасательного инструмента (`com_threaded(rescue=True)`): в состоянии
#: «COM-поток занят зависшим вызовом» ему **не** отвечают мгновенным отказом —
#: он встаёт в очередь и выполнится, когда поток освободится. Единственный
#: такой инструмент — `disconnect`: им и сбрасывается зависшая сессия.
RESCUE_MARK = "_simintech_rescue"

#: Метка workflow-инструмента: `True` - инструмент оркестрирует другие
#: инструменты и сам в COM-поток не встаёт. Вложенные вызовы занимают
#: единственный COM-поток по очереди; если бы workflow шёл через
#: `com_threaded`, он бы ждал собственный future.
WORKFLOW_MARK = "_simintech_workflow"


def diagnose_error(exc: BaseException) -> str:
    """Подсказка к типовой ошибке: действие, а не только причина."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "объект не подключен" in text or "co_e_objnotconnected" in text:
        return (" Подсказка: COM-сессия потеряна. Вызовите doctor, затем "
                "disconnect и повторите.")
    if "нет открытого проекта" in text:
        return " Подсказка: сначала create_project или open_project."
    if "не найден на странице" in text or "блок не найден" in text:
        return (" Подсказка: имена блоков возвращает list_blocks; "
                "ищите фактическое имя, а не name_hint.")
    if "неизвестн" in text and "параметр" in text:
        return (" Подсказка: имена параметров класса смотрите в "
                "simintech://blocks/catalog или в get_block_params.")
    if "module" in text and "not registered" in text:
        return (" Подсказка: модуль не лицензирован; проверьте лицензию "
                "и профиль библиотек.")
    if "access violation" in text or "разрушительный сбой" in text:
        return (" Подсказка: среда упала. Вызовите disconnect и откройте "
                "проект в свежем процессе; doctor покажет состояние.")
    return ""


class _StuckCall(NamedTuple):
    """Зависший COM-вызов: таймаут сработал, а future не завершился.

    Поток один (`_COM_EXECUTOR`, max_workers=1): пока он занят, каждый
    следующий вызов стоял бы в очереди и падал бы по своему 120-с таймауту —
    «залипание» каскадом (репорт fdd002 08.10.2026: `add_block` залип на
    120 с, mmain мёртв). Помним такой вызов и отказываем следующим
    **немедленно**, не занимая очередь.
    """

    tool: str
    at: float
    future: "Future[Any]"
    timeout: float = COM_CALL_TIMEOUT


class _ActiveCall(NamedTuple):
    """COM-вызов, который сейчас исполняется в единственном COM-потоке."""

    tool: str
    at: float
    future: "Future[Any]"


#: Текущий зависший вызов (последний, чей таймаут сработал). Снимается, когда
#: его future всё-таки завершился: следующий вызов увидит `done()` и пойдёт
#: как обычно.
_stuck_call: "Optional[_StuckCall]" = None
_active_call: "Optional[_ActiveCall]" = None
_STUCK_LOCK = threading.RLock()

#: Переменная окружения: предел ожидания одного COM-вызова, секунды.
COM_TIMEOUT_ENV = "SIMINTECH_MCP_COM_TIMEOUT"

#: Сколько ждать после спасательного disconnect, прежде чем завершить сам
#: сервер, если COM-поток так и не освободился. ОС при выходе процесса
#: освобождает именованный мьютекс и закрывает Job собственного mmain.
RESCUE_EXIT_GRACE = 2.0
_rescue_exit_enabled = True
_rescue_exit_scheduled = False


def com_call_timeout() -> float:
    """Предел ожидания COM-вызова: COM_CALL_TIMEOUT или env-переменная."""
    raw = (os.environ.get(COM_TIMEOUT_ENV) or "").strip().replace(",", ".")
    if not raw:
        return float(COM_CALL_TIMEOUT)
    try:
        value = float(raw)
    except ValueError as exc:
        raise ToolError(
            f"{COM_TIMEOUT_ENV}={raw!r}: ожидается положительное число "
            "секунд") from exc
    if not math.isfinite(value) or value <= 0:
        raise ToolError(
            f"{COM_TIMEOUT_ENV}={raw!r}: ожидается положительное число "
            "секунд")
    return value


def _cleanup_own_profile_files() -> None:
    try:
        from . import profile_diag
        profile_diag.cleanup_own_profile_files()
    except Exception:                                      # noqa: BLE001
        pass


def _active_call_info() -> Optional[_ActiveCall]:
    global _active_call
    with _STUCK_LOCK:
        active = _active_call
        if active is not None and active.future.done():
            _active_call = None
            return None
        return active


def _finish_active_call(future: "Future[Any]") -> None:
    global _active_call
    with _STUCK_LOCK:
        active = _active_call
        if active is not None and active.future is future:
            _active_call = None


def _schedule_rescue_exit(
        future: Optional["Future[Any]"] = None,
        client: Optional[Any] = None) -> None:
    """Завершить сервер, если после disconnect COM-поток так и не ожил.

    Мьютекс Windows принадлежит потоку-владельцу; если COM-вызов завис
    навсегда, освободить его из другого потока нельзя. Выход процесса
    освобождает мьютекс силами ОС; перед выходом удаляются только
    диагностические файлы своего PID. Если future успел завершиться и
    аренда уже отпущена, сервер продолжает работу.
    """
    global _rescue_exit_scheduled
    if not _rescue_exit_enabled:
        return
    with _STUCK_LOCK:
        if _rescue_exit_scheduled:
            return
        _rescue_exit_scheduled = True

    def _finalize() -> None:
        global _rescue_exit_scheduled
        try:
            still_stuck = future is not None and not future.done()
            own_lock = False
            try:
                from . import profile_diag
                info = profile_diag.lock_diagnostics()
                if client is not None:
                    # Решение по аренде снятого клиента, а не по PID:
                    # новый живой клиент того же сервера мог успеть взять
                    # профиль заново, и его нельзя принимать за зависший.
                    own_lock = bool(getattr(client, "_lease_held", False))
                    if (not own_lock
                            and info.get("mutex_held") is False
                            and info.get("owner_pid") == os.getpid()):
                        _cleanup_own_profile_files()
                else:
                    own_lock = (
                        info.get("owner_pid") == os.getpid()
                        and (info.get("mutex_held") is True
                             or bool(info.get("owner_file_exists"))
                             or bool(info.get("state_file_exists"))))
            except Exception:                              # noqa: BLE001
                own_lock = False
            if still_stuck or own_lock:
                _cleanup_own_profile_files()
                _exit_process(0)
        finally:
            with _STUCK_LOCK:
                _rescue_exit_scheduled = False

    timer = threading.Timer(RESCUE_EXIT_GRACE, _finalize)
    timer.daemon = True
    timer.start()


def _mmain_state() -> str:
    """Живость процесса mmain сессии — **вне COM** (зависший поток не трогаем).

    `get_mmain_pids` библиотеки — wmic/tasklist/PowerShell, без COM, поэтому
    работает и при занятом потоке. Незнание не выдаётся за «мёртв»: если PID
    сессии или список процессов недоступны, возвращается пустая строка.
    """
    try:
        from . import session as _session
        client = getattr(_session, "_client", None)
        pid = None if client is None else getattr(client, "session_pid", None)
    except Exception:                                         # noqa: BLE001
        pid = None
    try:
        from simintech_api.utils.processes import get_mmain_pids
        live = get_mmain_pids()
    except Exception:                                         # noqa: BLE001
        return ""
    if pid is None or int(pid) <= 0:
        if live:
            return f"Живые процессы mmain.exe: {sorted(live)}."
        return "Ни одного процесса mmain.exe не найдено."
    if int(pid) in live:
        return (f"Процесс сессии mmain.exe (PID {pid}) жив, но COM не "
                f"отвечает.")
    return (f"Процесс сессии mmain.exe (PID {pid}) уже завершён — "
            f"перезапускать его не нужно: `disconnect` сбросит мёртвое "
            f"соединение, следующий вызов поднимет новый процесс.")


def _stuck_gate(tool: str, *, rescue: bool) -> "Optional[str]":
    """Мгновенный отказ, если COM-поток занят зависшим вызовом; иначе `None`.

    Спасательный (`rescue=True`) мгновенного отказа не получает — он должен
    дойти до очереди: иначе сессию нечем сбросить.
    """
    global _stuck_call
    with _STUCK_LOCK:
        stuck = _stuck_call
        if stuck is None:
            return None
        if stuck.future.done():
            _stuck_call = None
            return None
    if rescue:
        return None
    waited = time.monotonic() - stuck.at
    state = _mmain_state()
    tail = f" {state}" if state else ""
    return (f"COM-поток занят: вызов `{stuck.tool}` не ответил за "
            f"{stuck.timeout:g} с (висит уже {waited:.0f} с): mmain не "
            f"отвечает.{tail} Вызовите `disconnect` и повторите: до этого "
            f"`{tool}` и другие вызовы отказывают сразу, очередь "
            f"тайм-аутов не копится (`disconnect` исключён: он выполнится "
            f"сразу как спасательный).")


def _busy_active_error(tool: str, active: _ActiveCall) -> str:
    waited = max(0.0, time.monotonic() - active.at)
    return (
        f"COM-поток уже занят вызовом `{active.tool}` (идёт {waited:.1f} с): "
        f"параллельные COM-вызовы запрещены, `{tool}` не поставлен в "
        f"очередь. Дождитесь завершения текущего вызова или вызовите "
        f"`disconnect`.")


def _degraded_gate(rescue: bool) -> "Optional[str]":
    """Мгновенный отказ, если COM-сессия помечена небезопасной; иначе `None`.

    Фатальный сбой (`E_UNEXPECTED`, AV) оставляет mmain в неизвестном
    состоянии: прежний проект мог остаться открытым, сцена повреждена.
    Продолжать в этой сессии нельзя: следующий же `CloseProject` или
    страничный вызов может упасть снова. Спасательный `disconnect` отказа не
    получает: только он снимает отметку и завершает процесс.
    """
    if rescue:
        return None
    try:
        from . import session as _session
        reason = _session.com_degraded()
    except Exception:                                         # noqa: BLE001
        return None
    if not reason:
        return None
    return (
        f"COM-сессия mmain небезопасна после фатального сбоя: {reason}. "
        "Следующий шаг: `disconnect` (он сбросит сессию и снимет свой "
        "процесс), затем откройте проект заново в свежем процессе. "
        "Продолжать в этом процессе небезопасно: страничные вызовы и "
        "`CloseProject` могут снова упасть.")


def _mark_fatal(exc: BaseException) -> None:
    """Запомнить фатальный COM-сбой: дальше сессия mmain небезопасна."""
    try:
        from . import session as _session
        if _session.is_fatal_com_error(exc):
            _session.mark_com_degraded(f"{type(exc).__name__}: {exc}")
    except Exception:                                         # noqa: BLE001
        pass


def _shutdown_rescued_client(client: Any) -> None:
    """Закрыть снятый клиент и освободить аренду в COM-потоке-владельце."""
    try:
        shutdown = getattr(client, "shutdown", None)
        if callable(shutdown):
            result = shutdown()
            if (result is not False
                    and not getattr(client, "_lease_held", True)):
                _cleanup_own_profile_files()
            return
        release = getattr(client, "disconnect", None)
        if callable(release):
            release()
    except Exception:                                          # noqa: BLE001
        pass


def _force_rescue() -> str:
    """Снять зависшую сессию **без COM**: свой процесс по идентичности и сброс.

    Спасательный инструмент (`disconnect`) иначе встал бы в очередь за
    зависшим вызовом на единственном COM-потоке и не выполнился бы никогда
    (находка ревью 19.11.2026). COM здесь не трогается: через мёртвый прокси
    любой вызов только добавил бы ожидания. Снимается **свой** процесс
    (`ownership=OWNED`) только по зафиксированной идентичности (PID, время
    создания, путь) через библиотечное `terminate_owned_process`: кэш
    `session_pid` без проверки текущего процесса не даёт права на
    `taskkill`, иначе переиспользованный PID убил бы чужое дерево. Чужой
    или неподтверждённый процесс не трогается.
    """
    global _stuck_call
    from . import session as _session

    stuck = _stuck_call
    stuck_future = getattr(stuck, "future", None) if stuck is not None else None
    client: Any = cast(Any, _session.current_client())  # pyright: ignore
    pid = getattr(client, "session_pid", None) if client is not None else None
    owned = False
    if client is not None:
        try:
            from simintech_api import SessionOwnership

            owned = client.ownership is SessionOwnership.OWNED
        except Exception:                                      # noqa: BLE001
            owned = False
    tail = ""
    if pid and owned:
        identity: Any = getattr(client, "session_identity", None)
        if identity is None:
            identity = getattr(client, "_session_identity", None)
        created_at: Optional[float] = None
        executable = ""
        identity_pid: Optional[int] = None
        parsed = True
        try:
            if isinstance(identity, tuple):
                pair = cast(Any, identity)
                if len(pair) >= 2:
                    raw_created: Any = pair[0]
                    raw_exec: Any = pair[1]
                    created_at = (
                        float(raw_created)
                        if raw_created is not None else None)
                    executable = str(raw_exec) if raw_exec else ""
                elif len(pair) == 1:
                    raw_created = pair[0]
                    created_at = (
                        float(raw_created)
                        if raw_created is not None else None)
            elif identity is not None:
                obj: Any = identity
                raw_created = getattr(obj, "created_at", None)
                created_at = (
                    float(raw_created)
                    if raw_created is not None else None)
                raw_exec = getattr(obj, "executable", "")
                executable = str(raw_exec) if raw_exec else ""
                raw_pid = getattr(obj, "pid", None)
                if raw_pid is not None:
                    identity_pid = int(raw_pid)
        except (TypeError, ValueError, OverflowError):
            parsed = False
            created_at = None
            executable = ""
        # Одного пути исполняемого файла недостаточно: после
        # переиспользования PID тот же путь совпал бы у чужого процесса.
        proven = (
            parsed
            and created_at is not None
            and math.isfinite(created_at)
            and bool(executable)
        )
        if identity_pid is not None:
            try:
                if int(identity_pid) != int(pid):
                    proven = False
            except (TypeError, ValueError):
                proven = False
        if not proven:
            tail = (f" Процесс PID {pid} не снят: идентичность процесса "
                    "не подтверждена, чужой процесс не трогается.")
        else:
            try:
                from simintech_api.utils import processes as _processes

                confirmed = bool(_processes.terminate_owned_process(
                    int(pid), created_at, str(executable),
                    timeout_s=5.0, exit_code=1))
            except Exception as exc:                           # noqa: BLE001
                confirmed = False
                tail = (f" Процесс PID {pid} снять не удалось "
                        f"({type(exc).__name__}: {exc}); проверьте "
                        "идентичность и снимите его вручную.")
            else:
                if confirmed:
                    tail = f" Процесс PID {pid} снят."
                else:
                    tail = (f" Процесс PID {pid} не снят: текущая "
                            "идентичность процесса не совпала с "
                            "зафиксированной (PID мог быть переиспользован); "
                            "чужой процесс не тронут.")
    elif pid:
        tail = (f" Процесс PID {pid} не снят: владение не подтверждено, "
                f"чужой процесс не трогается.")
    # Замок принадлежит зависшему COM-потоку: Windows отпускает мьютекс
    # только из него, поэтому спасательный путь состояние сбрасывает, а
    # замок не трогает и честно называет это в ответе.
    _session.reset_session(release_lock=False)
    if stuck_future is not None and client is not None:
        # Освободить аренду может только COM-поток-владелец. Callback
        # выполняется в потоке, завершившем future, но при уже завершённом
        # future add_done_callback вызывает его в текущем потоке; поэтому
        # shutdown всегда ставится задачей в `_COM_EXECUTOR`. Иначе, когда
        # снятие mmain успевает завершить future ещё до привязки callback,
        # аренда оставалась за мёртвым процессом до аварийного выхода сервера
        # и клиент получал Connection closed до ручного реконнекта.
        def _cleanup_after_stuck(
                _future: Any, _client: Any = client) -> None:
            try:
                _COM_EXECUTOR.submit(_shutdown_rescued_client, _client)
            except Exception:                              # noqa: BLE001
                pass

        try:
            stuck_future.add_done_callback(_cleanup_after_stuck)
        except Exception:                                      # noqa: BLE001
            pass
    _schedule_rescue_exit(stuck_future, client=client)
    _stuck_call = None
    lock_note = ""
    try:
        from . import com_mutex

        if (_session.profile_lock_held_by_other_thread()
                or com_mutex.held_by_other_thread()):
            lock_note = (
                " Замок COM-сессии остаётся за этим процессом: его держит "
                "зависший COM-поток, и отпустить его из спасательного "
                "потока нельзя. Другой клиент подключится после завершения "
                "зависшего вызова или выхода процесса MCP; файл владельца "
                "называет PID.")
            try:
                from . import profile_diag
                lock_note += (
                    " Замок профиля: "
                    + profile_diag.format_lock_status(
                        profile_diag.lock_diagnostics()) + ".")
            except Exception:                              # noqa: BLE001
                pass
    except Exception:                                          # noqa: BLE001
        pass
    return ("COM-поток занят зависшим вызовом: спасательный путь выполнен "
            "без COM." + tail + " Сессия сброшена; откройте проект заново."
            + lock_note)


def _remember_stuck(tool: str, future: "Future[Any]") -> None:
    """Запомнить зависший вызов (future уже завершился — не запоминать)."""
    global _stuck_call
    if future.done():
        return
    with _STUCK_LOCK:
        _stuck_call = _StuckCall(tool=tool, at=time.monotonic(), future=future)


def _call_guarded(fn: Callable[..., Any], args: Tuple[Any, ...],
                  kwargs: Dict[str, Any]) -> Any:
    """Вызвать тело инструмента, превратив отказ в `ToolError`.

    Инструменты сообщали об ошибке строкой «ERROR: …», а MCP помечает отказ
    **только по исключению**. Клиент, доверяющий флагу `isError`, видел 100%
    успеха и продолжал работать по недостоверной модели состояния. Здесь это
    принуждается кодом, а не соглашением: сюда попадает любой инструмент,
    включая будущие.
    """
    try:
        result = fn(*args, **kwargs)
    except ToolError:
        raise
    except Exception as exc:
        _mark_fatal(exc)
        raise ToolError(
            f"{type(exc).__name__}: {exc}{diagnose_error(exc)}") from exc
    if isinstance(result, str):
        if result.startswith(ERROR_PREFIX):
            raise ToolError(result[len(ERROR_PREFIX):].strip())
        _report_contract_drift(result)
    return result


def _report_contract_drift(result: str) -> None:
    """Заметить текст, похожий на отказ, но не оформленный как `ERROR:`.

    Контракт держится на точном префиксе, а клиент доверяет только `isError`:
    текст вида «Error: …» ушёл бы ему как успех — молча и невозвратимо.
    Поведение здесь не меняется (иначе пришлось бы угадывать, что автор имел
    в виду), но в журнале остаётся след. Журнал выключен по умолчанию, так
    что цена проверки — сравнение восьми символов.
    """
    head = result.lstrip()[:8].lower()
    if head.startswith(("error", "ошибка", "отказ")):
        log_event("contract-drift", text=result[:120])


def _append_mutation_note(result: Any) -> Any:
    """Дописать к успешному ответу правки адресата: «Изменения внесены в: …».

    Здесь же сессия узнаёт, что у текущего проекта есть **несохранённые**
    правки (`session.mark_mutated`): успешная правка — единственный признак,
    и точка эта одна на все мутирующие инструменты (issue #18) — заведи её
    инструменты сами, новый мутирующий выпал бы из счёта.

    Импорт `session` ленивый: обвязке незачем тянуть домен при импорте модуля
    (тесты runtime не обязаны знать `simintech_api`), а «какому проекту
    принадлежит правка» всё равно решает сессия — единственное место, где
    проект меняется.
    """
    if not isinstance(result, str):
        return result
    from . import session
    session.mark_mutated()
    note = session.mutation_note()
    return result + note if note else result


# ─── Структурированный журнал ─────────────────────────────────────

#: Переменная окружения: куда писать журнал вызовов. Пусто/0 — выключено,
#: `stderr` (или 1/true) — в stderr, иначе — путь к файлу.
#:
#: stdout для журнала непригоден: там JSON-RPC, и одна строка лога ломает
#: транспорт (см. `_StdoutGuard`) — поэтому «stdout» здесь не принимается.
LOG_ENV = "SIMINTECH_MCP_LOG"

_LOG_OFF = frozenset({"", "0", "false", "off", "no", "none"})
#: `stdout` здесь намеренно: писать журнал в stdout нельзя (там JSON-RPC),
#: поэтому такое значение понимается как «в stderr», а не как имя файла
#: `stdout` в рабочем каталоге сервера.
_LOG_STDERR = frozenset({"1", "true", "yes", "on", "stderr", "stdout"})

#: Журнал пишут и рабочий COM-поток, и поток транспорта — строки не должны
#: перемешиваться между собой.
_LOG_LOCK = threading.Lock()


def log_event(event: str, **fields: Any) -> None:
    """Дописать событие в журнал — одна JSON-строка на событие.

    Журнал вспомогательный: его отказ не должен превращаться в отказ
    инструмента, поэтому ошибки записи глушатся, а не поднимаются.
    """
    target = (os.environ.get(LOG_ENV) or "").strip()
    if target.lower() in _LOG_OFF:
        return
    record: Dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                              "event": event}
    record.update(fields)
    try:
        line = json.dumps(record, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return
    try:
        with _LOG_LOCK:
            if target.lower() in _LOG_STDERR:
                sys.stderr.write(line + "\n")
                sys.stderr.flush()
            else:
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
    except OSError:
        pass


def _log_args(fn: Callable[..., Any], args: Tuple[Any, ...],
              kwargs: Dict[str, Any]) -> Dict[str, str]:
    """Аргументы вызова для журнала: имена из сигнатуры, значения урезаны."""
    try:
        # `__code__` есть у функции (инструменты — обычные `def`), а не у
        # произвольного `Callable` — сужаем до `FunctionType` явно.
        code = cast(FunctionType, fn).__code__
        names = code.co_varnames[:code.co_argcount]
        pairs = dict(zip(names, args))
        pairs.update(kwargs)
        return {name: str(value)[:120] for name, value in pairs.items()}
    except Exception:                                          # noqa: BLE001
        return {}


_TIMING_PREFIX = "timing: "


def strip_timing(text: str) -> str:
    """Убрать последнюю машинную строку `timing: ...`, если она есть."""
    lines = text.rstrip().splitlines()
    if lines and lines[-1].startswith(_TIMING_PREFIX):
        lines.pop()
    return "\n".join(lines)


def _append_timing(text: str, started_ms: int, elapsed_ms: int) -> str:
    ended_ms = time.time_ns() // 1_000_000
    payload = {
        "t_start": started_ms,
        "t_end": ended_ms,
        "elapsed_ms": elapsed_ms,
    }
    return (text + "\n" + _TIMING_PREFIX
            + json.dumps(payload, ensure_ascii=False,
                         separators=(",", ":")))


def _instrumented(fn: Callable[..., Any],
                  invoke: Callable[..., Any], *,
                  timed: bool = False) -> Callable[..., Any]:
    """Общая обвязка инструмента: журнал вызова плюс контракт отказа.

    Отказ превращается в `ToolError` (см. `_call_guarded`) — только по нему
    MCP выставляет `isError`; сюда же пишется запись журнала с длительностью
    и исходом, поэтому все инструменты логируются одинаково. Для `timed`
    ответ получает машинную строку `timing: {t_start,t_end,elapsed_ms}`:
    абсолютные метки сервера и монотонная длительность, в которую не входят
    паузы клиента. Отказ несёт ту же строку.
    """
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        started_wall = time.time_ns() // 1_000_000
        started = time.monotonic()
        try:
            result = invoke(*args, **kwargs)
        except ToolError as exc:
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            log_event("tool", tool=fn.__name__, ok=False,
                      ms=elapsed_ms,
                      args=_log_args(fn, args, kwargs), error=str(exc)[:300])
            if timed:
                message = strip_timing(str(exc))
                timed_message = _append_timing(
                    message, started_wall, elapsed_ms)
                if isinstance(exc, execution.PolicyRefusal):
                    raise execution.PolicyRefusal(
                        exc.info, message=timed_message) from exc
                raise ToolError(timed_message) from exc
            raise
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        log_event("tool", tool=fn.__name__, ok=True,
                  ms=elapsed_ms,
                  args=_log_args(fn, args, kwargs))
        if timed and isinstance(result, str):
            result = _append_timing(result, started_wall, elapsed_ms)
        return result

    return wrapper


def com_threaded(fn: Callable[..., Any] | None = None, *,
                 mutates_project: bool = False,
                 rescue: bool = False,
                 timed: bool = False,
                 preflight: Callable[..., None] | None = None
                 ) -> Callable[..., Any]:
    """Выполнить инструмент в выделенном COM-потоке.

    Делает три вещи, каждая из которых обязательна:
    * сериализует вызовы в одном потоке (иначе CO_E_OBJNOTCONNECTED);
    * ограничивает ожидание (`COM_CALL_TIMEOUT`) — зависание COM не должно
      подвешивать сервер молча;
    * приводит отказ к `ToolError`, то есть к `isError` в ответе.

    Плюс контракт «ответ правки называет проект»: при `mutates_project=True`
    к успешному ответу добавляется адрес (`session.mutation_note`). Хвост
    ставит обвязка, а не сам инструмент: текущий проект — скрытое состояние
    сессии, и новый мутирующий инструмент иначе молча выпал бы из контракта
    (issue #18 — импорт ушёл не в тот проект, а ответ не назвал, куда).

    **Зависший вызов не копит очередь** (репорт fdd002 08.10.2026: `add_block`
    залип на 120 с, mmain мёртв). Поток один, и без памяти о зависшем вызове
    каждый следующий клиентский вызов стоял бы в очереди и падал бы по
    своему 120-с таймауту — каскадом. Поэтому зависший future запоминается
    (`_remember_stuck`): последующие вызовы получают **мгновенный** отказ с
    диагнозом живости процесса mmain (`_mmain_state`, вне COM), пока future
    не завершится. Спасательный инструмент (`rescue=True`, это `disconnect`)
    мгновенного отказа не получает: он встаёт в очередь и выполняется, когда
    поток освободится, — иначе зависшую сессию нечем сбросить.

    Ограничение таймаута: сам COM-вызов в потоке **не прерывается**, поэтому
    после срабатывания таймаута работа может ещё продолжаться — измерено на
    SimInTech64 (2026-09-17): `step(count=1000)` при `COM_CALL_TIMEOUT=1.0`
    отдал клиенту отказ на 1.14 с, а шаги досчитались (модельное время дошло до
    0.001). Но поток при этом освобождается сам (пробный `GetProcessID` сразу
    после отказа ждал 0.000 с), и перезапуск `mmain.exe` обычно **не нужен**:
    при внешнем дедлайне на долгом штатном `run` сессия восстанавливается одним
    `disconnect` + `create_project` (проверено). Перезапуск обязателен только
    тогда, когда COM-вызов не вернулся вовсе, — а в этом случае занят
    единственный выделенный поток, и один перезапуск `mmain.exe` без
    переподключения ничего не даёт: флаг `connected` не отражает живучесть COM,
    и повтор подхватил бы тот же мёртвый прокси, пока не вызван `disconnect`.
    Поэтому рецепт в тексте отказа называет оба шага, а диагноз добавляет,
    жив ли процесс сессии (завершён — перезапускать нечего).
    """
    if fn is None:
        # Декоратор вызван с флагами (`@com_threaded(mutates_project=True)`):
        # вернуть обёртку, которая дождётся самой функции.
        return functools.partial(com_threaded,
                                 mutates_project=mutates_project,
                                 rescue=rescue, timed=timed,
                                 preflight=preflight)

    def invoke(*args: Any, **kwargs: Any) -> Any:
        global _active_call, _stuck_call
        plan = execution.enforce_tool_route(
            fn.__name__, args, kwargs,
            default_kind=execution.RouteKind.COM)
        if plan.kind in (execution.RouteKind.PASSIVE,
                         execution.RouteKind.FILE):
            # Пассивный и файловый маршруты не входят в COM-пул и не требуют
            # executor даже в режиме com: подключение не выполняется, а
            # строгий режим не видит ни одного COM- или процесс-вызова.
            result = _call_guarded(fn, args, kwargs)
            if mutates_project:
                result = _append_mutation_note(result)
            return result
        timeout = com_call_timeout()
        refusal = _stuck_gate(fn.__name__, rescue=rescue)
        if refusal is None:
            refusal = _degraded_gate(rescue=rescue)
        if refusal is not None:
            raise ToolError(refusal)
        if rescue and _stuck_call is not None:
            # Не вставать в очередь за зависшим вызовом: снимаем сессию
            # без COM, иначе спасательный инструмент ждал бы вечно.
            return _force_rescue()
        if preflight is not None:
            # Проверка идёт в вызывающем потоке, а не в единственном
            # COM-потоке: медленный `isdir`/`access` не должен занимать его и
            # попадать под таймаут вместе с последующими вызовами.
            _call_guarded(preflight, args, kwargs)
        future: Optional["Future[Any]"] = None
        busy: Optional[_ActiveCall] = None
        busy_rescue = False
        with _STUCK_LOCK:
            active = _active_call
            if active is not None and active.future.done():
                _active_call = None
                active = None
            if active is not None:
                if rescue:
                    busy_rescue = True
                else:
                    busy = active
            else:
                future = _COM_EXECUTOR.submit(
                    _call_guarded, fn, args, kwargs)
                _active_call = _ActiveCall(
                    fn.__name__, time.monotonic(), future)
        if busy_rescue:
            return _force_rescue()
        if busy is not None:
            raise ToolError(_busy_active_error(fn.__name__, busy))
        assert future is not None
        future.add_done_callback(_finish_active_call)
        try:
            result = future.result(timeout=timeout)
        except FutureTimeout as exc:
            stuck = _StuckCall(
                fn.__name__, time.monotonic(), future, timeout)
            with _STUCK_LOCK:
                _stuck_call = stuck
            recovery = ""
            try:
                recovery = _force_rescue()
            except Exception as rescue_exc:                    # noqa: BLE001
                recovery = (f"сбой автовосстановления: "
                            f"{type(rescue_exc).__name__}")
            with _STUCK_LOCK:
                if not future.done() and _stuck_call is None:
                    _stuck_call = stuck
            state = _mmain_state()
            tail = f" {state}" if state else ""
            recovery_note = (
                f" Автовосстановление: {recovery.strip()}"
                if recovery.strip() else "")
            raise ToolError(
                f"COM-вызов не ответил за {timeout:g} с: SimInTech "
                f"занят или завис.{tail}{recovery_note} Вызовите "
                f"`disconnect`, если сессия ещё не сброшена, и повторите: "
                f"без сброса повтор подхватил бы тот же нерабочий "
                f"COM-прокси. Следующие вызовы до освобождения COM-потока "
                f"отказывают сразу: очередь тайм-аутов не копится."
            ) from exc
        if mutates_project:
            result = _append_mutation_note(result)
        return result

    wrapper = _instrumented(fn, invoke, timed=timed)
    setattr(wrapper, COM_THREAD_MARK, True)
    if mutates_project:
        setattr(wrapper, MUTATES_PROJECT_MARK, True)
    if rescue:
        setattr(wrapper, RESCUE_MARK, True)
    return wrapper


def plain_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Как `com_threaded`, но без COM-потока — для инструментов без COM.

    Разбор сохранённого проекта, каталог и справка COM не трогают, поэтому
    выделенный поток им не нужен (и на Linux его нет). Контракт отказа при
    этом общий: иначе MCP не выставил бы `isError`.
    """
    def invoke(*args: Any, **kwargs: Any) -> Any:
        execution.enforce_tool_route(
            fn.__name__, args, kwargs,
            default_kind=execution.RouteKind.FILE)
        return _call_guarded(fn, args, kwargs)

    wrapper = _instrumented(fn, invoke)
    setattr(wrapper, COM_THREAD_MARK, False)
    return wrapper


def workflow_tool(fn: Callable[..., Any] | None = None, *,
                  mutates_project: bool = False,
                  timed: bool = False) -> Callable[..., Any]:
    """Инструмент-оркестратор: COM-поток занимают вложенные вызовы.

    Сам workflow не отправляется в `_COM_EXECUTOR`: иначе он ждал бы
    собственный future и упёрся бы в `COM_CALL_TIMEOUT`. Контракт отказа и
    журнал общие с остальными инструментами. Метка `COM_THREAD_MARK` здесь
    означает «работает с COM через вложенные вызовы», а не «исполняется в
    выделенном потоке».
    """
    if fn is None:
        return functools.partial(workflow_tool,
                                 mutates_project=mutates_project,
                                 timed=timed)

    def invoke(*args: Any, **kwargs: Any) -> Any:
        execution.enforce_tool_route(
            fn.__name__, args, kwargs,
            default_kind=execution.RouteKind.COM)
        result = _call_guarded(fn, args, kwargs)
        if mutates_project:
            result = _append_mutation_note(result)
        return result

    wrapper = _instrumented(fn, invoke, timed=timed)
    setattr(wrapper, COM_THREAD_MARK, True)
    setattr(wrapper, WORKFLOW_MARK, True)
    if mutates_project:
        setattr(wrapper, MUTATES_PROJECT_MARK, True)
    return wrapper
