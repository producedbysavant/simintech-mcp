# Перепроектирование ядра simintech-mcp: COM -> CLI, макросы и скрипты

Дата: 2026-12-20.

Цель: сократить число COM-вызовов в `simintech-mcp`, перенеся чтение,
массовые правки, расчёты и офлайн-операции на CLI `mmain.exe`, макросы,
скрипты страниц/блоков и файловые снимки `.xprt`/`.prt`. Образец и источник
проверенных приёмов: `sitECRT` (`tools/simintech-test-toolkit/runner`) и
`simintech_api` (`cli_runner.py`, `core/script_bridge.py`, `model_operations.py`).

## 1. Что показала разведка

### 1.1 STT и ядро sitECRT

- CLI-прогон STT запускает `mmain.exe /silentmode /macros <macro.txt>` на
  уникальной копии проекта `<stem>__stt_<8hex>.prt` рядом с исходным `.prt`
  (чтобы работали относительные ссылки `.mgr`/`.db`).
- Макрос: `initialization ... end;`, `openproject`, барьер готовности по
  `getprojectdataptr(prjid, "hmax")`, задание `hmax`/`hmin`/`endtime` через
  `~(ptr) = ...`, `initproject`, чтение входов через `loadtab`, цикл
  `runprojectto(prjid, k*step)` с барьером по сигналу `time`, `closeproject`.
- Обмен с Python идет файлами: `_case.json`, `_inputs.txt`, `_expected.txt`,
  `_actual.txt`, маркер `_actual.done`, `_verdict.log`, `_mmain.log`.
- Готовность файла проверяется содержимым и маркером; `PermissionError` на
  Windows означает «еще не готово», а не ошибку.
- Процесс принадлежит запуску: job/дерево процессов, поиск осиротевших по
  уникальному имени макроса, `taskkill /F /T`, подавление WER через
  `SetErrorMode`, вывод в cp1251/cp866/utf-8. Код возврата не является
  доказательством успеха (`mstarter` возвращает 0 до исполнения; на выходе
  возможен `0xC0000005`/`0xC000041D`).
- `export_xprt`: `mmain.exe /silentmode <project> /saveas <out.xprt>` без COM.
- Пакеты: `/packmacros`, `/runall`, `/select`, `/selectpack`; `.pak` работает
  в CLI `/start /run /exitonstop`.
- Замеры STT: testCUT 2.1-2.5 с CLI против 11.5 с COM; пачки на 8+ кейсах
  дают 1.2-2.6x; рабочие наборы CLI быстрее COM в 1.6-12 раз; векторные и
  `vm-sit-static`/faults остаются на COM.
- Граница CLI/COM в STT описана `capabilities.py`: если хотя бы один кейс
  требует COM, весь набор идет через COM.

### 1.2 Текущий simintech-mcp

- Один COM-поток (`ThreadPoolExecutor(max_workers=1)`), `COM_CALL_TIMEOUT=120`,
  межпроцессный мьютекс `Local\sitECRT-com-session`, `session._client/_project`,
  `SessionOwnership.OWNED`.
- Много O(B) COM-вызовов на страницу: `page.get_blocks()` = `SetCurrentPage` +
  `GetPageObjectCount` + `GetPageBlockId` + `ClassName` + `Name` на каждый
  блок/линию (примерно `2 + 3B + 2W`). `resolve_block` делает полный скан
  страницы (около `2 + 4B + 2W`) и повторяется в `fit_value_labels`,
  `inspect_model`, `rename_blocks`, `signal_table`.
- `layout_place` сканирует страницу дважды; `list_wires` дважды;
  `remove_block` четыре скана плюс контур; `get_block_params` читает свойства
  по одному COM-вызову; `fit_port_blocks` обходит страницы контуром на
  каждую; `rename_blocks` делает до `2N` контуров; `check_model_layout` и
  `audit_routing` читают геометрию COM-ом и отдельно контуром.
- `ensure_project`/`ensure_client` на каждый вызов делают пробный
  `GetProcessID`.
- Уже есть механизмы, которые надо расширить:
  - `ScriptBridge`: `SetPageScript` + `ProjectStart`/`ProjectRun`/`ProjectStop`
    + маркеры (`CTX_BEGIN`/`CTX_END`) + возврат прежнего скрипта; около 13
    COM-вызовов плюс опрос времени.
  - `run_page_script_init` (режим метаданных) около 12 COM-вызовов без
    опроса времени.
  - `snapshot_xprt`: один `SaveProjectXML` + локальный разбор; уже
    используется в `get_block_script`, `list_annotations`, `model_ir`.
  - `export_model_text`/`import_model_text`, `set_page_script`,
    `insert_signals`, `rename_*`, `c_blocks` идут контурами.
- В `simintech_api` уже есть `CLIAdapter` (`/silentmode`, `/macros`, `/saveas`,
  `/start /run /runstep /exitonstop`, `/setparameter`, `/saverestart`,
  `/loadrestart`, `/gencode`, `/cgsetoutdir`, `/projmacros`, `/close /exit`,
  `mstarter macros`), но в MCP он не выведен как инструменты. В справке
  поставки найдено 66 опций `mmain.exe`, включая `/packmacros` (подтвержден
  живьем, но отсутствует в справке), `/cgloadconfig`, `/cg*`, `/runall`,
  `/select`, `/selectpack`.
- Ограничения, которые нельзя обходить молча: `SetCurrentPage` имеет зону
  AV/деградации сцены; `removeprimitiv` блока нельзя сочетать с
  `createmodel` в одном прогоне; предел длины скрипта страницы около 5 КБ;
  общий профиль `%LOCALAPPDATA%\DCAD` (`cgen.xml`/`stgen.xml`); `mmain.exe`
  остается GUI-процессом и в Session 0 зависает; `/projmacros` на живом
  SimInTech не работает; `/setparameter` и `/saveas` ненадежны с пробелами;
  `ClosePack(-1)` роняет mmain; `TDataDescriptor` и пошаговое внешнее
  управление остаются COM.

## 2. Главное архитектурное решение

COM и CLI не взаимозаменяемые транспорты к одному живому проекту. Это два
режима владения общим профилем SimInTech:

- `COM_LIVE`: один принадлежащий серверу `mmain.exe` (`-Embedding`), в
  котором открыт живой проект;
- `CLI_BATCH`: одноразовый `mmain.exe /silentmode`, работающий только с
  копией проекта.

Пока не доказана изоляция профиля на процесс, одновременно может работать
только один принадлежащий MCP `mmain.exe`. Поэтому:

1. CLI не работает рядом с живой COM-сессией: перед CLI живой COM-процесс
   останавливается (с транзакционным снимком несохраненных правок), после
   чего сессия может быть восстановлена.
2. CLI никогда не меняет исходный `.prt` напрямую: изменения идут в копию,
   проверяются и только потом фиксируются одним атомарным шагом.
3. Чужой `mmain.exe` не завершается никогда. Владение подтверждается PID,
   временем создания и токеном запуска; неизвестное владение = отказ.
4. Успех определяется проверенным артефактом/эффектом, а не кодом возврата.

Второе направление не зависит от CLI: внутри живой COM-сессии COM-вызовы
сокращаются кэшем `PageIndex`, снимком `ProjectSnapshot`, батчевым контуром
`ContourBatch` и проверкой живости процесса средствами ОС вместо
`GetProcessID`.

## 3. Слои и модули

### 3.1 Доменные контракты

Не зависят от COM, Windows и MCP:

- `WorkspaceId`, `Revision`, `SnapshotRef`;
- `OperationId`, типизированные операции и `Effect` (чтение, изменение,
  расчёт);
- `RuntimeKind`: `com_live`, `headless_copy`, `file_only`;
- `MechanismKind`: `com_api`, `page_script`, `macro`, `file`;
- `OperationResult`: данные, предупреждения, происхождение, ревизия основы,
  артефакты, `txn`-исход;
- логические ссылки на объекты (путь страницы, имя, локальный ключ); COM id
  не пересекают границу среды исполнения.

### 3.2 Рабочие пространства

- `LiveWorkspace`: проект в COM, поколение изменений, признак несохраненных
  правок, путь и отпечаток файла;
- `FileWorkspace`: файл, ревизия содержимого, режим только чтение/запись;
- `SnapshotWorkspace`: временный снимок разовой операции.

`ProjectView` строится из снимка и обслуживает чтения (`get_blocks`,
`get_wires`, свойства, геометрия, порты, подписи, скрипты) вместо разрозненных
COM-сканов и ручного реестра `WIRES`. Кэш инвалидируется ревизией; успешная
запись увеличивает поколение, неопределенный результат помечает снимок
сомнительным.

### 3.3 Адаптеры исполнения

- `engine/arbiter.py`: аренда профиля и режимов (`COM_LIVE`, `CLI_BATCH`),
  lease и переходы, совместимость с `Local\sitECRT-com-session`; мьютекс
  берется и отпускается потоком-владельцем, а не COM-потоком.
- `engine/processes.py`: снимок процессов, классификация владения
  (`OWNED_COM`, `OWNED_CLI`, `OWNED_STALE`, `FOREIGN_GUI`,
  `FOREIGN_ACTIVE`, `FOREIGN_STALE`, `UNKNOWN`), Job Objects с
  `KILL_ON_JOB_CLOSE`, запуск приостановленным с включением в job, точное
  завершение дерева, классификация кодов выхода.
- `engine/staging.py`: транзакционные каталоги и копии проектного пакета
  (`.prt` + `.mgr` + `.db` и явные зависимости), безопасные ASCII-имена,
  защита путей (`resolve_inside`, запрет symlink/junction/UNC), атомарная
  замена одного файла.
- `engine/macro.py`: типизированный `MacroBuilder`, проверка имен и
  экранирование, кодировка cp1251/utf-8, маркеры и `opid`.
- `engine/cli_backend.py`: запуск `/silentmode /macros`, `/saveas`,
  `/packmacros`, `/start /run /runstep /exitonstop`, `/gencode`, `/runall`,
  ожидание маркеров, дедлайн, отмена, сбор доказательств результата.
- `engine/txn.py`: стадии `PREFLIGHT -> SNAPSHOT -> DRAIN_COM -> STAGE ->
  RUN -> VERIFY -> COMMIT -> REOPEN -> CLEANUP`, compare-and-swap для
  файлового пространства, журнал восстановления, исходы `Outcome`.
- `simintech_mcp/execution/`: `contracts.py`, `capabilities.py`, `planner.py`,
  `service.py`, `workspaces.py`, `views.py`, `runtimes/{com,headless,file}.py`,
  `mechanisms/{com_api,macro,page_script}.py`.
- Общие низкоуровневые примитивы (поиск установки, job/процессы, копии,
  протокол маркеров, макросы, аренда профиля) стоит вынести в `simintech_api`
  (`headless/*`, `profile_lease.py`) и перевести STT на них, чтобы не было
  двух несовместимых моделей владения процессом.

### 3.4 Выбор плана

`ExecutionPlanner` выбирает пару «среда + способ» по операции, а не один
режим на весь набор, как `select_engine` STT:

1. Семантика: нужна ли живая память, текущее модельное время, право менять
   проект, интерактивный рабочий стол.
2. Возможности конкретной версии SimInTech для выбранного механизма.
3. Безопасность: опасные операции только в одноразовой копии.
4. Стоимость: один снимок на серию чтений дешевле повторных COM-вызовов;
   один короткий COM-вызов может быть дешевле запуска mmain.

Отказ обязателен, если подходящей среды нет; для изменяющих операций
запрещен молчаливый переход на другой механизм, для чтений переход
допустим с указанием происхождения.

## 4. Модель процессов и транзакций

### 4.1 Процессы и аренда

- Существующий мьютекс `Local\sitECRT-com-session` и файл владельца с PID
  сохраняются для совместимости; дополнительные поля пишутся в соседний
  `sitECRT-com-session.state.json`.
- COM-сессия берет аренду до `CreateObject` и держит до `disconnect`.
  Headless-запуск берет ту же аренду на время процесса. Чистый разбор файла
  без mmain аренду не берет.
- Занятая аренда у headless-операции: структурированный отказ
  `profile_busy` с видом владельца, без ожидания 120 с и без второго mmain.
- Замок не отпускается, пока жив хотя бы один принадлежащий нам `mmain.exe`.
- `taskkill /T` и поиск по уникальному имени макроса - только аварийный
  запасной путь после сверки PID/времени создания/токена; убийство по имени
  `mmain.exe` или по одному PID запрещено.
- `SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX |
  SEM_NOOPENFILEERRORBOX)` перед запуском дочерних процессов.

### 4.2 Копии и файловый протокол

- Копия рядом с исходным `.prt` (`<stem>.sitmcp-<opid>.prt`, префикс не
  `__stt_`, чтобы очистка STT не трогала файлы MCP), вместе с `.mgr`/`.db`;
  уникальный токен запуска в имени/командной строке.
- Артефакты транзакции: манифест, макрос, stdout/stderr, маркеры, хэши и
  журнал стадий в каталоге `%LOCALAPPDATA%\simintech-mcp\txn\<opid>`.
- Уборка только по строгому шаблону имени и манифесту, при отсутствии
  живого lease/PID; возраст файла сам по себе не доказательство остатка.
- Результат пишется во временный файл и переименовывается в финальный маркер;
  маркер содержит `opid`, статус и хэш. `PermissionError` = «не готово».
- Входы/выходы передаются файлами; макросы строятся из фиксированных
  шаблонов, пользовательские строки не конкатенируются; имена проверяются
  регулярным выражением; вывод декодируется cp1251 -> cp866 -> utf-8.

### 4.3 Транзакции и частичный сбой

Классы операций: `OFFLINE_READ`, `OFFLINE_MUTATE`, `ISOLATED_RUN`,
`SESSION_MUTATE`.

- Перед переходом в CLI при живой сессии состояние проекта сохраняется в
  транзакционный снимок через COM (не в пользовательский файл); исходный
  файл не меняется. Если снимок или остановка COM не удались, CLI не
  запускается.
- Несохраненные COM-правки не сбрасываются и не записываются на диск ради
  копии; при наличии живого времени/состояния решателя CLI-переход
  запрещен без явного подтверждения сброса.
- Изменение копии фиксируется compare-and-swap: проверка неизменности
  исходного файла с момента снимка, временный файл, проверка, атомарная
  замена одного файла. Для живого проекта автоматическое применение
  запрещено: результат либо применяется типизированными операциями, либо
  открывается новым процессом, либо остается артефактом.
- Многофайловая замена (`.mgr`, `.db`) не коммитится автоматически.
- Исходы: `OK`, `OK_ALREADY_APPLIED`, `REFUSED_PRECONDITION`,
  `FAILED_ROLLED_BACK`, `FAILED_NO_COMMIT`, `COMMITTED_NOT_REOPENED`,
  `COMMITTED_UNCERTAIN`, `UNKNOWN`; машинная строка `txn: {...}` с `opid`,
  стадией, временем, PID и журналом.
- `COMMITTED_UNCERTAIN`/`UNKNOWN` всегда ошибка с запретом автоматического
  повтора; повтор с тем же `opid` возвращает `OK_ALREADY_APPLIED`.
- Восстановление при старте под замком по журналу намерений и хэшам старого/
  нового файла; CLI-операция автоматически не перезапускается.

### 4.4 Таймауты и отмена

- Один монотонный `deadline` на операцию, бюджеты стадий с резервом на
  остановку и фиксацию; `COM_CALL_TIMEOUT` остается пределом отдельного
  COM-вызова, CLI-прогон под ним не находится.
- Ожидание замка, опрос маркеров, проверка живости PID и прогресса
  (heartbeat) отменяемы; стадия `COMMIT` неотменяема.
- Автоповтор разрешен только до запуска или после доказанного отсутствия
  эффекта; неполный прогон начинается с новой копии.
- Лимиты проверяются до запуска: размер проектного пакета, число файлов,
  длина макроса, число элементов пачки, объем читаемых артефактов.
- COM-поток не участвует в ожидании CLI: CLI идет в отдельном исполнителе,
  зависший CLI не блокирует MCP-транспорт.

## 5. Сокращение COM внутри живой сессии

1. `PageIndex` (`page_index.py`): один проход `GetPageObjectCount`/
   `GetPageBlockId`/`ClassName`/`Name` на страницу, O(1) поиск по имени и id,
   кэш по `(project_id, generation, page_id)`, инвалидация на мутациях.
2. `ProjectSnapshot` (`project_snapshot.py`): один `SaveProjectXML` на серию
   чтений, разбор `ModelIR`/`.xprt` (свойства, геометрия, порты, провода,
   ветви, подписи, скрипты). Снимок видит несохраненные правки живого
   проекта. Для больших файлов - потоковый разбор и лимиты.
3. `ContourBatch` (`contour_plan.py`): типизированные операции
   (`SetProp`, `SetPropFormula`, `SetPropAsString`, `SetPosition`,
   `InitObject`, `Rename`, `NormalizeWire`) одним контуром на пачку с
   маркерами и readback, разбиение по `budget_chars`; запрет сочетания
   создания и `removeprimitiv` в одном прогоне.
4. Проверка живости процесса средствами ОС (дескриптор/время создания/PID)
   вместо `GetProcessID` на каждый вызов; COM-проба только как fallback.
5. Меньше переключений `SetCurrentPage`: страница задается один раз на
   пачку, обходы идут по снимку, после `save_project`/серии `removeprimitiv`
   при необходимости `reload_project`.

## 6. Миграционная карта и волны

Обозначения: B блоки, W линии, P свойства, K запрошенные блоки, C контур,
S один `SaveProjectXML`.

### Wave 0: кэш и устранение дублирующих сканов

- `PageIndex`: `resolve_block`, `block_by_id`, `_page_has_block_id`,
  `_page_wire_ids`, `list_blocks`, `get_block_params`, `list_wires`,
  `layout_place` (убрать второй `get_blocks`), `remove_block`,
  `fit_value_labels_page`, `rename.py`, `signal_table.py`,
  `page_script.object_names`, `terminal_layout`, `model_text_parse`,
  `check_model`/`layout_geometry`.
- Ожидаемый эффект: `inspect_model`/`fit_value_labels` из O(K*B) в O(K+B);
  один скан страницы на вызов; 25-90% сокращение на повторных/составных
  операциях.
- Критерии: не более одного перечисления страницы на вызов; тесты считают
  вызовы фейкового клиента.

### Wave 1: read-only через один снимок `.xprt`/контур

- `ProjectSnapshot`: `get_block_params` (1 `SaveProjectXML` вместо
  `2+4B+2W+P`), `inspect_model`, `list_wires` с концами, `check_model_layout`,
  `audit_routing`, планирование `fit_*`, экспорт модели без второго контура,
  `load_model` (один снимок), `get_page_script` (пилот), рамка
  `screenshot`/`fit_view`, `list_signals` через `ExportDBToXML` (пилот).
- Критерии: модельное время не меняется; `get_block_params` <=1 снимок;
  `check_model_layout`/`audit_routing` 1 снимок и 0 контуров при паритете;
  расхождения снимка и COM перечислены явно.

### Wave 2: батчевые правки одним контуром/макросом

- `ContourBatch`: `rename_blocks` (пачки, readback, откат; 31 блок <=3
  контуров вместо 62), `signal_table` (снимок + 1 контур записи),
  `layout_place`/`set_block_center`/`terminal_layout` (план по снимку + один
  контур позиций + пост-снимок), `fit_port_blocks`/`fit_value_labels`
  (контур только на измененные страницы), `remove_block` (2 прохода),
  `import_model_text` (1 контур + пост-снимок).
- Критерии: `insert_signals` 1 контур; `layout_place` >=80% сокращения COM;
  `fit_value_labels` 0 контуров на неизмененной странице; сохранены запрет
  при расчете, возврат скрипта и запреты create+remove.

### Wave 3: офлайн CLI-движок

- `cli_engine.py`: `/silentmode`, `/macros`, `/packmacros`, `/saveas`,
  `/start /run /runstep /exitonstop`, `/gencode` + `/cg*`, `/runall`;
  копии рядом с `.prt`, маркеры, PID, проверка артефактов, очистка.
- Инструменты: `convert_project` (`.prt` <-> `.xprt` через `/saveas`, 0 COM),
  `run_project_file`/`simulate_file`, `sweep_parameters`, `generate_code`,
  `run_pack_file`, `run_macro_file`, `capabilities`.
- Критерии: 0 COM-вызовов; нет осиротевших своих процессов; отказ при
  live/dirty/`file_changed`; `/gencode` без лицензии - понятный отказ.

### Wave 4: сквозной новый API

- `ModelService` над `PageIndex` + `ProjectSnapshot` + `ContourBatch`;
  `apply_edits`, `list_connections`/`list_wires(include_ends=True)`,
  `capabilities` (инструмент и ресурс); старые инструменты остаются
  обёртками с прежними именами и аргументами.
- Критерии: полное покрытие `capabilities`; `apply_edits` дает тот же
  `.xprt`, что старые инструменты; старые контрактные тесты зелены.

### Сводка по отдельным инструментам

| Инструмент / группа | Сейчас | Целевой путь | Ожидаемый эффект |
|---|---|---|---|
| `resolve_block`, `block_by_id`, `list_blocks` | скан страницы на каждый поиск | `PageIndex` + кэш | O(1) поиск, 25-90% |
| `get_block_params`, `inspect_model` | `resolve_block` + P COM-чтений свойств | `ProjectSnapshot` (1 `SaveProjectXML`) | до 99% COM |
| `list_wires` | два скана | `PageIndex` + снимок концов | 1 скан + концы без контура |
| `remove_block` | 4 скана + контур + repaint | индекс/снимок до + 1 контур + снимок после | 4 скана -> 2 |
| `layout_place`, `set_block_center` | 2 скана, `get_size`/`set_center` на блок, W NormalizeWire | снимок + план Python + 1 контур позиций + нормализация | 80-99% |
| `fit_port_blocks`, `fit_value_labels` | контур на страницу + поиск на подпись | один снимок всего проекта + контур только на изменения | 80-99% |
| `rename_block(s)` | до 2N контуров | пачки в одном контуре + readback/откат | 95-99% |
| `insert_signals`/`remove_signals` | 2 контура | снимок + 1 контур записи + initobject | 2 -> 1 контур |
| `check_model_layout`, `audit_routing` | COM-геометрия + контур | полностью по снимку, контур только fallback | 95%+ |
| `list_signals` | `GetProjectSignalList` + N COM | `ExportDBToXML` + `SignalDatabase.from_xml` | N -> 1 COM |
| `run`/`step`/`simulate` | COM-шаги живого проекта | живое остаётся COM; офлайн-прогон/свип через CLI | офлайн 0 COM |
| `load_model`, `inspect_submodel` | COM `SaveProjectXML`/OpenProject | снимок из памяти или CLI `/saveas` + разбор | 1 COM или 0 |
| `screenshot`, `fit_view` | скан + контуры | рамка из снимка; снимок контуром; офлайн - CLI | чтение O(B) -> 1 снимок |
| `export_model_text`/`import_model_text` | 2-3 контура + сканы | экспорт 1 контур, импорт 1-2 контура + пост-снимок | 50-70% |

## 7. Что остается COM

| Граница | Причина | Объявление в capabilities |
|---|---|---|
| Живой проект, несохраненные правки, текущая страница | CLI читает диск; `.xprt` не несет COM id | `live_required`, CLI запрещен |
| `run`/`step`/`stop`/`get_time` живого проекта | пошаговый внешний контроль и опрос времени | `live_required`; у `simulate` есть офлайн-режим |
| `TDataDescriptor` (`get_signal`/`set_signal`, массивы) | VT_RECORD только через COM | `com_only_reason="TDataDescriptor"` |
| Типизированные ошибки, `ComCallError`, `hr`, фатальный AV | CLI дает rc/cp1251-текст, контур не дает hr | `com_only_reason="typed errors"` |
| `SetPageScript` в живом проекте | единственный способ установить скрипт и вернуть прежний | `backends=("contour","com")` |
| Создание блоков/линий в живом проекте | семантика пинов, модальные окна, AV create+remove | `backends=("com","contour")`, `requires_stopped` |
| `save_project` грязного живого проекта | `FormShow`, атомарная замена, защита файла | `live_required`; отдельно `convert_project` через CLI |
| `screenshot` живого окна | окно принадлежит процессу | `backends=("contour","com")` |
| Пакет в живой сессии | нестабильные id, `ClosePack(-1)` | `live_required`; файловый `.pak` - CLI |
| Внешние субмодели через `OpenProject` | живая сессия; `.prt` бинарный | `backends=("cli","com")` с fallback |

Схема `capabilities.py`: `Backend`, `OperationCapability(operation, backends,
live_required, live_allowed, requires_stopped, shifts_model_time,
resets_model_time, writes_model, script_budget_chars, needs_license,
com_only_reason, limitations)`, `select_backend`, `unsupported_for_cli`,
`select_simulation_engine`, `capabilities_report`. Правила: live+dirty -
CLI запрещен; `state != 0` - контур запрещен; `file_changed` - CLI по старому
файлу запрещен. Ресурс `simintech://capabilities` и строки в `doctor`:
версия установки, доступные среды, занятость профиля, состояние рабочего
стола, причины недоступности.

## 8. Тестирование и приемка

Unit без COM (фейки в `tests/unit/_support.py`):

- `test_page_index.py`: один проход, O(1), приоритет имени над id, пара
  памяти, инвалидация;
- `test_project_snapshot.py`: фикстуры `.xprt`, паритет свойств/геометрии/
  портов/проводов/подписей/скриптов, один `save_xml`, нет файла - отказ;
- `test_contour_plan.py`: пачки `rename_blocks`, порядок temp/final, откат,
  `setpropformula` до `setprop`, запрет create+remove;
- `test_capabilities.py`: полнота реестра, выбор backend, `unsupported_for_cli`;
- `test_cli_engine.py`: аргументы с пробелами/ключами, cp1251, таймаут,
  отсутствие артефакта, ненулевой rc `closeapp` при готовых файлах, копии,
  чужие PID, маркеры макроса;
- `test_layout_and_fits_budget.py`: бюджеты вызовов `layout_place`,
  `list_wires`, `remove_block`, `signal_table`, `fit_*`; обновить
  `test_dependency_contract.py`, `test_surface*.py`, `test_resources.py`.

Живые пробы на Windows (локальный Python из WSL, `PYTHONUTF8=1`,
`PYTHONDONTWRITEBYTECODE=1`, лог в файл, процессы mmain снимает только
владелец по PID):

1. Паритет `.xprt` и COM по свойствам, геометрии, портам, проводам/ветвям,
   подписям, скриптам на малой, средней и крупной моделях.
2. Снимок при состояниях 0/1/3/7, после несохраненной правки, после
   `save_project`, до/после `repaint`; нужны ли `get_state`/`show_form`;
   сдвиг времени.
3. Контурные записи: `setobjpoint`/`setprop` против `set_center`;
   `setpropformula`+`setprop` против `SetBlockProp`; `initobject`; блоки
   субмодели по id.
4. Предел длины скрипта (безопасный бюджет), обрыв и частичное применение.
5. `SetCurrentPage`: отсутствие лишних переключений, деградация после
   удалений/сохранения.
6. CLI: симуляция, макрос `runprojectto`, `/packmacros`, `/runall`, `/saveas`
   `.prt` <-> `.xprt`, `/gencode` с лицензией/без, `/macros` без `closeapp`,
   параллельный свип, rc `closeapp`, отсутствие осиротевших процессов.
7. CLI при открытой COM-сессии: конфликт профиля/файлов.
8. `ExportDBToXML` против `GetProjectSignalList`; `list_signals` без базы.
9. Замеры до/после: COM-вызовы по методам, контуры, `SaveProjectXML`,
   размер `.xprt`, время, изменение модельного времени.

Целевые ориентиры: Wave 0 - нет повторных сканов; Wave 1 - `get_block_params`
<=1 снимок, `check_model_layout`/`audit_routing` 1 снимок и 0 контуров;
Wave 2 - `rename_blocks(31)` <=3 контуров, `insert_signals` 1 контур,
`layout_place` <=1 снимок + 1 контур + 1 пост-снимок и >=80% сокращения COM,
`fit_value_labels` 0 контуров на неизмененной странице; Wave 3 - 0 COM, нет
осиротевших процессов, свип быстрее не менее чем в 2 раза на 4+ кейсах.

## 9. Риски и открытые вопросы

- Общий профиль `%LOCALAPPDATA%\DCAD`: без доказанной изоляции профиля
  параллельные CLI-прогоны и одновременная живая COM-сессия запрещены.
  Изоляцию профиля надо проверять отдельной пробой (лицензия, библиотеки,
  `cgen.xml`/`stgen.xml`).
- Session 0 и GUI: `mmain.exe` остается GUI-приложением; без
  интерактивного сеанса среда объявляет `desktop_unavailable`, файловый
  разбор продолжает работать.
- Неполнота `.xprt`/текста модели как эквивалента проекта: применение
  результата в живой проект не делается заменой файла; паритет форматов
  проверяется пробами.
- Ограничение длины скрипта страницы около 5 КБ: пачки с `budget_chars`,
  readback и разбиение; превышение - отказ до записи.
- `removeprimitiv` + `createmodel` в одном прогоне, `SetCurrentPage` AV,
  `ClosePack(-1)`: остаются запретами/ограничениями среды, переносятся в
  capabilities.
- Расхождения, требующие закрытия до миграции:
  - `br_writeln` объявлена в `build_probe_script`, но не в
    `build_page_script`, хотя контурные инструменты и документация обещают ее
    в контурных телах - проверить живым прогоном;
  - `/cgloadconfig` в справке с одним слэшем, в `automation/cli.md` и
    `code_generate.bat` с двумя (`//cgloadconfig`); `CLIAdapter` не
    реализует ни один;
  - `CLIAdapter` не снимает дерево процессов и не фильтрует `mmain.exe` по
    командной строке;
  - CLI-раннер STT не берет `Local\sitECRT-com-session`, поэтому наш замок не
    защищает от его одновременного CLI-запуска; нужен второй барьер по
    проверке чужих headless-процессов.
- Новые инструменты (`convert_project`, `run_project_file`, `sweep_parameters`,
  `generate_code`, `run_pack_file`, `run_macro_file`, `capabilities`) требуют
  отдельного решения по именам и видимости в `CORE_TOOLS`/`search`.

## 10. Рекомендуемый первый шаг

Начать с Wave 0 (PageIndex, устранение дублирующих сканов, проверка живости
без `GetProjectID`) и Wave 1 (ProjectSnapshot для read-only инструментов):
это дает наибольшее сокращение COM-вызовов при низком риске и не требует
переделки модели владения процессами. Параллельно оформить `capabilities.py`
и новые границы CLI/COM; офлайн CLI-движок и транзакционную фиксацию
внедрять после живых проб паритета `.xprt`/COM и модели процессов.

## 11. Сценарий без COM: аудит и план

> **Статус на 28.12.2026.** Актуальный план без-COM ядра:
> [2026-12-28-cli-no-com-core.md](../plans/2026-12-28-cli-no-com-core.md).
> Разделы 11.1-11.3 сохранены как исходный аудит; при расхождении приоритет у
> плана от 28.12.2026.

Отдельный анализ показал, что полностью без COM сегодня подтверждены:

- чтение и разбор `.xprt`, `.pak`, `.tbl`, `.dbconf` и файлов результатов;
- `mmain.exe /silentmode <prt> /saveas <xprt>` (экспорт `.prt` в `.xprt`);
- расчёт существующего `.prt` через `mmain.exe /silentmode /macros` по
  образцу STT (`openproject`, `getprojectdataptr`, `loadtab`, `initproject`,
  `runprojectto`, барьер по `time`, `closeproject`);
- чтение результатов блока «В файл» и сводок по файлу;
- создание `.pak` как текстового файла.

Не подтверждены без COM и требуют живых проб:

- редактирование существующего `.prt` макросом с `saveproject` и
  последующей проверкой файла;
- установка или замена скрипта страницы без COM (в языке нет
  `setpagescript`; `SetPageScript` есть только в COM; кандидаты:
  `setprop` на странице, `createmodel` с полем `script`, правка
  `<page><script>` в `.xprt` с round-trip);
- `savescreenshot` схемы вне скрипта страницы (`savescreenshot` помечен
  `graphics_only:true`); `savegraphicscreenshot*` снимает графики, а не схему;
- `savemodeltofile`/`createmodel` в `/macros` (живые замеры есть только для
  скрипта страницы);
- обратная конвертация `.xprt -> .prt` через `/saveas`;
- произвольные скалярные сигналы модели в файл без блока «В файл»
  (`getprojectdataptr` + `createfile/writelnutf8` в макросе: частично
  подтверждено, требует пробы по именам и массивам);
- кодогенерация `/gencode` без лицензии;
- `createblock`/`createwire`/`setobjpoint`/`setprop` в макросе: язык их
  объявляет (`graphics_only:false`), но нужен id объекта, а `findobjectbyname`
  и `getmainpageid` помечены `graphics_only:true`; контекст макроса зависит
  от формы запуска (`/macros` без проекта, с проектом, `/packmacros` по
  `.pak`), это надо снять пробой. Вендорский пример `-packmacros` вызывает
  `createprimitiv`, хотя отдельная проба `/macros` дала «функция не найдена».

Контексты языка различаются: макрос (`/macros`), скрипт страницы (ставится
COM `SetPageScript` или GUI), скрипт блока «Язык программирования»
(транслируется в C). Нельзя считать их взаимозаменяемыми.

### 11.1 Целевой режим `no-COM`

- `SIMINTECH_MCP_BACKEND=auto|com|cli|file` и `SIMINTECH_MCP_NO_COM=1`
  (ограничение только сужает разрешения: с `auto` сохраняет строгий `auto`, с
  `file` - `file`, с `cli` и по умолчанию даёт `cli`), конфликт
  `com + NO_COM` - ошибка конфигурации.
- В `cli` запрещены `COMClient`, `CreateObject`, `-Embedding` и
  COM-сессии; разрешены только `cli_headless`, `macro`, `file_only`.
  `session.ensure_client/ensure_project/ensure_pack` сразу отказывают с
  причиной, а `runtime.com_threaded` не отправляет вызов в COM-поток.
- В `file` дополнительно запрещён запуск `mmain.exe`: только чтение `.xprt`
  и чистые вычисления (Linux/WSL).
- `FileWorkspace`: `origin_path` (не меняется до явного сохранения),
  `working_path` (рабочая копия рядом с исходником, чтобы работали
  относительные ссылки `.mgr`/`.db`), `snapshot_path` (`.xprt`-снимок
  текущего состояния), `revision`/`hash`, `dirty`. Каждая правка:
  `stage copy -> macro/page-script -> marker/post-snapshot -> atomic replace`.
- `ExecutionPlanner` в no-COM никогда не возвращает COM/contour/page-script;
  недоступность CLI/рабочего стола/профиля - отказ, а не переход на COM.
  В `auto` изменяющие операции по-прежнему не переключаются на CLI молча.
- Аренда профиля `Local\sitECRT-com-session` берётся и отпускается в одном
  потоке-исполнителе вокруг одного CLI-запуска; занятый профиль - отказ
  `profile_busy` без ожидания 120 с; чужой `mmain.exe` не завершается.
- Схема операций без COM:
  - открытие `.prt` в `cli`: копия + `/saveas` в кеш `.xprt` + разбор
    `ProjectSnapshot`; `.xprt` - сразу файлом; `.prt` в `file` - отказ;
  - создание проекта: копия вендорского шаблона (без COM), изменение
    `endtime` макросом/`.xprt` с пост-проверкой;
  - чтение: `ProjectSnapshot` из `working_path`/`snapshot_path`; адресация
    по именам/страницам вместо COM id;
  - редактирование: макросы `setprop`/`setpropasstring`/`setpropformula`/
    `setobjpoint`/`initobject`/`createblock`/`createwire` с маркерами и
    пост-снимком; скрипт в `.xprt` через обратный кодек только после
    round-trip пробы; `removeprimitiv` и `normalizewire` - после проб;
  - сохранение: атомарная замена `working_path`, смена формата через
    `/saveas` с проверкой артефакта; `save_project(visible=True)` без
    подтверждения `setprojectvisible` - отказ/предупреждение;
  - расчёт: `/silentmode /start /run /exitonstop`, макрос `runprojectto` с
    барьером по `time` и записью результатов через `writelnutf8`;
    `step`/`stop`/`get_time` живого проекта - COM-only;
  - `list_signals`/`export_signal_db`: `dbexporttoxml` в макросе +
    `SignalDatabase.from_xml`;
  - `check_model_layout`/`audit_routing`: по `ProjectSnapshot`; неполные
    данные - `not_evaluated`;
  - `screenshot`: одиночный `savescreenshot` после пробы, `hires`/`zoom`
    без окна не обещать.

### 11.2 Что в no-COM отказывает

`run`/`step`/`stop`/`get_time` живого проекта, `get_signal`/`set_signal`
(`TDataDescriptor`), живой пакет (`open_pack`/`pack_run`/`pack_step`),
`remove_block`/`disconnect_wire` до живых проб, установка скрипта страницы
для `.prt` без конвертации, `screenshot` в `file`-режиме и при
`desktop_unavailable`, `visible`-сохранение без пробы. Каждый отказ
называет причину и предлагает доступный путь (`run_project_file`,
`convert_project`, `read_output_file`, макрос).

### 11.3 Приоритет живых проб no-COM

1. Макрос: `openproject` + маркер через `createfile/writelnutf8` +
   `saveproject` в `.prt` и `.xprt` + `closeproject` + `closeapp`; проверить
   файл и открываемость.
2. Доступ к объектам в макросе: `getactiveprojectmainpageid`,
   `getcurrentcontainer`, `getobjcount/getobj`, `findobjectbyname`;
   `createblock`, `setobjpoint`, `setprop`, `createwire`, `initobject`,
   `saveproject`; сравнить формы запуска `/macros`, проект в командной
   строке, `/packmacros`.
3. Макрос расчёта: `getprojectdataptr` для `time` и выходного сигнала,
   `runprojectto` с барьером, запись значений в файл; сравнить с блоком
   «В файл» и COM.
4. Внедрение скрипта в `<page><script>` `.xprt`: round-trip, исполнение,
   `savemodeltofile`, `savescreenshot`, `normalizewire`.
5. `/saveas` `.prt -> .xprt` и `.xprt -> .prt`, `/save`, пробелы и кириллица
   в путях, `/close /exit`, падения на выходе, отсутствие осиротевших
   процессов, аренда профиля рядом с COM-сессией и чужим GUI.
6. `dbexporttoxml` в макросе; `savescreenshot` PNG/BMP/SVG в `/macros` и в
   существующем скрипте страницы под `/silentmode`.

## 12. Состояние реализации этой ветки

- `capabilities.py`: реестр операций и выбор backend; ресурс
  `simintech://capabilities` и машинные формы; `simulate` честно объявлен
  COM-only на текущем инструменте, офлайн-прогон отдельным `run_project_file`.
- `route_manifest.py`: явный реестр 81 инструмента и 87 вариантов маршрута;
  статусы `verified` получили только файловые и пассивные варианты,
  подтвержденные unit-тестами P01. Живые COM-маршруты и CLI-запуск
  `mmain.exe` остаются `unverified` до стендовых Windows-проб.
- Пин `simintech-api` обновлен на
  `9c8bb804580b064e8f0c42d1fdb8cdc441745106` (вершина `feat/headless-cli-p0`),
  якорь `# sha:` и история пинов обновлены. Необязательная группа MCP `com`
  ссылается на `simintech-api[com]` с той же ревизией; базовые файловые и
  CLI-инструменты работают без `comtypes`, а отказ `COMClient.connect()` без
  него называет установку группы. `scripts/check_pins.py` проверяет и
  обычные, и опциональные git-пины (включая запись с extras).
- `cli_engine.py`: тонкий адаптер над `simintech_api.headless` без
  собственного `subprocess`/Popen, профильного замка и Job-кода. Публичные
  имена, исключения, `CliRunResult` и builders сохранены; результат несет
  `process_status`/`effect_status`/`publication_status`/`cleanup_status`,
  `verified`, ревизии, opid, логи и артефакты. Политика режима и конфликт с
  живой COM-сессией проверяются до любых побочных действий; занятый профиль
  дает `PolicyRefusal(code="profile_busy")` без ожидания и без завершения
  чужих процессов; блокирующий журнал требует сверки до новой записи.
- `tools/cli_ops.py`: `convert_project` по умолчанию пишет результат в
  каталог результатов (`SIMINTECH_OUTPUT_DIR`), проверяет цель песочницей
  и запрет записи в дерево исходника; среда получает изолированную копию и
  временное назначение с правильным расширением, выход независимо
  проверяется (`.xprt` XML/страница, `.prt` zlib/шапка) и только затем
  атомарно публикуется. `run_macro_file` передает `marker_path`,
  `marker_token`, `output_path`, `expected_sha256`, `opid`; экспертный
  макрос не переписывается подстановками и без объявленного доказательства
  честно `unverified`; старый, пустой, чужой маркер и маркер без
  токена/opid не принимаются. `run_project_file` принимает
  `output_paths`/`expected_lines`/`expected_text` и подтверждает эффект
  только по свежему сохраненному выходу и совпавшим строкам без `end_time`;
  при заданном `end_time` достигнутое время и причина останова требуют
  отдельного валидатора или итогового маркера модели, без них результат
  `unverified`, а при объявленных `output_paths` инструмент возвращает ошибку.
  Совместимые строки ответа (opid, rc, статусы, ревизия, артефакты, лог)
  сохранены.
- Аренда профиля: MCP больше не берет параллельный `com_mutex.acquire()`
  вокруг `COMClient.connect()`. Единый владелец аренды это
  `ProfileLease` библиотеки (тот же `Local\sitECRT-com-session`); при
  сбросе/забывании клиента `disconnect()` библиотеки отпускает аренду
  только при подтвержденной очистке или EXTERNAL, а живой UNKNOWN-процесс
  оставляет диагностику. Легаси-модуль `com_mutex` и его тесты сохранены,
  `profile_lock_held()`/`profile_lock_held_by_other_thread()` учитывают
  файл владельца библиотеки. Добавлены тесты на повторный connect после
  сброса мертвой сессии, отсутствие лишнего захвата и занятый профиль.
- `execution/workspaces.py`: `FileWorkspace`/`WorkingRevision` с
  `origin_path`, изолированной копией `working_path`, снимком `.xprt`,
  `revision`/`content_hash`/`dependency_hash` (SHA-256 содержимого и
  манифеста зависимостей, `mtime`/`size` только подсказка), `dirty` и
  `state`. Операции `open/stage/snapshot/publish`; LRU-кэш снимков по
  `(content_hash, revision)`; подтвержденная публикация инвалидирует кэш,
  `project_snapshot`, `model_store` (только `bound=True`) и `page_index`,
  сбой оставляет `dirty`/`unknown`; исторические `bound=False` снимки не
  ломаются. Подтвержденная конвертация регистрирует выход как рабочую
  ревизию, `load_model(path=...)` читает согласованный кэш снимка и
  добавляет ревизию в подсказки; `status`/`doctor`/`execution.service`
  показывают последнюю ревизию и `live=unverified`, не выдавая диск за
  живую сессию.
- `page_index.py`, `project_snapshot.py`, `contour_plan.py`,
  `tools/apply_edits.py`, `tools/xprt.py`: прежние оптимизации чтения и
  правок сохранены; снимки и индексы привязаны к поколению/ревизии.
- Первый сквозной сценарий без COM (имитация headless-процесса и фейкового
  backend аренды): `tests/unit/test_cli_first_scenario.py` проходит
  `doctor(connect=False) -> convert_project(.prt -> .xprt) -> load_model ->
  get_model_manifest -> query_model -> run_project_file(end_time,
  output_paths, expected_lines) -> read_output_file -> record_experiment ->
  повторный load_model`, сверяет хеши/ревизии и неизменность исходника;
  COM/executor/реальный процесс не вызываются, fake CLI-запуск ровно два.
- Прочие проверки: unit-набор и статические проверки зелены; flake8, mypy
  (Windows), pyright strict по измененным/новым модулям, `check_pins.py`,
  `public_data_check.py` и `git diff --check` чисты.

### 12.1 Что проверено имитацией и что требуют Windows-пробы

Проверено unit/имитацией без `mmain.exe`:

- P01: отсутствие скрытого COM, COM-пула, `ScriptBridge` и реальных
  процессов во всех строгих режимах и в сквозном сценарии.
- P02 (часть): единая аренда профиля и её освобождение по правилам
  библиотеки, отказы занятого профиля/чужой сессии, сброс сессии и очистка
  рабочей копии на фейковой фабрике процессов и фейковом backend аренды.
- P03 (имитация): изолированная копия, неизменный исходник и sidecar,
  временное назначение с правильным расширением, независимая проверка и
  атомарная публикация без повреждения цели при конкуренции.
- P04 (имитация): свежесть/полнота/токен/opid/проект маркера, отказ на
  пустом, старом, чужом маркере и без токена, различение `partial` при
  аварии после записи и `verified` только по доказательству.
- P05 (имитация): разбор `.xprt`, `load_model`/`get_model_manifest`/
  `query_model` по файлу, кэш снимка по ревизии и инвалидация представлений.
- P09 (имитация): проверка свежих строк результата `run_project_file` на
  фейковом процессе; расчёт без доказательства остается `unverified`, а
  заданное `end_time` без валидатора или итогового маркера не подтверждается.

Остаются непроверенными и требуют Windows-стенда с настоящим `mmain.exe`
(статусы `unverified` не завышаются):

- P02: реальный Job Object (`CREATE_SUSPENDED`, `AssignProcessToJobObject`,
  `KILL_ON_JOB_CLOSE`), подтверждение ухода дерева процессов, взаимодействие
  с чужим GUI и параллельным COM-клиентом.
- P03: реальные `/saveas` `.prt -> .xprt` и `.xprt -> .prt`, вендорские
  файлы и кириллица/пробелы, аварии на выходе без осиротевших процессов.
- P04: глобальный макрос `openproject` + маркер `createfile/writelnutf8` +
  `saveproject`, реальный cp1251 вывод и `closeapp`.
- P05: снимок живого проекта через `SaveProjectXML`, паритет свойств с COM
  и повторное открытие; реальная конвертация вендорских проектов.
- P09: реальный расчёт до заданного времени, блок «В файл»,
  `getprojectdataptr`/`runprojectto`, база сигналов и экспорт.
- P12: любые живые COM-маршруты и сверка с прежним COM-поведением.
