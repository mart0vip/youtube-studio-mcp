import httpx
import pytest
import respx

from youtube_studio_mcp.auth import TOKEN_URL
from youtube_studio_mcp.client import (
    ANALYTICS_API,
    DATA_API,
    CuotaAgotada,
    ErrorDeRed,
    NoAutorizado,
    NoEncontrado,
)
from youtube_studio_mcp.quota import OperacionDesconocida

from .conftest import escribir_token, fixture_json

LEJOS = 4_000_000_000.0
pytestmark = pytest.mark.anyio


@respx.mock
async def test_lectura_manda_bearer_y_descuenta_cuota(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    ruta = respx.get(f"{DATA_API}/channels").respond(
        200, json=fixture_json("channels_list_mine.json")
    )
    canal = await ctx.client.lectura.mi_canal()
    assert canal["id"] == "UC0cTruCfd6akE5Z6h422Aqg"
    req = ruta.calls.last.request
    assert req.headers["Authorization"] == "Bearer ya29.acceso-falso-lectura"
    assert req.url.params["mine"] == "true"
    assert ctx.quota.usadas() == 1


@respx.mock
async def test_params_none_no_se_mandan(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    ruta = respx.get(f"{DATA_API}/videos").respond(200, json={"items": []})
    await ctx.client.lectura.data("videos.list", params={"part": "id", "pageToken": None})
    assert "pageToken" not in ruta.calls.last.request.url.params


@respx.mock
async def test_update_usa_put_y_cuesta_50(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    ruta = respx.put(f"{DATA_API}/videos").respond(200, json={"id": "v1"})
    await ctx.client.escritura.data(
        "videos.update", params={"part": "snippet"}, cuerpo={"id": "v1"}
    )
    assert ruta.called
    assert ctx.quota.usadas() == 50


@respx.mock
async def test_quota_exceeded_se_tipa_y_no_se_reintenta(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    ruta = respx.get(f"{DATA_API}/search").respond(
        403, json=fixture_json("error_quota_exceeded.json")
    )
    with pytest.raises(CuotaAgotada, match="quotaExceeded"):
        await ctx.client.lectura.data("search.list", params={"q": "x"})
    assert ruta.call_count == 1
    assert ctx.quota.usadas() == 100  # Google cobra aunque falle


@respx.mock
async def test_404_tipado(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    respx.get(f"{DATA_API}/videos").respond(
        404, json=fixture_json("error_video_no_encontrado.json")
    )
    with pytest.raises(NoEncontrado) as e:
        await ctx.client.lectura.data("videos.list")
    assert e.value.razon == "videoNotFound" and e.value.status == 404


@respx.mock
async def test_401_refresca_y_reintenta_una_vez(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    refresco = respx.post(TOKEN_URL).respond(
        200, json=fixture_json("respuesta_token_refresco.json")
    )
    api = respx.get(f"{DATA_API}/channels").mock(
        side_effect=[
            httpx.Response(401, json=fixture_json("error_no_autorizado.json")),
            httpx.Response(200, json=fixture_json("channels_list_mine.json")),
        ]
    )
    assert (await ctx.client.lectura.mi_canal())["id"].startswith("UC")
    assert refresco.call_count == 1 and api.call_count == 2
    assert api.calls.last.request.headers["Authorization"] == "Bearer ya29.acceso-falso-refrescado"
    assert ctx.quota.usadas() == 1


@respx.mock
async def test_401_dos_veces_es_error(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    respx.post(TOKEN_URL).respond(200, json=fixture_json("respuesta_token_refresco.json"))
    respx.get(f"{DATA_API}/channels").respond(401, json=fixture_json("error_no_autorizado.json"))
    with pytest.raises(NoAutorizado):
        await ctx.client.lectura.mi_canal()


@respx.mock
async def test_analytics_no_consume_cuota(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    respx.get(f"{ANALYTICS_API}/reports").respond(
        200, json=fixture_json("analytics_reports_query.json")
    )
    datos = await ctx.client.lectura.analytics({"ids": "channel==MINE", "metrics": "views"})
    assert datos["rows"][0] == ["2026-12-01", 120]
    assert ctx.quota.usadas() == 0
    assert ctx.quota.estado().por_operacion == {"analytics.reports.query": 0}


@respx.mock
async def test_error_de_red(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    respx.get(f"{DATA_API}/channels").mock(side_effect=httpx.ConnectError("sin red"))
    with pytest.raises(ErrorDeRed):
        await ctx.client.lectura.mi_canal()
    assert ctx.quota.usadas() == 0


async def test_operacion_sin_costo_declarado_no_sale(ctx, config):
    escribir_token(config, "escritura", "token_legado_force_ssl.json", LEJOS)
    with pytest.raises(OperacionDesconocida):
        await ctx.client.escritura.data("videos.inventado")
