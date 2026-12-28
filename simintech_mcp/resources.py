"""Ресурсы MCP: состояние, блоки проекта, каталог блоков, скиллы и язык.

Ресурс — не место для исключений: `simintech://status` отдаёт причину отказа
текстом, тогда как одноимённый инструмент отказывает (`isError`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

from fastmcp.exceptions import ToolError
from simintech_api import language as language_api
from simintech_api.constants import SUPPORTED_COM_BLOCK_CLASSES
from simintech_api.model_ir import ModelQueryError, load_default_contracts

from . import capabilities, catalog, execution, sandbox, skills
from .app import mcp
from .rules import NPORT_BLOCK_WIDTH, PORT_MARGIN, PORT_ROW_HEIGHT
from .tools import blocks as blocks_tools
from .tools import help as help_tools
from .tools import project as project_tools


# ─── Ресурсы (read-only) ──────────────────────────────────────────

#: Сколько классов перечисляет `simintech://blocks/catalog`. Полный каталог —
#: около 958 классов и 130 тыс. знаков (≈40k токенов): одно чтение такого
#: объёма в контекст не влезает, а усечение ответа клиентом отрезало бы ровно
#: те классы, ради которых ресурс существует. Поэтому рабочие классы идут
#: первыми и показываются целиком, а список остальных ограничен.
MAX_CATALOG_CLASSES = 60


def _catalog_order(classes: List[str]) -> List[str]:
    """Порядок классов в ресурсе: рабочие первыми, остальные — по алфавиту.

    `BlockCatalog.classes()` сортирует по коду символа, поэтому кириллица
    («Константа», «Сумматор», «Усилитель») уходит после ASCII-классов
    Arduino/GD32F: из 13 рабочих классов в первые сто строк попадал один.
    Порядок задаётся здесь, а не в библиотеке: сортировка каталога — его
    свойство, и менять общий для всех код из-за одного ресурса нельзя.
    """
    supported = set(classes) & SUPPORTED_COM_BLOCK_CLASSES
    return sorted(supported) + sorted(set(classes) - SUPPORTED_COM_BLOCK_CLASSES)


def _capabilities_report_text(fmt: str = "text") -> str:
    """Пассивный отчёт `simintech-capabilities/1` в запрошенном формате."""
    try:
        policy = execution.current_policy()
        mode = fmt.strip().lower() if fmt else "text"
        if mode in ("", "text"):
            report = capabilities.capabilities_report(
                None, mode=policy, format="text")
            return report if isinstance(report, str) else str(report)
        if mode in ("json", "structure", "dict"):
            report = capabilities.capabilities_report(
                None, mode=policy, format=mode)
            return report if isinstance(report, str) else str(report)
        return (f"ERROR: неизвестный формат отчёта возможностей: {fmt!r}; "
                "допустимы text, json, structure.")
    except Exception as exc:                                  # noqa: BLE001
        return f"ERROR: отчет о возможностях недоступен: {exc}"


@mcp.resource("simintech://capabilities")
def resource_capabilities() -> str:
    """Возможности сред исполнения: COM, CLI, скрипты, файлы.

    Пассивный отчёт `simintech-capabilities/1`: не запускает проб, COM и
    процессов; режим и доступность маршрутов учитывают политику Task 1.
    Машинная форма: `simintech://capabilities/json` или
    `simintech://capabilities/structure`.
    """
    return _capabilities_report_text("text")


@mcp.resource("simintech://capabilities/{format}")
def resource_capabilities_format(format: str) -> str:
    """Машинная форма отчёта возможностей: text, json или structure."""
    return _capabilities_report_text(format)


@mcp.resource("simintech://status")
def resource_status() -> str:
    """Пассивный статус: режим, платформа и известная открытая сессия.

    Ресурс не место для исключений: причину отказа отдаёт текстом, не
    пытаясь подключиться к COM.
    """
    try:
        return project_tools.status()
    except ToolError as exc:
        return f"Статус недоступен: {exc}"
    except Exception as exc:                                  # noqa: BLE001
        return f"Статус недоступен: {exc}"


@mcp.resource("simintech://project/blocks")
def resource_project_blocks() -> str:
    """Список блоков текущего проекта (read-only представление).

    В строгом режиме COM запрещён: ресурс не инициирует подключение и
    возвращает мотивированный текст отказа с файловой альтернативой.
    """
    try:
        policy = execution.current_policy()
        if not policy.com_allowed:
            info = policy.com_refusal("simintech://project/blocks")
            reason = info.reason if info is not None else "COM запрещён"
            hint = f"\n{info.hint}" if info is not None else ""
            return (f"Список блоков живого проекта недоступен: {reason}"
                    f"{hint}\nФайловая альтернатива: load_model(path=...) и "
                    f"get_model_manifest.")
        return blocks_tools.list_blocks()
    except ToolError as exc:
        return f"ERROR: {exc}"
    except Exception as exc:                                  # noqa: BLE001
        return f"ERROR: {exc}"


@mcp.resource("simintech://blocks/catalog")
def resource_blocks_catalog() -> str:
    """Каталог блоков: классы, их параметры и вычисляемые имена.

    Источник — `simintech_api/data/block_catalog.json` из `simintech-code`.
    Агенту он нужен, чтобы не угадывать имена параметров: имена короткие и
    различаются по классам (у «Константы» — `a`, а не `y0`), а запись в
    неизвестное имя COM принимает молча.

    Каталог большой (около 958 классов), поэтому перечисляются не все:
    сначала классы, с которыми сервер умеет работать, затем первые
    `MAX_CATALOG_CLASSES` — об остальных сказано, как их прочитать.
    """
    cat = catalog.load_default_catalog()
    classes = cat.classes()
    if not classes:
        return ("Каталог блоков пуст: `simintech_api/data/block_catalog.json` "
                "не найден. Генерируется командой `simintech-generate-catalog` "
                "(Windows, mmain.exe /regserver).")
    ordered = _catalog_order(classes)
    shown = ordered[:MAX_CATALOG_CLASSES]
    lines: list[str] = []
    for cls in shown:
        props = ", ".join(cat.props_for(cls))
        readonly = cat.readonly_for(cls)
        tail = f" [вычисляемые, задавать нельзя: {', '.join(readonly)}]" \
            if readonly else ""
        lines.append(f"  {cls}: {props}{tail}")
    text = f"Каталог блоков ({len(classes)} классов):\n" + "\n".join(lines)
    if len(ordered) > len(shown):
        text += (f"\n... Показаны первые {len(shown)} классов из "
                 f"{len(classes)}; параметры класса, которого здесь нет, "
                 f"читает get_block_params(block=…) по блоку в проекте "
                 f"(имя блока даёт list_blocks).")
    return text


@mcp.resource("simintech://blocks/contracts")
def resource_block_contracts() -> str:
    """Сводка реестра контрактов: покрытие и образец unknown."""
    registry = load_default_contracts()
    coverage = registry.coverage()
    models = ", ".join(f"{key}={value}"
                       for key, value in sorted(coverage.port_models.items()))
    unknown = [name for name in registry.classes()
               if registry.require(name).ports.model == "unknown"]
    lines = [
        "Контракты блоков: block-contract/1",
        f"классов: {coverage.classes}; measured: {coverage.measured}; "
        f"derived: {coverage.derived}; unknown: {coverage.unknown}",
        f"портовые модели: {models}",
        "Неизмеренные портовые схемы не достраиваются: у них есть reason.",
    ]
    if unknown:
        sample = unknown[:3]
        for name in sample:
            contract = registry.require(name)
            lines.append(
                f"unknown: {name}: {contract.ports.reason or 'без причины'}")
    example = registry.get("Перемножитель")
    if example is not None:
        ports = registry.ports_for("Перемножитель", {"nport": 3})
        lines.append(
            "nport: Перемножитель при nport=3: входов "
            f"{len(ports.inputs)}, выходов {len(ports.outputs)}")
    lines.append(
        "Полный дамп не выводится; контракт класса: "
        "simintech://blocks/contracts/<класс>.")
    return "\n".join(lines)


@mcp.resource("simintech://blocks/contracts/{class_name}")
def resource_block_contract(class_name: str) -> str:
    """Контракт одного класса без полного дампа реестра."""
    registry = load_default_contracts()
    try:
        contract = registry.require(class_name)
    except ModelQueryError:
        return (f"Класса «{class_name}» нет в реестре контрактов. "
                f"Сводка: simintech://blocks/contracts.")
    lines = [
        f"# {contract.class_name}",
        f"status: {contract.status}",
        "ports: " + contract.ports.model,
    ]
    if contract.ports.reason:
        lines.append("ports.reason: " + contract.ports.reason)
    if contract.ports.nport_property:
        lines.append("nport_property: " + contract.ports.nport_property)
    if contract.ports.portnames_property:
        lines.append("portnames_property: " + contract.ports.portnames_property)
    inputs = ", ".join(f"{item.name or '?'}:{item.direction.value}"
                       for item in contract.ports.inputs)
    outputs = ", ".join(f"{item.name or '?'}:{item.direction.value}"
                        for item in contract.ports.outputs)
    if inputs:
        lines.append("inputs: " + inputs)
    if outputs:
        lines.append("outputs: " + outputs)
    for name, prop in sorted(contract.properties.items()):
        tail = " readonly" if prop.readonly else ""
        lines.append(f"property {name}: {prop.default!r}{tail}")
    for path in contract.creation:
        lines.append(f"creation: {path.path} ({path.status})")
    for item in contract.constraints:
        lines.append(
            f"constraint {item.code}: {item.description} "
            f"{json.dumps(dict(item.params), ensure_ascii=False)}")
    if contract.provenance:
        lines.append("provenance: " + ", ".join(contract.provenance))
    return "\n".join(lines)


@mcp.resource("simintech://skills")
def resource_skills() -> str:
    """Список скиллов: что агент может подгрузить про SimInTech.

    Скиллы живут в отдельном репозитории `simintech-skill`; сервер их только
    читает (искать в этом репозитории нечего).
    """
    root = skills.skills_root()
    if root is None:
        return skills.skills_missing_message()
    entries = skills.list_skills(root)
    if not entries:
        return (f"В каталоге «{root}» скиллов нет: нужны подкаталоги с файлом "
                f"{skills.SKILL_FILE}.")
    lines: list[str] = []
    for name, summary in entries:
        if summary is None:
            # Ошибку чтения показываем явно: иначе она неотличима от скилла
            # без описания, и агент не поймёт, почему описания нет.
            lines.append(f"  {name} — (описание недоступно: ошибка чтения)")
        elif summary:
            lines.append(f"  {name} — {summary}")
        else:
            lines.append(f"  {name}")
    return (f"Скиллы ({root}):\n" + "\n".join(lines)
            + "\n\nСодержимое скилла — ресурс simintech://skills/<имя>.")


@mcp.resource("simintech://skills/{name}")
def resource_skill(name: str) -> str:
    """Текст скилла (`SKILL.md`) — инструкции по работе с SimInTech."""
    root = skills.skills_root()
    if root is None:
        return skills.skills_missing_message()
    if not skills.SKILL_NAME_RE.match(name):
        return (f"ERROR: недопустимое имя скилла «{name}»: разрешены строчные "
                f"латинские буквы, цифры и дефис")
    path = Path(root) / name / skills.SKILL_FILE
    if not path.is_file():
        return f"ERROR: скилла «{name}» нет в «{root}»"
    try:
        # Чтение ограничено ЗАРАНЕЕ, как и у файлов результатов: проверка
        # размера после чтения защитой не является — файл уже в памяти.
        raw, truncated = sandbox.read_bounded(str(path), skills.MAX_SKILL_BYTES)
    except OSError as exc:
        return f"ERROR: {exc}"
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        return text + f"\n... (скилл обрезан: больше {skills.MAX_SKILL_BYTES} байт)"
    return text


# ─── Реестр функций встроенного языка ─────────────────────────────

@mcp.resource("simintech://language/functions")
def resource_language_functions() -> str:
    """Реестр функций встроенного языка: объём, разделы и как искать.

    Источник — `simintech_api/data/language_functions.json`, собранный из
    справки поставки. Схема 2 реестра несёт **синтаксис и аргументы**, а не
    только имя с назначением: по нему функцию можно позвать, не открывая
    справку. Разделы «Графические и системные» (объекты, порты блоков и
    линии связи) — замена отсутствующих COM-методов: правка модели живёт
    только в языке.

    Форму текста собирает `tools.help.format_language_registry` — тот же, что
    у инструмента с пустым запросом: два текста об одном реестре разошлись
    бы при первой же правке.
    """
    try:
        functions = language_api.language_functions()
        meta = language_api.registry_meta()
    except OSError as exc:
        return f"ERROR: реестр функций языка недоступен: {exc}"
    return help_tools.format_language_registry(functions, meta)


@mcp.resource("simintech://language/functions/{name}")
def resource_language_function(name: str) -> str:
    """Карточка функции: синтаксис, аргументы, назначение.

    Отвечает и на «есть ли такое имя»: имени нет — это ответ, а не отказ
    чтения (ресурс не место для исключений). Форму карточки собирает
    `tools.help.format_language_function` — та же, что у инструмента
    `get_language_function`.
    """
    try:
        found = language_api.find_function(name)
    except OSError as exc:
        return f"ERROR: реестр функций языка недоступен: {exc}"
    if found is None:
        return (f"Функции «{name}» нет в реестре встроенного языка SimInTech — "
                f"правдоподобное имя в языке может отсутствовать. Полный "
                f"поиск — инструмент search_language_functions.")
    return help_tools.format_language_function(found)


@mcp.resource("simintech://model/checklist")
def resource_model_checklist() -> str:
    """Чек-лист «Оформление модели» — что агент проверяет сам после сборки.

    Внутренние стандарты команды (issue #24): результат сборки показывают
    владельцу не раньше, чем он пройдёт этот список. Машинная часть —
    `check_model_layout`; пункты без машинной проверки смотрят глазами в GUI,
    и здесь это названо, чтобы список не читался как «всё проверено».
    """
    return (
        "Чек-лист «Оформление модели» (issue #24)\n"
        "\n"
        "После сборки, импорта или правок — до показа владельцу:\n"
        "\n"
        "1. Логика модели читается слева направо.\n"
        "2. Линии связи ортогональны, без диагоналей: после любых перемещений\n"
        "   вызовите `layout_place` без аргументов — он расставит все блоки\n"
        "   страницы и проложит линии (перемещение → repaint → NormalizeWire\n"
        "   делает он сам; порты он выравнивает по связям, запомненным\n"
        "   `connect`, и ответ скажет, если учтённых связей не было).\n"
        "   Если блоки двигать нельзя, `layout_place(normalize_only=True)`\n"
        "   или `format_model(mode=\"normalize\")`: линии нормализуются, блоки\n"
        "   стоят, наложения разводятся вручную (`set_block_center`).\n"
        "   Маршруты, запечённые импортом текста с проводами (испорченные\n"
        "   до перерисовки), он не пересчитывает — такие линии чинит только\n"
        "   пересоздание (см. `import_model_text`).\n"
        "3. Блоки не накладываются друг на друга — у соседей есть свободный\n"
        "   буфер. После роста высоты (nport) повторный `layout_place`\n"
        "   обязателен, иначе блок налезает на соседа.\n"
        f"4. Порт-блоки: высота строго {PORT_ROW_HEIGHT} px на строку сигнала\n"
        f"   (2 сигнала: {PORT_ROW_HEIGHT * 2} px); `set_block_size` соблюдает\n"
        "   правило сам и отвергает чужую высоту.\n"
        f"4a. Блоки с nport: высота {PORT_ROW_HEIGHT} px на входной контакт,\n"
        f"   порт посередине, по {PORT_MARGIN} px сверху и снизу; ширина не уже\n"
        f"   {NPORT_BLOCK_WIDTH}. Смена\n"
        "   `set_block_param(..., \"nport\", N)` пересобирает пины и ставит\n"
        "   размер; после роста высоты повторите п.2. Классы и оговорки:\n"
        "   simintech://guides/block-sizing.\n"
        "5. Подписи не выходят за рамку блока: длинное имя сигнала шире\n"
        "   порт-блока — `fit_port_blocks` расширит порт-блоки по подписям,\n"
        "   а подписи значений соберёт к своим блокам `fit_value_labels`.\n"
        "6. Пустых портов нет: пустой вход блока расчёта молча останавливает\n"
        "   расчёт всей модели (у порт-блоков не так: висячий «Порт входа»\n"
        "   расчёт не блокирует — замер 08.10.2026).\n"
        "7. В субмодели порядок как на уровне mdl: входы → логика → выходы.\n"
        "8. Повторные импорты и точечные правки не двигают расставленные\n"
        "   блоки, но после них проверьте пункт 2 ещё раз.\n"
        "9. Разметка: квадратик 8×8; между блоками по вертикали 8…32 px;\n"
        "   порт-блоки — стопкой вплотную (layout_place делает это сам).\n"
        "\n"
        "Машинно проверяют: `check_model_layout` — наложения габаритов,\n"
        "подписи шире рамки (примечанием — свисание допустимо), центры по\n"
        "разметке 8 px, высоту по числу входов для nport-классов, субмоделей\n"
        "и порт-блоков, ширину nport-блока меньше 32 и расхождение nport с\n"
        "пинами, пустые порты, связи «прямая / с изломом»; `audit_routing` -\n"
        "пересечения предсказанных\n"
        "маршрутов, общий трек с перекрытием, попадание в чужой габарит,\n"
        "порядок входов. Оба идут контуром и сдвигают модельное время — как\n"
        "`step`. `layout_place` в ответе даёт метрики маршрутов по связям,\n"
        "чьи концы известны: реестр `connect`, а у открытого проекта —\n"
        "прямые пары из выгрузки (число известных и полное — в самой\n"
        "строке); за все линии страницы отвечает `audit_routing`.\n"
        "\n"
        "Чего машинной проверки пока нет (смотрите в GUI): изломы по\n"
        "промежуточным точкам линий, ширину nport-блока больше штатной 32 и\n"
        "«Формулу» вместо «Значения» по осям размера.\n"
    )
