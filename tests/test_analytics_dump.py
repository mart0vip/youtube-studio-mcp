"""youtube_analytics_dump: mismo JSON que bajar_analytics.py (paridad de estructura con una
muestra sintética armada a partir de la forma de un volcado real; los números e IDs son
inventados)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
import respx
from mcp import Client

from youtube_studio_mcp.client import ANALYTICS_API, DATA_API
from youtube_studio_mcp.server import crear_servidor

from .conftest import escribir_token
from .test_analytics import FIXTURES_A, fx, montar_data_api, responder_analytics

LEJOS = 4_000_000_000.0
pytestmark = pytest.mark.anyio


@pytest.fixture
def con_token(config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    return config


@pytest.fixture
async def cli(ctx):
    async with Client(crear_servidor(ctx)) as c:
        yield c


@pytest.fixture
def salida(tmp_path: Path) -> Path:
    carpeta = tmp_path / "datos"
    carpeta.mkdir()
    return carpeta


def montar_analytics_dump() -> respx.Route:
    # La consulta de playlists falla, como en el volcado real de muestra.
    return respx.get(f"{ANALYTICS_API}/reports").mock(
        side_effect=lambda r: responder_analytics(r, fallan={"playlist"})
    )


# --------------------------------------------------------------------------------------------
# Comparación de estructura


def _clase(valor) -> str:
    if isinstance(valor, bool) or valor is None:
        return type(valor).__name__
    if isinstance(valor, int | float):
        return "numero"
    return type(valor).__name__


def comparar_estructura(generado: dict, muestra: dict) -> None:
    """Compara clave por clave. Falla con un mensaje que dice dónde difiere."""
    assert list(generado) == list(muestra), "claves de primer nivel u orden distintos"
    for clave, esperado in muestra.items():
        real = generado[clave]
        if clave == "canal":
            assert list(real) == list(esperado), clave
            assert set(real["stats"]) == set(esperado["stats"]), "canal.stats"
        elif clave == "videos_data":
            assert real, "videos_data vacío"
            for v in real:
                assert list(v) == list(esperado[0]), f"videos_data[{v.get('id')}]"
                assert set(v["stats"]) == set(esperado[0]["stats"]), "videos_data.stats"
                assert all(isinstance(v[k], str) for k in ("id", "titulo", "duracion"))
        elif clave == "retencion":
            assert isinstance(real, dict) and real
            muestra_filas = next(iter(esperado.values()))
            for vid, filas in real.items():
                assert isinstance(filas, list), vid
                for f in filas:
                    assert len(f) == len(muestra_filas[0])
                    assert all(_clase(c) == "numero" for c in f)
        elif "error" in esperado:
            assert list(real) == ["error"], f"{clave}: se esperaba un error"
            assert isinstance(real["error"], str) and len(real["error"]) <= 300
        else:
            assert list(real) == ["cols", "rows"], clave
            assert real["cols"] == esperado["cols"], f"{clave}: columnas distintas"
            clases = [_clase(c) for c in esperado["rows"][0]]
            for fila in real["rows"]:
                assert len(fila) == len(real["cols"]), f"{clave}: largo de fila"
                assert [_clase(c) for c in fila] == clases, f"{clave}: tipos de celda"


def consumir_como_armar_informe(D: dict) -> dict:
    """Los accesos que hace armar_informe.py al JSON (sin los archivos de Studio/vidIQ)."""

    def iso(s):
        def g(c):
            m = re.search(r"(\d+)" + c, s)
            return int(m.group(1)) if m else 0

        return g("H") * 3600 + g("M") * 60 + g("S")

    dur = {v["id"]: iso(v["duracion"]) for v in D["videos_data"]}
    tit = {v["id"]: v["titulo"] for v in D["videos_data"]}
    ing = {r[0]: r[1] for r in D["por_video_ingresos"]["rows"]}
    dias = [
        {"d": r[0], "v": r[1], "h": round(r[2] / 60), "s": r[5] - r[6]} for r in D["diario"]["rows"]
    ]
    filas = [
        (tit.get(r[0], r[0]), r[1], r[2] / 60, r[3], r[4], r[5] - r[6])
        for r in D["por_video"]["rows"][:30]
    ]
    total = D["totales"]["rows"][0][0]
    trafico = [(r[0], r[1]) for r in D["trafico"]["rows"]]
    pais = [(r[0], r[1]) for r in D["pais"]["rows"]]
    disp = {r[0]: r[2] for r in D["dispositivo"]["rows"]}
    edad: dict = {}
    for a, _g, p in D["edad_genero"]["rows"]:
        edad[a] = edad.get(a, 0) + p
    return {
        "dur": dur,
        "ing": ing,
        "dias": dias,
        "filas": filas,
        "total": total,
        "trafico": trafico,
        "pais": pais,
        "disp": disp,
        "edad": edad,
    }


def test_la_muestra_sintetica_la_puede_leer_armar_informe():
    muestra = fx("dump_muestra.json")
    r = consumir_como_armar_informe(muestra)
    assert r["total"] == 700 and r["dias"][1]["s"] == 4


# --------------------------------------------------------------------------------------------
# Herramienta


@respx.mock
async def test_dump_paridad_con_bajar_analytics(cli, ctx, con_token, salida):
    montar_data_api()
    ruta_analytics = montar_analytics_dump()
    destino = salida / "analytics-api-2026-12-13.json"
    r = await cli.call_tool("youtube_analytics_dump", {"ruta": str(destino)})
    assert not r.is_error, r.content
    resumen = r.structured_content
    assert resumen["ruta"] == str(destino.resolve())
    assert resumen["videos"] == 3 and resumen["consultas_con_error"] == ["playlists"]
    assert resumen["inicio"] == "2026-01-01" and resumen["fin"] == "2026-12-13"

    generado = json.loads(destino.read_text(encoding="utf-8"))
    comparar_estructura(generado, fx("dump_muestra.json"))
    # privado sin vistas en el período: sin curva de retención (igual que el script)
    assert list(generado["retencion"]) == ["falsoShort1", "falsoLargo1"]
    assert generado["canal"]["id"] == "UC0cTruCfd6akE5Z6h422Aqg"
    assert generado["videos_data"][2]["publishAt"] == "2026-12-20T21:00:00Z"
    consumir_como_armar_informe(generado)
    # mismo formato de archivo que json.dump(..., ensure_ascii=False, indent=1)
    texto = destino.read_text(encoding="utf-8")
    assert texto == json.dumps(generado, ensure_ascii=False, indent=1)

    params = [c.request.url.params for c in ruta_analytics.calls]
    assert all(p["ids"] == "channel==MINE" for p in params)
    assert all(p["startDate"] == "2026-01-01" and p["endDate"] == "2026-12-13" for p in params)
    detalle = [p for p in params if p.get("dimensions") == "insightTrafficSourceDetail"]
    assert {p["filters"] for p in detalle} == {
        "insightTrafficSourceType==YT_SEARCH",
        "insightTrafficSourceType==RELATED_VIDEO",
        "insightTrafficSourceType==EXT_URL",
    }
    # channels + 2 páginas de playlistItems + 1 lote de videos.list; Analytics no cuenta
    assert ctx.quota.usadas() == 4


@respx.mock
async def test_dump_sin_data_api_usa_el_volcado_anterior(cli, ctx, con_token, salida):
    respx.get(f"{DATA_API}/channels").respond(
        403,
        json={"error": {"code": 403, "message": "cuota", "errors": [{"reason": "quotaExceeded"}]}},
    )
    montar_analytics_dump()
    (salida / "analytics-api-2026-12-01.json").write_text(
        (FIXTURES_A / "dump_muestra.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    destino = salida / "analytics-api-2026-12-13.json"
    r = await cli.call_tool("youtube_analytics_dump", {"ruta": str(destino)})
    assert not r.is_error, r.content
    generado = json.loads(destino.read_text(encoding="utf-8"))
    assert list(generado)[:2] == ["videos_data", "data_api_error"]
    assert "canal" not in generado
    assert generado["data_api_error"].endswith("videos_data viene de analytics-api-2026-12-01.json")
    assert generado["videos_data"] == fx("dump_muestra.json")["videos_data"]
    assert list(generado["retencion"]) == ["muestraAAA1"]


@respx.mock
async def test_dump_sin_data_api_ni_volcado_anterior(cli, con_token, salida):
    respx.get(f"{DATA_API}/channels").respond(500, json={"error": {"message": "caído"}})
    r = await cli.call_tool("youtube_analytics_dump", {"ruta": str(salida / "nuevo.json")})
    assert r.is_error and "volcado anterior" in r.content[0].text
    assert not (salida / "nuevo.json").exists()


@respx.mock
async def test_dump_periodo_explicito(cli, con_token, salida):
    montar_data_api()
    ruta = montar_analytics_dump()
    r = await cli.call_tool(
        "youtube_analytics_dump",
        {"ruta": str(salida / "x.json"), "inicio": "2026-08-05", "fin": "2026-12-04"},
    )
    assert not r.is_error, r.content
    p = ruta.calls.last.request.url.params
    assert (p["startDate"], p["endDate"]) == ("2026-08-05", "2026-12-04")


async def test_dump_rutas_invalidas(cli, con_token, salida, carpeta):
    existente = salida / "ya.json"
    existente.write_text("{}")
    enlace = salida / "enlace.json"
    enlace.symlink_to(salida / "destino.json")
    casos = {
        "datos/relativa.json": "absoluta",
        str(salida / "informe.txt"): ".json",
        str(salida / "no-existe" / "a.json"): "no existe",
        str(existente): "sobrescribir=true",
        str(carpeta / "secrets" / "volcado.json"): "secretos",
        str(enlace): "enlace simbólico",
        str(salida / "dir.json"): "no es un archivo",
    }
    (salida / "dir.json").mkdir()
    for ruta, mensaje in casos.items():
        r = await cli.call_tool("youtube_analytics_dump", {"ruta": ruta})
        assert r.is_error, ruta
        assert mensaje in r.content[0].text, (ruta, r.content[0].text)
    assert existente.read_text() == "{}"


@respx.mock
async def test_dump_sobrescribe_solo_con_permiso(cli, con_token, salida):
    montar_data_api()
    montar_analytics_dump()
    existente = salida / "ya.json"
    existente.write_text("{}")
    r = await cli.call_tool(
        "youtube_analytics_dump", {"ruta": str(existente), "sobrescribir": True}
    )
    assert not r.is_error, r.content
    assert "videos_data" in json.loads(existente.read_text(encoding="utf-8"))


@respx.mock
async def test_dump_error_de_analytics_queda_en_la_clave(cli, con_token, salida):
    montar_data_api()

    def responder(r: httpx.Request) -> httpx.Response:
        if r.url.params.get("dimensions") == "elapsedVideoTimeRatio":
            return httpx.Response(400, json={"error": {"message": "x" * 1000}})
        return responder_analytics(r, fallan={"playlist", "city"})

    respx.get(f"{ANALYTICS_API}/reports").mock(side_effect=responder)
    destino = salida / "e.json"
    r = await cli.call_tool("youtube_analytics_dump", {"ruta": str(destino)})
    assert not r.is_error, r.content
    d = json.loads(destino.read_text(encoding="utf-8"))
    assert "error" in d["ciudad"] and len(d["ciudad"]["error"]) <= 300
    assert all(list(v) == ["error"] and len(v["error"]) <= 200 for v in d["retencion"].values())
    assert r.structured_content["consultas_con_error"] == ["playlists", "ciudad"]


@pytest.mark.parametrize(
    "romper",
    [
        lambda d: d.pop("ciudad"),
        lambda d: d["pais"]["cols"].reverse(),
        lambda d: d["diario"]["rows"][0].pop(),
        lambda d: d["videos_data"][0].pop("publishAt"),
        lambda d: d["canal"]["stats"].pop("videoCount"),
        lambda d: d.update(playlists={"cols": [], "rows": []}),
    ],
)
def test_comparar_estructura_detecta_diferencias(romper):
    muestra = fx("dump_muestra.json")
    roto = json.loads(json.dumps(muestra))
    romper(roto)
    with pytest.raises(AssertionError):
        comparar_estructura(roto, muestra)
