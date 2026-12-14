"""Cuota de la YouTube Data API: tabla de costos y contador diario en SQLite.

El día de cuota de Google va de medianoche a medianoche hora del Pacífico
(America/Los_Angeles), o sea 04:00/05:00 en Argentina según el horario de verano de allá.
La Analytics API no consume cuota de la Data API.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from .errores import ErrorYouTubeStudio

ZONA_CUOTA = ZoneInfo("America/Los_Angeles")

# Tabla de referencia (plan §4, más algunas escrituras que van a usar las líneas D y E con su
# costo oficial). Las operaciones que terminan en `.list` cuestan 1 salvo que figuren acá.
COSTOS: dict[str, int] = {
    "search.list": 100,
    "videos.update": 50,
    "videos.insert": 1600,
    "videos.delete": 50,
    "playlists.insert": 50,
    "playlists.update": 50,
    "playlistItems.insert": 50,
    "playlistItems.update": 50,
    "playlistItems.delete": 50,
    "commentThreads.insert": 50,
    "comments.insert": 50,
    "thumbnails.set": 50,
    "captions.insert": 400,
    "captions.update": 400,
    "captions.delete": 50,
    "captions.download": 200,
    # captions.list es una lectura, pero Google la cobra 50 (no 1). La usan audit y write.
    "captions.list": 50,
}


class OperacionDesconocida(ErrorYouTubeStudio):
    pass


def costo(operacion: str) -> int:
    """Unidades que cuesta una operación (`recurso.método`, ej. `videos.list`).

    Las de Analytics se nombran `analytics.<algo>` y cuestan 0. Una escritura que no está en la
    tabla es un error: cada herramienta tiene que declarar su costo antes de ejecutar.
    """
    if operacion in COSTOS:
        return COSTOS[operacion]
    if operacion.startswith("analytics."):
        return 0
    if operacion.endswith(".list"):
        return 1
    raise OperacionDesconocida(
        f"No sé cuánta cuota cuesta «{operacion}»: agregala a COSTOS en quota.py."
    )


def costo_total(operaciones: list[str]) -> int:
    return sum(costo(op) for op in operaciones)


def dia_de_cuota(momento: datetime) -> date:
    """Fecha del día de cuota (hora del Pacífico) al que pertenece un instante."""
    if momento.tzinfo is None:
        raise ValueError("el instante tiene que tener zona horaria")
    return momento.astimezone(ZONA_CUOTA).date()


def proximo_reinicio(momento: datetime) -> datetime:
    """Próxima medianoche del Pacífico, como datetime con zona."""
    dia = dia_de_cuota(momento) + timedelta(days=1)
    return datetime.combine(dia, time(0, 0), tzinfo=ZONA_CUOTA)


class EstadoCuota(BaseModel):
    dia: str
    usadas: int
    diaria: int
    restantes: int
    porcentaje: float
    aviso: bool
    mensaje: str | None
    se_reinicia: str
    se_reinicia_local: str
    por_operacion: dict[str, int]


def _ahora() -> datetime:
    return datetime.now(UTC)


class ContadorDeCuota:
    """Contador diario persistente. Seguro para usar desde varios hilos del mismo proceso."""

    def __init__(
        self,
        ruta: Path,
        diaria: int = 10000,
        aviso: float = 0.8,
        zona_local: str = "America/Argentina/Buenos_Aires",
        reloj: Callable[[], datetime] = _ahora,
    ):
        self.ruta = ruta
        self.diaria = diaria
        self.umbral_aviso = aviso
        self.zona_local = ZoneInfo(zona_local)
        self.reloj = reloj
        self._lock = threading.Lock()
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with self._conectar() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cuota_uso ("
                " dia TEXT NOT NULL, operacion TEXT NOT NULL,"
                " veces INTEGER NOT NULL, unidades INTEGER NOT NULL,"
                " PRIMARY KEY (dia, operacion))"
            )

    def _conectar(self) -> sqlite3.Connection:
        return sqlite3.connect(self.ruta, timeout=10)

    def _dia(self) -> str:
        return dia_de_cuota(self.reloj()).isoformat()

    def registrar(self, operacion: str, veces: int = 1) -> EstadoCuota:
        """Descuenta una operación ya enviada a Google (se cobra aunque falle)."""
        unidades = costo(operacion) * veces
        with self._lock, self._conectar() as db:
            db.execute(
                "INSERT INTO cuota_uso (dia, operacion, veces, unidades) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(dia, operacion) DO UPDATE SET"
                " veces = veces + excluded.veces, unidades = unidades + excluded.unidades",
                (self._dia(), operacion, veces, unidades),
            )
        return self.estado()

    def usadas(self) -> int:
        with self._conectar() as db:
            fila = db.execute(
                "SELECT COALESCE(SUM(unidades), 0) FROM cuota_uso WHERE dia = ?", (self._dia(),)
            ).fetchone()
        return int(fila[0])

    def restantes(self) -> int:
        return max(self.diaria - self.usadas(), 0)

    def alcanza(self, unidades: int) -> bool:
        return unidades <= self.restantes()

    def estado(self) -> EstadoCuota:
        ahora = self.reloj()
        dia = self._dia()
        with self._conectar() as db:
            filas = db.execute(
                "SELECT operacion, unidades FROM cuota_uso WHERE dia = ? ORDER BY unidades DESC",
                (dia,),
            ).fetchall()
        por_op = {op: int(u) for op, u in filas}
        usadas = sum(por_op.values())
        porcentaje = usadas / self.diaria
        aviso = porcentaje >= self.umbral_aviso
        reinicio = proximo_reinicio(ahora)
        mensaje = None
        if usadas >= self.diaria:
            mensaje = (
                "Cuota diaria agotada: las llamadas a la Data API van a fallar hasta el reinicio."
            )
        elif aviso:
            mensaje = (
                f"Ya se usó el {porcentaje:.0%} de la cuota diaria; "
                "evitá búsquedas y escrituras grandes hasta el reinicio."
            )
        return EstadoCuota(
            dia=dia,
            usadas=usadas,
            diaria=self.diaria,
            restantes=max(self.diaria - usadas, 0),
            porcentaje=round(porcentaje * 100, 1),
            aviso=aviso,
            mensaje=mensaje,
            se_reinicia=reinicio.isoformat(),
            se_reinicia_local=reinicio.astimezone(self.zona_local).isoformat(),
            por_operacion=por_op,
        )
