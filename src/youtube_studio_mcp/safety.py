"""Seguridad de las escrituras.

Vista previa/confirmación, presupuesto por corrida y guarda de canal.

Uso típico desde una herramienta de escritura (línea D):

    async def youtube_update_video(
        video_id: str, titulo: str | None = None, confirmacion: str | None = None
    ):
        antes = ...  # estado actual leído de la API
        despues = ...  # estado propuesto
        async def aplicar(corrida):
            return await corrida.llamar(
                "videos.update",
                lambda: ctx.client.escritura.data("videos.update", params=..., cuerpo=...),
            )
        return (await ctx.safety.ejecutar(
            confirmacion=confirmacion, accion="actualizar video", objetivo=video_id,
            antes=antes, despues=despues, operaciones=["videos.update"],
            aplicar=aplicar, cliente=ctx.client.escritura,
        )).model_dump()

Sin `confirmacion` no se toca nada: se devuelve el diff, el costo estimado y un
`token_confirmacion`. Para aplicar hay que repetir la llamada con ese token. El token está
firmado (HMAC con una clave que vive solo en este proceso), atado a ese diff exacto y vence en
15 minutos: así no se puede saltar la vista previa, y si el estado en YouTube cambió entre la
vista previa y la confirmación, el diff ya no coincide y no se aplica nada.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from pydantic import BaseModel

from .client import ClienteYouTube, CuotaAgotada
from .config import Config
from .errores import ErrorYouTubeStudio
from .quota import ContadorDeCuota, costo, costo_total

T = TypeVar("T")

MENSAJE_VISTA_PREVIA = (
    "Vista previa: no se cambió nada. Mostrale estos cambios al usuario y, solo si los aprueba, "
    "repetí la llamada con los mismos argumentos y confirmacion igual a token_confirmacion."
)
TTL_CONFIRMACION = 15 * 60


# --------------------------------------------------------------------------------------------
# Errores


class ErrorDeSeguridad(ErrorYouTubeStudio):
    pass


class CanalIncorrecto(ErrorDeSeguridad):
    pass


class PresupuestoAgotado(ErrorDeSeguridad):
    pass


class CuotaInsuficiente(ErrorDeSeguridad):
    pass


class CorridaDetenida(ErrorDeSeguridad):
    pass


class ConfirmacionInvalida(ErrorDeSeguridad):
    pass


# --------------------------------------------------------------------------------------------
# Diff


class CampoCambiado(BaseModel):
    campo: str
    antes: Any = None
    despues: Any = None


def calcular_diff(
    antes: dict[str, Any], despues: dict[str, Any], prefijo: str = ""
) -> list[CampoCambiado]:
    """Diferencias campo por campo (con rutas `a.b.c` para dicts anidados).

    Las listas se comparan enteras. Un campo que falta de un lado aparece como `None`.
    """
    cambios: list[CampoCambiado] = []
    for clave in sorted(set(antes) | set(despues), key=str):
        a, d = antes.get(clave), despues.get(clave)
        ruta = f"{prefijo}{clave}"
        if isinstance(a, dict) and isinstance(d, dict):
            cambios.extend(calcular_diff(a, d, prefijo=f"{ruta}."))
        elif a != d:
            cambios.append(CampoCambiado(campo=ruta, antes=a, despues=d))
    return cambios


# --------------------------------------------------------------------------------------------
# Resultados


class VistaPrevia(BaseModel):
    accion: str
    objetivo: str
    cambios: list[CampoCambiado]
    sin_cambios: bool
    operaciones: list[str]
    costo_estimado: int
    cuota_restante: int
    alcanza_la_cuota: bool
    token_confirmacion: str | None = None
    vence_en_segundos: int | None = None
    mensaje: str


class ResultadoEscritura(BaseModel):
    accion: str
    objetivo: str
    cambios: list[CampoCambiado]
    costo_estimado: int
    unidades_gastadas: int
    aplicado: bool
    resultado: Any = None
    mensaje: str


# --------------------------------------------------------------------------------------------
# Presupuesto por corrida


class Corrida:
    """Una ejecución confirmada. Lleva el gasto, respeta el presupuesto y frena en la primera
    `quotaExceeded` (sin reintentar)."""

    def __init__(self, cuota: ContadorDeCuota, presupuesto: int):
        self.cuota = cuota
        self.presupuesto = presupuesto
        self.gastado = 0
        self.detenida: str | None = None

    async def llamar(self, operacion: str, fn: Callable[[], Awaitable[T]]) -> T:
        if self.detenida:
            raise CorridaDetenida(f"La corrida ya se frenó: {self.detenida}")
        unidades = costo(operacion)
        if self.gastado + unidades > self.presupuesto:
            raise PresupuestoAgotado(
                f"{operacion} ({unidades} u.) supera el presupuesto de la corrida "
                f"({self.gastado}/{self.presupuesto} u. ya usadas). No se ejecutó."
            )
        if not self.cuota.alcanza(unidades):
            raise CuotaInsuficiente(
                f"{operacion} necesita {unidades} u. y quedan {self.cuota.restantes()} "
                "en la cuota diaria. No se ejecutó."
            )
        self.gastado += unidades
        try:
            return await fn()
        except CuotaAgotada as exc:
            self.detenida = f"Google devolvió quotaExceeded en {operacion}"
            raise CorridaDetenida(
                f"{exc} La corrida se frenó acá; lo que seguía no se ejecutó."
            ) from exc


# --------------------------------------------------------------------------------------------
# Seguridad


class Seguridad:
    def __init__(self, config: Config, cuota: ContadorDeCuota):
        self.config = config
        self.cuota = cuota
        self._canal_por_perfil: dict[str, str] = {}
        self._clave = secrets.token_bytes(32)

    def _firma(self, previa: VistaPrevia, emitido: int) -> str:
        datos = json.dumps(
            {
                "accion": previa.accion,
                "objetivo": previa.objetivo,
                "cambios": [c.model_dump() for c in previa.cambios],
                "operaciones": previa.operaciones,
                "emitido": emitido,
            },
            sort_keys=True,
            default=str,
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.new(self._clave, datos, hashlib.sha256).hexdigest()[:32]

    def _token(self, previa: VistaPrevia, ahora: int | None = None) -> str:
        emitido = int(time.time()) if ahora is None else ahora
        return f"{emitido}.{self._firma(previa, emitido)}"

    def verificar_confirmacion(
        self, previa: VistaPrevia, token: str, ahora: int | None = None
    ) -> None:
        """Acepta el token solo si lo emitió este proceso para este mismo diff y no venció."""
        actual = int(time.time()) if ahora is None else ahora
        emitido_txt, _, firma = token.partition(".")
        if not emitido_txt.isdigit() or not firma:
            raise ConfirmacionInvalida(
                "Token de confirmación mal formado. Pedí una vista previa nueva."
            )
        emitido = int(emitido_txt)
        if not 0 <= actual - emitido <= TTL_CONFIRMACION:
            raise ConfirmacionInvalida(
                "El token de confirmación venció. Pedí una vista previa nueva."
            )
        if not hmac.compare_digest(firma, self._firma(previa, emitido)):
            raise ConfirmacionInvalida(
                "El token de confirmación no corresponde a estos cambios (o el video cambió "
                "desde la vista previa, o el servidor se reinició). Pedí una vista previa nueva."
            )

    def vista_previa(
        self,
        *,
        accion: str,
        objetivo: str,
        antes: dict[str, Any],
        despues: dict[str, Any],
        operaciones: list[str],
    ) -> VistaPrevia:
        cambios = calcular_diff(antes, despues)
        estimado = costo_total(operaciones)
        restante = self.cuota.restantes()
        mensaje = (
            MENSAJE_VISTA_PREVIA if cambios else "No hay cambios: no hace falta escribir nada."
        )
        if cambios and estimado > restante:
            mensaje += f" Ojo: cuesta {estimado} u. y quedan {restante} hoy."
        previa = VistaPrevia(
            accion=accion,
            objetivo=objetivo,
            cambios=cambios,
            sin_cambios=not cambios,
            operaciones=operaciones,
            costo_estimado=estimado,
            cuota_restante=restante,
            alcanza_la_cuota=estimado <= restante,
            mensaje=mensaje,
        )
        if cambios:
            previa.token_confirmacion = self._token(previa)
            previa.vence_en_segundos = TTL_CONFIRMACION
        return previa

    def corrida(self, presupuesto: int | None = None) -> Corrida:
        tope = self.config.cuota.presupuesto_por_corrida
        return Corrida(self.cuota, tope if presupuesto is None else min(presupuesto, tope))

    async def verificar_canal(self, cliente: ClienteYouTube) -> str:
        """Comprueba que el token del cliente sea del canal configurado. Devuelve el ID."""
        esperado = self.config.canal.id
        canal_id = self._canal_por_perfil.get(cliente.perfil)
        if canal_id is None:
            canal = await cliente.mi_canal(parte="id")
            if canal is None:
                raise CanalIncorrecto(
                    f"El token de {cliente.perfil} no tiene ningún canal de YouTube asociado."
                )
            canal_id = canal["id"]
            self._canal_por_perfil[cliente.perfil] = canal_id
        if canal_id != esperado:
            raise CanalIncorrecto(
                f"El token de {cliente.perfil} es del canal {canal_id}, pero config.toml dice "
                f"{esperado}. No se escribe nada. Logueate con la cuenta correcta."
            )
        return canal_id

    async def ejecutar(
        self,
        *,
        confirmacion: str | None,
        accion: str,
        objetivo: str,
        antes: dict[str, Any],
        despues: dict[str, Any],
        operaciones: list[str],
        aplicar: Callable[[Corrida], Awaitable[Any]],
        cliente: ClienteYouTube,
        presupuesto: int | None = None,
    ) -> VistaPrevia | ResultadoEscritura:
        """Sin `confirmacion` devuelve la vista previa. Con `confirmacion`, verifica el token,
        canal, cuota y presupuesto, y recién entonces llama a `aplicar(corrida)`."""
        previa = self.vista_previa(
            accion=accion, objetivo=objetivo, antes=antes, despues=despues, operaciones=operaciones
        )
        if confirmacion is None:
            return previa
        if previa.sin_cambios:
            return ResultadoEscritura(
                accion=accion,
                objetivo=objetivo,
                cambios=[],
                costo_estimado=0,
                unidades_gastadas=0,
                aplicado=False,
                mensaje="No hay cambios: no se escribió nada.",
            )
        self.verificar_confirmacion(previa, confirmacion)
        if not previa.alcanza_la_cuota:
            raise CuotaInsuficiente(
                f"{accion} cuesta {previa.costo_estimado} u. y quedan {previa.cuota_restante} "
                "en la cuota diaria. No se ejecutó."
            )
        corrida = self.corrida(presupuesto)
        if previa.costo_estimado > corrida.presupuesto:
            raise PresupuestoAgotado(
                f"{accion} cuesta {previa.costo_estimado} u., más que el presupuesto por corrida "
                f"({corrida.presupuesto}). No se ejecutó."
            )
        await self.verificar_canal(cliente)
        resultado = await aplicar(corrida)
        return ResultadoEscritura(
            accion=accion,
            objetivo=objetivo,
            cambios=previa.cambios,
            costo_estimado=previa.costo_estimado,
            unidades_gastadas=corrida.gastado,
            aplicado=True,
            resultado=resultado,
            mensaje="Aplicado.",
        )
