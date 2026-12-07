"""Переименование блоков через языковой слой.

`SetBlockProp("Name")` блок не переименовывает: имя остаётся автоматическим,
и это молчаливый no-op. Рабочий путь один: `setpropasstring` в скрипте
страницы. Здесь он завернут в режим метаданных моста
(`run_page_script_init`): тело исполняется на инициализации, расчёт не
запускается, роста модельного времени никто не ждёт.

Пакетное переименование идёт **маленькими скриптами по одному блоку**:
предел длины скрипта страницы не документирован, а скрипт на несколько
килобайт уже наблюдался как «не собрался». Смена через временные имена
защищает от коллизий при перестановке номеров; при сбое инструмент пытается
вернуть прежние имена и сообщает, что именно осталось.
"""

from __future__ import annotations

import uuid
from typing import Dict, List, Optional

from fastmcp.exceptions import ToolError
from simintech_api import Page

from .. import runtime, session
from ..app import mcp
from .block_script import runtime_literal
from .blocks import missing_block, resolve_block
from .page_script import (activate_or_refuse, refuse_contour_failure,
                          require_stopped, run_metadata)


#: Предел блоков за один вызов. Каждый блок: отдельный прогон скрипта
#: страницы с двумя снимками выгрузки; сотня уже занимает COM-поток надолго.
MAX_RENAME_BLOCKS = 100


class _Entry:
    """Одна пара переименования и её временное имя.

    `block_id`: идентичность блока. Имя не годится: у пары «В память»/
    «Из памяти» оно одно на две половины, и поиск по имени вернул бы не тот
    объект.
    """

    __slots__ = ("old", "new", "temp", "block_id")

    def __init__(self, old: str, new: str, temp: str, block_id: int) -> None:
        self.old = old
        self.new = new
        self.temp = temp
        self.block_id = block_id


def _between(lines: List[str], begin: str, end: str) -> Optional[str]:
    """Строки между маркерами тела; `None`: маркеров нет или они непарны."""
    try:
        start = lines.index(begin)
    except ValueError:
        return None
    try:
        stop = lines.index(end, start + 1)
    except ValueError:
        return None
    return "\n".join(lines[start + 1:stop])


def _block_name(page: Page, block_id: int) -> Optional[str]:
    """Текущее имя блока по id; `None`: блок не найден или не читается."""
    for block in page.get_blocks():
        try:
            if int(block.id) == block_id:
                return block.get_name()
        except Exception:                                         # noqa: BLE001
            continue
    return None


def _ids_named(page: Page, name: str) -> set[int]:
    """Все id блоков с таким именем: имена не уникальны у пары памяти."""
    found: set[int] = set()
    for block in page.get_blocks():
        try:
            if block.get_name() == name:
                found.add(int(block.id))
        except Exception:                                         # noqa: BLE001
            continue
    return found


def _rename_once(page: Page, block_id: int, old: str, new: str, *,
                 what: str) -> None:
    """Переименовать один блок по id и проверить имя тем же прогоном.

    Адресация **по id**, а не по `findobjectbyname`: у пары «В память»/
    «Из памяти» имя одно на две половины, и поиск по имени мог переименовать
    не тот блок. Страница активируется до контура: `SetPageScript` пишет в
    текущую, и промах ушёл бы в блок-двойник другой страницы.
    """
    if block_id <= 0:
        raise ToolError(f"{what}: id блока {block_id!r} не положительный.")
    activate_or_refuse(page, action=f"{what}: переименование не выполнено")
    token = "RN" + uuid.uuid4().hex[:12]
    begin = f"{token}_BEGIN"
    end = f"{token}_END"
    body = (
        f"obj = {block_id};\n"
        f'if getpropasstring(obj, "Name") <> {runtime_literal(old)} then\n'
        f'  writelnutf8(fid, "{begin}");\n'
        '  writelnutf8(fid, "STALE");\n'
        f'  writelnutf8(fid, "{end}");\n'
        "else\n"
        f'  setpropasstring(obj, "Name", {runtime_literal(new)});\n'
        f'  writelnutf8(fid, "{begin}");\n'
        '  writelnutf8(fid, getpropasstring(obj, "Name"));\n'
        f'  writelnutf8(fid, "{end}");\n'
        "end;\n"
    )
    outcome, _restored = run_metadata(
        body, failed=f"{what}: переименовать в '{new}' не удалось")
    refuse_contour_failure(
        outcome, failed=f"{what}: имя не изменено",
        unsure=f"{what}: переименование не подтверждено",
        project_note=(f"Проект уже изменён: {what} мог получить имя '{new}'. "
                      "Сверьте имена через `list_blocks`."))
    written = _between(outcome.lines, begin, end)
    if written is not None and written.strip() == "STALE":
        current = _block_name(page, block_id)
        raise ToolError(
            f"{what}: имя изменилось с момента проверки; сейчас "
            f"{current!r}, ожидалось {old!r}. Блок не переименован: "
            "повторите вызов, чтобы адресоваться по актуальному имени.")
    if written is not None and written.strip() == new:
        return
    # Расхождение чтения и записи: тело могло применить имя, а прочитать
    # старое. Проверяем факт по id, а не по строке ответа.
    actual_now = _block_name(page, block_id)
    if actual_now == new:
        return
    actual = written.strip() if written is not None else "нет ответа"
    raise ToolError(
        f"{what}: имя не подтверждено. Запрошено '{new}', после записи в "
        f"блоке {actual!r}; по id {block_id} сейчас "
        f"{actual_now!r}. Сверьте имена через `list_blocks`; если блок "
        "получил новое имя, откат не нужен.")


def _rollback(page: Page, entries: List[_Entry]) -> List[str]:
    """Вернуть прежние имена; вернуть список нерешённых проблем.

    Сначала все блоки уводятся на свежие временные имена (`__rollback_*`),
    потом временные возвращаются в прежние. Два прохода нужны из-за
    перестановок: `a -> b`, `b -> a` после половины правок нельзя вернуть
    одним движением, не задев занятое имя.
    """
    problems: List[str] = []
    staged: List[tuple[_Entry, str]] = []
    for index, entry in enumerate(entries):
        current = _block_name(page, entry.block_id)
        if current is None:
            problems.append(f"id={entry.block_id} ('{entry.old}') не найден")
            continue
        if current == entry.old:
            staged.append((entry, entry.old))
            continue
        fresh = f"__rollback_{uuid.uuid4().hex[:8]}_{index}"
        try:
            _rename_once(page, entry.block_id, current, fresh,
                         what=f"откат '{entry.old}'")
        except ToolError as exc:
            problems.append(f"id={entry.block_id} не уведён в '{fresh}': {exc}")
            continue
        staged.append((entry, fresh))
    for entry, current in staged:
        if current == entry.old:
            continue
        try:
            _rename_once(page, entry.block_id, current, entry.old,
                         what=f"откат '{entry.old}'")
        except ToolError as exc:
            problems.append(
                f"id={entry.block_id} не возвращён в '{entry.old}': {exc}")
    return problems


def _validated_name(new_name: str, old: str) -> str:
    """Имя для записи: непустое, без переводов строк."""
    new = new_name.strip()
    if not new:
        raise ToolError(
            f"новое имя для '{old}' пусто: пустое имя среда не примет.")
    if "\n" in new or "\r" in new:
        raise ToolError(
            f"новое имя для '{old}' содержит перевод строки: имя блока - "
            "одна строка.")
    return new


@mcp.tool(title="Переименовать блок", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def rename_block(block: str, new_name: str) -> str:
    """Переименовать блок по текущему имени или id.

    **Через COM переименования нет.** `SetBlockProp("Name", ...)` проходит без
    ошибки и имя не меняет; единственный рабочий путь - `setpropasstring` в
    скрипте страницы. Инструмент делает это в режиме метаданных: `ProjectStart`
    исполняет `initialization` и сразу останавливает проект, расчёт не
    запускается и роста модельного времени не ждёт.

    **Модельное время сбрасывается.** Проект обязан быть остановлен; если идёт
    расчёт, инструмент откажет до правки. Перед массовой перестановкой имён
    сделайте копию `.prt`.

    Args:
        block: текущее имя блока (как в `list_blocks`) или его числовой id.
        new_name: новое имя; пробелы по краям обрезаются.
    """
    project = session.ensure_project()
    page = project.get_main_page()
    target = resolve_block(page, block)
    if target is None:
        return missing_block(block)
    old = target.get_name()
    new = _validated_name(new_name, old)
    if new == old:
        return f"Блок уже называется '{old}': имя не изменено."
    occupied = _ids_named(page, new) - {int(target.id)}
    if occupied:
        raise ToolError(
            f"имя '{new}' уже занято блоком id={sorted(occupied)[0]}: "
            "переименование в занятое имя отвергается, чтобы не создать "
            "двойника. Сначала освободите имя или выберите другое.")
    require_stopped(project, "rename_block", "Имя")
    _rename_once(page, int(target.id), old, new, what=f"блок '{old}'")
    return (f"Блок '{old}' переименован в '{new}'. "
            "Режим метаданных: расчёт не запускался, модельное время "
            "сброшено.")


@mcp.tool(title="Переименовать блоки", annotations={"readOnlyHint": False})
@runtime.com_threaded(mutates_project=True)
def rename_blocks(mapping: Dict[str, str]) -> str:
    """Переименовать несколько блоков одной картой «старое имя: новое имя».

    Перестановка номеров (`f3 -> f4`, `f4 -> f5`) выполняется через временные
    имена: сначала все блоки уводятся в `__rename_*`, затем получают конечные
    имена. Это исключает коллизии. Атомарности у среды нет: при сбое
    инструмент пытается вернуть прежние имена и сообщает, что осталось.

    Каждый блок меняется отдельным маленьким скриптом: предел длины скрипта
    страницы не документирован, а скрипт на несколько килобайт уже наблюдался
    как «не собрался». Поэтому вызов состоит из 2N прогонов моста и на
    31 блоке заметно дороже одиночного. Перед вызовом сделайте копию `.prt`.

    Args:
        mapping: словарь `{текущее_имя: новое_имя}`. Старые имена ищутся на
            главной странице по имени или id.
    """
    if not mapping:
        raise ToolError("mapping пуст: нечего переименовывать.")
    if len(mapping) > MAX_RENAME_BLOCKS:
        raise ToolError(
            f"mapping: {len(mapping)} пар больше предела {MAX_RENAME_BLOCKS} "
            "за вызов. Каждая пара - отдельный прогон скрипта страницы; "
            "разбейте работу на части и сверяйте имена после каждой.")
    project = session.ensure_project()
    page = project.get_main_page()
    entries: List[_Entry] = []
    missing: List[str] = []
    old_ids: Dict[int, str] = {}
    for key, new_name in mapping.items():
        target = resolve_block(page, key)
        if target is None:
            missing.append(key)
            continue
        block_id = int(target.id)
        old = target.get_name()
        if block_id in old_ids:
            raise ToolError(
                f"ключи '{old_ids[block_id]}' и '{key}' указывают на один "
                f"блок id={block_id}: карта неоднозначна.")
        old_ids[block_id] = old
        new = _validated_name(new_name, old)
        if new == old:
            continue
        temp = f"__rename_{uuid.uuid4().hex[:8]}_{len(entries)}"
        entries.append(_Entry(old, new, temp, block_id))
    if missing:
        raise ToolError(
            "блоки не найдены на главной странице: " + ", ".join(missing)
            + ". Имена сверьте через `list_blocks`; работа не начата.")
    if not entries:
        return "Все имена уже совпадают: переименовывать нечего."
    # Новые имена уникальны и не заняты блоками вне карты.
    seen: Dict[str, str] = {}
    for entry in entries:
        if entry.new in seen:
            raise ToolError(
                f"новое имя '{entry.new}' назначено двум блокам "
                f"('{seen[entry.new]}' и '{entry.old}'): карта неоднозначна.")
        seen[entry.new] = entry.old
        outside = _ids_named(page, entry.new) - set(old_ids)
        if outside:
            raise ToolError(
                f"новое имя '{entry.new}' уже занято блоком "
                f"id={sorted(outside)[0]}, которого нет в карте: освободите "
                "имя или включите его в переименование.")
        if _ids_named(page, entry.temp):
            raise ToolError(
                f"временное имя '{entry.temp}' уже занято: повторите вызов.")
    require_stopped(project, "rename_blocks", "Имена")
    try:
        for entry in entries:
            _rename_once(page, entry.block_id, entry.old, entry.temp,
                         what=f"блок '{entry.old}' (шаг 1)")
        for entry in entries:
            _rename_once(page, entry.block_id, entry.temp, entry.new,
                         what=f"блок '{entry.old}' (шаг 2)")
    except ToolError as exc:
        problems = _rollback(page, entries)
        state = ("Откат выполнен: прежние имена восстановлены."
                 if not problems else
                 "Откат неполон: " + "; ".join(problems))
        raise ToolError(
            f"Переименование не завершено: {exc} {state} Сверьте имена через "
            "`list_blocks`; перед повтором восстановите `.prt` из копии, если "
            "состояние расходится.") from exc
    shown = ", ".join(f"{entry.old} -> {entry.new}" for entry in entries[:20])
    more = (f" и ещё {len(entries) - 20}" if len(entries) > 20 else "")
    return (f"Переименовано {len(entries)} блок(ов): {shown}{more}. "
            "Режим метаданных: расчёт не запускался, модельное время "
            "сброшено.")
