"""Fuentes de contenido local (repos de videos en disco)."""

from __future__ import annotations

import importlib
import logging

from ..config import Config
from .base import ContentSource

log = logging.getLogger(__name__)


def cargar_fuente(config: Config) -> ContentSource | None:
    """Carga el adaptador `local/<tipo>.py` según `[fuente_local].tipo`.

    El módulo tiene que exponer `crear(config) -> ContentSource`. Si todavía no existe (por
    ejemplo, antes de que se integre la línea C) devuelve `None` y el servidor arranca igual.
    """
    tipo = config.fuente_local.tipo
    try:
        modulo = importlib.import_module(f"{__name__}.{tipo}")
    except ModuleNotFoundError as exc:
        if exc.name != f"{__name__}.{tipo}":
            raise
        log.info("No hay adaptador de fuente local para %r todavía.", tipo)
        return None
    return modulo.crear(config)
