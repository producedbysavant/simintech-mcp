"""Снимок проекта `.xprt` для read-only чтений без COM-перебора.

Источник снимка - один `SaveProjectXML` живого проекта (или готовый файл
`.xprt`). Разбор идёт через `simintech_api.model_ir.parse_xprt_file`:
потоково, лениво (файл разбирается при первом обращении к данным) и с
кэшем по ревизии (`session.generation` для живого проекта) или отпечатку
файла `(mtime_ns, size)` для файла на диске.

Паритет свойств с COM (`GetBlockPropAsString` / `Block.get_properties`):

* обычные скалярные свойства из `custom_props` `.xprt` (значение с
  бэктиками и кодами `#NN` раскодировано) совпадают со строкой COM;
  `Name` берётся из `<name>` объекта;
* отсутствие свойства в `.xprt` означает отсутствие ключа в результате
  (`Block.get_properties` тоже пропускает нечитаемое свойство), а
  присутствующая пустая запись даёт `""` - эти состояния не смешиваются;
* `visual_props` Model IR сохраняет только для `KEEP_VISUAL_PROPS`; если
  запрошенное свойство каталога не найдено в IR и в файле были отброшенные
  `visual_props`, снимок при необходимости делает один ленивый потоковый
  проход по главной странице и берёт значение оттуда;
* усечённое значение (длиннее предела IR) и структурированное значение без
  скалярной записи не подменяются молча: `SnapshotParityError` с признаком
  `com_fallback = True` прямо говорит, что нужен COM-путь.

Скрипты (блоков и страницы) не входят в Model IR как текст, поэтому для них
есть отдельный ленивый потоковый проход по главной странице; скрипты
вложенных страниц снимком не извлекаются и дают явный отказ.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from defusedxml import ElementTree as ET
from fastmcp.exceptions import ToolError
from simintech_api.catalog import (BlockCatalog, clean_value, decode_xprt,
                                   decode_xprt_value, leftover_of,
                                   load_default_catalog)
from simintech_api.model_ir import (Container, ContainerKind, Decoration,
                                    Limits, ModelIR, ModelIRLimitError,
                                    ModelObject, ModelPort, ModelWire,
                                    Property, WireKind, XprtParseError,
                                    parse_xprt_file)

from . import session

#: Слоты-скрипты в свойствах объекта (как в разборе Model IR).
SCRIPT_SLOTS = frozenset({
    "Script", "OnInitScript", "OnRunScript", "OnDestroyScript",
})

#: Классы-подписи, которые видит `list_annotations`.
LABEL_CLASSES = frozenset({
    "TextLabel", "constLabel", "RotatedText", "Комментарий",
})

_TAG_RE = re.compile(r"^(?P<base>[A-Za-z_]+?)(?:_\d+)?$")


class SnapshotError(ToolError):
    """Ошибка снимка с явной причиной."""


class SnapshotFileNotFoundError(SnapshotError):
    """Файл снимка отсутствует или не является файлом."""


class SnapshotParseError(SnapshotError):
    """Снимок не разобран как корректный `.xprt`."""


class SnapshotBlockNotFoundError(SnapshotError):
    """Запрошенного блока нет на странице снимка."""


class SnapshotAmbiguousBlockError(SnapshotError):
    """Имя носят несколько блоков страницы."""


class SnapshotUnsupportedError(SnapshotError):
    """Запрос не поддерживается снимком без COM."""


class SnapshotParityError(SnapshotError):
    """Значение не представимо снимком; нужен COM fallback."""

    #: Явный признак: вызывающий обязан решить, идти ли в COM.
    com_fallback = True


@dataclass(frozen=True, slots=True)
class BlockGeometry:
    """Геометрия блока из снимка: точки, размеры, угол."""

    points: Tuple[Tuple[float, float], ...]
    width: Optional[float]
    height: Optional[float]
    angle: Optional[float]

    @property
    def center(self) -> Optional[Tuple[float, float]]:
        """Первая точка `Points` - центр блока (как в живом замере)."""
        return self.points[0] if self.points else None


@dataclass(frozen=True, slots=True)
class _MainScan:
    """Ленивый проход по главной странице: скрипты и сырые свойства."""

    page_script_present: bool
    page_script_raw: str
    scripts_raw: Dict[str, str]
    props: Dict[str, Dict[str, str]]


def _base_tag(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        tag = tag.rsplit("}", 1)[-1]
    match = _TAG_RE.match(tag.lower())
    return match.group("base") if match else tag.lower()


def _decode_prop_text(raw: str) -> str:
    try:
        decoded = decode_xprt_value(raw)
    except Exception:                                         # noqa: BLE001
        return clean_value(raw)
    if decoded == "" and raw.strip() not in ("", "``", "''"):
        return clean_value(raw)
    return decoded


def _value_text(value_elem: Optional[Any]) -> str:
    """Значение `<value>` как его отдаёт COM-строка свойства."""
    if value_elem is None:
        return ""
    children = [child for child in value_elem
                if isinstance(child.tag, str)]
    by_tag = {_base_tag(child.tag): child for child in children}
    if "index" in by_tag or "items" in by_tag:
        index_elem = by_tag.get("index")
        value = (clean_value("".join(index_elem.itertext()))
                 if index_elem is not None else "")
        items_elem = by_tag.get("items")
        if not value and items_elem is not None:
            value = clean_value("".join(items_elem.itertext()))
        return value
    if children:
        return ""
    return _decode_prop_text(value_elem.text or "")


def _raw_value_text(value_elem: Optional[Any]) -> str:
    """Сырое значение записи скрипта без раскодирования."""
    if value_elem is None:
        return ""
    return "".join(value_elem.itertext())


def _decode_script(raw: str, where: str) -> str:
    leftover = leftover_of(raw)
    if leftover:
        raise SnapshotParseError(
            f"значение скрипта ({where}) разобрано не полностью "
            f"(остаток {leftover[:48]!r}): форма записи не та, что измерена.")
    try:
        return decode_xprt_value(raw)
    except Exception as exc:                                   # noqa: BLE001
        raise SnapshotParseError(
            f"значение скрипта ({where}) не раскодировано: {exc}") from exc


def _collect_object_scripts_and_props(
        elem: Any,
        scripts: Dict[str, str],
        props: Dict[str, Dict[str, str]]) -> None:
    name = ""
    script_raw: Optional[str] = None
    obj_props: Dict[str, str] = {}
    for child in elem:
        tag = _base_tag(child.tag)
        if tag == "name":
            if not name:
                name = clean_value("".join(child.itertext()))
            continue
        if tag in ("custom_props", "custom_params", "visual_props"):
            for data in child:
                if _base_tag(data.tag) != "data":
                    continue
                data_name = ""
                value_elem = None
                data_script = ""
                for item in data:
                    item_tag = _base_tag(item.tag)
                    if item_tag == "name":
                        data_name = clean_value("".join(item.itertext()))
                    elif item_tag == "value":
                        value_elem = item
                    elif item_tag == "script":
                        data_script = "".join(item.itertext())
                if not data_name:
                    continue
                if data_name in SCRIPT_SLOTS:
                    if data_name == "Script" and script_raw is None:
                        raw_script = _raw_value_text(value_elem)
                        if not raw_script:
                            raw_script = data_script
                        script_raw = raw_script
                    continue
                obj_props.setdefault(data_name, _value_text(value_elem))
            continue
        if tag == "script" and script_raw is None:
            script_raw = "".join(child.itertext())
    if not name:
        return
    if script_raw is not None:
        scripts.setdefault(name, script_raw)
    obj_props["Name"] = name
    props.setdefault(name, obj_props)


def _scan_main_page(path: Path) -> _MainScan:
    """Один потоковый проход по главной странице: скрипты и свойства."""
    page_script_present = False
    page_script_raw = ""
    scripts: Dict[str, str] = {}
    props: Dict[str, Dict[str, str]] = {}
    stack: List[str] = []
    main_depth: Optional[int] = None
    seen_main = False
    try:
        with path.open("rb") as handle:
            for event, elem in ET.iterparse(handle, events=("start", "end")):
                tag = _base_tag(elem.tag)
                if event == "start":
                    stack.append(tag)
                    if (not seen_main and tag == "page"
                            and "object" not in stack[:-1]
                            and "blockimage" not in stack[:-1]):
                        seen_main = True
                        main_depth = len(stack)
                    continue
                depth = len(stack)
                if main_depth is not None and depth == main_depth \
                        and tag == "page":
                    stack.pop()
                    break
                if main_depth is not None:
                    if depth == main_depth + 1:
                        if tag == "script":
                            page_script_present = True
                            page_script_raw = "".join(elem.itertext())
                        elif tag == "object":
                            _collect_object_scripts_and_props(
                                elem, scripts, props)
                            elem.clear()
                    elif depth > main_depth + 1 and tag == "page":
                        elem.clear()
                stack.pop()
    except (ET.ParseError, OSError) as exc:
        raise SnapshotParseError(
            f"снимок {path.name} не разобран как XML: {exc}") from exc
    return _MainScan(
        page_script_present=page_script_present,
        page_script_raw=page_script_raw,
        scripts_raw=scripts,
        props=props,
    )


class ProjectSnapshot:
    """Ленивый снимок проекта: страницы, блоки, свойства, геометрия, связи."""

    def __init__(self, path: Path, *, limits: Optional[Limits] = None,
                 owned_dir: Optional[Path] = None,
                 source_name: str = "") -> None:
        self._path = Path(path)
        self._limits = limits
        self._owned_dir = owned_dir
        self._closed = False
        self._source_name = source_name or self._path.name
        self._model: Optional[ModelIR] = None
        self._objects_by_id: Optional[Dict[str, ModelObject]] = None
        self._objects_by_container: Optional[
            Dict[str, Tuple[ModelObject, ...]]] = None
        self._wires_by_id: Optional[Dict[str, ModelWire]] = None
        self._wires_by_container: Optional[
            Dict[str, Tuple[ModelWire, ...]]] = None
        self._decorations_by_container: Optional[
            Dict[str, Tuple[Decoration, ...]]] = None
        self._main_scan: Optional[_MainScan] = None
        self._raw_props_loaded = False
        self._raw_props_map: Dict[str, Dict[str, str]] = {}

    @classmethod
    def from_path(cls, path: str | Path, *,
                  limits: Optional[Limits] = None) -> "ProjectSnapshot":
        """Снимок готового файла `.xprt`; отсутствие файла - явный отказ."""
        target = Path(path)
        if not target.exists():
            raise SnapshotFileNotFoundError(
                f"файл снимка не найден: {target}")
        if not target.is_file():
            raise SnapshotFileNotFoundError(
                f"путь снимка не является файлом: {target}")
        return cls(target, limits=limits)

    @classmethod
    def from_project(cls, project: Any, *,
                     limits: Optional[Limits] = None) -> "ProjectSnapshot":
        """Снять проект одним `SaveProjectXML` во временный `.xprt`.

        Перед выгрузкой форма проекта показывается (`FormShow`): на скрытой
        форме mmain.exe 2.26.9.29 может зависнуть или упасть с 0xc0000005 на
        `SaveProjectXML`, оставив нулевой файл. Для фейков без `show_form`
        шаг пропускается.
        """
        saver = getattr(project, "save_xml", None)
        if not callable(saver):
            raise SnapshotError(
                "у проекта нет SaveProjectXML: снимок по нему недоступен")
        root = Path(tempfile.mkdtemp(prefix="simintech-snapshot-"))
        path = root / "project.xprt"
        try:
            session.show_form_for_snapshot(project)
            saver(str(path))
            if not path.is_file():
                raise SnapshotError(
                    f"выгрузка проекта не создана: SaveProjectXML сообщил об "
                    f"успехе, но файла {path.name} нет. Снимок - путь чтения "
                    f"без запуска расчёта, и продолжать без него нельзя.")
        except Exception:
            shutil.rmtree(root, ignore_errors=True)
            raise
        return cls(path, limits=limits, owned_dir=root)

    @property
    def path(self) -> Path:
        """Путь файла `.xprt`, из которого читается снимок."""
        return self._path

    def xml_text(self) -> str:
        """Текст `.xprt` снимка, декодированный кодеком выгрузки.

        Файл читается с диска при каждом обращении: выгрузка бывает большой,
        и держать её строкой в памяти незачем. Закрытый снимок и пропавший
        файл - явный отказ, а не пустой текст.
        """
        if self._closed:
            raise SnapshotError("снимок закрыт")
        if not self._path.is_file():
            raise SnapshotFileNotFoundError(
                f"файл снимка не найден: {self._path}")
        try:
            raw = self._path.read_bytes()
        except OSError as exc:
            raise SnapshotFileNotFoundError(
                f"файл снимка не найден: {self._path}") from exc
        try:
            return decode_xprt(raw)
        except Exception as exc:                              # noqa: BLE001
            raise SnapshotParseError(
                f"снимок {self._source_name} не декодирован как .xprt: "
                f"{exc}") from exc

    def close(self) -> None:
        """Освободить временный файл живого снимка (файловый не трогается)."""
        if self._closed:
            return
        self._closed = True
        if self._owned_dir is not None:
            shutil.rmtree(self._owned_dir, ignore_errors=True)

    def __del__(self) -> None:                                # pragma: no cover
        try:
            self.close()
        except Exception:                                     # noqa: BLE001
            pass

    def _ensure_model(self) -> ModelIR:
        if self._model is not None:
            return self._model
        if self._closed:
            raise SnapshotError("снимок закрыт")
        if not self._path.is_file():
            raise SnapshotFileNotFoundError(
                f"файл снимка не найден: {self._path}")
        try:
            self._model = parse_xprt_file(self._path, limits=self._limits)
        except ModelIRLimitError as exc:
            raise SnapshotParseError(
                f"снимок {self._source_name} превысил предел разбора: "
                f"{exc}") from exc
        except XprtParseError as exc:
            raise SnapshotParseError(
                f"снимок {self._source_name} не разобран как .xprt: "
                f"{exc}") from exc
        except SnapshotError:
            raise
        except Exception as exc:                              # noqa: BLE001
            raise SnapshotParseError(
                f"снимок {self._source_name} не разобран "
                f"({type(exc).__name__}: {exc})") from exc
        return self._model

    def _build_indexes(self) -> None:
        if self._objects_by_id is not None:
            return
        model = self._ensure_model()
        by_id = {item.id: item for item in model.objects}
        by_container: Dict[str, Tuple[ModelObject, ...]] = {}
        wire_by_id = {item.id: item for item in model.wires}
        wires_by_container: Dict[str, Tuple[ModelWire, ...]] = {}
        deco: Dict[str, List[Decoration]] = {}
        for item in model.decorations:
            deco.setdefault(item.container_id, []).append(item)
        for container in model.containers:
            by_container[container.id] = tuple(
                by_id[item_id] for item_id in container.object_ids
                if item_id in by_id)
            wires_by_container[container.id] = tuple(
                wire_by_id[item_id] for item_id in container.wire_ids
                if item_id in wire_by_id)
        self._objects_by_id = by_id
        self._objects_by_container = by_container
        self._wires_by_id = wire_by_id
        self._wires_by_container = wires_by_container
        self._decorations_by_container = {
            key: tuple(sorted(items, key=lambda item: item.order))
            for key, items in deco.items()
        }

    # ─── Страницы и блоки ──────────────────────────────────────────

    def model(self) -> ModelIR:
        """Разобранный Model IR снимка (лениво, при первом обращении)."""
        return self._ensure_model()

    def raw_props(self) -> Dict[str, Dict[str, str]]:
        """Сырые свойства главной страницы из ленивого прохода по XML."""
        return self._raw_props()

    def pages(self) -> Tuple[Container, ...]:
        """Все страницы снимка (главная и субмодели)."""
        return self._ensure_model().containers

    def main_page(self) -> Container:
        """Главная страница модели."""
        containers = self.pages()
        for container in containers:
            if container.kind is ContainerKind.PROJECT:
                return container
        for container in containers:
            if container.address == "main":
                return container
        raise SnapshotError("в снимке нет главной страницы <page>")

    def page(self, ref: str = "main") -> Container:
        """Страница по адресу (`main`, `main/Sub`) или уникальному имени."""
        if not ref or ref == "main":
            return self.main_page()
        matches = [item for item in self.pages()
                   if item.address == ref or item.name == ref]
        if not matches:
            raise SnapshotError(f"страница '{ref}' не найдена в снимке")
        unique = {item.id: item for item in matches}
        if len(unique) > 1:
            raise SnapshotAmbiguousBlockError(
                f"имя страницы '{ref}' неоднозначно: "
                + ", ".join(sorted(item.address for item in unique.values())))
        return matches[0]

    def blocks(self, page: str = "main") -> Tuple[ModelObject, ...]:
        """Блоки страницы в порядке страницы."""
        self._build_indexes()
        container = self.page(page)
        assert self._objects_by_container is not None
        return self._objects_by_container.get(container.id, ())

    def blocks_named(self, name: str,
                     page: str = "main") -> Tuple[ModelObject, ...]:
        """Все блоки страницы с этим именем (пара памяти даёт два)."""
        return tuple(item for item in self.blocks(page)
                     if item.name == name)

    def find_block(self, name: str,
                   page: str = "main") -> Optional[ModelObject]:
        """Первый блок с именем (как прежний `Page.find_block`)."""
        for item in self.blocks(page):
            if item.name == name:
                return item
        return None

    def block(self, name: str, page: str = "main") -> ModelObject:
        """Блок по имени; отсутствие и неоднозначность - явные отказы."""
        matches = self.blocks_named(name, page)
        if not matches:
            raise SnapshotBlockNotFoundError(
                f"блок '{name}' не найден на странице '{page}'")
        if len(matches) > 1 and len({item.id for item in matches}) > 1:
            raise SnapshotAmbiguousBlockError(
                f"имя '{name}' носят несколько блоков: "
                + ", ".join(item.class_name or item.id for item in matches))
        for item in matches:
            return item
        raise SnapshotBlockNotFoundError(
            f"блок '{name}' не найден на странице '{page}'")

    # ─── Свойства, геометрия, порты ────────────────────────────────

    def properties(self, block_name: str,
                   page: str = "main") -> Dict[str, str]:
        """Все свойства блока из IR (custom/params/visual) плюс `Name`."""
        obj = self.find_block(block_name, page)
        if obj is None:
            raise SnapshotBlockNotFoundError(
                f"блок '{block_name}' не найден на странице '{page}'")
        result: Dict[str, str] = {}
        for mapping in (obj.props, obj.params, obj.visual_props):
            for name, prop in mapping.items():
                result[name] = prop.value
        result["Name"] = obj.name
        return result

    def block_property(self, block_name: str, prop_name: str,
                       page: str = "main") -> Optional[str]:
        """Одно свойство блока; `None` - свойства нет в снимке.

        Для отсутствующих в IR свойств с отброшенными `visual_props` снимок
        делает ленивый проход по файлу, чтобы не смешать «нет» и «пусто».
        """
        obj = self.find_block(block_name, page)
        if obj is None:
            raise SnapshotBlockNotFoundError(
                f"блок '{block_name}' не найден на странице '{page}'")
        if prop_name == "Name":
            return obj.name
        found, prop = _lookup_property(obj, prop_name)
        if found and prop is not None:
            _check_property_parity(prop, block_name, prop_name)
            return prop.value
        model = self._ensure_model()
        skipped = model.coverage.skipped.get("visual_props", 0)
        if skipped and page in ("", "main"):
            raw = self._raw_props().get(obj.name)
            if raw is not None and prop_name in raw:
                return raw[prop_name]
        return None

    def geometry(self, block_name: str,
                 page: str = "main") -> BlockGeometry:
        """Точки `Points`, ширина, высота и угол блока."""
        obj = self.block(block_name, page)
        return BlockGeometry(
            points=obj.points,
            width=obj.width,
            height=obj.height,
            angle=obj.angle,
        )

    def ports(self, block_name: str,
              page: str = "main") -> Tuple[ModelPort, ...]:
        """Порты блока в порядке объявления."""
        return self.block(block_name, page).ports

    # ─── Связи, подписи, скрипты ───────────────────────────────────

    def wires(self, page: str = "main") -> Tuple[ModelWire, ...]:
        """Провода и ветви страницы в порядке страницы."""
        self._build_indexes()
        container = self.page(page)
        assert self._wires_by_container is not None
        return self._wires_by_container.get(container.id, ())

    def branches(self, page: str = "main") -> Tuple[ModelWire, ...]:
        """Только ветви страницы."""
        return tuple(item for item in self.wires(page)
                     if item.kind is WireKind.BRANCH)

    def decorations(self, page: str = "main") -> Tuple[Decoration, ...]:
        """Оформление страницы (линии, подписи, иконки)."""
        self._build_indexes()
        container = self.page(page)
        assert self._decorations_by_container is not None
        return self._decorations_by_container.get(container.id, ())

    def labels(self, page: str = "main") -> Tuple[Decoration, ...]:
        """Подписи страницы (`TextLabel`, `constLabel`, комментарии)."""
        return tuple(item for item in self.decorations(page)
                     if item.class_name in LABEL_CLASSES)

    def _raw_props(self) -> Dict[str, Dict[str, str]]:
        if not self._raw_props_loaded:
            scan = self._main_scan_value()
            self._raw_props_map = scan.props
            self._raw_props_loaded = True
        return self._raw_props_map

    def _main_scan_value(self) -> _MainScan:
        if self._main_scan is None:
            if self._closed:
                raise SnapshotError("снимок закрыт")
            if not self._path.is_file():
                raise SnapshotFileNotFoundError(
                    f"файл снимка не найден: {self._path}")
            if self._limits is not None:
                size = self._path.stat().st_size
                if size > self._limits.max_bytes:
                    raise SnapshotParseError(
                        f"снимок {self._source_name} превысил предел разбора: "
                        f"размер выгрузки {size} больше предела "
                        f"{self._limits.max_bytes}")
            self._main_scan = _scan_main_page(self._path)
        return self._main_scan

    def page_script(self, page: str = "main") -> Optional[str]:
        """Скрипт страницы: `None` - записи нет, `""` - запись пуста."""
        if page not in ("", "main"):
            raise SnapshotUnsupportedError(
                "скрипт вложенной страницы снимок .xprt не извлекает: "
                "доступна только главная страница")
        scan = self._main_scan_value()
        if not scan.page_script_present:
            return None
        return _decode_script(scan.page_script_raw, "страница main")

    def scripts(self, page: str = "main") -> Dict[str, str]:
        """Скрипты блоков главной страницы: имя -> текст."""
        if page not in ("", "main"):
            raise SnapshotUnsupportedError(
                "скрипты вложенных страниц снимок .xprt не извлекает: "
                "доступна только главная страница")
        scan = self._main_scan_value()
        return {
            name: _decode_script(raw, f"блок '{name}'")
            for name, raw in scan.scripts_raw.items()
        }

    def script(self, block_name: Optional[str] = None,
               page: str = "main") -> Optional[str]:
        """Скрипт блока по имени или скрипт страницы при `block_name=None`."""
        if block_name is None:
            return self.page_script(page)
        return self.block_script(block_name, page)

    def block_script(self, block_name: str,
                     page: str = "main") -> Optional[str]:
        """Скрипт блока: `None` - записи `Script` нет, `""` - она пуста."""
        if page not in ("", "main"):
            raise SnapshotUnsupportedError(
                "скрипт блока вложенной страницы снимок .xprt не извлекает: "
                "доступна только главная страница")
        obj = self.find_block(block_name, page)
        if obj is None:
            raise SnapshotBlockNotFoundError(
                f"блок '{block_name}' не найден на странице '{page}'")
        scan = self._main_scan_value()
        raw = scan.scripts_raw.get(obj.name)
        if raw is None:
            return None
        return _decode_script(raw, f"блок '{obj.name}'")


def _lookup_property(obj: ModelObject,
                     name: str) -> Tuple[bool, Optional[Property]]:
    for mapping in (obj.props, obj.visual_props, obj.params):
        prop = mapping.get(name)
        if prop is not None:
            return True, prop
    return False, None


def _check_property_parity(prop: Property, block_name: str,
                           prop_name: str) -> None:
    if prop.truncated:
        raise SnapshotParityError(
            f"свойство '{prop_name}' блока '{block_name}' усечено снимком "
            f"(длина {prop.raw_len}): значение нельзя выдать за полное, "
            f"нужен COM fallback (GetBlockPropAsString).")
    if prop.kind == "structured":
        raise SnapshotParityError(
            f"свойство '{prop_name}' блока '{block_name}' имеет "
            f"структурированное значение без скалярной записи: снимок его "
            f"не представляет, нужен COM fallback (GetBlockPropAsString).")


def snapshot_block_params(snapshot: ProjectSnapshot, block_name: str, *,
                          page: str = "main",
                          class_name: Optional[str] = None,
                          catalog: Optional[BlockCatalog] = None
                          ) -> Dict[str, str]:
    """Свойства блока из снимка в форме `Block.get_properties()`.

    Читаются только имена каталога класса (как COM-путь); отсутствующие
    свойства опускаются, присутствующие пустые остаются `""`. `Name` всегда
    берётся из имени объекта. `class_name` разрешает неоднозначное имя
    (пара «В память»/«Из памяти»). Явный `SnapshotParityError`
    (`com_fallback`) поднимается для значений, которые снимок не
    представляет без потерь.
    """
    matches = snapshot.blocks_named(block_name, page)
    if class_name is not None:
        narrowed = [item for item in matches
                    if item.class_name == class_name]
        if narrowed:
            matches = tuple(narrowed)
    if not matches:
        raise SnapshotBlockNotFoundError(
            f"блок '{block_name}' не найден на странице '{page}'")
    obj = matches[0]
    source = catalog if catalog is not None else load_default_catalog()
    result: Dict[str, str] = {}
    for name in source.props_for(obj.class_name):
        if name == "Name":
            result["Name"] = obj.name
            continue
        found, prop = _lookup_property(obj, name)
        if found and prop is not None:
            _check_property_parity(prop, block_name, name)
            result[name] = prop.value
            continue
        model = snapshot.model()
        if model.coverage.skipped.get("visual_props", 0) \
                and page in ("", "main"):
            raw = snapshot.raw_props().get(obj.name)
            if raw is not None and name in raw:
                result[name] = raw[name]
    return result


# ─── Кэш снимков ────────────────────────────────────────────────────


class _ProjectEntry:
    __slots__ = ("generation", "snapshot")

    def __init__(self, generation: int, snapshot: ProjectSnapshot) -> None:
        self.generation = generation
        self.snapshot = snapshot


_project_cache: "weakref.WeakKeyDictionary[Any, _ProjectEntry]" = \
    weakref.WeakKeyDictionary()


class _FileEntry:
    __slots__ = ("stamp", "snapshot")

    def __init__(self, stamp: Tuple[int, int],
                 snapshot: ProjectSnapshot) -> None:
        self.stamp = stamp
        self.snapshot = snapshot


_file_cache: Dict[str, _FileEntry] = {}


def _normalize(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _file_stamp(path: Path) -> Optional[Tuple[int, int]]:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _purge_stale_projects(generation_value: int) -> None:
    """Закрыть и вычистить снимки проектов прежних поколений."""
    stale = [
        project for project, entry in list(_project_cache.items())
        if entry.generation != generation_value
    ]
    for project in stale:
        entry = _project_cache.get(project)
        if entry is not None and entry.generation != generation_value:
            entry.snapshot.close()
        try:
            _project_cache.pop(project, None)
        except TypeError:
            pass


def snapshot_for_project(project: Any, *,
                         limits: Optional[Limits] = None) -> ProjectSnapshot:
    """Снимок живого проекта с кэшем по поколению сессии.

    Поколение растёт на успешной правке и смене проекта, поэтому снимок не
    отдаётся после мутации. `SaveProjectXML` выполняется не более одного раза
    на поколение. Снимки прежних поколений закрываются и вычищаются.
    """
    generation_value = session.generation()
    try:
        entry = _project_cache.get(project)
    except TypeError:
        entry = None
    if entry is not None and entry.generation == generation_value:
        return entry.snapshot
    _purge_stale_projects(generation_value)
    snapshot = ProjectSnapshot.from_project(project, limits=limits)
    if entry is not None:
        entry.snapshot.close()
    try:
        _project_cache[project] = _ProjectEntry(generation_value, snapshot)
    except TypeError:
        pass
    return snapshot


def snapshot_for_path(path: str | Path, *,
                      limits: Optional[Limits] = None) -> ProjectSnapshot:
    """Снимок файла `.xprt` с кэшем по отпечатку `(mtime_ns, size)`."""
    target = Path(path)
    if not target.exists() or not target.is_file():
        raise SnapshotFileNotFoundError(
            f"файл снимка не найден: {target}")
    key = _normalize(target)
    stamp = _file_stamp(target)
    entry = _file_cache.get(key)
    if entry is not None and stamp is not None and entry.stamp == stamp:
        return entry.snapshot
    snapshot = ProjectSnapshot.from_path(target, limits=limits)
    _file_cache[key] = _FileEntry(stamp or (-1, -1), snapshot)
    return snapshot


def clear_cache() -> None:
    """Очистить кэши снимков (тесты и смена состояния сессии)."""
    for project_entry in list(_project_cache.values()):
        project_entry.snapshot.close()
    _project_cache.clear()
    for file_entry in list(_file_cache.values()):
        file_entry.snapshot.close()
    _file_cache.clear()
