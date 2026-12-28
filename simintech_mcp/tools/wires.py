"""Инструменты связей: connect, disconnect_wire, connect_branch, remove_block.

Сюда же входит перечисление линий страницы (`list_wires`). Тела контуров и
разборщики ответов вынесены в `wire_bodies` и реэкспортируются здесь под
прежними именами. Выделено из `blocks.py` (issue #121).
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from fastmcp.exceptions import ToolError
from simintech_api import Wire
from simintech_api.exceptions import PortError
from simintech_api.script_probe import OUTCOME_ABORTED

from .. import page_index, runtime, session
from ..app import mcp
from ..rules import MAX_NODE_LINES
from .blocks import missing_block, resolve_block, resolved_name
from .layout import normalize_page_wires
from .page_script import (
    activate_or_refuse,
    describe_outcome,
    refuse_contour_failure,
    run_contour,
)

from .wire_bodies import (
    EMPTY_WIRE_END,
    WIRE_TYPE_ID,
    as_port_id as _as_port_id,
    block_caption as _block_caption,
    connect_branch_body as _connect_branch_body,
    disconnect_wire_body as _disconnect_wire_body,
    endpoint_error as _endpoint_error,
    int_after_eq as _int_after_eq,
    page_has_block_id as _page_has_block_id,
    page_wire_ids as _page_wire_ids,
    parse_branch_reply as _parse_branch_reply,
    parse_drop_reply as _parse_drop_reply,
    parse_orphan_lines as _parse_orphan_lines,
    parse_remove_reply as _parse_remove_reply,
    port_count as _port_count,
    port_exists as _port_exists,
    raw_port_id as _raw_port_id,
    remove_block_body as _remove_block_body,
    vanished_wires as _vanished_wires,
    wire_scan_lines as _wire_scan_lines,
    BranchReply as _BranchReply,
    DropReply as _DropReply,
    RemoveReply as _RemoveReply,
)

# Имена ниже остаются частью модуля: их импортируют тесты и соседние
# инструменты (`EMPTY_WIRE_END` - `model_text`). Реэкспорт сохраняет прежние
# имена с подчёркиванием, а публичные имена источника не дают pyright strict
# придраться к приватному импорту между модулями.
__all__ = [
    "EMPTY_WIRE_END",
    "MAX_REPORTED_ORPHANS",
    "WIRE_TYPE_ELECTRICAL",
    "WIRE_TYPE_ID",
    "check_wire_endpoints",
    "connect",
    "connect_branch",
    "connect_ports",
    "disconnect_wire",
    "list_wires",
    "remove_block",
    "_as_port_id",
    "_block_caption",
    "_connect_branch_body",
    "_disconnect_wire_body",
    "_endpoint_error",
    "_int_after_eq",
    "_page_has_block_id",
    "_page_wire_ids",
    "_parse_branch_reply",
    "_parse_drop_reply",
    "_parse_orphan_lines",
    "_parse_remove_reply",
    "_port_count",
    "_port_exists",
    "_raw_port_id",
    "_remove_block_body",
    "_vanished_wires",
    "_wire_scan_lines",
    "_BranchReply",
    "_DropReply",
    "_RemoveReply",
]

#: Сколько пустых сегментов ветвления называть в ответе снятия: список — для
#: человека, а их на модели может быть по одному на каждую ветвь (живой замер
#: 08.10.2026); полное число приходит рядом.
MAX_REPORTED_ORPHANS = 3


@mcp.tool(title="Соединить блоки", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def connect(src: str, dst: str,
            out_index: int = 0, in_index: int = 0) -> str:
    """Соединить выход блока src с входом блока dst линией связи.

    Созданная линия запоминается, но **не трассируется здесь**: трассировка
    (`layout_place`) делается, когда блоки займут свои места. Нормализовать
    сразу нельзя — блоки в этот момент стоят в (0,0) друг на друге, и
    `NormalizeWire` прокладывает маршрут в обход наложенных блоков, оставляя в
    геометрии точки вида (-160,-1056). Проверено на SimInTech64 2026-09-15:
    такие точки потом не пересчитываются, и линия остаётся кривой даже после
    расстановки.

    **Один выход: одна линия.** Второй приёмник от того же выхода
    подключается ветвью `connect_branch`, а не повторным `connect`:
    повторный вызов отвергается, потому что среда создаёт вторую линию прямо
    из порта, а принято ветвление от линии.

    **Существующие блоки не двигаются**: `connect` только создаёт линию.
    Координаты блоков не меняются — ни у источника, ни у приёмника (контракт
    #24 п.6); выравнивание по портам делает `layout_place`.

    Args:
        src: имя/алиас блока-источника или его числовой id (`list_blocks`
            печатает id рядом с именем).
        dst: имя/алиас блока-приёмника или его числовой id.
        out_index: номер выходного порта источника (0-based).
        in_index: номер входного порта приёмника (0-based).
    """
    page = session.ensure_project().get_main_page()
    b1 = resolve_block(page, src)
    b2 = resolve_block(page, dst)
    if b1 is None:
        return missing_block(src)
    if b2 is None:
        return missing_block(dst)
    src_name = resolved_name(b1, src)
    dst_name = resolved_name(b2, dst)
    # Один выход: одна линия. В SimInTech второй провод из того же порта
    # не делают: дополнительные приёмники подключаются ветвью от линии.
    # Среда `CreateWire` формально повторный вызов принимает и сворачивает
    # в «авто-ветвь», но на схеме это две линии прямо из порта; владелец
    # такой вид забраковал (живой случай 29.10.2026, узел Mem).
    busy = next(((wire, other) for wire, name, out, other, _in
                 in session.WIRES
                 if name == src_name and out == out_index), None)
    if busy is not None:
        raise ToolError(
            f"Выход {src_name}[{out_index}] уже соединён линией "
            f"(wire={busy[0].id}) с {busy[1]}: второй провод из одного порта "
            f"не создаётся. Подключите {dst_name}[{in_index}] ветвью "
            f"connect_branch(src={src_name!r}, dst={dst_name!r}, "
            f"out_index={out_index}, in_index={in_index}).")
    wire = b1.connect(b2, out_index=out_index, in_index=in_index)
    page_index.invalidate(page)
    if not getattr(wire, "id", 0):
        # Ноль — признак «ничего не создано»: `create_block` бросает `BlockError`
        # на нулевом id. Проверка **договорная**: на SimInTech64 (2026-09-17)
        # `CreateWire` не вернул 0 ни на одном входе — вырожденные, но ненулевые
        # входы дают ненулевой id, а структурно неверные бросают `ComCallError`
        # (access violation), см. `Page.create_wire`. Оставлена как страховка:
        # пропустить ноль нельзя — агент счёл бы вход подключённым, тогда как
        # дальше по стеку отказ не виден (`NormalizeWire` на неверном WireId
        # молча возвращает 0). Отказ приходит до записи в `WIRES`.
        raise ToolError(
            f"Линия {src}[{out_index}] -> {dst}[{in_index}] не создана: "
            f"среда вернула id=0 (такое бывает, если порты принадлежат разным "
            f"страницам/слоям). Связь не запомнена — проверьте порты и "
            f"повторите `connect`."
        )
    # Храним и концы связи: по ним `layout_place` выравнивает блоки так, чтобы
    # линия шла без лишнего излома. Имена — фактические, а не сырой токен:
    # граф `layout_place` строится по именам блоков, и токен-идентификатор
    # молча выпал бы из него (находка ревью 05.10.2026).
    session.WIRES.append((wire, src_name, out_index, dst_name, in_index))
    return f"Соединено {src_name} -> {dst_name} (wire={wire.id})"


@runtime.com_threaded
def check_wire_endpoints(
        endpoints: List[Tuple[str, int, str, int]]) -> List[str]:
    """Проверить концы проводов до создания линий.

    Возвращает список отказов; пустой список: все порты разрешаются.
    Проверка идёт до `connect`, чтобы `build_model` не создавал часть
    проводов, а потом молча сообщал «0 из N» (issue #264).

    Карта блоков берётся из `PageIndex` один раз: поиск по имени на каждый
    конец был бы O(блоки × концы) и упирался бы в COM-таймаут. Имя выигрывает
    у числового id, как в `resolve_block`.
    """
    page = session.ensure_project().get_main_page()
    index = page_index.for_page(page)
    errors: List[str] = []
    seen: set[Tuple[str, int, bool]] = set()
    for src, out_index, dst, in_index in endpoints:
        for name, port_index, output in ((src, out_index, True),
                                         (dst, in_index, False)):
            key = (name, port_index, output)
            if key in seen:
                continue
            seen.add(key)
            candidate = index.by_name(name)
            if candidate is None and name.isdecimal():
                candidate = index.by_id(int(name))
            if candidate is None:
                errors.append(f"блок {name!r} не найден на странице")
                continue
            error = _endpoint_error(candidate, name, port_index, output)
            if error is not None:
                errors.append(error)
    return errors


#: Тип линии «ЭЦ - Электрическая» для `CreateWire`. Номера объявлены в
#: `CommonLib.xcsl` поставки: 0 математическая (`MBTYWire`), 1
#: теплогидравлическая (`HydroWire`), 2 тепловая (`HeatWire`), 3 электрическая
#: (`ElectroWire`), 4 механическая (`MechWire`). Тип 2 прежде считался
#: электрическим: живая выгрузка показала у такой линии класс `HS - Тепловая`,
#: и трёхфазная модель двигателя считала без тока (замер 29.10.2026).
WIRE_TYPE_ELECTRICAL = 3


@mcp.tool(title="Соединить порты, включая электрические",
          annotations={"readOnlyHint": False, "destructiveHint": False,
                       "idempotentHint": False, "openWorldHint": False})
@runtime.com_threaded(mutates_project=True)
def connect_ports(src: str, dst: str, src_port: int, dst_port: int,
                  line_type: Optional[int] = None,
                  parent_wire: Optional[int] = None,
                  directed: Optional[bool] = None) -> str:
    """Соединить произвольные порты двух блоков, включая ненаправленные.

    `connect` работает только с направленными портами (`get_out_port` и
    `get_in_port`). Электрические клеммы источника напряжения, инвертора и
    двигателя ненаправленные: в IR они адресуются сквозным `port:N`.
    Инструмент берёт порт по сквозному индексу (`Block.get_block_port`) и
    создаёт линию с нужным типом.

    `line_type`: номер типа линии `CreateWire`: 0 математическая, 1
    теплогидравлическая, 2 тепловая, 3 электрическая, 4 механическая
    (`CommonLib.xcsl`). Если не задан, берётся электрический тип (3) при
    ненаправленном порте (mode 2), иначе автоматика (0).

    **Ветвление.** `parent_wire` создаёт не новую линию от порта, а ветвь от
    указанной линии к `dst_port` (`CreateWire` с `parent_line_id`,
    `start_port=0`): так вендор соединяет `-A` и `-C` инвертора с общей шиной
    в демо «Скорость АД». Несколько отдельных линий в один электрический узел
    среда не принимает (`Node conflict` и AV в `AssignLinks`).

    **Направленность.** У вендорских электрических проводов
    `WireDirected=1`, у линий `CreateWire` по умолчанию `0`. Для
    электрического типа инструмент выставляет `WireDirected=1`; `directed`
    переопределяет это (`False` отключает).

    Args:
        src: имя/алиас блока-источника или его числовой id.
        dst: имя/алиас блока-приёмника или его числовой id.
        src_port: сквозной индекс порта источника (0-based, порядок портов
            блока, то же нумерует `GetBlockPort`). Это не `port:N` выгрузки:
            там ненаправленные клеммы нумеруются отдельным счётом, и у блока
            с входами перед клеммами номера расходятся.
        dst_port: сквозной индекс порта приёмника (0-based, тот же сквозной
            порядок).
        line_type: тип линии `CreateWire`; `None`: по режиму портов.
        parent_wire: id линии-родителя для ветви; `None` создаёт линию.
        directed: `True`/`False` для `WireDirected`; `None`: включить для
            электрических линий.
    """
    project = session.ensure_project()
    page = project.get_main_page()
    b1 = resolve_block(page, src)
    b2 = resolve_block(page, dst)
    if b1 is None:
        return missing_block(src)
    if b2 is None:
        return missing_block(dst)
    try:
        first = b1.get_block_port(src_port)
        second = b2.get_block_port(dst_port)
    except PortError as exc:
        raise ToolError(str(exc)) from exc
    if line_type is None:
        modes = (first.get_info().mode, second.get_info().mode)
        line_type = WIRE_TYPE_ELECTRICAL if 2 in modes else 0
    if parent_wire is not None:
        wire_id = int(project.client.call(
            "CreateWire", project.id, 0, line_type,
            int(parent_wire), 0, 0, second.id, 0))
        if not wire_id:
            raise ToolError(
                f"Ветвь от линии {parent_wire} к {dst}[{dst_port}] не создана: "
                f"среда вернула id=0. Проверьте id линии-родителя.")
        wire = Wire(project, wire_id)
        kind = "ветвь"
    else:
        wire = page.create_wire(first, second, wire_type=line_type)
        kind = "линия"
    is_electrical = line_type == WIRE_TYPE_ELECTRICAL
    if is_electrical and directed is not False:
        project.client.call("SetBlockProp", wire.id, "WireDirected", "1")
    return (
        f"Соединено {resolved_name(b1, src)}[{src_port}] -> "
        f"{resolved_name(b2, dst)}[{dst_port}] "
        f"({kind}, wire={wire.id}, line_type={line_type})")


@mcp.tool(
    title="Снять линию связи",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
    },
)
@runtime.com_threaded(mutates_project=True)
def disconnect_wire(src: str, dst: str,
                    out_index: int = 0, in_index: int = 0) -> str:
    """Снять линию связи, идущую из выхода src во вход dst.

    Это парная операция к `connect`: переподключение — это `disconnect_wire`,
    затем `connect` с новыми концами, два вызова.

    **Снимается только та связь, которую назвали.** Перед удалением тело
    спрашивает у среды, что она считает началом линии, приходящей во вход
    `dst[in_index]` (`findstartport`), и удаляет её, только если начало — это
    выход `src[out_index]`; иначе отказ с именем фактического блока, и проект
    не тронут. Оговорка по замеру 2026-09-23: `findstartport` называет
    **один из upstream-концов линии** — на простых линиях это источник, но на
    модели со служебным слоем он дал конец, расходящийся с вендорским эталоном.
    Снять связь, не касающуюся входа `dst`, инструмент всё равно не может:
    удаляется линия, подключённая именно к этому входу (`getportwireid`), —
    при любом расхождении приходит отказ. У линии в SimInTech бывает
    несколько концов (ветвление, слияние): снятие такой линии уносит их все.

    **Удаления в COM API нет** (`DeleteObjectPoint` — про точки). В языке
    линию убирают `removeprimitiv` и `removeobject` по id (по имени-строке
    `removeobject` рвёт тело — замер 03.10.2026); тело снимает первым.
    **Снятие среду не роняет** (замеры 03.10.2026, поставка 2.26.6.23; у
    БЛОКА тот же вызов роняет `ProjectStart` — access violation в
    `mbtylib.dll`, дефект вендора, но лишь в связке «создание и удаление в
    одном прогоне»; блоки удаляет `remove_block` — отдельным прогоном).
    Но расчёт после снятия может **структурно стоять**: если вход остался
    без подключённой линии, модель не считает до нового `connect`. Вердикт в
    ответе (`model-not-running`) это называет.

    **Модель перезапускается контуром.** Тело идёт в секцию `initialization`:
    расчёт стартует заново, прежний скрипт страницы возвращается на место,
    изменения живут в памяти до `save_project`. Снятая линия убирается и из
    реестра сессии (`session.forget_wire`, а при уходе нескольких линий — по
    всем исчезнувшим) — `layout_place` больше не считает их опорой.

    **Несколько линий в один вход.** Среда это допускает. Снимается та, что
    среда показывает на входе (`getportwireid`); замеры 03.10.2026: при двух
    линиях снятая исчезает, а вторая остаётся в модели **объектом-сиротой** —
    графически есть, но порт её не видит, и расчёт после такого снятия стоит
    (проверено приёмкой и воспроизведено: обе линии сами считаются, снятие
    одной из них — старт мёртв; лечит повторный `connect`). Ответ называет
    число линий страницы до и после (если перечислить удалось; сбой чтения
    назван отдельно) и предупреждает, если исчезло больше одной. Вход, во
    который сходилось несколько линий, после снятия стоит проверить: если
    расчёт мёртв — верните входу линию `connect`-ом или примите висячий вход
    осознанно.

    **Ослепшая топология.** После серии `removeprimitiv` по id (например,
    снятия линий циклом в одном контурном прогоне) среда может «ослепнуть»
    на порты: `getportwireid` отдаёт 0, и инструмент говорит «во вход не
    приходит ни одной линии» — при том, что в данных линия жива (выгрузка
    показывает её `src`/`dst`). Это состояние среды, не модели: сохранение и
    переоткрытие проекта (`save_project` → `reload_project`/`open_project`)
    его снимает — на свежем экземпляре линия читается и снимается штатно
    (наблюдения и лечение 06.10.2026). Если отказ пришёл по этой причине —
    не ищите ошибку в именах и индексах: сначала переоткройте проект.

    **Пустой сегмент ветвления — в ответе.** `connect_branch` рождает к
    ветви пару: линию без приёмника (`src` — та же родина; в выгрузке запись
    без `dst`, конечная точка «0+0i»). Она живёт, пока жива ветвь, и после
    снятия ветви остаётся одна (живые замеры 08.10.2026). Данные она не
    связывает — ни один порт её не видит, — но в выгрузке и числе линий это
    шум (на большой модели — по одному на ветвь). Ответ снятия называет
    такие сегменты (`orphan=`, скан в теле — только чтение); снять сегмент
    можно телом `removeprimitiv(<id>)`. Автоматически инструмент их не
    удаляет: серия `removeprimitiv` в одном прогоне «слепит» топологию
    (см. выше).

    **`wire=` в ответе — не адрес для повторного снятия.** Идентификаторы
    объектов среда переиспользует (живой замер 08.10.2026: под id снятой
    линии к моменту следующей операции жила уже другая ветвь) — снятие по
    старому id может унести чужую линию; перед `removeprimitiv` сверяйте
    `getobjname`.

    **«Снято» — по подтверждению среды, не по строке тела.** Успех
    возвращается, лишь когда линия не видна на входе и число линий страницы
    уменьшилось; иначе — отказ «снятие не подтверждено».

    Блоки ищутся на **главной странице** проекта (`connect` устроен так же),
    и её же активирует перечисление объектов — тело контура исполняется по
    той же странице.

    Args:
        src: имя блока-источника или его числовой id (автоимя и id печатает
            `list_blocks`).
        dst: имя блока-приёмника или его числовой id.
        out_index: номер выходного порта источника (0-based).
        in_index: номер входного порта приёмника (0-based).
    """
    project = session.ensure_project()
    page = project.get_main_page()
    b1 = resolve_block(page, src)
    b2 = resolve_block(page, dst)
    if b1 is None:
        return missing_block(src)
    if b2 is None:
        return missing_block(dst)
    # Порты проверяются до контура: тело получило бы нулевой порт на
    # несуществующем номере, а расчёт уже был бы запущен и остановлен.
    try:
        b1.get_out_port(out_index)
    except PortError as exc:
        raise ToolError(
            f"у блока '{src}' нет выходного порта {out_index}: {exc}. Номера "
            f"портов — с нуля, как у `connect`; состав портов уточните по "
            f"схеме.") from exc
    try:
        b2.get_in_port(in_index)
    except PortError as exc:
        raise ToolError(
            f"у блока '{dst}' нет входного порта {in_index}: {exc}. Номера "
            f"портов — с нуля, как у `connect`; состав портов уточните по "
            f"схеме.") from exc

    before_ids = _page_wire_ids(page)
    outcome, _restored = run_contour(
        _disconnect_wire_body(b1.id, out_index, b2.id, in_index),
        failed="снять линию не удалось")
    page_index.invalidate(page)
    if outcome.kind == OUTCOME_ABORTED:
        # Реестр сессии приводится по факту перечисления страницы: тело могло
        # успеть снять линию до обрыва записи, и запись о ней — уже мёртвая.
        # Перечисление не удалось — реестр не трогается: «не знаем» не даёт
        # права забывать (отказ об этом и так говорит).
        for wire_id in _vanished_wires(before_ids, _page_wire_ids(page)):
            session.forget_wire(wire_id)
    refuse_contour_failure(
        outcome, failed="связь не снята", unsure="снятие не подтверждено",
        aborted_hint=("Успело ли удаление выполниться — по этому исходу не "
                      "определить: проверьте схему (`list_wires` — число "
                      "линий, `export_model_text` — концы). Прежний скрипт "
                      "страницы возвращён."))
    reply = _parse_drop_reply(outcome.lines)
    if reply.kind == "not-connected":
        raise ToolError(
            f"связь не снята: во вход {dst}[{in_index}] не приходит ни одной "
            f"линии — снимать нечего, проект не изменён. Проверьте пару "
            f"блоков и номера портов (концы линий через COM не читаются; "
            f"`export_model_text` покажет их выгрузкой).")
    if reply.kind == "other-src" and not reply.block_id:
        raise ToolError(
            f"связь не снята: среда не назвала начало линии во входе "
            f"{dst}[{in_index}] (`findstartport` вернул 0) — снять линию по "
            f"паре нельзя: неизвестно, откуда она идёт. Проект не изменён. "
            f"Так выглядят связи без читаемого начала (замер 2026-09-23) — "
            f"такую связь правьте в GUI.")
    if reply.kind == "other-src":
        source = _block_caption(page, reply.block_id)
        raise ToolError(
            f"связь не снята: начало линии во входе {dst}[{in_index}] среда "
            f"относит к блоку {source}, а не к '{src}'[{out_index}] — снять её "
            f"по этой паре нельзя, проект не изменён. Цель — снять линию, "
            f"приходящую в этот вход: назовите источником {source}; цель — "
            f"снять связь '{src}'[{out_index}] → '{dst}'[{in_index}]: в этом "
            f"входе её нет, проверьте пару.")
    if reply.kind in ("no-in-port", "no-out-port"):
        which = "входной" if reply.kind == "no-in-port" else "выходной"
        raise ToolError(
            f"связь не снята: среда не нашла {which} порт у блока в контуре, "
            f"хотя через COM он читается. Порт мог пересоздаться между "
            f"проверкой и прогоном (пересчёт портов) — повторите вызов; если "
            f"повтор не помогает, сверьте состав портов с моделью.")
    if reply.kind != "removed":
        raise ToolError(
            "снятие не подтверждено: тело отработало, но не оставило ответа "
            "— что оно успело сделать, по этому признаку не определить. "
            "Проверьте схему (`list_wires`, `export_model_text`).")

    after_ids = _page_wire_ids(page)
    vanished = _vanished_wires(before_ids, after_ids)
    # «Снято» подтверждается фактом, а не строкой тела: «removed=» пишет само
    # тело, а репозиторий не приучен верить коду возврата (run/step проверяют
    # рост времени, save_project — содержимое файла). Два признака ловят
    # разное: та же линия на входе — среда её не сняла; не уменьшившееся
    # число линий — на странице не исчезло ничего.
    if reply.port_left == reply.wire_id:
        raise ToolError(
            f"снятие не подтверждено: среда по-прежнему показывает линию "
            f"(id={reply.wire_id}) во входе {dst}[{in_index}] — удаление не "
            f"прошло; линия на месте. Повторите вызов, а если повтор не "
            f"помогает — сообщите среду и версию.")
    if (before_ids is not None and after_ids is not None
            and len(after_ids) >= len(before_ids)):
        raise ToolError(
            f"снятие не подтверждено: число линий страницы не уменьшилось "
            f"({len(before_ids)} → {len(after_ids)}), хотя тело сообщило об "
            f"удалении. Проверьте схему (`list_wires`, `export_model_text`): "
            f"линия могла остаться на месте.")
    # Реестр чистится по исчезнувшим: снятие может унести не одну линию
    # (несколько линий в один вход, линия с несколькими концами) — запись о
    # сестре тоже мертва. Названную линию забываем и сверх разницы — тело
    # сообщило «removed», а перечислиться страница могла и не успеть.
    for wire_id in vanished:
        session.forget_wire(wire_id)
    if reply.wire_id not in vanished:
        session.forget_wire(reply.wire_id)
    notes: List[str] = []
    if reply.port_left:
        notes.append(
            f"ВНИМАНИЕ: во входе {dst}[{in_index}] после снятия ещё видна "
            f"линия (id={reply.port_left}): во вход сходится несколько линий "
            f"(среда это допускает) — проверьте схему.")
    if before_ids is not None and after_ids is not None:
        note = f"Линий связи на странице: {len(before_ids)} → " \
               f"{len(after_ids)}."
        if len(vanished) > 1:
            note += (" Исчезло больше одной линии — у снятой, вероятно, были "
                     "другие концы (среда допускает линии с несколькими "
                     "концами); проверьте схему.")
        notes.append(note)
    else:
        notes.append(
            "Число линий страницы прочитать не удалось — сверьтесь со схемой "
            "(`list_wires`, `export_model_text`).")
    orphans = _parse_orphan_lines(outcome.lines)
    if orphans:
        names = "; ".join(
            (f"{name} (id={oid})" if name else f"id={oid}")
            for oid, name in orphans[:MAX_REPORTED_ORPHANS])
        more = (f" и ещё {len(orphans) - MAX_REPORTED_ORPHANS}"
                if len(orphans) > MAX_REPORTED_ORPHANS else "")
        notes.append(
            f"Пустые сегменты ветвления: {names}{more} — линии без приёмника "
            f"(пара к ветви: ни один вход её не видит, в расчёте не "
            f"участвует; в выгрузке — запись без `dst`). Снять сегмент, если "
            f"он не нужен: тело с `removeprimitiv(<id>)` через "
            f"`run_page_script`; перед снятием сверьте имя по id "
            f"(`getobjname`) — идентификаторы среда переиспользует.")
    tail = "\n" + "\n".join(notes) if notes else ""
    return (f"Связь {src}[{out_index}] → {dst}[{in_index}] снята "
            f"(wire={reply.wire_id}).\n"
            f"{describe_outcome(outcome, what='Вердикт')}{tail}")


@mcp.tool(title="Создать ветвление", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def connect_branch(src: str, dst: str, out_index: int = 0,
                   in_index: int = 0, point_index: int = 0) -> str:
    """Создать ветвление от существующей линии выхода src к входу dst.

    Парный к `connect` случай: `connect` создаёт **линию**, этот инструмент
    создаёт **ветвь к уже идущей линии**. Второй приёмник от того же выхода
    подключается только так: повторный `connect` отвергается проверкой
    занятости выхода (живой случай 29.10.2026, выход `Mem`), потому что среда
    создаёт вторую линию прямо из порта вместо ветвления.

    **Точка ветвления — `point_index`, с нуля.** У линии из `connect` точек
    данных нет (`getpointcount = 0`, живой замер 07.10.2026): `point_index=0`
    крепит ветвь и создаёт первую точку (0 → 1). **K вне существующих точек
    среда молча сворачивает к первой** (замер: `K = 1` при одной точке дал
    узел 1 и `src = "<родитель>:0"` в выгрузке) — поэтому `K > 0` требует
    `K < cnt`, а нулевой допустим всегда. **Вторую точку данных инструмент
    создать не умеет** — на `K > 0` рассчитывайте осознанно и проверяйте
    ответ; **цепочку ветвей собирайте импортом текста**: `import_model_text`
    с адресом родителя-ветви (`wire2: (type = "wire", points=[], src =
    "<имя ветви>:0", dst = "…")`) — среда крепит ветвь к точке-излому
    родителя и даёт ей собственную точку (живой замер 08.10.2026, цепочка
    от ветви к ветви; имена ветвей — автоимена из выгрузки).

    **Среда добавляет пустую пару.** После создания ветви число линий
    растёт на две: сама ветвь и линия без приёмника (`src` — та же родина;
    в выгрузке — запись без `dst`, конечная точка «0+0i»; живой замер
    08.10.2026). Это представление ветви средой, не ошибка инструмента;
    пару называют ответы снятия (`disconnect_wire`, строки `orphan=`) —
    там же и рецепт уборки.

    **Подтверждение — узел и родитель в ответе** (`getparentwirenodeindex`
    новой линии = `point_index + 1` на проверенном `K = 0`;
    `getparentwireid` — родитель). Выгрузкой (`export_model_text`) ветвь
    видна как `src = "<имя родителя>:K"` — имя родителя автоимя
    (`MBTYWire…`), не id; инструмент выгрузку не снимает: контурный прогон
    дорог (≈20 с — перезапуск расчёта), а узел приходит из того же прогона.

    **Узел и правило «не больше 3 линий».** Ветвь садится в узел родителя —
    точку его маршрута; повторный вызов с тем же `point_index=0` садится в
    **ту же точку** (живой замер 08.10.2026: три `connect_branch` от одного
    выхода — родитель и три ветви, четыре линии в одном узле). Правило
    владельца (замечание 07.10.2026): в одну точку не больше 3 линий. При
    этом три линии — не ошибка: сквозная линия у узла одна (даёт два
    противоположных луча), и «плюс» из четырёх лучей — это как раз три
    линии (уточнение владельца 08.10.2026). Переполнение узел называет
    примечанием в ответе; перечень перегруженных узлов по всей странице —
    `audit_routing`. Повторные подключения стройте цепочкой: каждая
    следующая ветвь — от точки-излома предыдущей (родителем следующей
    ставьте предыдущую ветвь — импортом текста, `src = "<имя ветви>:0"`;
    живой замер 08.10.2026: среда даёт новой ветви собственную точку).

    **Один контурный прогон** на вызов. Страница блока активируется перед
    прогоном: скрипт ставится в текущую страницу (находка ревью PR #94);
    не удалось активировать — отказ, а не запись вслепую. Исходы
    `not-compiled`/`aborted`/`section-not-run` — отказ, как у прочих
    контурных инструментов.

    **Существующие блоки не двигаются**: инструмент только добавляет ветвь
    (контракт #24 п.6).

    Args:
        src: имя блока-источника или его числовой id — выход, ИЗ которого уже
            идёт линия (`list_blocks` печатает оба).
        dst: имя блока-приёмника или его числовой id.
        out_index: номер выходного порта источника (0-based).
        in_index: номер входного порта приёмника (0-based).
        point_index: номер точки данных родительской линии с нуля (`0` —
            проверенный случай, ≥ 0).
    """
    if point_index < 0:
        raise ToolError(
            f"point_index={point_index} отрицательный: точка данных — с нуля, "
            f"проверенный случай — 0.")
    project = session.ensure_project()
    page = project.get_main_page()
    b1 = resolve_block(page, src)
    b2 = resolve_block(page, dst)
    if b1 is None:
        return missing_block(src)
    if b2 is None:
        return missing_block(dst)
    # Порты проверяются до контура: тело получило бы нулевой порт на
    # несуществующем номере, и диагноз вышел бы ложным («у выхода нет
    # линии»). Тот же порядок, что у `disconnect_wire`.
    try:
        b1.get_out_port(out_index)
    except PortError as exc:
        raise ToolError(
            f"у блока '{src}' нет выходного порта {out_index}: {exc}. "
            f"Состав портов — `get_block_params` или выгрузка; проект не "
            f"изменён.") from exc
    try:
        b2.get_in_port(in_index)
    except PortError as exc:
        raise ToolError(
            f"у блока '{dst}' нет входного порта {in_index}: {exc}. "
            f"Состав портов — `get_block_params` или выгрузка; проект не "
            f"изменён.") from exc
    activate_or_refuse(page, action="ветвь не создана")
    outcome, _restored = run_contour(
        _connect_branch_body(b1.id, out_index, b2.id, in_index, point_index),
        failed="создать ветвление не удалось")
    page_index.invalidate(page)
    refuse_contour_failure(
        outcome, failed="ветвь не создана", unsure="ветвь не подтверждена",
        aborted_hint=("Ветвь могла создаться — проверьте схему (`list_wires`, "
                      "`export_model_text`)."))
    reply = _parse_branch_reply(outcome.lines)
    if reply.kind == "no-parent-wire":
        raise ToolError(
            f"ветвь не создана: из выхода '{src}'[{out_index}] линия не идёт "
            f"(её id — ноль). `connect_branch` — только ветвление к "
            f"существующей линии: для первой связи с этим выходом — "
            f"`connect`. Проект не изменён.")
    if reply.kind == "point-range":
        # Совет по диапазону — по числу точек: при нуле точек «K < 0» было бы
        # невыполнимым советом, противоречащим запрету отрицательного K
        # (находка ревью PR #110).
        advice = ("`point_index=0` (проверенный случай)" if reply.points == 0
                  else f"`point_index=0` (всегда) или `K < {reply.points}`")
        raise ToolError(
            f"ветвь не создана: у линии выхода '{src}'[{out_index}] "
            f"{reply.points} точек данных, а запрошена точка {point_index} — "
            f"среда свернула бы ветвь к первой молча. Допустимо: {advice}. "
            f"Проект не изменён.")
    if reply.kind in ("no-in-port", "no-out-port"):
        which = "входной" if reply.kind == "no-in-port" else "выходной"
        raise ToolError(
            f"ветвь не создана: среда не нашла {which} порт у блока в "
            f"контуре, хотя через COM он читается. Порт мог пересоздаться "
            f"между проверкой и прогоном (пересчёт портов) — повторите "
            f"вызов; если повтор не помогает, сверьте состав портов с "
            f"моделью. Проект не изменён.")
    if reply.kind == "not-created":
        raise ToolError(
            "ветвь не создана: `createwire` вернул ноль. Проверьте, что у "
            "выхода есть линия и приёмник на той же странице; проект не "
            "изменён.")
    if reply.kind != "created":
        raise ToolError(
            "ветвь не подтверждена: тело отработало, но не оставило "
            "распознаваемого ответа — что оно успело сделать, по этому "
            "признаку не определить. Проверьте схему (`list_wires`, "
            "`export_model_text`).")
    src_name = resolved_name(b1, src)
    dst_name = resolved_name(b2, dst)
    session.WIRES.append((Wire(project, reply.wire_id), src_name, out_index,
                          dst_name, in_index))
    notes: List[str] = []
    if reply.node != point_index + 1:
        # Соответствие «узел = K+1» измерено только на K=0: для K>0 среда
        # могла нумеровать иначе — примечание не имеет права утверждать
        # «недостижима» на непроверенном соответствии (находка ревью).
        if point_index == 0:
            notes.append(
                f"ВНИМАНИЕ: среда сообщила узел {reply.node} при K=0 "
                f"(ожидался 1): точка недостижима на этой линии — ветвь "
                f"легла к ближайшей. Проверьте схему (`export_model_text`: "
                f"адрес ветви `src = \"<родитель>:K\"`).")
        else:
            notes.append(
                f"ВНИМАНИЕ: узел {reply.node}, а точке {point_index} по "
                f"замеру K=0 отвечал бы узел {point_index + 1} — "
                f"соответствие для K>0 не измерено. Сверьте адрес ветви "
                f"выгрузкой (`export_model_text`: `src = \"<родитель>:K\"`).")
    if reply.node_count + 1 > MAX_NODE_LINES:
        # Линий в узле = родитель + ветви; нарушение правила владельца —
        # ветвь уже создана, и откатывать её в этом прогоне нельзя (серия
        # «createmodel + removeprimitiv» роняет расчёт — дефект вендора),
        # поэтому честное примечание вместо молчания (живой замер 08.10.2026:
        # три `connect_branch` от одного выхода — четыре линии в узле).
        notes.append(
            f"ВНИМАНИЕ: линий в узле: {reply.node_count + 1} — больше "
            f"{MAX_NODE_LINES} (родитель и ветви). Правило: в одну точку не "
            f"больше {MAX_NODE_LINES} линий; 3 линии могут сойтись «плюсом» "
            f"из 4 лучей — это норма, а не эта ветвь. Повторные подключения "
            f"стройте цепочкой: родителем следующей пусть будет предыдущая "
            f"ветвь (импортом текста, `src = \"<имя ветви>:0\"` — см. "
            f"докстринг). Перечень таких узлов по странице — `audit_routing`.")
    tail = "\n" + "\n".join(notes) if notes else ""
    return (f"Ветвь создана: {src_name}[{out_index}] → {dst_name}[{in_index}] "
            f"(wire={reply.wire_id}; родитель {reply.parent_id}, узел "
            f"{reply.node}).\n"
            f"{describe_outcome(outcome, what='Вердикт')}{tail}")


@mcp.tool(
    title="Удалить блок",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": True,
    },
)
@runtime.com_threaded(mutates_project=True)
def remove_block(block: str, with_wires: bool = False) -> str:
    """Удалить блок со страницы — узкая безопасная форма `removeprimitiv`.

    Удаления в COM API нет; в языке объект убирает `removeprimitiv`, но у
    БЛОКА этот вызов роняет старт расчёта (access violation `mbtylib.dll`).
    Серия проб (04.10.2026; повтор на 2.26.9.29 — 06.10.2026) уточнила
    границу: AV даёт только связка «`createmodel` и удаление в ОДНОМ прогоне
    `initialization`». Этот инструмент удаляет **отдельным прогоном** и
    ничего в нём не создаёт — замер 06.10.2026: блок удалён, расчёт после
    этого идёт.

    **Связи по умолчанию не снимаются.** Если у блока есть подключённые
    линии — отказ с их перечислением: снимите нужные `disconnect_wire`
    (он проверяет концы) или повторите вызов с `with_wires=True` — тогда
    линии уйдут вместе с блоком, одним прогоном. Осторожно: у линии бывают
    другие концы (ветвление) — снятие уносит их все; ответ называет число
    линий страницы до и после.

    **Подтверждение — по среде.** «Удалён» говорится, лишь когда блок
    больше не находится на странице (адресация — как у `connect`: имя или
    числовой id); при `with_wires` — и число линий уменьшилось; иначе
    отказ. После удаления — перерисовка и трассировка (`NormalizeWire`),
    как у `set_block_center`; реестр сессии забывает снятые линии.

    **После серии удалений топология портов может «ослепнуть»** (линия в
    данных жива, а `getportwireid` отдаёт 0): лечится сохранением и
    переоткрытием проекта — наблюдения и порядок действий в
    `disconnect_wire`.

    Args:
        block: имя блока или его числовой id (`list_blocks` печатает оба).
        with_wires: True — снять подключённые к блоку линии вместе с ним.
    """
    project = session.ensure_project()
    page = project.get_main_page()
    target = resolve_block(page, block)
    if target is None:
        return missing_block(block)
    # Имя — из найденного объекта: тот же хелпер, что у `connect` и соседей
    # (находка ревью PR #122 — здесь жила инлайн-копия).
    name = resolved_name(target, block)

    before_ids = _page_wire_ids(page)
    outcome, _restored = run_contour(
        _remove_block_body(target.id, with_wires),
        failed="удалить блок не удалось")
    # Контур мог удалить блок: индекс страницы до прогона уже неверен, а
    # подтверждение удаления ниже читает страницу до конца вызова.
    page_index.invalidate(page)
    if outcome.kind == OUTCOME_ABORTED:
        # Реестр — по факту перечисления: тело могло успеть снять линии до
        # обрыва записи, и записи о них уже мёртвые.
        for wire_id in _vanished_wires(before_ids, _page_wire_ids(page)):
            session.forget_wire(wire_id)
    refuse_contour_failure(
        outcome, failed="блок не удалён", unsure="удаление не подтверждено",
        aborted_hint=("Успело ли удаление выполниться — по этому исходу не "
                      "определить: проверьте схему (`list_blocks`, "
                      "`list_wires`). Прежний скрипт страницы возвращён."),
        section_note=(", блок не удалён (причина по этому признаку не "
                      "определяется)"))
    reply = _parse_remove_reply(outcome.lines)
    if reply.bad_port and reply.kind != "removed":
        # Порт не отдался по индексу — тело ответа об удалении не оставило.
        # Отказ; линии, снятые до места отказа, учитываются перечислением
        # страницы, чтобы реестр не держал мёртвые записи (находка ревью
        # 06.10.2026).
        for wire_id in _vanished_wires(before_ids, _page_wire_ids(page)):
            session.forget_wire(wire_id)
        raise ToolError(
            "удаление не подтверждено: среда не отдала порт блока по "
            "индексу в контуре (общий перебор портов). Порт мог "
            "пересоздаться между проверкой и прогоном — повторите вызов; "
            "если повтор не помогает, сверьте блок со схемой. Блок НЕ "
            "удалён; проверьте, не осталось ли висячих линий.")
    if reply.kind == "busy" and not with_wires:
        listed = ", ".join(str(wire_id) for wire_id in reply.wires)
        shown = f": {listed}" if listed else ""
        raise ToolError(
            f"блок '{name}' (id={target.id}) не удалён: к нему подключены "
            f"линии ({len(reply.wires)}{shown}). Снимите нужные "
            f"`disconnect_wire` или повторите с with_wires=True — тогда линии "
            f"уйдут вместе с блоком. Проект не изменён.")
    if reply.kind != "removed":
        raise ToolError(
            "удаление не подтверждено: тело отработало, но не оставило "
            "ответа — что оно успело сделать, по этому признаку не "
            "определить. Проверьте схему (`list_blocks`, `list_wires`).")
    # «Удалён» — по среде и по ID, а не по исходному токену: у пары
    # «В память»/«Из памяти» имя одно на две половины, и проверка токеном
    # нашла бы вторую — «не подтверждено» после настоящего удаления (находка
    # ревью 06.10.2026). При `with_wires` — ещё и число линий уменьшилось.
    present = _page_has_block_id(page, target.id)
    if present is None:
        raise ToolError(
            "удаление не подтверждено: перечислить блоки страницы не удалось "
            "(сбой чтения через COM) — подтвердить нечем. Проверьте схему "
            "(`list_blocks`).")
    if present:
        raise ToolError(
            f"удаление не подтверждено: блок '{name}' (id={target.id}) "
            f"по-прежнему найден на странице. Повторите вызов, а если повтор "
            f"не помогает — сообщите среду и версию.")
    after_ids = _page_wire_ids(page)
    vanished = _vanished_wires(before_ids, after_ids)
    if (with_wires and reply.wires
            and before_ids is not None and after_ids is not None
            and len(after_ids) >= len(before_ids)):
        raise ToolError(
            f"снятие линий не подтверждено: число линий страницы не "
            f"уменьшилось ({len(before_ids)} → {len(after_ids)}), хотя тело "
            f"сообщило о снятии. Проверьте схему (`list_wires`, "
            f"`export_model_text`).")
    for wire_id in vanished:
        session.forget_wire(wire_id)
    if with_wires:
        for wire_id in reply.wires:
            session.forget_wire(wire_id)
    project.repaint()
    notes: List[str] = []
    if reply.bad_port:
        notes.append(
            "ВНИМАНИЕ: порт блока в контуре не читался — линия этого порта "
            "могла не сняться; проверьте схему.")
    try:
        routes = normalize_page_wires(page)
    except Exception:                                         # noqa: BLE001
        routes = ""
        notes.append("Линии не трассированы: перечислить их не удалось "
                     "(сбой чтения через COM) — проверьте схему.")
    if before_ids is not None and after_ids is not None:
        note = (f"Линий связи на странице: {len(before_ids)} → "
                f"{len(after_ids)}.")
        if len(vanished) > len(reply.wires):
            note += (" Исчезло больше линий, чем снимал инструмент: у линии "
                     "были другие концы (ветвление) — проверьте схему.")
        notes.append(note)
    else:
        notes.append("Число линий страницы прочитать не удалось — сверьтесь "
                     "со схемой (`list_wires`, `export_model_text`).")
    wires_note = (f" вместе с линиями ({len(reply.wires)})"
                  if with_wires and reply.wires else "")
    tail = "\n".join(notes)
    return (f"Блок '{name}' (id={target.id}) удалён{wires_note}.\n"
            f"{describe_outcome(outcome, what='Вердикт')}\n"
            f"{tail}{routes}")


@mcp.tool(title="Список линий", annotations={"readOnlyHint": True})
@runtime.com_threaded
def list_wires() -> str:
    """Перечислить линии связи текущей страницы проекта.

    Единственный способ увидеть связи, которых не создавала эта сессия: проект,
    открытый из файла или собранный в GUI, раньше давал пустой список, потому
    что линии запоминались только при вызове `connect`.

    **Что этот инструмент не умеет:** сказать, какие блоки соединяет линия. В
    COM API нет ни методов для портов связи, ни координат линии (свойство
    `Points` пусто даже после нормализации), поэтому пара «откуда → куда» не
    читается, и инструмент её не выдумывает. Доступны количество линий и их
    идентификаторы — этого хватает, например, чтобы заметить неподключённый
    вход: расчёт с висящим входом молча стоит на месте.

    **Уточнено 2026-09-28 (живой замер, поставка 2.26.6.23):** ограничение — про
    COM; концы линий отдаёт выгрузка текущего контейнера встроенным языком
    (`savemodeltofile`: `type = "wire"`, адреса концов `src = "block:out:N"` и
    `dst = "block:in:N"`, адрес ветви `src = "wireName:K"`). Сам инструмент
    по-прежнему читает только COM и пару «откуда → куда» не выдумывает.
    Подробности — README, «Ограничения», и §10.20 журнала.
    """
    page = session.ensure_project().get_main_page()
    try:
        index = page_index.for_page(page)
    except Exception:                                             # noqa: BLE001
        # Страница без перечисления блоков: прежний прямой путь, чтобы сбой
        # `get_wires` пришёл своим исключением, а не ошибкой скана блоков.
        wires = page.get_wires()
        if not wires:
            return "Линий связи на странице нет"
        wire_ids = [wire.id for wire in wires]
        blocks = len(page.get_blocks())
    else:
        wire_ids = list(index.wire_ids())
        if not wire_ids:
            return "Линий связи на странице нет"
        blocks = len(index)
    return (f"Линий связи: {len(wire_ids)} (блоков на странице: {blocks}). "
            f"Идентификаторы: "
            f"{', '.join(str(wire_id) for wire_id in wire_ids[:20])}"
            + (" …" if len(wire_ids) > 20 else "")
            + "\nКонцы линий (какие блоки соединены) через COM не читаются — "
              "известны только количество и идентификаторы.")
