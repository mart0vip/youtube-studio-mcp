"""Línea A: análisis del canal. Todo con respx, sin red real."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client

from youtube_studio_mcp.client import ANALYTICS_API, DATA_API
from youtube_studio_mcp.config import Estandar
from youtube_studio_mcp.quota import costo
from youtube_studio_mcp.server import crear_servidor
from youtube_studio_mcp.tools import analytics as an
from youtube_studio_mcp.tools.analytics import (
    ErrorDeAnalisis,
    armar_consulta,
    evaluar_estandar,
    resolver_periodo,
    resumen_curva,
    segundos_iso,
)

from .conftest import escribir_token

LEJOS = 4_000_000_000.0
FIXTURES_A = Path(__file__).parent / "fixtures" / "analytics"
pytestmark = pytest.mark.anyio

HERRAMIENTAS = {
    "youtube_channel_overview",
    "youtube_list_videos",
    "youtube_get_video",
    "youtube_channel_analytics",
    "youtube_video_analytics",
    "youtube_retention",
    "youtube_top_videos",
    "youtube_channel_trends",
    "youtube_analytics_dump",
    "youtube_audit",
}


def fx(nombre: str) -> dict:
    return json.loads((FIXTURES_A / nombre).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------------
# Analytics falsa: arma columnas a partir de dimensiones+métricas y filas inventadas.

_FLOTANTES = {
    "averageViewPercentage",
    "estimatedRevenue",
    "estimatedAdRevenue",
    "estimatedRedPartnerRevenue",
    "grossRevenue",
    "cpm",
    "playbackBasedCpm",
    "cardClickRate",
    "cardTeaserClickRate",
    "audienceWatchRatio",
    "relativeRetentionPerformance",
}
_VALORES_DIM = {
    "day": ["2026-12-01", "2026-12-02"],
    "video": ["falsoLargo1", "falsoShort1"],
    "elapsedVideoTimeRatio": [0.01, 0.25, 0.5, 0.75, 1.0],
    "ageGroup": ["age25-34", "age35-44"],
    "gender": ["male", "female"],
}


def responder_analytics(
    request: httpx.Request, *, fallan: set[str] | None = None, base: int = 100
) -> httpx.Response:
    p = request.url.params
    dims = [d for d in p.get("dimensions", "").split(",") if d]
    mets = p["metrics"].split(",")
    if fallan and set(dims) & fallan:
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": 400,
                    "message": "consulta no soportada (falsa)",
                    "errors": [{"reason": "badRequest"}],
                }
            },
        )
    cols = [{"name": c, "columnType": "X", "dataType": "Y"} for c in dims + mets]

    def metricas(k: int) -> list:
        return [
            (round(1 - k * 0.2, 2) if m == "audienceWatchRatio" else base * 0.5 + k)
            if m in _FLOTANTES
            else base + 10 * k
            for m in mets
        ]

    if not dims:
        filas = [metricas(0)]
    else:
        valores = _VALORES_DIM.get(dims[0], [f"{dims[0]}-a", f"{dims[0]}-b"])
        filas = []
        for k, v in enumerate(valores):
            extra = [_VALORES_DIM.get(d, [f"{d}-x"])[0] for d in dims[1:]]
            filas.append([v, *extra, *metricas(k)])
    return httpx.Response(
        200, json={"kind": "youtubeAnalytics#resultTable", "columnHeaders": cols, "rows": filas}
    )


def montar_data_api(*, videos: dict | None = None) -> dict[str, respx.Route]:
    rutas = {
        "channels": respx.get(f"{DATA_API}/channels").respond(200, json=fx("channels_mine.json")),
        "playlistItems": respx.get(f"{DATA_API}/playlistItems").mock(
            side_effect=lambda r: httpx.Response(
                200,
                json=fx("playlist_items_p2.json")
                if r.url.params.get("pageToken") == "PAG2"
                else fx("playlist_items_p1.json"),
            )
        ),
    }
    todos = (videos or fx("videos_list.json"))["items"]

    def videos_list(r: httpx.Request) -> httpx.Response:
        ids = r.url.params["id"].split(",")
        return httpx.Response(200, json={"items": [v for v in todos if v["id"] in ids]})

    rutas["videos"] = respx.get(f"{DATA_API}/videos").mock(side_effect=videos_list)
    return rutas


def montar_analytics(**kw) -> respx.Route:
    return respx.get(f"{ANALYTICS_API}/reports").mock(
        side_effect=lambda r: responder_analytics(r, **kw)
    )


@pytest.fixture
def con_token(config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    return config


@pytest.fixture
async def cli(ctx):
    """Una sola sesión MCP por test: al cerrarla, el servidor cierra el cliente httpx."""
    async with Client(crear_servidor(ctx)) as c:
        yield c


async def llamar(cli, nombre: str, args: dict | None = None):
    return await cli.call_tool(nombre, args or {})


# --------------------------------------------------------------------------------------------
# Registro


async def test_registra_todas_las_herramientas(ctx):
    async with Client(crear_servidor(ctx)) as c:
        nombres = {t.name for t in (await c.list_tools()).tools}
    assert nombres >= HERRAMIENTAS


# --------------------------------------------------------------------------------------------
# Funciones puras


def test_segundos_iso():
    assert segundos_iso("PT1H2M3S") == 3723
    assert segundos_iso("PT45S") == 45
    assert segundos_iso("P1DT1S") == 86401
    assert segundos_iso(None) == 0
    assert segundos_iso("raro") == 0


def test_resolver_periodo():
    from datetime import date

    hoy = date(2026, 12, 13)
    assert resolver_periodo(hoy, "28d") == (date(2026, 11, 16), hoy)
    assert resolver_periodo(hoy, "7d", fin="2026-11-30") == (date(2026, 11, 24), date(2026, 11, 30))
    assert resolver_periodo(hoy, "28d", "2026-01-01", "2026-01-31")[0] == date(2026, 1, 1)
    assert resolver_periodo(hoy, "todo")[0] == date(2005, 2, 14)
    with pytest.raises(ErrorDeAnalisis, match="periodo"):
        resolver_periodo(hoy, "un mes")
    with pytest.raises(ErrorDeAnalisis, match="posterior"):
        resolver_periodo(hoy, None, "2026-12-10", "2026-12-01")
    with pytest.raises(ErrorDeAnalisis, match="AAAA-MM-DD"):
        resolver_periodo(hoy, None, "10/12/2026")


def _consulta(**kw):
    kw.setdefault("ingresos_habilitados", True)
    kw.setdefault("metricas", None)
    kw.setdefault("dimensiones", None)
    return armar_consulta(**kw)


def test_consulta_por_defecto_y_alias():
    p = _consulta(dimensiones=["dia"])
    assert p["dimensions"] == "day" and p["sort"] == "day"
    assert "dislikes" not in p["metrics"] and p["metrics"].startswith("views,")
    p = _consulta(dimensiones=["insightTrafficSourceType"])
    assert p == {
        "metrics": "views,estimatedMinutesWatched",
        "dimensions": "insightTrafficSourceType",
    }
    p = _consulta(dimensiones=["video"])
    assert p["sort"] == "-views" and p["maxResults"] == 50
    p = _consulta(dimensiones=["edad", "genero"])
    assert p == {"metrics": "viewerPercentage", "dimensions": "ageGroup,gender"}
    p = _consulta(dimensiones=["detalle_trafico"], fuente_trafico="yt_search")
    assert p["filters"] == "insightTrafficSourceType==YT_SEARCH"
    assert p["maxResults"] == 25 and p["sort"] == "-views"
    p = _consulta(dimensiones=["pais"], video_id="falsoLargo1", orden="-views")
    assert p["filters"] == "video==falsoLargo1" and p["sort"] == "-views"
    p = _consulta(dimensiones=["dia"], metricas=["estimatedRevenue", "cpm"])
    assert p["metrics"] == "estimatedRevenue,cpm"


@pytest.mark.parametrize(
    ("kw", "mensaje"),
    [
        ({"dimensiones": ["semana"]}, "dimensión «semana» desconocida"),
        ({"metricas": ["vistas"]}, "métrica"),
        ({"dimensiones": ["dia", "day"]}, "repetidas"),
        ({"dimensiones": ["edad"], "metricas": ["views"]}, "viewerPercentage"),
        ({"dimensiones": ["edad", "dispositivo"]}, "solo se combinan"),
        # La API real rechaza edad/género con país o suscripto (verificado 2026-12-14).
        ({"dimensiones": ["edad", "genero", "pais"]}, "solo se combinan entre sí"),
        ({"dimensiones": ["genero", "suscripto"]}, "solo se combinan entre sí"),
        ({"metricas": ["viewerPercentage"]}, "edad o género"),
        (
            {"metricas": ["estimatedRevenue"], "ingresos_habilitados": False},
            "ingresos = true",
        ),
        ({"dimensiones": ["dispositivo"], "metricas": ["estimatedRevenue"]}, "ingresos solo"),
        ({"dimensiones": ["detalle_trafico"]}, "fuente_trafico"),
        (
            {
                "dimensiones": ["detalle_trafico"],
                "fuente_trafico": "YT_SEARCH",
                "max_resultados": 30,
            },
            "como mucho 25",
        ),
        ({"dimensiones": ["detalle_trafico", "dia"], "fuente_trafico": "EXT_URL"}, "sin otras"),
        ({"dimensiones": ["video"], "video_id": "falsoLargo1"}, "un solo video"),
        ({"dimensiones": ["video", "dia"]}, "va sola"),
        ({"dimensiones": ["video"], "max_resultados": 500}, "como mucho 200"),
        ({"dimensiones": ["dia"], "orden": "-likes", "metricas": ["views"]}, "ordenar"),
        ({"max_resultados": 0}, "al menos 1"),
    ],
)
def test_consultas_invalidas(kw, mensaje):
    with pytest.raises(ErrorDeAnalisis, match=mensaje):
        _consulta(**kw)


def test_resumen_curva():
    r = resumen_curva(
        [[0.0, 1.0, 0.5], [0.25, 0.7, 0.5], [0.5, 0.6, 0.5], [0.75, 0.2, 0.5], [1.0, 0.1, 0.5]]
    )
    assert r["al_25"] == 0.7 and r["al_50"] == 0.6 and r["final"] == 0.1
    assert r["mayor_caida"] == {"desde": 0.5, "hasta": 0.75, "cambio": -0.4}
    assert resumen_curva([]) == {}


def test_evaluar_estandar_reglas_de_yt_py():
    videos = {v["id"]: v for v in fx("videos_list.json")["items"]}
    std = Estandar()
    bien = evaluar_estandar(videos["falsoLargo1"], fx("captions_completo.json")["items"], std)
    assert all(r["ok"] for r in bien), [r for r in bien if not r["ok"]]
    mal = evaluar_estandar(videos["falsoShort1"], fx("captions_incompleto.json")["items"], std)
    problemas = {r["detalle"] for r in mal if r["ok"] is False}
    assert problemas == {
        "idioma por defecto es",
        "falta subtítulo en-US",
        "falta subtítulo pt-BR",
        "falta subtítulo ar",
        "subtítulo fuera del estándar: it",
        "tiene pista automática",
        "título en-US es un nombre de archivo",
        "falta título y descripción pt-BR",
        "falta título y descripción ar",
        "localización fuera del estándar: fr",
        "stats ocultas",
    }
    # capítulos: la descripción no tiene, la traducción tampoco → coincide
    assert {"regla": "capitulos:en-US", "ok": True, "detalle": None} in mal


def test_evaluar_estandar_capitulos_y_sin_pistas():
    v = fx("videos_list.json")["items"][0]
    v = json.loads(json.dumps(v))
    v["localizations"]["pt-BR"]["description"] = "0:00 Só um"
    reglas = evaluar_estandar(v, None, Estandar())
    detalles = {r["regla"]: r for r in reglas}
    assert detalles["capitulos:pt-BR"]["detalle"] == "capítulos pt-BR: 1 de 3"
    assert detalles["subtitulo:es-419"]["ok"] is None
    assert detalles["sin_pista_automatica"]["ok"] is None
    sin_cap = evaluar_estandar(v, None, Estandar(mismos_capitulos=False))
    assert not any(r["regla"].startswith("capitulos:") for r in sin_cap)


# --------------------------------------------------------------------------------------------
# Data API


@respx.mock
async def test_overview_cuesta_1_y_queda_en_cache(cli, ctx, con_token):
    rutas = montar_data_api()
    r = await llamar(cli, "youtube_channel_overview")
    assert not r.is_error, r.content
    d = r.structured_content
    assert d["suscriptores"] == 4321 and d["videos"] == 3
    assert d["playlist_subidas"] == "UU0cTruCfd6akE5Z6h422Aqg"
    assert d["coincide_con_config"] is True
    await llamar(cli, "youtube_channel_overview")
    assert rutas["channels"].call_count == 1
    assert ctx.quota.usadas() == 1
    assert ctx.cache.obtener("uploads_playlist", "mine") == "UU0cTruCfd6akE5Z6h422Aqg"


@respx.mock
async def test_list_videos_pagina_sin_volver_a_pedir_el_canal(cli, ctx, con_token):
    rutas = montar_data_api()
    r = await llamar(cli, "youtube_list_videos", {"max_resultados": 2})
    assert not r.is_error, r.content
    d = r.structured_content
    assert [v["id"] for v in d["videos"]] == ["falsoShort1", "falsoLargo1"]
    assert d["siguiente_pagina"] == "PAG2" and d["total"] == 3
    corto = d["videos"][0]
    assert corto["es_short_probable"] is True and corto["vistas"] == 900
    assert corto["duracion_segundos"] == 45
    pedido = rutas["playlistItems"].calls.last.request.url.params
    assert pedido["playlistId"] == "UU0cTruCfd6akE5Z6h422Aqg" and pedido["maxResults"] == "2"

    r = await llamar(cli, "youtube_list_videos", {"pagina": "PAG2", "max_resultados": 2})
    d = r.structured_content
    assert [v["id"] for v in d["videos"]] == ["falsoPriv01"]
    assert d["videos"][0]["publish_at"] == "2026-12-20T21:00:00Z"
    assert d["siguiente_pagina"] is None
    assert rutas["channels"].call_count == 1  # la playlist de subidas quedó en caché
    assert ctx.quota.usadas() == 1 + 2 + 2


@respx.mock
async def test_list_videos_max_fuera_de_rango(cli, ctx, con_token):
    r = await llamar(cli, "youtube_list_videos", {"max_resultados": 51})
    assert r.is_error and "1 a 50" in r.content[0].text


@respx.mock
async def test_get_video_propio(cli, ctx, con_token):
    montar_data_api()
    r = await llamar(cli, "youtube_get_video", {"video_id": "falsoLargo1"})
    assert not r.is_error, r.content
    d = r.structured_content
    assert d["propio"] is True and d["titulo"] == "Video largo de prueba"
    assert d["capitulos_en_descripcion"] == 3
    assert set(d["localizaciones"]) == {"en-US", "pt-BR", "ar"}
    assert d["subtitulos_en_youtube"] is True
    assert ctx.quota.usadas() == 1


@respx.mock
async def test_get_video_ajeno_marca_texto_no_confiable(cli, ctx, con_token):
    montar_data_api(videos=fx("video_ajeno.json"))
    r = await llamar(cli, "youtube_get_video", {"video_id": "ajenoVideo1"})
    d = r.structured_content
    assert d["propio"] is False
    assert d["titulo"]["tipo"] == "contenido_no_confiable"
    assert d["descripcion"]["texto"] == "Texto de un tercero"


@respx.mock
async def test_get_video_inexistente_y_id_invalido(cli, ctx, con_token):
    montar_data_api()
    r = await llamar(cli, "youtube_get_video", {"video_id": "noExiste123"})
    assert r.is_error and "No encontré" in r.content[0].text
    r = await llamar(cli, "youtube_get_video", {"video_id": "corto"})
    assert r.is_error and "no parece un ID" in r.content[0].text


# --------------------------------------------------------------------------------------------
# Analytics


@respx.mock
async def test_channel_analytics_fechas_y_sin_cuota(cli, ctx, con_token):
    ruta = montar_analytics()
    r = await llamar(
        cli, "youtube_channel_analytics", {"dimensiones": ["fuente_trafico"], "periodo": "28d"}
    )
    assert not r.is_error, r.content
    d = r.structured_content
    p = ruta.calls.last.request.url.params
    assert p["ids"] == "channel==MINE"
    # reloj de los tests: 2026-12-13 18:00 UTC = 10:00 del Pacífico
    assert (p["startDate"], p["endDate"]) == ("2026-11-16", "2026-12-13")
    assert d["columnas"] == ["insightTrafficSourceType", "views", "estimatedMinutesWatched"]
    assert len(d["filas"]) == 2
    assert ctx.quota.usadas() == 0


@respx.mock
async def test_channel_analytics_error_claro_sin_llamar(cli, ctx, con_token):
    ruta = montar_analytics()
    r = await llamar(
        cli, "youtube_channel_analytics", {"dimensiones": ["edad"], "metricas": ["views"]}
    )
    assert r.is_error and "viewerPercentage" in r.content[0].text
    assert not ruta.called


@respx.mock
async def test_ingresos_deshabilitados(cli, ctx, con_token):
    ctx.config.auth.ingresos = False
    r = await llamar(cli, "youtube_channel_analytics", {"metricas": ["estimatedRevenue"]})
    assert r.is_error and "ingresos" in r.content[0].text


def _tipos_en_cache(config) -> list[str]:
    with sqlite3.connect(config.ruta_cache) as db:
        return [f[0] for f in db.execute("SELECT tipo FROM cache ORDER BY tipo")]


@respx.mock
async def test_cache_dias_cerrados_sin_vencimiento_y_hoy_una_hora(cli, ctx, con_token):
    ruta = montar_analytics()
    args = {"dimensiones": ["dia"], "inicio": "2026-11-01", "fin": "2026-11-30"}
    await llamar(cli, "youtube_channel_analytics", args)
    await llamar(cli, "youtube_channel_analytics", args)
    assert ruta.call_count == 1
    await llamar(cli, "youtube_channel_analytics", {"dimensiones": ["dia"], "periodo": "7d"})
    await llamar(cli, "youtube_channel_analytics", {"dimensiones": ["dia"], "periodo": "7d"})
    assert ruta.call_count == 2
    assert _tipos_en_cache(con_token) == ["analytics_cerrado", "analytics_hoy"]
    with sqlite3.connect(con_token.ruta_cache) as db:
        vencimientos = dict(db.execute("SELECT tipo, vence - guardado FROM cache"))
    assert vencimientos["analytics_cerrado"] is None
    assert vencimientos["analytics_hoy"] == pytest.approx(3600)


@respx.mock
async def test_video_analytics_filtra_por_video(cli, ctx, con_token):
    ruta = montar_analytics()
    r = await llamar(
        cli,
        "youtube_video_analytics",
        {"video_id": "falsoLargo1", "dimensiones": ["suscripto"], "periodo": "90d"},
    )
    assert not r.is_error, r.content
    p = ruta.calls.last.request.url.params
    assert p["filters"] == "video==falsoLargo1"
    assert p["dimensions"] == "subscribedStatus"
    r = await llamar(cli, "youtube_video_analytics", {"video_id": "x", "dimensiones": ["dia"]})
    assert r.is_error
    r = await llamar(
        cli, "youtube_video_analytics", {"video_id": "falsoLargo1", "dimensiones": ["video"]}
    )
    assert r.is_error and "un solo video" in r.content[0].text


@respx.mock
async def test_retencion(cli, ctx, con_token):
    montar_data_api()
    ruta = montar_analytics()
    r = await llamar(cli, "youtube_retention", {"video_id": "falsoLargo1"})
    assert not r.is_error, r.content
    d = r.structured_content
    p = ruta.calls.last.request.url.params
    assert p["metrics"] == "audienceWatchRatio,relativeRetentionPerformance"
    assert p["dimensions"] == "elapsedVideoTimeRatio"
    assert p["filters"] == "video==falsoLargo1"
    assert p["startDate"] == "2026-10-01"  # desde la publicación
    assert len(d["curva"]) == 5 and d["curva"][0]["posicion"] == 0.01
    assert d["resumen"]["inicio"] == 1.0 and d["duracion_segundos"] == 750
    assert ctx.quota.usadas() == 1


@respx.mock
async def test_top_videos(cli, ctx, con_token):
    montar_data_api()
    ruta = montar_analytics()
    r = await llamar(cli, "youtube_top_videos", {"metrica": "subscribersGained", "n": 5})
    assert not r.is_error, r.content
    p = ruta.calls.last.request.url.params
    assert p["dimensions"] == "video" and p["sort"] == "-subscribersGained"
    assert p["maxResults"] == "5"
    d = r.structured_content
    assert d["videos"][0]["video"] == "falsoLargo1"
    assert d["videos"][0]["titulo"] == "Video largo de prueba"
    assert d["videos"][1]["es_short_probable"] is True
    assert ctx.quota.usadas() == 1
    r = await llamar(cli, "youtube_top_videos", {"metrica": "averageViewDuration"})
    assert r.is_error and "Opciones" in r.content[0].text


@respx.mock
async def test_tendencias_compara_con_el_periodo_anterior(cli, ctx, con_token):
    def responder(request: httpx.Request) -> httpx.Response:
        actual = request.url.params["startDate"] == "2026-11-16"
        return responder_analytics(request, base=150 if actual else 100)

    ruta = respx.get(f"{ANALYTICS_API}/reports").mock(side_effect=responder)
    r = await llamar(cli, "youtube_channel_trends", {"periodo": "28d"})
    assert not r.is_error, r.content
    d = r.structured_content
    assert d["periodo"] == {"inicio": "2026-11-16", "fin": "2026-12-13", "dias": 28}
    assert d["anterior"] == {"inicio": "2026-10-19", "fin": "2026-11-15", "dias": 28}
    vistas = d["metricas"]["views"]
    assert vistas == {"actual": 150, "anterior": 100, "cambio": 50, "cambio_pct": 50.0}
    assert "estimatedRevenue" in d["metricas"]
    assert d["metricas"]["suscriptores_netos"]["actual"] == 0
    assert ruta.call_count == 4  # totales e ingresos, actual y anterior


@respx.mock
async def test_tendencias_sin_permiso_de_ingresos_sigue(cli, ctx, con_token):
    def responder(request: httpx.Request) -> httpx.Response:
        if "estimatedRevenue" in request.url.params["metrics"]:
            return httpx.Response(403, json={"error": {"code": 403, "message": "Forbidden"}})
        return responder_analytics(request)

    respx.get(f"{ANALYTICS_API}/reports").mock(side_effect=responder)
    r = await llamar(cli, "youtube_channel_trends", {"periodo": "7d"})
    assert not r.is_error, r.content
    assert "estimatedRevenue" not in r.structured_content["metricas"]
    assert "Ingresos no disponibles" in r.structured_content["notas"][0]


# --------------------------------------------------------------------------------------------
# Auditoría


def _montar_pistas() -> respx.Route:
    def responder(r: httpx.Request) -> httpx.Response:
        vid = r.url.params["videoId"]
        if vid == "falsoLargo1":
            return httpx.Response(200, json=fx("captions_completo.json"))
        if vid == "falsoShort1":
            return httpx.Response(200, json=fx("captions_incompleto.json"))
        return httpx.Response(200, json={"items": []})

    return respx.get(f"{DATA_API}/captions").mock(side_effect=responder)


@respx.mock
async def test_audit_todos(cli, ctx, con_token):
    escribir_token(con_token, "escritura", "token_legado_force_ssl.json", LEJOS)
    montar_data_api()
    pistas = _montar_pistas()
    r = await llamar(cli, "youtube_audit", {})
    assert not r.is_error, r.content
    d = r.structured_content
    assert [v["id"] for v in d["videos"]] == ["falsoLargo1", "falsoShort1", "falsoPriv01"]
    largo, corto, prog = d["videos"]
    assert largo["ok"] and largo["problemas"] == [] and "stats_publicas" in largo["pasa"]
    assert not corto["ok"] and "tiene pista automática" in corto["problemas"]
    assert prog["estado"] == "programado" and prog["fecha"] == "2026-12-20 18:00"
    assert "falta subtítulo es-419" in prog["problemas"]
    assert d["resumen"] == "1/3 sin problemas."
    # captions.list va con el token de escritura y cuesta 50 por video
    auth = pistas.calls.last.request.headers["Authorization"]
    assert auth == "Bearer ya29.acceso-falso-escritura"
    assert ctx.quota.estado().por_operacion["captions.list"] == 150
    assert costo("captions.list") == 50


@respx.mock
async def test_audit_pide_aceptar_costo(cli, ctx, con_token, monkeypatch):
    monkeypatch.setattr(an, "COSTO_SUBTITULOS_SIN_PEDIR", 100)
    escribir_token(con_token, "escritura", "token_legado_force_ssl.json", LEJOS)
    montar_data_api()
    pistas = _montar_pistas()
    r = await llamar(cli, "youtube_audit", {"video_id": "todos"})
    d = r.structured_content
    assert not pistas.called
    assert any("aceptar_costo=true" in n for n in d["notas"])
    assert "subtitulo:es-419" in d["videos"][0]["sin_verificar"]
    r = await llamar(cli, "youtube_audit", {"video_id": "todos", "aceptar_costo": True})
    assert pistas.call_count == 3
    assert r.structured_content["videos"][0]["sin_verificar"] == []


@respx.mock
async def test_audit_un_video_sin_token_de_escritura(cli, ctx, con_token):
    montar_data_api()
    pistas = _montar_pistas()
    r = await llamar(cli, "youtube_audit", {"video_id": "falsoShort1"})
    assert not r.is_error, r.content
    d = r.structured_content
    assert not pistas.called
    assert len(d["videos"]) == 1
    assert "stats ocultas" in d["videos"][0]["problemas"]
    assert any("token de escritura" in n for n in d["notas"])


@respx.mock
async def test_audit_rechaza_video_ajeno(cli, ctx, con_token):
    montar_data_api(videos=fx("video_ajeno.json"))
    r = await llamar(cli, "youtube_audit", {"video_id": "ajenoVideo1", "subtitulos": False})
    assert r.is_error and "canal configurado" in r.content[0].text


def test_estandar_desde_config_se_respeta():
    std = Estandar(idioma_principal="es", traducciones=["en"], subtitulos=["es"])
    v = {
        "snippet": {"defaultLanguage": "es", "description": ""},
        "status": {"publicStatsViewable": True},
        "localizations": {"en": {"title": "x", "description": ""}},
    }
    pistas = [{"snippet": {"language": "es", "trackKind": "standard"}}]
    assert all(r["ok"] for r in evaluar_estandar(v, pistas, std))
