"""Esquema de `paquete.json` (plan §6, línea E) y su revisión. Documentado en `docs/paquete.md`.

Un paquete describe todo lo que hace falta para publicar un video: textos por idioma, capítulos,
etiquetas, archivos (video, miniatura, subtítulos), lista y, opcionalmente, la fecha de salida.
Las rutas son relativas a la carpeta del paquete (la que tiene el `paquete.json`).

Dos niveles de control:

- `cargar_paquete`: forma (tipos, campos conocidos). Si falla, el paquete no se puede leer.
- `revisar_paquete`: límites de YouTube, capítulos, archivos y el `[estandar]` del canal. Junta
  todos los problemas en vez de cortar en el primero: `errores` impiden subir; `faltantes` son lo
  que no cumple el estándar (se puede subir igual, pero conviene completarlo); `advertencias`,
  detalles para mirar.

Los límites se validan con las mismas funciones que usa la escritura (`tools/write.py`) y la
miniatura con `images/base.py`, para que un paquete aprobado no falle después al subir.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .config import Config
from .errores import ErrorYouTubeStudio
from .images.base import validar_miniatura
from .tools.write import (
    ErrorDeValidacion,
    largo_tags,
    ruta_permitida,
    validar_descripcion,
    validar_idioma,
    validar_srt,
    validar_tags,
    validar_titulo,
)

NOMBRE = "paquete.json"
VERSION = 1
MIN_CAPITULOS = 3
SEPARACION_CAPITULOS = 10  # segundos
EXTENSIONES_VIDEO = (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi")
# Una línea de capítulo: `0:00 Título`, `1:02:03 Título` o `(0:00) Título`.
LINEA_CAPITULO = re.compile(r"(?m)^\s*\(?(\d{1,2}:\d{2}(?::\d{2})?)\)?\s+(\S.*?)\s*$")
_TIEMPO = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


class ErrorDePaquete(ErrorYouTubeStudio):
    pass


# --------------------------------------------------------------------------------------------
# Tiempos y capítulos


def segundos(tiempo: str) -> int:
    """`0:00` → 0, `1:02` → 62, `1:02:03` → 3723."""
    m = _TIEMPO.match(tiempo.strip())
    if not m:
        raise ValueError(f"«{tiempo}» no es un tiempo m:ss o h:mm:ss")
    a, b, c = m.groups()
    if c is None:
        return int(a) * 60 + int(b)
    return int(a) * 3600 + int(b) * 60 + int(c)


def formatear(seg: int) -> str:
    h, resto = divmod(int(seg), 3600)
    m, s = divmod(resto, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def capitulos_de(descripcion: str) -> list[tuple[int, str]]:
    """Capítulos que YouTube leería de una descripción: `(segundos, título)` en orden."""
    salida = []
    for t, titulo in LINEA_CAPITULO.findall(descripcion or ""):
        try:
            salida.append((segundos(t), titulo))
        except ValueError:
            continue
    return salida


# --------------------------------------------------------------------------------------------
# Esquema


class _Modelo(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Capitulo(_Modelo):
    t: str  # "0:00", "12:34" o "1:02:03"
    titulo: str

    @field_validator("t")
    @classmethod
    def _tiempo(cls, valor: str) -> str:
        segundos(valor)
        return valor.strip()

    @property
    def segundos(self) -> int:
        return segundos(self.t)


class Localizacion(_Modelo):
    title: str
    description: str


class Lista(_Modelo):
    """Playlist de la serie. Se busca por título exacto y, si no existe, se crea privada."""

    titulo: str
    descripcion: str = ""


class Origen(_Modelo):
    """De dónde salió el paquete (lo completan los conversores)."""

    formato: str  # metadata_md | catamarca | upload_md | lote1 | a_mano
    archivo: str | None = None  # ruta relativa a la raíz del repo
    convertido: str | None = None  # ISO 8601
    notas: list[str] = Field(default_factory=list)


class Paquete(_Modelo):
    version: int = VERSION
    video: str | None = None  # archivo del video, relativo a la carpeta del paquete
    title: str
    description: str
    chapters: list[Capitulo] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    category: str = "27"
    default_language: str = "es-419"
    default_audio_language: str | None = None  # si falta, igual a default_language
    localizations: dict[str, Localizacion] = Field(default_factory=dict)
    subtitles: dict[str, str] = Field(default_factory=dict)  # idioma → .srt
    thumbnail: str | None = None
    playlist: Lista | None = None
    publish_at: str | None = None  # ISO 8601 con zona; lo aplica youtube_schedule, no la subida
    made_for_kids: bool = False
    source: Origen | None = None

    @property
    def idioma_audio(self) -> str:
        return self.default_audio_language or self.default_language

    def texto(self, idioma: str) -> Localizacion | None:
        if idioma == self.default_language:
            return Localizacion(title=self.title, description=self.description)
        return self.localizations.get(idioma)


def huella_paquete(paquete: Paquete) -> str:
    datos = json.dumps(paquete.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(datos.encode("utf-8")).hexdigest()


def cargar_paquete(ruta: Path) -> Paquete:
    """Lee y valida la forma de un `paquete.json`. Errores en castellano, con el campo."""
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ErrorDePaquete(f"No hay {ruta.name} en {ruta.parent}.") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ErrorDePaquete(f"No pude leer {ruta}: {exc.__class__.__name__}.") from exc
    except json.JSONDecodeError as exc:
        raise ErrorDePaquete(f"{ruta} no es JSON válido: {exc}.") from exc
    try:
        return Paquete.model_validate(datos)
    except ValidationError as exc:
        detalles = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '(raíz)'}: {e['msg']}" for e in exc.errors()
        )
        raise ErrorDePaquete(f"{ruta} no cumple el esquema de paquete.json: {detalles}") from exc


# --------------------------------------------------------------------------------------------
# Revisión


class Revision(BaseModel):
    valido: bool  # sin errores (puede tener faltantes)
    completo: bool  # sin errores ni faltantes contra [estandar]
    errores: list[str]
    faltantes: list[str]
    advertencias: list[str]
    idiomas: list[str]  # idiomas con título y descripción
    subtitulos: dict[str, str]  # idioma → ruta absoluta (solo los que existen)
    capitulos: int
    video: dict[str, Any] | None = None  # ruta, bytes
    miniatura: dict[str, Any] | None = None
    publish_at_utc: str | None = None
    publish_at_local: str | None = None


def fecha_de_salida(valor: str, zona: str, ahora: datetime | None = None) -> datetime:
    """ISO 8601 con zona → datetime con zona. Tiene que estar en el futuro."""
    try:
        fecha = datetime.fromisoformat(valor.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ErrorDeValidacion(
            f"publish_at «{valor}» no es una fecha ISO 8601 (ej. 2026-12-20T18:00:00-03:00)."
        ) from exc
    if fecha.tzinfo is None:
        raise ErrorDeValidacion(
            f"publish_at «{valor}» no tiene zona horaria: agregale el desfase "
            f"(ej. -03:00 para {zona})."
        )
    if fecha <= (ahora or datetime.now(UTC)):
        local = fecha.astimezone(ZoneInfo(zona))
        raise ErrorDeValidacion(f"publish_at {local:%Y-%m-%d %H:%M} ({zona}) ya pasó.")
    return fecha


def iso_utc(fecha: datetime) -> str:
    return fecha.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _probar(errores: list[str], fn: Any, *args: Any) -> None:
    try:
        fn(*args)
    except ErrorDeValidacion as exc:
        errores.append(str(exc))


def _archivo(carpeta: Path, rel: str, permitida: Path, errores: list[str], que: str) -> Path | None:
    p = Path(rel).expanduser()
    if not p.is_absolute():
        # normpath: «../x» tiene que andar aunque la carpeta del paquete todavía no exista
        p = Path(os.path.normpath(carpeta / p))
    try:
        return ruta_permitida(p, permitida)
    except ErrorDeValidacion as exc:
        errores.append(f"{que}: {exc}")
        return None


def revisar_paquete(
    paquete: Paquete,
    carpeta: Path,
    config: Config,
    ahora: datetime | None = None,
    exigir_video: bool = False,
) -> Revision:
    """Revisa un paquete contra los límites de YouTube, sus archivos y `[estandar]`."""
    errores: list[str] = []
    faltantes: list[str] = []
    advertencias: list[str] = []
    estandar = config.estandar
    permitida = config.ruta_carpeta_miniaturas

    # --- textos
    _probar(errores, validar_idioma, paquete.default_language, "idioma por defecto")
    if paquete.default_audio_language:
        _probar(errores, validar_idioma, paquete.default_audio_language, "idioma del audio")
    _probar(errores, validar_titulo, paquete.title, f"título {paquete.default_language}")
    _probar(errores, validar_descripcion, paquete.description, "descripción")
    for idioma, loc in sorted(paquete.localizations.items()):
        _probar(errores, validar_idioma, idioma, "idioma de una localización")
        if idioma == paquete.default_language:
            errores.append(
                f"localizations tiene {idioma}, que es el idioma por defecto: ese texto va en "
                "title/description."
            )
        _probar(errores, validar_titulo, loc.title, f"título {idioma}")
        _probar(errores, validar_descripcion, loc.description, f"descripción {idioma}")
    _probar(errores, validar_tags, paquete.tags)
    if not paquete.category.isdigit():
        errores.append(
            f"category tiene que ser el número de categoría (27), no «{paquete.category}»."
        )
    elif paquete.category != "27":
        advertencias.append(f"La categoría es {paquete.category}; el canal usa 27 (Educación).")
    if not paquete.tags:
        advertencias.append("No hay etiquetas.")

    # --- capítulos: los del paquete tienen que estar tal cual en la descripción principal, y
    # cada traducción tiene que tener los mismos tiempos.
    caps = [(c.segundos, c.titulo) for c in paquete.chapters]
    en_desc = capitulos_de(paquete.description)
    if caps:
        tiempos = [s for s, _ in caps]
        if len(caps) < MIN_CAPITULOS:
            errores.append(f"capítulos: hay {len(caps)}; YouTube pide al menos {MIN_CAPITULOS}.")
        if tiempos[0] != 0:
            errores.append("capítulos: el primero tiene que empezar en 0:00.")
        if any(b <= a for a, b in itertools.pairwise(tiempos)):
            errores.append("capítulos: los tiempos tienen que ir en orden creciente.")
        cortos = [
            formatear(a) for a, b in itertools.pairwise(tiempos) if 0 < b - a < SEPARACION_CAPITULOS
        ]
        if cortos:
            errores.append(
                f"capítulos: los que empiezan en {', '.join(cortos)} duran menos de "
                f"{SEPARACION_CAPITULOS} s."
            )
        if en_desc != caps:
            errores.append(
                f"capítulos: la descripción {paquete.default_language} no tiene los mismos "
                "capítulos que `chapters` (mismos tiempos y títulos, uno por línea)."
            )
    elif en_desc:
        advertencias.append(
            f"La descripción tiene {len(en_desc)} líneas de capítulos pero `chapters` está vacío."
        )
    tiempos_base = [s for s, _ in (caps or en_desc)]
    for idioma, loc in sorted(paquete.localizations.items()):
        otros = [s for s, _ in capitulos_de(loc.description)]
        if otros != tiempos_base and (estandar.mismos_capitulos or len(otros) != len(tiempos_base)):
            errores.append(
                f"capítulos {idioma}: {len(otros)} con otros tiempos; tienen que ser los mismos "
                f"{len(tiempos_base)} que en {paquete.default_language}."
            )

    # --- idiomas contra [estandar]
    if paquete.default_language != estandar.idioma_principal:
        faltantes.append(
            f"idioma por defecto {paquete.default_language}; el estándar es "
            f"{estandar.idioma_principal}."
        )
    for idioma in estandar.traducciones:
        if idioma not in paquete.localizations:
            faltantes.append(f"traducción {idioma} (título y descripción).")
    for idioma in sorted(set(paquete.localizations) - set(estandar.traducciones)):
        advertencias.append(f"La traducción {idioma} no está en [estandar].traducciones.")

    # --- archivos
    subtitulos: dict[str, str] = {}
    for idioma, rel in paquete.subtitles.items():
        _probar(errores, validar_idioma, idioma, "idioma de un subtítulo")
        real = _archivo(carpeta, rel, permitida, errores, f"subtítulo {idioma}")
        if real is None:
            continue
        try:
            validar_srt(real)
        except ErrorDeValidacion as exc:
            errores.append(f"subtítulo {idioma}: {exc}")
            continue
        subtitulos[idioma] = str(real)
    for idioma in estandar.subtitulos:
        if idioma not in paquete.subtitles:
            faltantes.append(f"subtítulo {idioma}.")
    for idioma in sorted(set(paquete.subtitles) - set(estandar.subtitulos)):
        advertencias.append(f"El subtítulo {idioma} no está en [estandar].subtitulos.")

    miniatura = None
    if paquete.thumbnail:
        real = _archivo(carpeta, paquete.thumbnail, permitida, errores, "miniatura")
        if real is not None:
            v = validar_miniatura(real, permitida)
            errores += [f"miniatura: {e}" for e in v.errores]
            advertencias += [f"miniatura: {a}" for a in v.advertencias]
            miniatura = v.model_dump(exclude={"valida", "errores", "advertencias"})
    else:
        faltantes.append("miniatura.")

    video = None
    if paquete.video:
        real = _archivo(carpeta, paquete.video, permitida, errores, "video")
        if real is not None:
            if real.suffix.lower() not in EXTENSIONES_VIDEO:
                advertencias.append(f"El video tiene extensión {real.suffix or '(ninguna)'}.")
            tamano = real.stat().st_size
            if tamano == 0:
                errores.append("video: el archivo está vacío.")
            video = {"ruta": str(real), "bytes": tamano}
    elif exigir_video:
        errores.append("Falta `video` (el archivo a subir) en el paquete.")

    if paquete.playlist is None:
        advertencias.append("No hay playlist: el video no se va a agregar a ninguna lista.")

    publish_utc = publish_local = None
    if paquete.publish_at:
        try:
            fecha = fecha_de_salida(paquete.publish_at, config.canal.zona_horaria, ahora)
            publish_utc = iso_utc(fecha)
            publish_local = fecha.astimezone(ZoneInfo(config.canal.zona_horaria)).isoformat()
        except ErrorDeValidacion as exc:
            errores.append(str(exc))

    if largo_tags(paquete.tags) > 450:
        advertencias.append(f"Las etiquetas suman {largo_tags(paquete.tags)} de 500 caracteres.")

    idiomas = [paquete.default_language, *sorted(paquete.localizations)]
    return Revision(
        valido=not errores,
        completo=not errores and not faltantes,
        errores=errores,
        faltantes=faltantes,
        advertencias=advertencias,
        idiomas=idiomas,
        subtitulos=subtitulos,
        capitulos=len(caps or en_desc),
        video=video,
        miniatura=miniatura,
        publish_at_utc=publish_utc,
        publish_at_local=publish_local,
    )


def orden_de_subtitulos(paquete: Paquete, config: Config) -> list[str]:
    """Idiomas de subtítulos en orden de prioridad: el principal primero, después los del
    estándar en su orden y al final cualquier otro."""
    principal = config.estandar.idioma_principal
    orden = [principal, *config.estandar.subtitulos]
    disponibles = list(paquete.subtitles)
    salida = [i for i in dict.fromkeys(orden) if i in disponibles]
    return salida + sorted(i for i in disponibles if i not in salida)
