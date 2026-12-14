from datetime import UTC, datetime

import pytest

from youtube_studio_mcp.quota import (
    ContadorDeCuota,
    OperacionDesconocida,
    costo,
    costo_total,
    dia_de_cuota,
    proximo_reinicio,
)


@pytest.mark.parametrize(
    ("operacion", "unidades"),
    [
        ("channels.list", 1),
        ("videos.list", 1),
        ("playlistItems.list", 1),
        ("search.list", 100),
        ("videos.update", 50),
        ("playlists.insert", 50),
        ("playlistItems.insert", 50),
        ("commentThreads.insert", 50),
        ("thumbnails.set", 50),
        ("captions.insert", 400),
        ("captions.update", 400),
        ("captions.download", 200),
        ("videos.insert", 1600),
        ("analytics.reports.query", 0),
    ],
)
def test_tabla_de_costos_del_plan(operacion, unidades):
    assert costo(operacion) == unidades


def test_escritura_desconocida_es_error():
    with pytest.raises(OperacionDesconocida, match="COSTOS"):
        costo("videos.inventado")


def test_costo_total():
    assert costo_total(["videos.list", "videos.update", "thumbnails.set"]) == 101


def test_dia_de_cuota_en_hora_del_pacifico():
    # 07:59 UTC del 14/12 = 23:59 PST del 13/12
    assert dia_de_cuota(datetime(2026, 12, 14, 7, 59, tzinfo=UTC)).isoformat() == "2026-12-13"
    assert dia_de_cuota(datetime(2026, 12, 14, 8, 0, tzinfo=UTC)).isoformat() == "2026-12-14"
    # En julio rige PDT (UTC-7)
    assert dia_de_cuota(datetime(2026, 7, 1, 6, 59, tzinfo=UTC)).isoformat() == "2026-06-30"
    assert dia_de_cuota(datetime(2026, 7, 1, 7, 0, tzinfo=UTC)).isoformat() == "2026-07-01"
    with pytest.raises(ValueError):
        dia_de_cuota(datetime(2026, 1, 1))


def test_proximo_reinicio():
    r = proximo_reinicio(datetime(2026, 12, 13, 18, 0, tzinfo=UTC))
    assert r.astimezone(UTC) == datetime(2026, 12, 14, 8, 0, tzinfo=UTC)


def test_contador_acumula_y_se_reinicia_a_medianoche_del_pacifico(config, reloj):
    c = ContadorDeCuota(config.ruta_cache, diaria=10000, reloj=reloj)
    reloj.momento = datetime(2026, 12, 14, 7, 30, tzinfo=UTC)  # 23:30 PST del 13
    c.registrar("search.list")
    c.registrar("videos.list", veces=3)
    e = c.estado()
    assert e.usadas == 103 and e.restantes == 9897 and e.dia == "2026-12-13"
    assert e.por_operacion == {"search.list": 100, "videos.list": 3}
    reloj.momento = datetime(2026, 12, 14, 8, 0, 1, tzinfo=UTC)  # 00:00:01 PST del 14
    assert c.usadas() == 0
    assert c.estado().dia == "2026-12-14"


def test_reinicio_mostrado_en_hora_argentina(config, reloj):
    c = ContadorDeCuota(config.ruta_cache, reloj=reloj)
    e = c.estado()
    assert e.se_reinicia_local.startswith("2026-12-14T05:00:00-03:00")


def test_persiste_entre_instancias(config, reloj):
    ContadorDeCuota(config.ruta_cache, reloj=reloj).registrar("videos.update")
    assert ContadorDeCuota(config.ruta_cache, reloj=reloj).usadas() == 50


def test_aviso_al_80_por_ciento(config, reloj):
    c = ContadorDeCuota(config.ruta_cache, diaria=1000, aviso=0.8, reloj=reloj)
    for _ in range(7):
        c.registrar("search.list")
    assert not c.estado().aviso and c.estado().mensaje is None
    c.registrar("search.list")
    e = c.estado()
    assert e.aviso and "80%" in e.mensaje
    c.registrar("search.list", veces=2)
    e = c.estado()
    assert e.restantes == 0 and "agotada" in e.mensaje
    assert not c.alcanza(1)
