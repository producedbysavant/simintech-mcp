"""FastMCP-сервер для управления SimInTech.

Точка входа и сборка: сам код разложен по модулям.

* `app` — единственный экземпляр `FastMCP`;
* `runtime` — COM-поток, контракт отказа, журнал;
* `session` — состояние сессии;
* `sandbox`, `tables` — чтение результатов и разбор таблиц;
* `catalog`, `skills` — каталог блоков и скиллы;
* `tools/` — инструменты по предметным областям;
* `resources`, `prompts` — ресурсы и промпты.

Запуск:
    simintech-mcp
    python -m simintech_mcp.server
"""

from __future__ import annotations

# Импорт ради регистрации инструментов/ресурсов/промптов при импорте
# модуля — не «мёртвый код» (reportUnusedImport pyright).
from . import (  # noqa: F401
    prompts,  # pyright: ignore[reportUnusedImport]
    resources,  # pyright: ignore[reportUnusedImport]
    stdio,
    tool_docs,  # pyright: ignore[reportUnusedImport]
    tools,  # pyright: ignore[reportUnusedImport]
)
from . import execution, runtime
from .app import mcp


def main() -> None:
    """Точка входа MCP-сервера (stdio).

    Изоляция stdout выполняется ДО запуска транспорта: иначе первый же
    `print()` из библиотеки повредит JSON-RPC.

    После закрытия транспорта сервер освобождает замок COM-сессии на
    владеющем потоке и завершается: иначе пул COM-потока удерживал бы
    процесс, а его мьютекс запирал бы следующий сервер.
    """
    # Некорректный режим (неизвестный backend, плохой NO_COM, com+NO_COM)
    # должен остановить запуск до транспорта и до любого COM-вызова.
    execution.validate_configuration()
    stdio.isolate_stdout()
    watchdog_stop = runtime.start_stdio_watchdog()
    try:
        mcp.run(transport="stdio")
    finally:
        if watchdog_stop is not None:
            watchdog_stop.set()
        runtime.shutdown_server()


if __name__ == "__main__":
    main()
