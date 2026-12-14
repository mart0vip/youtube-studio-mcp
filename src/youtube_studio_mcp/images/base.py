"""Interfaz `ImageProvider` (etapa 2) y validación de miniaturas (fase 0).

La validación no usa Pillow: lee el tamaño directamente de la cabecera PNG/JPEG.
Reglas de YouTube: JPG o PNG, hasta 2 MB, 1280×720 recomendado (16:9, ancho mínimo 640).
Además, por seguridad, solo se aceptan archivos debajo de `[miniaturas].carpeta_permitida`.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import BinaryIO, Literal, Protocol, runtime_checkable

from pydantic import BaseModel

TAMANO_MAXIMO = 2 * 1024 * 1024
ANCHO_RECOMENDADO, ALTO_RECOMENDADO = 1280, 720
ANCHO_MINIMO = 640

Formato = Literal["jpeg", "png"]


@runtime_checkable
class ImageProvider(Protocol):
    """Generador de imágenes (FLUX/ComfyUI local, Gemini, OpenAI…). Se elige en la etapa 2."""

    nombre: str

    async def generar(
        self,
        prompt: str,
        destino: Path,
        *,
        ancho: int = ANCHO_RECOMENDADO,
        alto: int = ALTO_RECOMENDADO,
        referencias: list[Path] | None = None,
    ) -> Path:
        """Genera una imagen y la guarda en `destino` (que tiene que quedar debajo de la carpeta
        permitida). Devuelve la ruta final; la herramienta la valida antes de subirla."""
        ...


class ValidacionMiniatura(BaseModel):
    ruta: str
    valida: bool
    errores: list[str]
    advertencias: list[str]
    formato: Formato | None = None
    ancho: int | None = None
    alto: int | None = None
    bytes: int | None = None


# --------------------------------------------------------------------------------------------
# Lectura de cabeceras


def _tamano_png(fh: BinaryIO) -> tuple[int, int] | None:
    cabecera = fh.read(24)
    if len(cabecera) < 24 or cabecera[12:16] != b"IHDR":
        return None
    ancho, alto = struct.unpack(">II", cabecera[16:24])
    return ancho, alto


_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _tamano_jpeg(fh: BinaryIO) -> tuple[int, int] | None:
    fh.seek(2)
    while True:
        byte = fh.read(1)
        if not byte:
            return None
        if byte != b"\xff":
            continue
        marcador = fh.read(1)
        while marcador == b"\xff":  # relleno
            marcador = fh.read(1)
        if not marcador:
            return None
        m = marcador[0]
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            continue  # marcadores sin longitud
        if m == 0xD9:
            return None
        largo_b = fh.read(2)
        if len(largo_b) < 2:
            return None
        (largo,) = struct.unpack(">H", largo_b)
        if m in _SOF:
            datos = fh.read(5)
            if len(datos) < 5:
                return None
            alto, ancho = struct.unpack(">xHH", datos)
            return ancho, alto
        fh.seek(largo - 2, 1)


def leer_formato_y_tamano(ruta: Path) -> tuple[Formato | None, tuple[int, int] | None]:
    with ruta.open("rb") as fh:
        firma = fh.read(8)
        if firma == b"\x89PNG\r\n\x1a\n":
            fh.seek(0)
            return "png", _tamano_png(fh)
        if firma[:3] == b"\xff\xd8\xff":
            return "jpeg", _tamano_jpeg(fh)
    return None, None


# --------------------------------------------------------------------------------------------
# Validación


def validar_miniatura(ruta: Path | str, carpeta_permitida: Path) -> ValidacionMiniatura:
    """Valida una miniatura antes de subirla. Nunca lanza: devuelve errores y advertencias."""
    original = Path(ruta).expanduser()
    errores: list[str] = []
    advertencias: list[str] = []

    def resultado(**extra: object) -> ValidacionMiniatura:
        return ValidacionMiniatura(
            ruta=str(original),
            valida=not errores,
            errores=errores,
            advertencias=advertencias,
            **extra,  # type: ignore[arg-type]
        )

    raiz = carpeta_permitida.expanduser().resolve()
    try:
        real = original.resolve(strict=True)  # sigue symlinks: no se puede escapar con uno
    except (FileNotFoundError, OSError):
        errores.append(f"No existe el archivo {original}.")
        return resultado()
    if not real.is_relative_to(raiz):
        errores.append(
            f"La imagen tiene que estar debajo de {raiz} (carpeta_permitida en config.toml)."
        )
        return resultado()
    if not real.is_file():
        errores.append(f"{original} no es un archivo.")
        return resultado()

    peso = real.stat().st_size
    if peso > TAMANO_MAXIMO:
        errores.append(f"Pesa {peso / 1024 / 1024:.2f} MB; YouTube acepta hasta 2 MB.")

    formato, tamano = leer_formato_y_tamano(real)
    if formato is None:
        errores.append("No es JPG ni PNG (se mira el contenido, no la extensión).")
        return resultado(bytes=peso)
    extension = real.suffix.lower()
    if (formato == "png" and extension != ".png") or (
        formato == "jpeg" and extension not in (".jpg", ".jpeg")
    ):
        advertencias.append(f"La extensión {extension or '(ninguna)'} no coincide con {formato}.")
    if tamano is None:
        errores.append(f"No pude leer el tamaño del {formato}; el archivo puede estar dañado.")
        return resultado(formato=formato, bytes=peso)

    ancho, alto = tamano
    if ancho < ANCHO_MINIMO:
        errores.append(f"Mide {ancho}×{alto}; YouTube pide al menos {ANCHO_MINIMO} de ancho.")
    elif (ancho, alto) != (ANCHO_RECOMENDADO, ALTO_RECOMENDADO):
        advertencias.append(f"Mide {ancho}×{alto}; lo recomendado es 1280×720.")
    if ancho * 9 != alto * 16:
        advertencias.append("No es 16:9: YouTube la va a recortar o poner con bandas.")
    return resultado(formato=formato, ancho=ancho, alto=alto, bytes=peso)
