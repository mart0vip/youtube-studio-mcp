"""Línea E: publicación (subir, adoptar borradores, programar, listas y verificación).

Sigue lo que ya probaron los `subir*.py` del repo de Horacio:

- El video se sube **siempre privado**, sin `publishAt` y con `notifySubscribers=False`, con los
  metadatos y las traducciones en el mismo `videos.insert` (subida reanudable por trozos).
  Programar es otro paso, explícito: `youtube_schedule`.
- Orden: video → miniatura → lista → subtítulos (el español primero, después los del estándar).
- Cada paso queda anotado en SQLite (`secrets/cache.sqlite`); si la corrida se corta (cuota,
  presupuesto, red), se vuelve a llamar y sigue donde quedó. La sesión de subida también se
  guarda: un video grande cortado a la mitad se reanuda sin volver a pagar las 1600 unidades.
- Lo que ya anotaron los scripts en `subida.json` (video, miniatura, lista, subtítulos) cuenta
  como hecho: así se puede alternar entre los scripts y este servidor sin duplicar nada.
- La vista previa muestra el plan entero con el costo de cada paso y cuáles entran en esta
  corrida (presupuesto por corrida y cuota que queda). Un solo token confirma todo el plan,
  incluido el registro en `subida.json`. La corrida se detiene limpia antes del primer paso que
  no entra, y en el primer `quotaExceeded`, sin reintentar.
- Guarda de canal, token de escritura y respaldo del estado anterior en `secrets/respaldos/`.
"""

from __future__ import annotations

import json
import mimetypes
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp.types import ToolAnnotations

from ..client import ClienteYouTube, CuotaAgotada, SesionDeSubidaVencida
from ..errores import ErrorYouTubeStudio, herramienta_segura
from ..local.base import LocalVideo
from ..local.horacio import confianza, similitud
from ..paquete import (
    NOMBRE,
    Paquete,
    Revision,
    capitulos_de,
    cargar_paquete,
    fecha_de_salida,
    huella_paquete,
    iso_utc,
    orden_de_subtitulos,
    revisar_paquete,
)
from ..quota import costo_total
from ..safety import ConfirmacionInvalida, Corrida, CorridaDetenida
from .analytics import Analisis
from .write import (
    SNIPPET_SOLO_LECTURA,
    STATUS_SOLO_LECTURA,
    ErrorDeValidacion,
    _escribible,
    _miniatura_actual,
    guardar_respaldo,
    huella,
)

TAMANO_TROZO = 8 * 1024 * 1024  # múltiplo de 256 KiB, como pide Google (subir.py usa 8 MiB)
MAX_BUSQUEDA = 200
_MIME_MINIATURA = {"png": "image/png", "jpeg": "image/jpeg"}
_ALTA = 0.8


class ErrorDePublicacion(ErrorYouTubeStudio):
    pass


# --------------------------------------------------------------------------------------------
# Estado reanudable (SQLite, junto a la caché)


class EstadoPublicacion:
    """Pasos hechos por video local y sesiones de subida abiertas."""

    def __init__(self, ruta: Path):
        self.ruta = ruta
        self._lock = threading.Lock()
        self._lista = False

    def _conectar(self) -> sqlite3.Connection:
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.ruta, timeout=10)
        if not self._lista:
            db.execute(
                "CREATE TABLE IF NOT EXISTS publicacion_pasos ("
                " clave TEXT NOT NULL, paso TEXT NOT NULL, resultado TEXT NOT NULL,"
                " hecho TEXT NOT NULL, PRIMARY KEY (clave, paso))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS publicacion_sesiones ("
                " clave TEXT PRIMARY KEY, uri TEXT NOT NULL, archivo TEXT NOT NULL,"
                " tamano INTEGER NOT NULL, mtime INTEGER NOT NULL, enviado INTEGER NOT NULL,"
                " creada TEXT NOT NULL)"
            )
            self._lista = True
        return db

    @staticmethod
    def _ahora() -> str:
        return datetime.now(UTC).isoformat(timespec="seconds")

    def pasos(self, clave: str) -> dict[str, dict[str, Any]]:
        with self._conectar() as db:
            filas = db.execute(
                "SELECT paso, resultado FROM publicacion_pasos WHERE clave = ?", (clave,)
            ).fetchall()
        return {p: json.loads(r) for p, r in filas}

    def marcar(self, clave: str, paso: str, resultado: dict[str, Any]) -> None:
        with self._lock, self._conectar() as db:
            db.execute(
                "INSERT OR REPLACE INTO publicacion_pasos VALUES (?, ?, ?, ?)",
                (clave, paso, json.dumps(resultado, ensure_ascii=False), self._ahora()),
            )

    def sesion(self, clave: str) -> dict[str, Any] | None:
        with self._conectar() as db:
            fila = db.execute(
                "SELECT uri, archivo, tamano, mtime, enviado, creada FROM publicacion_sesiones"
                " WHERE clave = ?",
                (clave,),
            ).fetchone()
        if fila is None:
            return None
        return dict(
            zip(("uri", "archivo", "tamano", "mtime", "enviado", "creada"), fila, strict=True)
        )

    def guardar_sesion(self, clave: str, uri: str, archivo: Path, tamano: int, mtime: int) -> None:
        with self._lock, self._conectar() as db:
            db.execute(
                "INSERT OR REPLACE INTO publicacion_sesiones VALUES (?, ?, ?, ?, ?, 0, ?)",
                (clave, uri, str(archivo), tamano, mtime, self._ahora()),
            )

    def avance(self, clave: str, enviado: int) -> None:
        with self._lock, self._conectar() as db:
            db.execute(
                "UPDATE publicacion_sesiones SET enviado = ? WHERE clave = ?", (enviado, clave)
            )

    def borrar_sesion(self, clave: str) -> None:
        with self._lock, self._conectar() as db:
            db.execute("DELETE FROM publicacion_sesiones WHERE clave = ?", (clave,))


# --------------------------------------------------------------------------------------------
# Plan de pasos


@dataclass
class Paso:
    nombre: str
    que: str
    operaciones: list[str]
    hecho: bool = False
    entra: bool = False
    detalle: dict[str, Any] = field(default_factory=dict)
    accion: Callable[[Corrida], Awaitable[dict[str, Any]]] | None = None

    @property
    def costo(self) -> int:
        return costo_total(self.operaciones)

    def estado(self) -> str:
        if self.hecho:
            return "hecho"
        return "se hace" if self.entra else "queda para otra corrida"

    def resumen(self) -> dict[str, Any]:
        return {
            "paso": self.nombre,
            "que": self.que,
            "operaciones": self.operaciones,
            "costo": 0 if self.hecho else self.costo,
            "estado": self.estado(),
            **({"detalle": self.detalle} if self.detalle else {}),
        }


def repartir(pasos: list[Paso], tope: int) -> int:
    """Marca qué pasos pendientes entran en `tope` unidades, en orden: el primero que no entra
    corta la corrida (no se saltea a los siguientes). Devuelve el costo de los que entran."""
    gastado = 0
    cortado = False
    for p in pasos:
        if p.hecho:
            continue
        if not cortado and gastado + p.costo <= tope:
            p.entra = True
            gastado += p.costo
        else:
            cortado = True
            p.entra = False
    return gastado


# --------------------------------------------------------------------------------------------
# Video local + paquete


@dataclass
class Objetivo:
    local: LocalVideo
    carpeta: Path
    paquete: Paquete
    revision: Revision
    subida: dict[str, Any]

    @property
    def clave(self) -> str:
        return str(self.carpeta.resolve())

    @property
    def ruta_paquete(self) -> Path:
        return self.carpeta / NOMBRE


def hechos_de(estado: dict[str, dict[str, Any]], subida: dict[str, Any]) -> dict[str, Any]:
    """Pasos ya hechos: los de SQLite más lo que anotaron los scripts en subida.json."""
    h: dict[str, Any] = dict(estado)
    if subida.get("video"):
        h.setdefault("video", {"video_id": subida["video"], "desde": "subida.json"})
    if subida.get("miniatura"):
        h.setdefault("miniatura", {"archivo": subida["miniatura"], "desde": "subida.json"})
    if subida.get("lista"):
        h.setdefault("playlist", {"playlist_id": subida["lista"], "desde": "subida.json"})
    if subida.get("metadatos"):
        h.setdefault("metadatos", {"desde": "subida.json"})
    subtitulos = subida.get("subtitulos")
    for idioma, pista in (subtitulos if isinstance(subtitulos, dict) else {}).items():
        h.setdefault(f"subtitulos:{idioma}", {"pista_id": pista, "desde": "subida.json"})
    return h


def cuerpo_de_insercion(paquete: Paquete) -> tuple[dict[str, Any], str]:
    """Cuerpo de videos.insert: privado, sin publishAt y con traducciones → (cuerpo, part)."""
    cuerpo: dict[str, Any] = {
        "snippet": {
            "title": paquete.title,
            "description": paquete.description,
            "tags": paquete.tags,
            "categoryId": paquete.category,
            "defaultLanguage": paquete.default_language,
            "defaultAudioLanguage": paquete.idioma_audio,
        },
        "status": {
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": paquete.made_for_kids,
            "embeddable": True,
            "publicStatsViewable": True,
        },
    }
    partes = ["snippet", "status"]
    if paquete.localizations:
        cuerpo["localizations"] = {
            i: {"title": loc.title, "description": loc.description}
            for i, loc in paquete.localizations.items()
        }
        partes.append("localizations")
    # Principio §1.5: nunca se programa al subir.
    if cuerpo["status"]["privacyStatus"] != "private" or "publishAt" in cuerpo["status"]:
        raise AssertionError("la subida tiene que ser privada y sin publishAt")  # pragma: no cover
    return cuerpo, ",".join(partes)


def _ahora_local(ctx: Any) -> str:
    return f"{ctx.quota.reloj().astimezone(ZoneInfo(ctx.config.canal.zona_horaria)):%Y-%m-%d %H:%M}"


def _iso_utc_de_api(valor: str | None) -> str | None:
    if not valor:
        return None
    return iso_utc(datetime.fromisoformat(valor.replace("Z", "+00:00")))


# --------------------------------------------------------------------------------------------
# Registro


def register(mcp: Any, ctx: Any) -> None:
    estado_db = EstadoPublicacion(ctx.config.ruta_cache)
    usados: set[str] = set()
    if ctx.source is not None and hasattr(ctx.source, "usar_seguridad"):
        ctx.source.usar_seguridad(ctx.safety)

    escritura_anot = ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )

    def anotacion(titulo: str, lectura: bool = False) -> ToolAnnotations:
        if lectura:
            return ToolAnnotations(title=titulo, read_only_hint=True, open_world_hint=True)
        return escritura_anot.model_copy(update={"title": titulo})

    def ahora() -> datetime:
        return ctx.quota.reloj()

    def fuente() -> Any:
        if ctx.source is None:
            raise ErrorDePublicacion(
                "No hay fuente local configurada ([fuente_local] en config.toml): no sé dónde "
                "está el paquete."
            )
        return ctx.source

    # ----------------------------------------------------------------------------------------
    # Resolver el video local

    def resolver(video: str, exigir_video: bool = False) -> Objetivo:
        """`video`: ruta a la carpeta (o al paquete.json), absoluta o relativa a la raíz del repo,
        o una clave local / ID de YouTube que conozca el adaptador."""
        src = fuente()
        raiz = ctx.config.ruta_fuente_local.resolve()
        texto = (video or "").strip()
        if not texto:
            raise ErrorDePublicacion("Falta `video`: la carpeta del paquete o su clave local.")
        local: LocalVideo | None = None
        if "/" in texto or texto.endswith(".json") or texto.startswith("~"):
            p = Path(texto).expanduser()
            if not p.is_absolute():
                p = raiz / p
            carpeta = (p.parent if p.name == NOMBRE else p).resolve()
            if not carpeta.is_relative_to(raiz):
                raise ErrorDePublicacion(
                    f"{carpeta} está fuera del repo local ({raiz}): solo publico paquetes de ahí."
                )
        else:
            buscar = getattr(src, "buscar", None)
            local = buscar(texto) if buscar else src.find_by_youtube_id(texto)
            if local is None:
                raise ErrorDePublicacion(
                    f"No encontré «{texto}» en el repo local. Pasá la ruta de la carpeta que tiene "
                    "el paquete.json (relativa a la raíz del repo o absoluta)."
                )
            carpeta = local.carpeta.resolve()
        paquete = cargar_paquete(carpeta / NOMBRE)
        if local is None:
            try:
                rel = carpeta.relative_to(raiz).as_posix()
            except ValueError:  # pragma: no cover (se comprobó arriba)
                rel = str(carpeta)
            local = LocalVideo(clave=rel, titulo=paquete.title, carpeta=carpeta)
        leer = getattr(src, "leer_subida", None)
        subida = leer(local) if leer else {}
        revision = revisar_paquete(
            paquete, carpeta, ctx.config, ahora=ahora(), exigir_video=exigir_video
        )
        return Objetivo(
            local=local, carpeta=carpeta, paquete=paquete, revision=revision, subida=subida
        )

    def exigir_valido(obj: Objetivo) -> None:
        if not obj.revision.valido:
            raise ErrorDePublicacion(
                f"El paquete {obj.ruta_paquete} tiene errores; no se sube nada:\n  - "
                + "\n  - ".join(obj.revision.errores)
            )

    # ----------------------------------------------------------------------------------------
    # Lecturas de apoyo

    async def leer_video(cliente: ClienteYouTube, video_id: str) -> dict[str, Any]:
        datos = await cliente.data(
            "videos.list", params={"part": "snippet,status,localizations", "id": video_id}
        )
        items = datos.get("items") or []
        if not items:
            raise ErrorDePublicacion(f"No encontré el video {video_id} (o el token no lo ve).")
        v = items[0]
        canal = (v.get("snippet") or {}).get("channelId")
        if canal and canal != ctx.config.canal.id:
            raise ErrorDePublicacion(
                f"El video {video_id} es de otro canal ({canal}); solo se trabaja sobre "
                f"{ctx.config.canal.id}."
            )
        return v

    async def buscar_lista(cliente: ClienteYouTube, titulo: str) -> dict[str, Any] | None:
        """Playlist propia con ese título exacto (playlists.list, 1 u. por página de 50)."""
        pagina: str | None = None
        while True:
            datos = await cliente.data(
                "playlists.list",
                params={
                    "part": "snippet,status",
                    "mine": "true",
                    "maxResults": 50,
                    "pageToken": pagina,
                },
            )
            for p in datos.get("items") or []:
                if (p.get("snippet") or {}).get("title", "").strip() == titulo.strip():
                    return p
            pagina = datos.get("nextPageToken")
            if not pagina:
                return None

    async def crear_lista(
        corrida: Corrida, cliente: ClienteYouTube, titulo: str, descripcion: str, idioma: str
    ) -> dict[str, Any]:
        return await corrida.llamar(
            "playlists.insert",
            lambda: cliente.data(
                "playlists.insert",
                params={"part": "snippet,status"},
                cuerpo={
                    "snippet": {
                        "title": titulo,
                        "description": descripcion,
                        "defaultLanguage": idioma,
                    },
                    "status": {"privacyStatus": "private"},
                },
            ),
        )

    async def subidas_recientes(cuantos: int) -> list[dict[str, Any]]:
        """Últimos `cuantos` videos del canal (también privados), con la lista de subidas de la
        línea A: 1 u. por página de 50 + 1 u. por lote de 50."""
        analisis = Analisis(ctx)
        ids: list[str] = []
        pagina: str | None = None
        while len(ids) < cuantos:
            lote, pagina, _ = await analisis._pagina_de_ids(pagina, min(50, cuantos - len(ids)))
            ids += lote
            if not pagina:
                break
        return await analisis._videos(ids, "snippet,status")

    # ----------------------------------------------------------------------------------------
    # Pasos comunes (miniatura, lista, subtítulos)

    def pasos_comunes(
        obj: Objetivo,
        hechos: dict[str, Any],
        video_id: Callable[[], str],
        lista: dict[str, Any] | None,
        cliente: ClienteYouTube,
        miniatura_actual: str | None = None,
    ) -> list[Paso]:
        paquete, revision = obj.paquete, obj.revision
        pasos: list[Paso] = []
        if paquete.thumbnail and revision.miniatura:
            ruta = Path(revision.miniatura["ruta"])
            formato = revision.miniatura.get("formato") or "jpeg"

            async def poner_miniatura(corrida: Corrida) -> dict[str, Any]:
                contenido = ruta.read_bytes()
                vid = video_id()
                if miniatura_actual is not None:
                    guardar_respaldo(
                        ctx.config, vid, "publicar_miniatura", {"miniatura": miniatura_actual}
                    )
                await corrida.llamar(
                    "thumbnails.set",
                    lambda: cliente.subir(
                        "thumbnails.set",
                        params={"videoId": vid},
                        contenido=contenido,
                        tipo=_MIME_MINIATURA.get(formato, "image/jpeg"),
                    ),
                )
                return {"archivo": ruta.name, "sha256": huella(contenido)}

            pasos.append(
                Paso(
                    "miniatura",
                    f"miniatura {ruta.name}",
                    ["thumbnails.set"],
                    hecho="miniatura" in hechos,
                    accion=poner_miniatura,
                )
            )
        if paquete.playlist:
            titulo_lista = paquete.playlist.titulo
            existente = lista["id"] if lista else None
            ops = (
                ["playlistItems.insert"]
                if existente
                else ["playlists.insert", "playlistItems.insert"]
            )

            async def agregar_a_lista(corrida: Corrida) -> dict[str, Any]:
                lista_id = existente or (hechos.get("playlist_creada") or {}).get("playlist_id")
                if not lista_id:
                    r = await crear_lista(
                        corrida,
                        cliente,
                        titulo_lista,
                        paquete.playlist.descripcion if paquete.playlist else "",
                        paquete.default_language,
                    )
                    lista_id = r["id"]
                    estado_db.marcar(obj.clave, "playlist_creada", {"playlist_id": lista_id})
                await corrida.llamar(
                    "playlistItems.insert",
                    lambda: cliente.data(
                        "playlistItems.insert",
                        params={"part": "snippet"},
                        cuerpo={
                            "snippet": {
                                "playlistId": lista_id,
                                "resourceId": {"kind": "youtube#video", "videoId": video_id()},
                            }
                        },
                    ),
                )
                return {"playlist_id": lista_id, "titulo": titulo_lista}

            pasos.append(
                Paso(
                    "playlist",
                    f"agregar a la lista «{titulo_lista}»"
                    + ("" if existente else " (se crea privada)"),
                    ops,
                    hecho="playlist" in hechos,
                    detalle={"playlist_id": existente, "existe": bool(existente)},
                    accion=agregar_a_lista,
                )
            )
        for idioma in orden_de_subtitulos(paquete, ctx.config):
            ruta_srt = revision.subtitulos.get(idioma)
            if ruta_srt is None:
                continue  # el archivo no pasó la revisión (ya está en errores)

            def subir_pista(idioma: str = idioma, ruta_srt: str = ruta_srt) -> Any:
                async def accion(corrida: Corrida) -> dict[str, Any]:
                    contenido = Path(ruta_srt).read_bytes()
                    metadatos = {
                        "snippet": {
                            "videoId": video_id(),
                            "language": idioma,
                            "name": "",
                            "isDraft": False,
                        }
                    }
                    r = await corrida.llamar(
                        "captions.insert",
                        lambda: cliente.subir(
                            "captions.insert",
                            params={"part": "snippet"},
                            metadatos=metadatos,
                            contenido=contenido,
                            tipo="application/octet-stream",
                        ),
                    )
                    return {"pista_id": r.get("id"), "archivo": Path(ruta_srt).name}

                return accion

            pasos.append(
                Paso(
                    f"subtitulos:{idioma}",
                    f"subtítulos {idioma} ({Path(ruta_srt).name})",
                    ["captions.insert"],
                    hecho=f"subtitulos:{idioma}" in hechos,
                    accion=subir_pista(),
                )
            )
        return pasos

    # ----------------------------------------------------------------------------------------
    # Ejecución de un plan

    def datos_subida(
        obj: Objetivo, hechos: dict[str, Any], pasos: list[Paso], video_id: str
    ) -> dict[str, Any]:
        data: dict[str, Any] = {"video": video_id}
        v = hechos.get("video") or {}
        if v.get("privacidad"):
            data["privacidad"] = v["privacidad"]
        if v.get("subido"):
            data["subido"] = v["subido"]
        if "metadatos" in hechos and hechos["metadatos"].get("desde") != "subida.json":
            data["metadatos"] = True
        if "miniatura" in hechos and hechos["miniatura"].get("desde") != "subida.json":
            data["miniatura"] = hechos["miniatura"].get("archivo") or True
        if "playlist" in hechos and hechos["playlist"].get("desde") != "subida.json":
            data["lista"] = hechos["playlist"]["playlist_id"]
        subs = {
            n.split(":", 1)[1]: r.get("pista_id")
            for n, r in hechos.items()
            if n.startswith("subtitulos:") and r.get("desde") != "subida.json"
        }
        if subs:
            data["subtitulos"] = subs
        faltan = [p.nombre for p in pasos if p.nombre not in hechos]
        data["estado"] = "completo" if not faltan else f"incompleto: falta {', '.join(faltan)}"
        return data

    async def correr_plan(
        obj: Objetivo,
        pasos: list[Paso],
        hechos: dict[str, Any],
        corrida: Corrida,
        video_id: Callable[[], str | None],
    ) -> dict[str, Any]:
        hechos_ahora: list[dict[str, Any]] = []
        detenida: str | None = None
        registro: dict[str, Any] | None = None
        try:
            for paso in pasos:
                if paso.hecho or not paso.entra or paso.accion is None:
                    continue
                r = await paso.accion(corrida)
                estado_db.marcar(obj.clave, paso.nombre, r)
                hechos[paso.nombre] = r
                paso.hecho = True
                hechos_ahora.append({"paso": paso.nombre, **r})
        except CorridaDetenida as exc:
            detenida = str(exc)
        except ErrorYouTubeStudio as exc:
            detenida = f"{exc.__class__.__name__}: {exc}"
        finally:
            vid = video_id()
            if vid:
                src = fuente()
                antes = obj.subida
                data = datos_subida(obj, hechos, pasos, vid)
                nuevo = src.combinar_subida(antes, data)
                if nuevo != antes:
                    try:
                        respaldo = src.guardar_subida(obj.local, nuevo, antes=antes)
                        registro = {"ruta": str(src.ruta_subida(obj.local)), "respaldo": respaldo}
                        obj.subida = nuevo
                    except ErrorYouTubeStudio as exc:
                        # Lo hecho en YouTube ya está hecho: no se pierde el video_id por esto.
                        registro = {
                            "error": f"No se pudo anotar subida.json: {exc}",
                            "datos": nuevo,
                        }
        pendientes = [p.nombre for p in pasos if not p.hecho]
        if detenida:
            siguiente = (
                "Se detuvo. Lo hecho quedó anotado: volvé a pedir la vista previa (si fue por "
                "cuota, después del reinicio de medianoche del Pacífico) y sigue desde acá."
            )
        elif pendientes:
            siguiente = (
                "Quedaron pasos para otra corrida (presupuesto o cuota). Volvé a pedir la vista "
                "previa para seguir."
            )
        else:
            siguiente = "Completo."
        return {
            "video_id": video_id(),
            "hechos_en_esta_corrida": hechos_ahora,
            "pendientes": pendientes,
            "completo": not pendientes,
            "detenida": detenida,
            "subida_json": registro,
            "siguiente": siguiente,
        }

    async def previa_o_aplicar(
        *,
        confirmacion: str | None,
        accion: str,
        obj: Objetivo,
        pasos: list[Paso],
        presupuesto: int | None,
        identidad: dict[str, Any],
        aplicar: Callable[[Corrida], Awaitable[dict[str, Any]]],
        extra: dict[str, Any],
    ) -> dict[str, Any]:
        tope_corrida = ctx.safety.corrida(presupuesto).presupuesto
        tope = min(tope_corrida, ctx.quota.restantes())
        costo_corrida = repartir(pasos, tope)
        pendientes = [p for p in pasos if not p.hecho]
        if pendientes:
            try:
                fuente().ruta_subida(obj.local)
            except ErrorYouTubeStudio as exc:
                raise ErrorDePublicacion(
                    f"No voy a poder anotar subida.json ({exc}). Mové el paquete a una carpeta "
                    "del repo que no esté ignorada. No se hizo nada ni se gastó cuota."
                ) from exc
        if pendientes and not any(p.entra for p in pendientes):
            raise ErrorDePublicacion(
                f"No entra ningún paso: el primero ({pendientes[0].nombre}) cuesta "
                f"{pendientes[0].costo} u. y hay {tope} disponibles (presupuesto {tope_corrida}, "
                f"cuota restante {ctx.quota.restantes()}). Volvé a intentar después del reinicio "
                "de la cuota (medianoche del Pacífico) o con más presupuesto."
            )
        operaciones = [op for p in pasos if p.entra for op in p.operaciones]
        if not pendientes:
            identidad = {}  # nada para hacer: sin diff, sin token
        antes = {"pasos": {p.nombre: "hecho" if p.hecho else "pendiente" for p in pasos}}
        despues = {"pasos": {p.nombre: p.estado() for p in pasos}, **identidad}
        antes.update(dict.fromkeys(identidad))
        if confirmacion is not None:
            if confirmacion in usados:
                raise ConfirmacionInvalida(
                    "Ese token de confirmación ya se usó. Pedí una vista previa nueva."
                )
            usados.add(confirmacion)
        resultado = await ctx.safety.ejecutar(
            confirmacion=confirmacion,
            accion=accion,
            objetivo=str(obj.carpeta),
            antes=antes,
            despues=despues,
            operaciones=operaciones,
            aplicar=aplicar,
            cliente=ctx.client.escritura,
            presupuesto=presupuesto,
        )
        datos = resultado.model_dump()
        datos.update(extra)
        datos["plan"] = [p.resumen() for p in pasos]
        datos["costo_esta_corrida"] = costo_corrida
        datos["costo_pendiente_total"] = sum(p.costo for p in pendientes)
        datos["presupuesto_disponible"] = tope
        no_entran = [p.nombre for p in pendientes if not p.entra]
        datos["no_entran_en_esta_corrida"] = no_entran
        r = datos.get("resultado")
        if isinstance(r, dict) and r.get("detenida"):
            datos["mensaje"] = f"Corrida detenida: {r['detenida']}"
        elif isinstance(r, dict) and r.get("pendientes"):
            datos["mensaje"] = "Aplicado en parte: " + r["siguiente"]
        return datos

    def comun_extra(obj: Objetivo) -> dict[str, Any]:
        rev = obj.revision
        extra: dict[str, Any] = {
            "paquete": str(obj.ruta_paquete),
            "titulo": obj.paquete.title,
            "faltantes": rev.faltantes,
            "advertencias": rev.advertencias,
            "privacidad": "private",
        }
        if obj.paquete.publish_at:
            extra["publish_at_paquete"] = rev.publish_at_local or obj.paquete.publish_at
            extra["programacion"] = (
                "El paquete tiene publish_at, pero la subida es siempre privada y sin fecha. "
                "Para programarlo, después usá youtube_schedule con esa fecha."
            )
        return extra

    # ----------------------------------------------------------------------------------------
    # Herramientas

    @mcp.tool(annotations=anotacion("Revisar un paquete de publicación", lectura=True))
    @herramienta_segura
    async def youtube_package_check(video: str) -> dict[str, Any]:
        """Valida el paquete.json de un video local sin llamar a YouTube (0 unidades): límites
        (título ≤ 100, descripción ≤ 5000 bytes, etiquetas ≤ 500), capítulos (el primero en 0:00,
        al menos 3, 10 s entre ellos, los mismos en cada idioma), archivos (video, miniatura,
        .srt) y lo que falta contra [estandar] (traducciones y subtítulos). `video`: carpeta del
        paquete (ruta relativa a la raíz del repo o absoluta) o clave local (EP-C1-01, ID)."""
        obj = resolver(video)
        rev = obj.revision
        hechos = hechos_de(estado_db.pasos(obj.clave), obj.subida)
        try:
            fuente().ruta_subida(obj.local)
            problema_subida = None
        except ErrorYouTubeStudio as exc:
            problema_subida = (
                f"{exc} youtube_upload y youtube_adopt_draft no van a correr desde esta carpeta."
            )
        return {
            "paquete": str(obj.ruta_paquete),
            "titulo": obj.paquete.title,
            **rev.model_dump(),
            "subida_json": obj.subida or None,
            "subida_json_problema": problema_subida,
            "pasos_hechos": sorted(hechos),
            "costo": 0,
        }

    @mcp.tool(annotations=anotacion("Subir un video (privado)"))
    @herramienta_segura
    async def youtube_upload(
        video: str, confirmacion: str | None = None, presupuesto: int | None = None
    ) -> dict[str, Any]:
        """Sube un video local según su paquete.json: videos.insert reanudable (1600 u.) SIEMPRE
        privado y sin fecha (notifySubscribers=false), con metadatos y traducciones; después
        miniatura (50), lista (alta 50; crearla privada, 50 más) y subtítulos (400 c/u, el
        español primero). Anota el resultado en subida.json. La vista previa lista cada paso con
        su costo y cuáles entran en esta corrida (presupuesto: por defecto
        [cuota].presupuesto_por_corrida); un solo token confirma todo. Si se corta (cuota, red,
        presupuesto), volvé a llamarla: sigue donde quedó, sin volver a subir el video. La
        vista previa lee las listas (1 u.) y, si el video no está subido, las últimas subidas
        (~2 u.) para no duplicarlo. Para programar, youtube_schedule."""
        obj = resolver(video, exigir_video=True)
        exigir_valido(obj)
        cliente = ctx.client.escritura
        hechos = hechos_de(estado_db.pasos(obj.clave), obj.subida)
        paquete, rev = obj.paquete, obj.revision
        archivo = Path(rev.video["ruta"]) if rev.video else None
        if archivo is None:  # pragma: no cover (exigir_valido lo frena antes)
            raise ErrorDePublicacion("El paquete no tiene video.")
        info = archivo.stat()
        sesion = estado_db.sesion(obj.clave)
        sesion_valida = bool(
            sesion
            and sesion["archivo"] == str(archivo)
            and sesion["tamano"] == info.st_size
            and sesion["mtime"] == info.st_mtime_ns
        )
        advertencias: list[str] = []
        if "video" not in hechos:
            if sesion and not sesion_valida:
                advertencias.append(
                    "Había una subida a medias de otro archivo (o cambió): se descarta y se "
                    "sube de nuevo."
                )
            if not sesion_valida:
                for v in await subidas_recientes(50):
                    if (v.get("snippet") or {}).get("title", "").strip() == paquete.title.strip():
                        raise ErrorDePublicacion(
                            f"Ya hay un video con ese título en el canal ({v['id']}, "
                            f"{(v.get('status') or {}).get('privacyStatus')}) y no está anotado "
                            "en subida.json. No subo nada: si es este, usá youtube_adopt_draft."
                        )
        lista = None
        if paquete.playlist and "playlist" not in hechos:
            creada = (hechos.get("playlist_creada") or {}).get("playlist_id")
            lista = (
                {"id": creada} if creada else await buscar_lista(cliente, paquete.playlist.titulo)
            )

        video_id_actual: dict[str, str | None] = {"id": (hechos.get("video") or {}).get("video_id")}

        def video_id() -> str:
            vid = video_id_actual["id"]
            if not vid:  # pragma: no cover (el orden de los pasos lo garantiza)
                raise ErrorDePublicacion("Todavía no hay video subido.")
            return vid

        cuerpo, partes = cuerpo_de_insercion(paquete)
        tipo = mimetypes.guess_type(archivo.name)[0] or "application/octet-stream"

        async def subir_video(corrida: Corrida) -> dict[str, Any]:
            total = archivo.stat().st_size
            siguiente: int | None = 0
            recurso: dict[str, Any] | None = None
            ses = estado_db.sesion(obj.clave)
            try:
                if sesion_valida and ses:
                    uri = ses["uri"]
                    try:
                        siguiente, recurso = await cliente.estado_subida(uri, total)
                    except SesionDeSubidaVencida as exc:
                        estado_db.borrar_sesion(obj.clave)
                        raise ErrorDePublicacion(
                            "La sesión de subida guardada venció (dura una semana). Pedí una "
                            "vista previa nueva: el plan va a volver a insertar el video "
                            "(1600 u.)."
                        ) from exc
                else:
                    estado_db.borrar_sesion(obj.clave)
                    uri = await corrida.llamar(
                        "videos.insert",
                        lambda: cliente.iniciar_subida_reanudable(
                            "videos.insert",
                            metadatos=cuerpo,
                            tamano=total,
                            tipo=tipo,
                            params={"part": partes, "notifySubscribers": "false"},
                        ),
                    )
                    estado_db.guardar_sesion(obj.clave, uri, archivo, total, info.st_mtime_ns)
                while recurso is None:
                    if corrida.detenida:
                        raise CorridaDetenida(corrida.detenida)
                    desde = siguiente or 0
                    with archivo.open("rb") as fh:
                        fh.seek(desde)
                        trozo = fh.read(TAMANO_TROZO)
                    if not trozo:
                        raise ErrorDePublicacion(
                            "El archivo terminó antes de que Google diera la subida por completa."
                        )
                    siguiente, recurso = await cliente.enviar_trozo(uri, trozo, desde, total)
                    estado_db.avance(obj.clave, siguiente if siguiente is not None else total)
            except CuotaAgotada as exc:
                corrida.detenida = f"Google devolvió quotaExceeded en videos.insert ({exc})"
                raise CorridaDetenida(corrida.detenida) from exc
            estado_db.borrar_sesion(obj.clave)
            vid = recurso.get("id")
            if not vid:
                raise ErrorDePublicacion("Google terminó la subida pero no devolvió el ID.")
            video_id_actual["id"] = vid
            privacidad = (recurso.get("status") or {}).get("privacyStatus", "private")
            return {"video_id": vid, "privacidad": privacidad, "subido": _ahora_local(ctx)}

        paso_video = Paso(
            "video",
            (
                f"reanudar la subida de {archivo.name} (sesión guardada, sin cuota)"
                if sesion_valida
                else f"subir {archivo.name} privado, con metadatos y traducciones"
            ),
            [] if sesion_valida else ["videos.insert"],
            hecho="video" in hechos,
            detalle={
                "bytes": info.st_size,
                "partes": partes,
                **({"ya_enviado": (sesion or {}).get("enviado", 0)} if sesion_valida else {}),
                **({"video_id": video_id_actual["id"]} if video_id_actual["id"] else {}),
            },
            accion=subir_video,
        )
        pasos = [paso_video, *pasos_comunes(obj, hechos, video_id, lista, cliente)]

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            return await correr_plan(obj, pasos, hechos, corrida, lambda: video_id_actual["id"])

        extra = comun_extra(obj)
        extra["advertencias"] = [*extra["advertencias"], *advertencias]
        return await previa_o_aplicar(
            confirmacion=confirmacion,
            accion="subir video",
            obj=obj,
            pasos=pasos,
            presupuesto=presupuesto,
            identidad={
                "paquete": huella_paquete(paquete),
                "archivo": f"{archivo.name} {info.st_size} {info.st_mtime_ns}",
            },
            aplicar=aplicar,
            extra=extra,
        )

    @mcp.tool(annotations=anotacion("Completar un borrador subido a mano"))
    @herramienta_segura
    async def youtube_adopt_draft(
        video: str,
        confirmacion: str | None = None,
        video_id: str | None = None,
        buscar_en: int = 50,
        presupuesto: int | None = None,
    ) -> dict[str, Any]:
        """Busca un video privado del canal que subiste a mano (por título o nombre de archivo,
        entre las últimas `buscar_en` subidas) y le aplica el paquete.json: metadatos y
        traducciones (videos.update, 50 u.; respeta publishAt si ya tenía), miniatura (50),
        lista (50, +50 si hay que crearla) y subtítulos (400 c/u, el español primero, salteando
        los idiomas que ya tienen pista). Anota todo en subida.json. Si el candidato no tiene
        confianza alta, pasá video_id. La vista previa muestra el candidato y su confianza, el
        plan con costos y lee: subidas (~2 u. por 50), el video (1), sus pistas (captions.list,
        50) y las listas (1). Reanudable como youtube_upload."""
        obj = resolver(video)
        exigir_valido(obj)
        if not 1 <= buscar_en <= MAX_BUSQUEDA:
            raise ErrorDeValidacion(f"buscar_en va de 1 a {MAX_BUSQUEDA}.")
        cliente = ctx.client.escritura
        hechos = hechos_de(estado_db.pasos(obj.clave), obj.subida)
        paquete = obj.paquete
        candidato: dict[str, Any]
        ya = (hechos.get("video") or {}).get("video_id")
        elegido = video_id or ya
        if elegido:
            if video_id and ya and video_id != ya:
                raise ErrorDePublicacion(
                    f"Este paquete ya está atado al video {ya} (subida.json o una corrida "
                    "anterior); no lo cambio por otro."
                )
            candidato = {
                "id": elegido,
                "puntaje": None,
                "confianza": "elegido a mano" if video_id else "ya atado",
            }
            otros: list[dict[str, Any]] = []
        else:
            nombres = [paquete.title, obj.carpeta.name, obj.local.titulo]
            if paquete.video:
                nombres.append(Path(paquete.video).stem)
            cands = []
            for v in await subidas_recientes(buscar_en):
                sn, st = v.get("snippet") or {}, v.get("status") or {}
                if st.get("privacyStatus") != "private":
                    continue
                titulo = sn.get("title", "")
                puntaje = max(
                    1.0 if titulo.strip() == n.strip() else similitud(n, titulo)
                    for n in nombres
                    if n
                )
                cands.append(
                    {
                        "id": v["id"],
                        "titulo": titulo,
                        "puntaje": puntaje,
                        "confianza": confianza(puntaje),
                    }
                )
            cands.sort(key=lambda c: -c["puntaje"])
            if not cands:
                raise ErrorDePublicacion(
                    f"No hay videos privados entre las últimas {buscar_en} subidas. Pasá video_id."
                )
            candidato, otros = cands[0], cands[1:5]
            ambiguo = otros and candidato["puntaje"] - otros[0]["puntaje"] < 0.1
            if candidato["puntaje"] < _ALTA or ambiguo:
                raise ErrorDePublicacion(
                    "No hay un candidato claro (hace falta confianza alta y sin empate). Elegí "
                    "uno y repetí con video_id: "
                    + "; ".join(
                        f"{c['id']} «{c['titulo']}» ({c['puntaje']:.2f}, {c['confianza']})"
                        for c in [candidato, *otros]
                    )
                )
        actual = await leer_video(cliente, candidato["id"])
        sn = actual.get("snippet") or {}
        st = actual.get("status") or {}
        candidato.setdefault("titulo", sn.get("title"))
        candidato["privacidad"] = st.get("privacyStatus")
        candidato["publish_at"] = st.get("publishAt")
        if st.get("privacyStatus") != "private" and "metadatos" not in hechos:
            raise ErrorDePublicacion(
                f"El video {candidato['id']} es {st.get('privacyStatus')}: solo adopto borradores "
                "privados (no piso metadatos de un video ya visible)."
            )
        # Lo que quedaría en YouTube con el paquete (sin tocar el resto de los bloques).
        snippet_nuevo = {
            **_escribible(sn, SNIPPET_SOLO_LECTURA),
            "title": paquete.title,
            "description": paquete.description,
            "tags": paquete.tags,
            "categoryId": paquete.category,
            "defaultLanguage": paquete.default_language,
            "defaultAudioLanguage": paquete.idioma_audio,
        }
        status_nuevo = {
            **_escribible(st, STATUS_SOLO_LECTURA),
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": paquete.made_for_kids,
        }
        locs_actuales = actual.get("localizations") or {}
        locs_nuevas = {
            **locs_actuales,
            **{
                i: {"title": loc.title, "description": loc.description}
                for i, loc in paquete.localizations.items()
            },
        }
        metadatos_iguales = (
            all(sn.get(k) == v for k, v in snippet_nuevo.items() if k != "tags")
            and (sn.get("tags") or []) == paquete.tags
            and locs_actuales == locs_nuevas
        )
        if metadatos_iguales:
            hechos.setdefault("metadatos", {"desde": "YouTube ya coincide"})
        pistas_pendientes = [i for i in paquete.subtitles if f"subtitulos:{i}" not in hechos]
        if pistas_pendientes:
            datos = await cliente.data(
                "captions.list", params={"part": "snippet", "videoId": candidato["id"]}
            )
            for p in datos.get("items") or []:
                ps = p.get("snippet") or {}
                if (ps.get("trackKind") or "").lower() == "standard":
                    hechos.setdefault(
                        f"subtitulos:{ps.get('language')}",
                        {"pista_id": p.get("id"), "desde": "ya estaba en YouTube"},
                    )
        lista = None
        if paquete.playlist and "playlist" not in hechos:
            creada = (hechos.get("playlist_creada") or {}).get("playlist_id")
            lista = (
                {"id": creada} if creada else await buscar_lista(cliente, paquete.playlist.titulo)
            )

        vid = candidato["id"]

        async def atar(corrida: Corrida) -> dict[str, Any]:
            return {"video_id": vid, "adoptado": True, "privacidad": st.get("privacyStatus")}

        async def poner_metadatos(corrida: Corrida) -> dict[str, Any]:
            respaldo = str(
                guardar_respaldo(
                    ctx.config,
                    vid,
                    "adoptar_metadatos",
                    {"snippet": sn, "status": st, "localizations": locs_actuales},
                )
            )
            await corrida.llamar(
                "videos.update",
                lambda: cliente.data(
                    "videos.update",
                    params={"part": "snippet,status,localizations"},
                    cuerpo={
                        "id": vid,
                        "snippet": snippet_nuevo,
                        "status": status_nuevo,
                        "localizations": locs_nuevas,
                    },
                ),
            )
            return {"respaldo": respaldo, "idiomas": sorted(locs_nuevas)}

        pasos = [
            Paso(
                "video", f"atar el paquete al video {vid}", [], hecho="video" in hechos, accion=atar
            ),
            Paso(
                "metadatos",
                "título, descripción, etiquetas, categoría, idioma y traducciones (privado; "
                "conserva publishAt si tenía)",
                ["videos.update"],
                hecho="metadatos" in hechos,
                accion=poner_metadatos,
            ),
            *pasos_comunes(
                obj, hechos, lambda: vid, lista, cliente, miniatura_actual=_miniatura_actual(sn)
            ),
        ]

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            return await correr_plan(obj, pasos, hechos, corrida, lambda: vid)

        extra = comun_extra(obj)
        extra["candidato"] = candidato
        extra["otros_candidatos"] = otros
        return await previa_o_aplicar(
            confirmacion=confirmacion,
            accion="adoptar borrador",
            obj=obj,
            pasos=pasos,
            presupuesto=presupuesto,
            identidad={"paquete": huella_paquete(paquete), "video_id": vid},
            aplicar=aplicar,
            extra=extra,
        )

    @mcp.tool(annotations=anotacion("Programar la publicación de un video"))
    @herramienta_segura
    async def youtube_schedule(
        video_id: str, fecha: str, confirmacion: str | None = None
    ) -> dict[str, Any]:
        """Programa un video propio privado para que salga en `fecha` (videos.update part=status,
        50 u.; la vista previa lee el video, 1 u.). `fecha`: ISO 8601, con desfase
        (2026-12-20T18:00:00-03:00) o sin él (se toma la zona de [canal].zona_horaria); tiene
        que ser futura. Conserva el resto del status (licencia, embebible, estadísticas, para
        niños). Si el video tiene subida.json en el repo, le anota publish_at con la misma
        confirmación. Con vista previa y confirmacion."""
        zona = ctx.config.canal.zona_horaria
        texto = fecha.strip()
        try:
            fecha_dt = datetime.fromisoformat(texto.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ErrorDeValidacion(
                f"«{fecha}» no es una fecha ISO 8601 (ej. 2026-12-20T18:00:00-03:00)."
            ) from exc
        if fecha_dt.tzinfo is None:
            fecha_dt = fecha_dt.replace(tzinfo=ZoneInfo(zona))
        fecha_dt = fecha_de_salida(fecha_dt.isoformat(), zona, ahora())
        iso = iso_utc(fecha_dt)
        cliente = ctx.client.escritura
        v = await leer_video(cliente, video_id)
        st = v.get("status") or {}
        if st.get("privacyStatus") == "public" and not st.get("publishAt"):
            raise ErrorDePublicacion(
                f"El video {video_id} ya es público: YouTube solo programa videos privados."
            )
        status_nuevo = {
            **_escribible(st, STATUS_SOLO_LECTURA),
            "privacyStatus": "private",
            "publishAt": iso,
        }
        if "selfDeclaredMadeForKids" not in status_nuevo and "madeForKids" in st:
            status_nuevo["selfDeclaredMadeForKids"] = st["madeForKids"]
        local = None
        src = ctx.source
        if src is not None and hasattr(src, "guardar_subida"):
            try:
                local = src.find_by_youtube_id(video_id)
            except ErrorYouTubeStudio:
                local = None
        antes: dict[str, Any] = {
            "status": {"privacyStatus": st.get("privacyStatus"), "publishAt": st.get("publishAt")}
        }
        despues: dict[str, Any] = {"status": {"privacyStatus": "private", "publishAt": iso}}
        subida_antes: dict[str, Any] | None = None
        if local is not None and (local.carpeta / "subida.json").is_file():
            subida_antes = src.leer_subida(local)
            antes["subida.json"] = {"publish_at": subida_antes.get("publish_at")}
            despues["subida.json"] = {"publish_at": iso}

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = str(guardar_respaldo(ctx.config, video_id, "schedule", {"status": st}))
            r = await corrida.llamar(
                "videos.update",
                lambda: cliente.data(
                    "videos.update",
                    params={"part": "status"},
                    cuerpo={"id": video_id, "status": status_nuevo},
                ),
            )
            salida: dict[str, Any] = {
                "respaldo": respaldo,
                "publishAt": (r.get("status") or {}).get("publishAt", iso),
            }
            if local is not None and subida_antes is not None:
                nuevo = src.combinar_subida(subida_antes, {"publish_at": iso})
                salida["subida_json"] = {
                    "ruta": str(src.ruta_subida(local)),
                    "respaldo": src.guardar_subida(local, nuevo, antes=subida_antes),
                }
            return salida

        if confirmacion is not None:
            if confirmacion in usados:
                raise ConfirmacionInvalida(
                    "Ese token de confirmación ya se usó. Pedí una vista previa nueva."
                )
            usados.add(confirmacion)
        resultado = await ctx.safety.ejecutar(
            confirmacion=confirmacion,
            accion="programar video",
            objetivo=video_id,
            antes=antes,
            despues=despues,
            operaciones=["videos.update"],
            aplicar=aplicar,
            cliente=cliente,
        )
        datos = resultado.model_dump()
        datos["sale_local"] = fecha_dt.astimezone(ZoneInfo(zona)).isoformat()
        datos["sale_utc"] = iso
        datos["titulo"] = (v.get("snippet") or {}).get("title")
        return datos

    @mcp.tool(annotations=anotacion("Buscar o crear una lista"))
    @herramienta_segura
    async def youtube_playlist_ensure(
        nombre: str, descripcion: str = "", confirmacion: str | None = None
    ) -> dict[str, Any]:
        """Busca una playlist propia con ese título exacto (playlists.list, 1 u. por página de
        50). Si existe, la devuelve sin escribir nada. Si no, la vista previa propone crearla
        PRIVADA (playlists.insert, 50 u.) y hace falta confirmar."""
        if not nombre.strip():
            raise ErrorDeValidacion("El nombre de la lista no puede quedar vacío.")
        if len(nombre) > 150:
            raise ErrorDeValidacion("YouTube acepta títulos de lista de hasta 150 caracteres.")
        cliente = ctx.client.escritura
        existente = await buscar_lista(cliente, nombre)
        if existente:
            return {
                "existe": True,
                "playlist_id": existente["id"],
                "titulo": (existente.get("snippet") or {}).get("title"),
                "privacidad": (existente.get("status") or {}).get("privacyStatus"),
                "mensaje": "Ya existe: no se escribió nada.",
            }

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            r = await crear_lista(
                corrida, cliente, nombre, descripcion, ctx.config.estandar.idioma_principal
            )
            return {
                "playlist_id": r.get("id"),
                "privacidad": (r.get("status") or {}).get("privacyStatus"),
            }

        if confirmacion is not None:
            if confirmacion in usados:
                raise ConfirmacionInvalida(
                    "Ese token de confirmación ya se usó. Pedí una vista previa nueva."
                )
            usados.add(confirmacion)
        resultado = await ctx.safety.ejecutar(
            confirmacion=confirmacion,
            accion="crear lista",
            objetivo=nombre,
            antes={"lista": None},
            despues={
                "lista": {"titulo": nombre, "descripcion": descripcion, "privacidad": "private"}
            },
            operaciones=["playlists.insert"],
            aplicar=aplicar,
            cliente=cliente,
        )
        return {"existe": False, **resultado.model_dump()}

    @mcp.tool(annotations=anotacion("Comparar lo publicado con el paquete", lectura=True))
    @herramienta_segura
    async def youtube_verify(video: str, video_id: str | None = None) -> dict[str, Any]:
        """Compara campo por campo lo que hay en YouTube con el paquete.json: título,
        descripción, etiquetas, categoría, idiomas, traducciones, pistas de subtítulos por
        idioma, miniatura, lista y privacidad/publishAt. No escribe nada. Cuota: videos.list 1,
        captions.list **50** (con el token de escritura), playlistItems.list 1 y, si no se sabe
        el ID de la lista, playlists.list 1. El ID del video sale de video_id, subida.json o
        el estado de una subida anterior."""
        obj = resolver(video)
        paquete = obj.paquete
        hechos = hechos_de(estado_db.pasos(obj.clave), obj.subida)
        vid = video_id or (hechos.get("video") or {}).get("video_id") or obj.local.youtube_id
        if not vid:
            raise ErrorDePublicacion(
                "No sé qué video de YouTube corresponde a este paquete: pasá video_id."
            )
        gastado = 0
        v = await leer_video(ctx.client.lectura, vid)
        gastado += 1
        sn, st, locs = v.get("snippet") or {}, v.get("status") or {}, v.get("localizations") or {}
        campos: list[dict[str, Any]] = []

        def comparar(campo: str, youtube: Any, esperado: Any, ok: bool | None = None) -> None:
            campos.append(
                {
                    "campo": campo,
                    "ok": (youtube == esperado) if ok is None else ok,
                    "youtube": youtube,
                    "paquete": esperado,
                }
            )

        comparar("titulo", sn.get("title"), paquete.title)
        comparar(
            "descripcion",
            (sn.get("description") or "").strip(),
            paquete.description.strip(),
        )
        comparar("etiquetas", sn.get("tags") or [], paquete.tags)
        comparar("categoria", sn.get("categoryId"), paquete.category)
        comparar("idioma_por_defecto", sn.get("defaultLanguage"), paquete.default_language)
        comparar("idioma_audio", sn.get("defaultAudioLanguage"), paquete.idioma_audio)
        para_ninos = st.get("selfDeclaredMadeForKids", st.get("madeForKids"))
        comparar("made_for_kids", para_ninos, paquete.made_for_kids)
        comparar(
            "capitulos",
            len(capitulos_de(sn.get("description") or "")),
            len(paquete.chapters) or len(capitulos_de(paquete.description)),
        )
        for idioma, loc in sorted(paquete.localizations.items()):
            yl = locs.get(idioma) or {}
            comparar(f"traduccion:{idioma}:titulo", yl.get("title"), loc.title)
            comparar(
                f"traduccion:{idioma}:descripcion",
                (yl.get("description") or "").strip() or None,
                loc.description.strip(),
            )
        extra_locs = sorted(set(locs) - set(paquete.localizations) - {paquete.default_language})
        if extra_locs:
            comparar("traducciones_de_mas", extra_locs, [], ok=False)

        datos = await ctx.client.escritura.data(
            "captions.list", params={"part": "snippet", "videoId": vid}
        )
        gastado += 50
        pistas = [p.get("snippet") or {} for p in datos.get("items") or []]
        estandar = {
            p.get("language") for p in pistas if (p.get("trackKind") or "").lower() == "standard"
        }
        for idioma in paquete.subtitles:
            comparar(f"subtitulos:{idioma}", idioma in estandar, True)
        sobrantes = sorted(i for i in estandar - set(paquete.subtitles) if i)
        if sobrantes:
            comparar("subtitulos_de_mas", sobrantes, [], ok=False)
        notas: list[str] = []
        if any((p.get("trackKind") or "").lower() == "asr" for p in pistas):
            notas.append("YouTube generó además una pista automática (no se compara).")

        thumbs = sn.get("thumbnails") or {}
        if paquete.thumbnail:
            campos.append(
                {
                    "campo": "miniatura",
                    "ok": True if "maxres" in thumbs else None,
                    "youtube": _miniatura_actual(sn),
                    "paquete": paquete.thumbnail,
                    "nota": None
                    if "maxres" in thumbs
                    else "No figura en máxima resolución: puede ser la automática o estar "
                    "procesándose. La API no dice si es personalizada.",
                }
            )

        if paquete.playlist:
            lista_id = (hechos.get("playlist") or {}).get("playlist_id")
            if not lista_id:
                encontrada = await buscar_lista(ctx.client.lectura, paquete.playlist.titulo)
                gastado += 1
                lista_id = encontrada["id"] if encontrada else None
            if lista_id:
                items = await ctx.client.lectura.data(
                    "playlistItems.list",
                    params={"part": "contentDetails", "playlistId": lista_id, "videoId": vid},
                )
                gastado += 1
                esta = bool(items.get("items"))
            else:
                esta = False
            comparar(
                "playlist",
                {"id": lista_id, "contiene_el_video": esta},
                paquete.playlist.titulo,
                ok=esta,
            )

        esperado_pub = None
        if paquete.publish_at:
            try:
                esperado_pub = iso_utc(
                    datetime.fromisoformat(paquete.publish_at.replace("Z", "+00:00"))
                )
            except ValueError:
                esperado_pub = paquete.publish_at
        publish_yt = _iso_utc_de_api(st.get("publishAt"))
        privacidad = st.get("privacyStatus")
        if publish_yt is None and privacidad == "public" and esperado_pub:
            ok_pub: bool | None = True  # ya salió: YouTube borra publishAt al publicar
        else:
            ok_pub = publish_yt == esperado_pub
        comparar("publish_at", publish_yt, esperado_pub, ok=ok_pub)
        comparar(
            "privacidad",
            privacidad,
            "private" if not esperado_pub or publish_yt else "public",
            ok=privacidad == "private" or (privacidad == "public" and bool(esperado_pub)),
        )

        diferencias = [c["campo"] for c in campos if c["ok"] is False]
        return {
            "video_id": vid,
            "paquete": str(obj.ruta_paquete),
            "coincide": not diferencias,
            "diferencias": diferencias,
            "sin_verificar": [c["campo"] for c in campos if c["ok"] is None],
            "campos": campos,
            "estado_youtube": {
                "privacidad": privacidad,
                "publishAt": st.get("publishAt"),
                "uploadStatus": st.get("uploadStatus"),
            },
            "notas": notas,
            "costo": gastado,
        }
