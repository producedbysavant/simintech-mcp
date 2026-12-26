"""Состояние сессии: смена проекта, закрытие, отключение, живучесть COM."""

from __future__ import annotations

import os
import pytest
from fastmcp.exceptions import ToolError
from simintech_api import ComCallError, ComConnectionError, SessionOwnership

from simintech_mcp.server import mcp

from simintech_mcp import session

from _support import (
    _ClosableProject,
    _ConnectingBlock,
    _FakeWire,
    _OwnedClientStub,
    _WireProject,
    _error,
    _install_wire_project,
    _text,
)


def test_replace_project_clears_wire_registry(monkeypatch):
    """Смена проекта обнуляет реестр: чужие WireId указывают в никуда."""

    src = _ConnectingBlock("k_0", 1)
    dst = _ConnectingBlock("kx_0", 2)
    _install_wire_project(monkeypatch, {"k_0": src, "kx_0": dst})
    session.WIRES.append(_FakeWire(99))  # запись целиком не важна
    previous = session.current_project()

    # id разные: при совпадении гвард пропустил бы закрытие (соседний тест),
    # и этот тест молча шёл бы мимо пути «смена закрывает прежний».
    session.replace_project(_WireProject({}, project_id=8))

    assert session.WIRES == []
    assert previous is not None and previous.closed, \
        "прежний проект обязан быть закрыт — тест не должен обходить гвардом"


def test_set_project_clears_fit_resume_cursor():
    """Курсор порционного обхода фитов живёт ровно столько же, сколько проект.

    Его значение — id страницы прежнего проекта: после смены проекта он
    указывал бы в никуда, и следующий обход начинался бы «с середины»
    несуществующего списка (находка ревью PR #118).
    """
    session.set_fit_resume("fit_port_blocks", 424242)
    assert session.fit_resume("fit_port_blocks") == 424242

    session.set_project(None)

    assert session.fit_resume("fit_port_blocks") is None


@pytest.mark.anyio
async def test_close_project_clears_wire_registry(monkeypatch):
    """close_project обнуляет реестр линий вместе с проектом."""
    project = _WireProject({})
    _install_wire_project(monkeypatch, {})
    monkeypatch.setattr(session, "_project", project)
    session.WIRES.append(_FakeWire(1))

    text = _text(await mcp.call_tool("close_project", {}))

    assert session.WIRES == []
    assert "закрыт" in text


def test_replace_project_closes_previous(monkeypatch):
    """Смена проекта закрывает предыдущий.

    Иначе create_project/open_project копили бы открытые проекты внутри
    mmain.exe, а инструменты молча работали бы с последним.
    """

    # id разные: совпадение — особый случай, он проверяется отдельным тестом.
    previous, fresh = _ClosableProject(project_id=7), _ClosableProject(project_id=8)
    monkeypatch.setattr(session, "_project", previous)

    note = session.replace_project(fresh)

    assert note.previous_closed, "признак обязан называть закрытие выполненным"
    assert previous.closed, "предыдущий проект не закрыт"
    assert session.current_project() is fresh


def test_replace_project_keeps_same_id_project_open(monkeypatch):
    """Совпал COM id прежнего и нового — прежний НЕ закрываем.

    Среда переиспользует идентификаторы: при совпадении «прежний» и «новый»
    для среды — один объект, и `CloseProject` бьёт по текущему проекту.
    Живой замер 04.10.2026 (минимум вендорского дефекта): такое закрытие
    отвечает «успешно», а сессия после него сломана — уже не пишет
    («SaveProjectXML: успех, файла нет»), следующий `save_project` падает
    Access Violation в `FormShow`.
    """
    previous = _ClosableProject(project_id=7)
    fresh = _ClosableProject(project_id=7)
    monkeypatch.setattr(session, "_project", previous)

    note = session.replace_project(fresh)

    assert not previous.closed, \
        "закрытие при совпавшем id — удар по текущему проекту"
    assert "тот же id" in note, "причина пропуска обязана быть названа"
    assert not note.previous_closed, \
        "пропущенное закрытие не выдаётся за выполненное"
    assert session.current_project() is fresh


def test_replace_project_without_previous(monkeypatch):
    """Первый проект в сессии — закрывать нечего."""

    monkeypatch.setattr(session, "_project", None)
    fresh = _ClosableProject()

    session.replace_project(fresh)

    assert session.current_project() is fresh
    assert not fresh.closed


# ─── Имя проекта в ответах (issue #18) ────────────────────────────


def _with_project(project, source_path=None):
    """Поставить проект текущим; вернуть функцию восстановления прежнего."""
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(project, source_path=source_path)
    return lambda: session.set_project(prev_project, source_path=prev_path)


def test_project_label_names_opened_file_and_id():
    """Открытый из файла проект называется именем файла и id.

    Это имя ответы правок приводят как адрес («Изменения внесены в: …»):
    без каталога — по имени файла проект и находят, — но с id, который
    различает одноимённые файлы из разных каталогов.
    """
    restore = _with_project(_WireProject({}, project_id=12),
                            source_path=r"C:\work\CoolInt.prt")
    try:
        assert session.project_label() == "«CoolInt.prt» (id=12)"
    finally:
        restore()


def test_project_label_for_created_project():
    """У созданного из шаблона имени нет — метка говорит это прямо."""
    restore = _with_project(_WireProject({}, project_id=5))
    try:
        assert session.project_label() == "«проект из шаблона» (id=5)"
    finally:
        restore()


def test_project_label_without_project_is_empty():
    """Без проекта метки нет: подставлять «None» в адрес правки нельзя."""
    restore = _with_project(None)
    try:
        assert session.project_label() == ""
    finally:
        restore()


def test_replace_project_note_names_the_switch(monkeypatch):
    """Смена проекта названа явно: было A → стало B (issue #18).

    Смена — событие сессии: без её названия агент узнаёт о ней только по
    косвенному признаку (счётчику объектов в следующем ответе).
    """
    restore = _with_project(_ClosableProject(project_id=12),
                            source_path=r"C:\a\CoolInt.prt")
    try:
        note = session.replace_project(
            _ClosableProject(project_id=17),
            source_path=r"C:\b\sub_TractionState.prt")

        assert "СМЕНИЛСЯ" in note
        assert "было «CoolInt.prt» (id=12)" in note
        assert "стало «sub_TractionState.prt» (id=17)" in note
    finally:
        restore()


def test_replace_project_without_previous_has_no_switch_note(monkeypatch):
    """Первый проект «сменой» не объявляется: было — ничего."""
    restore = _with_project(None)
    try:
        note = session.replace_project(_ClosableProject(project_id=5))
        assert note == ""
    finally:
        restore()


def test_mutation_note_names_current_project():
    """Хвост ответа правки: адресат и постоянная строка о несохранённом.

    Строка о несохранённости стоит в каждом ответе правки, и это не
    оговорка: сразу после правки она истинна по определению — записать её
    может `save_project`, откатить `reload_project` (issue #18).
    """
    restore = _with_project(_WireProject({}, project_id=3),
                            source_path=r"C:\work\CoolInt.prt")
    try:
        assert session.mutation_note() == (
            "\nИзменения внесены в: «CoolInt.prt» (id=3)\n"
            "Не сохранено: `save_project` запишет, `reload_project` откатит.")
    finally:
        restore()


def test_unsaved_flag_tracks_mutations_and_resets():
    """Счёт несохранённых правок: ставит правка, снимают сохранение и смена.

    Счёт читает `reload_project` («правки отброшены» против «перечитан тот
    же файл»), а ставит его обвязка правок — здесь проверяется сама
    механика: `mark_mutated` и оба сброса.
    """
    restore = _with_project(_WireProject({}, project_id=3))
    try:
        assert not session.unsaved_changes()
        session.mark_mutated()
        assert session.unsaved_changes()
        session.clear_unsaved()
        assert not session.unsaved_changes()
        session.mark_mutated()
        session.set_project(_WireProject({}, project_id=4))
        assert not session.unsaved_changes(), "смена проекта снимает счёт"
    finally:
        restore()


def test_mutation_note_without_project_is_empty():
    """Без проекта хвост пуст: «внесены в никуда» — ложь."""
    restore = _with_project(None)
    try:
        assert session.mutation_note() == ""
    finally:
        restore()


@pytest.mark.anyio
async def test_disconnect_resets_project_and_client(monkeypatch):
    """disconnect() сбрасывает и проект: иначе остаётся мёртвый ProjectId.

    Процесс сессии при этом снимается **управляемо** (`shutdown`), а не
    только отпускается COM-ссылка: иначе он остался бы жить сиротой —
    отпускание последней ссылки завершает сервер лишь иногда (замеры
    02.10.2026). Ответ называет снятый PID.
    """

    project = _ClosableProject()
    client = _OwnedClientStub(pid=777)
    monkeypatch.setattr(session, "_project", project)
    monkeypatch.setattr(session, "_project_path", None)
    monkeypatch.setattr(session, "_client", client)
    # «Завершён» называется по исходу `shutdown` (0.14.0): подделка по
    # умолчанию сообщает «ушёл», чтобы утверждение опиралось на факт, а не
    # на веру.

    text = _text(await mcp.call_tool("disconnect", {}))

    assert project.closed
    assert client.shutdown_called
    assert session.current_project() is None
    assert session.current_client() is None
    assert "Сессия завершена" in text
    assert "id=7" in text, "завершение сессии обязано назвать закрытый проект"
    assert "PID 777" in text, "ответ обязан назвать снятый процесс"


@pytest.mark.anyio
async def test_disconnect_warns_when_process_stays_alive(monkeypatch):
    """«Завершён» — по исходу: живой процесс называется предупреждением.

    `shutdown` возвращает исход снятия (0.14.0, проверка живости вместо
    снимка процессов): False — процесс остался; безусловная формулировка
    выдавала бы недоказанное за факт (ревью #41).
    """

    client = _OwnedClientStub(pid=777, shutdown_result=False)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_client", client)

    text = _text(await mcp.call_tool("disconnect", {}))

    assert "всё ещё жив" in text
    assert "PID 777) завершён" not in text


@pytest.mark.anyio
async def test_disconnect_shutdown_false_without_pid_keeps_lock(monkeypatch):
    """False при неизвестном PID - тоже недоказанная очистка (fail-closed).

    Раньше ветка `else` считала отсутствие PID подтверждением очистки,
    сообщала «Сессия завершена» и отпускала legacy-замок, пока библиотечная
    аренда профиля оставалась удержанной.
    """
    client = _OwnedClientStub(pid=None, shutdown_result=False)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_pack", None)
    monkeypatch.setattr(session, "_client", client)
    released = []
    monkeypatch.setattr(
        session, "release_com_lock",
        lambda: released.append("release") or "released")

    text = _text(await mcp.call_tool("disconnect", {}))

    assert client.shutdown_called
    assert released == []
    assert "Замок COM-сессии оставлен" in text
    assert "Сессия завершена" not in text
    assert "очистка не подтверждена" in text.lower()


@pytest.mark.anyio
async def test_disconnect_without_session_is_noop(monkeypatch):
    """Нечего сбрасывать — сообщение «без изменений», а не вид действия."""

    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(session, "_client", None)

    text = _text(await mcp.call_tool("disconnect", {}))

    assert "Без изменений" in text


@pytest.mark.anyio
async def test_close_project_without_project_is_noop(monkeypatch):
    """Закрытие без проекта — тоже «без изменений»."""

    monkeypatch.setattr(session, "_project", None)

    text = _text(await mcp.call_tool("close_project", {}))

    assert "Без изменений" in text


@pytest.mark.anyio
async def test_close_project_names_what_was_closed(monkeypatch):
    """Закрытие называет проект и что текущего проекта больше нет (issue #18)."""

    _install_wire_project(monkeypatch, {})
    monkeypatch.setattr(session, "_project", _WireProject({}, project_id=42))
    monkeypatch.setattr(session, "_project_path", None)

    text = _text(await mcp.call_tool("close_project", {}))

    assert "«проект из шаблона» (id=42)" in text
    assert "текущего проекта больше нет" in text


def test_replace_project_reports_failed_close(monkeypatch):
    """Уже закрытый средой проект не ломает смену — и это не выдаётся за успех.

    Раньше рядом жил отдельный тест «терпит закрытый проект»; после гварда по
    совпавшему id он уходил в ранний возврат и проверял уже не свою ветку
    (находка ревью 04.10.2026) — сценарий у него тот же, что здесь, и слит
    сюда: «не бросило», «проект сменился» и «ВНИМАНИЕ в примечании» — один
    сценарий, одна проверка.
    """

    monkeypatch.setattr(session, "_project",
                        _ClosableProject(raises=True, project_id=7))
    fresh = _ClosableProject(project_id=8)

    note = session.replace_project(fresh)

    assert "ВНИМАНИЕ" in note
    assert not note.previous_closed, \
        "сорвавшееся закрытие не выдаётся за выполненное"
    assert session.current_project() is fresh


@pytest.mark.anyio
async def test_disconnect_reports_failed_close(monkeypatch):
    """disconnect сбрасывает состояние, но сообщает о неудачном закрытии."""

    class _Client:
        session_pid = None

        def shutdown(self, kill_pids=None):
            return True

    monkeypatch.setattr(session, "_project",
                        _ClosableProject(raises=True))
    monkeypatch.setattr(session, "_client", _Client())

    text = _text(await mcp.call_tool("disconnect", {}))

    assert session.current_project() is None
    assert "ВНИМАНИЕ" in text


def test_forget_wire_removes_only_named_wire():
    """Реестр теряет именно снятую линию: прочие записи целы.

    Линия теперь может умереть раньше проекта (`disconnect_wire`), и запись о
    ней обязана уйти вместе с ней — иначе `layout_place` выравнивал бы блоки
    по мёртвой связи, считая её живой.
    """
    saved = list(session.WIRES)
    first, second = _FakeWire(1), _FakeWire(2)
    session.WIRES[:] = [(first, "k_0", 0, "kx_0", 0),
                        (second, "k_0", 0, "k_1", 1)]
    try:
        session.forget_wire(1)

        assert [record[0] for record in session.WIRES] == [second]
    finally:
        session.WIRES[:] = saved


def test_set_project_clears_wires():
    """Смена проекта сбрасывает линии: их COM-идентификаторы мертвы.

    Инвариант держится одним местом (`set_project`), поэтому проверяется
    здесь, а не через `create_project`/`disconnect`.
    """

    saved_project = session.current_project()
    session.WIRES.append(("wire", "k_0", 0, "kx_0", 0))
    try:
        session.set_project(None)

        assert session.WIRES == []
        assert session.current_project() is None
    finally:
        session.WIRES.clear()
        session.set_project(saved_project)


# ─── Живучесть COM ────────────────────────────────────────────────


class _DeadClient:
    """Клиент, у которого `connected` остался True, а COM не отвечает.

    Ровно это состояние наступает после перезапуска `mmain.exe`: флаг отражает
    только состоявшийся `connect()`, а прокси уже мёртв.
    """

    connected = True

    def call(self, method, *args):
        raise ComConnectionError("COM-сервер не отвечает")

    def get_process_id(self):
        return self.call("GetProcessID")


class _FreshClient(_OwnedClientStub):
    """Живой клиент своей сессии; считает пробы живучести."""

    def __init__(self, ownership=None):
        super().__init__(ownership=ownership)
        self.probed = 0

    def get_process_id(self):
        self.probed += 1
        return self.session_pid


def _install_client_factory(monkeypatch, ownership=None):
    """Подменить конструктор клиента, записав созданные экземпляры.

    `ownership` — владение, которое «увидит» созданный клиент: по умолчанию
    свой (OWNED); EXTERNAL/UNKNOWN — для кейсов отказа гейта владения.
    """
    made = []

    def factory(silent_mode=True):
        client = _FreshClient(ownership=ownership)
        made.append(client)
        return client

    monkeypatch.setattr(session, "COMClient", factory)
    return made


def test_ensure_client_reconnects_dead_com(monkeypatch):
    """Мёртвый клиент не отдаётся повторно: `ensure_client` переподключается.

    Без этого рецепт «перезапустите mmain.exe и повторите» неисполним:
    `connected` остаётся True, `ensure_client` возвращал бы тот же мёртвый
    прокси, и каждый следующий COM-инструмент падал бы, пока не вызван
    `disconnect`. Проект сбрасывается вместе с клиентом: он держит собственный
    `_client`, и его COM-идентификаторы после смены сервера недействительны.
    """

    dead = _DeadClient()
    monkeypatch.setattr(session, "_client", dead)
    monkeypatch.setattr(session, "_project", _ClosableProject())
    session.WIRES.append(_FakeWire(1))
    made = _install_client_factory(monkeypatch)

    client = session.ensure_client()

    assert client is not dead, "старый мёртвый клиент не должен возвращаться"
    assert session.current_client() is client
    assert made == [client], "новый клиент создаётся ровно один"
    assert session.WIRES == [], "линии мертвого проекта сбрасываются с ним"
    with pytest.raises(ToolError, match="Нет открытого проекта"):
        session.ensure_project()


def test_ensure_client_reuses_live_client(monkeypatch):
    """Живой клиент проверяется пробным вызовом, но не пересоздаётся.

    Без проверки клиент считается живым по флагу — а он не отражает живучесть
    COM; пересоздание же живого клиента рвало бы работающую сессию.
    """

    alive = _FreshClient()
    monkeypatch.setattr(session, "_client", alive)
    made = _install_client_factory(monkeypatch)

    assert session.ensure_client() is alive
    assert alive.probed == 1, "живой клиент должен быть проверен вызовом"
    assert made == [], "живой клиент пересоздавать нельзя"


class _DeadProject:
    """Проект, чьи COM-вызовы падают: сервер mmain.exe уже не отвечает."""

    def get_main_page(self):
        raise ComConnectionError("Сервер RPC недоступен")


@pytest.mark.anyio
async def test_ensure_project_reports_dead_com(monkeypatch):
    """Мёртвый COM виден и инструменту, который проект не создаёт.

    Смерть `mmain.exe` переподключали только `create_project`, `open_project` и
    `status`: остальные шли через `ensure_project()` мимо пробника и отдавали
    сырой `ComCallError` из недр библиотеки. Теперь смерть видна и здесь: отказ
    называет причину и рецепт, а состояние сессии сброшено — иначе повтор
    подхватил бы тот же мёртвый прокси, и отказывали бы все COM-инструменты.
    """

    monkeypatch.setattr(session, "_client", _DeadClient())
    monkeypatch.setattr(session, "_project", _DeadProject())
    session.WIRES.append(_FakeWire(7))

    text = await _error("list_blocks", {})

    assert "потеряно" in text, "отказ обязан называть причину, а не молчать"
    assert "create_project" in text, "рецепт должен быть исполним"
    assert session.current_project() is None
    assert session.current_client() is None
    assert session.WIRES == [], "линии мёртвого проекта сбрасываются с ним"
    with pytest.raises(ToolError, match="Нет открытого проекта"):
        session.ensure_project()


def test_ensure_client_refuses_external_session(monkeypatch):
    """Чужой (EXTERNAL) экземпляр — отказ, кандидат отпущен, процесс не тронут.

    `CreateObject` умеет подключаться к уже запущенному SimInTech — в том
    числе открытому человеком (замеры 02.10.2026, simintech-code v0.11.0).
    Инструменты сервера создают и закрывают проекты, переключают страницы —
    в чужой сессии это разрушило бы работу пользователя. Поэтому владение
    проверяется до всякой работы, и EXTERNAL — отказ.
    """

    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)
    made = _install_client_factory(monkeypatch,
                                   ownership=SessionOwnership.EXTERNAL)

    with pytest.raises(ToolError) as excinfo:
        session.ensure_client()

    text = str(excinfo.value)
    assert "ownership=external" in text, "отказ обязан назвать владение"
    assert "не наша" in text
    assert "Закройте SimInTech" in text, "нужен исполнимый рецепт"
    assert made and made[0].disconnected, "кандидата обязаны отпустить"
    assert session.current_client() is None, "чужой клиент не должен осесть в сессии"


def test_ensure_client_refuses_unknown_session(monkeypatch):
    """Неподтверждённое владение (UNKNOWN) — тот же отказ: не разрешение."""

    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)
    made = _install_client_factory(monkeypatch,
                                   ownership=SessionOwnership.UNKNOWN)

    with pytest.raises(ToolError) as excinfo:
        session.ensure_client()

    text = str(excinfo.value)
    assert "ownership=unknown" in text
    assert "подтвердить не удалось" in text
    assert "повторите" in text, "рецепт при сбое снимка — повтор, не закрытие"
    assert "Закройте SimInTech" not in text, (
        "рецепт EXTERNAL на UNKNOWN — тупик (ревью #41)")
    assert made and made[0].disconnected
    assert session.current_client() is None


# ─── Фатальный сбой COM ──────────────────────────────────────────


def test_fatal_com_error_recognizes_e_unexpected():
    """E_UNEXPECTED «Разрушительный сбой» фатален, обычный отказ нет."""
    fatal = ComCallError("CloseProject", hr=-2147418113,
                         message="Разрушительный сбой")
    assert session.is_fatal_com_error(fatal) is True
    assert session.is_fatal_com_error(
        ComCallError("OpenProject", hr=0x8000FFFF,
                     message="Разрушительный сбой")) is True
    assert session.is_fatal_com_error(RuntimeError("среда занята")) is False
    assert session.is_fatal_com_error(
        ComCallError("SaveProjectXML", hr=-2147024770,
                     message="Файл не найден")) is False


def test_degraded_state_can_be_set_and_cleared():
    """Отметка «сессия небезопасна» живёт до disconnect."""
    session.clear_com_degraded()
    try:
        assert session.com_degraded() is None
        session.mark_com_degraded("CloseProject: E_UNEXPECTED")
        assert "E_UNEXPECTED" in (session.com_degraded() or "")
        session.clear_com_degraded()
        assert session.com_degraded() is None
    finally:
        session.clear_com_degraded()


def test_reset_session_can_keep_lock(monkeypatch):
    """Спасательный путь сбрасывает сессию, но не отпускает чужой замок."""
    calls = []
    monkeypatch.setattr(session.com_mutex, "release",
                        lambda: calls.append("release"))

    session.reset_session(release_lock=False)

    assert calls == []


def test_clear_client_releases_com_mutex(monkeypatch):
    """Забытый клиент отпускает замок COM-сессии.

    Живой случай 20.11.2026: `disconnect` звал `clear_client`, а не
    `_drop_dead_session`, и замок оставался за сервером до перезапуска.
    """
    calls = []
    monkeypatch.setattr(session, "_client", object())
    monkeypatch.setattr(session.com_mutex, "release",
                        lambda: calls.append("release"))

    session.clear_client()

    assert calls == ["release"]
    assert session.current_client() is None


@pytest.fixture(autouse=True)
def _no_real_com_mutex(monkeypatch):
    """Тесты сессии не берут настоящий именованный замок.

    На живой машине замок может держать запущенный сервер; проверки
    `ensure_client` должны зависеть только от подделок COM.
    """
    monkeypatch.setattr(session.com_mutex, "acquire", lambda *a, **k: None)


@pytest.mark.anyio
async def test_disconnect_clears_degraded(monkeypatch):
    """disconnect: единственный выход из небезопасной сессии."""
    session.set_project(None)
    session.clear_client()
    session.mark_com_degraded("CloseProject: E_UNEXPECTED")
    try:
        text = _text(await mcp.call_tool("disconnect", {}))

        assert "Без изменений" in text
        assert session.com_degraded() is None
    finally:
        session.clear_com_degraded()


# ─── Актуальность файла проекта ────────────────────────────────────


def test_file_changed_on_disk_tracks_open_and_save(tmp_path):
    """Отпечаток ловит чужое сохранение и обновляется своей записью.

    Проект в памяти MCP не перечитывает файл: если человек сохранил его в
    другом `mmain.exe`, это видно только по отпечатку. `set_project` снимает
    его при открытии, `note_saved` обновляет после записи.
    """
    source = tmp_path / "m.prt"
    source.write_text("v1", encoding="utf-8")
    restore = _with_project(_WireProject({}, project_id=12),
                            source_path=str(source))
    try:
        assert session.file_changed_on_disk() is False

        source.write_text("version-2", encoding="utf-8")
        assert session.file_changed_on_disk() is True, \
            "чужое сохранение не замечено"

        session.note_saved(str(source))
        assert session.file_changed_on_disk() is False, \
            "своя запись обязана обновить отпечаток"

        source.unlink()
        assert session.file_changed_on_disk() is True, \
            "пропавший файл тоже расхождение"
    finally:
        restore()


def test_file_changed_on_disk_is_unknown_without_file():
    """Проект из шаблона: файла нет, судить нечем."""
    restore = _with_project(_WireProject({}, project_id=13))
    try:
        assert session.file_changed_on_disk() is None
    finally:
        restore()


def test_note_saved_moves_stamp_to_new_file(tmp_path):
    """Сохранение в другой файл переносит отпечаток на новый источник."""
    first = tmp_path / "a.prt"
    second = tmp_path / "b.prt"
    first.write_text("a", encoding="utf-8")
    second.write_text("b", encoding="utf-8")
    restore = _with_project(_WireProject({}, project_id=14),
                            source_path=str(first))
    try:
        session.note_saved(str(second))
        assert session.opened_from() == str(second)
        assert session.file_changed_on_disk() is False

        first.write_text("a-longer", encoding="utf-8")
        assert session.file_changed_on_disk() is False, \
            "прежний файл уже не источник истины"
    finally:
        restore()


def test_replace_project_same_id_forgets_file_stamp(tmp_path):
    """Совпавший id не доказывает, что файл перечитан: отпечаток забыт.

    `replace_project` при совпадении id пропускает закрытие прежнего
    экземпляра; среда могла вернуть уже открытый проект, а не прочитать файл
    заново. `file_changed_on_disk` обязан сказать None, а не False.
    """
    source = tmp_path / "m.prt"
    source.write_text("v1", encoding="utf-8")
    restore = _with_project(_WireProject({}, project_id=7),
                            source_path=str(source))
    try:
        assert session.file_changed_on_disk() is False

        session.replace_project(_WireProject({}, project_id=7),
                                source_path=str(source))

        assert session.file_changed_on_disk() is None, \
            "совпавший id выдан за перечитывание файла"
    finally:
        restore()


# ─── Единая аренда профиля библиотеки (Task 8) ───────────────────


class _SharedLease:
    """Общее состояние профиля для подменного COMClient."""

    def __init__(self) -> None:
        self.held = False
        self.busy_errors = 0


def _lease_client_factory(monkeypatch, state: _SharedLease, *,
                          owned=True):
    from simintech_api.headless import ProfileBusyError

    made = []

    class _LeaseClient(_FreshClient):
        def __init__(self, *args, **kwargs):
            super().__init__(ownership=None)
            self.lease_state = state
            self.disconnect_calls = 0

        def connect(self):
            if self.lease_state.held:
                self.lease_state.busy_errors += 1
                raise ProfileBusyError(holder_pid=777)
            self.lease_state.held = True
            return self

        def disconnect(self):
            self.disconnect_calls += 1
            self.disconnected = True
            self.lease_state.held = False

    def factory(silent_mode=True):
        client = _LeaseClient()
        made.append(client)
        return client

    monkeypatch.setattr(session, "COMClient", factory)
    return made


def test_ensure_client_does_not_take_extra_com_mutex(monkeypatch):
    calls = []

    def boom(*args, **kwargs):
        calls.append("acquire")
        raise AssertionError("лишний com_mutex.acquire")

    state = _SharedLease()
    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session.com_mutex, "acquire", boom)
    made = _lease_client_factory(monkeypatch, state)

    client = session.ensure_client()

    assert calls == []
    assert made == [client]
    assert state.held is True, "единую аренду держит библиотечный клиент"


def test_drop_dead_session_releases_library_lease_for_reconnect(monkeypatch):
    """Сброс мёртвого клиента отпускает аренду и не запирает профиль.

    Прежняя ошибка: `_drop_dead_session`/`reset_session` забывали клиента,
    не вызывая `disconnect()`, и library lease оставался удержанным до
    выхода процесса; следующий connect получал ProfileBusyError.
    """
    state = _SharedLease()
    monkeypatch.setattr(session, "_client", None)
    made = _lease_client_factory(monkeypatch, state)

    first = session.ensure_client()
    assert state.held is True

    def dead_disconnect(self):
        self.disconnect_calls += 1
        state.held = False

    first.disconnect = dead_disconnect.__get__(first)
    first.get_process_id = lambda: (_ for _ in ()).throw(
        ComConnectionError("COM-сервер не отвечает"))

    second = session.ensure_client()

    assert second is not first
    assert first.disconnect_calls == 1
    assert state.held is True, "аренда снова у нового клиента"
    assert state.busy_errors == 0
    assert made == [first, second]


def test_drop_dead_session_shuts_down_task6_lease_client(monkeypatch):
    """Мёртвый прокси с живым OWNED-процессом закрывается через `shutdown`.

    `disconnect()` библиотеки намеренно не отпускает аренду, пока жив
    собственный процесс; забытый клиент не смог бы его завершить, и новый
    `connect()` получил бы `ProfileBusyError` на свой же PID.
    """
    state = _SharedLease()
    monkeypatch.setattr(session, "_client", None)
    made = _lease_client_factory(monkeypatch, state)
    first = session.ensure_client()
    events = {"shutdown": 0, "disconnect": 0}
    first.process_alive = True

    def disconnect_task6(self):
        self.disconnect_calls += 1
        events["disconnect"] += 1
        if self.process_alive:
            return
        state.held = False

    def shutdown_task6(self):
        events["shutdown"] += 1
        self.shutdown_called = True
        self.process_alive = False
        state.held = False
        return True

    first.disconnect = disconnect_task6.__get__(first)
    first.shutdown = shutdown_task6.__get__(first)
    first.get_process_id = lambda: (_ for _ in ()).throw(
        ComConnectionError("COM-сервер не отвечает"))

    second = session.ensure_client()

    assert events["shutdown"] == 1
    assert second is not first
    assert state.held is True, "аренда снова у нового клиента"
    assert state.busy_errors == 0
    assert made == [first, second]


def test_drop_dead_session_keeps_lease_when_shutdown_unconfirmed(
        monkeypatch):
    state = _SharedLease()
    monkeypatch.setattr(session, "_client", None)
    made = _lease_client_factory(monkeypatch, state)
    first = session.ensure_client()
    first.process_alive = True

    def disconnect_task6(self):
        self.disconnect_calls += 1
        if self.process_alive:
            return
        state.held = False

    def shutdown_task6(self):
        self.shutdown_called = True
        return False

    first.disconnect = disconnect_task6.__get__(first)
    first.shutdown = shutdown_task6.__get__(first)
    first.get_process_id = lambda: (_ for _ in ()).throw(
        ComConnectionError("COM-сервер не отвечает"))

    with pytest.raises(ToolError) as excinfo:
        session.ensure_client()

    assert "занята" in str(excinfo.value)
    assert state.held is True
    assert state.busy_errors == 1
    assert made[0] is first
    assert session.current_client() is None


def test_clear_client_and_reset_session_release_lease_rules(monkeypatch):
    state = _SharedLease()
    monkeypatch.setattr(session, "_client", None)
    made = _lease_client_factory(monkeypatch, state)
    client = session.ensure_client()

    session.clear_client(release_lock=False)
    assert client.disconnect_calls == 0, "disconnect сам снимет процесс"
    assert state.held is True

    # Возвращаем клиента как живой; сброс с release_lock=True отпускает аренду.
    monkeypatch.setattr(session, "_client", client)
    session._drop_dead_session(release_lock=True)
    assert client.disconnect_calls == 1
    assert state.held is False

    # reset_session с release_lock=False не трогает чужой/зависший поток.
    other = made[-1]
    monkeypatch.setattr(session, "_client", other)
    other.disconnect_calls = 0
    session.reset_session(release_lock=False)
    assert other.disconnect_calls == 0


def test_profile_lock_held_reads_library_owner_state(monkeypatch):
    import simintech_api.headless as headless

    monkeypatch.setattr(session.com_mutex, "is_held", lambda: False)
    monkeypatch.setattr(
        headless, "read_owner_state",
        lambda *a, **k: {"holder_pid": os.getpid()})
    assert session.profile_lock_held() is True

    monkeypatch.setattr(
        headless, "read_owner_state",
        lambda *a, **k: {"holder_pid": os.getpid() + 1})
    assert session.profile_lock_held() is False

    monkeypatch.setattr(headless, "read_owner_state",
                        lambda *a, **k: {"holder_pid": None})
    assert session.profile_lock_held() is False


def test_profile_lock_held_by_other_thread_from_state(monkeypatch):
    import threading

    import simintech_api.headless as headless

    monkeypatch.setattr(session.com_mutex, "held_by_other_thread",
                        lambda: False)
    monkeypatch.setattr(
        headless, "read_owner_state",
        lambda *a, **k: {
            "holder_pid": os.getpid(),
            "state": {"thread_id": threading.get_ident() + 1},
        })
    assert session.profile_lock_held_by_other_thread() is True

    monkeypatch.setattr(
        headless, "read_owner_state",
        lambda *a, **k: {
            "holder_pid": os.getpid(),
            "state": {"thread_id": threading.get_ident()},
        })
    assert session.profile_lock_held_by_other_thread() is False
