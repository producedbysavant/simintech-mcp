# 08. Контракт MCP-инструментов, ошибок и сессий

Раздел единой базы знаний (мастер-индекс — `simintech-code/docs/knowledge/README.md`).
Описывает обязательства сервера перед клиентом-агентом и границы, которые он
не обещает. Исполняемая версия контракта — `tests/unit/test_surface.py` и
другие тесты `tests/unit/`; здесь — свод и «почему так».

## 1. Отказ — исключение, а не текст

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-failure-is-exception` | Любой отказ инструмента превращается в `ToolError` (`isError` у клиента); исключение или строка `"ERROR: …"` — обе формы | code-confirmed | `simintech_mcp/runtime.py:163-183`; `test_runtime.py` |
| `mcp-error-prefix-contract` | Отказ строкой обязан начинаться с `ERROR:`; текст вида «Error: …» уходит клиенту **успехом** и пишется в журнал как `contract-drift` | code-confirmed | `runtime.py:49-50, 179-198` |
| `mcp-contract-drift-logging` | Сам детектор `contract-drift` не покрыт ни одним тестом (находка аудита) — контракт держится только кодом | code-confirmed, оговорка: тестов нет | `runtime.py:186-198` |

## 2. COM-поток и время

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-single-com-thread` | Все COM-вызовы идут через один выделенный поток (`max_workers=1`) — это условие работоспособности: чужой поток даёт `CO_E_OBJNOTCONNECTED` | code-confirmed | `runtime.py:36-47`; `test_runtime.py:17` |
| `mcp-com-timeout-not-interrupting` | `COM_CALL_TIMEOUT` (120 с) **не прерывает** COM-вызов: по таймауту клиент получает отказ, а работа может ещё идти; штатный долгий `run` восстанавливается `disconnect` + пересозданием проекта | live-verified | замер 17.09.2026; `runtime.py:337-350` |
| `mcp-stuck-call-instant-refusal` | Зависший вызов запоминается: следующие вызовы отказывают **мгновенно** с диагнозом живости mmain (вне COM); `disconnect` (rescue) не отсекается — встаёт в очередь | live-verified | репорт fdd002 08.10.2026; `runtime.py:75-160, 327-335` |
| `mcp-contour-reads-shift-model-time` | «Читающие» контурные инструменты (`export_model_text`, `check_model_layout`, `audit_routing`, `save_screenshot`, `get_page_script` — нет) **перезапускают расчёт и сдвигают модельное время** как `step`; названо в докстрингах | code-confirmed | `tools/page_script.py:193-226`; докстринги инструментов |

Следствие для агента: перед контурным чтением результаты текущего расчёта
надо либо забрать (`read_output_file`), либо принять сдвиг времени.

## 3. Сессия: владение, смена проекта, пакет

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-ownership-gate-fail-closed` | Подключение принимается только к своему процессу (OWNED); EXTERNAL/UNKNOWN — отказ; чужой экземпляр SimInTech не тронут | code-confirmed | `session.py:211-254`; `test_session.py:535,561` |
| `mcp-project-change-only-via-set-project` | Проект меняется только `session.set_project`; вместе с ним сбрасываются линии сессии, курсоры фитов и счёт несохранённого | code-confirmed | `session.py::set_project` |
| `mcp-project-file-stamp` | `set_project` снимает отпечаток файла проекта (mtime_ns, size), `note_saved` обновляет его после записи; `session.file_changed_on_disk` возвращает True/False/None. `doctor` и `export_model_text` предупреждают о расхождении, `save_project` в известный файл сессии отказывает. Это предупреждение, а не гарантия: совпадение метки и размера при изменённом содержимом не ловится, а `OpenProject` может вернуть уже открытый проект | code-confirmed | `session.py::_file_stamp, file_changed_on_disk, set_project, note_saved`; `workflows.py::doctor`; `project.py::_refuse_external_change`; `test_session.py`, `test_workflows.py`, `test_project_tools.py` |
| `mcp-parallel-mmain` | `ownership=owned` подтверждает только свою COM-сессию и не исключает другие процессы `mmain.exe`. `doctor` сравнивает `client.session_pid` со снимком `get_mmain_pids()` и даёт WARN с чужими PID | code-confirmed | `com_client.py:117-173`; `workflows.py::doctor`; `simintech_api/utils/processes.py::get_mmain_pids`; `test_workflows.py` |
| `mcp-pack-member-protection` | Участник открытого пакета не закрывается (`CloseProject` исключил бы его из состава); «неизвестно» трактуется как «нельзя исключить» | live-verified | замер 01.10.2026 (состав 2 → 1); `session.py:430-517` |
| `mcp-session-scene-degradation` | После `save_project` возможна деградация сцены mmain (выгрузка «успешна» без файла; далее AV) — правило: сохранили → `reload_project`/`open_project`, потом page-вызовы | live-verified | живые случаи 06.10.2026; `tools/project.py:714-722` |
| `mcp-close-av-degraded-session` | Фатальный `CloseProject`/`SetCurrentPage` (E_UNEXPECTED 0x8000FFFF, AV) помечает COM-сессию небезопасной: COM-инструменты отказывают, `disconnect`: единственный выход; новый проект при этом может быть открыт, прежний не закрыт. `E_UNEXPECTED` при `OpenProject` обрабатывается так же, обычный сбой открытия оставляет прежний проект текущим | live-verified | живая приёмка 05.11.2026: `load_model` → page-вызов → AV в `SetCurrentPage`, затем AV в `CloseProject`; `session.py::is_fatal_com_error, mark_com_degraded`; `runtime.py::_degraded_gate, _mark_fatal`; `tools/project.py::open_project, reload_project, disconnect`; `test_session.py`, `test_runtime.py`, `test_project_tools.py` |
| `mcp-createmodel-reference-submodels` | `createmodel`/`import_model_text`: ссылочная субмодель (`type = "Субмодель"` + `filename=`) должна быть одна и последней записью текста; записи после неё молча не создаются, вторая ссылка даёт `not-compiled`. Это не повтор filename: две разные ссылки ведут себя так же. Обход: встроить как `subsystem:` или импортировать по одной ссылке | live-verified | живые замеры 10.11.2026: чистая копия `clean.prt`, одна и две ссылки, разные filename, две отдельные ссылки, встроенные и вложенные `subsystem:`; `tools/model_text.py::import_model_text`; `tool_docs.py::resource_model_text_guide` |
| `mcp-save-atomic-temp-file` | `save_project` пишет через `<имя>.tmp.<ext>` + `os.replace`; нулевая длина: отказ, не успех; расширение = формат | live-verified | репорт 08.10.2026; замеры 13.10.2026; `project.py::_verify_saved, save_project` |
| `mcp-save-visible-window` | `save_project` всегда вызывает `FormShow`; после записи проверяет признак видимости (`<visible>`1`</visible>` в `.xprt`, байт 8 zlib-заголовка `.prt`) и при нуле отказывает, не заменяя целевой файл. Параметра `show_form` больше нет | code-confirmed | `project.py::_visible_flag, _require_visible, save_project`; `test_project_tools.py` |
| `mcp-save-target-preflight` | До постановки в COM-поток `save_project` проверяет: путь абсолютный, не каталог, родитель существует и проходит `os.access(W_OK)`; иначе отказ с рекомендацией каталога результатов. Проверка идёт в вызывающем потоке, пробная запись не делается. `os.access` на Windows не учитывает ACL, окончательный отказ даёт запись; от зависания COM на доступном каталоге проверка не спасает | code-confirmed | `project.py::_check_save_target, _save_preflight, save_project`; `runtime.py::com_threaded(preflight=)`; `test_project_tools.py` |
| `mcp-solver-dll-process-cache` | Внешний модуль решателя загружается в процесс один раз; `reload_project` перечитывает проект, но не гарантирует перечитывание DLL. Сравнимы прогоны внутри одного процесса; для смены DLL завершите процесс (Stop-Process) и переподключитесь | live-verified | живой A/B-прогон 31.10.2026; `tools/project.py::reload_project` |

## 4. Контракт правок (issue #18)

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-mutation-note` | Успешный ответ мутирующего инструмента несёт хвост «Изменения внесены в: … Не сохранено: …»; хвост ставит обвязка по метке `mutates_project=True`, а не инструмент | code-confirmed | `runtime.py:200-218`; `session.py:388-406`; `test_surface.py:74-96` |
| `mcp-mutating-set-is-contract` | Список мутирующих — контракт поверхности: лишняя метка — ложь, пропавшая — слепой ответ | code-confirmed | `test_surface.py::test_mutating_tools_are_marked` |

## 5. Песочница и файлы

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-sandbox-limit-before-read` | Чтение — только из каталога результатов (`SIMINTECH_OUTPUT_DIR`, иначе `<tmp>/simintech-output`); предел объёма применяется **до** чтения; симлинк-подмена каталога отвергается | code-confirmed | `sandbox.py:37-120`; `test_sandbox.py` |
| `mcp-sandbox-env-fail-closed` | `SIMINTECH_OUTPUT_DIR`, заданный в несуществующий каталог, — отказ чтения (fail closed), а не «возьмём другой» | code-confirmed | `sandbox.py:65-84` |

## 6. Поверхность: что обязано быть правдой у каждого инструмента

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-every-tool-wrapped` | Каждый инструмент обёрнут `com_threaded` или `plain_tool` — иначе отказ уходит успехом и вызова нет в журнале | code-confirmed | `test_surface.py::test_all_tools_have_failure_contract` |
| `mcp-plain-tools-exactly-twelve` | `plain_tool`: ровно 12 инструментов без COM (список закреплён равенством) | code-confirmed | `test_surface.py::test_plain_tools_are_exactly_the_com_free_ones` |
| `mcp-tool-annotations-contract` | У каждого инструмента есть `title` и `readOnlyHint`; `destructiveHint: True` - ровно восемь; `save_screenshot` - `readOnlyHint: False` без мутирующей метки | code-confirmed | PR #160: `test_surface.py::test_tool_annotations_contract` |
| `mcp-readme-counts-contract` | Число инструментов в README (75) и перечень имён сверяются с `tools/list` тестами | code-confirmed | `test_surface.py::test_readme_tool_count_matches_registry` |
| `mcp-insert-signals-contract` | `insert_signals` читает `SignalNames` и параллельные колонки контуром, вставляет строки по якорю или `index`, пишет все колонки, пересобирает порты `initobject` и сверяет каждую колонку | code-confirmed | `test_signal_table.py` |
| `mcp-remove-signals-contract` | `remove_signals` удаляет строки по именам, дублям или диапазону во всех колонках, пересобирает порты и сверяет каждую колонку | code-confirmed | `test_signal_table.py` |
| `mcp-contour-core-single-entry` | Мост вызывается только через `page_script.run_contour` (исключение — `check_model.py`, отчётным протоколом) — архитектурный тест | code-confirmed | `test_dependency_contract.py:166` |

## 7. Model IR

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-model-ref-snapshot` | `model_ref`: opaque снимок в памяти (не более двух, LRU); вытесненная ссылка и устаревшая различаются, после правки проекта нужен новый `load_model` | code-confirmed | `model_store.py`; `test_model_store.py`; `test_model_ir_tools.py` |
| `mcp-model-ir-no-xml` | `load_model` не возвращает XML, скрипты и полные значения свойств: только `model_ref`, хеши, счётчики, покрытие и первые расхождения | code-confirmed | `tools/model_ir.py`; `test_model_ir_tools.py` |
| `mcp-model-ir-sources` | `.xprt` текущего проекта снимается SaveProjectXML без расчёта; `model_text` и `topology` идут контуром и сдвигают модельное время; файл в песочнице выбирает источник по расширению | code-confirmed | `tools/model_ir.py`; `test_model_ir_tools.py` |
| `mcp-model-ir-query-caps` | `query_model` отдаёт не больше 200 `items` и `unknown` с `truncated`; `evidence` хранит `items_total`/`unknown_total`; `inspect_node` ограничивает вложенные `ports`/`wires` и несёт `*_total`; после контрактов объединённый список `check_connections` режется тем же пределом | code-confirmed | `tools/model_ir.py`; `test_model_ir_limits.py` |
| `mcp-model-ir-cycles` | `find_cycles` на ациклической цепочке пуст, настоящий цикл и петля провода видны, цепочка 1200 объектов не падает `RecursionError` | code-confirmed | библиотека v0.18.1; `test_model_ir_limits.py` |
| `mcp-format-model-mutates` | `format_model` помечен `mutates_project=True`: он двигает блоки и линии, поэтому ответ называет проект и повышает поколение снимков IR | code-confirmed | `tools/workflows.py`; `test_surface.py` |
| `mcp-influence-query` | `query_model(query="influence")` по `target` отдаёт цепочки с `hops`, условиями, состоянием и `evidence`; `contract` только для утверждённого контракта или измеренного отношения, `known_absences` отдельным списком, ответ ограничен 200; по умолчанию применяются записи ledger и включается статус `experiment` | code-confirmed | `tools/model_ir.py`; `test_model_ir_tools.py`; `test_experiments_tools.py`; `simintech-api v0.20.0` |
| `mcp-experiment-ledger` | `record_experiment` привязывает `experiment-record/1` к полным `structure_hash` и `content_hash`; явно заданные хеши обязаны совпасть со снимком; `goal` хранится в ledger, запись переживает новый `load_model`, вытеснение снимка, смену проекта и `disconnect`, но не перезапуск сервера; 100 записей на модель, 8 моделей, 16 КиБ на запись; `query_model(query="experiments")` читает компактный список или полную запись по `id`; `forget_experiment` удаляет одну запись или все записи пары хешей; отрицательное наблюдение не создаёт `known_absences` | code-confirmed | `experiment_ledger.py`; `tools/experiments.py`; `tests/unit/test_experiment_ledger.py`; `tests/unit/test_experiments_tools.py` |
| `mcp-semantic-coverage` | `load_model` отдаёт компактную `semantics` (счётчики, причины неизвестности, `pilot_scope`); `query_model(query="semantic_coverage")` — полный словарь с `by_class`; `get_model_manifest` добавляет секцию `semantics`, если она помещается в бюджет | code-confirmed | `tools/model_ir.py`; `test_model_ir_tools.py`; `test_model_ir_limits.py` |
| `mcp-state-machines-query` | `query_model(query="state_machines")` отдаёт карты состояний: `address`, `name`, `class_name`, `container` (где лежит объект карты), `page` (дочерняя страница карты), `props`, `states`, `objects` (объекты страницы карты, кроме состояний), `wires`, `truncated`; `props` это слияние `custom_props` и `custom_params`, при совпадении имён побеждает `custom_props`; состояние несёт `objects` (`address`, `name`, `class_name`, `kind`, `ports`) и `transitions` (`from`, `to`, `wire`, `class_name`), причём `transitions` включает и входящие, и исходящие провода; `wires[]` несёт `address`, `from`, `to`, `kind`, `class_name`; `class_name` может быть пустым, пока IR не несёт класс, поэтому переход опознаётся по проводу между состояниями. Аргументы: `address` (карта или её контейнер; пусто = все карты), `include_props` (по умолчанию true), `limit` (1..200, по умолчанию 200; режет и вложенные списки, `truncated` взводится и вложенным усечением). `evidence` несёт `coverage`, `sources`, `items_total`, `unknown_total`, `items_shown`, `states_total`, `wires_total`, `limit`, `include_props`. Нет карт: `items=[]`, `evidence.items_total=0`, без ошибки. Страницы вложенных субмоделей внутри состояния рекурсивно не раскрываются, их содержимое смотрится через `inspect_submodel` | contract | `docs/knowledge/09-finite-state-machines.md`; `tools/model_ir.py::query_model`; `simintech_api/model_ir` |
| `mcp-contract-checks` | `query_model(check_connections)` добавляет контракты: `fixed`/`nport`/`weights` дают `evaluated`; `portnames` остаётся `not_evaluated` с причиной `portnames_instance_defined`, потому что порты задаёт PortNames экземпляра; субмодель с внутренней страницей сверяется с порт-блоками по именам (порт без блока, лишний блок и общий блок для двух портов дают отказ), внешняя библиотечная субмодель остаётся `not_evaluated` с причиной `external_submodel`; неизмеренный контракт: `not_evaluated` с классом и причиной; `validate_invariants(contract_ports_match)` заменяет `not_evaluated` результатом реестра | code-confirmed | `contracts.py`; `tools/model_ir.py`; `test_contracts_tools.py` |
| `mcp-contract-resource` | `simintech://blocks/contracts` отдаёт покрытие и образец unknown, `.../<класс>`: один контракт; полный дамп 2 МБ не выводится | code-confirmed | `resources.py`; `test_contracts_tools.py` |
| `mcp-submodel-viewer` | `inspect_submodel` отдаёт содержимое субмодели: внутреннюю из снимка IR без COM; внешнюю библиотечную находит в `<корень>/bin/include_mvtu` (`SIMINTECH_PATH` или путь по умолчанию), открывает файл поставки отдельным проектом, снимает `SaveProjectXML` и закрывает его, не меняя текущий проект сессии; `.xprt` читается напрямую, `.prt` только средой (бинарный zlib-поток) | code-confirmed | `tools/submodel.py`; `test_submodel_tools.py` |
| `mcp-build-and-verify` | `build_and_verify` компилирует SystemSpec до COM, собирает ModelSpec и connect, читает фактический `.xprt` и возвращает `passed`/`partial`/`failed`; `partial` не маскируется; portnames без подсказок даёт `port_unknown` и `partial`; `max` и id инвариантов проверяются до сборки; `contract_ports_match` подкрепляется реестром, portnames в нём `not_evaluated`; счётчики полные при усечённом списке, усечение названо; `model_ref` не возвращается, потому что сборка помечает проект изменённым | code-confirmed | `tools/system_spec.py`; `contracts.py`; `test_build_and_verify.py`; `test_contracts_tools.py` |
| `mcp-verify-report-truncated` | `build_and_verify` берёт счётчики из полного `VerificationReport.counts`, а не из усечённого `items`; `max_items` зажимается 1..200; при `report.truncated` отчёт называет усечение | code-confirmed | `tools/system_spec.py`; `test_build_and_verify.py` |

## 8. Чего контракт не обещает

- Частичная правка не откатывается: отказ в середине пачки оставляет
  сделанное (следующая сверка его назовёт) — инструменты проверяют параметры
  **до** COM, но отказ среды в середине откатить нечем.
- Контурные инструменты сдвигают модельное время и перезапускают расчёт —
  это побочный эффект чтения, а не ошибка.
- Ошибка компиляции скрипта невидима через COM: текст — только в окне
  сообщений SimInTech (см. раздел 06 базы, `not-compiled`).
- Песочница ограничивает **чтение**; запись задаёт сам клиент (например,
  `filename` блока «В файл») — читаемость потом проверит `read_output_file`.
- Ресурсы (`simintech://…`) не бросают исключений: причину отказа они
  возвращают текстом (в отличие от одноимённых инструментов).
- Усечение ответа не означает пустоту: `truncated`, `items_total`,
  `violations_total` и `counts` называют полные числа.
- `SignalNames` у блоков «Вход алгоритма»/«Выход алгоритма» и их векторных
  вариантов через COM `SetProp` не ведётся: запись свойства не применяется,
  `param='signals'` у этих классов пуст, обход через блоки списка сигналов
  не работает. `set_block_param` пишет таблицу контуром (`setpropasstring`),
  читает её в том же прогоне, сверяет с запросом и ставит высоту 16 px на
  позицию (строка-заголовок при `fExcludeFirst=1` не считается). Расхождение
  прочитанного с запросом - отказ. В GUI таблица тоже правится, в окне
  «Список сигналов» блока.
- `insert_signals` вставляет строки на смысловую позицию (`before`/`after`
  по имени, `index` как запасной путь) во все пять колонок таблицы:
  `SignalNames`, `Captions`, `SystemNames`, `ParamNames`, `Numbers`. Короткие
  колонки добиваются пустыми строками, длинные сохраняют хвост. После
  записи вызывается `initobject`: строка таблицы задаёт порт блока (живой
  замер 25.11.2026: 459 -> 460 после переоткрытия и 459 -> 461 сразу с
  `initobject`). Каждая колонка сверяется с записью; расхождение - отказ.
- `remove_signals` удаляет строки по именам (`signals`), по повторным именам
  (`duplicates`, остаётся первое вхождение) или по диапазону (`index` +
  `count`). Строки удаляются на одном номере во всех пяти колонках;
  `initobject` пересобирает порты, высота пересчитывается по позициям.
  Удаление не с конца сдвигает порты: инструмент предупреждает, если на
  странице есть провода. Каждая колонка сверяется с записью.

## 9. Машинный хвост timing

`run` и `simulate` оканчивают ответ строкой
`timing: {"t_start":<unix_ms>,"t_end":<unix_ms>,"elapsed_ms":<ms>}`.
`t_start` и `t_end` - unix ms сервера, `elapsed_ms` - монотонная длительность
handler; паузы клиента между вызовами не входят. У `simulate` ровно одна
такая строка: вложенный `run` свой хвост не оставляет. Отказ (`isError`)
тоже несёт timing-строку последней.

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-run-simulate-timing` | `run` и `simulate` дают абсолютные `t_start`/`t_end` и монотонный `elapsed_ms`; у `simulate` один хвост, у отказа тоже есть строка | code-confirmed | `runtime.py`; `tools/simulation.py`; `tools/workflows.py`; `test_simulation_tools.py`; `test_workflows.py` |

## 10. Диагностика шага внешнего решателя

`run`, `simulate` и `step` принимают необязательный `diagnostics_path`:
журнал JSON Lines схемы `solver-step-diagnostics/1` в каталоге результатов. MCP
читает хвост, проверяет `pid` (процесс mmain сессии) и свежесть по mtime,
берёт последний исход `accepted`/`rejected`; записи `call`/`entry` -
вход в `im_run`, не исход. `call`/`entry` и исходы не обязаны идти 1:1:
один вход в `im_run` может дать несколько принятых шагов или ни одного;
читатель отдаёт последний исход и не агрегирует. Если модельное время
не сдвинулось, а последний исход `accepted`, `step` не приписывает
причину решателю: последняя попытка могла не оставить записи, и текст
говорит, что точная причина не установлена. При сомнении отдаёт
`WARNING` и не показывает значения; исключение - `accepted`, после
которого был вход без исхода: значения последнего исхода показываются,
а `WARNING` о входе идёт отдельно. Успешная проверка добавляет строку
`solver: {...}` перед `timing:` (у `step` timing нет).

| id | Факт | Статус | Источник |
|---|---|---|---|
| `mcp-solver-step-diagnostics` | `run`, `simulate` и `step` читают хвост журнала только по `diagnostics_path`; для исхода обязательны `schema`, `pid`, `t`, `h`, `status`, `Nbad`, `Ngood`, у отказа - `reason` или `code`; `call`/`entry` - якорь входа без обязательных счётчиков; `call`/`accepted` не 1:1, читатель не агрегирует; при `Δt=0` и последнем `accepted` причина не устанавливается (последняя попытка могла не оставить записи); `accepted` + вход без исхода показывает значения с отдельным `WARNING`; чужой PID, старый mtime, битый JSON, только входы без исхода и отказ без причины дают `WARNING` без значений | code-confirmed | `solver_diagnostics.py`; `tools/simulation.py`; `tools/workflows.py`; `test_solver_diagnostics.py`; `test_simulation_tools.py`; `test_workflows.py` |
