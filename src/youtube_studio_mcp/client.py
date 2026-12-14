"""Cliente httpx para YouTube Data API v3, YouTube Analytics API v2 y el endpoint de subida.

- Cada pedido a la Data API se descuenta del contador de cuota (se cobra aunque falle).
- Un 401 dispara un refresco del token y un único reintento.
- Los errores de Google se convierten en excepciones tipadas con mensaje en castellano.
- Nunca se reintenta un `quotaExceeded`.
"""

from __future__ import annotations

import json as _json
import secrets
from dataclasses import dataclass
from typing import Any

import httpx

from .auth import GestorDeTokens
from .config import Perfil
from .errores import ErrorYouTubeStudio
from .quota import ContadorDeCuota, costo

DATA_API = "https://www.googleapis.com/youtube/v3"
UPLOAD_API = "https://www.googleapis.com/upload/youtube/v3"
ANALYTICS_API = "https://youtubeanalytics.googleapis.com/v2"

_VERBOS = {
    "list": "GET",
    "insert": "POST",
    "update": "PUT",
    "delete": "DELETE",
    "download": "GET",
    "set": "POST",
    "rate": "POST",
    "markAsSpam": "POST",
    "setModerationStatus": "POST",
}


# --------------------------------------------------------------------------------------------
# Errores tipados


class ErrorDeAPI(ErrorYouTubeStudio):
    def __init__(self, status: int, razon: str | None, mensaje: str, operacion: str):
        self.status = status
        self.razon = razon
        self.mensaje = mensaje
        self.operacion = operacion
        super().__init__(self._texto())

    def _texto(self) -> str:
        razon = f", {self.razon}" if self.razon else ""
        return f"{self.operacion} falló (HTTP {self.status}{razon}): {self.mensaje}"


class CuotaAgotada(ErrorDeAPI):
    def _texto(self) -> str:
        return (
            f"{self.operacion}: Google dice que se agotó la cuota diaria de la Data API "
            "(quotaExceeded). No se reintenta; se reinicia a medianoche hora del Pacífico."
        )


class PedidoInvalido(ErrorDeAPI):
    pass


class NoAutorizado(ErrorDeAPI):
    pass


class SinPermiso(ErrorDeAPI):
    pass


class NoEncontrado(ErrorDeAPI):
    pass


class LimiteDeVelocidad(ErrorDeAPI):
    pass


class ErrorDelServidor(ErrorDeAPI):
    pass


class ErrorDeRed(ErrorYouTubeStudio):
    pass


_RAZONES_CUOTA = {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"}
_RAZONES_VELOCIDAD = {"rateLimitExceeded", "userRateLimitExceeded"}


def error_desde_respuesta(resp: httpx.Response, operacion: str) -> ErrorDeAPI:
    razon: str | None = None
    mensaje = resp.reason_phrase or "error"
    try:
        cuerpo = resp.json()
    except ValueError:
        cuerpo = None
    if isinstance(cuerpo, dict) and isinstance(cuerpo.get("error"), dict):
        err = cuerpo["error"]
        mensaje = err.get("message") or mensaje
        detalles = err.get("errors") or []
        if detalles and isinstance(detalles[0], dict):
            razon = detalles[0].get("reason")
        razon = razon or err.get("status")
    status = resp.status_code
    if razon in _RAZONES_CUOTA:
        clase: type[ErrorDeAPI] = CuotaAgotada
    elif razon in _RAZONES_VELOCIDAD or status == 429:
        clase = LimiteDeVelocidad
    elif status == 400:
        clase = PedidoInvalido
    elif status == 401:
        clase = NoAutorizado
    elif status == 403:
        clase = SinPermiso
    elif status == 404:
        clase = NoEncontrado
    elif status >= 500:
        clase = ErrorDelServidor
    else:
        clase = ErrorDeAPI
    return clase(status, razon, mensaje, operacion)


# --------------------------------------------------------------------------------------------
# Cliente


class ClienteYouTube:
    """Cliente de un perfil de token. Crear uno por perfil (ver `Clientes`)."""

    def __init__(
        self,
        perfil: Perfil,
        tokens: GestorDeTokens,
        cuota: ContadorDeCuota,
        http: httpx.AsyncClient,
    ):
        self.perfil = perfil
        self.tokens = tokens
        self.cuota = cuota
        self.http = http

    async def pedir(
        self,
        metodo: str,
        url: str,
        *,
        operacion: str,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Pedido autenticado de bajo nivel. Descuenta cuota y traduce errores."""
        costo(operacion)  # falla antes de mandar nada si la operación no está en la tabla
        params = {k: v for k, v in (params or {}).items() if v is not None}
        for intento in range(2):
            token = await self.tokens.access_token(forzar_refresco=intento > 0)
            cabeceras = {"Authorization": f"Bearer {token}", **(headers or {})}
            try:
                resp = await self.http.request(
                    metodo, url, params=params, json=json, content=content, headers=cabeceras
                )
            except httpx.HTTPError as exc:
                raise ErrorDeRed(f"{operacion}: no pude conectar con Google ({exc}).") from exc
            if resp.status_code == 401 and intento == 0:
                continue  # token vencido o revocado a mitad de camino: refrescar y reintentar
            self.cuota.registrar(operacion)
            if resp.is_success:
                return resp
            raise error_desde_respuesta(resp, operacion)
        raise error_desde_respuesta(resp, operacion)  # pragma: no cover

    async def data(
        self,
        operacion: str,
        *,
        params: dict[str, Any] | None = None,
        cuerpo: Any = None,
        sufijo: str = "",
    ) -> dict[str, Any]:
        """Llama a la Data API con `recurso.método` (ej. `videos.list`, `videos.update`)."""
        costo(operacion)  # primero la cuota: una operación sin costo declarado no sale
        recurso, _, metodo = operacion.partition(".")
        verbo = _VERBOS.get(metodo)
        if verbo is None:
            raise ValueError(f"método de Data API no soportado: {operacion}")
        url = f"{DATA_API}/{recurso}{sufijo}"
        if metodo not in ("list", "insert", "update", "delete", "download"):
            url = f"{url}/{metodo}"
        resp = await self.pedir(verbo, url, operacion=operacion, params=params, json=cuerpo)
        if not resp.content:
            return {}
        return resp.json()

    async def subir(
        self,
        operacion: str,
        *,
        contenido: bytes,
        tipo: str,
        metadatos: Any = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Manda un archivo al endpoint de subida (`/upload/youtube/v3`).

        Con `metadatos` usa `uploadType=multipart` (JSON + archivo, ej. `captions.insert`,
        `captions.update`); sin ellos, `uploadType=media` (solo el archivo, ej. `thumbnails.set`).
        Agregado por la línea D.
        """
        costo(operacion)
        recurso, _, metodo = operacion.partition(".")
        verbo = _VERBOS.get(metodo)
        if verbo is None:
            raise ValueError(f"método de subida no soportado: {operacion}")
        url = f"{UPLOAD_API}/{recurso}"
        if metodo not in ("insert", "update"):
            url = f"{url}/{metodo}"
        params = dict(params or {})
        if metadatos is None:
            params["uploadType"] = "media"
            cuerpo, tipo_cuerpo = contenido, tipo
        else:
            params["uploadType"] = "multipart"
            cuerpo, tipo_cuerpo = cuerpo_multipart(metadatos, contenido, tipo)
        resp = await self.pedir(
            verbo,
            url,
            operacion=operacion,
            params=params,
            content=cuerpo,
            headers={"Content-Type": tipo_cuerpo},
        )
        if not resp.content:
            return {}
        return resp.json()

    async def analytics(self, params: dict[str, Any]) -> dict[str, Any]:
        """`reports.query` de YouTube Analytics (no consume cuota de la Data API)."""
        resp = await self.pedir(
            "GET", f"{ANALYTICS_API}/reports", operacion="analytics.reports.query", params=params
        )
        return resp.json()

    async def mi_canal(self, parte: str = "id,snippet") -> dict[str, Any] | None:
        """`channels.list(mine=true)`: el canal al que pertenece este token (1 unidad)."""
        datos = await self.data("channels.list", params={"part": parte, "mine": "true"})
        items = datos.get("items") or []
        return items[0] if items else None


def cuerpo_multipart(
    metadatos: Any, contenido: bytes, tipo: str, separador: str | None = None
) -> tuple[bytes, str]:
    """Arma un cuerpo `multipart/related` (metadatos JSON + archivo) para la API de subida.

    Devuelve `(cuerpo, content_type)`. Agregado por la línea D.
    """
    separador = separador or f"yt-studio-{secrets.token_hex(16)}"
    marca = f"--{separador}".encode()
    if marca in contenido:
        raise ValueError("el separador multipart aparece dentro del archivo")
    json_meta = _json.dumps(metadatos, ensure_ascii=False).encode("utf-8")
    cuerpo = b"".join(
        [
            marca + b"\r\n",
            b"Content-Type: application/json; charset=UTF-8\r\n\r\n",
            json_meta + b"\r\n",
            marca + b"\r\n",
            f"Content-Type: {tipo}\r\n\r\n".encode(),
            contenido + b"\r\n",
            marca + b"--\r\n",
        ]
    )
    return cuerpo, f"multipart/related; boundary={separador}"


@dataclass
class Clientes:
    """Lo que las herramientas reciben como `ctx.client`."""

    lectura: ClienteYouTube
    escritura: ClienteYouTube

    def de(self, perfil: Perfil) -> ClienteYouTube:
        return self.lectura if perfil == "lectura" else self.escritura
