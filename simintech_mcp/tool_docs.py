"""Ресурсы документации: полный каталог, карточка инструмента, руководства."""

from __future__ import annotations

import json

from . import surface
from .app import mcp
from .rules import (NPORT_BLOCK_WIDTH, NPORT_OTHER_CLASSES,
                    NPORT_OTHER_REASONS, NPORT_SIZE_CLASSES, PORT_MARGIN,
                    PORT_ROW_HEIGHT)


@mcp.resource("simintech://tools")
async def resource_tools() -> str:
    """Каталог всех инструментов: имя, группа, краткое описание."""
    tools = await surface.catalog_tools(mcp)
    lines = [
        "Инструменты simintech-mcp. Полное описание: "
        "simintech://tools/<name>.",
        "Видимое ядро и поиск: search_tools и call_tool.",
        "",
    ]
    for tool in sorted(tools, key=lambda item: item.name):
        short = surface.short_description(
            tool.name, tool.description or "", tool)
        first = short.split("\n\n", 1)[0]
        lines.append(f"  {tool.name}: {first}")
    return "\n".join(lines)


@mcp.resource("simintech://tools/{name}")
async def resource_tool(name: str) -> str:
    """Полный docstring, схема входа и аннотации инструмента."""
    tools = await surface.catalog_tools(mcp)
    by_name = {tool.name: tool for tool in tools}
    tool = by_name.get(name)
    if tool is None:
        return (f"Инструмента «{name}» нет. Полный список: "
                f"simintech://tools; поиск: search_tools.")
    annotations = tool.annotations.model_dump() if tool.annotations else {}
    schema = json.dumps(tool.parameters, ensure_ascii=False, indent=2)
    return (
        f"# {tool.name}\n"
        f"title: {tool.title or ''}\n"
        f"annotations: {json.dumps(annotations, ensure_ascii=False)}\n\n"
        f"{tool.description or ''}\n\n"
        f"input_schema:\n{schema}\n"
    )


@mcp.resource("simintech://guides/model-text")
def resource_model_text_guide() -> str:
    """Канон декларативного текста createmodel."""
    return (
        "Декларативный текст модели SimInTech для createmodel\n"
        "\n"
        "Форма: const model : ( Имя: (type = \"Класс\", points=[...], ...), "
        "... );\n"
        "В import_model_text передаются записи без внешней обёртки; выгрузка\n"
        "export_model_text принимается как есть.\n"
        "\n"
        "points: четыре точки блока: центр, правый порт, верх, подпись.\n"
        "Пример: points=[(0,0),(16,0),(0,-16),(0,32)].\n"
        "\n"
        "Провод: type = \"wire\", points=[], src = \"блок:out:N\", "
        "dst = \"блок:in:N\".\n"
        "Ветвь: src = \"имя_линии:K\", K с нуля.\n"
        "Субмодель: type = \"Субмодель\", вложенная секция subsystem: (...).\n"
        "Ссылочная субмодель: type = \"Субмодель\", filename=\"\"...prt\".\n"
        "Одна ссылка на текст и только последней записью: записи после неё\n"
        "createmodel не создаёт, вторая ссылка даёт not-compiled. Это не\n"
        "повтор filename: две разные ссылки ведут себя так же. Обход:\n"
        "встроить содержимое файла как subsystem: (рекурсивно) или\n"
        "импортировать по одной ссылке, остальные записи до неё.\n"
        "Порт входа/выхода: portnames = \"X\"; несколько имён задаются\n"
        "конкатенацией через clrf: portnames = \"A\"+clrf+\"B\".\n"
        "По справке поставки порт-блоки допустимы внутри субмоделей; живой\n"
        "импорт сохранённого проекта создал и верхнеуровневые порты, но это\n"
        "не документированный путь.\n"
        "\n"
        "Кавычка внутри строки задаётся chr(34): удвоение кавычек в этой\n"
        "сборке даёт пустую строку. Последнее свойство записи пишется без\n"
        "запятой.\n"
        "\n"
        "Геометрия: верхнеуровневые провода в тексте получают маршрут, не\n"
        "совпадающий с фактическими портами. Создавайте их connect после\n"
        "импорта блоков; подробности: simintech://guides/wire-geometry.\n"
        "\n"
        "Число входов блоков с параметром nport в тексте задаёт nport = N:\n"
        "пины создаются при создании блока. Размер текст не задаёт: высоту\n"
        "по числу входов подгоняют build_model и format_model; правило:\n"
        "simintech://guides/block-sizing.\n"
    )


@mcp.resource("simintech://guides/workflow")
def resource_workflow_guide() -> str:
    """Универсальный порядок работы с SimInTech MCP."""
    return (
        "Порядок работы с SimInTech MCP\n"
        "\n"
        "Режим: SIMINTECH_MCP_BACKEND=auto|cli|file|com (по умолчанию\n"
        "переходный com). Явный auto, cli, file и SIMINTECH_MCP_NO_COM=1\n"
        "запрещают COM до вызова инструмента; auto исполняет только verified\n"
        "файловые, CLI и пассивные маршруты, CLI headless доступен также в\n"
        "cli (кроме file), пассивная диагностика во всех режимах. Выбор:\n"
        "файлы и вычисления -> CLI -> явный COM только в режиме com.\n"
        "Честный отчёт маршрутов и статусов: simintech://capabilities\n"
        "(машинно: simintech://capabilities/json и .../structure).\n"
        "Один общий MCP-сервер на машину: профиль SimInTech и замок\n"
        "Local\\sitECRT-com-session общие, параллельные серверы и субагенты с\n"
        "отдельными COM-сессиями несовместимы. Внутри сервера COM-вызовы\n"
        "последовательны: пока COM-поток занят, параллельный вызов получает\n"
        "отказ. Тайм-аут COM-вызова задаёт SIMINTECH_MCP_COM_TIMEOUT (секунды,\n"
        "по умолчанию 120). После тайм-аута и зависшего вызова disconnect\n"
        "сбрасывает сессию и свой процесс; если COM-поток не освободился,\n"
        "сервер завершается сам, чтобы ОС сняла замок. doctor(connect=False)\n"
        "и status показывают владельца замка профиля (PID, живость,\n"
        "cleanup_status); устаревшие owner/state-файлы очищает disconnect.\n"
        "\n"
        "Формула: карта -> копия -> вопрос -> изменение -> доказательство.\n"
        "\n"
        "1. Карта. Сначала соберите представления, а не начинайте с правки.\n"
        "  doctor: пассивно режим, путь установки, лицензия, проект, каталог\n"
        "    результатов, известная сессия и последняя проба; активная\n"
        "    проверка COM только doctor(connect=True) в режиме com.\n"
        "  load_model: IR, model_ref, structure_hash, content_hash, покрытие,\n"
        "    семантика и unknown.\n"
        "  get_model_manifest: паспорт в бюджете токенов.\n"
        "  export_model_text: концы проводов, скрипты и субмодели.\n"
        "  load_model(sources=['topology']): протокол топологии.\n"
        "  inspect_model/list_blocks/get_block_params: живой COM.\n"
        "  build_and_verify(spec=SystemSpec): компиляция спецификации и вердикт.\n"
        "  semantic_coverage: причины неизвестности.\n"
        "\n"
        "2. Копия. Работайте с копией. Запишите model_ref, structure_hash,\n"
        "content_hash, путь и версию среды. После любой правки снимок IR\n"
        "устарел: нужен новый load_model. Оригинал не трогайте.\n"
        "\n"
        "3. Вопрос -> источник:\n"
        "  связи и пути: IR и топология;\n"
        "  порты и параметры: живой COM и каталог;\n"
        "  поведение скрипта: export_model_text;\n"
        "  причинное влияние: influence и контракты;\n"
        "  динамика: simulate и выходные файлы;\n"
        "  неизвестность: semantic_coverage.\n"
        "Структурная достижимость не является причинным влиянием.\n"
        "\n"
        "4. Одно изменение. Сначала baseline, затем один вход, параметр или\n"
        "состояние. Ожидаемый эффект и признак остановки задайте до запуска.\n"
        "После SaveProjectXML страничные вызовы только после reload_project.\n"
        "load_model делает SaveProjectXML: страничные правки и прогоны до\n"
        "него, load_model последним. Фатальный сбой CloseProject или\n"
        "SetCurrentPage: disconnect и свежий процесс, продолжать нельзя.\n"
        "Если файл мог сохранить человек, перед чтением переоткройте проект\n"
        "(reload_project или close_project + open_project): save_project в\n"
        "тот же или ранее сохранённый файл после чужого сохранения откажет.\n"
        "Ссылочные субмодели (filename=) импортируйте по одной и последней\n"
        "записью: хвост после ссылки createmodel теряет. Подробности:\n"
        "simintech://guides/model-text.\n"
        "При риске деградации страницы начните новый процесс mmain.\n"
        "\n"
        "5. Доказательство. Свидетельство действительно только с обоими\n"
        "хешами, условиями прогона, изменением и наблюдением. Сравните\n"
        "influence с эталоном и экспериментом. record_experiment прикрепляет\n"
        "запись к снимку; query_model(experiments) читает ledger, а\n"
        "query_model(influence) применяет записи. Один сценарий без эффекта\n"
        "не доказывает отсутствие влияния. unknown оставьте unknown.\n"
        "Реальные модель и траектории не публикуйте.\n"
        "\n"
        "Законы: структурный путь не причинность; любой слой неполон; после\n"
        "изменения снимок IR устарел; после SaveProjectXML сначала reload;\n"
        "один эксперимент - одно изменение - один baseline; без хешей и\n"
        "условий нет свидетельства; unknown это ответ."
    )


@mcp.resource("simintech://guides/model-ir")
def resource_model_ir_guide() -> str:
    """Как читать модель через Model IR, а не XML-снимком."""
    return (
        "Model IR: полное представление модели вне контекста агента\n"
        "\n"
        "load_model(path='', sources=['xprt'], strict=False) читает текущий\n"
        "проект снимком SaveProjectXML без запуска расчёта. path указывает\n"
        "файл в каталоге результатов: .xprt/.xml, .txt (savemodeltofile),\n"
        ".topology/.tsv. model_text и topology идут контуром и сдвигают\n"
        "модельное время.\n"
        "\n"
        "Ответ содержит model_ref, хеш, счётчики, покрытие, первые\n"
        "расхождения и компактную секцию semantics: объекты с поведением,\n"
        "утверждённые строки, зависимости, причины неизвестности и\n"
        "pilot_scope. XML, скрипты и полные значения свойств не\n"
        "возвращаются.\n"
        "\n"
        "get_model_manifest(model_ref, budget_tokens=3000, focus) отдаёт\n"
        "Markdown-паспорт 2000..5000 токенов с блоками Coverage, Structure,\n"
        "Classes, Signals, Hot nodes, Discrepancies, Semantics (если\n"
        "помещается в бюджет) и Omitted.\n"
        "\n"
        "query_model(model_ref, query, arguments) выполняет точный запрос:\n"
        "inspect_node, find_objects, trace_signal, ancestors, descendants,\n"
        "find_path, find_cycles, check_connections, compare_models,\n"
        "validate_invariants, list_discrepancies, coverage, influence,\n"
        "experiments, semantic_coverage, state_machines. Для compare_models\n"
        "в arguments нужен other_ref; для influence - target (порт или\n"
        "объект), необязательные max_depth, include и max_items; для\n"
        "experiments - необязательные id\n"
        "(полная запись) и max_items (компактный список). influence отдаёт\n"
        "цепочки с hops (kind, condition, state) и evidence contract/\n"
        "not_established/experiment; известные отсутствия идут отдельным\n"
        "списком known_absences, не items. semantic_coverage отдаёт полный\n"
        "словарь с by_class и причинами неизвестности. items и unknown\n"
        "ограничены 200 элементами, truncated называет усечение;\n"
        "check_connections режет объединённый список после контрактов.\n"
        "\n"
        "Конечные автоматы. query_model(query='state_machines') отдаёт\n"
        "карты состояний: address, name, class_name, container, page,\n"
        "props, states, objects (объекты страницы карты, кроме состояний)\n"
        "и wires. props это слияние custom_props и custom_params; при\n"
        "совпадении имён побеждает custom_props. Аргументы: address (карта\n"
        "или её контейнер; пусто значит все карты), include_props (по\n"
        "умолчанию true), limit (1..200, по умолчанию 200; режет карты,\n"
        "состояния, объекты, провода, порты и переходы, truncated\n"
        "взводится и вложенным усечением). В состоянии читайте objects\n"
        "(вход, выход, условие) и transitions (from, to, wire,\n"
        "class_name); transitions включает и входящие, и исходящие\n"
        "провода. wires несёт address, from, to, kind, class_name.\n"
        "class_name перехода (обычно КА - Связь блоков состояний) может\n"
        "быть пустым, пока IR не несёт класс: опознавайте переход по\n"
        "проводу между состояниями. Страницы вложенных субмоделей\n"
        "состояния рекурсивно не раскрываются, их содержимое читайте\n"
        "через inspect_submodel по адресу. Живое состояние автомата не в\n"
        "props, а в сигнальных переменных карты (state_values_name и др.)\n"
        "после расчёта. Сборка автомата через COM ограничена: состояния\n"
        "живут на внутренней странице карты, инструмента сборки нет.\n"
        "\n"
        "Экспериментальные свидетельства. record_experiment(model_ref, goal,\n"
        "scenario, run, observation) принимает запись experiment-record/1:\n"
        "scenario - changed/from/to/at, run - step/to_time/baseline и условия\n"
        "прогона, observation - target/changed/first_change_at. Лишние ключи\n"
        "в этих объектах сохраняются; goal - поле ledger, в ядро не\n"
        "передаётся. Оба хеша в записи обязательны: отсутствующие аргументы\n"
        "берутся из снимка, явно заданные обязаны совпасть, иначе отказ.\n"
        "Ledger живёт в памяти сервера, переживает новый load_model и смену\n"
        "проекта, очищается при перезапуске; записей не больше 100 на модель\n"
        "и 8 моделей. query_model(experiments) читает ledger: компактный\n"
        "список или полная запись по id; query_model(influence) применяет\n"
        "записи. Отрицательное наблюдение не создаёт known_absences и не\n"
        "доказывает отсутствие влияния. После правки content_hash меняется,\n"
        "и запись перестаёт применяться: это честная граница обоих хешей.\n"
        "forget_experiment удаляет одну запись или все записи пары хешей;\n"
        "записи других content_hash остаются.\n"
        "\n"
        "Покрытие важнее ответа: source_status=partial, unresolved_ends,\n"
        "unknown и not_evaluated не означают пустое множество. Снимок живёт\n"
        "в памяти; после правки проекта или смены проекта старый model_ref\n"
        "устаревает, а вытесненный ref неизвестен. В обоих случаях нужен\n"
        "новый load_model.\n"
        "\n"
        "build_and_verify(spec=SystemSpec) компилирует спецификацию до COM,\n"
        "собирает модель как ModelSpec, читает фактический .xprt и отдаёт\n"
        "вердикт passed/partial/failed. Partial не маскируется. Счётчики\n"
        "полные, список пунктов ограничен 200 и называется в подсказке;\n"
        "max_items зажимается 1..200. Снимок model_ref не выдаётся: после\n"
        "сборки проект изменён; для запросов нужен новый load_model.\n"
    )


@mcp.resource("simintech://guides/wire-geometry")
def resource_wire_geometry_guide() -> str:
    """Живой замер геометрии проводов и правило сборки."""
    return (
        "Геометрия проводов: живой замер 2026-10-18\n"
        "\n"
        "Минимальная модель:\n"
        "  A. блоки и провод одним текстом: points=[(132,0),(132,224)],\n"
        "     на снимке вертикальное и диагональное звено, модель не считает.\n"
        "  B. блоки текстом, провод connect, NormalizeWire: points=[], прямая.\n"
        "  D. блоки текстом, layout_place, провод текстом:\n"
        "     points=[(112,56),(112,76),(16,76),(16,96)], обход слева.\n"
        "  E. блоки текстом, сохранение и переоткрытие, провод текстом:\n"
        "     points=[], прямая (для простой модели).\n"
        "\n"
        "Сложная модель: 144 блока, 213 линий. После блоков, сохранения и\n"
        "переоткрытия провода текстом дали веер диагоналей из левого верхнего\n"
        "угла; в данных сегменты ортогональны, но концы маршрута не совпадают\n"
        "с фактическими портами, и отрисовщик соединяет порт с первой точкой.\n"
        "\n"
        "Правило: блоки и субмодели можно создавать createmodel; "
        "верхнеуровневые\n"
        "провода создаются connect по фактическим портам, затем layout_place.\n"
        "Провода внутри субмоделей остаются текстовыми и требуют снимка.\n"
        "Ветвление: один выход и одна линия. Второй приёмник от того же\n"
        "выхода подключается connect_branch от линии, повторный connect\n"
        "отвергается.\n"
    )


@mcp.resource("simintech://guides/block-sizing")
def resource_block_sizing_guide() -> str:
    """Размеры блоков с переменным числом входов: один канон правила.

    Числа и список классов берутся из `rules`, а не переписываются здесь:
    подгонка, проверка и руководство обязаны меняться одной правкой.
    Остальные агентские тексты ссылаются сюда, а не повторяют список.
    """
    classes = ", ".join(f"«{name}»" for name in NPORT_SIZE_CLASSES)
    other = "; ".join(
        f"«{name}»: "
        f"{NPORT_OTHER_REASONS.get(name, 'nport не число входных контактов')}"
        for name in NPORT_OTHER_CLASSES)
    return (
        "Размеры блоков с переменным числом входов\n"
        "\n"
        f"Правило: высота = {PORT_ROW_HEIGHT} px × число входных контактов;\n"
        f"при разном числе входов и выходов приоритет у большей стороны:\n"
        f"высота = {PORT_ROW_HEIGHT} px × max(входы, выходы). Совпадение\n"
        "сетки 8 px у обеих сторон требует 16×НОК, и у 28/26 это 5824 px\n"
        "(блок в шесть экранов), поэтому меньшая сторона ложится мимо сетки\n"
        "(решение владельца 19.11.2026). Порты стороны среда раскладывает\n"
        f"равномерно: шаг H/N, первый на H/(2N) от края; у большей стороны\n"
        f"это шаг {PORT_ROW_HEIGHT} px и поле {PORT_MARGIN} px. Выход\n"
        "nport-класса один, посередине правой стороны; ширина штатная\n"
        f"{NPORT_BLOCK_WIDTH} px, подгонка поднимает ширину до неё, но не\n"
        "сужает вручную расширенный блок; обе оси пишутся в «Значение», не в\n"
        "«Формулу».\n"
        "\n"
        f"Классы с nport: {classes}.\n"
        f"Оговорка: {other}; правило к ним не относится.\n"
        "\n"
        "Табличные блоки алгоритма («Вход алгоритма», «Выход алгоритма» и их\n"
        "векторные варианты): высота = 16 px на позицию таблицы, включая\n"
        "пустые заполнители и позиции без активных портов; строка-заголовок\n"
        "при fExcludeFirst=1 не считается (канон владельца 21.11.2026).\n"
        "Живой замер: 357 позиций -> 5712. check_model_layout читает таблицу\n"
        "через SignalNames и предупреждает о расхождении; set_block_param\n"
        "пишет её контуром (SetProp для этих классов - no-op) и ставит\n"
        "высоту 16 px на позицию. insert_signals вставляет строки на\n"
        "позицию во все пять колонок и пересобирает порты initobject.\n"
        "\n"
        "Саморазмер блока: add_block, import_model_text и fit_port_blocks\n"
        "пишут блокам правила скрипт в OnInitScript, если слот пуст. Скрипт\n"
        "исполняется при каждом старте расчёта и сам ставит высоту по\n"
        "правилу, поэтому размер не зависит от того, вызвал ли агент\n"
        "подгонку. Чужой OnInitScript не перетирается: такой блок получает\n"
        "высоту сразу, но без саморазмера, и ответ инструмента это называет.\n"
        "Если чужой скрипт сам задаёт Height при старте расчёта, подгонка\n"
        "изменить высоту не сможет: это состояние называется в ответе, а не\n"
        "выдаётся за отказ среды.\n"
        "\n"
        "Смена числа входов:\n"
        "  1. Основной путь: set_block_param(block, \"nport\", N). Инструмент\n"
        "     вызывает SetPortCount, сверяет фактические пины, ставит высоту\n"
        f"     {PORT_ROW_HEIGHT} × N и ширину не уже {NPORT_BLOCK_WIDTH},\n"
        "     нормализует линии и называет наложения. Проект должен быть\n"
        "     остановлен; пины не пересобрались - отказ без записи размера.\n"
        "  2. import_model_text с nport = N: пины создаются при создании\n"
        "     блока; build_model подгоняет размер до connect и раскладки.\n"
        "  3. add_block(props=\"nport=N\") пины не пересобирает; nport и\n"
        "     in_ports у этих классов отвергаются: после создания вызывайте\n"
        "     set_block_param.\n"
        "\n"
        "После роста высоты:\n"
        "  1. Соедините новые входы: пустой вход блока расчёта молча\n"
        "     останавливает расчёт всей модели.\n"
        "  2. layout_place(): расстановка и NormalizeWire. Без неё рост\n"
        "     высоты даёт наложения блоков.\n"
        "  3. Если блоки двигать нельзя: layout_place(normalize_only=True)\n"
        "     или format_model(mode=\"normalize\"). Линии нормализуются,\n"
        "     блоки стоят; наложения разводятся вручную set_block_center и\n"
        "     проверяются check_model_layout.\n"
        "\n"
        "Композиты: build_model(layout=True) и format_model(mode=\"place\")\n"
        "подгоняют размеры до раскладки; format_model(mode=\"sizes\") делает\n"
        "подгонку и нормализацию без расстановки; при смене ширины центр\n"
        "может сдвинуться на ΔX, чтобы сохранить пин.\n"
        "\n"
        "Проверка: check_model_layout предупреждает о высоте не по правилу,\n"
        f"ширине меньше {NPORT_BLOCK_WIDTH} и расхождении nport с числом\n"
        "пинов; ширину больше штатной и «Формула vs Значение» через COM не\n"
        "проверяет. Нормализация видна только снимком (save_screenshot):\n"
        "выгрузка показывает прежние точки.\n"
        "\n"
        "Соседнее правило: порт-блоки («Порт входа»/«Порт выхода») имеют\n"
        f"высоту {PORT_ROW_HEIGHT} px на строку сигнала PortNames;\n"
        "simintech://model/checklist, п.4.\n"
    )
