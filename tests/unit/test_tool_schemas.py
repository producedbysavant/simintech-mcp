"""Схемы инструментов: каждый параметр объяснён агенту.

Описание параметра уходит в `tools/list` и решает, что подставит модель.
Пропуск не косметика: `x`/`y` без пояснения читаются как центр блока,
хотя `add_block` трактует их как левый верхний угол. Источник описаний -
секция `Args:` докстринга (её разбирает FastMCP), поэтому тест сверяет
готовую схему, а не текст докстринга.
"""

from __future__ import annotations

import pytest

from _support import all_tools


@pytest.mark.anyio
async def test_every_parameter_has_description():
    """У каждого свойства схемы непустое описание.

    Аудит 25.11.2026: без описания оставались 39 параметров в 14
    инструментах, включая `simulate`, `build_model` и `load_model` -
    ровно те, которыми агент пользуется без поиска.
    """
    tools = await all_tools()
    missing: dict[str, list[str]] = {}

    for tool in tools:
        properties = (tool.parameters or {}).get("properties") or {}
        for name, schema in properties.items():
            if not (schema or {}).get("description"):
                missing.setdefault(tool.name, []).append(name)

    assert not missing, f"параметры без описания: {missing}"
