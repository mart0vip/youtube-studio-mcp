"""Línea E: esquema y revisión de paquete.json (casos borde)."""

from __future__ import annotations

import json
import struct
from datetime import UTC, datetime
from pathlib import Path

import pytest

from youtube_studio_mcp.config import Config, Miniaturas
from youtube_studio_mcp.paquete import (
    ErrorDePaquete,
    Paquete,
    capitulos_de,
    cargar_paquete,
    fecha_de_salida,
    formatear,
    orden_de_subtitulos,
    revisar_paquete,
    segundos,
)
from youtube_studio_mcp.tools.write import ErrorDeValidacion

AHORA = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
SRT = "1\n00:00:01,000 --> 00:00:03,000\nHola\n"
CAPS = "0:00 Intro\n0:30 Medio\n1:00 Final"


def png(ancho: int = 1280, alto: int = 720) -> bytes:
    ihdr = struct.pack(">IIBBBBB", ancho, alto, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\0" * 4


@pytest.fixture
def carpeta_v(tmp_path: Path) -> Path:
    c = tmp_path / "repo" / "video"
    c.mkdir(parents=True)
    (c / "v.mp4").write_bytes(b"x" * 10)
    (c / "mini.png").write_bytes(png())
    for i in ("ES", "EN", "PT-BR", "AR"):
        (c / f"v_{i}.srt").write_text(SRT, encoding="utf-8")
    return c


@pytest.fixture
def cfg(carpeta_v: Path) -> Config:
    return Config(miniaturas=Miniaturas(carpeta_permitida=str(carpeta_v.parent)))


def base(**cambios) -> Paquete:
    datos = {
        "video": "v.mp4",
        "title": "Título",
        "description": f"Texto.\n\n{CAPS}",
        "chapters": [
            {"t": "0:00", "titulo": "Intro"},
            {"t": "0:30", "titulo": "Medio"},
            {"t": "1:00", "titulo": "Final"},
        ],
        "tags": ["a", "b c"],
        "localizations": {
            i: {"title": f"T {i}", "description": f"X.\n\n{CAPS}"} for i in ("en-US", "pt-BR", "ar")
        },
        "subtitles": {
            "es-419": "v_ES.srt",
            "en-US": "v_EN.srt",
            "pt-BR": "v_PT-BR.srt",
            "ar": "v_AR.srt",
        },
        "thumbnail": "mini.png",
        "playlist": {"titulo": "Lista"},
    }
    datos.update(cambios)
    return Paquete.model_validate(datos)


def revisar(p: Paquete, carpeta_v: Path, cfg: Config):
    return revisar_paquete(p, carpeta_v, cfg, ahora=AHORA)


def test_tiempos_y_capitulos():
    assert segundos("0:00") == 0 and segundos("1:02") == 62 and segundos("1:02:03") == 3723
    assert formatear(3723) == "1:02:03" and formatear(62) == "1:02"
    with pytest.raises(ValueError):
        segundos("1.02")
    assert capitulos_de("hola\n0:00 A\n(1:30) B\n1:02:03 C\nno 2:00 D") == [
        (0, "A"),
        (90, "B"),
        (3723, "C"),
    ]


def test_paquete_completo(carpeta_v, cfg):
    r = revisar(base(), carpeta_v, cfg)
    assert r.valido and r.completo, (r.errores, r.faltantes)
    assert r.capitulos == 3 and set(r.subtitulos) == {"es-419", "en-US", "pt-BR", "ar"}
    assert r.video["bytes"] == 10 and r.miniatura["ancho"] == 1280


@pytest.mark.parametrize(
    ("chapters", "descripcion", "error"),
    [
        ([("0:05", "A"), ("0:30", "B"), ("1:00", "C")], "0:05 A\n0:30 B\n1:00 C", "0:00"),
        ([("0:00", "A"), ("0:30", "B")], "0:00 A\n0:30 B", "al menos 3"),
        ([("0:00", "A"), ("0:05", "B"), ("1:00", "C")], "0:00 A\n0:05 B\n1:00 C", "menos de 10 s"),
        ([("0:00", "A"), ("1:00", "B"), ("0:30", "C")], "0:00 A\n1:00 B\n0:30 C", "creciente"),
        ([("0:00", "A"), ("0:30", "B"), ("1:00", "C")], "0:00 A\n0:30 B", "mismos capítulos"),
        ([("0:00", "A"), ("0:30", "B"), ("1:00", "C")], "0:00 A\n0:30 Otro\n1:00 C", "mismos"),
    ],
)
def test_capitulos_invalidos(carpeta_v, cfg, chapters, descripcion, error):
    caps = [{"t": t, "titulo": n} for t, n in chapters]
    locs = {i: {"title": "T", "description": descripcion} for i in ("en-US", "pt-BR", "ar")}
    r = revisar(base(chapters=caps, description=descripcion, localizations=locs), carpeta_v, cfg)
    assert not r.valido and any(error in e for e in r.errores), r.errores


def test_traduccion_con_otros_capitulos(carpeta_v, cfg):
    locs = base().model_dump()["localizations"]
    locs["ar"]["description"] = "X\n0:00 A\n0:40 B\n1:00 C"
    r = revisar(base(localizations=locs), carpeta_v, cfg)
    assert r.errores == [
        "capítulos ar: 3 con otros tiempos; tienen que ser los mismos 3 que en es-419."
    ]


def test_capitulos_sin_lista_solo_avisa(carpeta_v, cfg):
    r = revisar(base(chapters=[]), carpeta_v, cfg)
    assert r.valido and any("chapters` está vacío" in a for a in r.advertencias)


def test_limites_de_youtube(carpeta_v, cfg):
    r = revisar(
        base(
            title="x" * 101,
            description="á" * 2501 + f"\n{CAPS}",
            tags=["etiqueta larga número " + str(i) for i in range(30)],
        ),
        carpeta_v,
        cfg,
    )
    texto = " ".join(r.errores)
    assert "101 caracteres" in texto and "bytes" in texto and "Las etiquetas suman" in texto
    r = revisar(base(title="con <html>"), carpeta_v, cfg)
    assert any("< ni >" in e for e in r.errores)


def test_faltan_idiomas_del_estandar(carpeta_v, cfg):
    locs = {"en-US": base().model_dump()["localizations"]["en-US"]}
    r = revisar(
        base(localizations=locs, subtitles={"es-419": "v_ES.srt", "en-US": "v_EN.srt"}),
        carpeta_v,
        cfg,
    )
    assert r.valido and not r.completo
    assert r.faltantes == [
        "traducción pt-BR (título y descripción).",
        "traducción ar (título y descripción).",
        "subtítulo pt-BR.",
        "subtítulo ar.",
    ]


def test_archivos_faltantes_invalidos_o_fuera_de_la_carpeta(carpeta_v, cfg, tmp_path):
    (carpeta_v / "malo.srt").write_text("no es un srt", encoding="utf-8")
    (tmp_path / "afuera.png").write_bytes(png())
    r = revisar(
        base(
            subtitles={"es-419": "no_existe.srt", "en-US": "malo.srt"},
            thumbnail=str(tmp_path / "afuera.png"),
            video="nada.mp4",
        ),
        carpeta_v,
        cfg,
    )
    texto = "\n".join(r.errores)
    assert "subtítulo es-419: No existe" in texto
    assert "subtítulo en-US: malo.srt no es un SRT válido" in texto
    assert "miniatura: El archivo tiene que estar debajo" in texto
    assert "video: No existe" in texto


def test_miniatura_chica_y_sin_miniatura(carpeta_v, cfg):
    (carpeta_v / "chica.png").write_bytes(png(320, 180))
    r = revisar(base(thumbnail="chica.png"), carpeta_v, cfg)
    assert any("640" in e for e in r.errores)
    r = revisar(base(thumbnail=None), carpeta_v, cfg)
    assert r.valido and "miniatura." in r.faltantes


def test_publish_at(carpeta_v, cfg):
    r = revisar(base(publish_at="2026-12-20T18:00:00-03:00"), carpeta_v, cfg)
    assert r.publish_at_utc == "2026-12-20T21:00:00Z"
    assert r.publish_at_local == "2026-12-20T18:00:00-03:00"
    r = revisar(base(publish_at="2026-12-20T18:00:00"), carpeta_v, cfg)
    assert any("no tiene zona horaria" in e for e in r.errores)
    r = revisar(base(publish_at="2026-12-01T18:00:00-03:00"), carpeta_v, cfg)
    assert any("ya pasó" in e for e in r.errores)
    with pytest.raises(ErrorDeValidacion, match="ISO"):
        fecha_de_salida("el lunes", "America/Argentina/Buenos_Aires", AHORA)


def test_idioma_por_defecto_y_localizacion_duplicada(carpeta_v, cfg):
    locs = {**base().model_dump()["localizations"], "es-419": {"title": "x", "description": CAPS}}
    r = revisar(base(localizations=locs), carpeta_v, cfg)
    assert any("idioma por defecto" in e for e in r.errores)
    r = revisar(base(default_language="es"), carpeta_v, cfg)
    assert any("el estándar es es-419" in f for f in r.faltantes)


def test_exigir_video(carpeta_v, cfg):
    r = revisar_paquete(base(video=None), carpeta_v, cfg, ahora=AHORA, exigir_video=True)
    assert any("Falta `video`" in e for e in r.errores)


def test_cargar_paquete_errores_legibles(tmp_path):
    ruta = tmp_path / "paquete.json"
    with pytest.raises(ErrorDePaquete, match=r"No hay paquete\.json"):
        cargar_paquete(ruta)
    ruta.write_text("{", encoding="utf-8")
    with pytest.raises(ErrorDePaquete, match="no es JSON"):
        cargar_paquete(ruta)
    ruta.write_text(json.dumps({"title": "x", "description": "y", "otra": 1}), encoding="utf-8")
    with pytest.raises(ErrorDePaquete, match="otra"):
        cargar_paquete(ruta)
    ruta.write_text(
        json.dumps({"title": "x", "description": "y", "chapters": [{"t": "1.00", "titulo": "a"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ErrorDePaquete, match=r"chapters\.0\.t"):
        cargar_paquete(ruta)


def test_orden_de_subtitulos_espanol_primero():
    p = base(subtitles={"ar": "a", "fr": "f", "en-US": "e", "es-419": "s", "pt-BR": "p"})
    assert orden_de_subtitulos(p, Config()) == ["es-419", "en-US", "pt-BR", "ar", "fr"]
