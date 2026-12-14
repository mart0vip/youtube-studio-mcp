import base64
import hashlib
import json
import stat
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import httpx
import pytest
import respx

from youtube_studio_mcp import auth
from youtube_studio_mcp.auth import (
    SCOPE_ANALYTICS,
    SCOPE_ANALYTICS_INGRESOS,
    SCOPE_YOUTUBE_COMPLETO,
    SCOPE_YOUTUBE_FORCE_SSL,
    SCOPE_YOUTUBE_LECTURA,
    TOKEN_URL,
    ErrorDeAuth,
    GestorDeTokens,
    ReloginNecesario,
    ServidorCallback,
    Token,
    TokenAusente,
    armar_url_autorizacion,
    canjear_codigo,
    cargar_client_secrets,
    decidir_migracion,
    generar_pkce,
    guardar_token,
    leer_token,
    login,
    migrar_token_legado,
    refrescar,
    scopes_para,
)

from .conftest import FIXTURES, escribir_token, fixture_json

LEJOS = 4_000_000_000.0  # vencimiento en el futuro lejano


def _modo(ruta: Path) -> int:
    return stat.S_IMODE(ruta.stat().st_mode)


# --- scopes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("ingresos", [True, False])
@pytest.mark.parametrize("perfil", ["lectura", "escritura"])
def test_nunca_se_pide_el_scope_youtube_completo(perfil, ingresos):
    scopes = scopes_para(perfil, ingresos)
    assert SCOPE_YOUTUBE_COMPLETO not in scopes
    assert SCOPE_ANALYTICS in scopes
    assert (SCOPE_ANALYTICS_INGRESOS in scopes) is ingresos


def test_scopes_por_perfil():
    assert scopes_para("lectura", False) == [SCOPE_YOUTUBE_LECTURA, SCOPE_ANALYTICS]
    assert scopes_para("escritura", False) == [SCOPE_YOUTUBE_FORCE_SSL, SCOPE_ANALYTICS]
    assert SCOPE_YOUTUBE_FORCE_SSL not in scopes_para("lectura", True)


# --- PKCE y URL -----------------------------------------------------------------------------


def test_pkce_s256():
    verifier, challenge = generar_pkce()
    assert 43 <= len(verifier) <= 128
    esperado = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert challenge == esperado.decode()
    assert generar_pkce()[0] != verifier


def test_url_de_autorizacion():
    url = armar_url_autorizacion(
        "id-falso",
        "http://127.0.0.1:5555/oauth2callback",
        scopes_para("lectura", True),
        "estado123",
        "desafio",
    )
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert q["code_challenge_method"] == ["S256"]
    assert q["code_challenge"] == ["desafio"]
    assert q["state"] == ["estado123"]
    assert q["access_type"] == ["offline"]
    assert q["redirect_uri"] == ["http://127.0.0.1:5555/oauth2callback"]
    assert SCOPE_YOUTUBE_COMPLETO not in q["scope"][0].split()


# --- servidor de callback -------------------------------------------------------------------


def _get(url: str) -> httpx.Response:
    return httpx.get(url, timeout=5)


def test_callback_ignora_otros_pedidos_y_se_cierra():
    with ServidorCallback("estado-ok") as srv:
        base = f"http://127.0.0.1:{srv.puerto}"
        assert _get(base + "/favicon.ico").status_code == 404
        assert _get(base + "/").status_code == 404
        assert httpx.post(base + "/oauth2callback", timeout=5).status_code == 405
        # callback con state ajeno: se rechaza y se sigue esperando
        assert _get(base + "/oauth2callback?code=malo&state=otro").status_code == 400
        # callback sin code ni error
        assert _get(base + "/oauth2callback?state=estado-ok").status_code == 400
        r = _get(base + "/oauth2callback?code=codigo-bueno&state=estado-ok")
        assert r.status_code == 200
        resultado = srv.esperar(timeout=2)
        assert resultado.code == "codigo-bueno"
        assert srv.ignorados == 5
        # después del callback válido, cualquier otro pedido se ignora
        assert _get(base + "/oauth2callback?code=x&state=estado-ok").status_code == 404
        puerto = srv.puerto
    with pytest.raises(httpx.ConnectError):
        _get(f"http://127.0.0.1:{puerto}/oauth2callback")


def test_callback_con_error_de_google():
    with ServidorCallback("s") as srv:
        _get(f"http://127.0.0.1:{srv.puerto}/oauth2callback?error=access_denied&state=s")
        assert srv.esperar(timeout=2).error == "access_denied"


def test_callback_timeout_y_cierre():
    srv = ServidorCallback("s")
    with srv, pytest.raises(ErrorDeAuth, match="sin respuesta"):
        srv.esperar(timeout=0.1)
    assert not srv._hilo.is_alive()


def test_servidor_escucha_solo_en_loopback():
    with ServidorCallback("s") as srv:
        assert srv._httpd.server_address[0] == "127.0.0.1"
        assert srv.redirect_uri.startswith("http://127.0.0.1:")


# --- archivos de token ----------------------------------------------------------------------


def test_guardar_token_con_permisos_600_aunque_el_archivo_exista(tmp_path):
    ruta = tmp_path / "s" / "token-lectura.json"
    ruta.parent.mkdir()
    ruta.write_text("{}", encoding="utf-8")
    ruta.chmod(0o644)
    guardar_token(ruta, Token(perfil="lectura", access_token="a", refresh_token="r", scope="x"))
    assert _modo(ruta) == 0o600
    assert json.loads(ruta.read_text())["perfil"] == "lectura"
    assert not [p for p in ruta.parent.iterdir() if p.name.endswith(".tmp")]


def test_token_nuevo_crea_carpeta_privada(tmp_path):
    ruta = tmp_path / "nueva" / "t.json"
    guardar_token(ruta, Token(perfil="escritura"))
    assert _modo(ruta) == 0o600
    assert _modo(ruta.parent) == 0o700


def test_repr_del_token_no_muestra_secretos():
    t = Token.desde_respuesta(fixture_json("token_legado_completo.json"), perfil="escritura")
    texto = repr(t) + str(t)
    assert "acceso-falso" not in texto and "refresh-falso" not in texto


def test_formato_legado_calcula_vencimiento():
    t = Token.desde_respuesta(fixture_json("token_legado_completo.json"), perfil=None)
    assert t.expires_at == 1765000000 + 3599
    assert t.vence_pronto(ahora=1765000000 + 3599 - 30)
    assert not t.vence_pronto(ahora=1765000000)


def test_client_secrets(tmp_path):
    c = cargar_client_secrets(FIXTURES / "client_secret_falso.json")
    assert c.client_id.startswith("000000000000")
    assert "secreto" not in repr(c)
    with pytest.raises(ErrorDeAuth, match="setup-google-oauth"):
        cargar_client_secrets(tmp_path / "no-hay.json")


# --- canje y refresco -----------------------------------------------------------------------


@pytest.mark.anyio
@respx.mock
async def test_canje_manda_verifier_y_redirect():
    ruta = respx.post(TOKEN_URL).respond(200, json=fixture_json("respuesta_token_canje.json"))
    cliente = cargar_client_secrets(FIXTURES / "client_secret_falso.json")
    async with httpx.AsyncClient() as http:
        token = await canjear_codigo(
            http, cliente, "cod", "verif", "http://127.0.0.1:1/cb", "lectura"
        )
    cuerpo = urllib.parse.parse_qs(ruta.calls.last.request.content.decode())
    assert cuerpo["code_verifier"] == ["verif"]
    assert cuerpo["redirect_uri"] == ["http://127.0.0.1:1/cb"]
    assert cuerpo["grant_type"] == ["authorization_code"]
    assert token.perfil == "lectura" and token.refresh_token


@pytest.mark.anyio
@respx.mock
async def test_refresco_conserva_refresh_token_y_scope():
    respx.post(TOKEN_URL).respond(200, json=fixture_json("respuesta_token_refresco.json"))
    viejo = Token(perfil="lectura", access_token="a", refresh_token="r-viejo", scope="s")
    cliente = cargar_client_secrets(FIXTURES / "client_secret_falso.json")
    async with httpx.AsyncClient() as http:
        nuevo = await refrescar(http, cliente, viejo, "lectura")
    assert nuevo.access_token == "ya29.acceso-falso-refrescado"
    assert nuevo.refresh_token == "r-viejo"


@pytest.mark.anyio
@respx.mock
async def test_invalid_grant_pide_volver_a_loguearse():
    respx.post(TOKEN_URL).respond(400, json=fixture_json("error_invalid_grant.json"))
    cliente = cargar_client_secrets(FIXTURES / "client_secret_falso.json")
    viejo = Token(perfil="escritura", access_token="a", refresh_token="r")
    async with httpx.AsyncClient() as http:
        with pytest.raises(ReloginNecesario) as e:
            await refrescar(http, cliente, viejo, "escritura")
    assert "uv run youtube-studio-auth escritura" in str(e.value)


@pytest.mark.anyio
async def test_sin_refresh_token_pide_relogin():
    cliente = cargar_client_secrets(FIXTURES / "client_secret_falso.json")
    async with httpx.AsyncClient() as http:
        with pytest.raises(ReloginNecesario):
            await refrescar(http, cliente, Token(perfil="lectura"), "lectura")


@pytest.mark.anyio
@respx.mock
async def test_gestor_refresca_si_vence_y_guarda_con_600(config):
    ruta = escribir_token(config, "lectura", "token_legado_solo_lectura.json", vence_en=100.0)
    respx.post(TOKEN_URL).respond(200, json=fixture_json("respuesta_token_refresco.json"))
    async with httpx.AsyncClient() as http:
        gestor = GestorDeTokens(config, "lectura", http, reloj=lambda: 1000.0)
        assert await gestor.access_token() == "ya29.acceso-falso-refrescado"
        assert await gestor.access_token() == "ya29.acceso-falso-refrescado"
    assert respx.calls.call_count == 1
    assert _modo(ruta) == 0o600
    assert leer_token(ruta).access_token == "ya29.acceso-falso-refrescado"


@pytest.mark.anyio
async def test_gestor_sin_token(config):
    async with httpx.AsyncClient() as http:
        with pytest.raises(TokenAusente, match="youtube-studio-auth lectura"):
            await GestorDeTokens(config, "lectura", http).access_token()


# --- login completo (navegador simulado) ----------------------------------------------------


@respx.mock
def test_login_completo_con_navegador_simulado(config):
    respx.post(TOKEN_URL).respond(200, json=fixture_json("respuesta_token_canje.json"))
    salida: list[str] = []

    def navegador(url: str) -> None:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        redirect, state = q["redirect_uri"][0], q["state"][0]

        def google():
            # urllib y no httpx: respx intercepta httpx y esto tiene que llegar al servidor local
            url = f"{redirect}?code=codigo-falso&state={state}"
            urllib.request.urlopen(url, timeout=5).read()  # noqa: S310

        threading.Thread(target=google).start()

    destino = login(config, "lectura", timeout=5, abrir_navegador=navegador, salida=salida.append)
    assert destino == config.ruta_token("lectura")
    assert _modo(destino) == 0o600
    assert leer_token(destino).perfil == "lectura"
    assert not any("acceso-falso" in s or "refresh-falso" in s for s in salida)


# --- migración del token legado -------------------------------------------------------------


def test_migracion_token_legado_completo_va_a_escritura_con_advertencias():
    d = decidir_migracion(fixture_json("token_legado_completo.json"), ingresos=True)
    assert d.perfil == "escritura"
    assert "youtube" in d.sobran and "youtube.readonly" in d.sobran
    assert d.faltan == ["yt-analytics-monetary.readonly"]
    texto = " ".join(d.advertencias)
    assert "`youtube` completo" in texto
    assert "monetary" in texto
    assert "lectura` sigue sin token" in texto


def test_migracion_solo_lectura():
    d = decidir_migracion(fixture_json("token_legado_solo_lectura.json"), ingresos=True)
    assert d.perfil == "lectura"
    assert d.faltan == [] and d.sobran == []


def test_migracion_solo_lectura_sin_ingresos_marca_sobrante():
    d = decidir_migracion(fixture_json("token_legado_solo_lectura.json"), ingresos=False)
    assert d.perfil == "lectura"
    assert d.sobran == ["yt-analytics-monetary.readonly"]


def test_migracion_force_ssl():
    d = decidir_migracion(fixture_json("token_legado_force_ssl.json"), ingresos=True)
    assert d.perfil == "escritura" and not d.faltan and not d.sobran


@pytest.mark.parametrize(
    "fixture", ["token_legado_sin_scopes.json", "token_legado_sin_youtube.json"]
)
def test_migracion_sin_scopes_utiles_no_migra(fixture):
    assert decidir_migracion(fixture_json(fixture), ingresos=True).perfil is None


def test_migracion_scopes_en_lista_o_cortos():
    d = decidir_migracion({"scope": ["youtube.readonly"], "refresh_token": "r"}, ingresos=False)
    assert d.perfil == "lectura"


def test_migrar_es_vista_previa_por_defecto(config):
    legado = config.ruta_token_legado
    legado.write_text((FIXTURES / "token_legado_completo.json").read_text())
    r = migrar_token_legado(config)
    assert r.decision.perfil == "escritura" and not r.escrito
    assert not config.ruta_token("escritura").exists()


def test_migrar_aplicar_escribe_600_y_no_borra_el_legado(config):
    legado = config.ruta_token_legado
    legado.write_text((FIXTURES / "token_legado_completo.json").read_text())
    r = migrar_token_legado(config, aplicar=True)
    destino = config.ruta_token("escritura")
    assert r.escrito and r.destino == destino
    assert _modo(destino) == 0o600
    t = leer_token(destino)
    assert t.perfil == "escritura" and t.refresh_token == "1//refresh-falso-legado"
    assert legado.exists()
    assert not config.ruta_token("lectura").exists()


def test_migrar_no_pisa_sin_forzar(config):
    legado = config.ruta_token_legado
    legado.write_text((FIXTURES / "token_legado_solo_lectura.json").read_text())
    existente = escribir_token(config, "lectura", "respuesta_token_canje.json", LEJOS)
    antes = existente.read_text()
    r = migrar_token_legado(config, aplicar=True)
    assert not r.escrito and "--forzar" in r.motivo
    assert existente.read_text() == antes
    assert migrar_token_legado(config, aplicar=True, forzar=True).escrito


def test_migrar_sin_archivo(config):
    with pytest.raises(ErrorDeAuth, match="No hay token legado"):
        migrar_token_legado(config)


def test_cli_migrar_no_imprime_secretos(config, capsys, monkeypatch):
    monkeypatch.setenv("YOUTUBE_STUDIO_CONFIG", str(config.origen))
    config.ruta_token_legado.write_text((FIXTURES / "token_legado_completo.json").read_text())
    assert auth.main(["migrar"]) == 0
    salida = capsys.readouterr().out
    assert "Perfil: escritura" in salida
    assert "acceso-falso" not in salida and "refresh-falso" not in salida
    assert auth.main(["estado"]) == 0
    assert "refresh-falso" not in capsys.readouterr().out
