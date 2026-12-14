"""Errores propios del servidor y el puente hacia los errores de herramienta de MCP.

Regla: una herramienta nunca deja escapar una excepción cruda. Los errores previstos heredan de
`ErrorYouTubeStudio` y `herramienta_segura` los convierte en `ToolError`, que el SDK devuelve como
resultado con `isError: true` (no como error de JSON-RPC) y con un mensaje legible para el modelo.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any, TypeVar

from mcp.server.mcpserver.exceptions import ToolError

F = TypeVar("F", bound=Callable[..., Any])


class ErrorYouTubeStudio(Exception):
    """Base de todos los errores previstos. El mensaje tiene que poder mostrarse tal cual."""


class ErrorDeConfiguracion(ErrorYouTubeStudio):
    """config.toml ausente, mal formado o con valores inválidos."""


def herramienta_segura(fn: F) -> F:
    """Envuelve una herramienta para que los errores previstos salgan como `ToolError`.

    Los errores no previstos se dejan pasar: el SDK los convierte en un resultado con `isError`
    y un mensaje genérico, sin filtrar detalles internos al cliente.
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def envoltura_async(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except ErrorYouTubeStudio as exc:
                raise ToolError(str(exc)) from exc

        return envoltura_async  # type: ignore[return-value]

    @functools.wraps(fn)
    def envoltura(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ErrorYouTubeStudio as exc:
            raise ToolError(str(exc)) from exc

    return envoltura  # type: ignore[return-value]
