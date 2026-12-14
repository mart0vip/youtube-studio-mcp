"""Interfaz del contenido local (plan §5). Los adaptadores concretos viven al lado (ej.
`horacio.py`, línea C). Las rutas del repo van en el adaptador, nunca en las herramientas."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from ..paquete import Paquete  # esquema real (línea E); se reexporta acá
from ..safety import CampoCambiado

__all__ = ["ContentSource", "LocalVideo", "Paquete", "Segmento", "Transcript", "VistaPreviaLocal"]


@dataclass(frozen=True)
class LocalVideo:
    """Un video tal como existe en disco."""

    clave: str  # identificador local estable (ej. ruta relativa o EP-xx-yy)
    titulo: str
    carpeta: Path
    youtube_id: str | None = None  # None si todavía no se encontró el ID
    tipo: Literal["largo", "short"] = "largo"
    serie: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)


@dataclass(frozen=True)
class Segmento:
    inicio: float  # segundos
    fin: float
    texto: str


@dataclass(frozen=True)
class Transcript:
    idioma: str  # código de YouTube: es-419, en-US, pt-BR, ar
    texto: str
    segmentos: tuple[Segmento, ...] = ()  # vacío si el archivo no tiene tiempos
    origen: Path | None = None

    @property
    def tiene_tiempos(self) -> bool:
        return bool(self.segmentos)


class VistaPreviaLocal(BaseModel):
    """Resultado de una escritura local (la única es `subida.json`).

    Sin confirmación trae `token_confirmacion` (firmado, atado al diff, de un solo uso); con
    confirmación, `aplicado=True` y la ruta del respaldo del archivo anterior si había uno.
    """

    ruta: Path
    cambios: list[CampoCambiado]
    aplicado: bool
    mensaje: str
    token_confirmacion: str | None = None  # agregado por la línea E
    vence_en_segundos: int | None = None  # agregado por la línea E
    respaldo: str | None = None  # agregado por la línea E


@runtime_checkable
class ContentSource(Protocol):
    def videos(self) -> list[LocalVideo]:
        """Todo lo que hay localmente."""
        ...

    def find_by_youtube_id(self, vid: str) -> LocalVideo | None: ...

    def transcript(self, v: LocalVideo, lang: str = "es-419") -> Transcript | None:
        """Transcripción local, con tiempos si los hay."""
        ...

    def subtitles(self, v: LocalVideo) -> dict[str, Path]:
        """Idioma de YouTube → ruta del .srt."""
        ...

    def package(self, v: LocalVideo) -> Paquete | None: ...

    def thumbnails(self, v: LocalVideo) -> list[Path]: ...

    def record_upload(
        self, v: LocalVideo, data: dict[str, Any], confirmacion: str | None = None
    ) -> VistaPreviaLocal:
        """Única escritura permitida: `subida.json` del video. Sin `confirmacion` solo devuelve
        el diff y un token (usar `Seguridad.vista_previa` / `verificar_confirmacion`); con el
        token válido escribe y devuelve `aplicado=True`."""
        ...
