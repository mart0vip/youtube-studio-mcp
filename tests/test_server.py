import pytest
import respx
from mcp import Client
from mcp.server.mcpserver import MCPServer

from youtube_studio_mcp.client import DATA_API
from youtube_studio_mcp.errores import ErrorYouTubeStudio, herramienta_segura
from youtube_studio_mcp.local.base import ContentSource
from youtube_studio_mcp.server import crear_servidor, registrar_herramientas

from .conftest import escribir_token, fixture_json

LEJOS = 4_000_000_000.0
pytestmark = pytest.mark.anyio


async def test_descubre_y_lista_las_herramientas(ctx):
    async with Client(crear_servidor(ctx)) as c:
        nombres = {t.name for t in (await c.list_tools()).tools}
    assert {"youtube_auth_status", "youtube_quota_status"} <= nombres


async def test_registrar_saltea_privados_y_sin_register(ctx, tmp_path, monkeypatch):
    paquete = tmp_path / "herr_prueba"
    paquete.mkdir()
    (paquete / "__init__.py").write_text("")
    (paquete / "_util.py").write_text("raise RuntimeError('no se importa')\n")
    (paquete / "sin_register.py").write_text("X = 1\n")
    (paquete / "una.py").write_text(
        "def register(mcp, ctx):\n"
        "    @mcp.tool()\n"
        "    def prueba_una() -> str:\n"
        "        return 'ok'\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    import herr_prueba

    mcp = MCPServer("prueba")
    assert registrar_herramientas(mcp, ctx, herr_prueba) == ["una"]


async def test_quota_status(ctx):
    ctx.quota.registrar("search.list")
    async with Client(crear_servidor(ctx)) as c:
        r = await c.call_tool("youtube_quota_status", {})
    assert not r.is_error
    datos = r.structured_content
    assert datos["usadas"] == 100 and datos["restantes"] == 9900
    assert datos["presupuesto_por_corrida"] == 9600
    assert "local" in datos["nota"]


async def test_auth_status_sin_tokens(ctx):
    async with Client(crear_servidor(ctx)) as c:
        r = await c.call_tool("youtube_auth_status", {})
    assert not r.is_error
    d = r.structured_content
    assert d["client_secrets"]["existe"] is True
    assert d["perfiles"]["lectura"]["existe"] is False
    assert any("youtube-studio-auth lectura" in p for p in d["proximos_pasos"])


@respx.mock
async def test_auth_status_con_tokens_y_canal(ctx, config):
    escribir_token(config, "lectura", "token_legado_solo_lectura.json", LEJOS)
    escribir_token(config, "escritura", "token_legado_completo.json", LEJOS)
    config.ruta_token("escritura").chmod(0o644)
    config.ruta_token_legado.write_text("{}")
    respx.get(f"{DATA_API}/channels").respond(200, json=fixture_json("channels_list_mine.json"))
    async with Client(crear_servidor(ctx)) as c:
        r = await c.call_tool("youtube_auth_status", {"verificar_canal": True})
    assert not r.is_error
    texto = r.content[0].text
    assert "acceso-falso" not in texto and "refresh-falso" not in texto
    d = r.structured_content
    lect = d["perfiles"]["lectura"]
    assert lect["permisos"] == "600" and lect["permisos_ok"] and lect["faltan"] == []
    esc = d["perfiles"]["escritura"]
    assert not esc["permisos_ok"] and "youtube" in esc["sobran"]
    pasos = " ".join(d["proximos_pasos"])
    assert "chmod 600" in pasos and "`youtube` completo" in pasos and "migrar" in pasos
    assert d["canal_del_token"]["lectura"]["coincide_con_config"] is True
    assert d["token_legado"]["existe"] is True


async def test_errores_previstos_salen_como_is_error_no_como_jsonrpc(ctx):
    mcp = crear_servidor(ctx)

    @mcp.tool()
    @herramienta_segura
    async def falla_prevista() -> str:
        raise ErrorYouTubeStudio("mensaje claro para el modelo")

    @mcp.tool()
    def falla_imprevista() -> str:
        raise RuntimeError("detalle interno con secreto")

    async with Client(mcp) as c:
        r = await c.call_tool("falla_prevista", {})
        assert r.is_error and r.content[0].text.endswith("mensaje claro para el modelo")
        r = await c.call_tool("falla_imprevista", {})
        assert r.is_error and "secreto" not in r.content[0].text


async def test_token_ausente_en_verificar_canal_no_rompe(ctx, config):
    # token de lectura dañado: el estado lo informa en vez de fallar
    config.ruta_token("lectura").write_text("no es json")
    async with Client(crear_servidor(ctx)) as c:
        r = await c.call_tool("youtube_auth_status", {"verificar_canal": True})
    assert not r.is_error
    assert "dañado" in r.structured_content["perfiles"]["lectura"]["error"]


async def test_contexto_completo(ctx):
    # hasta que se integre la línea C no hay adaptador: la fuente es None y el server arranca
    assert ctx.source is None or isinstance(ctx.source, ContentSource)
    assert ctx.images is None
    assert ctx.client.de("lectura") is ctx.client.lectura
    assert ctx.client.de("escritura").perfil == "escritura"
