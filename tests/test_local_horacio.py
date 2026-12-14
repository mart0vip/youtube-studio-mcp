"""Línea C: adaptador del repo de Horacio contra un árbol sintético (tests/fixtures/horacio).

El árbol se copia a una carpeta temporal en cada test: el adaptador es de solo lectura, pero así
se puede simular que el dueño archivó o movió cosas sin tocar el fixture.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from youtube_studio_mcp.config import cargar_config
from youtube_studio_mcp.errores import ErrorYouTubeStudio
from youtube_studio_mcp.local import cargar_fuente
from youtube_studio_mcp.local.base import ContentSource
from youtube_studio_mcp.local.horacio import (
    FuenteHoracio,
    idioma_de_archivo,
    leer_srt,
    leer_tsv,
    normalizar_titulo,
    similitud,
)

ARBOL = Path(__file__).parent / "fixtures" / "horacio"


@pytest.fixture
def raiz(tmp_path: Path) -> Path:
    destino = tmp_path / "Horacio"
    shutil.copytree(ARBOL, destino)
    return destino


@pytest.fixture
def config_h(carpeta: Path, raiz: Path):
    texto = (carpeta / "config.toml").read_text(encoding="utf-8")
    texto += f'\n[fuente_local]\ntipo = "horacio"\nraiz = "{raiz}"\n'
    (carpeta / "config.toml").write_text(texto, encoding="utf-8")
    return cargar_config(carpeta / "config.toml")


@pytest.fixture
def fuente(config_h) -> FuenteHoracio:
    f = cargar_fuente(config_h)
    assert isinstance(f, FuenteHoracio)
    return f


def por_clave(fuente: FuenteHoracio) -> dict:
    return {v.clave: v for v in fuente.videos()}


# --------------------------------------------------------------------------------------------
# Funciones puras


def test_idioma_de_archivo():
    assert idioma_de_archivo("Demo_P1_ES.srt") == ("Demo_P1", "es-419")
    assert idioma_de_archivo("EP-A1-01_x.PT-BR.srt") == ("EP-A1-01_x", "pt-BR")
    assert idioma_de_archivo("abc.en-US.srt") == ("abc", "en-US")
    assert idioma_de_archivo("abc.es.srt") == ("abc", "es-419")
    assert idioma_de_archivo("x_AR.srt") == ("x", "ar")
    assert idioma_de_archivo("abc.raw.srt") is None
    assert idioma_de_archivo("Simetria_v1.srt") is None


def test_leer_srt_y_tsv(tmp_path: Path):
    p = tmp_path / "a.srt"
    p.write_text(
        "﻿1\r\n00:00:01,000 --> 00:00:03,500\r\n<i>Hola</i>\r\nche\r\n\r\n"
        "2\r\n01:00:00.000 --> 01:00:02,000\r\nChau\r\n",
        encoding="utf-8",
    )
    segs = leer_srt(p)
    assert [(s.inicio, s.fin, s.texto) for s in segs] == [
        (1.0, 3.5, "Hola che"),
        (3600.0, 3602.0, "Chau"),
    ]
    t = tmp_path / "a.tsv"
    t.write_text("start\tend\ttext\n0\t1500\tUno\n1500\t3000\tDos\n", encoding="utf-8")
    assert [(s.inicio, s.fin, s.texto) for s in leer_tsv(t)] == [
        (0.0, 1.5, "Uno"),
        (1.5, 3.0, "Dos"),
    ]


def test_normalizar_y_similitud():
    assert normalizar_titulo("¡Cómo se ENTRENA la velocidad! | Horacio Anselmi") == (
        "como se entrena la velocidad"
    )
    alta = similitud(
        "Cómo se entrena la velocidad en la montaña",
        "Cómo se entrena la velocidad en la montaña | Horacio Anselmi",
    )
    baja = similitud("Cómo se entrena la velocidad en la montaña", "Receta de empanadas")
    assert alta > 0.95 and baja < 0.4


# --------------------------------------------------------------------------------------------
# Carga y protocolo


def test_cargar_fuente_devuelve_el_adaptador(fuente):
    assert isinstance(fuente, ContentSource)


def test_crear_no_lee_el_repo(carpeta: Path):
    """Crear el adaptador no escanea nada (el servidor arranca aunque la raíz no exista)."""
    texto = (carpeta / "config.toml").read_text(encoding="utf-8")
    texto += '\n[fuente_local]\nraiz = "no-existe"\n'
    (carpeta / "config.toml").write_text(texto, encoding="utf-8")
    f = cargar_fuente(cargar_config(carpeta / "config.toml"))
    assert isinstance(f, FuenteHoracio)
    assert f.videos() == []
    assert any("no existe" in n for n in f.diagnostico()["avisos"])


# --------------------------------------------------------------------------------------------
# videos()


def test_ids_desde_los_indices(fuente):
    v = por_clave(fuente)
    # fuentes.tsv con transcripción del upload/ de una serie
    p1 = v["AAAAAAAAAA1"]
    assert p1.youtube_id == "AAAAAAAAAA1"
    assert p1.serie == "Serie Demo"
    assert p1.tipo == "largo"
    # el índice de YouTube más nuevo gana (el estado-youtube viejo no pisa el título)
    assert p1.titulo == "Demo parte uno: la fuerza explicada"
    assert sorted(fuente.subtitles(p1)) == ["ar", "en-US", "es-419", "pt-BR"]
    # P2 comparte carpeta con P1 pero tiene sus propios subtítulos
    assert sorted(fuente.subtitles(v["AAAAAAAAAA2"])) == ["en-US", "es-419"]
    # subida.json de un episodio de serie
    ep = v["AAAAAAAAAA3"]
    assert ep.carpeta.name == "ep-uno"
    assert ep.titulo == "Episodio uno de la serie demo"
    assert len(fuente.subtitles(ep)) == 4


def test_shorts_propios_y_de_terceros(fuente):
    v = por_clave(fuente)
    propio = v["SHORTOWN001"]
    assert propio.tipo == "short"
    assert sorted(fuente.subtitles(propio)) == ["ar", "en-US", "es-419", "pt-BR"]  # sin .raw
    # El [ID] de las carpetas de Shorts y el nombre del .srt son del video ORIGINAL de un
    # tercero: el ID propio sale de INDICE.tsv (id_origen).
    tercero = v["TERCEROWN01"]
    assert tercero.youtube_id == "TERCEROWN01"
    assert tercero.extra["id_origen"] == "ORIGENTERC1"
    assert tercero.carpeta.name.endswith("[ORIGENTERC1]")
    assert tercero.serie == "01 - Categoria"
    assert sorted(fuente.subtitles(tercero)) == ["en-US", "es-419"]
    # un .srt de Shorts que no se puede atar a ningún ID propio queda sin youtube_id
    huerfano = v["short:HUERFANO001"]
    assert huerfano.youtube_id is None and huerfano.tipo == "short"
    assert "ORIGENTERC1" not in v  # nunca como ID propio


def test_catamarca_une_carpetas_y_toma_el_id_de_la_cola(fuente):
    v = por_clave(fuente)
    ep1 = v["EP-A1-01"]
    assert ep1.youtube_id == "CATAPUB0001"
    assert ep1.serie == "Catamarca"
    assert ep1.titulo == "Primer episodio de la gira inventada"
    assert (ep1.carpeta / "metadata.json").exists()  # gana la carpeta con metadata
    subs = fuente.subtitles(ep1)
    assert sorted(subs) == ["ar", "en-US", "es-419", "pt-BR"]
    assert subs["es-419"].name == "EP-A1-01_primero.ES.srt"  # no el _v01_paquete
    assert fuente.thumbnails(ep1)[0].name == "EP-A1-01_primero.miniatura.jpg"
    assert v["EP-A1-02"].youtube_id is None
    assert v["EP-B2-03"].youtube_id is None
    assert v["EP-B2-03"].titulo == "El salto vertical: medir antes de entrenar"


def test_videos_locales_sin_id_y_deduplicados(fuente):
    v = por_clave(fuente)
    # I02 apunta a Video7/Prueba_v1.srt; Video9 tiene el mismo contenido: se une, no se repite
    i02 = v["I02"]
    assert i02.youtube_id is None
    assert i02.carpeta.name == "Video7"
    assert i02.titulo == "Charla de prueba sobre saltos"
    assert "Video9" not in v and "Video7" not in v
    assert "Video8" in v and "Video6" in v
    assert v["F-demo"].serie is None or v["F-demo"].serie == "Serie Demo"
    # una transcripción fuera de la raíz (Drive) se saltea y queda en el diagnóstico
    assert "I01" not in v
    diag = fuente.diagnostico()
    assert diag["fuera_de_la_raiz"] == 1
    # lo archivado (sin archivos en disco) no es un video local, pero se cuenta
    assert "GONEVID0001" not in v
    assert diag["sin_archivos_locales"] >= 1


def test_ignora_carpetas(fuente):
    claves = set(por_clave(fuente))
    assert "IGNORADO001" not in claves
    assert not any(".claude" in str(x.carpeta) for x in fuente.videos())


def test_find_by_youtube_id(fuente):
    assert fuente.find_by_youtube_id("CATAPUB0001").clave == "EP-A1-01"
    assert fuente.find_by_youtube_id("noexiste123") is None


# --------------------------------------------------------------------------------------------
# transcript()


def test_transcripcion_prefiere_tiempos(fuente):
    v = por_clave(fuente)
    t = fuente.transcript(v["I02"])
    assert t.tiene_tiempos and t.origen.name == "Prueba_v1.srt"
    assert t.segmentos[0].inicio == 60.0
    # solo tsv: con tiempos, en segundos
    t8 = fuente.transcript(v["Video8"])
    assert t8.origen.suffix == ".tsv" and t8.segmentos[1].inicio == 2.0
    # solo txt: sin tiempos
    t6 = fuente.transcript(v["Video6"])
    assert not t6.tiene_tiempos and "texto plano" in t6.texto
    # otro idioma: el subtítulo de ese idioma
    ten = fuente.transcript(v["SHORTOWN001"], "en-US")
    assert ten.idioma == "en-US" and ten.texto.startswith("Hi")
    assert fuente.transcript(v["AAAAAAAAAA2"], "pt-BR") is None


def test_resumen_de_transcripcion_en_extra(fuente):
    v = por_clave(fuente)
    assert v["I02"].extra["transcripcion"]["tipo"] == "srt"
    assert v["Video8"].extra["transcripcion"]["tipo"] == "tsv"
    assert v["Video6"].extra["transcripcion"]["con_tiempos"] is False
    assert v["EP-B2-03"].extra["transcripcion"] is None


# --------------------------------------------------------------------------------------------
# Tolerancia: el dueño archiva y borra cosas


def test_tolera_archivos_y_carpetas_que_faltan(fuente, raiz: Path):
    shutil.rmtree(raiz / "Shorts")
    (raiz / "indice" / "fuentes.tsv").unlink()
    (raiz / "Catamarca" / "videos" / "cola.json").write_text("{roto", encoding="utf-8")
    v = por_clave(fuente)
    assert "SHORTOWN001" not in v
    assert "EP-A1-01" in v  # sigue saliendo de la carpeta, con el ID de INDICE.tsv
    assert v["EP-A1-01"].youtube_id == "CATAPUB0001"
    avisos = " ".join(fuente.diagnostico()["avisos"])
    assert "cola.json" in avisos


def test_transcripcion_que_desaparece_despues_de_listar(fuente, raiz: Path):
    v = por_clave(fuente)["I02"]
    (raiz / "Video7" / "Prueba_v1.srt").unlink()
    t = fuente.transcript(v)  # cae al .tsv
    assert t is not None and t.origen.suffix == ".tsv"
    (raiz / "Video7" / "Prueba_v1.tsv").unlink()
    assert fuente.transcript(v) is None


def test_no_escribe_nada_en_la_raiz(fuente, raiz: Path):
    antes = sorted((p, p.stat().st_mtime_ns) for p in raiz.rglob("*"))
    for v in fuente.videos():
        fuente.transcript(v)
        fuente.subtitles(v)
        fuente.thumbnails(v)
        fuente.package(v)
    assert sorted((p, p.stat().st_mtime_ns) for p in raiz.rglob("*")) == antes


def test_record_upload_sin_seguridad_no_escribe(fuente):
    # record_upload se prueba entero en test_record_upload.py (línea E); sin la Seguridad del
    # servidor no firma tokens ni escribe.
    v = fuente.videos()[0]
    with pytest.raises(ErrorYouTubeStudio, match="Seguridad"):
        fuente.record_upload(v, {"video": "x"})


# --------------------------------------------------------------------------------------------
# Coincidencias confirmadas de Catamarca (SQLite, nunca en el repo)


def test_coincidencia_confirmada_alimenta_videos(fuente, config_h, raiz: Path):
    fuente.coincidencias.confirmar("EP-B2-03", "CONFIRMADO1", "El salto vertical")
    v = por_clave(fuente)["EP-B2-03"]
    assert v.youtube_id == "CONFIRMADO1"
    assert v.extra["coincidencia_confirmada"] is True
    # quedó en la base de caché, no en el repo
    assert config_h.ruta_cache.exists()
    assert not list(raiz.rglob("*.sqlite"))
    # un ID que ya viene de los archivos no se pisa: se avisa el conflicto
    fuente.coincidencias.confirmar("EP-A1-01", "OTROID00001", "x")
    ep1 = por_clave(fuente)["EP-A1-01"]
    assert ep1.youtube_id == "CATAPUB0001"
    assert ep1.extra["conflictos"]
    fuente.coincidencias.borrar("EP-B2-03")
    assert por_clave(fuente)["EP-B2-03"].youtube_id is None
