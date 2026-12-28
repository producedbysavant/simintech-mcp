"""Проверка оформления модели: наложения, подписи, порты и концы линий.

Мост подделывается целиком: настоящий требует Windows и живого `mmain.exe`.
Подделка моста моделирует **переход**: тело контура открывает файл отчёта
само (дескриптор моста телу недоступен по имени — он назван случайной частью
метки), поэтому подделка читает путь из тела и пишет отчёт туда же, а не
«куда-нибудь».
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from simintech_api.core.script_bridge import PageRunResult
from simintech_api.exceptions import ScriptBridgeError
from simintech_api.script_probe import (
    OUTCOME_MODEL_NOT_RUNNING,
    OUTCOME_NOT_COMPILED,
    OUTCOME_OK,
    ContourOutcome,
)

import simintech_mcp.tools.check_model as cm
from simintech_mcp import session
from simintech_mcp.server import mcp

from _support import _error, _text


class _FakeClient:
    """COM-клиент: сессии достаточно пробного вызова `GetProcessID`."""

    def get_process_id(self) -> int:
        return 4242


class _CheckBlock:
    """Блок с габаритом, подписями и числом портов — как их читает проверка.

    `Points` повторяет живую форму (замер 02.10.2026): первая точка — **центр**
    блока, вторая — выходной порт (центр + (16, 0)), дальше точки полилинии.
    Габарит проверка строит из центра и размера — min/max подделки был бы
    неверен ровно так же, как был неверен код.
    """

    def __init__(self, name, center=None, portnames="", ports=2,
                 width=32.0, height=16.0, class_name="", in_ports=None,
                 nport="", in_ports_error=False, size_error=False,
                 signal_names="", exclude_first="1",
                 auto_change_height="0"):
        self._name = name
        self._center = center
        self._portnames = portnames
        self._ports = ports
        self._width = width
        self._height = height
        self.class_name = class_name
        self._in_ports = ports if in_ports is None else in_ports
        self._nport = nport
        self._signal_names = signal_names
        self._exclude_first = exclude_first
        self._auto_change_height = auto_change_height
        self._in_ports_error = in_ports_error
        self._size_error = size_error

    @property
    def id(self):
        return abs(hash(self._name)) % 1000

    def get_name(self):
        return self._name

    def get_size(self):
        if self._size_error:
            raise OSError("размер не читается")
        return (self._width, self._height)

    def get_points(self):
        if self._center is None:
            return ""
        cx, cy = self._center
        return (f"[({cx:g} , {cy:g}), ({cx + 16:g} , {cy:g}), "
                f"({cx:g} , {cy - self._height / 2:g}), "
                f"({cx:g} , {cy + 24:g})]")

    def get_property(self, name):
        if name == "PortNames":
            return self._portnames
        if name == "nport":
            return self._nport
        if name == "SignalNames":
            return self._signal_names
        if name == "fExcludeFirst":
            return self._exclude_first
        if name == "AutoChangeHeight":
            return self._auto_change_height
        raise AssertionError(f"подделка читает PortNames/nport, а спрошено "
                             f"{name!r}")

    def get_in_port_count(self):
        if self._in_ports_error:
            raise OSError("COM недоступен")
        return self._in_ports

    def get_port_count(self):
        return self._ports

    def get_out_port(self, index):
        # Выходных портов: сколько осталось сверх входных.
        from simintech_api.exceptions import PortError

        if 0 <= index < max(0, self._ports - self._in_ports):
            return object()
        raise PortError("нет выходного порта")


class _FakeWire:
    def __init__(self, wire_id):
        self.id = wire_id


class _FakePage:
    def __init__(self, blocks, wires):
        self._blocks = blocks
        self._wires = wires

    def get_blocks(self):
        return list(self._blocks)

    def get_wires(self):
        return list(self._wires)


class _FakeProject:
    id = 7

    def __init__(self, page):
        self._page = page

    def get_main_page(self):
        return self._page

    def get_current_page(self):
        return self._page


class _BridgeWritesReport:
    """Мост-подделка: пишет отчёт по пути из тела и отдаёт заданный исход."""

    payload = ""
    outcome = ContourOutcome(kind=OUTCOME_OK, lines=[])
    body = ""
    #: Пути отчёта и маркера, которые видел мост: по ним проверяется
    #: уникальность имён на вызов (тот же приём, что в #40).
    seen_reports: list = []
    seen_markers: list = []

    def __init__(self, client, project_id: int):
        self.project_id = project_id

    def run_page_script(self, body: str, result_path: Path) -> PageRunResult:
        type(self).body = body
        start = body.index('"') + 1
        end = body.index('"', start)
        report = body[start:end]
        type(self).seen_reports.append(report)
        type(self).seen_markers.append(str(result_path))
        Path(report).write_text(type(self).payload, encoding="utf-8")
        return PageRunResult(outcome=type(self).outcome, restored_script="")


class _BridgeFails(_BridgeWritesReport):
    def run_page_script(self, body: str, result_path: Path) -> PageRunResult:
        raise ScriptBridgeError("модельное время не сдвинулось")


def _install(monkeypatch, tmp_path, blocks, wires=(),
             bridge=_BridgeWritesReport, payload=""):
    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(session, "_client", _FakeClient())
    monkeypatch.setattr(
        session, "_project", _FakeProject(_FakePage(blocks, wires)))
    monkeypatch.setattr(cm, "ScriptBridge", bridge)
    monkeypatch.setattr(bridge, "payload", payload, raising=False)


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
    monkeypatch.setattr(
        session, "ensure_project", lambda: Project(_FakePage([], [])))
    monkeypatch.setattr(cm, "ScriptBridge", Bridge)

    cm.bridge()

    assert calls == ["show", ("bridge", 7)]


@pytest.mark.anyio
async def test_check_reports_clean_model(monkeypatch, tmp_path):
    """Чистая модель: без наложений, подписи в рамках, порты не пусты."""
    blocks = [
        _CheckBlock("k_0", center=(0, 0)),
        _CheckBlock("kx_0", center=(200, 0)),
    ]
    # `DONE` в отчёте — признак, что тело дошло до конца: «пустых портов нет»
    # проверка говорит только по полному отчёту.
    _install(monkeypatch, tmp_path, blocks, payload="DONE\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Наложения габаритов: нет" in text
    assert "Пустые порты: нет" in text
    assert "Связи: линий на странице нет" in text
    assert "Разметка 8 px: центры на сетке" in text


@pytest.mark.anyio
async def test_check_reports_off_grid_centers(monkeypatch, tmp_path):
    """Центр блока вне разметки 8 px — предупреждение с именем.

    Стандарт 02.10.2026: 1 квадратик = 8×8; координаты центра (3, 5) на неё
    не ложатся.
    """
    blocks = [_CheckBlock("k_0", center=(3, 5))]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: центры вне разметки 8 px: k_0" in text


@pytest.mark.anyio
async def test_check_ignores_label_objects(monkeypatch, tmp_path):
    """Подписи (`constLabel`) — не блоки: в габаритах и разметке не участвуют.

    Их `Points` — якорь текста, `size` — типовая карточка: без исключения
    они дают ложные «наложения» и «вне сетки» (живой случай 02.10.2026).
    """
    blocks = [
        _CheckBlock("k_0", center=(0, 0)),
        _CheckBlock("TextLabel3", center=(3, 5), class_name="constLabel"),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Разметка 8 px: центры на сетке" in text
    assert "TextLabel3" not in text, "подпись попала в проверку габаритов"


@pytest.mark.anyio
async def test_check_reports_overlaps(monkeypatch, tmp_path):
    """Наложение габаритов названо парой — метрика из #24, п.4.

    Габарит — центр ± размер: центры (0,0) и (8,8) при 32×16 пересекаются.
    """
    blocks = [
        _CheckBlock("k_0", center=(0, 0)),
        _CheckBlock("kx_0", center=(8, 8)),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: наложения габаритов: k_0—kx_0" in text


@pytest.mark.anyio
async def test_check_uses_center_based_bounds(monkeypatch, tmp_path):
    """Габарит — центр(Points) ± size, а не min/max полилинии.

    Живой замер 02.10.2026: у «Константы» 32×16 полилиния даёт размах 16×32 —
    min/max габаритом не является. Здесь блоки стоят так, что min/max-габарит
    дал бы ложное наложение, а центр-габарит — нет.
    """
    blocks = [
        _CheckBlock("k_0", center=(0, 0)),
        _CheckBlock("k_1", center=(40, 0)),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Наложения габаритов: нет" in text


@pytest.mark.anyio
async def test_check_reports_empty_ports_from_contour(monkeypatch, tmp_path):
    """Пустой порт приходит из отчёта контура и попадает в вердикт."""
    blocks = [_CheckBlock("k_0", center=(0, 0))]
    _install(monkeypatch, tmp_path, blocks, payload="EMPTY|k_0|1\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: пустые порты" in text
    assert "k_0[1]" in text
    assert "0-based" in text
    assert "не in:N" in text
    assert "end_port_index" in text


@pytest.mark.anyio
async def test_check_classifies_wires(monkeypatch, tmp_path):
    """Связь по концам: совпал один ряд — прямая, разошлись оба — с изломом."""
    blocks = [_CheckBlock("k_0", center=(0, 0))]
    wires = [_FakeWire(1), _FakeWire(2)]
    payload = ("W|1|(0+0i)|(100+0i)\n"
               "W|2|(0-56i)|(100+8i)\n")
    _install(monkeypatch, tmp_path, blocks, wires=wires, payload=payload)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "прямых 1" in text
    assert "с изломом: 2" in text


@pytest.mark.anyio
async def test_check_reports_wide_label(monkeypatch, tmp_path):
    """Длинная подпись порт-блока шире рамки — примечание с числами.

    Примечание, не «ВНИМАНИЕ»: свисание подписи за рамку владелец
    допускает, если текст читается (замечание 07.10.2026).
    """
    blocks = [
        _CheckBlock("t_0", center=(0, 0),
                    portnames="CoolTT_C_CoolSt_WorkSt\n"),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Примечание: подписи шире рамки" in text
    assert "t_0" in text and "CoolTT_C_CoolSt_WorkSt" in text


@pytest.mark.anyio
async def test_check_script_queries_ports_and_wire_ends(monkeypatch, tmp_path):
    """Тело контура: пустота портов — `getportwireid`, концы — `getwire*coord`.

    Пустота и привязка читаются ОДНИМ вызовом `getportwireid` на порт (в
    `chk_w`): значение нужно и для `EMPTY`, и для `LINK` — двойной вызов был
    бы лишним COM-обращением.
    """
    blocks = [_CheckBlock("k_0", center=(0, 0), ports=2)]
    wires = [_FakeWire(3)]
    _install(monkeypatch, tmp_path, blocks, wires=wires)

    _text(await mcp.call_tool("check_model_layout", {}))

    body = _BridgeWritesReport.body
    assert "chk_w = getportwireid(getblockportid(k_0, 0));" in body
    assert "chk_w = getportwireid(getblockportid(k_0, 1));" in body
    assert '"EMPTY|k_0|' in body, "пустой порт не называется"
    assert '"LINK|k_0|' in body, "привязка линии к порту не выводится"
    assert "getwirestartpointcoord(3)" in body
    assert "getwireendpointcoord(3)" in body
    assert "getparentwireid(3)" in body, "родитель линии не читается"


@pytest.mark.anyio
async def test_check_warns_line_touching_fewer_than_two_ports(
        monkeypatch, tmp_path):
    """Линия без ветвления, видимая одному порту, — предупреждение.

    Так выглядит «две линии в один вход»: во входе `getportwireid` показывает
    лишь одну линию, вторая видна только со стороны своего выхода (живой
    замер 08.10.2026). Сигнал не утверждает направление концов — в этой
    сборке `getportinfo` в контуре не компилируется.
    """
    blocks = [_CheckBlock("k_0", center=(0, 0), ports=2)]
    wires = [_FakeWire(7)]
    _install(monkeypatch, tmp_path, blocks, wires=wires,
             payload="DONE\nP|7|0\nLINK|k_0|1|7\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "касающиеся меньше двух портов" in text
    assert "id=7" in text
    assert "k_0[1]" in text


@pytest.mark.anyio
async def test_check_passes_line_touching_two_ports(monkeypatch, tmp_path):
    """Обычная линия касается двух портов — вердикт чистый."""
    blocks = [
        _CheckBlock("k_0", center=(0, 0), ports=2),
        _CheckBlock("kx_0", center=(200, 0), ports=2),
    ]
    wires = [_FakeWire(7)]
    _install(monkeypatch, tmp_path, blocks, wires=wires,
             payload="DONE\nP|7|0\nLINK|k_0|1|7\nLINK|kx_0|0|7\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "у каждой линии без ветвления видны оба конца" in text
    assert "касающиеся меньше двух" not in text


@pytest.mark.anyio
async def test_check_does_not_blame_branch_with_single_link(
        monkeypatch, tmp_path):
    """Ветвь (родитель ≠ 0) законно касается одного порта — не предупреждение."""
    blocks = [_CheckBlock("k_0", center=(0, 0), ports=2)]
    wires = [_FakeWire(7)]
    _install(monkeypatch, tmp_path, blocks, wires=wires,
             payload="DONE\nP|7|5\nLINK|k_0|1|7\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "касающиеся меньше двух" not in text
    assert "у каждой линии без ветвления видны оба конца" in text


@pytest.mark.anyio
async def test_check_connection_unchecked_on_incomplete_report(
        monkeypatch, tmp_path):
    """Оборванный отчёт — «не проверено», а не молчание (связка «и чисто»).

    Находка ревью 08.10.2026: без этой ветки отсутствие строки
    «Подключение линий» не отличалось от чистого вердикта.
    """
    blocks = [_CheckBlock("k_0", center=(0, 0), ports=2)]
    wires = [_FakeWire(7)]
    _install(monkeypatch, tmp_path, blocks, wires=wires,
             payload="P|7|0\nLINK|k_0|1|7\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Подключение линий: не проверено — отчёт контура неполон" in text
    assert "касающиеся меньше двух" not in text


@pytest.mark.anyio
async def test_check_connection_unchecked_on_skipped_blocks(
        monkeypatch, tmp_path):
    """Пропущенный блок — «не проверено», а не ложное «касается меньше двух».

    Линия у пропущенного блока честно видна одному порту (его порты не
    перечислены) — предупреждение по ней было бы ложной тревогой (находка
    ревью 08.10.2026).
    """
    blocks = [
        _CheckBlock("k_0); bad(); (", center=(0, 0)),
        _CheckBlock("k_1", center=(100, 0)),
    ]
    wires = [_FakeWire(7)]
    _install(monkeypatch, tmp_path, blocks, wires=wires,
             payload="DONE\nP|7|0\nLINK|k_1|0|7\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Подключение линий: не проверено — часть блоков пропущена" in text
    assert "касающиеся меньше двух" not in text


def test_check_script_queries_parent_and_node():
    """Тело контура называет узел каждой линии; родитель — из P-строки.

    Без `getparentwirenodeindex` аудит не отличит «звезду» (четыре линии в
    точке) от «плюса» (три линии) — живой замер 08.10.2026: три
    `connect_branch` от одного выхода сели в один узел родителя. Родитель
    читается один раз (`getparentwireid` в P-строке): второй вызов на ту же
    линию не нужен (находка ревью 08.10.2026 — #136 и #138 дублировали его).
    """
    body = cm._check_script(Path("report.txt"), [], [3])

    assert '"N|3|"' in body
    assert "getparentwirenodeindex(3)" in body
    assert body.count("getparentwireid(3)") == 1


@pytest.mark.anyio
async def test_check_names_not_compiled_contour(monkeypatch, tmp_path):
    """Не собравшийся контур: причина названа, а не «всё хорошо»."""
    class _Broken(_BridgeWritesReport):
        outcome = ContourOutcome(kind=OUTCOME_NOT_COMPILED, lines=[])

        def run_page_script(self, body, result_path):
            type(self).body = body
            return PageRunResult(outcome=type(self).outcome,
                                 restored_script="")

    blocks = [_CheckBlock("k_0", center=(0, 0))]
    _install(monkeypatch, tmp_path, blocks, bridge=_Broken)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "скрипт не собрался" in text
    assert "не проверены" in text


@pytest.mark.anyio
async def test_check_reads_report_on_model_not_running(monkeypatch, tmp_path):
    """«Модель не считает» — не отказ: отчёт контура всё равно читается."""
    class _Stuck(_BridgeWritesReport):
        outcome = ContourOutcome(kind=OUTCOME_MODEL_NOT_RUNNING, lines=[])

    blocks = [_CheckBlock("k_0", center=(0, 0))]
    _install(monkeypatch, tmp_path, blocks, bridge=_Stuck,
             payload="EMPTY|k_0|0\n")

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "модель не считает" in text
    assert "пустые порты" in text
    assert "k_0[0]" in text


@pytest.mark.anyio
async def test_check_refuses_when_bridge_fails(monkeypatch, tmp_path):
    """Отказ моста — отказ инструмента: состояние проекта неопределённо."""
    blocks = [_CheckBlock("k_0", center=(0, 0))]
    _install(monkeypatch, tmp_path, blocks, bridge=_BridgeFails)

    message = await _error("check_model_layout", {})

    assert "контур проверки не отработал" in message


@pytest.mark.anyio
async def test_check_names_unreadable_geometry(monkeypatch, tmp_path):
    """Габарит не прочитался — блок назван, а не молча пропущен."""
    blocks = [
        _CheckBlock("k_0", center=None),
        _CheckBlock("kx_0", center=(200, 0)),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Геометрию прочитать не удалось у: k_0" in text


@pytest.mark.anyio
async def test_check_skips_unsafe_block_name(monkeypatch, tmp_path):
    """Имя вне ASCII-идентификатора в скрипт не вставляется.

    Имя идёт в тело скрипта без кавычек (язык адресует блоки
    идентификаторами): имя вида `k); чужой вызов; (` — это инъекция в
    исполняемый текст. Такой блок пропускается с названной причиной, а в
    теле не должно остаться ни одной его части.
    """
    blocks = [
        _CheckBlock('k_0); bad(); (', center=(0, 0)),
        _CheckBlock("k_1", center=(100, 0)),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    body = _BridgeWritesReport.body
    assert "bad()" not in body, "подозрительное имя попало в тело скрипта"
    assert "getblockportid(k_1, 0)" in body, "безопасный блок пропал"
    assert "Порты пропущены" in text


@pytest.mark.anyio
async def test_check_reads_the_current_page(monkeypatch, tmp_path):
    """Чтения идут по текущей странице — той же, куда контур ставит скрипт.

    Мост ставит скрипт в `GetCurentPage`; если COM-чтения идут по главной, на
    субмодели половины одного вердикта описывают разные страницы (находка
    ревью 02.10.2026).
    """

    class _TwoPages:
        id = 7

        def __init__(self):
            self.main = _FakePage([_CheckBlock("main_0", center=(0, 0))], [])
            self.current = _FakePage([_CheckBlock("cur_0", center=(3, 5))], [])

        def get_main_page(self):
            return self.main

        def get_current_page(self):
            return self.current

    monkeypatch.setenv("SIMINTECH_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(session, "_client", _FakeClient())
    monkeypatch.setattr(session, "_project", _TwoPages())
    monkeypatch.setattr(cm, "ScriptBridge", _BridgeWritesReport)
    monkeypatch.setattr(_BridgeWritesReport, "payload", "DONE\n",
                        raising=False)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "cur_0" in text, "проверена не текущая страница"
    assert "main_0" not in text, "в вердикт попала главная страница"


@pytest.mark.anyio
async def test_check_skips_name_with_trailing_newline(monkeypatch, tmp_path):
    """Имя с хвостовым переводом строки в скрипт не попадает (находка ревью).

    `$` в Python совпадает и перед хвостовым переводом строки, поэтому имя
    `k_0` плюс перевод строки проходило охрану `_SAFE_NAME_RE` и легло бы в
    текст скрипта без кавычек.
    """
    blocks = [
        _CheckBlock("k_0\n", center=(0, 0)),
        _CheckBlock("kx_0", center=(100, 0)),
    ]
    _install(monkeypatch, tmp_path, blocks)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    body = _BridgeWritesReport.body
    assert "getblockportid(k_0" not in body, \
        "имя с переводом строки попало в тело скрипта"
    assert "getblockportid(kx_0, 0)" in body, "безопасный блок пропал"
    assert "Порты пропущены" in text


@pytest.mark.anyio
async def test_check_does_not_certify_incomplete_report(monkeypatch, tmp_path):
    """Оборванный отчёт не читается как чистый вердикт (находка ревью).

    Прежде при пустом списке изломов ответ печатал «все прямые», даже когда
    концы получены не у всех линий, — рядом с «Концы не разобраны…».
    """
    blocks = [_CheckBlock("k_0", center=(0, 0))]
    wires = [_FakeWire(1), _FakeWire(2)]
    # Тело успело записать только первую линию и оборвалось (нет DONE).
    payload = "W|1|(0+0i)|(100+0i)\n"
    _install(monkeypatch, tmp_path, blocks, wires=wires, payload=payload)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "все прямые" not in text, "оборванный отчёт выдан за чистый"
    assert "концы получены у 1 из 2" in text


@pytest.mark.anyio
async def test_check_counts_all_unparsed_ends(monkeypatch, tmp_path):
    """Счётчик неразобранных концов полный, список — с «и ещё» (находка ревью).

    Прежде `len(unparsed)` печатался по обрезанному списку: 11 неразобранных
    концов читались как 10.
    """
    blocks = [_CheckBlock("k_0", center=(0, 0))]
    wires = [_FakeWire(index) for index in range(1, 12)]
    payload = "".join(f"W|{index}|мусор|ещё мусор\n"
                      for index in range(1, 12)) + "DONE\n"
    _install(monkeypatch, tmp_path, blocks, wires=wires, payload=payload)

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Концы не разобраны у 11 линий" in text
    assert "(и ещё 1)" in text


@pytest.mark.anyio
async def test_check_uses_fresh_contour_files(monkeypatch, tmp_path):
    """Имена контурных файлов проверки уникальны на вызов (хвост #40).

    Запертый прошлым обрывом файл (WinError 32) новому вызову не мешает: ни
    отчёт, ни маркер не переиспользуют общее имя — тот же приём, что у
    `page_script`/`model_text` в #40. Файлы собственного прошлого вызова при
    этом убираются, чтобы песочница не копила по два на вызов (ревью #42).
    """
    blocks = [_CheckBlock("k_0", center=(0, 0))]
    _BridgeWritesReport.seen_reports = []
    _BridgeWritesReport.seen_markers = []
    _install(monkeypatch, tmp_path, blocks, payload="DONE\n")

    await mcp.call_tool("check_model_layout", {})
    await mcp.call_tool("check_model_layout", {})

    first, second = _BridgeWritesReport.seen_reports
    assert first != second, "имя отчёта переиспользовано между вызовами"
    assert Path(first).name != cm.REPORT_FILE
    # `sandbox.output_root()` — это realpath каталога результатов: сравнение с
    # `tmp_path` напрямую падало бы под симлинкованным корнем (macOS /tmp →
    # /private/tmp) — находка ревью #42.
    assert Path(first).parent == Path(os.path.realpath(str(tmp_path)))
    marker = _BridgeWritesReport.seen_markers[0]
    assert Path(marker).name != cm.MARKER_FILE, "маркер под общим именем"
    assert Path(marker).name != Path(first).name
    # Файлы прошлого вызова убираются: уникальные имена не должны копить
    # песочницу (находка ревью #42).
    assert not Path(first).exists(), "файл отчёта прошлого вызова остался"


def test_outside_sheet_flags_negative_edges():
    """Срез листом: отрицательный левый или верхний край габарита — дефект.

    Живой случай 04.10.2026: блоки стояли с центром x=0, и левая половина
    уходила за край листа — на снимке они выглядели обрезанными.
    """
    from simintech_mcp.tools.check_model import _outside_sheet

    assert _outside_sheet((-16.0, 0.0, 16.0, 16.0)) is True
    assert _outside_sheet((0.0, -8.0, 32.0, 8.0)) is True
    assert _outside_sheet((48.0, 48.0, 560.0, 112.0)) is False
    assert _outside_sheet((0.0, 0.0, 32.0, 16.0)) is False


# ── Аудит маршрутов (ТЗ п.1, инструмент audit_routing) ─────────────


def test_audit_routing_flags_crossing():
    """Пересечение внутренними отрезками попадает в crossings.

    Линия через несколько колонок берёт трек первого зазора, и её дальняя
    горизонталь пересекает вертикаль линии соседнего зазора — это и есть
    предсказуемое пересечение.
    """
    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (100.0, 0.0, 132.0, 64.0)),
             ("U3", (300.0, 0.0, 332.0, 64.0))]

    problems = cm.audit_routing_segments(
        rects,
        {1: ((32.0, 10.0), (300.0, 40.0)),
         2: ((132.0, 60.0), (300.0, 20.0))})

    assert (1, 2) in problems.crossings


def test_audit_routing_puts_nets_on_separate_tracks():
    """Связи одного зазора получают разные треки — общего трека нет."""
    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (300.0, 0.0, 332.0, 64.0))]

    problems = cm.audit_routing_segments(
        rects,
        {1: ((32.0, 10.0), (300.0, 30.0)),
         2: ((32.0, 40.0), (300.0, 60.0))})

    assert problems.coincident == []
    assert problems.unchecked == []


def test_audit_routing_tracks_clear_the_stub():
    """Трек стоит за вылетом STUB — у предсказания нет обратного хода.

    Канон ТЗ 4.2: `channel_w = STUB + WIRE_PITCH * cut` — STUB первым
    слагаемым, треки после него. Если трек положить ближе вылета, полилиния
    уходит на `STUB` дальше трека и возвращается назад — петля, которой среда
    не рисует, а метрики считаются по ней (числовая проверка 05.10.2026:
    треки 36/44 против вылета до 48).
    """
    from simintech_mcp.geometry import predicted_polyline, segments_of

    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (300.0, 0.0, 332.0, 64.0))]
    wires = {1: ((32.0, 10.0), (300.0, 30.0)),
             2: ((32.0, 40.0), (300.0, 60.0))}

    column_of, lefts, rights = cm._columns(rects)
    channels, _reasons = cm._wire_channels(rects, wires, column_of, lefts, rights)

    for wire_id, (start, end) in wires.items():
        poly = predicted_polyline(start, end, channels[wire_id])
        assert poly is not None
        for (ax, _ay), (bx, _by) in segments_of(poly):
            assert bx >= ax, (
                f"линия {wire_id}: сегмент идёт назад по X ({ax} → {bx}) — "
                "трек лёг ближе вылета STUB")


def test_audit_routing_far_wire_trunk_midpoint_flags_block():
    """Дальняя связь: вертикаль у середины пролёта — занятый створ виден.

    Живые снимки 08.10.2026 (#94): среда ведёт связь через две и более
    колонок «двумя плечами», вертикаль у `(x_src + x_dst) / 2`, и
    препятствия не обходит — блок, стоящий у середины, обязан ловиться
    «линией через габарит». Прежнее «трек первого зазора» давало ложный
    `readable`: вертикаль шла сквозь габарит, а предсказание — мимо.
    """
    rects = [("U1", (0.0, 0.0, 32.0, 32.0)),
             ("MID", (584.0, 184.0, 616.0, 216.0)),
             ("U2", (1184.0, 384.0, 1216.0, 416.0))]

    problems = cm.audit_routing_segments(
        rects, {1: ((32.0, 16.0), (1184.0, 400.0))})

    assert problems.block_hits == [(1, "MID")]


def test_audit_routing_far_wire_trunk_clear_is_clean():
    """Дальняя связь со свободной серединой пролёта — попаданий нет."""
    rects = [("U1", (0.0, 0.0, 32.0, 32.0)),
             ("MID", (288.0, 184.0, 312.0, 216.0)),
             ("U2", (1184.0, 384.0, 1216.0, 416.0))]

    problems = cm.audit_routing_segments(
        rects, {1: ((32.0, 16.0), (1184.0, 400.0))})

    assert not problems.block_hits
    assert not problems.coincident and not problems.crossings


def test_audit_routing_flags_wire_through_block():
    """Линия сквозь чужой габарит названа вместе с блоком."""
    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (100.0, 0.0, 132.0, 64.0)),
             ("U3", (200.0, 0.0, 232.0, 64.0))]

    problems = cm.audit_routing_segments(
        rects, {1: ((32.0, 10.0), (200.0, 40.0))})

    assert (1, "U2") in problems.block_hits


def test_audit_routing_flags_inverted_port_order():
    """Инверсия источников у входов блока — крест у стены."""
    problems = cm.audit_routing_segments(
        [("U1", (100.0, 0.0, 200.0, 100.0))],
        {1: ((0.0, 0.0), (100.0, 80.0)),
         2: ((40.0, 100.0), (100.0, 20.0))})
    assert problems.port_order == ["U1"]


def test_audit_routing_marks_feedback_unchecked():
    """Обратная связь (приёмник левее источника) — не проверена, не «чисто»."""
    problems = cm.audit_routing_segments(
        [], {1: ((200.0, 0.0), (0.0, 0.0))})
    assert problems.unchecked == [1]
    assert problems.crossings == []


def test_audit_routing_clean_is_empty():
    """Прямая выровненная связь — чистый вердикт, и ничего «не проверено»."""
    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (100.0, 0.0, 132.0, 64.0))]

    problems = cm.audit_routing_segments(
        rects, {1: ((32.0, 30.0), (100.0, 30.0))})

    assert not (problems.crossings or problems.coincident
                or problems.block_hits or problems.port_order
                or problems.unchecked or problems.channel_overflow)


def test_audit_wire_report_requires_done():
    """Отчёт без `DONE` — оборванный: парсер отдаёт None, а не часть линий.

    `DONE` пишет `_check_script` последней строкой именно затем, чтобы полный
    отчёт отличался от оборванного (находка ревью 02.10.2026). Без этой
    проверки вердикт `readable` мог бы выйти по половине линий: оборванное
    тело не отличить от «линий меньше, чем есть».
    """
    assert cm._parse_wire_report("W|1|(0+0i)|(100+0i)\nDONE\n") == {
        1: ((0.0, 0.0), (100.0, 0.0))}
    assert cm._parse_wire_report("W|1|(0+0i)|(100+0i)\n") is None


def test_node_overflow_flags_star_but_not_plus():
    """Четыре линии в узле — «звезда»; три («плюс» из 4 лучей) — норма.

    Уточнение владельца 08.10.2026: сквозная линия у узла одна, поэтому три
    линии могут сойтись «плюсом» и переполнением не считаются. Линий в узле
    — родитель плюс ветви.
    """
    assert cm.node_overflow({(10, 1): [21, 22]}) == []
    assert cm.node_overflow({(10, 1): [21, 22, 23]}) == [(10, 1, [21, 22, 23])]


def test_parse_node_branches_skips_empty_segments():
    """Ветви группируются по (родитель из P-строки, узел из N-строки).

    Пустой сегмент — пара, которую среда рождает вместе с ветвью (конец
    «0+0i», замер 08.10.2026): без фильтра узел из трёх ветвей выглядел бы
    перегруженным, хотя четвёртой линии в нём нет. Линия без разобранного
    конца тоже пропускается: пустой сегмент среди неё не отличить.
    """
    wires = {5: ((16.0, 0.0), (284.0, 0.0)),
             6: ((16.0, 0.0), (284.0, 200.0)),
             7: ((16.0, 0.0), (0.0, 0.0))}
    parents = {5: 0, 6: 5, 7: 5, 8: 5}
    text = "N|5|0\nN|6|1\nN|7|1\nN|8|1\nDONE\n"

    assert cm._parse_node_branches(text, wires, parents) == {(5, 1): [6]}
    # Родитель — из P-строки, а не из N: без него линия не привязывается.
    assert cm._parse_node_branches(text, wires, {}) == {}


def test_parse_parents_reads_p_lines():
    """`P`-строки: родитель каждой линии (0 — обычная, id — ветвь)."""
    text = "P|5|0\nP|6|5\nbroken\nP|x|1\nDONE\n"

    assert cm._parse_parents(text) == {5: 0, 6: 5}


@pytest.mark.anyio
async def test_audit_routing_flags_crowded_node(monkeypatch, tmp_path):
    """Четыре линии в узле — ВНИМАНИЕ с родителем, точкой и ветвями."""
    blocks = [_CheckBlock("k_0", center=(0, 0)),
              _CheckBlock("kx_0", center=(200, 0))]
    payload = ("W|5|16+0i|284+0i\n"
               "W|6|16+0i|284+200i\n"
               "W|7|16+0i|284+400i\n"
               "W|8|16+0i|284+600i\n"
               "P|5|0\nP|6|5\nP|7|5\nP|8|5\n"
               "N|5|0\nN|6|1\nN|7|1\nN|8|1\n"
               "DONE\n")
    wires = [_FakeWire(wire_id) for wire_id in (5, 6, 7, 8)]
    _install(monkeypatch, tmp_path, blocks, wires=wires, payload=payload)

    text = _text(await mcp.call_tool("audit_routing", {}))

    assert "ВНИМАНИЕ: в узел приходит больше 3 линий" in text
    assert "узел линии 5, точка 1: линий 4 (родитель и ветви 6, 7, 8)" in text
    assert "цепочкой" in text


@pytest.mark.anyio
async def test_audit_routing_quiet_on_plus_node(monkeypatch, tmp_path):
    """Три линии в узле («плюс») — переполнения нет: правило не задето."""
    blocks = [_CheckBlock("k_0", center=(0, 0)),
              _CheckBlock("kx_0", center=(200, 0))]
    payload = ("W|5|16+0i|284+0i\n"
               "W|6|16+0i|284+200i\n"
               "W|7|16+0i|284+400i\n"
               "P|5|0\nP|6|5\nP|7|5\n"
               "N|5|0\nN|6|1\nN|7|1\n"
               "DONE\n")
    wires = [_FakeWire(wire_id) for wire_id in (5, 6, 7)]
    _install(monkeypatch, tmp_path, blocks, wires=wires, payload=payload)

    text = _text(await mcp.call_tool("audit_routing", {}))

    assert "больше 3 линий" not in text


def test_audit_routing_deduplicates_shared_pairs():
    """Пара, совпавшая двумя отрезками, стоит в ответе один раз."""
    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (200.0, 0.0, 232.0, 64.0))]

    problems = cm.audit_routing_segments(
        rects,
        {1: ((32.0, 10.0), (200.0, 10.0)),
         2: ((32.0, 10.0), (200.0, 50.0))})

    assert problems.coincident == [(1, 2)]


def test_channel_overflow_flags_tight_gap():
    """Зазор между колонками у́же канала из ТЗ 4.2 — переполнение."""
    rects = [("U1", (80.0, 0.0, 120.0, 100.0)),
             ("U2", (140.0, 0.0, 180.0, 100.0))]

    found = cm.channel_overflow(rects, {1: ((120.0, 0.0), (140.0, 50.0))})

    assert found == [(0, 1, 1, 20.0, 24.0)]


def test_channel_overflow_silent_when_channel_fits():
    """Широкий зазор вмещает канал — переполнения нет."""
    rects = [("U1", (80.0, 0.0, 120.0, 100.0)),
             ("U2", (280.0, 0.0, 320.0, 100.0))]

    assert cm.channel_overflow(
        rects, {1: ((120.0, 0.0), (280.0, 50.0))}) == []


def test_channel_overflow_ignores_back_edge():
    """Обратная связь в разрез не входит (ТЗ 4.3), прямая — входит."""
    rects = [("U1", (80.0, 0.0, 120.0, 100.0)),
             ("U2", (146.0, 0.0, 186.0, 100.0))]

    assert cm.channel_overflow(
        rects, {1: ((146.0, 50.0), (120.0, 0.0))}) == []
    forward = {1: ((120.0, 0.0), (146.0, 50.0)),
               2: ((120.0, 20.0), (146.0, 70.0))}
    assert cm.channel_overflow(rects, forward) != []


def test_audit_routing_reports_channel_overflow():
    """Переполнение канала попадает в вердикт аудита."""
    rects = [("U1", (80.0, 0.0, 120.0, 100.0)),
             ("U2", (140.0, 0.0, 180.0, 100.0))]

    problems = cm.audit_routing_segments(
        rects, {1: ((120.0, 0.0), (140.0, 50.0))})

    assert problems.channel_overflow == [(0, 1, 1, 20.0, 24.0)]


def test_columns_cluster_centers_with_tolerance():
    """Центры X в пределах квадратика разметки — одна колонка (допуск 8 px)."""
    rects = [("U1", (80.0, 0.0, 120.0, 100.0)),
             ("U2", (83.0, 140.0, 123.0, 200.0)),
             ("U3", (280.0, 0.0, 320.0, 100.0))]

    column_of, lefts, rights = cm._columns(rects)

    assert column_of == {"U1": 0, "U2": 0, "U3": 1}
    assert lefts == {0: 80.0, 1: 280.0}
    assert rights == {0: 123.0, 1: 320.0}


def test_channel_overflow_ignores_horizontally_aligned_wire():
    """Выровненная по Y концов связь (ТЗ 4.1) трека на разрезе не просит."""
    rects = [("U1", (80.0, 0.0, 120.0, 100.0)),
             ("U2", (146.0, 0.0, 186.0, 100.0))]
    aligned = {1: ((120.0, 50.0), (146.0, 50.0)),
               2: ((120.0, 70.0), (146.0, 70.0))}

    assert cm.channel_overflow(rects, aligned) == []


def test_audit_routing_marks_noncanon_wire_unchecked():
    """Без колонок канон канала не даёт — линия идёт в «не проверено»."""
    problems = cm.audit_routing_segments([], {1: ((0.0, 0.0), (200.0, 0.0))})

    assert problems.unchecked == [1]


def test_unchecked_reasons_name_the_cause():
    """Каждая непроверенная линия названа причиной, а не только id."""
    rects = [("U1", (0.0, 0.0, 32.0, 64.0)),
             ("U2", (300.0, 0.0, 332.0, 64.0))]

    back = cm.audit_routing_segments(rects, {1: ((300.0, 10.0), (32.0, 10.0))})
    assert back.unchecked_reasons[1] == "обратная"

    inside = cm.audit_routing_segments(rects, {1: ((32.0, 10.0), (32.0, 40.0))})
    assert inside.unchecked_reasons[1] == "внутриколоночная"

    empty = cm.audit_routing_segments([], {1: ((0.0, 0.0), (200.0, 0.0))})
    assert empty.unchecked_reasons[1] == "нет колонок"

    far = cm.audit_routing_segments(rects, {1: ((0.0, 500.0), (300.0, 500.0))})
    assert far.unchecked_reasons[1] == "конец не привязан"


# ─── высота по числу входов и nport ────────────────────────────────


@pytest.mark.anyio
async def test_check_model_warns_nport_height(monkeypatch, tmp_path):
    """nport-блок 32 при 4 входах: высота не по правилу, назван размер 64."""
    block = _CheckBlock("or_0", center=(0, 0), class_name="Оператор ИЛИ",
                        width=32.0, height=32.0, in_ports=4, nport="4")
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: высота не по правилу" in text
    assert "входов 4" in text and "64" in text
    assert "simintech://guides/block-sizing" in text


@pytest.mark.anyio
async def test_check_model_warns_unequal_sides_grid_height(monkeypatch,
                                                           tmp_path):
    """3 входа / 2 выхода: правило даёт 48 по большей стороне, 32 - мало.

    Приоритет у большей стороны (решение владельца 19.11.2026): проверка
    обязана ждать те же 48, что ставит подгонка и скрипт саморазмера.
    """
    block = _CheckBlock("sub_0", center=(0, 0), class_name="Субмодель",
                        ports=5, width=48.0, height=32.0, in_ports=3)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: высота не по правилу" in text
    assert "входов 3, выходов 2, нужно 48" in text
    assert "Высота блоков с входными контактами: по правилу" not in text


@pytest.mark.anyio
async def test_check_model_warns_when_outputs_are_more(monkeypatch, tmp_path):
    """1 вход / 5 выходов: правило по большей стороне ждёт 80, не 16."""
    block = _CheckBlock("sub_0", center=(0, 0), class_name="Субмодель",
                        ports=6, width=48.0, height=16.0, in_ports=1)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "входов 1, выходов 5, нужно 80" in text


@pytest.mark.anyio
async def test_check_model_nport_height_ok_is_quiet(monkeypatch, tmp_path):
    """Правильная высота 64 при 4 входах предупреждения не даёт."""
    block = _CheckBlock("or_0", center=(0, 0), class_name="Оператор ИЛИ",
                        width=32.0, height=64.0, in_ports=4, nport="4")
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: высота не по правилу" not in text
    assert "nport не совпадает" not in text
    assert "Высота блоков с входными контактами: по правилу 16 px" in text


@pytest.mark.anyio
async def test_check_model_warns_narrow_nport_width(monkeypatch, tmp_path):
    """Ширина nport-блока меньше 32 - предупреждение."""
    block = _CheckBlock("or_0", center=(0, 0), class_name="Оператор ИЛИ",
                        width=16.0, height=64.0, in_ports=4, nport="4")
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ширина nport-блока меньше штатной 32" in text


@pytest.mark.anyio
async def test_check_model_warns_nport_mismatch(monkeypatch, tmp_path):
    """nport=2 при 4 фактических входах: параметр и пины разошлись."""
    block = _CheckBlock("or_0", center=(0, 0), class_name="Оператор ИЛИ",
                        width=32.0, height=64.0, in_ports=4, nport="2")
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "nport не совпадает с числом входов" in text
    assert "nport=2" in text and "входов 4" in text


@pytest.mark.anyio
async def test_check_model_nport_height_unreadable_is_not_verified(
        monkeypatch, tmp_path):
    """Число входов не читается - «не проверена», а не молчание."""
    block = _CheckBlock("or_0", center=(0, 0), class_name="Оператор ИЛИ",
                        width=32.0, height=64.0, in_ports=4, nport="4",
                        in_ports_error=True)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Высота не проверена (число входов не читается)" in text
    assert "Высота блоков с входными контактами: по правилу" not in text


@pytest.mark.anyio
async def test_check_model_narrow_width_checked_without_input_count(
        monkeypatch, tmp_path):
    """Число входов не читается: ширина проверена, nport помечен как непроверенный."""
    block = _CheckBlock("or_0", center=(0, 0), class_name="Оператор ИЛИ",
                        width=16.0, height=64.0, in_ports=4, nport="4",
                        in_ports_error=True)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ширина nport-блока меньше штатной 32" in text
    assert "nport не проверен" in text
    assert "Высота не проверена" in text


@pytest.mark.anyio
async def test_check_model_no_rule_blocks_has_no_height_verdict(
        monkeypatch, tmp_path):
    """Страница без блоков правила не получает положительный вердикт."""
    block = _CheckBlock("const_0", center=(0, 0), class_name="Константа",
                        width=32.0, height=32.0, ports=0)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Высота блоков с входными контактами: по правилу" not in text
    assert "блоков правила на странице нет" in text


@pytest.mark.anyio
async def test_check_model_unreadable_size_empty_portnames_not_duplicated(
        monkeypatch, tmp_path):
    """Один блок - одна строка «Высота не проверена», а не две."""
    block = _CheckBlock("InputPort_0", center=(0, 0), class_name="Порт входа",
                        portnames="", ports=2, size_error=True)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    skipped = next(line for line in text.splitlines()
                   if line.startswith("Высота не проверена"))
    assert skipped.count("InputPort_0") == 1


@pytest.mark.anyio
async def test_check_model_empty_portnames_is_not_verified(monkeypatch,
                                                           tmp_path):
    """Пустой PortNames у порт-блока: высота и порты не проверены, не чисто."""
    block = _CheckBlock("InputPort_0", center=(0, 0), class_name="Порт входа",
                        portnames="", ports=2, width=64.0, height=16.0)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "Высота не проверена" in text
    assert "Порты пропущены" in text
    assert "Высота блоков с входными контактами: по правилу" not in text


@pytest.mark.anyio
async def test_check_model_warns_port_block_height(monkeypatch, tmp_path):
    """Порт-блок из двух сигналов при высоте 16: нужно 32."""
    block = _CheckBlock("InputPort_0", center=(0, 0), class_name="Порт входа",
                        portnames="a\r\nb\r\n", ports=2, width=64.0,
                        height=16.0)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "ВНИМАНИЕ: высота не по правилу" in text
    assert "строк 2" in text and "32" in text
    assert "у nport-классов число входов меняет" in text


@pytest.mark.anyio
async def test_check_model_warns_table_height_by_positions(monkeypatch,
                                                           tmp_path):
    """Табличный блок: высота = позиции × 16, включая пустые заполнители.

    Канон владельца 21.11.2026: заголовок не считается, пустые позиции
    считаются (живой замер: 357 позиций -> 5712).
    """
    table = "Имя сигнала\r\n" + "a\r\nb\r\nc\r\n"
    block = _CheckBlock("Signal_Block_1", center=(0, 0),
                        class_name="Вход алгоритма", width=208.0,
                        height=64.0, signal_names=table)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "позиций 3, нужно 48" in text


@pytest.mark.anyio
async def test_check_model_table_height_ok_is_quiet(monkeypatch, tmp_path):
    """357 позиций и высота 5712 предупреждения не дают."""
    rows = "\r\n".join(["x"] * 357)
    table = "Имя сигнала\r\n" + rows + "\r\n"
    block = _CheckBlock("Signal_Block_Vec_0", center=(0, 0),
                        class_name="Вход алгоритма (векторный)",
                        width=464.0, height=5712.0, signal_names=table)
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "позиций 357" not in text
    assert "ВНИМАНИЕ: высота не по правилу" not in text


@pytest.mark.anyio
async def test_check_model_table_auto_height_is_note(monkeypatch, tmp_path):
    """Авторазмер среды с заголовком - примечание, а не расхождение.

    «Сборка ТКМ»: 3 позиции, Height=64 = (3+заголовок)×16; владелец такие
    блоки не трогает (замечание fdd002 21.11.2026).
    """
    table = "Имя сигнала\r\n" + "a\r\nb\r\nc\r\n"
    block = _CheckBlock("Signal_Block_1", center=(0, 0),
                        class_name="Вход алгоритма", width=208.0,
                        height=64.0, signal_names=table,
                        auto_change_height="1")
    _install(monkeypatch, tmp_path, [block])

    text = _text(await mcp.call_tool("check_model_layout", {}))

    assert "авторазмер среды с заголовком" in text
    assert "ВНИМАНИЕ: высота не по правилу" not in text
