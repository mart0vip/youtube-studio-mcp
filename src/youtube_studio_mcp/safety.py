"""Seguridad de las escrituras.

Vista previa/confirmación, presupuesto por corrida y guarda de canal.

Uso típico desde una herramienta de escritura (línea D):

    async def youtube_update_video(video_id: str, titulo: str | None = None, confirm: bool = False):
        antes = ...  # estado actual leído de la API
        despues = ...  # estado propuesto
        async def aplicar(corrida):
            return await corrida.llamar(
                "videos.update",
                lambda: ctx.client.escritura.data("videos.update", params=..., cuerpo=...),
            )
        return (await ctx.safety.ejecutar(
            confirm=confirm, accion="actualizar video", objetivo=video_id,
            antes=antes, despues=despues, operaciones=["videos.update"],
            aplicar=aplicar, cliente=ctx.client.escritura,
        )).model_dump()

Sin `confirm=True` no se toca nada: se devuelve el diff y el costo estimado.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from pydantic import BaseModel

from .client import ClienteYouTube, CuotaAgotada
from .config import Config
from .errores import ErrorYouTubeStudio
from .quota import ContadorDeCuota, costo, costo_total

T = TypeVar("T")

MENSAJE_VISTA_PREVIA = (
    "Vista previa: no se cambió nada. Para aplicarlo, repetí la llamada con confirm: true."
)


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
    confirmado: bool = False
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
        return VistaPrevia(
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
        confirm: bool,
        accion: str,
        objetivo: str,
        antes: dict[str, Any],
        despues: dict[str, Any],
        operaciones: list[str],
        aplicar: Callable[[Corrida], Awaitable[Any]],
        cliente: ClienteYouTube,
        presupuesto: int | None = None,
    ) -> VistaPrevia | ResultadoEscritura:
        """Sin `confirm` devuelve la vista previa. Con `confirm`, verifica canal, cuota y
        presupuesto, y recién entonces llama a `aplicar(corrida)`."""
        previa = self.vista_previa(
            accion=accion, objetivo=objetivo, antes=antes, despues=despues, operaciones=operaciones
        )
        if not confirm:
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
