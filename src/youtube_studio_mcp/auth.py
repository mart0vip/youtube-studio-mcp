"""Login con Google (OAuth 2.0 + PKCE) y manejo de los dos perfiles de token.

Perfiles:
- `lectura`: `youtube.readonly` + `yt-analytics.readonly` (+ `yt-analytics-monetary.readonly`
  si `[auth].ingresos`). Es el que se usa por defecto.
- `escritura`: `youtube.force-ssl` + los mismos de analytics. Solo lo piden las herramientas que
  escriben. Nunca se pide el permiso `youtube` completo.

Los tokens se guardan con permisos 600 y nunca se imprimen ni se loguean.

Uso (CLI `youtube-studio-auth`):
    uv run youtube-studio-auth lectura
    uv run youtube-studio-auth escritura
    uv run youtube-studio-auth estado
    uv run youtube-studio-auth migrar            # solo muestra qué haría
    uv run youtube-studio-auth migrar --aplicar  # copia token.json al perfil que corresponda
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from .config import Config, Perfil, cargar_config
from .errores import ErrorYouTubeStudio

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 (es una URL, no un secreto)
RUTA_CALLBACK = "/oauth2callback"

_PREFIJO = "https://www.googleapis.com/auth/"
SCOPE_YOUTUBE_COMPLETO = _PREFIJO + "youtube"
SCOPE_YOUTUBE_LECTURA = _PREFIJO + "youtube.readonly"
SCOPE_YOUTUBE_FORCE_SSL = _PREFIJO + "youtube.force-ssl"
SCOPE_ANALYTICS = _PREFIJO + "yt-analytics.readonly"
SCOPE_ANALYTICS_INGRESOS = _PREFIJO + "yt-analytics-monetary.readonly"
SCOPE_YOUTUBE_UPLOAD = _PREFIJO + "youtube.upload"

PERFILES: tuple[Perfil, ...] = ("lectura", "escritura")
MARGEN_VENCIMIENTO = 60  # segundos: se refresca un poco antes de que venza


# --------------------------------------------------------------------------------------------
# Errores


class ErrorDeAuth(ErrorYouTubeStudio):
    """Problema con el login o los tokens."""


class TokenAusente(ErrorDeAuth):
    def __init__(self, perfil: Perfil, ruta: Path):
        super().__init__(
            f"No hay token de {perfil} en {ruta}. "
            f"Logueate con `uv run youtube-studio-auth {perfil}`."
        )
        self.perfil = perfil


class ReloginNecesario(ErrorDeAuth):
    """Google rechazó el refresh token (`invalid_grant`): venció o fue revocado."""

    def __init__(self, perfil: Perfil):
        super().__init__(
            f"El token de {perfil} venció o fue revocado (invalid_grant): "
            f"volvé a loguearte con `uv run youtube-studio-auth {perfil}`."
        )
        self.perfil = perfil


# --------------------------------------------------------------------------------------------
# Scopes


def scopes_para(perfil: Perfil, ingresos: bool) -> list[str]:
    """Scopes que pide cada perfil. Nunca incluye el permiso `youtube` completo."""
    if perfil == "lectura":
        base = [SCOPE_YOUTUBE_LECTURA, SCOPE_ANALYTICS]
    elif perfil == "escritura":
        base = [SCOPE_YOUTUBE_FORCE_SSL, SCOPE_ANALYTICS]
    else:  # pragma: no cover - protegido por el tipo
        raise ValueError(f"perfil desconocido: {perfil}")
    if ingresos:
        base.append(SCOPE_ANALYTICS_INGRESOS)
    return base


def nombre_corto(scope: str) -> str:
    return scope.removeprefix(_PREFIJO)


def separar_scopes(valor: str | list[str] | None) -> set[str]:
    if not valor:
        return set()
    if isinstance(valor, str):
        valor = valor.split()
    return {s if s.startswith("http") else _PREFIJO + s for s in valor}


# --------------------------------------------------------------------------------------------
# PKCE y URL de autorización


def generar_pkce() -> tuple[str, str]:
    """Devuelve (code_verifier, code_challenge S256) según RFC 7636."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode().rstrip("=")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    return verifier, challenge


def armar_url_autorizacion(
    client_id: str, redirect_uri: str, scopes: list[str], state: str, challenge: str
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent",  # garantiza refresh_token nuevo
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


# --------------------------------------------------------------------------------------------
# Servidor local para el callback


@dataclass
class ResultadoCallback:
    code: str | None = None
    error: str | None = None


@dataclass
class _EstadoServidor:
    state_esperado: str
    resultado: ResultadoCallback | None = None
    listo: threading.Event = field(default_factory=threading.Event)
    ignorados: int = 0


class _Manejador(BaseHTTPRequestHandler):
    server_version = "youtube-studio-auth"
    sys_version = ""

    def do_GET(self) -> None:
        estado: _EstadoServidor = self.server.estado  # type: ignore[attr-defined]
        url = urllib.parse.urlparse(self.path)
        if url.path != RUTA_CALLBACK or estado.listo.is_set():
            estado.ignorados += 1
            self._responder(404, "No encontrado.")
            return
        query = urllib.parse.parse_qs(url.query)
        code = query.get("code", [None])[0]
        error = query.get("error", [None])[0]
        state = query.get("state", [None])[0]
        if (
            not (code or error)
            or state is None
            or not secrets.compare_digest(state, estado.state_esperado)
        ):
            # Pedido incompleto o con state ajeno: no cuenta como respuesta de Google.
            estado.ignorados += 1
            self._responder(400, "Pedido inválido (state no coincide).")
            return
        estado.resultado = ResultadoCallback(code=code, error=error)
        if code:
            self._responder(200, "Listo: ya podés cerrar esta pestaña y volver a la terminal.")
        else:
            self._responder(200, "Google no autorizó el acceso. Mirá la terminal.")
        estado.listo.set()

    def do_POST(self) -> None:
        self.server.estado.ignorados += 1  # type: ignore[attr-defined]
        self._responder(405, "Método no permitido.")

    def _responder(self, codigo: int, texto: str) -> None:
        cuerpo = f"<!doctype html><meta charset='utf-8'><p>{texto}</p>".encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, format: str, *args: Any) -> None:
        return  # la URL del callback trae el code: no se loguea


class ServidorCallback:
    """Servidor HTTP en 127.0.0.1 que espera un único callback válido y se cierra.

    Se usa como context manager; al salir apaga el hilo y libera el puerto aunque haya error.
    """

    def __init__(self, state: str, puerto: int = 0):
        self._estado = _EstadoServidor(state_esperado=state)
        self._httpd = HTTPServer(("127.0.0.1", puerto), _Manejador)
        self._httpd.estado = self._estado  # type: ignore[attr-defined]
        self._hilo = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def puerto(self) -> int:
        return self._httpd.server_address[1]

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.puerto}{RUTA_CALLBACK}"

    @property
    def ignorados(self) -> int:
        return self._estado.ignorados

    def __enter__(self) -> ServidorCallback:
        self._hilo.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.cerrar()

    def cerrar(self) -> None:
        if self._hilo.is_alive():
            self._httpd.shutdown()
            self._hilo.join(timeout=5)
        self._httpd.server_close()

    def esperar(self, timeout: float) -> ResultadoCallback:
        if not self._estado.listo.wait(timeout):
            raise ErrorDeAuth(
                f"Pasaron {int(timeout)} s sin respuesta de Google. Volvé a intentar el login."
            )
        if self._estado.resultado is None:  # pragma: no cover - listo implica resultado
            raise ErrorDeAuth("El callback terminó sin resultado.")
        return self._estado.resultado


# --------------------------------------------------------------------------------------------
# Client secrets y tokens


@dataclass(frozen=True)
class ClienteOAuth:
    client_id: str
    client_secret: str | None = field(default=None, repr=False)


def cargar_client_secrets(ruta: Path) -> ClienteOAuth:
    if not ruta.is_file():
        raise ErrorDeAuth(
            f"No encuentro el client secret de Google en {ruta}. "
            "Seguí docs/setup-google-oauth.md para crearlo."
        )
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErrorDeAuth(f"No pude leer {ruta} como JSON.") from exc
    cliente = datos.get("installed") or datos.get("web")
    if not cliente or "client_id" not in cliente:
        raise ErrorDeAuth(f"{ruta} no tiene un cliente 'installed' (app de escritorio).")
    return ClienteOAuth(client_id=cliente["client_id"], client_secret=cliente.get("client_secret"))


class Token(BaseModel):
    """Token guardado en disco. `__repr__` oculta los valores sensibles."""

    model_config = ConfigDict(extra="ignore")

    perfil: Perfil | None = None
    access_token: str = ""
    refresh_token: str | None = None
    token_type: str = "Bearer"  # noqa: S105
    scope: str = ""
    expires_at: float = 0.0
    obtenido_en: float = 0.0

    def __repr__(self) -> str:
        return f"Token(perfil={self.perfil!r}, scopes={sorted(self.scopes_cortos())!r})"

    __str__ = __repr__

    @property
    def scopes(self) -> set[str]:
        return separar_scopes(self.scope)

    def scopes_cortos(self) -> set[str]:
        return {nombre_corto(s) for s in self.scopes}

    def vence_pronto(self, ahora: float | None = None) -> bool:
        ahora = time.time() if ahora is None else ahora
        return not self.access_token or self.expires_at - MARGEN_VENCIMIENTO <= ahora

    @classmethod
    def desde_respuesta(
        cls, datos: dict[str, Any], perfil: Perfil | None, ahora: float | None = None
    ) -> Token:
        """Arma un Token desde la respuesta del endpoint de token o desde el formato legado
        (`expires_in` + `created_at`)."""
        ahora = time.time() if ahora is None else ahora
        creado = float(datos.get("created_at") or datos.get("obtenido_en") or ahora)
        if "expires_at" in datos:
            vence = float(datos["expires_at"])
        else:
            vence = creado + float(datos.get("expires_in") or 0)
        return cls(
            perfil=perfil,
            access_token=datos.get("access_token", ""),
            refresh_token=datos.get("refresh_token"),
            token_type=datos.get("token_type", "Bearer"),
            scope=datos.get("scope", ""),
            expires_at=vence,
            obtenido_en=creado,
        )


def escribir_privado(ruta: Path, contenido: str) -> None:
    """Escribe un archivo con permisos 600 de forma atómica (temporal + rename)."""
    ruta.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporal = ruta.with_name(f".{ruta.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(temporal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(contenido)
        os.chmod(temporal, 0o600)
        os.replace(temporal, ruta)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporal)
        raise
    os.chmod(ruta, 0o600)


def guardar_token(ruta: Path, token: Token) -> None:
    escribir_privado(ruta, token.model_dump_json(indent=2) + "\n")


def leer_token(ruta: Path, perfil: Perfil | None = None) -> Token | None:
    if not ruta.is_file():
        return None
    try:
        datos = json.loads(ruta.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErrorDeAuth(f"El archivo de token {ruta} está dañado; volvé a loguearte.") from exc
    return Token.desde_respuesta(datos, perfil=datos.get("perfil", perfil))


# --------------------------------------------------------------------------------------------
# Intercambio y refresco


def _cuerpo_error(resp: httpx.Response) -> dict[str, Any]:
    try:
        datos = resp.json()
    except ValueError:
        return {}
    return datos if isinstance(datos, dict) else {}


async def canjear_codigo(
    http: httpx.AsyncClient,
    cliente: ClienteOAuth,
    code: str,
    verifier: str,
    redirect_uri: str,
    perfil: Perfil,
) -> Token:
    datos = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "client_id": cliente.client_id,
        "redirect_uri": redirect_uri,
    }
    if cliente.client_secret:
        datos["client_secret"] = cliente.client_secret
    resp = await http.post(TOKEN_URL, data=datos)
    if resp.status_code != 200:
        error = _cuerpo_error(resp).get("error", f"HTTP {resp.status_code}")
        raise ErrorDeAuth(f"Google rechazó el código de autorización ({error}).")
    return Token.desde_respuesta(resp.json(), perfil=perfil)


async def refrescar(
    http: httpx.AsyncClient, cliente: ClienteOAuth, token: Token, perfil: Perfil
) -> Token:
    if not token.refresh_token:
        raise ReloginNecesario(perfil)
    datos = {
        "grant_type": "refresh_token",
        "refresh_token": token.refresh_token,
        "client_id": cliente.client_id,
    }
    if cliente.client_secret:
        datos["client_secret"] = cliente.client_secret
    resp = await http.post(TOKEN_URL, data=datos)
    if resp.status_code != 200:
        error = _cuerpo_error(resp).get("error")
        if error in ("invalid_grant", "unauthorized_client"):
            raise ReloginNecesario(perfil)
        raise ErrorDeAuth(
            f"No pude refrescar el token de {perfil} ({error or f'HTTP {resp.status_code}'})."
        )
    nuevo = Token.desde_respuesta(resp.json(), perfil=perfil)
    # Google normalmente no repite el refresh_token ni siempre manda scope.
    nuevo.refresh_token = nuevo.refresh_token or token.refresh_token
    nuevo.scope = nuevo.scope or token.scope
    return nuevo


class GestorDeTokens:
    """Entrega access tokens válidos para un perfil, refrescando y guardando cuando hace falta."""

    def __init__(
        self,
        config: Config,
        perfil: Perfil,
        http: httpx.AsyncClient,
        reloj: Callable[[], float] = time.time,
    ):
        self.config = config
        self.perfil = perfil
        self.http = http
        self.reloj = reloj
        self._token: Token | None = None
        self._lock = asyncio.Lock()

    @property
    def ruta(self) -> Path:
        return self.config.ruta_token(self.perfil)

    def _cargar(self) -> Token:
        if self._token is None:
            token = leer_token(self.ruta, self.perfil)
            if token is None:
                raise TokenAusente(self.perfil, self.ruta)
            self._token = token
        return self._token

    async def access_token(self, forzar_refresco: bool = False) -> str:
        async with self._lock:
            token = self._cargar()
            if forzar_refresco or token.vence_pronto(self.reloj()):
                cliente = cargar_client_secrets(self.config.ruta_client_secrets)
                token = await refrescar(self.http, cliente, token, self.perfil)
                guardar_token(self.ruta, token)
                self._token = token
            return token.access_token


# --------------------------------------------------------------------------------------------
# Migración del token.json del servidor original


@dataclass
class DecisionMigracion:
    """Qué perfil le corresponde a un token legado, según los scopes que tiene guardados."""

    perfil: Perfil | None
    scopes: list[str]
    faltan: list[str]
    sobran: list[str]
    advertencias: list[str]


def decidir_migracion(datos: dict[str, Any], ingresos: bool) -> DecisionMigracion:
    """Decide a qué perfil va un token legado, solo mirando sus scopes guardados.

    - Si puede escribir (`youtube` o `youtube.force-ssl`) → `escritura`. Un token de escritura
      nunca se usa como `lectura`: eso rompería el principio de mínimo permiso.
    - Si solo lee (`youtube.readonly`) → `lectura`.
    - Sin scopes guardados o sin ninguno de YouTube → no se migra.
    """
    scopes = separar_scopes(datos.get("scope"))
    cortos = sorted(nombre_corto(s) for s in scopes)
    advertencias: list[str] = []
    if not scopes:
        return DecisionMigracion(
            None,
            [],
            [],
            [],
            ["El token no tiene scopes guardados; no puedo saber qué permite. Logueate de nuevo."],
        )
    if not datos.get("refresh_token"):
        advertencias.append(
            "El token no tiene refresh_token: va a dejar de andar en menos de una hora."
        )
    perfil: Perfil | None
    if scopes & {SCOPE_YOUTUBE_COMPLETO, SCOPE_YOUTUBE_FORCE_SSL}:
        perfil = "escritura"
    elif SCOPE_YOUTUBE_LECTURA in scopes:
        perfil = "lectura"
    else:
        return DecisionMigracion(
            None,
            cortos,
            [],
            [],
            ["El token no tiene ningún permiso de YouTube; no corresponde a ningún perfil."],
        )
    esperados = set(scopes_para(perfil, ingresos))
    faltan = sorted(nombre_corto(s) for s in esperados - scopes)
    sobran = sorted(nombre_corto(s) for s in scopes - esperados)
    if SCOPE_YOUTUBE_COMPLETO in scopes:
        advertencias.append(
            "Incluye el permiso `youtube` completo, más amplio que el que pide este servidor. "
            "Sirve mientras tanto, pero conviene volver a loguearte con "
            "`uv run youtube-studio-auth escritura` y revocar el acceso viejo."
        )
    if SCOPE_ANALYTICS_INGRESOS in esperados - scopes:
        advertencias.append(
            "Le falta yt-analytics-monetary.readonly: los datos de ingresos no van a andar "
            f"hasta que te vuelvas a loguear con `uv run youtube-studio-auth {perfil}`."
        )
    if perfil == "escritura":
        advertencias.append(
            "El perfil `lectura` sigue sin token: "
            "logueate con `uv run youtube-studio-auth lectura`."
        )
    return DecisionMigracion(perfil, cortos, faltan, sobran, advertencias)


@dataclass
class ResultadoMigracion:
    origen: Path
    decision: DecisionMigracion
    destino: Path | None
    escrito: bool
    motivo: str


def migrar_token_legado(
    config: Config,
    *,
    origen: Path | None = None,
    aplicar: bool = False,
    forzar: bool = False,
) -> ResultadoMigracion:
    """Copia el token legado al archivo del perfil que corresponda.

    Sin `aplicar` no escribe nada (solo informa). Nunca pisa un token de perfil existente salvo
    con `forzar`, y nunca borra el archivo legado: eso lo hace el usuario cuando comprobó que
    todo anda.
    """
    origen = origen or config.ruta_token_legado
    if not origen.is_file():
        raise ErrorDeAuth(f"No hay token legado en {origen}.")
    try:
        datos = json.loads(origen.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErrorDeAuth(f"No pude leer {origen} como JSON.") from exc
    decision = decidir_migracion(datos, config.auth.ingresos)
    if decision.perfil is None:
        return ResultadoMigracion(origen, decision, None, False, "no corresponde a ningún perfil")
    destino = config.ruta_token(decision.perfil)
    if destino.exists() and not forzar:
        return ResultadoMigracion(
            origen, decision, destino, False, "ya existe un token para ese perfil (usá --forzar)"
        )
    if not aplicar:
        return ResultadoMigracion(origen, decision, destino, False, "vista previa (usá --aplicar)")
    guardar_token(destino, Token.desde_respuesta(datos, perfil=decision.perfil))
    return ResultadoMigracion(origen, decision, destino, True, "migrado")


# --------------------------------------------------------------------------------------------
# Login interactivo


async def _canjear(cliente: ClienteOAuth, code: str, verifier: str, redirect: str, perfil: Perfil):
    async with httpx.AsyncClient(timeout=60) as http:
        return await canjear_codigo(http, cliente, code, verifier, redirect, perfil)


def login(
    config: Config,
    perfil: Perfil,
    *,
    puerto: int = 0,
    timeout: float = 300,
    abrir_navegador: Callable[[str], Any] = webbrowser.open,
    salida: Callable[[str], None] = print,
) -> Path:
    cliente = cargar_client_secrets(config.ruta_client_secrets)
    scopes = scopes_para(perfil, config.auth.ingresos)
    state = secrets.token_urlsafe(24)
    verifier, challenge = generar_pkce()
    with ServidorCallback(state, puerto) as servidor:
        url = armar_url_autorizacion(
            cliente.client_id, servidor.redirect_uri, scopes, state, challenge
        )
        salida(f"Login del perfil «{perfil}» ({', '.join(nombre_corto(s) for s in scopes)}).")
        salida("Si el navegador no se abre solo, abrí esta URL:")
        salida(url)
        abrir_navegador(url)
        resultado = servidor.esperar(timeout)
        redirect = servidor.redirect_uri
    if resultado.error:
        raise ErrorDeAuth(f"Google no autorizó el acceso: {resultado.error}.")
    if not resultado.code:  # pragma: no cover - el servidor solo acepta code o error
        raise ErrorDeAuth("Google no devolvió código de autorización.")
    token = asyncio.run(_canjear(cliente, resultado.code, verifier, redirect, perfil))
    faltan = set(scopes) - token.scopes
    if faltan and token.scope:
        salida(
            "Ojo: Google no otorgó todos los permisos pedidos: "
            + ", ".join(sorted(nombre_corto(s) for s in faltan))
        )
    destino = config.ruta_token(perfil)
    guardar_token(destino, token)
    salida(f"Token de {perfil} guardado en {destino} (permisos 600).")
    return destino


def describir_estado(config: Config) -> list[str]:
    lineas = []
    for perfil in PERFILES:
        ruta = config.ruta_token(perfil)
        token = leer_token(ruta, perfil)
        if token is None:
            lineas.append(f"{perfil}: sin token ({ruta})")
            continue
        modo = oct(ruta.stat().st_mode & 0o777)
        lineas.append(
            f"{perfil}: {ruta} [{modo}] scopes={', '.join(sorted(token.scopes_cortos()))}"
        )
    if config.ruta_token_legado.exists():
        lineas.append(
            f"hay un token legado en {config.ruta_token_legado}: "
            "mirá `uv run youtube-studio-auth migrar`"
        )
    return lineas


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="youtube-studio-auth", description="Login con Google para youtube-studio-mcp."
    )
    sub = parser.add_subparsers(dest="comando", required=True)
    for perfil in PERFILES:
        p = sub.add_parser(perfil, help=f"loguearse con el perfil {perfil}")
        p.add_argument("--puerto", type=int, default=0, help="puerto local (0 = cualquiera libre)")
        p.add_argument("--sin-navegador", action="store_true", help="no abrir el navegador")
    sub.add_parser("estado", help="ver qué tokens hay (sin mostrar su contenido)")
    m = sub.add_parser("migrar", help="pasar secrets/token.json al perfil que corresponda")
    m.add_argument("--origen", type=Path, default=None)
    m.add_argument(
        "--aplicar", action="store_true", help="escribir de verdad (si no, solo muestra)"
    )
    m.add_argument("--forzar", action="store_true", help="pisar un token de perfil existente")
    args = parser.parse_args(argv)

    try:
        config = cargar_config()
        if args.comando in PERFILES:
            login(
                config,
                args.comando,
                puerto=args.puerto,
                abrir_navegador=(lambda _url: None) if args.sin_navegador else webbrowser.open,
            )
        elif args.comando == "estado":
            print("\n".join(describir_estado(config)))
        else:
            r = migrar_token_legado(
                config, origen=args.origen, aplicar=args.aplicar, forzar=args.forzar
            )
            d = r.decision
            print(f"Token legado: {r.origen}")
            print(f"Scopes: {', '.join(d.scopes) or '(ninguno)'}")
            print(f"Perfil: {d.perfil or '(ninguno)'}" + (f" → {r.destino}" if r.destino else ""))
            if d.faltan:
                print(f"Faltan: {', '.join(d.faltan)}")
            if d.sobran:
                print(f"Sobran: {', '.join(d.sobran)}")
            for a in d.advertencias:
                print(f"- {a}")
            print(f"Resultado: {r.motivo}")
            if r.escrito:
                print("Cuando compruebes que anda, podés borrar el token legado a mano.")
    except ErrorYouTubeStudio as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cancelado.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
