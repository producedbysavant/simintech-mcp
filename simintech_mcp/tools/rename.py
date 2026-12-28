"""Переименование блоков через языковой слой.

`SetBlockProp("Name")` блок не переименовывает: имя остаётся автоматическим,
и это молчаливый no-op. Рабочий путь один: `setpropasstring` в скрипте
страницы. Здесь он завернут в режим метаданных моста
(`run_page_script_init`): тело исполняется на инициализации, расчёт не
запускается, роста модельного времени никто не ждёт.

Пакетное переименование идёт пачками `contour_plan.run_batch`: все блоки
сначала уводятся во временные имена, затем получают конечные. Пачки режутся
по бюджету длины скрипта страницы; каждая операция подтверждается readback
именем до и после записи. При сбое инструмент возвращает прежние имена
(тоже пачками) и сообщает, что именно осталось.
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from fastmcp.exceptions import ToolError
from simintech_api import Page

from .. import page_index, runtime, session
from ..app import mcp
from ..contour_plan import (
    BatchResult,
    ContourPlanError,
    OpResult,
    Rename,
    run_batch,
    staged_rename_ops,
)
from ..page_index import PageIndex
from .blocks import missing_block
from .page_script import activate_or_refuse, require_stopped


#: Предел блоков за один вызов. Каждый блок: операция в пачке контура и
#: readback имени; сотня уже занимает COM-поток надолго.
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


def _fresh_index(page: Page) -> PageIndex:
    """Свежий индекс страницы после правки имен.

    Поколение сессии растёт только после возврата инструмента, поэтому
    post-mutation чтение не доверяет общему кэшу и строится заново.
    """
    page_index.invalidate(page)
    return page_index.for_page(page)


def _block_name(page: Page, block_id: int, *,
                index: Optional[PageIndex] = None) -> Optional[str]:
    """Текущее имя блока по id; `None`: блок не найден или не читается."""
    try:
        idx = index if index is not None else _fresh_index(page)
    except Exception:                                             # noqa: BLE001
        return None
    block = idx.by_id(block_id)
    if block is None:
        return None
    entry = idx.entry_of(block)
    if entry is not None and not entry.name_ok:
        return None
    return idx.name_of(block)


def _occupied_names(index: PageIndex) -> Dict[str, set[int]]:
    """Занятость имён одним проходом по индексу: имя -> id блоков."""
    occupied: Dict[str, set[int]] = {}
    for entry in index.entries:
        if entry.name_ok and entry.name and entry.block_id is not None:
            occupied.setdefault(entry.name, set()).add(entry.block_id)
    return occupied


def _failure_text(result: BatchResult) -> str:
    """Первый сбой пакета человеческим текстом."""
    if result.error:
        return result.error
    for item in result.failed:
        op = item.op
        if isinstance(op, Rename):
            subject = f"блок id={op.block_id} ('{op.old}' -> '{op.new}')"
        else:
            subject = f"операция {item.index}"
        detail = item.detail or item.status
        return f"{subject}: {detail}"
    return "исход не подтверждён"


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
    result = run_batch(
        [Rename(block_id, old, new)],
        failed=f"{what}: переименовать в '{new}' не удалось",
        unsure=f"{what}: переименование не подтверждено",
        project_note=(f"Проект уже изменён: {what} мог получить имя '{new}'. "
                      "Сверьте имена через `list_blocks`."),
        token_label=what, what="Имя")
    if not result.results:
        if result.error:
            raise ToolError(result.error)
        raise ToolError(
            f"{what}: имя не подтверждено: исход контура без ответа. "
            "Сверьте имена через `list_blocks`.")
    item = result.results[0]
    if item.status == "stale":
        current = _block_name(page, block_id)
        raise ToolError(
            f"{what}: имя изменилось с момента проверки; сейчас "
            f"{current!r}, ожидалось {old!r}. Блок не переименован: "
            "повторите вызов, чтобы адресоваться по актуальному имени.")
    if item.status == "ok":
        return
    if result.error and item.status == "not-run":
        raise ToolError(result.error)
    # Расхождение чтения и записи: тело могло применить имя, а прочитать
    # старое. Проверяем факт по id, а не по строке ответа.
    actual_now = _block_name(page, block_id)
    if actual_now == new:
        return
    actual = item.after if item.after is not None else "нет ответа"
    raise ToolError(
        f"{what}: имя не подтверждено. Запрошено '{new}', после записи в "
        f"блоке {actual!r}; по id {block_id} сейчас "
        f"{actual_now!r}. Сверьте имена через `list_blocks`; если блок "
        "получил новое имя, откат не нужен.")


def _rollback_batch(ops: List[Rename], *,
                    project: Any = None) -> tuple[List[OpResult], str]:
    """Выполнить пачку отката; вернуть результаты и текст отказа контура."""
    if not ops:
        return [], ""
    try:
        result = run_batch(
            ops, project=project, stop_on_error=False,
            token_label="rename_rollback", what="Откат имён",
            failed="откат имён контуром не выполнен",
            unsure="откат имён не подтверждён",
            project_note=("Проект мог остаться с временными именами; "
                          "сверьте имена через `list_blocks`."))
    except ToolError as exc:
        return [], str(exc)
    if result.error:
        return list(result.results), result.error
    return list(result.results), ""


def _rollback(page: Page, entries: List[_Entry], *,
              project: Any = None) -> List[str]:
    """Вернуть прежние имена; вернуть список нерешённых проблем.

    Сначала все блоки уводятся на свежие временные имена (`__rollback_*`),
    потом временные возвращаются в прежние. Два прохода нужны из-за
    перестановок: `a -> b`, `b -> a` после половины правок нельзя вернуть
    одним движением, не задев занятое имя. Оба прохода идут пачками контура,
    а не отдельным прогоном на блок.
    """
    problems: List[str] = []
    staged: List[List[Any]] = []
    first_ops: List[Rename] = []
    first_entries: List[_Entry] = []
    page_idx = _fresh_index(page)
    try:
        for index, entry in enumerate(entries):
            current = _block_name(page, entry.block_id, index=page_idx)
            if current is None:
                problems.append(
                    f"id={entry.block_id} ('{entry.old}') не найден")
                continue
            if current == entry.old:
                staged.append([entry, entry.old, False])
                continue
            fresh = f"__rollback_{uuid.uuid4().hex[:8]}_{index}"
            first_ops.append(Rename(entry.block_id, current, fresh))
            first_entries.append(entry)
            staged.append([entry, fresh, True])
        if first_ops:
            results, contour_error = _rollback_batch(first_ops,
                                                     project=project)
            by_index = {item.index: item for item in results}
            for position, entry in enumerate(first_entries):
                item = by_index.get(position)
                if item is None or not item.ok:
                    reason = (item.detail or item.status) if item is not None \
                        else (contour_error or "нет ответа контура")
                    problems.append(
                        f"id={entry.block_id} не уведён во временное имя: "
                        f"{reason}")
                    for entry_stage in staged:
                        if entry_stage[0] is entry:
                            entry_stage[2] = False
                            break
        second_ops: List[Rename] = []
        second_entries: List[_Entry] = []
        for entry, current_name, moved in staged:
            if not moved or current_name == entry.old:
                continue
            second_ops.append(Rename(entry.block_id, current_name,
                                     entry.old))
            second_entries.append(entry)
        if second_ops:
            results, contour_error = _rollback_batch(second_ops,
                                                     project=project)
            by_index = {item.index: item for item in results}
            for position, entry in enumerate(second_entries):
                item = by_index.get(position)
                if item is None or not item.ok:
                    reason = (item.detail or item.status) if item is not None \
                        else (contour_error or "нет ответа контура")
                    problems.append(
                        f"id={entry.block_id} не возвращён в '{entry.old}': "
                        f"{reason}")
    finally:
        page_index.invalidate(page)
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
    page_idx = page_index.for_page(page)
    target = page_idx.resolve(block)
    if target is None:
        return missing_block(block)
    old = page_idx.name_of(target)
    new = _validated_name(new_name, old)
    if new == old:
        return f"Блок уже называется '{old}': имя не изменено."
    target_id = page_idx.id_of(target)
    if target_id is None:
        target_id = int(target.id)
    occupied = set(page_idx.name_ids(new)) - {target_id}
    if occupied:
        raise ToolError(
            f"имя '{new}' уже занято блоком id={sorted(occupied)[0]}: "
            "переименование в занятое имя отвергается, чтобы не создать "
            "двойника. Сначала освободите имя или выберите другое.")
    require_stopped(project, "rename_block", "Имя")
    _rename_once(page, target_id, old, new, what=f"блок '{old}'")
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
    инструмент пытается вернуть прежние имена (пачками контура) и сообщает,
    что осталось.

    Операции идут пачками в одном или нескольких прогонах `run_batch`: длина
    скрипта страницы ограничена (около 5 КБ), поэтому пачки режутся по
    бюджету, а не по одному блоку. Каждая запись подтверждается readback
    имени до и после. Перед вызовом сделайте копию `.prt`.

    Args:
        mapping: словарь `{текущее_имя: новое_имя}`. Старые имена ищутся на
            главной странице по имени или id.
    """
    if not mapping:
        raise ToolError("mapping пуст: нечего переименовывать.")
    if len(mapping) > MAX_RENAME_BLOCKS:
        raise ToolError(
            f"mapping: {len(mapping)} пар больше предела {MAX_RENAME_BLOCKS} "
            "за вызов. Разбейте работу на части и сверяйте имена после "
            "каждой.")
    project = session.ensure_project()
    page = project.get_main_page()
    page_idx = page_index.for_page(page)
    entries: List[_Entry] = []
    missing: List[str] = []
    old_ids: Dict[int, str] = {}
    for key, new_name in mapping.items():
        target = page_idx.resolve(key)
        if target is None:
            missing.append(key)
            continue
        block_id = page_idx.id_of(target)
        if block_id is None:
            block_id = int(target.id)
        old = page_idx.name_of(target)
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
    # Новые имена уникальны и не заняты блоками вне карты. Занятость
    # собирается по индексу один раз, а не сканом страницы на каждое имя.
    occupied = _occupied_names(page_idx)
    seen: Dict[str, str] = {}
    for entry in entries:
        if entry.new in seen:
            raise ToolError(
                f"новое имя '{entry.new}' назначено двум блокам "
                f"('{seen[entry.new]}' и '{entry.old}'): карта неоднозначна.")
        seen[entry.new] = entry.old
        outside = occupied.get(entry.new, set()) - set(old_ids)
        if outside:
            raise ToolError(
                f"новое имя '{entry.new}' уже занято блоком "
                f"id={sorted(outside)[0]}, которого нет в карте: освободите "
                "имя или включите его в переименование.")
        if occupied.get(entry.temp):
            raise ToolError(
                f"временное имя '{entry.temp}' уже занято: повторите вызов.")
    try:
        ops = staged_rename_ops(
            [(entry.block_id, entry.old, entry.new) for entry in entries],
            [entry.temp for entry in entries])
        result = run_batch(
            ops, project=project, token_label="rename_blocks", what="Имена",
            failed="переименовать блоки не удалось",
            unsure="переименование блоков не подтверждено",
            project_note=("Проект уже изменён: часть блоков могла получить "
                          "новые или временные имена; выполняется откат."))
    except ContourPlanError as exc:
        raise ToolError(f"имена не изменены: {exc}") from exc
    except ToolError as exc:
        failure = str(exc)
    else:
        if result.ok:
            shown = ", ".join(
                f"{entry.old} -> {entry.new}" for entry in entries[:20])
            more = (f" и ещё {len(entries) - 20}"
                    if len(entries) > 20 else "")
            return (f"Переименовано {len(entries)} блок(ов): {shown}{more}. "
                    "Режим метаданных: расчёт не запускался, модельное время "
                    "сброшено.")
        failure = _failure_text(result)
    problems = _rollback(page, entries, project=project)
    state = ("Откат выполнен: прежние имена восстановлены."
             if not problems else
             "Откат неполон: " + "; ".join(problems))
    raise ToolError(
        f"Переименование не завершено: {failure} {state} Сверьте имена через "
        "`list_blocks`; перед повтором восстановите `.prt` из копии, если "
        "состояние расходится.")
