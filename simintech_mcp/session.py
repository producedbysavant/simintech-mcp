"""Состояние сессии: COM-клиент, текущий проект и созданные в нём линии.

Текущий проект меняется только через `set_project`: линии принадлежат
проекту, и сбрасывать их надо вместе с ним. Пока проект присваивался бы в
нескольких местах, инвариант «линии живут ровно столько же, сколько проект»
держался бы на соглашении — и одного нового инструмента хватило бы, чтобы
`layout_place` начал двигать блоки по мёртвым COM-идентификаторам. Линия
может умереть и **раньше** проекта — её снимает `disconnect_wire`; тогда
реестр точечно чистит `forget_wire`, и он снова согласован с моделью.

Пакет проектов (`.pak`) — второй объект сессии, рядом с проектом: он живёт
через `set_pack`, а его участники — обычные открытые проекты среды. Связь
двух состояний ровно одна: **участника открытого пакета нельзя закрывать**
(`CloseProject` исключает его из состава — живой замер 01.10.2026), поэтому
`replace_project` оставляет такого участника в пакете, а не закрывает.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional, Tuple, cast

from fastmcp.exceptions import ToolError
from simintech_api import (
    COMClient,
    ComCallError,
    ComConnectionError,
    Pack,
    Project,
    SessionOwnership,
    Wire,
)

from . import com_mutex
from .execution import require_com


# ─── Состояние сессии ─────────────────────────────────────────────

_client: Optional[COMClient] = None
_project: Optional[Project] = None

#: Текущий пакет проектов и путь, из которого он открыт. Пакет — объект
#: сессии, а не проекта: он живёт рядом с текущим проектом и не заменяется
#: при `open_project`/`create_project`. Меняется только через `set_pack`.
_pack: Optional[Pack] = None
_pack_path: Optional[str] = None

#: Линии, созданные в текущей сессии, вместе с их концами.
#:
#: Перечислить линии страницы стало можно (`Page.get_wires` — тот же
#: `GetPageObjectCount`, что и у блоков; проверено на живом SimInTech64), но
#: **концов у них нет**: методов для портов связи в COM API не существует,
#: свойство `Points` у линии пусто даже после `NormalizeWire`, а у портов нет
#: читаемых свойств. Поэтому здесь запоминается то, чего среда не отдаёт, —
#: `(линия, имя источника, номер выхода, имя приёмника, номер входа)`: без
#: концов `layout_place` не выровнял бы блоки по портам, а `validate_model` не
#: построил бы матрицу связей.
#:
#: Живут ровно столько же, сколько проект: сбрасываются вместе с ним. Линия
#: может умереть и раньше проекта — её снимает `disconnect_wire`; тогда след
#: уходит через `forget_wire`, чтобы расстановка не считала снятую связь
#: живой.
#:
#: **Уточнено 2026-09-28 (живой замер, поставка 2.26.6.23):** ограничение — про
#: COM; концы линий отдаёт выгрузка текущего контейнера встроенным языком
#: (`savemodeltofile`: `type = "wire"`, адреса концов `src = "block:out:N"` и
#: `dst = "block:in:N"`, адрес ветви `src = "wireName:K"`, `K` с нуля). Здесь это
#: ничего не меняет: сессия по-прежнему запоминает то, чего COM не отдаёт. Канон —
#: README («Ограничения») и §10.20 журнала.
WIRES: List[Tuple[Wire, str, int, str, int]] = []

#: Курсор порционного обхода фитов: имя инструмента → id страницы, с которой
#: продолжать (её отложил предыдущий вызов из-за бюджета COM-вызова).
#:
#: Нужен потому, что обход снова начинался бы с первой страницы, а каждая
#: страница стоит контурный прогон (~20 с, замер 07.10.2026): у
#: `fit_value_labels` экспорт-разведка платна всегда, и без курсора хвост
#: списка не обошёлся бы ни за сколько повторов (находка ревью PR #118).
#: Страницы принадлежат проекту — курсор сбрасывается вместе с ним
#: (`set_project`), как линии и счётчик несохранённых правок.
_FIT_RESUME: Dict[str, int] = {}


def fit_resume(tool: str) -> Optional[int]:
    """Id страницы, с которой продолжить порционный обход (None — с первой)."""
    return _FIT_RESUME.get(tool)


def set_fit_resume(tool: str, page_id: int) -> None:
    """Запомнить отложенную страницу — следующая порция начнётся с неё."""
    _FIT_RESUME[tool] = page_id


def clear_fit_resume(tool: str) -> None:
    """Сбросить курсор — обход дошёл до конца (или начат заново)."""
    _FIT_RESUME.pop(tool, None)


#: Путь, из которого открыт текущий проект (None — проект создан, а не открыт).
#: Нужен там, где настройки лежат рядом с файлом проекта: `.dblocalconf`
#: (роль узла в сетевом расчёте) читается из того же каталога.
_project_path: Optional[str] = None

#: Отпечаток файла проекта на момент открытия или сохранения:
#: (время правки в наносекундах, размер). None - файла нет (проект из
#: шаблона) или отпечаток не снят. Нужен, чтобы отличить проект в памяти
#: MCP от файла, который мог сохранить человек в другом `mmain.exe`.
_project_stamp: Optional[Tuple[int, int]] = None

#: Известные файлы сессии: нормализованный путь -> отпечаток. Текущий
#: источник хранится ещё и в `_project_path`/`_project_stamp`; карта нужна
#: `save_project`, чтобы защита не снималась после сохранения в другой файл:
#: прежний открытый файл остаётся известным и его правку нельзя затереть.
MAX_KNOWN_FILE_PATHS = 8
_known_stamps: Dict[str, Tuple[int, int]] = {}

#: Были ли у **текущего** проекта правки, не записанные в файл, за эту сессию.
#: Ставит `mark_mutated` (обвязка после успешной правки), снимают —
#: `save_project` (`clear_unsaved`) и смена проекта (`set_project`).
#: Читает только `reload_project`: хвост ответов правок про несохранённость
#: постоянен (сразу после правки он истинен по определению), а этот счётчик
#: уточняет сообщение отката — «правки отброшены» против «перечитан тот же
#: файл». Граница названа честно: флаг не переносится при переключении
#: участников пакета — он про текущую работу сессии, а не про проект.
_unsaved: bool = False


#: Ошибки COM, которые означают «этот клиент больше не отвечает»: разорванное
#: соединение или не прошедший вызов. По ним `ensure_client` переподключается.
_COM_DEAD_ERRORS = (ComConnectionError, ComCallError)

#: HRESULT E_UNEXPECTED (0x8000FFFF): «Разрушительный сбой», за которым
#: обычно стоит access violation в mmain.
_FATAL_HRESULT = 0x8000FFFF

#: Причина, по которой COM-сессия признана небезопасной после фатального
#: сбоя. None - сессия рабочая; снимает только `disconnect`.
_degraded: Optional[str] = None

#: Поколение изменений текущего проекта. Растёт на каждой успешной правке
#: (`mark_mutated`), при смене проекта (`set_project`) и при сбросе клиента
#: (`clear_client`). Кэш `PageIndex` и снимок проекта ключуются поколением:
#: запись прежнего поколения гарантированно не отдаётся после мутации.
_generation: int = 0


def generation() -> int:
    """Текущее поколение правок сессии (0 до первой мутации)."""
    return _generation


def bump_generation() -> int:
    """Отметить изменение состояния проекта и вернуть новое поколение."""
    global _generation
    _generation += 1
    return _generation


def is_fatal_com_error(exc: BaseException) -> bool:
    """Фатальный сбой COM: продолжать в этой сессии mmain нельзя.

    E_UNEXPECTED (0x8000FFFF), «Разрушительный сбой», за которым обычно
    стоит access violation в mmain: прежний проект мог остаться открытым,
    сцена повреждена, и следующий же страничный вызов или `CloseProject`
    способен упасть снова. Текст проверяется на случай, когда comtypes не
    отдал hr: сбой всё равно нельзя выдать за обычный отказ.
    """
    if isinstance(exc, ComCallError) and exc.hr is not None:
        if (int(exc.hr) & 0xFFFFFFFF) == _FATAL_HRESULT:
            return True
    text = str(exc).lower()
    return "разрушительный сбой" in text or "access violation" in text


def mark_com_degraded(reason: str) -> None:
    """Запомнить, что COM-сессия mmain небезопасна после фатального сбоя."""
    global _degraded
    _degraded = reason


def com_degraded() -> Optional[str]:
    """Причина непригодности COM-сессии; None - сессия рабочая."""
    return _degraded


def clear_com_degraded() -> None:
    """Снять отметку: сессия сброшена (`disconnect`)."""
    global _degraded
    _degraded = None


def current_project() -> Optional[Project]:
    """Текущий проект сессии (может быть None) — без проверки живости COM.

    Для кода, которому нужен **только факт состояния** (ветвления `pack` /
    `disconnect`, подписи ответов). Путям, где дальше идут COM-вызовы, нужен
    `ensure_project`: он проверяет живость пробным вызовом и поднимает
    соединение заново.
    """
    return _project


def current_pack() -> Optional[Pack]:
    """Текущий пакет сессии (может быть None).

    Пакет — состояние сессии, а не проекта; меняется только `set_pack`.
    """
    return _pack


def current_client() -> Optional[COMClient]:
    """Текущий COM-клиент сессии (может быть None).

    Чтение для `disconnect` (передать клиента управляемому `shutdown`).
    Подключение поднимает `ensure_client`.
    """
    return _client


def _release_client_lease(client: Any) -> None:
    """Отдать аренду профиля библиотеке для решения об освобождении.

    Единый владелец аренды - `COMClient` (Task 6); MCP больше не держит
    параллельный `com_mutex`. `disconnect()` библиотеки снимает аренду,
    только если процесс подтверждённо завершён или владение EXTERNAL, и
    оставляет её с диагностикой при живом UNKNOWN-процессе. Сбой сброса
    не должен мешать забыть мёртвый клиент.
    """
    if client is None:
        return
    disconnect = getattr(client, "disconnect", None)
    if not callable(disconnect):
        return
    try:
        disconnect()
    except Exception:                                          # noqa: BLE001
        pass


def _shutdown_dead_client(client: Any) -> None:
    """Управляемо завершить свою сессию при сбросе мёртвого COM-прокси.

    `COMClient.disconnect()` по правилам Task 6 намеренно оставляет аренду
    профиля у живого OWNED-процесса: отпустить её может только тот же
    клиент через `shutdown()`, а забытый клиент ничего не сможет снять и
    следующий `connect()` получит `ProfileBusyError` на собственный PID.
    Поэтому мёртвый сеанс закрывается `shutdown()` (проверка идентичности и
    подтверждение выхода процесса); `disconnect()` остаётся для клиентов без
    `shutdown` и как страховка штатного отпускания аренды.
    """
    if client is None:
        return
    shutdown = getattr(client, "shutdown", None)
    if callable(shutdown):
        try:
            shutdown()
        except Exception:                                      # noqa: BLE001
            pass
    _release_client_lease(client)


def profile_lock_held() -> bool:
    """Удерживает ли этот процесс замок профиля (пассивная проверка).

    Учитывается и унаследованный `com_mutex`, и единая аренда библиотеки:
    файл владельца с нашим PID означает, что аренда не отпущена. Чужой PID
    замком этого процесса не считается.
    """
    try:
        if com_mutex.is_held():
            return True
    except Exception:                                          # noqa: BLE001
        pass
    try:
        from simintech_api.headless import read_owner_state

        info: Dict[str, Any] = read_owner_state()
        return info.get("holder_pid") == os.getpid()
    except Exception:                                          # noqa: BLE001
        return False


def profile_lock_held_by_other_thread() -> bool:
    """Замок профиля этого процесса держит другой (зависший) поток."""
    try:
        if com_mutex.held_by_other_thread():
            return True
    except Exception:                                          # noqa: BLE001
        pass
    try:
        from simintech_api.headless import read_owner_state

        info: Dict[str, Any] = read_owner_state()
        if info.get("holder_pid") != os.getpid():
            return False
        state_value: Any = info.get("state") or {}
        state_map: Dict[str, Any] = (
            cast(Dict[str, Any], state_value)
            if isinstance(state_value, dict) else {})
        thread_id: Any = state_map.get("thread_id")
        return (
            isinstance(thread_id, int)
            and thread_id != threading.get_ident())
    except Exception:                                          # noqa: BLE001
        return False


def clear_client(*, release_lock: bool = True) -> None:
    """Забыть клиента сессии, не завершая его.

    `disconnect` вызывает это **до** `shutdown`: состояние сессии не должно
    зависеть от того, ответил ли COM, а завершение процесса — забота
    вызывающего (`client.shutdown()`), а не сброса состояния.

    При `release_lock=True` аренде профиля даётся шанс освободиться по
    правилам библиотеки (`client.disconnect()`): живую OWNED-сессию это не
    завершает, а подтверждённо завершённую отпускает. `disconnect` передаёт
    `release_lock=False` и снимает процесс через `shutdown`, после чего
    библиотека сама отпускает аренду только при подтверждённой очистке.
    """
    global _client
    previous: Any = cast(Any, _client)
    _client = None
    bump_generation()
    if release_lock:
        _release_client_lease(previous)
        com_mutex.release()


def release_com_lock() -> str:
    """Отпустить унаследованный замок и вернуть исход `com_mutex.release`."""
    return com_mutex.release()


def _client_is_alive(client: COMClient) -> bool:
    """Жив ли COM-клиент — пробным вызовом, а не флагом `connected`.

    `connected` отражает только факт состоявшегося `connect()`: после
    перезапуска или падения `mmain.exe` прокси остаётся «подключённым», и
    повтор подхватил бы именно его. Самый дешёвый метод интерфейса
    (`GetProcessID`) отвечает на настоящий вопрос — отвечает ли сервер.
    """
    try:
        client.get_process_id()
    except _COM_DEAD_ERRORS:
        return False
    return True


def _drop_dead_session(*, release_lock: bool = True) -> None:
    """Сбросить состояние сессии, привязанное к мёртвому COM-клиенту.

    Одна точка на три места (`ensure_client`, `ensure_project`,
    `ensure_pack`): клиент, проект и пакет указывают в один и тот же мёртвый
    прокси, и сбрасывать их порознь — значит однажды забыть одно из трёх.
    Линии уходят вместе с проектом (`set_project`) — смена проекта и сброс
    линий остаются одной операцией.

    `release_lock=True` передаёт аренду профиля библиотеке: мёртвый клиент
    закрывается `shutdown()` (он завершает свой OWNED-процесс и отпускает
    аренду только при подтверждённой очистке), а `disconnect()` остаётся
    запасным путём для клиентов без `shutdown`. `release_lock=False` нужен
    спасательному пути: замок держит зависший COM-поток, и из чужого
    потока его не снимают.
    """
    global _client
    previous: Any = cast(Any, _client)
    set_project(None)
    set_pack(None)
    _client = None
    if release_lock:
        _shutdown_dead_client(previous)
        com_mutex.release()


def reset_session(*, release_lock: bool = True) -> None:
    """Сбросить сессию по требованию спасательного пути (без COM).

    Отдельное имя для `runtime._force_rescue`: спасательный путь живёт в
    `runtime`, а сброс состояния - здесь, одной точкой с `_drop_dead_session`.
    """
    _drop_dead_session(release_lock=release_lock)


def ensure_client() -> COMClient:
    """Подключиться к COM-серверу (лениво), не отдав мёртвый клиент.

    Мёртвый клиент сбрасывается вместе с проектом и пакетом
    (`_drop_dead_session`): проект держит **собственный** `_client`
    (создаётся с ним в `from_template`/`open`), поэтому подмена только
    `session._client` оставила бы проект на мёртвом прокси, а его
    COM-идентификаторы после смены сервера всё равно недействительны.

    Подключение принимается **только в свой процесс** (`_require_owned`):
    `CreateObject` умеет подключаться к уже запущенному экземпляру — в том
    числе открытому человеком, — а инструменты сервера закрывают проекты и
    переключают страницы, и работать в чужой сессии нельзя.
    """
    global _client
    require_com("ensure_client", "создание COM-клиента запрещено политикой")
    if _client is not None and not _client_is_alive(_client):
        _drop_dead_session()
    if _client is None:
        # Профиль общий; единая аренда берётся в COMClient.connect()
        # (ProfileLease библиотеки), без параллельного com_mutex MCP.
        try:
            candidate = COMClient(silent_mode=True).connect()
            _require_owned(candidate)
        except Exception as exc:
            from simintech_api.headless import ProfileBusyError

            if isinstance(exc, ProfileBusyError):
                holder = (
                    f" (PID держателя {exc.holder_pid})"
                    if exc.holder_pid is not None else ""
                )
                raise ToolError(
                    f"COM-сессия занята другим клиентом{holder}: {exc}. "
                    f"Чужой процесс и его замок не тронуты."
                ) from exc
            raise
        _client = candidate
    return _client


def _require_owned(client: COMClient) -> None:
    """Отказать, если COM-сессия не наша; кандидата отпустить.

    Владение определяет сама библиотека (`simintech-code` v0.11.0) снимками
    `mmain.exe` до и после `CreateObject` (замеры 02.10.2026): запущенный
    вручную (GUI) SimInTech принимает подключение, COM-экземпляры
    (`-Embedding`) не переиспользуются. `EXTERNAL` — подключились к чужому
    процессу: инструменты сервера закрывали бы проекты пользователя
    (`replace_project`) и завершали бы его процессы. `UNKNOWN` — владение
    подтвердить не удалось; «неизвестно» — тоже не разрешение (fail closed).

    В обоих случаях кандидат отпускается (`disconnect` — только наша ссылка;
    чужой процесс не тронут и не перенастроен: session-wide флаги библиотека
    ставит лишь OWNED-сессии), и сервер **отказывает**, а не поднимает
    второй экземпляр втайне. Рецепты у отказов разные: EXTERNAL — «закройте
    SimInTech» (подключились к чужому процессу), UNKNOWN — «повторите»
    (снимок мог быть разовым сбоем): «закройте SimInTech» на сбое снимка —
    тупик, закрывать может быть нечего (ревью #41).
    """
    if client.ownership is SessionOwnership.OWNED:
        return
    pid = client.session_pid
    ownership = client.ownership.value
    external = client.ownership is SessionOwnership.EXTERNAL
    client.disconnect()
    if external:
        raise ToolError(
            f"COM-сессия не наша (ownership={ownership}, PID={pid}): "
            f"CreateObject подключился к уже запущенному SimInTech — "
            f"вероятно, открытому человеком. MCP работает только со своим "
            f"экземпляром SimInTech: его инструменты создают и закрывают "
            f"проекты, а в чужой сессии это разрушило бы работу "
            f"пользователя. Закройте SimInTech на этой машине и повторите — "
            f"сервер поднимет собственный экземпляр. Чужой процесс не "
            f"тронут.")
    raise ToolError(
        f"COM-сессия не наша (ownership={ownership}, PID={pid}): владение "
        f"подтвердить не удалось — снимки процессов не увидели этот PID ни "
        f"до подключения, ни после. «Неизвестно» — не разрешение: "
        f"завершать процесс, чьё владение не подтверждено, нельзя. "
        f"Возможен разовый сбой снимка — повторите вызов; если он был "
        f"разовым, сервер поднимет собственный экземпляр. Процесс с "
        f"PID {pid} не тронут: если это экземпляр этой попытки, он мог "
        f"остаться жить.")


def ensure_project() -> Project:
    """Текущий проект — с проверкой, что COM ещё отвечает.

    Пробник тот же, что в `ensure_client` (`GetProcessID`), и нужен здесь по
    той же причине: флаг `connected` переживает смерть `mmain.exe`, а проект
    держит **собственный** клиент. Без этой проверки переподключались бы только
    `create_project`, `open_project` и `status`, а остальные COM-инструменты
    (`list_blocks`, `run`, `set_signal`, …) отдавали бы сырой `ComCallError` из
    недр библиотеки — по тексту неотличимый от «просто не повезло».

    Мёртвый проект сбрасывается вместе с клиентом (`set_project(None)`): его
    COM-идентификаторы после смены сервера недействительны, а линии живут ровно
    столько же, сколько проект. Отказ называет причину и рецепт, а не
    «Нет открытого проекта»: клиент иначе решил бы, что проект не создавали.
    """
    require_com("ensure_project", "доступ к текущему проекту требует COM")
    if _client is not None and not _client_is_alive(_client):
        _drop_dead_session()
        raise ToolError(
            "Соединение с SimInTech потеряно: mmain.exe не отвечает (пробный "
            "COM-вызов не прошёл). Состояние сессии сброшено — текущий проект "
            "и созданные в нём линии закрыты. Перезапустите mmain.exe и "
            "создайте или откройте проект заново (`create_project` / "
            "`open_project`): повторять вызов без этого бессмысленно — без "
            "переподключения любой COM-инструмент откажет так же.")
    if _project is None:
        raise ToolError("Нет открытого проекта. Сначала вызовите create_project")
    return _project


def show_form_for_snapshot(project: Optional[Any] = None) -> None:
    """Показать форму проекта перед выгрузкой `.xprt` (`FormShow`).

    `SaveProjectXML` из скрытой формы mmain.exe 2.26.9.29 может зависнуть
    или упасть с 0xc0000005, оставляя нулевой файл снимка. Поэтому путь
    снимков и контура (`ScriptBridge._dump_records`, `ProjectSnapshot`)
    показывает форму до выгрузки, как это уже делают `save_project` и
    снимок IR. Фейки без `show_form` пропускаются.
    """
    target = project if project is not None else ensure_project()
    show = getattr(target, "show_form", None)
    if callable(show):
        show()


def _file_stamp(path: Optional[str]) -> Optional[Tuple[int, int]]:
    """Отпечаток файла проекта: (время правки, размер); None - нет файла.

    Хеш здесь не считается: проверка идёт на чтениях, а проект бывает в
    десятки мегабайт. Метка и размер ловят обычное сохранение; совпадение
    обеих при изменённом содержимом остаётся непойманным (грубая ФС,
    сетевой share). Это названо в `file_changed_on_disk`; `save_project`
    для вердикта о записи считает хеш отдельно.
    """
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _path_key(path: str) -> str:
    """Ключ пути для отпечатков: абсолютный и без регистра на Windows."""
    return os.path.normcase(os.path.abspath(path))


def _remember_path(path: str,
                   stamp: Optional[Tuple[int, int]] = None) -> None:
    """Запомнить отпечаток известного файла сессии (не больше восьми путей)."""
    if stamp is None:
        stamp = _file_stamp(path)
    if stamp is None:
        return
    key = _path_key(path)
    _known_stamps.pop(key, None)
    _known_stamps[key] = stamp
    while len(_known_stamps) > MAX_KNOWN_FILE_PATHS:
        _known_stamps.pop(next(iter(_known_stamps)))


def _forget_file_stamp() -> None:
    """Забыть отпечаток текущего файла: перечитывание не доказано.

    `replace_project` вызывает это при совпавшем COM id: отличить «файл
    перечитан» от «вернулся уже открытый проект» нечем, и отпечаток,
    снятый с файла, выдавал бы память за свежую.
    """
    global _project_stamp
    _project_stamp = None
    if _project_path:
        _known_stamps.pop(_path_key(_project_path), None)


def set_project(project: Optional[Project],
                source_path: Optional[str] = None) -> None:
    """Сделать проект текущим — единственное место, где он меняется.

    Линии принадлежат проекту: их COM-идентификаторы после смены проекта
    указывают в никуда, поэтому `WIRES` сбрасывается здесь же. Пока проект
    присваивался в нескольких местах, инвариант «линии живут ровно столько
    же, сколько проект» держался на соглашении — и одного нового инструмента
    хватило бы, чтобы `layout_place` начал двигать блоки по мёртвым линиям.
    Отдельная линия уходит из реестра и раньше смены проекта — точечно, через
    `forget_wire` (`disconnect_wire`); здесь сбрасывается всё сразу.
    Переменная `_project` остаётся на месте: на неё опираются тесты.

    Args:
        project: новый текущий проект (None — сброс состояния).
        source_path: файл, из которого проект открыт; None — проект создан, а
            не открыт (тогда настроек рядом с ним нет).
    """
    global _project, _project_path, _project_stamp, _unsaved
    bump_generation()
    _project = project
    _project_path = source_path
    _project_stamp = _file_stamp(source_path)
    _known_stamps.clear()
    if source_path:
        _remember_path(source_path, _project_stamp)
    WIRES.clear()
    # Курсор порционного обхода фитов — тоже про страницы проекта: после
    # смены проекта id страниц указывают в никуда.
    _FIT_RESUME.clear()
    # Флаг несохранённых правок — про текущий проект: смена проекта (и его
    # сброс) его снимает, как и линии: оба живут ровно столько же.
    _unsaved = False
    # Снимки Model IR привязаны к проекту: смена проекта их обесценивает.
    from . import model_store
    model_store.invalidate_project()
    model_store.bump_generation()


def opened_from() -> Optional[str]:
    """Путь, из которого открыт текущий проект, если он открыт из файла."""
    return _project_path


def file_changed_on_disk() -> Optional[bool]:
    """Изменился ли файл проекта после открытия или сохранения.

    True - время правки или размер разошлись, либо файл пропал: проект в
    памяти мог отстать от диска. False - отпечаток совпал. None - судить
    нечем: проект создан из шаблона, файл не назван или отпечаток не снят.

    Это предупреждение, а не гарантия свежести. Правка с той же меткой и
    размером на ФС с грубым временем не ловится; среда может вернуть уже
    открытый проект на `OpenProject`, и тогда `replace_project` при
    совпавшем id забывает отпечаток, а функция возвращает None, а не False.
    Надёжный рецепт чтения чужой правки - `close_project` и `open_project`.
    """
    if not _project_path or _project_stamp is None:
        return None
    current = _file_stamp(_project_path)
    if current is None:
        return True
    return current != _project_stamp


def path_changed_on_disk(path: str) -> Optional[bool]:
    """Изменился ли известный файл сессии: открытый или сохранённый.

    `save_project` зовёт это для целевого пути: после сохранения в другой
    файл текущий источник меняется, но прежний открытый файл остаётся
    известным, и сохранять поверх него без перечитывания нельзя. None -
    путь не входит в известные или отпечаток не снят.
    """
    stamp = _known_stamps.get(_path_key(path))
    if stamp is None:
        return None
    current = _file_stamp(path)
    if current is None:
        return True
    return current != stamp


def forget_wire(wire_id: int) -> None:
    """Убрать из реестра запись о снятой линии.

    Реестр жил по правилу «линии живут ровно столько же, сколько проект» —
    пока линию нельзя было снять. `disconnect_wire` снимает её, не трогая
    проект, и реестр обязан это пережить: `layout_place` выравнивает блоки по
    парам концов линий сессии, и запись о снятой связи осталась бы в расчёте
    расстановки линией, которой в модели нет, а отчёты считали бы её живой.
    """
    WIRES[:] = [record for record in WIRES
                if getattr(record[0], "id", None) != wire_id]


def project_label() -> str:
    """Имя текущего проекта для ответов инструментов.

    Открытый из файла называется **именем файла** — по нему проект и находят,
    каталог в ответе только мешал бы, — а созданный из шаблона имени не имеет
    (переименование через COM недоступно) и называется так. Идентификатор
    добавляется к любой форме: два проекта с одинаковым именем файла
    различимы только по нему. Это имя ответы правок приводят как адресата:
    проект — скрытое состояние сессии, и без метки импорт уходит не в тот
    проект молча (issue #18, живой случай 01.10.2026).

    Пустая строка — проекта нет; подставлять туда «None» в ответах нельзя.
    """
    if _project is None:
        return ""
    # None и пустая строка — разные состояния: None — проект создан (файла
    # нет), "" — файл у проекта есть, но среда его не назвала (так выглядит
    # участник пакета при пустом `GetOpenedFileName`). Свалить оба в «проект
    # из шаблона» — назвать файловый проект шаблонным во всех ответах правок
    # (ревью mcp#25).
    if _project_path is None:
        name = "проект из шаблона"
    elif not _project_path:
        name = "источник файла не назван"
    else:
        # Обратный слэш — разделитель путей Windows, а тесты идут и на Linux:
        # `posixpath.basename` его не режет, и метка осталась бы полным путём.
        name = os.path.basename(_project_path.replace("\\", "/"))
    return f"«{name}» (id={_project.id})"


def mark_mutated() -> None:
    """Запомнить, что текущий проект правили после последнего сохранения.

    Единственный вызывающий — `runtime._append_mutation_note`: каждая
    успешная правка помечена `mutates_project=True`, и второй точки, где
    счёт пополнялся бы, быть не должно — иначе он разошёлся бы с контрактом
    правок (issue #18).
    """
    global _unsaved
    _unsaved = True
    bump_generation()
    from . import model_store
    model_store.bump_generation()


def unsaved_changes() -> bool:
    """Были ли у текущего проекта несохранённые правки (см. `_unsaved`)."""
    return _unsaved


def clear_unsaved() -> None:
    """Снять пометку несохранённых правок — файл записан (`save_project`)."""
    global _unsaved
    _unsaved = False


def note_saved(path: str) -> None:
    """Запомнить файл, в который сохранён текущий проект.

    COM-имя (`GetOpenedFileName`) у проекта из шаблона остаётся именем
    шаблона, а `SaveProjectBinary`/`SaveProjectXML` его не меняют. Для меток,
    `opened_from` и `reload_project` источник истины - путь, который записал
    `save_project`. Реестр линий и снимки Model IR не сбрасываются: проект
    остаётся тем же.
    """
    global _project_path, _project_stamp
    _project_path = path
    _project_stamp = _file_stamp(path)
    _remember_path(path, _project_stamp)


def mutation_note() -> str:
    """Хвост ответа мутирующего инструмента: куда внесены и что не сохранено.

    Пустая строка — проекта нет: в этом состоянии мутирующие инструменты
    отказывают раньше (`ensure_project`), и хвост был бы ложью. Ставит его
    обвязка (`runtime.com_threaded(mutates_project=True)`), а не каждый
    инструмент по отдельности, — иначе новый мутирующий инструмент молча
    выпал бы из контракта.

    Строка про несохранённость **постоянна**, и это не оговорка: сразу после
    правки она истинна по определению — правку ещё не записали, и записать
    её может `save_project`, а откатить `reload_project` (issue #18: «есть
    несохранённые изменения» должно быть видно в том же ответе, где правка).
    """
    label = project_label()
    if not label:
        return ""
    return (f"\nИзменения внесены в: {label}"
            f"\nНе сохранено: `save_project` запишет, `reload_project` откатит.")


class ReplaceNote(str):
    """Примечание о смене проекта — строка со «сдачей» о закрытии прежнего.

    Ответы инструментов вставляют примечание в текст как есть, поэтому оно
    остаётся строкой (f-строки и проверки `in` подкласс видят как строку);
    машинный признак `previous_closed` читает один `reload_project`. Только он
    добавляет к примечанию утверждение о судьбе несохранённых правок, и при
    неудавшемся закрытии прежнего экземпляра «правки отброшены» было бы ложью
    ровно того класса, что закрыт гвардом по совпавшему id (находка ревью
    04.10.2026): прежний проект остался бы жить с этими правками.
    """

    #: Закрытие прежнего экземпляра выполнено (не пропущено и не сорвалось).
    previous_closed: bool

    def __new__(cls, note: str, *, previous_closed: bool) -> "ReplaceNote":
        instance = super().__new__(cls, note)
        instance.previous_closed = previous_closed
        return instance


def replace_project(project: Project,
                    source_path: Optional[str] = None,
                    header: str = "ТЕКУЩИЙ ПРОЕКТ СМЕНИЛСЯ") -> ReplaceNote:
    """Сделать проект текущим, закрыв предыдущий.

    Без этого `create_project`/`open_project` копили бы открытые проекты внутри
    `mmain.exe`: старые оставались бы жить со своими слоями, настройками
    расчёта и базой сигналов, а инструменты молча работали бы с последним.

    **Участник открытого пакета не закрывается.** `CloseProject` участника
    исключает его из состава пакета (живой замер 01.10.2026: состав 2 → 1), а
    смена текущего проекта — не операция над составом. Такой проект остаётся
    в пакете и жить продолжает; ответ называет это явно.

    **Проект с тем же id тоже не закрывается.** Среда переиспользует COM id:
    при совпадении `previous.id == project.id` закрытие пропускается —
    `CloseProject` по «прежнему» ударил бы по ТЕКУЩЕМУ проекту (живой замер
    04.10.2026: сессия отвечает «успешно», а дальше «SaveProjectXML: успех без
    файла» и Access Violation в `FormShow`). Это нормальный путь, а не
    исключение; примечание ответа называет причину.

    Args:
        project: новый текущий проект.
        source_path: файл, из которого проект открыт (см. `set_project`).
        header: зачин примечания о смене. По умолчанию «ТЕКУЧИЙ ПРОЕКТ
            СМЕНИЛСЯ»; `reload_project` передаёт «…ПЕРЕОТКРЫТ ИЗ ФАЙЛА» —
            для него «сменился» было бы правдой с оговоркой (тот же файл,
            новый экземпляр), и зачин обязан называть событие точно.

    Returns:
        `ReplaceNote`: пустая строка, если менять было нечего; иначе —
        примечание для ответа инструмента, где **смена проекта называется
        явно** («было … → стало …», issue #18), а неудавшееся закрытие
        предыдущего — предупреждением: самоцель функции не достигнута, и об
        этом нельзя молчать (проект остался жить в `mmain.exe`). Машинный
        признак `previous_closed` отличает выполненное закрытие от
        пропущенного (гвард по id, участник пакета) и сорвавшегося.
    """
    previous = _project
    previous_label = project_label()
    membership = pack_membership() if previous is not None else False
    # Смена проекта и сброс линий — одна операция (`set_project`): линии
    # принадлежат предыдущему проекту, их идентификаторы после смены
    # указывают в никуда.
    set_project(project, source_path)
    if previous is None or previous is project:
        return ReplaceNote("", previous_closed=False)
    switch = (f"\n{header}: было {previous_label} → "
              f"стало {project_label()}.")
    if previous.id == project.id:
        # Среда переиспользует COM id: только что открытый проект может
        # получить id прежнего — «прежний» и «новый» тогда один объект среды,
        # и `CloseProject` бьёт по ТЕКУЩЕМУ проекту. Живой замер 04.10.2026
        # (минимум вендорского дефекта): такое закрытие выглядит успешным, а
        # сессия после него сломана — уже не пишет («SaveProjectXML: успех,
        # файла нет»), следующий `save_project` падает Access Violation в
        # `FormShow` (0x15B2C70 — инструментный слой; в api-репро 0x15B2C08,
        # полоса 15B2Cxx). Закрытие пропускаем и говорим об этом:
        # молчание вернуло бы тот же отказ без объяснения.
        _forget_file_stamp()
        return ReplaceNote(
            switch + (f" Прежний проект имеет тот же id ({project.id}), "
                      "что новый: среда переиспользовала идентификатор — "
                      "закрытие прежнего пропущено, иначе оно ударило бы "
                      "по текущему проекту."), previous_closed=False)
    if membership is not False:
        # `None` (состав пака не читается) — тот же запрет, что и «участник»:
        # молча закрыть нельзя, иначе сбой чтения сам отключает защиту.
        if membership is None:
            return ReplaceNote(
                switch + (" Принадлежность прежнего проекта к открытому "
                          "пакету проверить не удалось (состав пака не "
                          "читается): проект оставлен открытым — закрытие "
                          "участника исключило бы его из состава пакета."),
                previous_closed=False)
        return ReplaceNote(
            switch + (" Прежний проект — участник открытого пакета: он "
                      "оставлен в пакете, а не закрыт (закрытие исключило "
                      "бы его из состава пакета)."), previous_closed=False)
    warning = ""
    try:
        previous.close()
    except Exception as exc:                                  # noqa: BLE001
        if is_fatal_com_error(exc):
            mark_com_degraded(
                f"CloseProject прежнего проекта {previous_label}: {exc}")
            raise ToolError(
                f"Прежний проект не закрылся: {exc}. Новый проект "
                f"{project_label()} открыт, но сессия mmain небезопасна: "
                "старый проект мог остаться открытым, сцена повреждена, и "
                "следующие COM-вызовы могут снова упасть. Выполните "
                "`disconnect` и откройте новый проект в свежем процессе."
            ) from exc
        warning = (f" ВНИМАНИЕ: предыдущий проект закрыть не удалось "
                   f"({type(exc).__name__}: {exc}) — он мог остаться открытым "
                   f"в SimInTech.")
    # Смена — событие сессии: без её названия агент узнаёт о ней только по
    # косвенному признаку (счётчику объектов в следующем ответе).
    return ReplaceNote(switch + warning, previous_closed=not warning)


# ─── Пакет проектов ───────────────────────────────────────────────


def ensure_pack() -> Pack:
    """Текущий пакет сессии — с проверкой, что COM ещё отвечает.

    Пробник тот же, что в `ensure_project` (`GetProcessID`), и нужен по той
    же причине: флаг `connected` переживает смерть `mmain.exe`, а пакет держит
    тот же мёртвый прокси. Мёртвый клиент сбрасывает сессию вместе с пакетом;
    отказ называет это, а не только «пакета нет»: клиент иначе решил бы, что
    пакет не открывали.
    """
    require_com("ensure_pack", "доступ к текущему пакету требует COM")
    if _client is not None and not _client_is_alive(_client):
        _drop_dead_session()
        raise ToolError(
            "Соединение с SimInTech потеряно: mmain.exe не отвечает (пробный "
            "COM-вызов не прошёл). Состояние сессии сброшено — пакет и "
            "текущий проект закрыты. Перезапустите mmain.exe и откройте пакет "
            "заново (`open_pack`): повторять вызов без этого бессмысленно.")
    if _pack is None:
        raise ToolError("Нет открытого пакета. Сначала вызовите open_pack")
    return _pack


def set_pack(pack: Optional[Pack], source_path: Optional[str] = None) -> None:
    """Сделать пакет текущим — единственное место, где он меняется.

    Линии пакет не трогает: они принадлежат текущему проекту, и смена проекта
    происходит не здесь (см. `set_project`). А вот текущий проект пакет
    уносит с собой: его участники закрываются вместе с пакетом (живой замер
    01.10.2026), поэтому вызывающий обязан до или после смены позаботиться о
    `set_project(None)`, если текущий проект был участником, — за него это
    делают `replace_pack` и инструменты пакета.
    """
    global _pack, _pack_path
    _pack = pack
    _pack_path = source_path


def pack_label() -> str:
    """Имя текущего пакета для ответов: «Пакет.pak» (id=…); пусто — пакета нет."""
    if _pack is None:
        return ""
    name = (os.path.basename(_pack_path.replace("\\", "/"))
            if _pack_path else "пакет")
    return f"«{name}» (id={_pack.id})"


def _pack_member_ids() -> Optional[List[int]]:
    """Идентификаторы участников текущего пакета.

    `None` — состав прочитать не удалось: идентификаторы участников среда
    выдаёт заново после изменений состава (замер 01.10.2026), и запрос к
    подпорченному пакету может отказать. Отличить «не участник» от «не смогли
    прочитать» важно: на первом строится защита участника в `replace_project`,
    и молчаливое «пусто» закрыло бы участника, исключив его из пакета.
    Сбой чтения других путей не ломает — вызывающие трактуют `None` как
    «неизвестно».
    """
    if _pack is None:
        return []
    try:
        return list(_pack.project_ids())
    except Exception:                                         # noqa: BLE001
        return None


def pack_membership() -> Optional[bool]:
    """Участие текущего проекта в открытом пакете сессии: True / False / None.

    `None` — состав пакета прочитать не удалось, и «участник» от «не
    участник» отличить нечем. Вызывающие обязаны трактовать `None` как
    «нельзя исключить» (fail-closed): закрывающие операции над таким проектом
    не выполняются — `CloseProject` участника исключает его из состава (замер
    01.10.2026), — а сброс состояния текущего проекта после закрытия пакета
    выполняется: неизвестно, жив ли проект, а мёртвый идентификатор в сессии
    хуже сброшенного. Обычное `bool` здесь означало бы, что сбой чтения
    состава сам отключает защиту — ровно в том случае, ради которого она
    заведена (ревью mcp#25).
    """
    if _pack is None or _project is None:
        return False
    ids = _pack_member_ids()
    if ids is None:
        return None
    return _project.id in ids


def replace_pack(pack: Pack, source_path: Optional[str] = None) -> str:
    """Сделать пакет текущим, закрыв предыдущий.

    Открытие второго пакета того же файла создаёт **второй** пакет, а не
    возвращает прежний (живой замер 01.10.2026: id другой) — без этого
    закрытия пакеты копились бы в `mmain.exe`, как раньше проекты.

    Если текущий проект — участник закрываемого пакета, он закрывается
    вместе с пакетом, и состояние текущего проекта сбрасывается: иначе сессия
    держала бы проект с мёртвым идентификатором.

    Returns:
        Пустая строка, если менять было нечего; иначе — примечание для ответа:
        смена пакета называется явно, сбой закрытия прежнего — предупреждением.
    """
    previous = _pack
    previous_label = pack_label()
    membership = pack_membership() if previous is not None else False
    set_pack(pack, source_path)
    if previous is None or previous is pack:
        return ""
    switch = (f"\nПАКЕТ СМЕНИЛСЯ: было {previous_label} → "
              f"стало {pack_label()}.")
    warning = ""
    closed = False
    try:
        previous.close()
        closed = True
    except Exception as exc:                                  # noqa: BLE001
        warning = (f" ВНИМАНИЕ: предыдущий пакет закрыть не удалось "
                   f"({type(exc).__name__}: {exc}) — он мог остаться открытым "
                   f"в SimInTech.")
    # Сброс текущего проекта — только по факту закрытия пакета: уверение
    # «закрыт вместе с пакетом» рядом с предупреждением «пакет закрыть не
    # удалось» — противоречие, и оно уже случалось (ревью mcp#25).
    if closed and membership is not False:
        set_project(None)
        if membership is None:
            switch += (" Принадлежность текущего проекта к закрытому пакету "
                       "проверить не удалось; текущий проект сброшен на "
                       "всякий случай: текущего проекта больше нет.")
        else:
            switch += (" Текущий проект — участник закрытого пакета — закрыт "
                       "вместе с ним: текущего проекта больше нет.")
    elif not closed and membership is True:
        switch += (" Текущий проект — участник пакета, который закрыть не "
                   "удалось: проект мог остаться открытым вместе с пакетом.")
    return switch + warning
