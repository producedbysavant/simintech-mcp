"""Индекс объектов страницы: один скан на страницу и O(1) поиск.

COM-перечисление страницы (`Page.get_blocks`) стоит примерно `2 + 3B`
вызовов, а прежние `resolve_block`/`block_by_id`/`list_blocks` повторяли его
на каждый поиск и на каждую строку списка. `PageIndex` собирает страницу один
раз, запоминает имена, id и (лениво) классы объектов и обслуживает поиск из
памяти.

Ключ кэша - `(project_id, page_id, generation)`: поколение сессии
(`session.generation`) растёт на успешной правке и смене проекта, поэтому
после мутации индекс пересобирается сам. Явный `invalidate(page)` нужен там,
где мутация выполнена внутри инструмента до возврата из него (например,
`remove_block` перед подтверждением удаления).

Фейковые страницы и блоки в тестах могут не иметь читаемых имени/класса:
чтение каждого поля обёрнуто, сбой не роняет скан и не выдаётся за значение.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from simintech_api import Page as _RealPage

from . import session


def _safe_id(block: Any) -> Optional[int]:
    try:
        value = block.id
    except Exception:                                         # noqa: BLE001
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_name(block: Any) -> Tuple[str, bool, bool]:
    try:
        value = block.get_name()
    except Exception:                                         # noqa: BLE001
        # Фейки без `get_name` (и варианты, где метод отсутствует) могут
        # отдавать имя через общий `get_property("Name")`.
        getter = getattr(block, "get_property", None)
        if not callable(getter):
            return "", False, False
        try:
            value = getter("Name")
        except Exception:                                     # noqa: BLE001
            return "", False, False
        if value is None:
            return "", True, False
        return str(value), True, False
    if value is None:
        return "", True, True
    return str(value), True, True


def _safe_class(block: Any) -> str:
    try:
        value = block.class_name
    except Exception:                                         # noqa: BLE001
        return ""
    if value is None:
        return ""
    return str(value)


class IndexedBlock:
    """Строка индекса: сам блок, его id, имя и ленивый класс."""

    __slots__ = ("_index", "block", "block_id", "name", "name_ok",
                 "name_direct", "_class_name", "_class_read")

    def __init__(self, index: "PageIndex", block: Any,
                 block_id: Optional[int], name: str, name_ok: bool,
                 name_direct: bool = True) -> None:
        self._index = index
        self.block = block
        self.block_id = block_id
        self.name = name
        self.name_ok = name_ok
        #: False, если имя получено запасным `get_property("Name")` или не
        #: прочиталось: `object_names` отличает это от настоящего имени.
        self.name_direct = name_direct
        self._class_name: Optional[str] = None
        self._class_read = False

    @property
    def class_name(self) -> str:
        """Класс блока, прочитанный не более одного раза."""
        if not self._class_read:
            self._class_name = _safe_class(self.block)
            self._class_read = True
        assert self._class_name is not None
        return self._class_name


class PageIndex:
    """Снимок списка блоков одной страницы для O(1) адресации."""

    def __init__(self, page: Any) -> None:
        self.page = page
        # Единственный скан страницы: `get_blocks()` вызывается ровно здесь.
        self._entries: List[IndexedBlock] = []
        self._by_id: Dict[int, Any] = {}
        self._by_name: Dict[str, List[Any]] = {}
        self._entry_by_identity: Dict[int, IndexedBlock] = {}
        self._wires: Tuple[Any, ...] = ()
        self._wires_loaded = False
        for block in page.get_blocks():
            block_id = _safe_id(block)
            name, name_ok, name_direct = _safe_name(block)
            entry = IndexedBlock(self, block, block_id, name, name_ok,
                                 name_direct)
            self._entries.append(entry)
            self._entry_by_identity[id(block)] = entry
            if block_id is not None:
                self._by_id.setdefault(block_id, block)
            if name_ok and name:
                self._by_name.setdefault(name, []).append(block)

    @property
    def entries(self) -> Tuple[IndexedBlock, ...]:
        """Строки индекса в порядке страницы."""
        return tuple(self._entries)

    @property
    def blocks(self) -> List[Any]:
        """Блоки страницы в порядке `Page.get_blocks`."""
        return [entry.block for entry in self._entries]

    def __len__(self) -> int:
        return len(self._entries)

    def by_id(self, block_id: int) -> Optional[Any]:
        """Блок с этим id или None (нечитаемый id в индекс не попал)."""
        return self._by_id.get(block_id)

    def by_name(self, name: str) -> Optional[Any]:
        """Первый блок с таким именем (как прежний `Page.find_block`)."""
        matches = self._by_name.get(name)
        return matches[0] if matches else None

    def named(self, name: str) -> Tuple[Any, ...]:
        """Все блоки с таким именем: у пары памяти имя общее."""
        return tuple(self._by_name.get(name, ()))

    def name_ids(self, name: str) -> Tuple[int, ...]:
        """Числовые id блоков с этим именем (для неоднозначных имён)."""
        result: List[int] = []
        for block in self._by_name.get(name, ()):
            entry = self._entry_by_identity.get(id(block))
            if entry is not None and entry.block_id is not None:
                result.append(entry.block_id)
        return tuple(result)

    def name_classes(self, name: str) -> Tuple[str, ...]:
        """Классы блоков с этим именем (пара памяти различается классом)."""
        result: List[str] = []
        for block in self._by_name.get(name, ()):
            entry = self._entry_by_identity.get(id(block))
            result.append(entry.class_name if entry is not None else "")
        return tuple(result)

    def is_ambiguous(self, name: str) -> bool:
        """Имя носят несколько блоков."""
        return len(self._by_name.get(name, ())) > 1

    def entry_of(self, block: Any) -> Optional[IndexedBlock]:
        """Строка индекса для этого блока или None (блок не из скана)."""
        return self._entry_by_identity.get(id(block))

    def name_of(self, block: Any) -> str:
        entry = self._entry_by_identity.get(id(block))
        return entry.name if entry is not None else _safe_name(block)[0]

    def class_of(self, block: Any) -> str:
        entry = self._entry_by_identity.get(id(block))
        return entry.class_name if entry is not None else _safe_class(block)

    def id_of(self, block: Any) -> Optional[int]:
        entry = self._entry_by_identity.get(id(block))
        return entry.block_id if entry is not None else _safe_id(block)

    def resolve(self, token: str) -> Optional[Any]:
        """Найти блок по имени, затем по числовому id (как `resolve_block`)."""
        token = token.strip()
        found = self.by_name(token)
        if found is not None:
            return found
        if token.isdecimal():
            by_id = self.by_id(int(token))
            if by_id is not None:
                return by_id
        # Подделки страниц в тестах адресуют блок по ключу `find_block`,
        # который может не совпадать с Name блока; живая `Page` сюда не
        # попадает на промахе, чтобы не платить повторным COM-сканом.
        if not isinstance(self.page, _RealPage):
            finder = getattr(self.page, "find_block", None)
            if callable(finder):
                try:
                    found = finder(token)
                except Exception:                             # noqa: BLE001
                    return None
                if found is not None:
                    self._by_name.setdefault(token, [found])
                return found
        return None

    def wire_ids(self) -> Tuple[int, ...]:
        """id линий страницы, перечисленные один раз на поколение."""
        if not self._wires_loaded:
            self._wires = tuple(self.page.get_wires())
            self._wires_loaded = True
        result: List[int] = []
        for wire in self._wires:
            result.append(int(wire.id))
        return tuple(result)


_Key = Tuple[Any, Any, int]
_MAX_CACHED_PAGES = 64


class _CacheEntry:
    __slots__ = ("page", "key", "index")

    def __init__(self, page: Any, key: _Key, index: PageIndex) -> None:
        self.page = page
        self.key = key
        self.index = index


_cache: Dict[int, _CacheEntry] = {}


def _key_of(page: Any) -> _Key:
    project = getattr(page, "project", None)
    project_id = getattr(project, "id", None)
    if project_id is None:
        current = session.current_project()
        project_id = getattr(current, "id", None)
    page_id = getattr(page, "id", None)
    if page_id is None:
        page_id = id(page)
    return (project_id, page_id, session.generation())


def _purge_stale(generation_value: int) -> None:
    stale = [key for key, entry in _cache.items()
             if entry.key[2] != generation_value]
    for key in stale:
        _cache.pop(key, None)


def for_page(page: Any) -> PageIndex:
    """Индекс страницы для текущего поколения (кэш по ключу ревизии)."""
    generation_value = session.generation()
    cache_key = id(page)
    entry = _cache.get(cache_key)
    key = _key_of(page)
    if (entry is not None and entry.page is page
            and entry.key == key):
        return entry.index
    index = PageIndex(page)
    _cache[cache_key] = _CacheEntry(page, key, index)
    _purge_stale(generation_value)
    while len(_cache) > _MAX_CACHED_PAGES:
        oldest = next(iter(_cache))
        _cache.pop(oldest, None)
    return index


def get_page_index(page: Any) -> PageIndex:
    """Синоним `for_page` для внешних вызывающих."""
    return for_page(page)


def invalidate(page: Any = None) -> None:
    """Сбросить индекс страницы (или все индексы при `page=None`).

    Нужен после мутации, выполненной внутри инструмента до возврата из него:
    обвязка поднимет поколение только после успешного ответа, а подтверждение
    удаления читает страницу раньше.
    """
    if page is None:
        _cache.clear()
        return
    entry = _cache.get(id(page))
    if entry is not None and entry.page is page:
        _cache.pop(id(page), None)


def clear() -> None:
    """Полная очистка кэша (тесты и сброс клиента)."""
    _cache.clear()
