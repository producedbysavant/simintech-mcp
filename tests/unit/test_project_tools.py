"""Жизненный цикл проекта: создание, расчёт, сохранение."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from simintech_api import ComCallError, ProjectError

from simintech_mcp.server import mcp

from simintech_mcp import session
from simintech_mcp.tools import project as project_tools
from simintech_mcp.tools import project_save as project_save_tools

from _support import (
    _OwnedClientStub,
    _SavableProject,
    _TemplateProject,
    _WireProject,
    _error,
    _install_fake_template,
    _install_savable,
    _resource_text,
    _text,
    _visible_prt,
    _visible_xprt,
    all_tools,
)


@pytest.mark.anyio
async def test_status_on_linux():
    """status() на Linux сообщает о несовместимости платформы."""
    if sys.platform == "win32":
        pytest.skip("Тест для не-Windows окружения")
    result = await mcp.call_tool("status", {})
    text = result[0].text if isinstance(result, (list, tuple)) else str(result)
    assert "Windows" in text


@pytest.mark.anyio
async def test_create_project_uses_template_and_sets_end_time(monkeypatch):
    """create_project идёт через шаблон и применяет end_time."""

    project, opened = _install_fake_template(monkeypatch)

    text = _text(await mcp.call_tool("create_project", {"end_time": 2.5}))

    assert opened == [project], "проект должен создаваться из шаблона"
    assert project.end_time == 2.5
    assert "2.5 с" in text
    assert session.current_project() is project


@pytest.mark.anyio
async def test_create_project_rejects_non_positive_end_time(monkeypatch):
    """Неверное время отвергается ДО открытия шаблона.

    Иначе созданный проект остался бы висеть в mmain.exe: он не попал бы ни в
    `_project`, ни в закрытие.
    """
    _project_obj, opened = _install_fake_template(monkeypatch)

    text = await _error("create_project", {"end_time": 0})

    assert "положительным" in text
    assert opened == [], "шаблон открывать было нельзя"


@pytest.mark.anyio
async def test_open_project_names_file_and_reports_switch(monkeypatch, tmp_path):
    """open_project называет файл и смену проекта (issue #18).

    Раньше ответ был «Проект открыт (id=17)»: агент не видел, какой файл
    стал текущим и на какой сменён, — на этом и разошлись образец и правка.
    """

    # Путь существует по-настоящему: open_project проверяет его до COM
    # (см. test_open_project_refuses_missing_file_before_com).
    target = tmp_path / "sub_TractionState.prt"
    target.write_text("", encoding="utf-8")
    opened = _WireProject({}, project_id=17)
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(lambda client, path: opened))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(_WireProject({}, project_id=12),
                        source_path=r"C:\a\CoolInt.prt")
    try:
        text = _text(await mcp.call_tool(
            "open_project", {"path": str(target)}))

        assert "Проект открыт: «sub_TractionState.prt» (id=17)" in text
        assert "СМЕНИЛСЯ" in text
        assert "было «CoolInt.prt» (id=12)" in text
        assert session.current_project() is opened
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_open_project_refuses_missing_file_before_com(
        monkeypatch, tmp_path):
    """Несуществующий путь — отказ до COM (живой замер 03.10.2026).

    `OpenProject` на таком пути возвращает ненулевой id: среда показывает
    модальное «Cannot open file…», но наружу это не выходит —
    `GetOpenedFileName` открытого «проекта» возвращает тот же путь. Без
    предпроверки инструмент отчитался бы «Проект открыт», и агент работал
    бы с пустым проектом-фантомом.
    """

    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("COM трогать нельзя: файла нет")

    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(_must_not_be_called))
    monkeypatch.setattr(session, "ensure_client", _must_not_be_called)

    text = await _error(
        "open_project", {"path": str(tmp_path / "nope.prt")})

    assert "не найден" in text


@pytest.mark.anyio
async def test_open_project_requires_absolute_path(monkeypatch):
    """Относительный путь — отказ до COM (находка ревью).

    Предпроверка раскрыла бы его от рабочего каталога процесса сервера, а
    среда — от своего; на этом они расходятся, и проверка либо пропустила бы
    чужой файл, либо отказала бы там, где среда открыла бы.
    """

    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("COM трогать нельзя: путь не абсолютный")

    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(_must_not_be_called))
    monkeypatch.setattr(session, "ensure_client", _must_not_be_called)

    text = await _error("open_project", {"path": "model.prt"})

    assert "абсолют" in text


@pytest.mark.anyio
async def test_open_project_resolves_path_before_com(monkeypatch, tmp_path):
    """В COM уходит полностью определённый путь (хвост находки ревью).

    Windows-путь без диска (`\\foo\\m.prt`) абсолютен, но каждый процесс
    раскрывает его от своего текущего диска — та же расходимость, что у
    относительных путей. Путь нормализуется до проверки и подачи в COM:
    что проверили, то и откроется.
    """
    (tmp_path / "sub").mkdir()
    target = tmp_path / "model.prt"
    target.write_text("", encoding="utf-8")
    tricky = tmp_path / "sub" / ".." / "model.prt"
    opened = _WireProject({}, project_id=5)
    seen = {}

    def fake_open(client, path):
        seen["path"] = path
        return opened

    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(fake_open))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    prev_project, prev_path = session.current_project(), session._project_path
    try:
        _text(await mcp.call_tool("open_project", {"path": str(tricky)}))

        assert seen["path"] == str(target)
        assert session.current_project() is opened
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_mutating_tool_marks_unsaved(monkeypatch):
    """Мутирующий инструмент помечает несохранённые правки (issue #18).

    Счёт читает `reload_project` («правки отброшены» против «перечитан тот
    же файл»); ставит его обвязка — одна точка на все мутирующие инструменты
    (`runtime._append_mutation_note`): заведи счёт инструменты сами, новый
    мутирующий выпал бы из него молча.
    """
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(_TemplateProject())
    try:
        assert not session.unsaved_changes()

        _text(await mcp.call_tool("set_calc_time", {"seconds": 1.0}))

        assert session.unsaved_changes()
    finally:
        session.set_project(prev_project, source_path=prev_path)


# ─── reload_project (issue #18, п.3) ──────────────────────────────


def _install_reload(monkeypatch, tmp_path):
    """Общая обвязка reload-тестов: файл на диске, прежний проект, фейк open."""

    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("Project.open трогать нельзя")

    target = tmp_path / "CoolInt.prt"
    target.write_text("x", encoding="utf-8")
    opened = _WireProject({}, project_id=17)
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(lambda client, path: opened))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    previous = _WireProject({}, project_id=12)
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(previous, source_path=str(target))
    return target, previous, opened, prev_project, prev_path, \
        _must_not_be_called


@pytest.mark.anyio
async def test_reload_project_without_project_names_the_way_out(monkeypatch):
    """Проекта нет — отказ называет причину и ведёт к `open_project`.

    Живой случай 04.10.2026: после перезапуска SimInTech сессия отвечала
    «подключён», а reload звал к `create_project` — хотя файл проекта есть, и
    правильный выход другой: открыть его заново. Причина «проект не переживает
    смену инстанса» обязана быть названа, иначе отказ читается как «проекта не
    бывало».
    """
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(None)
    try:
        text = await _error("reload_project", {})

        assert "откатывать нечего" in text
        assert "open_project" in text
        assert "create_project" not in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_reopens_from_file(monkeypatch, tmp_path):
    """reload_project закрывает текущий экземпляр и открывает файл заново.

    Прежний экземпляр закрывается **без сохранения** — правки, не записанные
    `save_project`, отбрасываются (issue #18: откат того, что раньше делали
    вручную переоткрытием).
    """
    target, previous, opened, prev_project, prev_path, _ = \
        _install_reload(monkeypatch, tmp_path)
    try:
        text = _text(await mcp.call_tool("reload_project", {}))

        assert "ПЕРЕОТКРЫТ ИЗ ФАЙЛА" in text
        assert "было «CoolInt.prt» (id=12)" in text
        assert "стало «CoolInt.prt» (id=17)" in text
        assert "Несохранённых правок не было" in text
        assert previous.closed, "прежний экземпляр закрыт"
        assert session.current_project() is opened
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_says_when_edits_were_dropped(monkeypatch,
                                                           tmp_path):
    """Есть несохранённые правки — ответ называет их отброшенными.

    Счёт ведёт сессия: правку помечают мутирующие инструменты, снимает
    `save_project`; без счёта сообщение было бы ложью в одну из сторон.
    """
    target, previous, opened, prev_project, prev_path, _ = \
        _install_reload(monkeypatch, tmp_path)
    session.mark_mutated()
    try:
        text = _text(await mcp.call_tool("reload_project", {}))

        assert "Несохранённые правки прежнего экземпляра отброшены." in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_does_not_claim_drop_on_same_id(monkeypatch,
                                                             tmp_path):
    """Совпал COM id — «правки отброшены» не утверждаем (гвард не закрыл прежний).

    Находка ревью 04.10.2026: при совпадении id `replace_project` пропускает
    закрытие прежнего экземпляра, и хвост «отброшены» был бы ложью — состояние
    прежнего объекта не измерено. Обычный путь (id разошлись) проверен живым
    замером: правки действительно откатываются.
    """
    target = tmp_path / "CoolInt.prt"
    target.write_text("x", encoding="utf-8")
    previous = _WireProject({}, project_id=7)
    opened = _WireProject({}, project_id=7)        # тот же id — случай гварда
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(lambda client, path: opened))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(previous, source_path=str(target))
    session.mark_mutated()
    try:
        text = _text(await mcp.call_tool("reload_project", {}))

        assert "тот же id" in text
        assert "откат правок не подтверждён" in text
        assert "правки прежнего экземпляра отброшены" not in text, \
            "ложное «отброшены» при несостоявшемся закрытии"
    finally:
        session.set_project(prev_project, source_path=prev_path)


class _StuckCloseProject(_WireProject):
    """Прежний экземпляр, закрытие которого срывается (среда не отпустила)."""

    def close(self) -> None:
        raise RuntimeError("среда занята")


@pytest.mark.anyio
async def test_reload_project_does_not_claim_drop_when_close_failed(
        monkeypatch, tmp_path):
    """Закрытие прежнего сорвалось — «отброшены» не утверждаем.

    Находка ревью 04.10.2026: при срыве `CloseProject` прежний экземпляр
    остаётся жить с несохранёнными правками, и «отброшены» противоречило бы
    предупреждению `replace_project` в том же ответе (same-id случай —
    соседний тест; здесь id разные, срывается само закрытие).
    """
    target, previous, opened, prev_project, prev_path, _ = \
        _install_reload(monkeypatch, tmp_path)
    session.set_project(_StuckCloseProject({}, project_id=12),
                        source_path=str(target))
    session.mark_mutated()
    try:
        text = _text(await mcp.call_tool("reload_project", {}))

        assert "закрыть не удалось" in text, "предупреждение обязано быть"
        assert "прежнего экземпляра не отброшены" in text
        assert "прежнего экземпляра отброшены" not in text, \
            "ложное «отброшены» при сорвавшемся закрытии"
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_refuses_template_project(monkeypatch, tmp_path):
    """Проект из шаблона — отказ: файла нет, переоткрывать нечего."""
    target, previous, opened, prev_project, prev_path, must_not = \
        _install_reload(monkeypatch, tmp_path)
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(must_not))
    session.set_project(previous)  # source_path=None — проект из шаблона
    try:
        text = await _error("reload_project", {})

        assert "из шаблона" in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_refuses_pack_member(monkeypatch, tmp_path):
    """Участник пакета — отказ: закрытие исключило бы его из состава."""
    target, previous, opened, prev_project, prev_path, must_not = \
        _install_reload(monkeypatch, tmp_path)
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(must_not))
    monkeypatch.setattr(session, "pack_membership", lambda: True)
    try:
        text = await _error("reload_project", {})

        assert "участник пакета" in text
        assert "open_pack" in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_refuses_missing_file(monkeypatch, tmp_path):
    """Файл проекта исчез после открытия — откатывать не к чему."""
    target, previous, opened, prev_project, prev_path, must_not = \
        _install_reload(monkeypatch, tmp_path)
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(must_not))
    session.set_project(previous, source_path=str(tmp_path / "уехал.prt"))
    try:
        text = await _error("reload_project", {})

        assert "не найден" in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_open_project_directory_gets_hint(tmp_path):
    """Каталог вместо файла — отказ с подсказкой.

    Живой случай 03.10.2026: у демо поставки проект лежит в **одноимённом
    каталоге**, и путь без хвоста «\\Имя.prt» выглядит как файл — среда
    отвечает модальной ошибкой, а по COM промах неотличим (см. тест выше).
    """

    text = await _error("open_project", {"path": str(tmp_path)})

    assert "каталог" in text


@pytest.mark.anyio
async def test_create_project_reports_switch_from_previous(monkeypatch):
    """Создание поверх открытого проекта называет смену (issue #18)."""

    _project_obj, _opened = _install_fake_template(monkeypatch)
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(_WireProject({}, project_id=12),
                        source_path=r"C:\a\CoolInt.prt")
    try:
        text = _text(await mcp.call_tool("create_project", {}))

        assert "СМЕНИЛСЯ" in text
        assert "было «CoolInt.prt» (id=12)" in text
        assert "стало «проект из шаблона» (id=5)" in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_create_project_refuses_when_same_id(monkeypatch):
    """Совпал id: отказ, не утверждаем «создан».

    Живой замер 02.11.2026: после save_project create_project вернул тот же id,
    прежние блоки остались на странице. Имя файла у всех проектов из шаблона
    одинаковое, поэтому доказать создание нечем; безопасный исход - отказ.
    """
    previous = _WireProject({}, project_id=5)
    opened = _WireProject({}, project_id=5)
    monkeypatch.setattr(project_tools.Project, "from_template",
                        staticmethod(lambda client: opened))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    monkeypatch.setattr(session, "pack_membership", lambda: False)
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(previous)
    try:
        text = await _error("create_project", {})

        assert "Новый проект не подтверждён" in text
        assert "прежний id (5)" in text
        assert "close_pack" in text
        assert session.current_project() is previous, \
            "сессия не должна переключаться на тот же живой проект"
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_set_project_config_names_reinit(monkeypatch):
    """Запись настройки называет переинициализацию и сброс времени."""
    class _ConfigProject:
        def set_calc_setting(self, param, value):
            self.written = (param, value)

    project = _ConfigProject()
    monkeypatch.setattr(session, "ensure_project", lambda: project)

    text = _text(await mcp.call_tool(
        "set_project_config", {"param": "hmin", "value": "0.0001"}))

    assert project.written == ("hmin", "0.0001")
    assert "hmin = 0.0001" in text
    assert "следующей инициализации" in text
    assert "сбрасывает модельное время" in text


@pytest.mark.anyio
async def test_set_calc_time_delegates_to_project(monkeypatch):
    """set_calc_time передаёт значение в проект."""

    project = _TemplateProject()
    monkeypatch.setattr(session, "_project", project)

    text = _text(await mcp.call_tool("set_calc_time", {"seconds": 7.0}))

    assert project.end_time == 7.0
    assert "7.0 с" in text


def _temp_of(target) -> str:
    """Временный путь записи (`<имя>.tmp<PID><ext>`).

    PID в имени разделяет параллельные процессы: у каждого свой временный
    файл, и проверка одного не читает запись другого.
    """
    stem, ext = os.path.splitext(str(target))
    return f"{stem}.tmp{os.getpid()}{ext}"


@pytest.mark.anyio
async def test_save_project_defaults_to_xml(monkeypatch, tmp_path):
    """По умолчанию сохраняется XML, и перед записью показывается форма.

    Без показа формы в файл уходит признак «окно скрыто», и GUI открывает
    проект, не показывая окно модели. Запись идёт во временный файл рядом и
    заменяет целевой атомарно (`os.replace`): обрыв в момент записи боевой
    файл не трогает (репорт 08.10.2026 — 0-байтный проект после сбоя).
    """
    target = tmp_path / "m.xprt"
    project = _install_savable(monkeypatch)

    text = _text(await mcp.call_tool("save_project", {"path": str(target)}))

    assert project.calls == [("show_form", None), ("xml", _temp_of(target))], \
        "среда обязана писать временный файл, а не целевой"
    assert "XML" in text
    assert "Форма проекта показана" in text
    assert target.read_bytes() == _visible_xprt(), \
        "целевой файл не получил запись"
    assert not os.path.exists(_temp_of(target)), "временный хвост остался"


@pytest.mark.anyio
async def test_save_project_xml_visible_false_still_shows_form(
        monkeypatch, tmp_path):
    """XML-ветка требует FormShow даже при visible=False.

    SaveProjectXML на скрытой форме mmain.exe зависает или падает; поэтому
    для `.xprt` форма показывается всегда, а ответ честно называет это.
    """
    target = tmp_path / "m.xprt"
    project = _install_savable(monkeypatch)

    text = _text(await mcp.call_tool(
        "save_project", {"path": str(target), "visible": False}))

    assert project.calls == [("show_form", None), ("xml", _temp_of(target))]
    assert "форма проекта показана принудительно" in text
    assert target.exists()


@pytest.mark.anyio
async def test_save_project_binary_visible_false_skips_form(
        monkeypatch, tmp_path):
    """Бинарная headless-запись остаётся без FormShow."""
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch)

    text = _text(await mcp.call_tool(
        "save_project", {"path": str(target), "binary": True,
                         "visible": False}))

    assert project.calls == [("binary", _temp_of(target))]
    assert "Headless-сохранение" in text
    assert target.exists()


@pytest.mark.anyio
async def test_save_project_refuses_missing_parent_before_com(
        monkeypatch, tmp_path):
    """Отсутствующий каталог отвергается до COM и до показа формы."""
    target = tmp_path / "missing" / "m.xprt"
    project = _install_savable(monkeypatch)

    text = await _error("save_project", {"path": str(target)})

    assert "не найден" in text
    assert "каталог результатов" in text
    assert project.calls == [], "COM тронут до проверки каталога"


@pytest.mark.anyio
async def test_save_project_refuses_parent_file_before_com(
        monkeypatch, tmp_path):
    """Родитель-файл не каталог: отказ до COM."""
    blocker = tmp_path / "blocked"
    blocker.write_text("x", encoding="utf-8")
    project = _install_savable(monkeypatch)

    text = await _error(
        "save_project", {"path": str(blocker / "m.xprt")})

    assert "не каталог" in text
    assert project.calls == []


@pytest.mark.anyio
async def test_save_project_refuses_relative_path_before_com(
        monkeypatch, tmp_path):
    """Относительный путь расходится у сервера и COM-среды: отказ до COM."""
    project = _install_savable(monkeypatch)
    monkeypatch.chdir(tmp_path)

    text = await _error("save_project", {"path": "m.xprt"})

    assert "относительный" in text
    assert project.calls == []


@pytest.mark.anyio
async def test_save_project_refuses_unwritable_directory_before_com(
        monkeypatch, tmp_path):
    """Предварительная проверка записи отвергает каталог до COM."""
    target = tmp_path / "m.xprt"
    project = _install_savable(monkeypatch)
    monkeypatch.setattr(
        project_tools.os, "access", lambda path, mode: False)

    text = await _error("save_project", {"path": str(target)})

    assert "недоступен для записи" in text
    assert project.calls == []


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "win32", reason="имена Windows")
async def test_save_project_refuses_reserved_device_name(
        monkeypatch, tmp_path):
    """NUL.xprt отвергается до COM, а не после бесполезной записи."""
    target = tmp_path / "NUL.xprt"
    project = _install_savable(monkeypatch)

    text = await _error("save_project", {"path": str(target)})

    assert "зарезервировано" in text
    assert project.calls == []


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "win32", reason="имена Windows")
async def test_save_project_refuses_invalid_windows_characters(
        monkeypatch, tmp_path):
    """Недопустимый символ в имени отвергается до COM."""
    target = tmp_path / "bad?.xprt"
    project = _install_savable(monkeypatch)

    text = await _error("save_project", {"path": str(target)})

    assert "недопустимые для Windows" in text
    assert project.calls == []


@pytest.mark.anyio
async def test_save_project_refuses_directory_target(monkeypatch, tmp_path):
    """Путь-каталог не выдаётся за файл проекта."""
    target = tmp_path / "dir.xprt"
    target.mkdir()
    project = _install_savable(monkeypatch)

    text = await _error("save_project", {"path": str(target)})

    assert "указывает на каталог" in text
    assert project.calls == []


@pytest.mark.anyio
async def test_save_project_refuses_external_change(monkeypatch, tmp_path):
    """Сохранение поверх чужой правки файла: отказ до COM и до записи.

    `save_project` пишет проект из памяти MCP. Если тот же файл сохранил
    человек в другом `mmain.exe`, память устарела, и запись потеряла бы его
    правки. Отказ называют до показа формы, файл не трогается.
    """
    target = tmp_path / "m.prt"
    target.write_text("v1", encoding="utf-8")
    project = _install_savable(monkeypatch)
    monkeypatch.setattr(session, "_project_path", str(target))
    monkeypatch.setattr(session, "_project_stamp", (0, 0))

    text = await _error(
        "save_project", {"path": str(target), "binary": True})

    assert "изменён на диске" in text
    assert "Файл не тронут" in text
    assert "reload_project" in text
    assert project.calls == [], "COM тронут до проверки актуальности"


@pytest.mark.anyio
async def test_save_project_allows_new_path_after_external_change(
        monkeypatch, tmp_path):
    """Сохранение в другой файл не перезаписывает чужую правку."""
    source = tmp_path / "source.prt"
    source.write_text("v1", encoding="utf-8")
    target = tmp_path / "copy.prt"
    project = _install_savable(monkeypatch)
    monkeypatch.setattr(session, "_project_path", str(source))
    monkeypatch.setattr(session, "_project_stamp", (0, 0))

    text = _text(await mcp.call_tool(
        "save_project", {"path": str(target), "binary": True}))

    assert "сохранён" in text
    assert project.calls == [("show_form", None),
                             ("binary", _temp_of(target))]


@pytest.mark.anyio
async def test_save_project_refuses_save_back_after_external_change(
        monkeypatch, tmp_path):
    """Сохранение в другой файл не снимает защиту с прежнего источника."""
    source = tmp_path / "source.prt"
    source.write_text("v1", encoding="utf-8")
    target = tmp_path / "copy.prt"
    target.write_text("copy", encoding="utf-8")
    project = _install_savable(monkeypatch)
    session.set_project(project, source_path=str(source))
    session.note_saved(str(target))
    source.write_text("external", encoding="utf-8")

    text = await _error(
        "save_project", {"path": str(source), "binary": True})

    assert "изменён на диске" in text
    assert project.calls == [], "COM тронут до проверки прежнего источника"


@pytest.mark.anyio
async def test_save_project_refuses_hard_link_to_changed_source(
        monkeypatch, tmp_path):
    """Другое имя того же файла не обходит запрет перезаписи."""
    source = tmp_path / "source.prt"
    source.write_text("v1", encoding="utf-8")
    alias = tmp_path / "alias.prt"
    try:
        os.link(source, alias)
    except OSError:
        pytest.skip("жёсткие ссылки не поддерживаются")
    project = _install_savable(monkeypatch)
    monkeypatch.setattr(session, "_project_path", str(source))
    monkeypatch.setattr(session, "_project_stamp", (0, 0))

    text = await _error(
        "save_project", {"path": str(alias), "binary": True})

    assert "изменён на диске" in text
    assert project.calls == []


@pytest.mark.anyio
async def test_save_project_description_warns_about_repo_disk():
    """Полная справка называет риск каталога репозитория и рабочий обход."""
    description = await _resource_text("simintech://tools/save_project")
    assert "каталог репозитория" in description
    assert "каталог результатов" in description
    assert "таймаут" in description


@pytest.mark.anyio
async def test_save_project_binary_flag_writes_prt(monkeypatch, tmp_path):
    """binary=True пишет нативный .prt — его открывает GUI SimInTech."""
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch)

    text = _text(await mcp.call_tool(
        "save_project", {"path": str(target), "binary": True}))

    assert project.calls == [("show_form", None), ("binary", _temp_of(target))]
    assert ".prt" in text
    assert target.read_bytes() == _visible_prt()


@pytest.mark.anyio
async def test_save_project_updates_session_path(monkeypatch, tmp_path):
    """После записи сессия знает сохранённый файл, а не шаблон.

    COM-имя у проекта из шаблона остаётся именем шаблона; метки и
    `reload_project` должны опираться на путь, который записал `save_project`.
    """
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch)
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(project, source_path=None)
    try:
        _text(await mcp.call_tool(
            "save_project", {"path": str(target), "binary": True}))

        assert session.opened_from() == str(target)
        assert "m.prt" in session.project_label()
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_save_project_failure_keeps_session_path(monkeypatch, tmp_path):
    """Незавершённое сохранение путь сессии не меняет."""
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch, writes=False)
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(project, source_path=None)
    try:
        await _error("save_project", {"path": str(target), "binary": True})

        assert session.opened_from() is None, \
            "путь не должен меняться до состоявшейся замены"
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_reload_project_uses_saved_path(monkeypatch, tmp_path):
    """После save_project reload переоткрывает сохранённый файл, не шаблон."""
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch)
    prev_project, prev_path = session.current_project(), session._project_path
    session.set_project(project, source_path=None)
    try:
        _text(await mcp.call_tool(
            "save_project", {"path": str(target), "binary": True}))
        opened = _WireProject({}, project_id=9)
        monkeypatch.setattr(project_tools.Project, "open",
                            staticmethod(lambda client, path: opened))
        monkeypatch.setattr(session, "ensure_client", lambda: object())
        monkeypatch.setattr(session, "pack_membership", lambda: False)

        text = _text(await mcp.call_tool("reload_project", {}))

        assert "ПЕРЕОТКРЫТ ИЗ ФАЙЛА" in text
        assert "создан из шаблона" not in text
    finally:
        session.set_project(prev_project, source_path=prev_path)


@pytest.mark.anyio
async def test_save_project_has_no_hidden_window_option(monkeypatch, tmp_path):
    """Возможности записать проект с невидимым окном больше нет.

    Инструмент больше не принимает `show_form`: невидимый проект в GUI
    выглядит как «не открылся», и такой файл нельзя выдавать за результат
    сохранения (живой случай 27.10.2026).
    """
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch)

    tools = await all_tools()
    schema = next(tool.parameters for tool in tools
                  if tool.name == "save_project")
    assert "show_form" not in (schema.get("properties") or {})

    with pytest.raises(Exception):
        await mcp.call_tool("save_project", {
            "path": str(target), "binary": True, "show_form": False})
    assert project.calls == []
    assert not target.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("binary,name", [(True, "m.prt"), (False, "m.xprt")])
async def test_save_project_refuses_invisible_write(monkeypatch, tmp_path,
                                                    binary, name):
    """Запись с visible=0 отвергается до замены целевого файла.

    `FormShow` вызван, но среда всё равно записала «окно скрыто»: файл
    помечен невидимым, GUI покажет пустую рамку. Проверка обязана поймать это
    по содержимому, а не верить ответу среды.
    """
    target = tmp_path / name
    _install_savable(monkeypatch, visible=0)

    text = await _error("save_project",
                        {"path": str(target), "binary": binary})

    assert "невидим" in text
    assert "FormShow" in text
    assert not target.exists(), "невидимый файл не должен заменить целевой"
    assert not os.path.exists(_temp_of(target)), "временный хвост остался"


@pytest.mark.anyio
async def test_save_project_keeps_temp_when_visibility_unreadable(
        monkeypatch, tmp_path):
    """Если проверка не прочитала записанный файл, временный файл цел.

    Антивирус или индексатор может на мгновение запереть свежий `.tmp`.
    Сырой `OSError` уходил в `except BaseException` и удалял единственную
    запись; теперь отказ называет файл и оставляет его.
    """
    target = tmp_path / "m.xprt"
    _install_savable(monkeypatch)

    def _locked(path, binary):
        raise project_tools._UnverifiedSave("файл занят")

    monkeypatch.setattr(project_save_tools, "visible_flag", _locked)

    text = await _error("save_project", {"path": str(target)})

    assert "файл занят" in text
    assert os.path.exists(_temp_of(target)), "записанный файл потерян"
    assert not target.exists()


def test_visible_flag_reads_project_block_not_first_tag(tmp_path):
    """Чужой `<visible>` до `<project>` не подменяет признак формы."""
    path = tmp_path / "m.xprt"
    path.write_bytes(
        b"<Header><other><visible>`0`</visible></other>"
        b"<project><visible>`1`</visible></project></Header>")

    assert project_tools._visible_flag(str(path), False) == 1


def test_visible_flag_wraps_oserror(tmp_path):
    """Каталог вместо файла даёт отказ проверки, а не сырой OSError."""
    with pytest.raises(project_tools._UnverifiedSave):
        project_tools._visible_flag(str(tmp_path), False)


@pytest.mark.anyio
@pytest.mark.parametrize("state", [1, 3, 7])
async def test_save_project_refuses_non_stopped_project(
        monkeypatch, tmp_path, state):
    """Ненулевое состояние - отказ до формы и записи.

    На состоянии 1/3/7 SaveProjectBinary может зависнуть вместе с COM-потоком;
    ждать 120 с и терять сессию нельзя.
    """
    target = tmp_path / "m.prt"
    project = _install_savable(monkeypatch, state=state)

    text = await _error("save_project",
                        {"path": str(target), "binary": True})

    assert "не в остановленном состоянии" in text
    assert f"состояние {state}" in text
    assert "stop" in text
    assert project.calls == [], "форма и запись не должны вызываться"
    assert not target.exists()


@pytest.mark.anyio
async def test_save_project_refuses_unreadable_state(monkeypatch, tmp_path):
    """Нечитаемое состояние - отказ: неизвестное не обещает безопасность."""
    target = tmp_path / "m.prt"
    project = _install_savable(
        monkeypatch, state_error=OSError("COM не отвечает"))

    text = await _error("save_project",
                        {"path": str(target), "binary": True})

    assert "состояние проекта не прочитано" in text
    assert "COM не отвечает" in text
    assert "файл не тронут" in text
    assert project.calls == []
    assert not target.exists()


@pytest.mark.anyio
async def test_save_project_failure_is_error(monkeypatch, tmp_path):
    """Неудачная запись — отказ, а не ответ «проект сохранён»."""
    project = _install_savable(monkeypatch, raises=True)
    target = tmp_path / "m.prt"

    text = await _error(
        "save_project", {"path": str(target), "binary": True})

    assert "диск переполнен" in text
    assert any(kind == "binary" for kind, _ in project.calls), \
        "сбой обязан дойти до записи, а не случиться на показе формы"


@pytest.mark.anyio
async def test_save_project_failure_keeps_target_intact(monkeypatch, tmp_path):
    """Сбой записи не трогает боевой файл — ради этого запись идёт через tmp.

    Репорт 08.10.2026: сбой в момент записи оставлял целевой .prt нулевым
    (среда открывала файл и не наполняла). Теперь среда пишет временный
    файл, и целевой при сбое остаётся прежним.
    """
    target = tmp_path / "m.xprt"
    target.write_bytes(b"<old/>")
    _install_savable(monkeypatch, raises=True)

    text = await _error("save_project", {"path": str(target)})

    assert "диск переполнен" in text
    assert target.read_bytes() == b"<old/>", "боевой файл тронут при сбое"
    assert not os.path.exists(_temp_of(target)), "временный хвост остался"


@pytest.mark.anyio
async def test_save_project_refuses_zero_byte_write(monkeypatch, tmp_path):
    """Файл нулевой длины — отказ, а не «сохранено» (оборванная запись).

    Прежняя проверка считала успехом любое расхождение размера — в том числе
    обрезание до нуля; репорт 08.10.2026 показал, что так выглядит оборванная
    запись, и отвечать на неё «сохранено» нельзя.
    """
    class _ZeroByte(_SavableProject):
        def save_xml(self, path: str) -> None:
            self.calls.append(("xml", path))
            Path(path).write_bytes(b"")

    target = tmp_path / "m.xprt"
    monkeypatch.setattr(session, "_project", _ZeroByte())

    text = await _error("save_project", {"path": str(target)})

    assert "нулевой длины" in text
    assert not target.exists(), "нулевой файл заменой проходить не должен"
    assert not os.path.exists(_temp_of(target))


@pytest.mark.anyio
async def test_save_project_keeps_temp_when_replace_fails(monkeypatch,
                                                          tmp_path):
    """Замена не прошла (целевой занят?) — записанное не теряется.

    Отказ называет временный файл, где лежит результат: целевой не тронут,
    а записанное можно спасти руками.
    """
    target = tmp_path / "m.xprt"
    target.write_bytes(b"<old/>")
    _install_savable(monkeypatch)

    def _boom(src, dst):
        raise OSError(13, "файл занят другой программой")

    monkeypatch.setattr(project_tools.os, "replace", _boom)

    text = await _error("save_project", {"path": str(target)})

    assert "заменить" in text
    tmp = _temp_of(target)
    assert os.path.exists(tmp), "записанный временный файл потерян"
    assert Path(tmp).read_bytes() == _visible_xprt()
    assert target.read_bytes() == b"<old/>", "целевой файл тронут"


@pytest.mark.anyio
async def test_save_project_refuses_silent_missing_file(monkeypatch, tmp_path):
    """«Успех без файла» — отказ с диагнозом залипшей сессии (code#21).

    Живой симптом: `SaveProjectXML` сообщает об успехе, файла нет; следом
    `CloseProject` падает с Access violation. Отчитаться «сохранено» здесь —
    соврать клиенту, поэтому запись проверяется по диску. Запись идёт во
    временный файл, поэтому отказ ещё и свидетельствует: целевой не тронут.
    """
    target = tmp_path / "m.xprt"
    _install_savable(monkeypatch, writes=False)

    text = await _error("save_project", {"path": str(target)})

    assert "не записан" in text
    assert "не появился" in text
    assert "#21" in text
    assert "disconnect" in text
    assert "не тронут" in text, "отказ обязан сказать, что целевой цел"
    assert not target.exists()


@pytest.mark.anyio
async def test_save_project_refuses_untouched_existing_file(
        monkeypatch, tmp_path):
    """Прежний боевой файл за результат записи не принимается.

    При залипании не создаётся и временный файл — отказ; целевой при этом
    остаётся прежним.
    """
    target = tmp_path / "m.xprt"
    target.write_bytes(b"<old/>")
    _install_savable(monkeypatch, writes=False)

    text = await _error("save_project", {"path": str(target)})

    assert "не появился" in text
    assert "#21" in text
    assert target.read_bytes() == b"<old/>"


@pytest.mark.anyio
@pytest.mark.parametrize("name,binary,distinct", [
    ("m.prt", False, "сохраняем XML"),
    ("m.xprt", True, "сохраняем нативный"),
    # Win32 сам отбрасывает хвостовые точки/пробелы последнего компонента:
    # «m.prt » на диске — это «m.prt», и проверка по сырой строке такое
    # имя пропускала.
    ("m.prt ", False, "сохраняем XML"),
    ("m.xprt.", True, "сохраняем нативный"),
])
async def test_save_project_refuses_format_extension_mismatch(
        monkeypatch, tmp_path, name, binary, distinct):
    """Имя обещает не тот формат, которым пишем, — отказ до всякой работы.

    Среда выбирает формат по расширению: XML, записанный в файл `.prt`, GUI
    показал «Ошибка загрузки страницы проекта: data error» (живой случай
    02.10.2026 — тот же текст под именем `.xprt` открылся). Проверка обязана
    стоять до COM-вызовов: ни формы, ни записи.

    `distinct` — фрагмент, которым направления отказа отличаются: общие
    «.xprt»/«.prt» есть в обоих текстах, и перепутанные ветки на них не
    видны.
    """
    project = _install_savable(monkeypatch)

    text = await _error("save_project",
                        {"path": str(tmp_path / name), "binary": binary})

    assert distinct in text, "отказ обязан называть формат, которым пишем"
    assert ".xprt" in text and ".prt" in text
    assert project.calls == [], "проверка формата прошла после COM-работы"


class _CoarseTimestampProject(_SavableProject):
    """Запись действительна, но ФС с грубым временем: метка правки не встала.

    FAT хранит время с точностью 2 с, сетевые shares — 1 с: перезапись в ту
    же секунду не меняет ни метку, ни размер (содержимое записывается той же
    длины). Подделка моделирует ровно этот переход: файл **перезаписан
    другим содержимым**, метка восстановлена на прежнюю.
    """

    def save_xml(self, path: str) -> None:
        # Порядок как у базовой подделки (`_record`): запись в журнал →
        # ручка raises → ручка writes → файл. Переопределение не смеет
        # оставлять ручки молча нерабочими (находка ревью).
        self.calls.append(("xml", path))
        if self._raises:
            raise RuntimeError("диск переполнен")
        if not self._writes:
            return
        old = os.stat(path)
        Path(path).write_bytes(_visible_xprt())
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))


class _IdenticalRewriteProject(_SavableProject):
    """Перезапись идентичным содержимым с той же меткой (грубая ФС)."""

    def save_xml(self, path: str) -> None:
        self.calls.append(("xml", path))
        if self._raises:
            raise RuntimeError("диск переполнен")
        if not self._writes:
            return
        old = os.stat(path)
        raw = Path(path).read_bytes()
        Path(path).write_bytes(raw)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))


@pytest.mark.anyio
async def test_save_project_accepts_coarse_timestamp_fs(monkeypatch, tmp_path):
    """ФС с грубым временем: перезапись в ту же секунду — не «не записано».

    У FAT (2 с) и сетевых shares (1 с) успешная запись может не изменить
    метку времени; размер тоже совпадает (содержимое той же длины), и
    прежняя проверка по метке ложно отказывала бы в успехе (замечание
    ревью mcp#26). Содержимое при этом другое — вердикт «записано» по нему
    верен. Сценарий с хвостом временного файла (от прошлого сбоя) — тот, где
    сверка доходит до содержимого.
    """
    target = tmp_path / "m.xprt"
    Path(_temp_of(target)).write_bytes(b"<old/>")
    monkeypatch.setattr(session, "_project", _CoarseTimestampProject())

    text = _text(await mcp.call_tool("save_project", {"path": str(target)}))

    assert "сохранён" in text
    assert target.read_bytes() == _visible_xprt()


@pytest.mark.anyio
async def test_save_project_refuses_identical_rewrite_on_coarse_fs(
        monkeypatch, tmp_path):
    """Идентичная перезапись с той же меткой — отказ: от залипания неотличима.

    Остаток проверки назван в докстринге честно: если ни метка, ни размер,
    ни содержимое не разошлись, отличить состоявшуюся запись от залипшей
    сессии нечем — и «сохранено» здесь было бы догадкой.
    """
    target = tmp_path / "m.xprt"
    Path(_temp_of(target)).write_bytes(_visible_xprt())
    monkeypatch.setattr(session, "_project", _IdenticalRewriteProject())

    text = await _error("save_project", {"path": str(target)})

    assert "не обнов" in text
    assert "#21" in text
    assert not target.exists(), "отказ не имеет права заменять целевой"


def test_status_is_passive_without_session(monkeypatch):
    """`status` пассивен: не создаёт клиента и не подключается к COM."""

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)

    def unavailable():
        raise AssertionError("status не должен вызывать ensure_client")

    monkeypatch.setattr(session, "ensure_client", unavailable)

    text = project_tools.status()

    assert "Активной сессии нет" in text
    assert "Режим исполнения" in text


def test_status_names_ownership(monkeypatch):
    """`status` называет владение уже открытой сессии без COM-опроса."""

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(session, "_client", _OwnedClientStub())

    def unavailable():
        raise AssertionError("status не должен вызывать ensure_client")

    monkeypatch.setattr(session, "ensure_client", unavailable)

    text = project_tools.status()

    assert "PID=4242" in text
    assert "ownership=owned" in text
    assert "пассивно" in text


def test_status_reports_foreign_profile_lock(monkeypatch):
    """status видит замок профиля, даже когда своей сессии нет."""
    from simintech_mcp import profile_diag

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(session, "_client", None)
    monkeypatch.setattr(session, "_project", None)
    monkeypatch.setattr(profile_diag, "lock_diagnostics", lambda: {
        "mutex_held": True, "stale_files": False, "owner_pid": 4242,
        "owner_kind": "com", "owner_opid": "", "acquired_at": 1.0,
        "cleanup_status": "active", "cleanup_error": None,
        "owner_alive": True, "owner_file_exists": True,
        "state_file_exists": True, "holder": "foreign",
    })

    text = project_tools.status()

    assert "Активной сессии нет" in text
    assert "Замок профиля: занят другим живым процессом" in text
    assert "PID=4242" in text
    assert "cleanup_status=active" in text


# ─── Фатальный CloseProject при переключении ─────────────────────


class _FatalCloseProject(_WireProject):
    """Прежний проект, CloseProject которого даёт E_UNEXPECTED (AV)."""

    def close(self) -> None:
        raise ComCallError("CloseProject", hr=-2147418113,
                           message="Разрушительный сбой")


@pytest.mark.anyio
async def test_open_project_close_av_degrades_session(monkeypatch, tmp_path):
    """AV при закрытии прежнего: новый открыт, но сессия небезопасна.

    Предупреждение в успешном ответе повторялось на каждом переключении.
    Теперь отказ называет обе стороны: новый проект открыт, прежний не
    закрылся, дальше нужен `disconnect` и свежий процесс.
    """
    target = tmp_path / "next.prt"
    target.write_text("x", encoding="utf-8")
    previous = _FatalCloseProject({}, project_id=12)
    opened = _WireProject({}, project_id=17)
    monkeypatch.setattr(project_tools.Project, "open",
                        staticmethod(lambda client, path: opened))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    session.set_project(previous, source_path=str(tmp_path / "prev.prt"))
    session.clear_com_degraded()
    try:
        text = await _error("open_project", {"path": str(target)})

        assert "Прежний проект не закрылся" in text
        assert "Новый проект" in text
        assert "disconnect" in text
        assert session.com_degraded() is not None
        assert session.current_project() is opened
    finally:
        session.set_project(None)
        session.clear_com_degraded()


@pytest.mark.anyio
async def test_open_project_failure_keeps_previous(monkeypatch, tmp_path):
    """Новый проект не открылся: прежний остался текущим, сессия рабочая."""

    def fail(client, path):
        raise ProjectError("OpenProject не удалось открыть")

    target = tmp_path / "next.prt"
    target.write_text("x", encoding="utf-8")
    previous = _WireProject({}, project_id=12)
    monkeypatch.setattr(project_tools.Project, "open", staticmethod(fail))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    session.set_project(previous, source_path=str(tmp_path / "prev.prt"))
    session.clear_com_degraded()
    try:
        text = await _error("open_project", {"path": str(target)})

        assert "Новый проект не открыт" in text
        assert "остался текущим" in text
        assert session.current_project() is previous
        assert session.com_degraded() is None
    finally:
        session.set_project(None)
        session.clear_com_degraded()


@pytest.mark.anyio
async def test_open_project_fatal_opens_degrades_session(monkeypatch, tmp_path):
    """Фатальный сбой OpenProject: сессия небезопасна, прежний не потерян."""

    def fail(client, path):
        raise ComCallError("OpenProject", hr=-2147418113,
                           message="Разрушительный сбой")

    target = tmp_path / "next.prt"
    target.write_text("x", encoding="utf-8")
    previous = _WireProject({}, project_id=12)
    monkeypatch.setattr(project_tools.Project, "open", staticmethod(fail))
    monkeypatch.setattr(session, "ensure_client", lambda: object())
    session.set_project(previous, source_path=str(tmp_path / "prev.prt"))
    session.clear_com_degraded()
    try:
        text = await _error("open_project", {"path": str(target)})

        assert "Новый проект не открыт" in text
        assert "Сессия mmain небезопасна" in text
        assert "disconnect" in text
        assert session.current_project() is previous
        assert session.com_degraded() is not None
    finally:
        session.set_project(None)
        session.clear_com_degraded()
