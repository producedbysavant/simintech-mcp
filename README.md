# simintech-mcp

MCP-сервер (FastMCP) для управления средой динамического моделирования
**SimInTech** из ИИ-агента: создать проект, разместить блоки, соединить,
запустить расчёт, прочитать и записать сигналы.

Сервер — тонкая обёртка над библиотекой
[`simintech-api`](https://github.com/producedbysavant/simintech-code),
которая делает всю работу через внешний COM API (`IMVTU_Server`, сервер
`mmain.exe`). Здесь остаётся только MCP-слой.

## Структура

| Модуль | Что в нём |
|---|---|
| `app.py` | единственный экземпляр `FastMCP` |
| `runtime.py` | COM-поток, контракт отказа (`isError`), журнал вызовов |
| `execution/` | режимы `auto/cli/file/com`, планировщик маршрутов до вызова, пассивная служба состояния |
| `route_manifest.py` | явный реестр 81 инструмента: обработчик, эффект, варианты маршрута, статусы и доказательства |
| `session.py` | состояние сессии: клиент, проект, созданные линии |
| `sandbox.py` | песочница результатов и ограниченное чтение |
| `tables.py` | разбор числовых таблиц — чистый, без файловой системы |
| `geometry.py` | чистая геометрия: габариты блоков, сегменты линий, предсказание маршрута |
| `rules.py` | правило владельца, общее для инструментов: не больше трёх линий в узле |
| `catalog.py` | каталог блоков и проверка имён параметров до вызова COM |
| `skills.py` | скиллы из репозитория `simintech-skill` |
| `tools/` | инструменты по предметным областям |
| `resources.py`, `prompts.py` | ресурсы и промпты |
| `stdio.py` | защита stdout, в который пишет транспорт |
| `server.py` | сборка и точка входа |

Инструмент берёт `@runtime.com_threaded`, если трогает COM, и
`@runtime.plain_tool`, если нет: декоратор даёт контракт отказа и запись в
журнал. Забыть его — значит молча потерять и то, и другое.

## Ограничения

- **Только Windows** — COM API SimInTech доступен лишь там. Требуется
  зарегистрированный COM-объект: `C:\SimInTech64\bin\mmain.exe /regserver`.
- **Сигналы читаются только там, где есть база сигналов.** Обмен идёт через
  список сигналов проекта и подключённую БД. У проекта без базы читать нечего:
  `list_signals` вернёт имена блоков с пометкой «не читается».
- **Концы линий через COM не читаются.** `list_wires` отдаёт количество и
  идентификаторы: в COM API нет методов для портов связи, а `Points` у линии пуст
  даже после нормализации. Обходной путь — выгрузка текста модели:
  `export_model_text` (встроенный язык через мост) описывает провода
  (`type = "wire"`, адреса концов `src = "block:out:N"` и
  `dst = "block:in:N"`), адрес ветви (`src = "wireName:K"`) и вложенные
  страницы. Форму линии выгрузка не несёт, а поле `script` в ней — временный
  скрипт моста, не скрипт проекта. Там же измерено и обратное ограничение:
  создавать объекты разрешено только в `initialization` скрипта страницы —
  поэтому инструменты языкового слоя (`import_model_text`, `run_page_script`,
  `inject_submodel_script`) и `disconnect_wire` ставят тело именно в эту
  секцию, а не под `if firststep then`, как старая проба.
- **Удаление БЛОКОВ — отдельным прогоном** (`remove_block`).
  `removeprimitiv` блок убирает, но связка «`createmodel` и удаление в ОДНОМ
  прогоне `initialization`» роняет следующий `ProjectStart` (access violation
  в `mbtylib.dll`; замеры 04.10.2026, повтор на 2.26.9.29 — 06.10.2026;
  дефект вендора). `remove_block` удаляет отдельным прогоном и ничего в нём
  не создаёт — дефект не задевается (живая приёмка 06.10.2026). На **линии**
  дефект не
  распространяется: `disconnect_wire` снимает линию языковым путём, и среду
  это не роняет; но расчёт после снятия может **структурно стоять** — если
  вход остался без подключённой линии (в том числе когда вторая линия во
  входе осталась лишь объектом-сиротой). Вердикт в ответе это называет;
  возвращает расчёт новый `connect` (замеры 03.10.2026, приёмка).
- **Деградация сцены после `SaveProjectXML`/`load_model`.** На больших
  проектах `load_model` (он делает `SaveProjectXML`) может испортить сцену:
  следующий `SetCurrentPage` или `CloseProject` падает с access violation.
  Рабочий порядок: страничные правки и прогоны до `load_model`, `load_model`
  последним; после фатального сбоя нужны `disconnect` и свежий процесс
  `mmain.exe`, по одному на эксперимент. `open_project`/`reload_project`
  после такого сбоя не продолжают сессию, а требуют `disconnect`.
  Несохранённые правки после AV не спасаются: сохраняйте результат до
  `load_model` и перед рискованным переключением.
- **Проект в памяти может отстать от файла.** `export_model_text` и
  `load_model` читают открытый проект в памяти MCP, а `influence` работает
  по снимку IR; сохранение из другого экземпляра `mmain.exe` они не видят.
  `doctor` называет другие процессы `mmain.exe` и расхождение отпечатка
  файла, а `save_project` в тот же или ранее сохранённый файл после чужого
  сохранения отказывает.
  Перед чтением переоткройте проект (`reload_project` или `close_project` +
  `open_project`).
- **Ссылочная субмодель в тексте `createmodel` должна быть одна и последней.**
  Запись `type = "Субмодель", filename=""...prt"` обрабатывается как
  включение файла: записи после неё молча не создаются, вторая ссылка в том
  же тексте даёт `not-compiled`. Это не повтор `filename`: две разные ссылки
  ведут себя так же. Встраивайте содержимое как `subsystem:` или
  импортируйте по одной ссылке, остальные записи до неё. Живые замеры
  10.11.2026.
- **Инструменты языкового слоя исполняют код, переданный клиентом.**
  `run_page_script`, `inject_submodel_script` и `import_model_text` принимают
  текст встроенного языка как есть (у `import_model_text` это декларативная
  запись модели — тоже код языка, не данные): это их назначение (иначе сбор данных и нестандартные операции
  выполнять нечем), а не недосмотр. Границы, которые сервер всё же держит: путь
  файла результата и файла сбора лежит **внутри каталога результатов**, число
  шагов расчёта ограничено таймаутом роста времени, прежний скрипт страницы
  возвращается на место, а ошибки различаются на пять исходов. Сам скрипт
  исполняется внутри `mmain.exe` с правами пользователя — ровно так же, как
  скрипт страницы, запущенный из GUI. Если политика требует меньшего, не
  вызывайте эти инструменты: сборку и выгрузку покрывают `import_model_text` и
  `export_model_text`.

## Установка

```bash
pip install -e ".[test]"
```

Зависимость `simintech-api` берётся из
[`simintech-code`](https://github.com/producedbysavant/simintech-code) по
ревизии: сейчас это вершина ветки `feat/headless-cli-p0`
(`@9c8bb804580b064e8f0c42d1fdb8cdc441745106`): единый headless-исполнитель
`simintech_api.headless` (аренда профиля, Job/группа процессов, изолированная
рабочая копия, журнал и независимая проверка результата), необязательная
группа `com` с `comtypes` и адаптеры CLI/SDB. Ревизия отправлена в origin и
закреплена полным SHA до выпуска.

Базовые файловые и CLI-инструменты работают без `comtypes`. Для живого COM на
Windows поставьте необязательную группу:

```bash
pip install -e ".[com]"         # из дерева разработки
pip install "simintech-mcp[com]"  # из поставки
```

Группа `com` ссылается на `simintech-api[com]` с той же закрепленной ревизией и
не дублирует `comtypes`; при отсутствии `comtypes` `COMClient.connect()` даёт
понятный отказ с указанием этой группы.

Для выпусков политика владельца предпочитает **релизный тег** (`@vX.Y.Z`):

* ruleset `protect-release-tags` в репозитории библиотеки: удаление и
  перезапись тегов `v*` запрещены, bypass-акторов нет;
* **якорь** — комментарий `# sha: <коммит>` над строкой зависимости:
  `check_pins.py` сверяет с ним, во что тег разрешается сейчас, и отказывает
  «ЯКОРЬ НЕ СОВПАЛ», называя обе версии (подмена это или забытый при выпуске
  якорь — решает человек);
* **проверка содержимого**: `__version__` в разрешённом коммите обязан
  совпадать с именем тега — иначе повторяется прежняя ловушка (тег `v0.2.0`
  стоял на коде `0.1.0`, а имя выглядело новее библиотеки), которую якорь не
  ловит по построению.

Пин на полный SHA тоже допустим: такой коммит нельзя передвинуть, а
`check_pins.py` проверяет, что ревизия существует в origin. Ветку `check_pins`
отвергает: её двигают штатно; тег без якоря тоже отказ, ещё до сети; сбой
связи не выдаётся за «мёртвый тег».
Для одновременной правки библиотеки и сервера замените её на path-зависимость:

```toml
simintech-api = { path = "../simintech-code", editable = true }
```

## Запуск

```bash
simintech-mcp                  # stdio
python -m simintech_mcp.server
```

Подключение к Claude Code:

```bash
claude mcp add simintech -- simintech-mcp
# или вручную: { "mcpServers": { "simintech": { "command": "simintech-mcp" } } }
```

## Инструменты

| Группа | Инструменты |
|---|---|
| Подключение | `status`, `disconnect` |
| Проекты | `create_project`, `open_project`, `reload_project`, `save_project`, `close_project`, `set_calc_time` |
| Пакет проектов | `create_pack`, `open_pack`, `close_pack`, `list_pack_projects`, `select_pack_project`, `pack_run`, `pack_step`, `pack_stop` |
| Настройки проекта | `get_project_config`, `set_project_config` |
| Блоки и связи | `add_block`, `remove_block`, `rename_block`, `rename_blocks`, `connect`, `connect_branch`, `connect_ports`, `disconnect_wire`, `list_blocks`, `list_wires`, `apply_edits` |
| CLI без COM | `convert_project`, `run_macro_file`, `run_project_file` |
| Параметры | `get_block_params`, `set_block_param`, `insert_signals`, `remove_signals`, `set_block_size`, `fit_port_blocks`, `fit_value_labels` |
| Расчёт | `run`, `step`, `stop`, `get_time` |
| Сигналы | `list_signals`, `get_signal`, `set_signal`, `export_signal_db` |
| Результаты | `read_output_file`, `summarize_output_file` |
| Текст модели | `export_model_text`, `import_model_text`, `list_annotations` |
| Model IR | `load_model`, `get_model_manifest`, `query_model`, `record_experiment`, `forget_experiment`, `inspect_submodel` |
| SystemSpec | `build_and_verify` |
| Языковой слой | `get_page_script`, `set_page_script`, `get_block_script`, `set_block_script`, `run_page_script`, `inject_submodel_script` |
| Без COM (в т.ч. Linux) | `inspect_project_file`, `project_network_role`, `read_output_file`, `summarize_output_file`, `get_model_manifest`, `query_model`, `record_experiment`, `forget_experiment`, `help_text`, `search_language_functions`, `get_language_function`, `create_pack`, `convert_project`, `run_macro_file`, `run_project_file` |
| Layout | `layout_place`, `fit_view`, `audit_routing`, `check_model_layout`, `set_block_center` |
| Снимок схемы | `save_screenshot` (кадр подгоняется сам; `fit=False` — текущий вид) |
| Справка | `help_text`, `search_language_functions`, `get_language_function` |
| Композиты | `doctor`, `build_model`, `build_and_verify`, `inspect_model`, `simulate`, `format_model` |

Всего инструментов: 81. Видимое ядро в `tools/list`; полный каталог в
`simintech://tools` и через `search_tools`; `SIMINTECH_MCP_DISCOVERY=all`
возвращает все 81.

`record_experiment` прикрепляет запись `experiment-record/1` к снимку по
полным `structure_hash` и `content_hash`. Ledger живёт в памяти сервера,
переживает новый `load_model` и очищается при перезапуске; в нём не больше
100 записей на модель и 8 моделей. Записи читает
`query_model(query="experiments")`, а `query_model(influence)` применяет их;
`forget_experiment` очищает одну запись или пару хешей. Отрицательное
наблюдение не доказывает отсутствие влияния.

**CLI без COM (`convert_project`, `run_macro_file`, `run_project_file`)**
работают через общий `simintech_api.headless`: исходник и sidecar-файлы не
меняются, среда получает изолированную копию задания и временное назначение,
результат независимо проверяется парсером библиотеки и только затем
атомарно публикуется. `convert_project` по умолчанию пишет результат в
каталог результатов (`SIMINTECH_OUTPUT_DIR`) с противоположным расширением;
цель обязана лежать в разрешенном корне записи и вне каталога исходника.
Ответ называет `process_status`, `effect_status`, `publication_status`,
`cleanup_status`, `opid`, код возврата, ревизию, артефакты и лог. Экспертный
макрос `run_macro_file` не переписывается подстановками: без объявленного
доказательства он честно `unverified`; маркер принимается только свежий, с
уникальным `marker_token` и явным `opid`, объявленный `output_path`
подтверждается независимой проверкой формата (`verify_result_file`, например
`.xprt/.xml/.pak`; `.json` проверяется только на синтаксис, а текстовый выход
без ожиданий остаётся `unverified`), а `expected_sha256` проверяется только
вместе с маркером.
`run_project_file` без `end_time` подтверждает результат (`verified`) по
свежему сохраненному выходу и совпавшим `expected_lines`/`expected_text`; при
заданном `end_time` одного файла недостаточно: достигнутое время и причина
останова требуют отдельного валидатора или итогового маркера модели, поэтому
без них результат остается `unverified` и инструмент возвращает ошибку при
объявленных `output_paths`. Занятый профиль или
активная живая COM-сессия дают структурированный отказ без ожидания 120 с и
без завершения чужих процессов; аренда профиля общая с COM-клиентом
библиотеки.

**Файловые рабочие пространства.** `FileWorkspace`/`WorkingRevision` хранят
`origin_path`, изолированную копию `working_path`, снимок `.xprt`,
`revision`/`content_hash` (SHA-256 содержимого и манифеста зависимостей,
`mtime`/`size` только подсказка) и `dirty`. Снимок кэшируется по паре
`(content_hash, revision)`; после подтвержденной публикации кэш и связанные
представления (`project_snapshot`, `model_store`, `page_index`)
обесцениваются, при сбое ревизия помечается `dirty`/`unknown`. Исторические
снимки `model_store` с `bound=False` не затрагиваются. Подтвержденная
конвертация регистрирует выход как рабочую ревизию, поэтому повторный
`load_model(path=...)` берет кэш того же снимка без запуска процесса.
`status` и `doctor` показывают последнюю ревизию и `live=unverified`: состояние
на диске не выдается за живую сессию.

`build_model(spec=...)` принимает Pydantic `ModelSpec`: блоки и субмодели
импортируются текстом, верхнеуровневые провода создаются `connect` по
фактическим портам, затем выполняется раскладка. Провода внутри субмоделей
остаются текстовыми, их геометрию проверяйте снимком. Живой замер
2026-10-18: провода, импортированные текстом на сложной модели, дают веер
диагоналей; порт-ориентированный `connect` даёт чистые маршруты. Подробности:
`simintech://guides/wire-geometry`.

`build_and_verify(spec=SystemSpec)` идёт дальше: компилирует спецификацию до
обращения к COM, собирает модель как `ModelSpec`, читает фактический `.xprt`
и возвращает вердикт `passed`, `partial` или `failed`. `partial` означает
`unknown` или `not_evaluated` и не выдаётся за успех; расчётные `assertions`
без simulate остаются `not_evaluated`. Ответы `query_model` ограничены 200
элементами с `truncated`, а `build_and_verify` считает полные счётчики даже
при усечённом списке.

**Размеры блоков с переменным числом входов (`nport`).** Импорт ставит такому
блоку 32×32 при любом числе входов, и среда размер сама не пересчитывает.
`build_model` и `format_model(mode="place")` подгоняют габариты до раскладки:
высота 16 px на входной контакт, порт посередине строки (по 8 px сверху и
снизу), ширина не уже 32. Смена числа входов у существующего блока:
`set_block_param(block, "nport", N)` пересобирает пины, ставит размер,
нормализует линии и называет наложения; проект должен быть остановлен.
`format_model(mode="sizes")` делает подгонку и нормализацию без расстановки;
при смене ширины центр может сдвинуться на ΔX, чтобы сохранить пин. После
роста высоты нужен `layout_place()`; если блоки двигать нельзя,
`layout_place(normalize_only=True)` или `format_model(mode="normalize")`.
Для длинных цепочек «вход - логика - выход» есть `layout_place(mode="directed")`: полный граф из реестра и выгрузки,
X-порядок, нижний канал обратных связей и отчёт о длинных и обратных рёбрах. Провода он не пересоздаёт; форму проверяйте снимком.
Правило, классы и оговорки: `simintech://guides/block-sizing`.

`create_project` создаёт проект **из шаблона** («Схема модели общего вида»):
проект из `NewProject` не считает — в нём нет расчётного слоя. Результат
удобнее всего снимать блоком «В файл» и читать `read_output_file`: он читает
только каталог результатов (`<временный каталог>/simintech-output`,
переопределяется `SIMINTECH_OUTPUT_DIR`), точный путь печатает `help_text`.

Ресурсы: `simintech://status`, `simintech://project/blocks`,
`simintech://capabilities` (отчёт `simintech-capabilities/1`: режим,
инструменты, маршруты, алиасы и старые операции; машинные формы
`simintech://capabilities/json` и `simintech://capabilities/structure`),
`simintech://blocks/catalog` (классы и имена параметров),
`simintech://language/functions` и `.../<имя>` (реестр функций встроенного
языка: имя, назначение, синтаксис, аргументы — поиск
`search_language_functions`, карточка `get_language_function`),
`simintech://model/checklist` (чек-лист «Оформление модели»: что проверяется
машинно, а что смотрят глазами),
`simintech://guides/block-sizing` (высота 16 px на вход, смена `nport`,
нормализация и наложения),
`simintech://guides/model-ir` (снимок, паспорт, запросы и свежесть
`model_ref`),
`simintech://blocks/contracts` (сводка реестра контрактов и образец
`unknown`) и `simintech://blocks/contracts/<класс>` (контракт одного
класса; полный дамп не выводится),
`simintech://skills` и `simintech://skills/<имя>` (скиллы из `simintech-skill`).
Промпты: `create_pid_model`, `create_rc_chain`.

Отчёт `simintech-capabilities/1` разделяет заявленные операции и фактические
маршруты: у каждого из 81 инструмента и его вариантов args есть backend,
эффект, обработчик, статус `verified`/`unverified`/`unsupported`,
доказательство, ограничения, требуемые контексты и отдельная причина
блокировки режимом (`blocked_by_mode`). Файловые и пассивные маршруты
подтверждены unit-тестами P01; CLI-маршруты подтверждены имитацией headless
процесса в сценарии «диагностика -> конвертация -> Model IR -> расчет ->
результат -> свидетельство» (P01-P05/P09 имитация), но живой запуск
`mmain.exe` и COM-маршруты до стендовых Windows-проб P03-P05/P09/P12 честно
остаются `unverified`. Режим `auto`
исполняет только `verified` маршруты и не подменяет непроверенный маршрут
COM. Запрос отчёта пассивен: пробы, COM и процессы не запускаются, а
неизвестные величины контекста без явного запроса остаются `null`.

## Важное про параметры блоков

Имена параметров короткие и неочевидные: у «Константы» — `a` (не `y0`),
у «Сумматора» - `a` (веса входов; число входов длина массива **не** задаёт,
его меняет `SetPortCount` через `add_block(in_ports=...)`, параметра `xn`
нет).

`SetBlockProp` **не отвергает неизвестное имя**: запись в несуществующий
параметр проходит без ошибки и ни на что не влияет. Поэтому сервер сверяет
имена с каталогом, сгенерированным из реального SimInTech, **до** записи:
неизвестное имя или вычисляемый параметр — отказ со списком известных имён.
Полный список — в ресурсе `simintech://blocks/catalog` и в `get_block_params`.
Если параметр существует, но в каталог не попал, — `allow_unknown=True`
(`allow_unknown_props=True` у `add_block`).

## Работа без SimInTech

Расчёт идёт только на Windows, но сохранённый проект (`.xprt`) разбирается
где угодно: `inspect_project_file` показывает классы блоков, их параметры и
имена блоков. Файл — как и результаты расчёта — должен лежать в каталоге
результатов (`SIMINTECH_OUTPUT_DIR`).

## Переменные окружения

| Переменная | Назначение |
|---|---|
| `SIMINTECH_MCP_BACKEND` | режим исполнения: `auto` (только `verified` файловые, CLI и пассивные маршруты, COM запрещён), `cli`, `file` или переходный `com` по умолчанию |
| `SIMINTECH_MCP_NO_COM` | `1/true/yes/on` запрещает COM и только сужает разрешения: с `auto` сохраняется строгий `auto`, с `file` - `file`, с `cli` и по умолчанию даёт `cli`; `0/false/no/off` снимает запрет; с `com` сочетание - ошибка конфигурации |
| `SIMINTECH_OUTPUT_DIR` | каталог, из которого разрешено читать результаты и проекты; каталог результатов CLI по умолчанию |
| `SIMINTECH_CLI_ROOTS` | дополнительные корни записи CLI через `os.pathsep` |
| `SIMINTECH_TXN_ROOT` | корень изолированных рабочих копий и журнала CLI (по умолчанию под `LOCALAPPDATA`/`~/.local/state`) |
| `SIMINTECH_ARTIFACTS_DIR` | корень архивных артефактов CLI (по умолчанию рядом с корнем транзакций) |
| `SIMINTECH_SKILLS_DIR` | каталог `skills-catalog` репозитория `simintech-skill` |
| `SIMINTECH_MCP_LOG` | журнал вызовов: `stderr` или путь к файлу (по умолчанию выключен) |

## Тестирование

```bash
python3.11 -m pytest tests/unit -q     # без COM, работает и на Linux
flake8 simintech_mcp tests scripts --max-line-length=88 --extend-ignore=E203,W503
mypy
```

`scripts/check_pins.py` — гейт целостности зависимости: до установки проверяет,
что закреплённый в `pyproject.toml` коммит или релизный тег `simintech-code`
существует в origin, что тег разрешается ровно в якорный коммит и что
`__version__` в нём совпадает с именем тега (историю библиотеки пересоздавали,
и мёртвый пин один раз уже уехал в `main`; ловушку «тег на чужом коммите»
якорь не ловит).

Тесты разложены по тем же границам, что и код: `tests/unit/test_<область>.py`,
общие фейки — в `tests/unit/_support.py`. То же проверяет CI
(`.github/workflows/ci.yml`) на push в `main` и на каждый pull request.

Интеграционные тесты живут в `simintech-code` — они проверяют библиотеку и COM.

## Связанные репозитории

- [`simintech-code`](https://github.com/producedbysavant/simintech-code) —
  библиотека `simintech-api`, примеры, справочник встроенного языка SimInTech.
- [`simintech-skill`](https://github.com/producedbysavant/simintech-skill) —
  доменные знания (скиллы) для агента.

## Документация

- [Официальная справка SimInTech](https://help.simintech.ru/) — первоисточник.
  Ключевые разделы: [API](https://help.simintech.ru/27_SimInTech_api/DIR_api.html),
  [командная строка](https://help.simintech.ru/27_SimInTech_api/DIR_komandnaya_stroka.html).
- `docs/roadmap-agentic-ecosystem.md` — состояние экосистемы и планы.
