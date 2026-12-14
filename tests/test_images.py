import os
import struct
import zlib
from pathlib import Path

import pytest

from youtube_studio_mcp.images.base import (
    ImageProvider,
    leer_formato_y_tamano,
    validar_miniatura,
)


def png(ancho: int, alto: int, relleno: int = 0) -> bytes:
    ihdr = struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0)
    chunk = (
        struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    )
    return b"\x89PNG\r\n\x1a\n" + chunk + b"\x00" * relleno


def jpeg(ancho: int, alto: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, alto, ancho, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


@pytest.fixture
def permitida(tmp_path: Path) -> Path:
    p = tmp_path / "permitida"
    p.mkdir()
    return p


def test_lee_tamano_png_y_jpeg(tmp_path):
    (tmp_path / "a.png").write_bytes(png(1280, 720))
    (tmp_path / "b.jpg").write_bytes(jpeg(1920, 1080))
    assert leer_formato_y_tamano(tmp_path / "a.png") == ("png", (1280, 720))
    assert leer_formato_y_tamano(tmp_path / "b.jpg") == ("jpeg", (1920, 1080))


def test_miniatura_ideal(permitida):
    (permitida / "mini.jpg").write_bytes(jpeg(1280, 720))
    v = validar_miniatura(permitida / "mini.jpg", permitida)
    assert v.valida and not v.errores and not v.advertencias
    assert (v.formato, v.ancho, v.alto) == ("jpeg", 1280, 720)


def test_otro_tamano_16_9_es_advertencia(permitida):
    (permitida / "m.png").write_bytes(png(1920, 1080))
    v = validar_miniatura(permitida / "m.png", permitida)
    assert v.valida and "1280×720" in v.advertencias[0]


def test_no_16_9_y_angosta(permitida):
    (permitida / "m.png").write_bytes(png(500, 500))
    v = validar_miniatura(permitida / "m.png", permitida)
    assert not v.valida
    assert any("640" in e for e in v.errores)
    assert any("16:9" in a for a in v.advertencias)


def test_mas_de_2_mb(permitida):
    (permitida / "m.png").write_bytes(png(1280, 720, relleno=2 * 1024 * 1024))
    v = validar_miniatura(permitida / "m.png", permitida)
    assert not v.valida and "2 MB" in v.errores[0]


def test_formato_por_contenido_no_por_extension(permitida):
    (permitida / "m.png").write_bytes(b"GIF89a" + b"\x00" * 20)
    assert not validar_miniatura(permitida / "m.png", permitida).valida
    (permitida / "m2.png").write_bytes(jpeg(1280, 720))
    v = validar_miniatura(permitida / "m2.png", permitida)
    assert v.valida and "extensión" in v.advertencias[0]


def test_fuera_de_la_carpeta_permitida(tmp_path, permitida):
    afuera = tmp_path / "afuera.jpg"
    afuera.write_bytes(jpeg(1280, 720))
    v = validar_miniatura(afuera, permitida)
    assert not v.valida and "debajo de" in v.errores[0]
    # tampoco con ../
    v = validar_miniatura(permitida / ".." / "afuera.jpg", permitida)
    assert not v.valida


def test_symlink_que_escapa(tmp_path, permitida):
    afuera = tmp_path / "secreto.jpg"
    afuera.write_bytes(jpeg(1280, 720))
    os.symlink(afuera, permitida / "trampa.jpg")
    assert not validar_miniatura(permitida / "trampa.jpg", permitida).valida


def test_inexistente_y_carpeta(permitida):
    assert "No existe" in validar_miniatura(permitida / "nada.jpg", permitida).errores[0]
    (permitida / "sub").mkdir()
    assert not validar_miniatura(permitida / "sub", permitida).valida


def test_jpeg_truncado(permitida):
    (permitida / "m.jpg").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    v = validar_miniatura(permitida / "m.jpg", permitida)
    assert not v.valida and "tamaño" in v.errores[0]


def test_protocolo_image_provider():
    class Falso:
        nombre = "falso"

        async def generar(self, prompt, destino, *, ancho=1280, alto=720, referencias=None):
            return destino

    assert isinstance(Falso(), ImageProvider)
