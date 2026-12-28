"""Инструменты жизненного цикла проекта: открыть, сохранить, закрыть.

`create_project` и `open_project` идут через `session.replace_project`, который
закрывает предыдущий проект: иначе они копились бы внутри `mmain.exe`.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, Optional, cast

from fastmcp.exceptions import ToolError
from simintech_api import Project

from .. import execution, runtime, session
from ..app import mcp

from .project_save import (
    FileState as _FileState,
    PRT_VISIBLE_OFFSET as _PRT_VISIBLE_OFFSET,
    VISIBLE_HEAD_BYTES as _VISIBLE_HEAD_BYTES,
    WINDOWS_INVALID as _WINDOWS_INVALID,
    WINDOWS_RESERVED as _WINDOWS_RESERVED,
    XPRT_VISIBLE_RE as _XPRT_VISIBLE_RE,
    UnverifiedSave as _UnverifiedSave,
    check_save_target as _check_save_target,
    file_state as _file_state,
    refuse_external_change as _refuse_external_change,
    refuse_format_extension_mismatch as _refuse_format_extension_mismatch,
    remove_quietly as _remove_quietly,
    require_visible as _require_visible,
    same_file as _same_file,
    save_preflight as _save_preflight,
    temp_save_path as _temp_save_path,
    verify_saved as _verify_saved,
    visible_flag as _visible_flag,
)

#: Реэкспорт помощников сохранения (они живут в `project_save`): прежние
#: точки импорта и атрибуты модуля остаются на месте. Имена в `__all__`
#: pyright и pyflakes не считают неиспользованным импортом.
__all__ = [
    "close_project",
    "create_project",
    "disconnect",
    "get_project_config",
    "open_project",
    "project_network_role",
    "reload_project",
    "save_project",
    "set_calc_time",
    "set_project_config",
    "status",
    "_FileState",
    "_PRT_VISIBLE_OFFSET",
    "_VISIBLE_HEAD_BYTES",
    "_WINDOWS_INVALID",
    "_WINDOWS_RESERVED",
    "_XPRT_VISIBLE_RE",
    "_UnverifiedSave",
    "_check_save_target",
    "_file_state",
    "_refuse_external_change",
    "_refuse_format_extension_mismatch",
    "_remove_quietly",
    "_require_visible",
    "_same_file",
    "_save_preflight",
    "_temp_save_path",
    "_verify_saved",
    "_visible_flag",
]


# ─── Подключение ──────────────────────────────────────────────────

@mcp.tool(title="Статус подключения к SimInTech", annotations={"readOnlyHint": True})
@runtime.com_threaded
def status() -> str:
    """Пассивно показать режим исполнения и состояние известной сессии.

    Инструмент не создаёт `COMClient`, не подключается и не поднимает
    `mmain.exe`: он называет режим исполнения, платформу и состояние уже
    открытой сессии или проекта, если они есть. Для активной проверки COM
    служит `doctor(connect=True)` в режиме, разрешающем COM.
    """
    policy = execution.current_policy()
    state = execution.session_snapshot()
    lines = [
        f"Режим исполнения: {policy.describe()}",
        f"Платформа: {sys.platform}",
    ]
    if sys.platform != "win32":
        lines.append("COM SimInTech доступен только на Windows")
    if state["has_client"]:
        lines.append(
            f"Активная сессия: COM-клиент открыт (PID={state['client_pid']}, "
            f"ownership={state['ownership']}, "
            f"connected={state['connected']}); состояние прочитано пассивно, "
            "COM не опрашивался")
    elif state["has_project"] or state["has_pack"]:
        lines.append(
            "Активная сессия: в состоянии сессии есть проект или пакет, "
            "но COM-клиент не открыт")
    else:
        lines.append(
            "Активной сессии нет: COM-клиент не создан, подключение не "
            "выполнялось")
    if state["has_project"]:
        lines.append(
            f"Проект: {state['project_label'] or 'открыт'}"
            + (f"; файл: {state['opened_from']}"
               if state["opened_from"] else "")
            + ("; есть несохранённые правки" if state["unsaved"] else ""))
    if state["has_pack"]:
        lines.append(f"Пакет: {state['pack_label'] or 'открыт'}")
    if state["degraded"]:
        lines.append(f"COM-сессия небезопасна: {state['degraded']}")
    if state["lock_held"]:
        lines.append("Замок COM-сессии удерживается этим процессом")
    raw_lock_info: Any = state.get("profile_lock")
    lock_info: Dict[str, Any] = (
        cast(Dict[str, Any], raw_lock_info)
        if isinstance(raw_lock_info, dict) else {})
    if lock_info:
        from .. import profile_diag

        lines.append(
            "Замок профиля: "
            + profile_diag.format_lock_status(lock_info))
    workspace = execution.workspace_snapshot().get("latest")
    if workspace:
        lines.append(
            f"Рабочая ревизия: {workspace.get('origin_name') or 'файл'} "
            f"({workspace.get('origin_path')})")
        lines.append(
            f"  revision={workspace.get('revision') or '?'}, "
            f"content_hash={workspace.get('content_hash') or '?'}, "
            f"dirty={bool(workspace.get('dirty'))}, "
            f"state={workspace.get('state') or 'clean'}, "
            f"live={workspace.get('live', 'unverified')}")
    else:
        lines.append(
            "Рабочих пространств нет; live-состояние: unverified "
            "(COM не опрашивался)")
    return "\n".join(lines)


@mcp.tool(
    title="Завершить сессию",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
    },
)
@runtime.com_threaded(rescue=True)
def disconnect() -> str:
    """Завершить сессию: закрыть пакет, проект и снять свой процесс.

    Сбрасывается **всё** состояние сессии. Раньше обнулялся только клиент, а
    текущий проект оставался в глобальной переменной: следующие вызовы шли с
    мёртвым `ProjectId`.

    **Спасательный вызов** (`rescue=True`): когда COM-поток занят зависшим
    вызовом и остальные инструменты отказывают мгновенно, `disconnect`
    единственный не отсекается — он встаёт в очередь и выполняется, когда
    поток освободится. Сброс состояния (`set_pack`/`set_project`) идёт **до**
    попыток закрыть что-либо, поэтому мёртвое соединение снимается даже
    тогда, когда COM уже не отвечает (репорт fdd002 08.10.2026: `add_block`
    залип на 120 с, mmain мёртв).

    **Единственный выход из небезопасной сессии.** После фатального
    `CloseProject`/`OpenProject` (E_UNEXPECTED, AV) остальные COM-инструменты
    отказывают и требуют `disconnect`; он снимает отметку и завершает свой
    процесс. Открывать проект после этого нужно в свежем процессе.

    Пакет закрывается первым: его участники закрываются вместе с ним (живой
    замер 01.10.2026), поэтому текущий проект-участник отдельно не
    закрывается — он уже закрыт вместе с пакетом.

    Процесс снимается **управляемо** (`COMClient.shutdown`, simintech-code
    v0.11.0): отпускание последней COM-ссылки завершает сервер лишь иногда
    (замеры 02.10.2026), поэтому сессия ждёт уход процесса сессии и при
    необходимости завершает ровно его PID. Это процесс, поднятый самим
    сервером: подключение к чужому экземпляру отсекается гейтом владения
    ещё на `ensure_client`. Ответ называет процесс «завершённым» по исходу
    `shutdown` (simintech-code 0.14.0: `True` — процесс подтверждённо исчез,
    проверка живости `is_process_alive`; `False` — предупреждение «всё ещё
    жив»). Повторное сканирование снимков процессов не делается: исход
    возвращает сама библиотека.
    """
    session.clear_com_degraded()
    if (session.current_client() is None and session.current_project() is None
            and session.current_pack() is None):
        from .. import profile_diag

        lock_info = profile_diag.lock_diagnostics()
        if lock_info.get("stale_files"):
            removed = profile_diag.cleanup_stale_profile_files()
            if removed:
                return (
                    "Соединения не было; удалены устаревшие файлы замка "
                    "профиля: " + ", ".join(removed)
                    + ". Замок профиля свободен.")
        if session.profile_lock_held():
            return (
                "Без изменений: соединения не было - сбрасывать нечего. "
                "Замок COM-сессии остаётся за этим процессом: очистка "
                "ранее не подтверждена, новый запуск заблокирован до "
                "завершения своего процесса по PID.")
        if lock_info.get("mutex_held") is True:
            return (
                "Без изменений: соединения в этом процессе не было - "
                "сбрасывать нечего. Замок профиля "
                + profile_diag.format_lock_status(lock_info)
                + ". Чужой процесс и его файлы не тронуты.")
        if lock_info.get("owner_file_exists") or lock_info.get(
                "state_file_exists"):
            return (
                "Без изменений: соединения не было. Замок профиля: "
                + profile_diag.format_lock_status(lock_info))
        return "Без изменений: соединения не было — сбрасывать нечего"
    project = session.current_project()
    label = session.project_label()
    in_pack = session.pack_membership()
    pack = session.current_pack()
    pack_label = session.pack_label()
    # Пакет, проект и линии сбрасываются до попыток закрыть: состояние сессии
    # не должно зависеть от того, ответил ли COM.
    session.set_pack(None)
    session.set_project(None)
    failed = ""
    closed: list[str] = []
    pack_closed = False
    if pack is not None:
        try:
            pack.close()
            pack_closed = True
            closed.append(f"пакет {pack_label} закрыт")
        except Exception as exc:                              # noqa: BLE001
            failed += (f" ВНИМАНИЕ: пакет {pack_label} закрыть не удалось "
                       f"({type(exc).__name__}: {exc}) — он и его участники "
                       f"могли остаться открытыми в SimInTech.")
    # Прямое закрытие — только когда точно известно, что проект не участник
    # (False); при `None` (состав пакета не читается) проект не закрывается:
    # закрытие участника исключило бы его из состава (замер 01.10.2026), а
    # «неизвестно» — не разрешение.
    if project is not None and in_pack is False:
        try:
            project.close()
            closed.append(f"проект {label} закрыт")
        except Exception as exc:                              # noqa: BLE001
            # Не выдаём отказ за успех: `COMClient.disconnect()` проекты не
            # закрывает, поэтому при сбое `CloseProject` проект останется жить
            # в mmain.exe.
            failed += (f" ВНИМАНИЕ: проект закрыть не удалось "
                       f"({type(exc).__name__}: {exc}) — он мог остаться "
                       f"открытым в SimInTech.")
    elif project is not None and pack_closed:
        if in_pack:
            closed.append(f"проект {label} закрыт вместе с пакетом")
        else:
            closed.append(f"проект {label} — участие в пакете не подтверждено "
                          f"(состав не читался)")
    client = session.current_client()
    lock_kept = False
    if client is not None:
        pid = client.session_pid
        # Состояние сессии сбрасывается до shutdown, но замок остаётся до
        # подтверждённого выхода процесса: отпустить его раньше - значит
        # впустить соседний клиент рядом с ещё живым своим mmain.exe.
        session.clear_client(release_lock=False)
        # Не просто disconnect: отпускание последней COM-ссылки завершает
        # сервер лишь иногда (замеры 02.10.2026 — чаще процесс остаётся
        # жить), поэтому сессия закрывается управляемо — точечное завершение
        # своего процесса (shutdown из simintech-code 0.14.0).
        confirmed = False
        try:
            outcome = client.shutdown()
        except Exception as exc:                              # noqa: BLE001
            failed += (f" ВНИМАНИЕ: процесс mmain.exe (PID {pid}) завершить "
                       f"не удалось ({type(exc).__name__}: {exc}) — он мог "
                       f"остаться работать.")
        else:
            # «Завершён» называется по исходу `shutdown` (0.14.0: True —
            # процесс подтверждённо исчез проверкой живости, False —
            # остался или очистка не подтверждена). Любой False, даже без
            # известного pid, оставляет аренду профиля и замок за процессом.
            if outcome:
                if pid:
                    closed.append(
                        f"процесс mmain.exe (PID {pid}) завершён")
                confirmed = True
            elif pid:
                failed += (f" ВНИМАНИЕ: процесс mmain.exe (PID {pid}) "
                           f"после shutdown всё ещё жив — завершить не "
                           f"удалось; он мог остаться работать.")
            else:
                failed += (" ВНИМАНИЕ: shutdown не подтвердил завершение "
                           "процесса (PID не назван): очистка не "
                           "подтверждена, аренда профиля остаётся "
                           "занятой до сверки.")
        if confirmed:
            release_outcome = session.release_com_lock()
            if release_outcome in ("not-owner", "release-failed"):
                failed += (f" ВНИМАНИЕ: замок COM-сессии не отпущен "
                           f"({release_outcome}): состояние сброшено, "
                           f"замок остаётся за процессом; повторите "
                           f"disconnect из владеющего потока или завершите "
                           f"процесс.")
        else:
            lock_kept = True
    summary = ", ".join(closed)
    if lock_kept:
        done = ("Сессия сброшена, соединение разорвано"
                + (f": {summary}" if summary else ""))
    else:
        done = (f"Сессия завершена: {summary}, соединение разорвано"
                if summary else "Сессия завершена: соединение разорвано")
    if lock_kept:
        failed += (" Замок COM-сессии оставлен за процессом: очистка "
                   "mmain.exe не подтверждена (fail-closed), новый запуск "
                   "заблокирован до завершения процесса по PID.")
    return done + failed


# ─── Проекты ──────────────────────────────────────────────────────

@mcp.tool(title="Создать проект", annotations={"readOnlyHint": False})
@runtime.com_threaded
def create_project(project_hint: str = "model",
                   end_time: Optional[float] = None) -> str:
    """Создать новый проект SimInTech из шаблона «пустой модели».

    Проект создаётся из шаблона поставки (`Схема модели общего вида.prt`), а не
    через `NewProject`: пустой проект не считает — в нём нет расчётного слоя и
    настроек расчёта, поэтому модельное время не растёт ни через `run`, ни
    через `step`, хотя вызовы и возвращают успех. Особенности среды —
    `simintech-code/docs/reference/com_api_inventory.md`, §18.

    Предыдущий открытый проект закрывается: иначе они копились бы внутри
    `mmain.exe`. Смена текущего проекта называется в ответе явно («было …
    → стало …», issue #18).

    **Совпавший id не подтверждает создание.** Среда переиспользует COM id.
    Отличить новый проект от прежнего по имени файла нельзя: у проекта из
    шаблона `GetOpenedFileName` равно имени шаблона, у `NewProject` -
    `Noname.prt`, а `SaveProjectBinary`/`SaveProjectXML` имя открытого файла не
    меняют (живой замер 02.11.2026). Поэтому при совпадении id инструмент
    отказывает и не утверждает «создан»: закройте прежний проект и повторите.

    **Состав страницы не читается намеренно.** `get_blocks` активирует
    страницу (`SetCurrentPage`), а после `save_project` это ровно тот паттерн,
    который даёт деградацию сцены mmain. Сверки состава здесь нет; цена
    точности выше, чем риск потерять сессию.

    Args:
        project_hint: подсказка для сообщения. Имя проекта задаёт среда,
            переименование через COM недоступно.
        end_time: конечное время расчёта в секундах (> 0); по умолчанию — из
            шаблона (10 с). Меняется инструментом `set_calc_time`.
    """
    # Проверяем до открытия шаблона: иначе неверное значение оставило бы
    # созданный проект висеть в mmain.exe — он не попал бы ни в состояние сессии,
    # ни в закрытие.
    if end_time is not None and end_time <= 0:
        raise ToolError("end_time должен быть положительным числом секунд")

    client = session.ensure_client()
    previous = session.current_project()
    prj = Project.from_template(client)
    if previous is not None and previous.id == prj.id:
        # Тот же id: отличить новый проект от прежнего нечем, а закрывать
        # «прежний» нельзя - это тот же объект среды. Отказ fail-closed.
        raise ToolError(
            f"Новый проект не подтверждён: среда вернула прежний id "
            f"({prj.id}). Отличить новый проект от прежнего по имени файла "
            f"нельзя: у проекта из шаблона оно равно имени шаблона. Прежний "
            f"проект не закрыт и не изменён. Закройте его (`close_project`; "
            f"участник пакета - `close_pack`) и повторите `create_project`.")
    replaced = session.replace_project(prj)
    if end_time is not None:
        prj.set_calc_end_time(end_time)
    tail = (f", время расчёта {end_time} с" if end_time is not None
            else ", время расчёта — из шаблона (10 с)")
    return (f"Проект '{project_hint}' создан из шаблона (id={prj.id}){tail}."
            + replaced)


@mcp.tool(title="Задать время расчёта", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def set_calc_time(seconds: float) -> str:
    """Задать конечное время расчёта проекта (`endtime` расчётного слоя).

    Расчёт идёт до этого момента; `run(to_time=…)` не может уйти за него.

    Args:
        seconds: конечное время расчёта в секундах (> 0).
    """
    session.ensure_project().set_calc_end_time(seconds)
    return f"Время расчёта: {seconds} с"


@mcp.tool(title="Открыть проект", annotations={"readOnlyHint": False})
@runtime.com_threaded
def open_project(path: str) -> str:
    """Открыть существующий проект SimInTech (.prt/.xprt).

    Предыдущий открытый проект закрывается (см. `create_project`), и ответ
    называет это явно: «было … → стало …» — вместе с именем открытого файла.
    Смена текущего проекта — событие сессии, и молчание о ней стоило живой
    ошибки (issue #18: импорт ушёл в проект, снятый ради образца).

    **Путь проверяется до COM.** `OpenProject` на несуществующем пути
    возвращает ненулевой id: среда показывает модальное «Cannot open
    file…», а наружу это не выходит — `GetOpenedFileName` такого проекта
    возвращает **тот же несуществующий путь**, и отличить промах от успеха
    по COM нечем (живой замер 03.10.2026). Без проверки инструмент
    отчитывался бы «Проект открыт», а агент работал бы с пустым
    проектом-фантомом, пока промах не всплывёт в GUI.

    **Путь — абсолютный и полностью определённый.** Относительный проверка
    раскрыла бы от рабочего каталога процесса сервера, а среда раскрывает
    его от своего: на этом они расходятся, и предпроверка либо пропустила
    бы мимо себя чужой файл, либо отказала бы там, где среда открыла бы.
    Тот же расход есть у Windows-пути **без диска** (`\\foo\\m.prt`
    абсолютен, но каждый процесс раскрывает его от своего текущего диска),
    поэтому путь нормализуется, и в COM уходит уже полностью определённый:
    что проверили — то и откроется. Существующий «не-проектный» файл
    (`.mgr` поставки и т.п.) среда отвергает сама — `OpenProject` возвращает
    0, и библиотека отказывает (живой замер 03.10.2026), — поэтому проверки
    существования и абсолютности достаточно.

    **Фатальный сбой закрытия.** Если `CloseProject` прежнего проекта вернул
    E_UNEXPECTED (0x8000FFFF, «Разрушительный сбой», обычно AV), новый
    проект уже открыт, но сессия mmain небезопасна: старый мог остаться
    открытым, сцена повреждена. Ответ: отказ, а не предупреждение в успехе:
    дальше нужен `disconnect` и открытие в свежем процессе, повторять
    переключение в этом процессе нельзя. Если не открылся новый проект,
    прежний остаётся текущим, и отказ называет это отдельно.

    Args:
        path: путь к файлу .prt/.xprt (абсолютный, на машине сервера).
    """
    if not os.path.isabs(path):
        raise ToolError(
            f"Путь «{path}» не абсолютный: относительный раскрывался бы от "
            f"рабочего каталога процесса сервера, а среда раскрывает его от "
            f"своего — на этом они расходятся, и открыться могло бы не то. "
            f"Передайте абсолютный путь (как у `save_project`).")
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        if os.path.isdir(path):
            raise ToolError(
                f"«{path}» — каталог, а не файл проекта. Укажите путь к "
                f"файлу .prt/.xprt: проекты поставки часто лежат в "
                f"одноимённом каталоге, и его легко перепутать с файлом.")
        raise ToolError(
            f"Файл не найден: «{path}». Проверьте путь — файл должен "
            f"существовать на машине сервера (среда на такой вызов "
            f"показывает ошибку, но через COM она не видна, и инструмент "
            f"молча открыл бы пустой проект).")
    current = session.project_label()
    client = session.ensure_client()
    try:
        prj = Project.open(client, path)
    except Exception as exc:                                  # noqa: BLE001
        if session.is_fatal_com_error(exc):
            session.mark_com_degraded(f"OpenProject {path}: {exc}")
            raise ToolError(
                f"Новый проект не открыт: {exc}. Сессия mmain небезопасна: "
                "OpenProject упал фатально. Выполните `disconnect` и "
                "откройте проект в свежем процессе.") from exc
        kept = (f"Текущий проект {current} остался текущим"
                if current else "Текущего проекта не было")
        raise ToolError(
            f"Новый проект не открыт: {exc}. {kept}; файл не изменён. "
            "Проверьте путь и повторите open_project.") from exc
    replaced = session.replace_project(prj, source_path=path)
    return f"Проект открыт: {session.project_label()}" + replaced


@mcp.tool(
    title="Переоткрыть проект (откат правок)",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
    },
)
@runtime.com_threaded
def reload_project() -> str:
    """Переоткрыть текущий проект из файла — откат несохранённых правок.

    Закрывает текущий проект **без сохранения** и открывает заново из того же
    файла: правки, не записанные `save_project`, отбрасываются — это тот
    откат, который раньше делали вручную переоткрытием (issue #18). Ответ
    называет прежний и новый экземпляры и говорит, были ли несохранённые
    правки: счёт ведёт сессия — правку помечают мутирующие инструменты
    (их ответы заканчиваются «Не сохранено: …»), снимает `save_project`.

    **Сорвавшееся закрытие — не откат.** Если прежний экземпляр закрыть не
    удалось (примечание `replace_project` об этом предупреждает), он остался
    жить в SimInTech с несохранёнными правками, и ответ говорит «не
    отброшены», а не «отброшены» (находка ревью 04.10.2026: соседство
    «ВНИМАНИЕ: закрыть не удалось» и «правки отброшены» — противоречие).

    **Ещё и гигиена после сохранения.** Переоткрытие снимает «ослепшую
    топологию» портов после серии удалений (`disconnect_wire`) и страхует от
    деградации сцены после `save_project` (подробности — в его докстринге):
    сохранили — переоткрыли, и только потом page-вызовы.

    **Фатальный сбой не является откатом.** E_UNEXPECTED при `OpenProject` или
    `CloseProject` означает повреждённую сессию mmain; ответ требует
    `disconnect` и свежий процесс. Обычный сбой открытия оставляет прежний
    проект текущим и назван отдельно.

    Отказы называют выход:

    * проект **создан из шаблона** (файла нет) — переоткрывать нечего;
    * текущий проект — **участник пакета**: закрытие исключило бы его из
      состава (живой замер 01.10.2026) — переоткрывается пакет целиком;
    * **файл проекта не найден** — откатывать не к чему (файл мог быть
      удалён или переименован после открытия);
    * **текущего проекта нет** (обычно после перезапуска SimInTech — проект
      не переживает смену инстанса): откатывать нечего — откройте файл
      заново (`open_project`).
    """
    if session.current_project() is None:
        # Отказ приходит ДО `ensure_project`: его текст зовёт к `create_project`
        # и не называет причину — живой случай 04.10.2026: после перезапуска
        # SimInTech сессия отвечала «подключён», а откат выглядел как «проекта
        # не бывало», хотя файл проекта есть. Отката здесь тоже нет, но рецепт
        # другой — открыть файл.
        raise ToolError(
            "Текущего проекта нет — откатывать нечего: reload переоткрывает "
            "уже открытый проект. Обычно это состояние после перезапуска "
            "SimInTech — проект не переживает смену инстанса. Откройте "
            "проект из файла заново (`open_project`).")
    session.ensure_project()
    membership = session.pack_membership()
    if membership is not False:
        if membership is None:
            raise ToolError(
                "Принадлежность текущего проекта к открытому пакету "
                "проверить не удалось (состав пакета не читается): "
                "переоткрывать вслепую нельзя — если проект участник, "
                "закрытие исключит его из состава пакета (живой замер "
                "01.10.2026). Повторите `list_pack_projects`.")
        raise ToolError(
            f"Текущий проект — участник пакета {session.pack_label()}: "
            f"переоткрыть его отдельно нельзя — закрытие исключило бы его "
            f"из состава пакета (живой замер 01.10.2026). Переоткройте пакет "
            f"целиком (`close_pack`, затем `open_pack`) — это откатит всех "
            f"участников.")
    source = session.opened_from()
    if source is None:
        raise ToolError(
            "Текущий проект создан из шаблона (файла нет) — переоткрывать "
            "нечего. Откат без файла: `close_project` и `create_project` "
            "заново.")
    if not source:
        raise ToolError(
            "Источник файла текущего проекта среда не назвала — переоткрыть "
            "нечем. Сохраните проект в файл (`save_project`) и откройте его "
            "(`open_project`).")
    if not os.path.isfile(source):
        raise ToolError(
            f"Файл проекта не найден: «{source}» — переоткатывать не к чему "
            f"(файл мог быть удалён или переименован после открытия). "
            f"Сохраните проект (`save_project`) или откройте другой "
            f"(`open_project`).")
    had_unsaved = session.unsaved_changes()
    previous = session.current_project()
    current = session.project_label()
    try:
        prj = Project.open(session.ensure_client(), source)
    except Exception as exc:                                  # noqa: BLE001
        if session.is_fatal_com_error(exc):
            session.mark_com_degraded(f"OpenProject {source}: {exc}")
            raise ToolError(
                f"Проект не переоткрыт: {exc}. Сессия mmain небезопасна: "
                "OpenProject упал фатально. Выполните `disconnect` и "
                "откройте проект в свежем процессе.") from exc
        raise ToolError(
            f"Проект не переоткрыт: {exc}. Текущий проект {current} "
            "остался текущим; файл не изменён. Проверьте путь и повторите "
            "reload_project.") from exc
    replaced = session.replace_project(
        prj, source_path=source,
        header="ТЕКУЩИЙ ПРОЕКТ ПЕРЕОТКРЫТ ИЗ ФАЙЛА")
    if had_unsaved and previous is not None and previous.id == prj.id:
        # Гвард `replace_project` при совпавшем COM id не закрывает прежний
        # экземпляр — утверждать «правки отброшены» тогда нельзя (ложный
        # успех — тот же класс, что закрыт фиксом #73; находка ревью
        # 04.10.2026). Обычный путь (id разошлись), проверено живым замером
        # R2 3/3: правки действительно откатываются — переоткрытие даёт
        # «Блоков нет» после add_block.
        tail = (" ВНИМАНИЕ: среда вернула тот же id проекта — прежний экземпляр "
                "не закрыт; откат правок не подтверждён — проверьте состояние "
                "проекта.")
    elif had_unsaved and previous is not None and not replaced.previous_closed:
        # Закрытие прежнего экземпляра сорвалось (примечание выше уже
        # предупредило): он остался жить с несохранёнными правками, и
        # «отброшены» рядом с этим «ВНИМАНИЕ» было бы ложью — тот же класс,
        # что гвард по совпавшему id (находка ревью 04.10.2026).
        tail = (" Правки прежнего экземпляра не отброшены: закрыть его не "
                "удалось — см. предупреждение выше.")
    elif had_unsaved:
        tail = " Несохранённые правки прежнего экземпляра отброшены."
    else:
        tail = " Несохранённых правок не было — файл перечитан как есть."
    return f"Проект переоткрыт из файла: {source}" + replaced + tail


@mcp.tool(title="Роль проекта в сети", annotations={"readOnlyHint": True})
@runtime.plain_tool
def project_network_role() -> str:
    """Показать роль проекта в распределённом (сетевом) расчёте.

    Роль лежит не в проекте, а рядом с ним — в файле настроек базы сигналов
    `<имя проекта>.dblocalconf` (или `<имя проекта>.dbconf`), и читается без
    COM. Инструмент нужен, чтобы «какой это узел» перестало быть догадкой:
    от роли зависит, кто в сети задаёт модельное время.

    Файл принадлежит не нам: его создаёт SimInTech, и порт приёма данных
    (по умолчанию 19000 — по файлам поставки, в справке этого числа нет)
    поднимается у проекта с включённым приёмом. Открытие такого проекта в
    живой среде начинает слушать порт — знать об этом полезно до запуска.

    Читается только файл рядом с открытым из файла проектом: произвольный путь
    инструмент не принимает, как и остальные инструменты чтения.
    """
    source = session.opened_from()
    if not source:
        raise ToolError(
            "Текущий проект не открывался из файла (создан или ещё не открыт), "
            "поэтому настроек рядом с ним нет.")
    from simintech_api.dbconf import load_db_config
    from simintech_api.exceptions import SimInTechError

    stem = os.path.splitext(source)[0]
    candidates = [stem + ".dblocalconf", stem + ".dbconf"]
    found = [path for path in candidates if os.path.exists(path)]
    if not found:
        return (f"Настроек обмена рядом с проектом нет: искали "
                f"«{os.path.basename(candidates[0])}» и "
                f"«{os.path.basename(candidates[1])}» в каталоге проекта. "
                f"Это обычное состояние — файл появляется, когда настройки "
                f"базы сигналов сохраняли.")
    try:
        config = load_db_config(found[0])
    except SimInTechError as exc:
        raise ToolError(f"файл «{found[0]}» не разобран: {exc}")

    summary = config.as_dict()
    role = summary["role"]
    detail = [f"Файл: {os.path.basename(found[0])}", f"Роль узла: {role}"]
    if role != "не настроен":
        detail.append(f"Синхронизация модельного времени: "
                      f"{'да' if config.sync_time else 'нет'}")
        if config.server_port is not None:
            detail.append(f"Порт приёма данных: {config.server_port}")
        if config.host:
            detail.append(f"Удалённый сервер: {config.host}:{config.port}")
    else:
        detail.append("Сетевой обмен у этого проекта не включён.")
    return "\n".join(detail)


@mcp.tool(title="Параметры расчётного слоя",
          annotations={"readOnlyHint": False})
@runtime.com_threaded
def get_project_config() -> str:
    """Показать параметры расчётного слоя проекта.

    Время и шаг расчёта (`starttime`, `endtime`, `hmin`, `hmax`), метод
    интегрирования (`intmet`) и служебные имена слоя — список шире, чем
    «настройки расчёта», и на живом проекте в нём есть, например, `comp_names`.

    Читаются из выгрузки проекта, а не через COM: метода чтения свойств слоя в
    интерфейсе нет, есть только запись. Заодно это список имён, которые в
    проекте есть, — по нему проверяется `set_project_config`.

    **Это не чистое чтение.** Выгрузка делается `SaveProjectXML` во временный
    файл `siminapi_catalog_<id>.xprt`; после чтения файл удаляется, но запись
    состоялась. На повреждённом проекте среда может сообщить успех, не создав
    файл, — тогда инструмент отказывает, а не выдаёт пустой список за
    настройки. Поэтому `readOnlyHint` здесь `False`: хост не должен
    авто-одобрять вызов по метке чтения.

    У проекта, созданного через `create_project`, параметры есть (он берётся из
    шаблона). У проекта без расчётного слоя `calc_settings()` пуст, и
    инструмент отказывает: это не «настройки по умолчанию», а их отсутствие,
    и пустой успешный ответ выдал бы одно за другое.
    """
    settings = session.ensure_project().calc_settings()
    if not settings:
        raise ToolError(
            "В проекте нет параметров расчётного слоя: сам слой отсутствует. "
            "Так выглядит проект без шаблона — расчёт в нём не пойдёт.")
    return ("Параметры расчётного слоя:\n"
            + "\n".join(f"  {name} = {value}"
                        for name, value in sorted(settings.items())))


@mcp.tool(
    title="Записать параметр расчётного слоя",
    annotations={
        "readOnlyHint": False,
    },
)
@runtime.com_threaded(mutates_project=True)
def set_project_config(param: str, value: str) -> str:
    """Записать параметр расчётного слоя проекта (`SetLayerProp`).

    Имя сверяется с настройками, которые уже есть в проекте (`get_project_config`).
    Незнакомое отвергается: запись в несуществующее имя среда принимает молча,
    значение не меняется, и отличить это от успеха потом нечем.

    Время расчёта удобнее задавать через `set_calc_time` — он делает то же
    самое для `endtime`.

    **Настройка применяется при следующей инициализации расчёта.** Запись
    `SetLayerProp` меняет параметр слоя, но решатель читает его при
    `ProjectStart`. Тот же `ProjectStart` исполняет `initialization` и
    сбрасывает модельное время к начальному значению слоя (`starttime`, по
    умолчанию 0), поэтому `run` и `step` из остановленного состояния
    начинают с этого значения. Ответ напоминает об этом явно.

    Args:
        param: имя параметра (`endtime`, `hmin`, `intmet`, …).
        value: значение строкой — так его принимает среда.
    """
    session.ensure_project().set_calc_setting(param, value)
    return (f"{param} = {value}\n"
            "Применяется при следующей инициализации расчёта "
            "(`ProjectStart`); она сбрасывает модельное время к `starttime` "
            "(по умолчанию 0). `run` и `step` из остановленного состояния "
            "начинают с этого значения.")


@mcp.tool(
    title="Сохранить проект в файл",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
    },
)
@runtime.com_threaded(preflight=_save_preflight)
def save_project(path: str, binary: bool = False,
                 visible: bool = True) -> str:
    """Сохранить текущий проект в файл.

    Два формата, и назначение у них разное:

    * XML (`.xprt`, по умолчанию) — обычный текст: читается глазами, диффится,
      переживает перенос между версиями;
    * бинарный (`.prt`, `binary=True`) — **нативный формат проекта**, тот самый,
      который открывает GUI SimInTech. XML тоже открывается GUI — под именем
      `.xprt`: формат среда выбирает по расширению, поэтому расхождение имени
      и формата — отказ (см. ниже).

    Перед записью **всегда** показывается форма проекта (`FormShow`):
    состояние окна хранится в самом проекте, и сессия, работающая через COM,
    иначе записывает признак «окно скрыто». COM такой проект потом открывает
    и считает, а GUI восстанавливает сохранённое состояние окна и окна модели
    не показывает, что выглядит как «проект не открылся». Отключить показ
    формы нельзя: файл, который не открывается в GUI, инструмент не выдаёт.

    **Видимость проверяется по записанному файлу.** После записи читается
    признак окна: `<visible>`1`</visible>` в `.xprt` или байт 8
    распакованного `.prt`. Ноль - отказ, временный файл удаляется, целевой не
    трогается. Так ловится и случай, когда `FormShow` вызван, но среда всё
    равно записала «окно скрыто».

    **Запись проверяется по файлу.** Залипшая сессия сообщает об успехе, не
    записывая ничего (simintech-code#21), а «сохранено» без файла — ложь,
    которая всплывёт только на чтении; поэтому файл обязан появиться или
    обновиться — меткой правки, размером или содержимым (у ФС с грубым
    временем одной метки мало), иначе — отказ с диагнозом. Нулевая длина
    файла — отказ и при «успехе» среды: так выглядит оборванная запись.

    **Чужое сохранение не перезаписывается.** Если известный файл сессии
    (открытый или сохранённый) изменился на диске после того, как сессия
    сняла его отпечаток, сохранение в этот путь отказывает: проект в памяти
    MCP устарел, и запись потеряла бы правки, сделанные в другом экземпляре
    SimInTech. Файл не тронут. Переоткройте проект (`reload_project` или
    `close_project` + `open_project`) и повторите правки; сохранить в
    другой файл можно и без перечитывания.

    **Обрыв записи не трогает боевой файл.** Среда пишет проект, открывая
    файл, — оборванная запись (зависание, AV, убийство процесса) оставляет
    его пустым: живой репорт 08.10.2026 — после сбоя целевой `.prt` оказался
    **0 байт**, несохранённые правки потеряны. Поэтому запись идёт во
    временный файл рядом (`<имя>.tmp.<prt|xprt>` — то же расширение: формат
    среда выбирает по нему), и лишь после проверки содержимое заменяет
    целевой одним `os.replace`; сбой в момент записи боевой файл не трогает
    вовсе. Если замена не прошла (целевой занят — открыт в GUI?), отказ
    называет временный файл, где записанное лежит, — результат не теряется.
    Для боевых проектов всё равно держите свою копию перед сохранением:
    защита покрывает обрыв записи, но не ошибку в самом содержимом.

    **Состояние проекта.** Запись разрешена только на остановленном проекте
    (`GetProjectStateFlag` = 0). На состоянии 1/3/7 `SaveProjectBinary` может
    зависнуть вместе с COM-потоком: таймаут вызов не прерывает, а спасательный
    `disconnect` встаёт за ним в очередь. Живой случай 26.10.2026: после серии
    `run_page_script` сохранение не вернулось за 120 с, временный файл
    остался нулевым, целевой `.prt` уцелел. Поэтому состояние читается до
    показа формы и записи; нечитаемое состояние - отказ.

    **Расширение и формат — одно и то же.** Среда выбирает формат проекта по
    расширению (`.prt` — нативный, `.xprt` — XML), поэтому имя, обещающее не
    тот формат, которым пишем, — отказ до всякой работы: XML в `.prt` GUI
    показал бы «data error» (живой случай 02.10.2026). Имя сверяется после
    нормализации Win32: хвостовые точки и пробелы система отбрасывает сама
    (`m.prt ` — это файл `m.prt`).

    **Куда сохранять.** Не сохраняйте в каталог репозитория или на медленный
    диск: живой случай 05.11.2026, сохранение в рабочий каталог на диске C:
    не вернулось за 120 с, процесс `mmain.exe` остался жив, после этого все
    COM-инструменты отказали, несохранённые правки потеряны. Проверка до COM
    ловит относительный путь, каталог вместо файла, отсутствующий или
    заведомо недоступный каталог. Она не спасает от зависания COM на
    доступном каталоге: живой случай был именно на доступном каталоге, а
    таймаут COM-вызова не ставится, потому что вызов таймаутом не
    прерывается и `disconnect` встаёт за ним в очередь. Рабочий обход:
    сохранить в каталог результатов (его печатает `doctor`/`help`) и
    скопировать файл на место. По умолчанию каталог результатов создаётся с
    правами 0o700; если `SIMINTECH_OUTPUT_DIR` переопределён, доступность
    проверяет preflight.

    **Запись снимает счёт несохранённого.** Ответы мутирующих инструментов
    заканчиваются «Не сохранено: …», а `reload_project` отличает «правки были
    отброшены» от «перечитан тот же файл»; успешная запись — момент, когда
    счёт обнуляется (`session.clear_unsaved`).

    **После записи — переоткрытие, прежде чем читать страницы.** Связка
    «`save_project` → сразу page-вызов» (выгрузка, снимок, аудит) умеет
    деградацию сцены mmain: выгрузка сообщает об успехе, а файла нет
    (живые случаи 06.10.2026, 2 из 3 подряд и без паузы; у одного
    наблюдения пауза была больше трёх минут — и тоже отказ), а следующим
    шагом возможен access violation в `SetCurrentPage`/`CloseProject`.
    Лечится `open_project`/`reload_project` — на свежем экземпляре всё
    читается штатно. Практическое правило: сохранили — переоткрыли, и
    только потом page-вызовы.

    Args:
        path: путь к файлу (абсолютный).
        binary: True — нативный бинарный `.prt`; False — XML `.xprt`.
        visible: True (по умолчанию): перед записью показать форму проекта
            и требовать признак окна в файле: так сохранённый проект
            открывается в GUI с окном модели. False: для headless и
            параллельных кейсов: форма не показывается, признак окна не
            проверяется, файл открывается в GUI без окна модели. Для XML
            (`binary=False`) форма всё равно показывается: SaveProjectXML на
            скрытой форме mmain.exe зависает или падает, поэтому XML
            сохраняется с видимым окном модели.
    """
    project = session.ensure_project()
    try:
        state = project.simulation().get_state()
    except Exception as exc:                                      # noqa: BLE001
        raise ToolError(
            f"Сохранение отложено: состояние проекта не прочитано "
            f"({type(exc).__name__}: {exc}). На неизвестном состоянии "
            f"`SaveProjectBinary` может зависнуть вместе с COM-потоком, а "
            f"спасательный `disconnect` встанет за ним в очередь. Проверьте "
            f"соединение (`doctor`), остановите расчёт (`stop`) и повторите; "
            f"файл не тронут.") from exc
    if state != 0:
        raise ToolError(
            f"Сохранение отложено: проект не в остановленном состоянии "
            f"(состояние {state}; 0 - остановлен, 1 - инициализирован, "
            f"3 - идёт расчёт, 7 - пауза). На ненулевом состоянии "
            f"`SaveProjectBinary` может зависнуть вместе с COM-потоком, а "
            f"спасательный `disconnect` встанет за ним в очередь. Остановите "
            f"расчёт (`stop`) и повторите; файл не тронут.")
    effective_visible = visible or not binary
    if effective_visible:
        project.show_form()
        if visible:
            tail = (" Форма проекта показана: без этого файл открывался бы в "
                    "GUI без окна модели.")
        else:
            tail = (" XML-запись: форма проекта показана принудительно: "
                    "без FormShow SaveProjectXML на скрытой форме mmain.exe "
                    "зависает или падает; файл откроется в GUI с окном "
                    "модели.")
    else:
        # Headless-ветка только для бинарного формата: SaveProjectBinary
        # на скрытой форме работает, а SaveProjectXML нет.
        tail = (" Headless-сохранение: форма не показывается, файл "
                "откроется в GUI без окна модели.")

    # Запись — во временный файл рядом и атомарная замена после проверки.
    # Так обрыв (зависание, AV, убийство процесса) не может обрезать боевой
    # файл: среда пишет в `<имя>.tmp.<формат>`, а целевой заменяется одним
    # `os.replace` уже после того, как содержимое записано и проверено.
    tmp = _temp_save_path(path)
    before = _file_state(tmp)
    try:
        if binary:
            project.save_binary(tmp)
        else:
            project.save_xml(tmp)
        _verify_saved(tmp, before)
        if effective_visible:
            _require_visible(tmp, binary)
    except _UnverifiedSave as exc:
        # Запись состоялась, но проверка не прочитала файл (антивирус,
        # индексатор). Временный файл оставляем: это единственная копия
        # записанного проекта, и человек может её спасти.
        raise ToolError(
            f"{exc}\nЗапись шла во временный файл «{tmp}», и целевой "
            f"«{path}» не тронут. Временный файл оставлен: проверьте его "
            f"вручную или повторите сохранение."
        ) from exc
    except ToolError as exc:
        _remove_quietly(tmp)
        raise ToolError(
            f"{exc}\nЗапись шла во временный файл «{tmp}», и целевой "
            f"«{path}» не тронут: прежде лежавший по этому пути файл цел."
        ) from exc
    except BaseException:
        # Любой исход, кроме состоявшейся записи, оставляет временный хвост
        # без пользы — убираем; целевой файл при этом не тронут.
        _remove_quietly(tmp)
        raise

    try:
        os.replace(tmp, path)
    except OSError as exc:
        # Замена не прошла (целевой занят другой программой?) — прежний
        # целевой файл цел; записанный результат не теряем и говорим об этом.
        raise ToolError(
            f"Запись выполнена, но заменить «{path}» не удалось "
            f"({type(exc).__name__}: {exc}). Прежний файл по этому пути не "
            f"тронут; записанный проект лежит рядом: «{tmp}» — закройте "
            "держателя (открыт в GUI SimInTech?) и повторите, либо "
            "переименуйте его вручную.") from exc

    session.clear_unsaved()
    session.note_saved(path)
    if binary:
        return f"Проект сохранён в бинарный файл (.prt): {path}.{tail}"
    return f"Проект сохранён в XML (.xprt): {path}.{tail}"


@mcp.tool(
    title="Закрыть проект",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
    },
)
@runtime.com_threaded
def close_project() -> str:
    """Закрыть текущий проект.

    Ответ называет, что именно закрыто, и что текущего проекта больше нет:
    следующий мутирующий вызов после закрытия откажет, и агент не должен
    искать причину (issue #18).

    Участник открытого пакета не закрывается: `CloseProject` исключил бы его
    из состава пакета (живой замер 01.10.2026 — состав 2 → 1), а это операция
    над пакетом, не над проектом. Отказ называет выход: закрыть пакет целиком
    (`close_pack`) или переключиться на другого участника
    (`select_pack_project`).
    """
    project = session.current_project()
    if project is None:
        return "Без изменений: проект не был открыт"
    membership = session.pack_membership()
    if membership is not False:
        if membership is None:
            # Состав пакета не читается — «неизвестно» не разрешение: если
            # проект участник, CloseProject исключит его из состава (замер
            # 01.10.2026), а отличить «участник» от «не участник» нечем.
            raise ToolError(
                "Принадлежность текущего проекта к открытому пакету "
                "проверить не удалось (состав пакета не читается): закрывать "
                "вслепую нельзя — если проект участник, закрытие исключит его "
                "из состава пакета (живой замер 01.10.2026). Повторите "
                "`list_pack_projects`; закрыть пакет целиком можно "
                "`close_pack`.")
        raise ToolError(
            f"Текущий проект — участник открытого пакета "
            f"{session.pack_label()}: его закрытие исключило бы проект из "
            f"состава пакета (живой замер 01.10.2026). Закройте пакет целиком "
            f"(`close_pack`) или выберите другой проект "
            f"(`select_pack_project`).")
    label = session.project_label()
    # Порядок: сначала закрыть, потом сбросить состояние. Если `CloseProject`
    # не ответил, проект остаётся текущим — его видно и можно закрыть повторно,
    # а не потерять открытым внутри mmain.exe.
    project.close()
    session.set_project(None)
    return f"Проект закрыт: {label} — текущего проекта больше нет"
