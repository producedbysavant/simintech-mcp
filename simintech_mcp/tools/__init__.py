"""Инструменты MCP-сервера, разложенные по предметным областям.

Импорт этого пакета регистрирует все инструменты в `app.mcp`: FastMCP
регистрирует их декоратором при импорте модуля. Модуль, который никто не
импортировал, молча не отдаст свои инструменты в `tools/list`.
"""

from . import (annotations, apply_edits, block_script, blocks, c_blocks,
               check_model, cli_ops, experiments, files, fits, help, layout,
               model_ir, model_text, pack, page_script, project, rename,
               screenshot, signal_table, simulation, sizes, submodel,
               system_spec, wires, workflows)

__all__ = [
    "annotations",
    "apply_edits",
    "block_script",
    "blocks",
    "c_blocks",
    "check_model",
    "cli_ops",
    "experiments",
    "files",
    "fits",
    "help",
    "layout",
    "model_ir",
    "model_text",
    "pack",
    "page_script",
    "project",
    "rename",
    "screenshot",
    "signal_table",
    "simulation",
    "sizes",
    "submodel",
    "system_spec",
    "wires",
    "workflows",
]
