"""Caché en SQLite con vencimiento (TTL) por tipo de dato.

Cada línea de trabajo usa los tipos de abajo; si necesita uno nuevo, lo agrega acá en su PR (es
una línea, no rompe nada). `None` significa "no vence".
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .errores import ErrorYouTubeStudio

HORA = 3600
DIA = 24 * HORA

TTL_POR_TIPO: dict[str, int | None] = {
    "canal": HORA,
    "uploads_playlist": DIA,  # el ID de la playlist de subidas casi nunca cambia
    "videos": 15 * 60,
    "analytics_cerrado": None,  # días ya cerrados: no cambian
    "analytics_hoy": HORA,  # incluye el día actual
    "busqueda": DIA,  # search.list (100 unidades)
    "sugerencias": 7 * DIA,  # autocompletado de YouTube
    "competidores": 6 * HORA,
    "tendencias": 6 * HORA,
    "subtitulos": None,  # captions.download de videos propios
}


class TipoDeCacheDesconocido(ErrorYouTubeStudio):
    pass


_TTL_DEL_TIPO: Any = object()  # centinela: usar el TTL de TTL_POR_TIPO


def _clave(clave: Any) -> str:
    if isinstance(clave, str):
        return clave
    texto = json.dumps(clave, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(texto.encode()).hexdigest()


class Cache:
    def __init__(self, ruta: Path, reloj: Callable[[], float] = time.time):
        self.ruta = ruta
        self.reloj = reloj
        self._lock = threading.Lock()
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with self._conectar() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cache ("
                " tipo TEXT NOT NULL, clave TEXT NOT NULL, valor TEXT NOT NULL,"
                " guardado REAL NOT NULL, vence REAL,"
                " PRIMARY KEY (tipo, clave))"
            )

    def _conectar(self) -> sqlite3.Connection:
        return sqlite3.connect(self.ruta, timeout=10)

    @staticmethod
    def _ttl(tipo: str, ttl: Any = _TTL_DEL_TIPO) -> int | None:
        if ttl is not _TTL_DEL_TIPO:
            return ttl
        if tipo not in TTL_POR_TIPO:
            raise TipoDeCacheDesconocido(
                f"Tipo de caché «{tipo}» desconocido: agregalo a TTL_POR_TIPO en cache.py."
            )
        return TTL_POR_TIPO[tipo]

    def obtener(self, tipo: str, clave: Any) -> Any | None:
        """Devuelve el valor guardado o `None` si no hay o venció."""
        self._ttl(tipo)
        with self._conectar() as db:
            fila = db.execute(
                "SELECT valor, vence FROM cache WHERE tipo = ? AND clave = ?",
                (tipo, _clave(clave)),
            ).fetchone()
        if fila is None:
            return None
        valor, vence = fila
        if vence is not None and vence <= self.reloj():
            return None
        return json.loads(valor)

    def guardar(self, tipo: str, clave: Any, valor: Any, ttl: Any = _TTL_DEL_TIPO) -> None:
        """Guarda un valor serializable a JSON. `ttl` pisa el del tipo (en segundos o `None`)."""
        segundos = self._ttl(tipo, ttl)
        ahora = self.reloj()
        vence = None if segundos is None else ahora + segundos
        with self._lock, self._conectar() as db:
            db.execute(
                "INSERT OR REPLACE INTO cache (tipo, clave, valor, guardado, vence)"
                " VALUES (?, ?, ?, ?, ?)",
                (tipo, _clave(clave), json.dumps(valor, ensure_ascii=False), ahora, vence),
            )

    async def obtener_o_calcular(
        self,
        tipo: str,
        clave: Any,
        calcular: Callable[[], Awaitable[Any]],
        ttl: Any = _TTL_DEL_TIPO,
    ) -> Any:
        valor = self.obtener(tipo, clave)
        if valor is not None:
            return valor
        valor = await calcular()
        self.guardar(tipo, clave, valor, ttl)
        return valor

    def borrar(self, tipo: str | None = None, clave: Any = None) -> int:
        with self._lock, self._conectar() as db:
            if tipo is None:
                cur = db.execute("DELETE FROM cache")
            elif clave is None:
                cur = db.execute("DELETE FROM cache WHERE tipo = ?", (tipo,))
            else:
                cur = db.execute(
                    "DELETE FROM cache WHERE tipo = ? AND clave = ?", (tipo, _clave(clave))
                )
            return cur.rowcount

    def limpiar_vencidos(self) -> int:
        with self._lock, self._conectar() as db:
            cur = db.execute(
                "DELETE FROM cache WHERE vence IS NOT NULL AND vence <= ?", (self.reloj(),)
            )
            return cur.rowcount
