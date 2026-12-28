"""Инструменты языкового слоя: исход контура, отчёт об изменениях, отказы.

Мост подделывается целиком: настоящий требует Windows и живого `mmain.exe`, а
проверяется здесь контракт инструмента — что он возвращает, что пишет в каталог
результатов и как отказывает.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from simintech_api.script_probe import ContourOutcome

from simintech_mcp import session
from simintech_mcp.server import mcp
from simintech_mcp.tools import page_script

from _support import _text


# ─── Фейки: сессия и мост ────────────────────────────────────────────────────


class _FakeClient:
    """COM-клиент: сессии достаточно пробного вызова `GetProcessID`."""

    def get_process_id(self) -> int:
        return 4242


class _Named:
    """Объект страницы: отчёту нужно только имя."""

    def __init__(self, name: str):
        self._name = name

    def get_name(self) -> str:
        return self._name


class _FakePage:
    def __init__(self, names: list[str]):
        self._names = list(names)

    def get_blocks(self) -> list[_Named]:
        return [_Named(name) for name in self._names]


class _FakeProject:
    """Проект: мосту нужен `id`, отчёту — объекты текущей страницы."""

    def __init__(self, names: list[str] | None = None):
        self.id = 7
        self._names = list(names or [])

    def get_current_page(self) -> _FakePage:
        return _FakePage(self._names)


class _BridgeReads:
    """Мост-подделка: чтение скрипта возвращает заданный текст."""

    script = "// прежний\nseterrorflag(0);\n"

    def __init__(self, client, project_id: int):
        self.project_id = project_id

    def read_page_script(self) -> str:
        return type(self).script


def _install(monkeypatch, tmp_path: Path, bridge, project=None) -> None:
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(session, "_client", _FakeClient())
    monkeypatch.setattr(session, "_project", project or _FakeProject())
    monkeypatch.setattr(page_script, "ScriptBridge", bridge)


def test_bridge_shows_form_before_creating_script_bridge(monkeypatch):
    """Перед снимком `.xprt` форма проекта показывается до создания моста."""
    calls = []

    class Project(_FakeProject):
        def show_form(self) -> None:
            calls.append("show")

    class Bridge:
        def __init__(self, client, project_id: int):
            calls.append(("bridge", project_id))

    monkeypatch.setattr(session, "ensure_client", lambda: _FakeClient())
    monkeypatch.setattr(session, "ensure_project", lambda: Project())
    monkeypatch.setattr(page_script, "ScriptBridge", Bridge)

    page_script.bridge()

    assert calls == ["show", ("bridge", 7)]


# ─── Отчёт об изменениях ─────────────────────────────────────────────────────


def test_change_report_names_added_objects():
    """Отчёт: было/стало и имена добавленных объектов.

    Проверяется **чистая** функция: снимки «до» и «после» ей передаёт
    вызывающий, поэтому отчёт проверяется без моста и не подменяет собой
    проверку инструментов.
    """
    report = page_script.change_report(
        ["k_0"], ["k_0", "Субмодель_0"], "// прежний скрипт")

    assert "было 1" in report and "стало 2" in report
    assert "Субмодель_0" in report
    assert "Прежний скрипт страницы возвращён: да" in report


def test_change_report_does_not_call_replaced_object_new():
    """Переименование не выдаётся за добавление: сравнение по именам, не по числу.

    Среда сама переименовывает объекты (`kx_0`), поэтому «стало больше» и
    «добавлен объект X» — разные утверждения, и склеивать их нельзя.
    """
    report = page_script.change_report(["k_0", "kx_0"], ["k_0"], "")

    assert "стало 1" in report
    assert "добавленных объектов нет" in report
    assert "возвращён: нет" in report


def test_change_report_truncates_long_list():
    """Длинный список добавленных обрезается с честной пометкой о хвосте."""
    before = []
    after = [f"k_{index}" for index in range(page_script.MAX_REPORTED_OBJECTS + 5)]

    report = page_script.change_report(before, after, "x")

    assert "и ещё 5" in report, "хвост списка скрыт без предупреждения"


# ─── get_page_script ─────────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_get_page_script_returns_text(monkeypatch, tmp_path):
    """Скрипт страницы возвращается клиенту как есть."""
    _install(monkeypatch, tmp_path, _BridgeReads)

    text = _text(await mcp.call_tool("get_page_script", {}))

    assert "// прежний" in text
    assert "seterrorflag(0);" in text


@pytest.mark.anyio
async def test_get_page_script_says_page_has_no_script(monkeypatch, tmp_path):
    """Пустой скрипт — сообщение, а не отказ и не пустая строка."""
    class _Empty(_BridgeReads):
        script = ""

    _install(monkeypatch, tmp_path, _Empty)

    text = _text(await mcp.call_tool("get_page_script", {}))

    assert "пуст" in text.lower()


@pytest.mark.anyio
async def test_get_page_script_refuses_with_reason(monkeypatch, tmp_path):
    """Отказ моста превращается в ToolError с объяснением, а не в текст-успех."""
    from simintech_api.exceptions import ScriptBridgeUnsafeStateError

    from _support import _error

    class _BrokenBridge(_BridgeReads):
        def read_page_script(self) -> str:
            raise ScriptBridgeUnsafeStateError(
                "метка моста осталась в записях: состояние неопределённо")

    _install(monkeypatch, tmp_path, _BrokenBridge)

    message = await _error("get_page_script", {})

    assert "состояние" in message
    assert "копией проекта" in message, "отказ не говорит, что делать"


# ─── set_page_script ─────────────────────────────────────────────────────────


class _BridgeRuns:
    """Мост-подделка контура: возвращает заданный исход и «прежний скрипт».

    Подделка моделирует **переход**, а не подставляет удобный ответ: тело
    запоминается, исход задаётся тестом, а `restored` меняется так же, как в
    жизни (мост возвращает на место то, что было до установки).
    """

    outcome = None
    restored = ""
    body = ""
    result_path: Path | None = None

    def __init__(self, client, project_id: int):
        self.project_id = project_id

    def run_page_script(self, body: str, result_path: Path):
        from simintech_api.core.script_bridge import PageRunResult
        type(self).body = body
        type(self).result_path = Path(result_path)
        return PageRunResult(outcome=type(self).outcome,
                             restored_script=type(self).restored)

    def install_script(self, script: str) -> None:
        """Оставленный скрипт: инструмент зовёт его, только если проверка прошла."""
        type(self).installed = script


class _BridgeRefuses(_BridgeRuns):
    """Мост-подделка: расчёт не сдвинул время — так выглядит отказ моста."""

    def run_page_script(self, body: str, result_path: Path):
        from simintech_api.exceptions import ScriptBridgeError
        raise ScriptBridgeError("расчёт не подтвердил рост модельного времени")


class _BridgeCollects(_BridgeRuns):
    """Мост-подделка: во время «прогона» пишет строки в файл сбора.

    Подделка моделирует **переход**: инструмент создаёт пустой файл сбора
    перед прогоном (имя уникально на вызов), поэтому тест, пишущий файл
    заранее, проверял бы не то — данные должны появиться в ходе прогона, как
    их пишет присвоенный скрипт.
    """

    collected = "STEP 1\nSTEP 2\n"

    def run_page_script(self, body: str, result_path: Path):
        # Файл сбора инструмент создаёт заранее, под уникальным на вызов именем
        # (суффикс знает только он), — подделка пишет в него, как присвоенный
        # скрипт. Имя ищем по базе в песочнице, а не в теле: внутри тела путь
        # разбит на склейки с `chr(34)`, и поиск «первого литерала» нашёл бы
        # мусор.
        if type(self).collected is not None:
            base = Path(page_script.COLLECT_FILE)
            created = list(Path(os.environ["SIMINTECH_OUTPUT_DIR"]).glob(
                f"{base.stem}-*{base.suffix}"))
            assert len(created) == 1, "инструмент не создал файл сбора"
            created[0].write_text(type(self).collected, encoding="utf-8")
        return super().run_page_script(body, result_path)


def _outcome(kind: str):
    from simintech_api.script_probe import ContourOutcome
    return ContourOutcome(kind=kind, lines=[])


@pytest.mark.anyio
async def test_set_page_script_keeps_script_when_it_compiles(monkeypatch, tmp_path):
    """Скрипт собрался — он остаётся в странице, а прежний приходит в ответе."""
    from simintech_api.script_probe import OUTCOME_OK

    class _Keeps(_BridgeRuns):
        outcome = _outcome(OUTCOME_OK)
        restored = "// прежний"
        installed = ""

    _install(monkeypatch, tmp_path, _Keeps, project=_FakeProject(["k_0"]))

    text = _text(await mcp.call_tool(
        "set_page_script", {"script": "seterrorflag(0);"}))

    assert _Keeps.installed == "seterrorflag(0);", "скрипт не оставлен в странице"
    assert "// прежний" in text, "прежний скрипт не отдан клиенту"
    assert "Отчёт об изменениях" in text


@pytest.mark.anyio
async def test_set_page_script_refuses_when_it_does_not_compile(
        monkeypatch, tmp_path):
    """Не собрался — отказ, и скрипт в странице **не** оставляется."""
    from simintech_api.script_probe import OUTCOME_NOT_COMPILED

    from _support import _error

    class _Broken(_BridgeRuns):
        outcome = _outcome(OUTCOME_NOT_COMPILED)
        installed = ""

    _install(monkeypatch, tmp_path, _Broken, project=_FakeProject())

    message = await _error("set_page_script", {"script": "x("})

    assert "не собрался" in message or "не компилир" in message
    assert _Broken.installed == "", "скрипт оставлен, хотя не собрался"
    assert "окне сообщений" in message, "отказ не говорит, где искать причину"


@pytest.mark.anyio
async def test_set_page_script_refuses_empty_script(monkeypatch, tmp_path):
    """Пустой текст — отказ: `SetPageScript` с пустой строкой **стирает** скрипт."""
    from _support import _error

    _install(monkeypatch, tmp_path, _BridgeRuns, project=_FakeProject())

    message = await _error("set_page_script", {"script": "   \n"})

    assert "пуст" in message.lower()


# ─── run_page_script (клапан) ────────────────────────────────────────────────


@pytest.mark.anyio
async def test_run_page_script_returns_outcome_and_body_lines(
        monkeypatch, tmp_path):
    """Клапан отдаёт исход как есть — включая «модель не считает»."""
    from simintech_api.script_probe import OUTCOME_MODEL_NOT_RUNNING

    class _Stuck(_BridgeRuns):
        outcome = ContourOutcome(kind=OUTCOME_MODEL_NOT_RUNNING,
                                 lines=["СТРОКА ТЕЛА"])
        restored = "// прежний"

    _install(monkeypatch, tmp_path, _Stuck, project=_FakeProject(["k_0"]))

    text = _text(await mcp.call_tool("run_page_script", {"script": "x();"}))

    assert "не считает" in text
    assert "СТРОКА ТЕЛА" in text, "строки тела не показаны"
    # Полный текст прежнего скрипта клапан не печатает: он возвращён в проект,
    # и прочитать его можно `get_page_script`. В ответе — факт возврата.
    assert "Прежний скрипт страницы возвращён: да" in text


@pytest.mark.anyio
async def test_run_page_script_discards_result_file(monkeypatch, tmp_path):
    """Контурный файл результата удаляется после прогона (находка ревью #54).

    Строки тела приходят ответом, файл после прогона не нужен; без удаления
    долгая сессия копила бы `page-script-result-*.txt` без предела. Подделка
    моста создаёт файл так же, как настоящий, — проверяется переход, а не
    договорённость.
    """
    from simintech_api.script_probe import OUTCOME_OK

    class _Writes(_BridgeRuns):
        outcome = ContourOutcome(kind=OUTCOME_OK, lines=[])
        path: Path | None = None

        def run_page_script(self, body: str, result_path: Path):
            Path(result_path).write_text("CTX_BEGIN\nx\nCTX_END",
                                         encoding="utf-8")
            type(self).path = Path(result_path)
            return super().run_page_script(body, result_path)

    _install(monkeypatch, tmp_path, _Writes, project=_FakeProject(["k_0"]))

    await mcp.call_tool("run_page_script", {"script": "x();"})

    assert _Writes.path is not None, "мост не был вызван"
    assert not _Writes.path.exists(), "контурный файл копится в песочнице"


@pytest.mark.anyio
async def test_run_page_script_reports_objects_added(monkeypatch, tmp_path):
    """Отчёт об изменениях собирается инструментом: снимки до и после различаются.

    Подделка проекта моделирует **переход**: первый снимок отдаёт один объект,
    второй — два. Подделка, возвращающая одно и то же, кодировала бы допущение
    кода и не поймала бы отчёт, который всегда пишет «добавленных нет».
    """
    from simintech_api.script_probe import OUTCOME_OK

    class _Growing(_FakeProject):
        seen = 0

        def get_current_page(self):
            type(self).seen += 1
            names = (["k_0"] if type(self).seen == 1
                     else ["k_0", "Субмодель_0"])
            return _FakePage(names)

    class _Ok(_BridgeRuns):
        outcome = ContourOutcome(kind=OUTCOME_OK, lines=[])

    _install(monkeypatch, tmp_path, _Ok,
             project=_Growing(["k_0"]))

    text = _text(await mcp.call_tool("run_page_script", {"script": "x();"}))

    assert "было 1" in text and "стало 2" in text
    assert "Субмодель_0" in text


@pytest.mark.anyio
async def test_run_page_script_refuses_abort_with_last_line(monkeypatch, tmp_path):
    """Обрыв — не отказ инструмента, а исход: он показывается, а не прячется."""
    from simintech_api.script_probe import OUTCOME_ABORTED

    class _Aborted(_BridgeRuns):
        outcome = ContourOutcome(kind=OUTCOME_ABORTED, lines=["УСПЕЛО"])

    _install(monkeypatch, tmp_path, _Aborted, project=_FakeProject())

    text = _text(await mcp.call_tool("run_page_script", {"script": "x();"}))

    assert "aborted" in text
    assert "УСПЕЛО" in text, "строка, до которой дошло тело, не показана"


@pytest.mark.anyio
async def test_run_page_script_locked_result_advises_repeat(
        monkeypatch, tmp_path):
    """Запертый файл результата: отказ говорит повторить и проверить модель.

    Замок означает, что тело оборвалось до `freeobject`; прочитать тот же файл
    повторно нельзя, а новая попытка пишет под новым именем. Автоматически
    повторять мутирующее тело нельзя: ветвь могла создаться дважды.
    """
    from simintech_api.exceptions import ScriptBridgeError

    from _support import _error

    class _Locked(_BridgeRuns):
        def run_page_script(self, body, result_path):
            error = ScriptBridgeError(
                f"файл результата заперт: {result_path} открыт процессом "
                "SimInTech")
            raise error from PermissionError("locked")

    _install(monkeypatch, tmp_path, _Locked, project=_FakeProject())

    message = await _error("run_page_script", {"script": "x();"})

    assert "повторите вызов" in message
    assert "частично" in message
    assert "list_wires" in message


@pytest.mark.anyio
async def test_run_page_script_unsafe_state_does_not_advise_repeat(
        monkeypatch, tmp_path):
    """Тот же текст в обёртке unsafe-state не должен звать повторять вызов."""
    from simintech_api.exceptions import (ScriptBridgeError,
                                          ScriptBridgeUnsafeStateError)

    from _support import _error

    class _Unsafe(_BridgeRuns):
        def run_page_script(self, body, result_path):
            cause = ScriptBridgeError("файл результата заперт")
            raise ScriptBridgeUnsafeStateError(
                "прежний скрипт страницы не восстановлен") from cause

    _install(monkeypatch, tmp_path, _Unsafe, project=_FakeProject())

    message = await _error("run_page_script", {"script": "x();"})

    assert "не восстановлен" in message
    assert "повторите вызов" not in message
    assert "Файл результата уникален" not in message


@pytest.mark.anyio
async def test_run_page_script_uses_fresh_result_path_per_call(
        monkeypatch, tmp_path):
    """Имя файла результата уникально на вызов — запертый файл не мешает.

    Прежде имя было общим для всех вызовов, и файл, оставшийся залоченным
    после обрыва тела (`freeobject` не исполнен), валил следующий вызов на
    `result_path.unlink` в мосте — WinError 32 (живое наблюдение 02.10.2026).
    Здесь подделан только мост; настоящая блокировка проверяется живым
    прогоном, а контракт инструмента — что он не переиспользует имя и не
    трогает чужой файл — проверяется тут.
    """
    from simintech_api.script_probe import OUTCOME_OK

    class _Ok(_BridgeRuns):
        outcome = _outcome(OUTCOME_OK)

    _install(monkeypatch, tmp_path, _Ok, project=_FakeProject())
    # След прошлого обрыва: файл под прежним общим именем.
    leftover = tmp_path / page_script.RESULT_FILE
    leftover.write_text("запертый результат прошлого вызова", encoding="utf-8")

    await mcp.call_tool("run_page_script", {"script": "x();"})
    first = _Ok.result_path
    await mcp.call_tool("run_page_script", {"script": "x();"})
    second = _Ok.result_path

    assert first is not None and second is not None
    assert first.parent == tmp_path
    assert first.name != second.name, "имя результата переиспользовано"
    assert first.name.startswith(f"{Path(page_script.RESULT_FILE).stem}-"), \
        "имя потеряло узнаваемую базу"
    assert first.name.endswith(Path(page_script.RESULT_FILE).suffix)
    assert leftover.exists(), "файл с прежним именем тронут"


# ─── inject_submodel_script ──────────────────────────────────────────────────


@pytest.mark.anyio
async def test_inject_submodel_script_returns_collected_data(
        monkeypatch, tmp_path):
    """Собранные данные читаются из каталога результатов и попадают в ответ."""
    from simintech_api.script_probe import OUTCOME_OK

    class _Ok(_BridgeCollects):
        outcome = ContourOutcome(kind=OUTCOME_OK, lines=[])

    _install(monkeypatch, tmp_path, _Ok, project=_FakeProject(["k_0"]))

    text = _text(await mcp.call_tool(
        "inject_submodel_script", {"script": 'writelnutf8(fw, "STEP");'}))

    assert "STEP 1" in text
    assert "Отчёт об изменениях" in text


@pytest.mark.anyio
async def test_inject_submodel_script_refuses_when_nothing_collected(
        monkeypatch, tmp_path):
    """Пустой файл сбора — отказ: «присвоили — и ничего не происходит» ровно так
    и выглядело до находки `reinitsubmodel`."""
    from simintech_api.script_probe import OUTCOME_OK

    from _support import _error

    class _Silent(_BridgeCollects):
        outcome = ContourOutcome(kind=OUTCOME_OK, lines=[])
        collected = ""

    _install(monkeypatch, tmp_path, _Silent, project=_FakeProject())

    message = await _error("inject_submodel_script", {"script": "x();"})

    assert "не исполнялся" in message or "пуст" in message


@pytest.mark.anyio
async def test_inject_submodel_script_uses_measured_recipe(monkeypatch, tmp_path):
    """Тело содержит обязательный `reinitsubmodel` и рецепт дозаписи.

    Рецепт измерен 2026-09-29: файл открывается и закрывается **на каждом шаге**
    (иначе он залочен процессом SimInTech и снаружи не читается), а дописывание
    идёт через `seek` и `filesize` — режим создания усекает файл.
    """
    from simintech_api.script_probe import OUTCOME_OK

    class _Ok(_BridgeCollects):
        outcome = ContourOutcome(kind=OUTCOME_OK, lines=[])

    _install(monkeypatch, tmp_path, _Ok, project=_FakeProject())

    await mcp.call_tool("inject_submodel_script", {"script": "y();"})

    body = _Ok.body
    assert "reinitsubmodel(objid);" in body
    assert body.index("reinitsubmodel(objid);") > body.index('setprop(objid, "script"')
    assert "seek(fw, filesize(fw));" in body, "нет дописывания — файл будет усечён"
    assert "freeobject(fw);" in body, "файл не закрыт — останется залоченным"
    assert "y();" in body


@pytest.mark.anyio
async def test_inject_submodel_script_refuses_empty_body(monkeypatch, tmp_path):
    """Пустое тело — отказ до COM-вызова: собирать нечего."""
    from _support import _error

    _install(monkeypatch, tmp_path, _BridgeRuns, project=_FakeProject())

    message = await _error("inject_submodel_script", {"script": "  \n"})

    assert "пуст" in message.lower()


# ─── Контурное ядро: единственный маппер несделанных исходов (issue #123) ────


def test_refuse_contour_failure_not_compiled_says_where_to_look():
    """«Не собралось» — отказ с указанием, где искать текст ошибки.

    Единый маппер (прежде их было два — у языкового слоя и у блочных
    инструментов): формулировка одна на все инструменты, и это она.
    """
    from fastmcp.exceptions import ToolError
    from simintech_api.script_probe import OUTCOME_NOT_COMPILED

    outcome = ContourOutcome(kind=OUTCOME_NOT_COMPILED, lines=[])
    with pytest.raises(ToolError) as exc:
        page_script.refuse_contour_failure(outcome, failed="размер не записан")

    message = str(exc.value)
    assert "размер не записан: тело не собралось" in message
    assert "окне сообщений" in message
    assert "Проект не изменён" in message


def test_refuse_contour_failure_not_compiled_uses_project_note():
    """Вызывающий, уже изменивший проект, заменяет «Проект не изменён»."""
    from fastmcp.exceptions import ToolError
    from simintech_api.script_probe import OUTCOME_NOT_COMPILED

    outcome = ContourOutcome(kind=OUTCOME_NOT_COMPILED, lines=[])
    with pytest.raises(ToolError) as exc:
        page_script.refuse_contour_failure(
            outcome, failed="размер не записан",
            project_note="Проект уже изменён: nport записан.")

    message = str(exc.value)
    assert "Проект уже изменён: nport записан." in message
    assert "Проект не изменён" not in message


def test_activate_or_refuse_uses_project_note():
    """Отказ активации страницы тоже не врёт о неизменном проекте."""
    from fastmcp.exceptions import ToolError

    class _Page:
        def activate(self):
            raise OSError("страницы нет")

    with pytest.raises(ToolError) as exc:
        page_script.activate_or_refuse(
            _Page(), action="размер не записан",
            project_note="Проект уже изменён: nport записан.")

    message = str(exc.value)
    assert "страницы нет" in message
    assert "Проект уже изменён: nport записан." in message
    assert "Проект не изменён" not in message


def test_refuse_contour_failure_aborted_uses_failed_by_default():
    """Обрыв без своего `unsure` называет подлежащее «… не выполнена».

    Так зовут инструменты языкового слоя (выгрузка, сборка, снимок): их
    обрыв значит «не сделано». У блочных подлежащее своё («не подтверждён») —
    тело могло отработать до обрыва, и это разные утверждения.
    """
    from fastmcp.exceptions import ToolError
    from simintech_api.script_probe import OUTCOME_ABORTED

    outcome = ContourOutcome(kind=OUTCOME_ABORTED, lines=["x();"])
    with pytest.raises(ToolError) as exc:
        page_script.refuse_contour_failure(outcome, failed="съёмка схемы")

    message = str(exc.value)
    assert "съёмка схемы не выполнена" in message
    assert "тело оборвалось на исполнении" in message
    assert "'x();'" in message, "последняя строка тела — единственный диагноз"


def test_refuse_contour_failure_aborted_prefers_explicit_unsure():
    """Явный `unsure` перебивает вывод из `failed`, а `aborted_hint` идёт следом."""
    from fastmcp.exceptions import ToolError
    from simintech_api.script_probe import OUTCOME_ABORTED

    outcome = ContourOutcome(kind=OUTCOME_ABORTED, lines=[])
    with pytest.raises(ToolError) as exc:
        page_script.refuse_contour_failure(
            outcome, failed="размер не записан", unsure="размер не подтверждён",
            aborted_hint="Проверьте габарит в GUI.")

    message = str(exc.value)
    assert "размер не подтверждён" in message
    assert "Проверьте габарит в GUI." in message
    assert "не записан" not in message, "two subjects leaked into one refusal"


def test_refuse_contour_failure_section_not_run_asks_to_repeat():
    """«Секция не выполнилась» — отказ с советом повторить и своим уточнением."""
    from fastmcp.exceptions import ToolError
    from simintech_api.script_probe import OUTCOME_SECTION_NOT_RUN

    outcome = ContourOutcome(kind=OUTCOME_SECTION_NOT_RUN, lines=[])
    with pytest.raises(ToolError) as exc:
        page_script.refuse_contour_failure(
            outcome, failed="блок не удалён", unsure="удаление не подтверждено",
            section_note=" (линий на странице не было)")

    message = str(exc.value)
    assert "секция `initialization` не выполнилась" in message
    assert "(линий на странице не было)" in message
    assert "Повторите вызов" in message


def test_refuse_contour_failure_passes_successful_outcomes():
    """Успешные исходы маппер пропускает: их описывает `describe_outcome`."""
    from simintech_api.script_probe import (
        OUTCOME_MODEL_NOT_RUNNING,
        OUTCOME_OK,
    )

    for kind in (OUTCOME_OK, OUTCOME_MODEL_NOT_RUNNING):
        page_script.refuse_contour_failure(
            ContourOutcome(kind=kind, lines=[]), failed="не важно")


# ─── Сброс кэшей после контура и свежесть имён ───────────────────────────────


@pytest.mark.parametrize("runner_name", ["run_contour", "run_metadata"])
@pytest.mark.parametrize("fail", [False, True])
def test_contour_resets_caches_on_any_outcome(
        monkeypatch, tmp_path, runner_name, fail):
    """После контура кэши страницы и снимка сбрасываются, включая отказ."""
    from fastmcp.exceptions import ToolError
    from simintech_api.core.script_bridge import PageRunResult
    from simintech_api.exceptions import ScriptBridgeError
    from simintech_api.script_probe import OUTCOME_OK

    from simintech_mcp import page_index, project_snapshot

    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))

    class _Bridge:
        def _run(self):
            if fail:
                raise ScriptBridgeError("мост отказал")
            return PageRunResult(
                outcome=ContourOutcome(kind=OUTCOME_OK, lines=[]),
                restored_script="")

        def run_page_script(self, body, result_path):
            return self._run()

        def run_page_script_init(self, body, result_path):
            return self._run()

    monkeypatch.setattr(page_script, "bridge", lambda: _Bridge())
    page = _FakePage(["k_0"])
    first = page_index.for_page(page)

    calls = []
    real_page_clear = page_index.clear

    def spy_page_clear():
        calls.append("page_index")
        real_page_clear()

    real_snapshot_clear = project_snapshot.clear_cache

    def spy_snapshot_clear():
        calls.append("project_snapshot")
        real_snapshot_clear()

    monkeypatch.setattr(page_index, "clear", spy_page_clear)
    monkeypatch.setattr(project_snapshot, "clear_cache", spy_snapshot_clear)

    runner = getattr(page_script, runner_name)
    if fail:
        with pytest.raises(ToolError) as exc:
            runner("x();", failed="не выполнено")
        assert "не выполнено" in str(exc.value)
    else:
        outcome, _restored = runner("x();", failed="не выполнено")
        assert outcome.kind == OUTCOME_OK
    assert calls == ["page_index", "project_snapshot"]
    assert page_index.for_page(page) is not first, "кэш страницы не сброшен"


def test_object_names_keeps_placeholder_for_unreadable_name(monkeypatch):
    """Исключение `get_name` даёт `(без имени)`, даже при запасном свойстве."""
    monkeypatch.setattr(session, "_client", None)

    class _BrokenName:
        def get_name(self):
            raise RuntimeError("Name не читается")

    class _FallbackName(_BrokenName):
        def get_property(self, name):
            return "скрытое имя"

    class _Page:
        def get_blocks(self):
            return [_Named("k_0"), _BrokenName(), _FallbackName()]

    class _Project:
        id = 7

        def get_current_page(self):
            return _Page()

    monkeypatch.setattr(session, "_project", _Project())

    assert page_script.object_names() == [
        "k_0", "(без имени)", "(без имени)"]


@pytest.mark.anyio
async def test_object_names_refreshes_after_contour_on_same_page(
        monkeypatch, tmp_path):
    """Снимок «после» строит свежий индекс, а не повторяет кэш «до»."""
    from simintech_api.core.script_bridge import PageRunResult
    from simintech_api.script_probe import OUTCOME_OK

    class _MutablePage:
        def __init__(self, names):
            self.items = [_Named(name) for name in names]

        def get_blocks(self):
            return list(self.items)

    page = _MutablePage(["k_0"])

    class _SamePageProject:
        id = 7

        def get_current_page(self):
            return page

    class _Adds(_BridgeRuns):
        outcome = _outcome(OUTCOME_OK)
        restored = ""

        def run_page_script(self, body, result_path):
            page.items.append(_Named("Субмодель_0"))
            return PageRunResult(
                outcome=type(self).outcome, restored_script="")

    _install(monkeypatch, tmp_path, _Adds, project=_SamePageProject())
    assert page_script.object_names() == ["k_0"]

    text = _text(await mcp.call_tool("run_page_script", {"script": "x();"}))

    assert "было 1" in text and "стало 2" in text
    assert "Субмодель_0" in text
    assert page_script.object_names() == ["k_0", "Субмодель_0"]
