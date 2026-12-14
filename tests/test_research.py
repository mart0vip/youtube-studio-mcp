"""Línea B — Investigación. Todo con respuestas grabadas (respx); nada de red real."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client
from mcp.server.mcpserver import MCPServer

from youtube_studio_mcp.client import DATA_API
from youtube_studio_mcp.errores import ErrorYouTubeStudio
from youtube_studio_mcp.server import crear_servidor
from youtube_studio_mcp.tools import research
from youtube_studio_mcp.tools.research import (
    SUGERENCIAS_URL,
    Limitador,
    dias_de_periodo,
    duracion_segundos,
    interpretar_canal,
    parsear_sugerencias,
)
from youtube_studio_mcp.untrusted import TIPO, es_no_confiable

from .conftest import escribir_token

FIX = Path(__file__).parent / "fixtures" / "research"
LEJOS = 4_000_000_000.0
A = "UC" + "A" * 22
B = "UC" + "B" * 22
pytestmark = pytest.mark.anyio


def fx(nombre: str) -> dict:
    return json.loads((FIX / nombre).read_text(encoding="utf-8"))


def fx_texto(nombre: str) -> str:
    return (FIX / nombre).read_text(encoding="utf-8")


class LimitadorFalso:
    def __init__(self) -> None:
        self.llamadas = 0

    async def esperar(self) -> None:
        self.llamadas += 1


@pytest.fixture
def limitador() -> LimitadorFalso:
    return LimitadorFalso()


@pytest.fixture
def mcp(ctx, config, limitador) -> MCPServer:
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    servidor = MCPServer("prueba")
    research.register(servidor, ctx, limitador=limitador)
    return servidor


async def llamar(mcp: MCPServer, herramienta: str, args: dict | None = None):
    async with Client(mcp) as c:
        return await c.call_tool(herramienta, args or {})


def rutas_canal_a():
    """channels.list del competidor A + su playlist de subidas (2 páginas) + videos.list."""
    canales = respx.get(f"{DATA_API}/channels").respond(
        200, json=fx("channels_list_competidor_a.json")
    )

    def paginas(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("pageToken") == "PAG2":
            return httpx.Response(200, json=fx("playlist_items_a_p2.json"))
        return httpx.Response(200, json=fx("playlist_items_a_p1.json"))

    items = respx.get(f"{DATA_API}/playlistItems").mock(side_effect=paginas)
    videos = respx.get(f"{DATA_API}/videos").respond(200, json=fx("videos_list_a.json"))
    busqueda = respx.get(f"{DATA_API}/search").respond(500)
    return canales, items, videos, busqueda


# --------------------------------------------------------------------------------------------
# Funciones puras


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        (A, ("id", A)),
        ("@Competidora", ("handle", "@Competidora")),
        ("competidora", ("handle", "@competidora")),
        ("https://www.youtube.com/@competidora/videos", ("handle", "@competidora")),
        ("youtube.com/@caf%C3%A9", ("handle", "@café")),
        (f"https://m.youtube.com/channel/{A}", ("id", A)),
        ("https://www.youtube.com/user/viejo", ("usuario", "viejo")),
    ],
)
def test_interpretar_canal(entrada, esperado):
    assert interpretar_canal(entrada) == esperado


@pytest.mark.parametrize(
    "entrada", ["", "https://www.youtube.com/c/nombre", "https://example.com/@x", "a b c"]
)
def test_interpretar_canal_invalido(entrada):
    with pytest.raises(ErrorYouTubeStudio):
        interpretar_canal(entrada)


def test_parsear_sugerencias_jsonp_y_plano():
    assert parsear_sugerencias(fx_texto("sugerencias_youtube.txt")) == [
        "historia de catamarca",
        "historia de catamarca para niños",
        "historia de catamarca resumen",
    ]
    assert parsear_sugerencias(fx_texto("sugerencias_json_plano.txt")) == [
        "catamarca turismo",
        "catamarca historia",
    ]
    for basura in ["<html>error</html>", "window.f(", '{"a": 1}', "f([1])"]:
        with pytest.raises(ValueError):
            parsear_sugerencias(basura)


def test_duracion_segundos():
    assert duracion_segundos("PT1H2M3S") == 3723
    assert duracion_segundos("PT45S") == 45
    assert duracion_segundos("P1DT1M") == 86460
    assert duracion_segundos("P0D") == 0
    assert duracion_segundos(None) is None
    assert duracion_segundos("raro") is None


def test_dias_de_periodo():
    assert dias_de_periodo("30d") == 30
    assert dias_de_periodo("7 días") == 7
    assert dias_de_periodo("semana") == 7
    assert dias_de_periodo("mes") == 30
    assert dias_de_periodo("90") == 90
    for malo in ["0d", "mil", "400d"]:
        with pytest.raises(ErrorYouTubeStudio):
            dias_de_periodo(malo)


async def test_limitador_espera_entre_pedidos():
    ahora = [100.0]
    dormidas: list[float] = []

    async def dormir(seg: float) -> None:
        dormidas.append(seg)
        ahora[0] += seg

    lim = Limitador(1.0, reloj=lambda: ahora[0], dormir=dormir)
    await lim.esperar()
    ahora[0] += 0.25
    await lim.esperar()
    ahora[0] += 5
    await lim.esperar()
    assert dormidas == [pytest.approx(0.75)]


# --------------------------------------------------------------------------------------------
# Registro


async def test_el_servidor_descubre_las_herramientas(ctx):
    async with Client(crear_servidor(ctx)) as c:
        nombres = {t.name for t in (await c.list_tools()).tools}
    assert {
        "youtube_search",
        "youtube_competitors_list",
        "youtube_competitors_add",
        "youtube_competitors_remove",
        "youtube_competitor_stats",
        "youtube_competitor_videos",
        "youtube_outliers",
        "youtube_trending",
        "youtube_keyword_suggestions",
    } <= nombres


# --------------------------------------------------------------------------------------------
# youtube_search


@respx.mock
async def test_search_enriquece_marca_no_confiable_y_cachea(mcp, ctx):
    busqueda = respx.get(f"{DATA_API}/search").respond(200, json=fx("search_list.json"))
    videos = respx.get(f"{DATA_API}/videos").respond(200, json=fx("videos_list_busqueda.json"))
    canales = respx.get(f"{DATA_API}/channels").respond(200, json=fx("channels_list_busqueda.json"))
    args = {"q": "historia catamarca", "region": "ar", "idioma": "es", "orden": "vistas"}
    r = await llamar(mcp, "youtube_search", args)
    assert not r.is_error, r.content
    d = r.structured_content
    params = busqueda.calls.last.request.url.params
    assert params["q"] == "historia catamarca" and params["type"] == "video"
    assert params["order"] == "viewCount" and params["regionCode"] == "AR"
    assert params["relevanceLanguage"] == "es" and params["maxResults"] == "25"
    # una sola llamada a videos.list con todos los IDs, y una a channels.list
    assert videos.call_count == 1 and canales.call_count == 1
    assert videos.calls.last.request.url.params["id"] == "vidBusq0001,vidBusq0002"
    assert d["cuota"]["unidades_gastadas"] == 102 and d["desde_cache"] is False
    assert ctx.quota.usadas() == 102
    v1, v2, canal = d["resultados"]
    assert v1["tipo"] == "video" and v1["vistas"] == 15000 and v1["duracion_s"] == 750
    assert v1["url"] == "https://www.youtube.com/watch?v=vidBusq0001"
    assert es_no_confiable(v1["titulo"]) and "​" not in v1["titulo"]["texto"]
    assert es_no_confiable(v1["canal"]) and es_no_confiable(v1["descripcion"])
    assert len(v1["descripcion"]["texto"]) <= 301
    assert v2["likes"] is None and v2["comentarios"] == 5
    assert canal["tipo"] == "canal" and canal["suscriptores"] == 5000
    # segunda vez: de la caché, sin gastar cuota
    r2 = await llamar(mcp, "youtube_search", args)
    d2 = r2.structured_content
    assert d2["desde_cache"] is True and d2["cuota"]["unidades_gastadas"] == 0
    assert busqueda.call_count == 1 and ctx.quota.usadas() == 102


@respx.mock
async def test_search_no_gasta_si_no_alcanza_la_cuota(mcp, ctx):
    ctx.quota.registrar("search.list", veces=99)  # 9900 de 10000
    busqueda = respx.get(f"{DATA_API}/search").respond(200, json=fx("search_list.json"))
    r = await llamar(mcp, "youtube_search", {"q": "algo"})
    assert r.is_error and "100" in r.content[0].text
    assert not busqueda.called


@respx.mock
async def test_search_avisa_al_pasar_el_80(mcp, ctx):
    ctx.quota.registrar("search.list", veces=80)
    respx.get(f"{DATA_API}/search").respond(200, json={"items": []})
    r = await llamar(mcp, "youtube_search", {"q": "algo", "tipo": "canal"})
    d = r.structured_content
    assert "aviso_cuota" in d and "%" in d["aviso_cuota"]
    assert d["resultados"] == []
    assert d["cuota"]["unidades_gastadas"] == 100  # sin resultados no se enriquece


async def test_search_valida_argumentos(mcp):
    for args in [{"q": " "}, {"q": "x", "orden": "raro"}, {"q": "x", "max_resultados": 99}]:
        r = await llamar(mcp, "youtube_search", args)
        assert r.is_error


# --------------------------------------------------------------------------------------------
# Competidores


@respx.mock
async def test_competidores_agregar_listar_quitar(mcp, ctx):
    canales = respx.get(f"{DATA_API}/channels").respond(
        200, json=fx("channels_list_competidor_a.json")
    )
    r = await llamar(mcp, "youtube_competitors_add", {"canal": "https://youtube.com/@competidora"})
    assert not r.is_error, r.content
    d = r.structured_content
    assert d["agregado"] is True and d["canal"]["id"] == A
    assert canales.calls.last.request.url.params["forHandle"] == "@competidora"
    assert es_no_confiable(d["canal"]["titulo"])
    # repetido: no duplica
    r = await llamar(mcp, "youtube_competitors_add", {"canal": A})
    assert r.structured_content["agregado"] is False
    r = await llamar(mcp, "youtube_competitors_list")
    lista = r.structured_content["competidores"]
    assert [c["id"] for c in lista] == [A]
    assert es_no_confiable(lista[0]["titulo"]) and lista[0]["handle"] == "@competidora"
    assert r.structured_content["cuota"]["unidades_gastadas"] == 0
    # quitar por handle, sin llamar a la API
    antes = canales.call_count
    r = await llamar(mcp, "youtube_competitors_remove", {"canal": "@otrocanal"})
    assert r.is_error and "no está en la lista" in r.content[0].text
    r = await llamar(mcp, "youtube_competitors_remove", {"canal": "@competidora"})
    assert not r.is_error and r.structured_content["quitado"] == A
    assert canales.call_count == antes
    r = await llamar(mcp, "youtube_competitors_list")
    assert r.structured_content["competidores"] == []


@respx.mock
async def test_competidor_inexistente(mcp):
    respx.get(f"{DATA_API}/channels").respond(200, json={"items": []})
    r = await llamar(mcp, "youtube_competitors_add", {"canal": "@noexiste"})
    assert r.is_error and "No encontré" in r.content[0].text


@respx.mock
async def test_competitor_stats(mcp):
    respx.get(f"{DATA_API}/channels").respond(200, json=fx("channels_list_competidor_b.json"))
    r = await llamar(mcp, "youtube_competitor_stats", {"canal": B})
    assert not r.is_error, r.content
    c = r.structured_content["canal"]
    assert c["suscriptores"] is None and c["vistas"] == 800000 and c["videos"] == 120
    assert c["vistas_por_video"] == pytest.approx(6666.7, abs=0.1)
    assert r.structured_content["en_lista"] is False
    assert r.structured_content["cuota"]["unidades_gastadas"] == 1


@respx.mock
async def test_competitor_videos_usa_uploads_nunca_search(mcp, ctx):
    _, items, videos, busqueda = rutas_canal_a()
    r = await llamar(mcp, "youtube_competitor_videos", {"canal": A, "n": 5})
    assert not r.is_error, r.content
    d = r.structured_content
    assert not busqueda.called
    assert items.call_count == 2
    assert items.calls[0].request.url.params["playlistId"] == "UU" + "A" * 22
    assert videos.call_count == 1
    assert d["cuota"]["unidades_gastadas"] == 4  # channels + 2 playlistItems + videos
    assert [v["id"] for v in d["videos"]][:2] == ["vidA0000001", "vidA0000002"]
    assert d["mediana_vistas"] == 1100
    v1 = d["videos"][0]
    assert es_no_confiable(v1["titulo"]) and "⁦" not in v1["titulo"]["texto"]
    assert v1["vs_mediana"] == pytest.approx(9.09, abs=0.01)
    # caché: la segunda vez no gasta
    r = await llamar(mcp, "youtube_competitor_videos", {"canal": A, "n": 5})
    assert r.structured_content["cuota"]["unidades_gastadas"] == 0


async def test_competitor_videos_valida_n(mcp):
    r = await llamar(mcp, "youtube_competitor_videos", {"canal": A, "n": 0})
    assert r.is_error


# --------------------------------------------------------------------------------------------
# Outliers


@respx.mock
async def test_outliers(mcp, ctx):
    rutas_canal_a()
    await llamar(mcp, "youtube_competitors_add", {"canal": A})
    r = await llamar(mcp, "youtube_outliers", {"periodo": "30d", "umbral": 3})
    assert not r.is_error, r.content
    d = r.structured_content
    assert "mediana" in d["metodo"]
    assert d["periodo"]["dias"] == 30
    assert [o["id"] for o in d["outliers"]] == ["vidA0000001"]
    o = d["outliers"][0]
    assert o["vistas_sobre_mediana"] == pytest.approx(9.09, abs=0.01)
    assert o["vistas_por_dia"] == pytest.approx(10000 / 3.25, rel=0.01)
    assert es_no_confiable(o["titulo"]) and es_no_confiable(o["canal"])
    canal = d["canales"][0]
    assert canal["mediana_vistas"] == 1100 and canal["videos_en_periodo"] == 3
    # solo videos largos: el de 45 s queda afuera de la mediana y del período
    r = await llamar(mcp, "youtube_outliers", {"periodo": "30d", "formato": "largos"})
    canal = r.structured_content["canales"][0]
    assert canal["mediana_vistas"] == 1150 and canal["videos_en_periodo"] == 2


async def test_outliers_sin_competidores(mcp):
    r = await llamar(mcp, "youtube_outliers", {})
    assert not r.is_error
    assert r.structured_content["outliers"] == []
    assert "youtube_competitors_add" in r.structured_content["mensaje"]


@respx.mock
async def test_outliers_un_canal_que_falla_no_rompe_el_resto(mcp, ctx):
    # la ruta específica va primero: respx usa la primera que coincide
    respx.get(f"{DATA_API}/channels", params={"id": B}).respond(200, json={"items": []})
    rutas_canal_a()
    await llamar(mcp, "youtube_competitors_add", {"canal": A})
    research.Competidores(ctx.config.ruta_cache).guardar(B, "Canal B", "@canalb", None)
    r = await llamar(mcp, "youtube_outliers", {"periodo": "mes"})
    d = r.structured_content
    assert [o["id"] for o in d["outliers"]] == ["vidA0000001"]
    assert d["errores"] and d["errores"][0]["canal"] == B


# --------------------------------------------------------------------------------------------
# Tendencias


@respx.mock
async def test_trending(mcp, ctx):
    ruta = respx.get(f"{DATA_API}/videos").respond(200, json=fx("videos_most_popular.json"))
    r = await llamar(mcp, "youtube_trending", {"region": "ar", "categoria": "Música"})
    assert not r.is_error, r.content
    p = ruta.calls.last.request.url.params
    assert p["chart"] == "mostPopular" and p["regionCode"] == "AR"
    assert p["videoCategoryId"] == "10"
    d = r.structured_content
    assert d["videos"][0]["vistas"] == 2500000 and es_no_confiable(d["videos"][0]["titulo"])
    assert d["cuota"]["unidades_gastadas"] == 1
    await llamar(mcp, "youtube_trending", {"region": "AR", "categoria": "10"})
    assert ruta.call_count == 1  # misma consulta, de la caché
    r = await llamar(mcp, "youtube_trending", {"categoria": "inexistente"})
    assert r.is_error


# --------------------------------------------------------------------------------------------
# Autocompletado


@respx.mock
async def test_sugerencias(mcp, ctx, limitador):
    ruta = respx.get(SUGERENCIAS_URL).respond(
        200,
        text=fx_texto("sugerencias_youtube.txt"),
        headers={"content-type": "text/javascript; charset=UTF-8"},
    )
    args = {"semilla": "historia de catamarca", "idioma": "es", "region": "AR"}
    r = await llamar(mcp, "youtube_keyword_suggestions", args)
    assert not r.is_error, r.content
    p = ruta.calls.last.request.url.params
    assert p["client"] == "youtube" and p["ds"] == "yt"
    assert p["q"] == "historia de catamarca" and p["hl"] == "es" and p["gl"] == "AR"
    d = r.structured_content
    assert d["aproximado"] is True and "no oficial" in d["nota"]
    s = d["sugerencias"]
    assert s["tipo"] == TIPO and "historia de catamarca para niños" in s["textos"]
    assert d["pedidos"] == 1 and limitador.llamadas == 1
    assert d["cuota"]["unidades_gastadas"] == 0 and ctx.quota.usadas() == 0
    # caché de 7 días
    r = await llamar(mcp, "youtube_keyword_suggestions", args)
    assert r.structured_content["pedidos"] == 0 and ruta.call_count == 1


@respx.mock
async def test_sugerencias_expandidas(mcp, limitador):
    def responder(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"]
        return httpx.Response(200, text=json.dumps([q, [q + " uno", "comun"]]))

    ruta = respx.get(SUGERENCIAS_URL).mock(side_effect=responder)
    r = await llamar(mcp, "youtube_keyword_suggestions", {"semilla": "mate", "expandir": True})
    d = r.structured_content
    assert ruta.call_count == 27 and limitador.llamadas == 27 and d["pedidos"] == 27
    textos = d["sugerencias"]["textos"]
    assert textos.count("comun") == 1 and "mate a uno" in textos and "mate z uno" in textos


@respx.mock
async def test_sugerencias_falla_con_error_claro_y_no_rompe_el_resto(mcp):
    respx.get(SUGERENCIAS_URL).respond(503)
    r = await llamar(mcp, "youtube_keyword_suggestions", {"semilla": "algo"})
    assert r.is_error and "autocompletado" in r.content[0].text
    respx.get(SUGERENCIAS_URL).respond(200, text="<html>captcha</html>")
    r = await llamar(mcp, "youtube_keyword_suggestions", {"semilla": "otra"})
    assert r.is_error and "no oficial" in r.content[0].text
    respx.get(SUGERENCIAS_URL).mock(side_effect=httpx.ConnectError("sin red"))
    r = await llamar(mcp, "youtube_keyword_suggestions", {"semilla": "tercera"})
    assert r.is_error
    # las demás herramientas siguen andando
    r = await llamar(mcp, "youtube_competitors_list")
    assert not r.is_error
