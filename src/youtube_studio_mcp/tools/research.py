"""Línea B — Investigación: búsqueda, competidores, outliers, tendencias y autocompletado.

Reglas de esta línea:
- Todo texto ajeno (títulos, descripciones, nombres de canal, sugerencias) sale envuelto con
  `untrusted.py`. En la caché se guarda crudo y se envuelve recién al presentar.
- Cada llamada a la Data API pasa por `ctx.client.lectura` (y por lo tanto por el contador de
  cuota). Cada resultado dice cuántas unidades gastó y avisa al pasar el umbral del día.
- `search.list` cuesta 100 unidades: solo la usa `youtube_search`. Los videos de un competidor
  salen de su playlist de subidas (1 unidad cada 50 videos).
- El autocompletado de YouTube no es una API oficial: no consume cuota, se cachea 7 días y se
  piden como mucho 1 consulta por segundo.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import statistics
import time
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

import httpx
from mcp.types import ToolAnnotations

from ..errores import ErrorYouTubeStudio, herramienta_segura
from ..quota import costo
from ..untrusted import AVISO, TIPO, limpiar, no_confiable

SUGERENCIAS_URL = "https://suggestqueries.google.com/complete/search"
INTERVALO_SUGERENCIAS = 1.0  # segundos entre pedidos al autocompletado (cortesía)
LETRAS_EXPANSION = "abcdefghijklmnopqrstuvwxyz"
MAX_VIDEOS_COMPETIDOR = 200
LARGO_DESCRIPCION = 300
SEGUNDOS_CORTO = 180  # aproximación: la API no dice si un video es Short

NOTA_SUGERENCIAS = (
    "Aproximado / no oficial: sale del autocompletado público de YouTube "
    "(suggestqueries.google.com), no de una API documentada. Sirve para ver qué escribe la gente, "
    "no trae volumen de búsqueda y puede dejar de funcionar sin aviso."
)

ORDENES = {
    "relevance": "relevance",
    "relevancia": "relevance",
    "date": "date",
    "fecha": "date",
    "viewcount": "viewCount",
    "vistas": "viewCount",
    "rating": "rating",
    "calificacion": "rating",
    "title": "title",
    "titulo": "title",
    "videocount": "videoCount",
    "cantidad_de_videos": "videoCount",
}
TIPOS = {
    "video": "video",
    "videos": "video",
    "channel": "channel",
    "canal": "channel",
    "canales": "channel",
    "playlist": "playlist",
    "playlists": "playlist",
}
CATEGORIAS = {
    "peliculas": "1",
    "animacion": "1",
    "autos": "2",
    "vehiculos": "2",
    "musica": "10",
    "mascotas": "15",
    "animales": "15",
    "deportes": "17",
    "viajes": "19",
    "eventos": "19",
    "videojuegos": "20",
    "gaming": "20",
    "gente": "22",
    "blogs": "22",
    "comedia": "23",
    "entretenimiento": "24",
    "noticias": "25",
    "politica": "25",
    "estilo": "26",
    "howto": "26",
    "educacion": "27",
    "ciencia": "28",
    "tecnologia": "28",
    "ong": "29",
    "activismo": "29",
}
PERIODOS = {"semana": 7, "mes": 30, "trimestre": 90, "semestre": 180, "año": 365, "ano": 365}


class ErrorDeInvestigacion(ErrorYouTubeStudio):
    pass


class ErrorDeSugerencias(ErrorDeInvestigacion):
    pass


# --------------------------------------------------------------------------------------------
# Utilidades puras


def _sin_acentos(texto: str) -> str:
    base = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in base if not unicodedata.combining(c)).lower().strip()


_RE_ID_CANAL = re.compile(r"^UC[\w-]{22}$")
_RE_HANDLE = re.compile(r"^@?[\w.\-·]{3,100}$")
_HOSTS_YT = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def interpretar_canal(texto: str) -> tuple[Literal["id", "handle", "usuario"], str]:
    """Entiende un ID de canal (`UC…`), un `@handle` o una URL de YouTube."""
    t = (texto or "").strip()
    if not t:
        raise ErrorDeInvestigacion("Falta el canal: pasá un ID (UC…), un @handle o una URL.")
    if "/" in t or t.lower().startswith(("http:", "https:", "www.", "youtube.com", "m.youtube")):
        url = t if "://" in t else f"https://{t}"
        partes = urlsplit(url)
        if (partes.hostname or "").lower() not in _HOSTS_YT:
            raise ErrorDeInvestigacion(f"«{limpiar(t, 200)}» no es una URL de YouTube.")
        segmentos = [unquote(s) for s in partes.path.split("/") if s]
        if segmentos and segmentos[0].startswith("@"):
            return "handle", segmentos[0]
        if len(segmentos) >= 2 and segmentos[0] == "channel" and _RE_ID_CANAL.match(segmentos[1]):
            return "id", segmentos[1]
        if len(segmentos) >= 2 and segmentos[0] == "user":
            return "usuario", segmentos[1]
        raise ErrorDeInvestigacion(
            "No puedo resolver esa URL de canal sin search.list (100 unidades); las URL /c/… "
            "no tienen equivalente directo. Pasá el ID (UC…) o el @handle del canal."
        )
    if _RE_ID_CANAL.match(t):
        return "id", t
    if _RE_HANDLE.match(t):
        return "handle", t if t.startswith("@") else f"@{t}"
    raise ErrorDeInvestigacion(
        f"«{limpiar(t, 200)}» no parece un ID de canal, un @handle ni una URL de YouTube."
    )


def parsear_sugerencias(texto: str) -> list[str]:
    """Saca las sugerencias de la respuesta del autocompletado.

    Con `client=youtube` llega como JSONP (`window.google.ac.h([...])`); con otros clientes,
    como JSON plano (`["semilla", ["sug1", ...]]`). Cada sugerencia puede ser un texto o una lista
    cuyo primer elemento es el texto. Si el formato no se reconoce, `ValueError`.
    """
    t = texto.strip()
    if not t.startswith("["):
        ini, fin = t.find("("), t.rfind(")")
        if ini == -1 or fin <= ini:
            raise ValueError("respuesta sin JSON reconocible")
        t = t[ini + 1 : fin]
    datos = json.loads(t)
    if not isinstance(datos, list) or len(datos) < 2 or not isinstance(datos[1], list):
        raise ValueError("estructura inesperada")
    sugerencias: list[str] = []
    for elem in datos[1]:
        valor = elem[0] if isinstance(elem, list) and elem else elem
        if isinstance(valor, str) and valor.strip():
            sugerencias.append(valor)
    return sugerencias


_RE_DURACION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def duracion_segundos(iso: str | None) -> int | None:
    """`PT1H2M3S` → 3723. `None` si no hay o no se entiende."""
    if not iso:
        return None
    m = _RE_DURACION.match(iso)
    if not m:
        return None
    d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def dias_de_periodo(periodo: str | int) -> int:
    """`"30d"`, `"7 días"`, `"90"`, `"semana"`, `"mes"`… → cantidad de días (1 a 365)."""
    texto = _sin_acentos(str(periodo))
    if texto in PERIODOS:
        dias = PERIODOS[texto]
    else:
        m = re.fullmatch(r"(\d+)\s*(d|dia|dias)?", texto)
        if not m:
            raise ErrorDeInvestigacion(
                f"Período «{limpiar(str(periodo), 50)}» no reconocido: usá algo como 7d, 30d, "
                "90d, semana, mes, trimestre o año."
            )
        dias = int(m.group(1))
    if not 1 <= dias <= 365:
        raise ErrorDeInvestigacion("El período tiene que ser de 1 a 365 días.")
    return dias


def _entero(valor: Any) -> int | None:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def _fecha(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def _lotes(valores: list[str], tam: int = 50) -> list[list[str]]:
    return [valores[i : i + tam] for i in range(0, len(valores), tam)]


def _lista_no_confiable(textos: list[str], fuente: str) -> dict[str, Any]:
    """Como `no_confiable`, pero para una lista de textos cortos (una sola advertencia)."""
    return {
        "tipo": TIPO,
        "fuente": fuente,
        "aviso": AVISO,
        "textos": [limpiar(t, 300) for t in textos],
    }


# --------------------------------------------------------------------------------------------
# Límite de velocidad del autocompletado


class Limitador:
    """Deja pasar como mucho un pedido cada `intervalo` segundos."""

    def __init__(
        self,
        intervalo: float,
        reloj: Callable[[], float] = time.monotonic,
        dormir: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ):
        self.intervalo = intervalo
        self.reloj = reloj
        self.dormir = dormir
        self._ultimo: float | None = None
        self._lock: asyncio.Lock | None = None

    async def esperar(self) -> None:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ultimo is not None:
                falta = self.intervalo - (self.reloj() - self._ultimo)
                if falta > 0:
                    await self.dormir(falta)
            self._ultimo = self.reloj()


# --------------------------------------------------------------------------------------------
# Lista de competidores (SQLite, en la misma base que la caché)


class Competidores:
    def __init__(self, ruta: Path):
        self.ruta = ruta
        ruta.parent.mkdir(parents=True, exist_ok=True)
        with self._conectar() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS competidores ("
                " canal_id TEXT PRIMARY KEY, titulo TEXT, handle TEXT, uploads TEXT,"
                " agregado TEXT NOT NULL)"
            )

    def _conectar(self) -> sqlite3.Connection:
        return sqlite3.connect(self.ruta, timeout=10)

    def listar(self) -> list[dict[str, Any]]:
        with self._conectar() as db:
            filas = db.execute(
                "SELECT canal_id, titulo, handle, uploads, agregado FROM competidores"
                " ORDER BY agregado, canal_id"
            ).fetchall()
        return [
            {"id": f[0], "titulo": f[1], "handle": f[2], "uploads": f[3], "agregado": f[4]}
            for f in filas
        ]

    def guardar(
        self, canal_id: str, titulo: str | None, handle: str | None, uploads: str | None
    ) -> bool:
        """Agrega o actualiza. Devuelve `True` si era nuevo."""
        with self._conectar() as db:
            existia = db.execute(
                "SELECT 1 FROM competidores WHERE canal_id = ?", (canal_id,)
            ).fetchone()
            if existia:
                db.execute(
                    "UPDATE competidores SET titulo = ?, handle = ?, uploads = ?"
                    " WHERE canal_id = ?",
                    (titulo, handle, uploads, canal_id),
                )
            else:
                db.execute(
                    "INSERT INTO competidores (canal_id, titulo, handle, uploads, agregado)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (canal_id, titulo, handle, uploads, datetime.now(UTC).isoformat()),
                )
        return not existia

    def buscar(self, tipo: str, valor: str) -> dict[str, Any] | None:
        for c in self.listar():
            if tipo == "id" and c["id"] == valor:
                return c
            if tipo == "handle" and (c["handle"] or "").lower() == valor.lower():
                return c
        return None

    def borrar(self, canal_id: str) -> bool:
        with self._conectar() as db:
            cur = db.execute("DELETE FROM competidores WHERE canal_id = ?", (canal_id,))
            return cur.rowcount > 0


# --------------------------------------------------------------------------------------------
# Compactar (para la caché: texto crudo) y presentar (texto ajeno envuelto)


def _compactar_canal(item: dict[str, Any]) -> dict[str, Any]:
    sn = item.get("snippet", {})
    st = item.get("statistics", {})
    cd = item.get("contentDetails", {})
    canal_id = item["id"]
    uploads = (cd.get("relatedPlaylists") or {}).get("uploads") or f"UU{canal_id[2:]}"
    return {
        "id": canal_id,
        "titulo": sn.get("title"),
        "handle": sn.get("customUrl"),
        "descripcion": sn.get("description"),
        "creado": sn.get("publishedAt"),
        "pais": sn.get("country"),
        "suscriptores": None
        if st.get("hiddenSubscriberCount")
        else _entero(st.get("subscriberCount")),
        "vistas": _entero(st.get("viewCount")),
        "videos": _entero(st.get("videoCount")),
        "uploads": uploads,
    }


def _presentar_canal(c: dict[str, Any], con_descripcion: bool = False) -> dict[str, Any]:
    fuente = f"canal {c['id']}"
    datos: dict[str, Any] = {
        "id": c["id"],
        "url": f"https://www.youtube.com/channel/{c['id']}",
        "titulo": no_confiable(c.get("titulo"), f"{fuente} (nombre)", 200),
        "handle": limpiar(c["handle"], 100) if c.get("handle") else None,
        "creado": c.get("creado"),
        "pais": c.get("pais"),
        "suscriptores": c.get("suscriptores"),
        "vistas": c.get("vistas"),
        "videos": c.get("videos"),
    }
    if c.get("vistas") is not None and c.get("videos"):
        datos["vistas_por_video"] = round(c["vistas"] / c["videos"], 1)
    if c.get("suscriptores") is None:
        datos["nota_suscriptores"] = "El canal oculta su cantidad de suscriptores."
    if con_descripcion and c.get("descripcion"):
        datos["descripcion"] = no_confiable(
            c["descripcion"], f"{fuente} (descripción)", LARGO_DESCRIPCION
        )
    return datos


def _compactar_video(item: dict[str, Any]) -> dict[str, Any]:
    sn = item.get("snippet", {})
    st = item.get("statistics", {})
    cd = item.get("contentDetails", {})
    return {
        "id": item["id"],
        "titulo": sn.get("title"),
        "canal": sn.get("channelTitle"),
        "canal_id": sn.get("channelId"),
        "publicado": sn.get("publishedAt"),
        "categoria": sn.get("categoryId"),
        "vistas": _entero(st.get("viewCount")),
        "likes": _entero(st.get("likeCount")),
        "comentarios": _entero(st.get("commentCount")),
        "duracion_s": duracion_segundos(cd.get("duration")),
    }


def _presentar_video(v: dict[str, Any], con_canal: bool = True) -> dict[str, Any]:
    fuente = f"video {v['id']}"
    datos: dict[str, Any] = {
        "id": v["id"],
        "url": f"https://www.youtube.com/watch?v={v['id']}",
        "titulo": no_confiable(v.get("titulo"), f"{fuente} (título)", 200),
    }
    if con_canal:
        datos["canal"] = no_confiable(v.get("canal"), f"{fuente} (canal)", 200)
        datos["canal_id"] = v.get("canal_id")
    datos.update(
        publicado=v.get("publicado"),
        vistas=v.get("vistas"),
        likes=v.get("likes"),
        comentarios=v.get("comentarios"),
        duracion_s=v.get("duracion_s"),
    )
    return datos


def _formato_ok(v: dict[str, Any], formato: str) -> bool:
    if formato == "todos":
        return True
    dur = v.get("duracion_s")
    if dur is None:
        return False
    corto = 0 < dur <= SEGUNDOS_CORTO
    return corto if formato == "cortos" else not corto


# --------------------------------------------------------------------------------------------
# Registro


def register(mcp: Any, ctx: Any, limitador: Any = None) -> None:
    lectura = ctx.client.lectura
    competidores = Competidores(ctx.config.ruta_cache)
    limitador = limitador or Limitador(INTERVALO_SUGERENCIAS)

    def _ahora() -> datetime:
        # el mismo reloj que el contador de cuota (así los tests lo controlan)
        return ctx.quota.reloj()

    def _cuota(antes: int) -> dict[str, Any]:
        estado = ctx.quota.estado()
        return {
            "unidades_gastadas": max(estado.usadas - antes, 0),
            "usadas_hoy": estado.usadas,
            "restantes_hoy": estado.restantes,
            "porcentaje_usado": estado.porcentaje,
        }

    def _con_cuota(datos: dict[str, Any], antes: int) -> dict[str, Any]:
        datos["cuota"] = _cuota(antes)
        estado = ctx.quota.estado()
        if estado.aviso and estado.mensaje:
            datos["aviso_cuota"] = estado.mensaje
        return datos

    async def _canal(texto: str) -> dict[str, Any]:
        """Resuelve y trae un canal (channels.list, 1 unidad; caché 6 h)."""
        tipo, valor = interpretar_canal(texto)
        clave = ["canal", tipo, valor.lower() if tipo != "id" else valor]

        async def traer() -> dict[str, Any]:
            param = {"id": "id", "handle": "forHandle", "usuario": "forUsername"}[tipo]
            datos = await lectura.data(
                "channels.list",
                params={"part": "snippet,statistics,contentDetails", param: valor},
            )
            items = datos.get("items") or []
            if not items:
                raise ErrorDeInvestigacion(f"No encontré el canal «{limpiar(valor, 100)}».")
            return _compactar_canal(items[0])

        canal = await ctx.cache.obtener_o_calcular("competidores", clave, traer)
        # que la próxima búsqueda por ID también salga de la caché
        ctx.cache.guardar("competidores", ["canal", "id", canal["id"]], canal)
        return canal

    async def _videos_de(canal: dict[str, Any], n: int) -> list[dict[str, Any]]:
        """Últimos `n` videos por la playlist de subidas (nunca search.list)."""

        async def traer() -> list[dict[str, Any]]:
            ids: list[str] = []
            pagina: str | None = None
            while len(ids) < n:
                datos = await lectura.data(
                    "playlistItems.list",
                    params={
                        "part": "contentDetails",
                        "playlistId": canal["uploads"],
                        "maxResults": min(50, n - len(ids)),
                        "pageToken": pagina,
                    },
                )
                for it in datos.get("items") or []:
                    vid = (it.get("contentDetails") or {}).get("videoId")
                    if vid and vid not in ids:
                        ids.append(vid)
                pagina = datos.get("nextPageToken")
                if not pagina:
                    break
            ids = ids[:n]
            por_id: dict[str, dict[str, Any]] = {}
            for lote in _lotes(ids):
                datos = await lectura.data(
                    "videos.list",
                    params={
                        "part": "snippet,statistics,contentDetails",
                        "id": ",".join(lote),
                        "maxResults": 50,
                    },
                )
                for item in datos.get("items") or []:
                    por_id[item["id"]] = _compactar_video(item)
            return [por_id[i] for i in ids if i in por_id]

        return await ctx.cache.obtener_o_calcular("competidores", ["videos", canal["id"], n], traer)

    # ---------------------------------------------------------------------------------------
    # Búsqueda

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Buscar en YouTube (100 unidades)", read_only_hint=True, open_world_hint=True
        ),
    )
    @herramienta_segura
    async def youtube_search(
        q: str,
        region: str | None = None,
        idioma: str | None = None,
        orden: str = "relevancia",
        tipo: str = "video",
        max_resultados: int = 25,
        refrescar: bool = False,
    ) -> dict[str, Any]:
        """Busca en YouTube (search.list) y completa los resultados con estadísticas.

        CARO: cuesta 100 unidades de cuota (de 10 000 diarias) + 1 por enriquecer videos y 1 por
        enriquecer canales. El resultado se guarda 24 h: repetir la misma búsqueda no gasta.
        region: código de país (AR, MX, ES…). idioma: relevanceLanguage (es, en, pt…).
        orden: relevancia | fecha | vistas | calificacion | titulo | cantidad_de_videos.
        tipo: video | canal | playlist. max_resultados: 1 a 50. refrescar=true ignora la caché.
        Para videos de un canal concreto usá youtube_competitor_videos (mucho más barato)."""
        consulta = (q or "").strip()
        if not consulta:
            raise ErrorDeInvestigacion("La búsqueda está vacía.")
        orden_api = ORDENES.get(_sin_acentos(orden).replace(" ", "_"))
        if orden_api is None:
            raise ErrorDeInvestigacion(
                f"orden «{limpiar(orden, 50)}» no válido: relevancia, fecha, vistas, "
                "calificacion, titulo o cantidad_de_videos."
            )
        tipo_api = TIPOS.get(_sin_acentos(tipo))
        if tipo_api is None:
            raise ErrorDeInvestigacion("tipo tiene que ser video, canal o playlist.")
        if not 1 <= max_resultados <= 50:
            raise ErrorDeInvestigacion("max_resultados tiene que estar entre 1 y 50.")
        region_api = region.strip().upper() if region else None
        idioma_api = idioma.strip() if idioma else None
        clave = [consulta, region_api, idioma_api, orden_api, tipo_api, max_resultados]
        antes = ctx.quota.usadas()

        resultados = None if refrescar else ctx.cache.obtener("busqueda", clave)
        desde_cache = resultados is not None
        if resultados is None:
            necesarias = costo("search.list") + 2
            if not ctx.quota.alcanza(necesarias):
                raise ErrorDeInvestigacion(
                    f"La búsqueda cuesta {costo('search.list')} unidades (más hasta 2 para "
                    f"estadísticas) y hoy quedan {ctx.quota.restantes()}. No se buscó nada."
                )
            datos = await lectura.data(
                "search.list",
                params={
                    "part": "snippet",
                    "q": consulta,
                    "type": tipo_api,
                    "order": orden_api,
                    "regionCode": region_api,
                    "relevanceLanguage": idioma_api,
                    "maxResults": max_resultados,
                },
            )
            resultados = []
            for item in datos.get("items") or []:
                ident = item.get("id") or {}
                sn = item.get("snippet") or {}
                kind = ident.get("kind", "")
                if kind.endswith("#video"):
                    r_tipo, r_id = "video", ident.get("videoId")
                elif kind.endswith("#channel"):
                    r_tipo, r_id = "canal", ident.get("channelId")
                elif kind.endswith("#playlist"):
                    r_tipo, r_id = "playlist", ident.get("playlistId")
                else:
                    continue
                if not r_id:
                    continue
                resultados.append(
                    {
                        "tipo": r_tipo,
                        "id": r_id,
                        "titulo": sn.get("title"),
                        "descripcion": sn.get("description"),
                        "canal": sn.get("channelTitle"),
                        "canal_id": sn.get("channelId"),
                        "publicado": sn.get("publishedAt"),
                    }
                )
            videos = [r["id"] for r in resultados if r["tipo"] == "video"]
            if videos:
                stats = await lectura.data(
                    "videos.list",
                    params={"part": "statistics,contentDetails", "id": ",".join(videos)},
                )
                por_id = {i["id"]: _compactar_video(i) for i in stats.get("items") or []}
                for r in resultados:
                    if r["tipo"] == "video" and r["id"] in por_id:
                        v = por_id[r["id"]]
                        for k in ("vistas", "likes", "comentarios", "duracion_s"):
                            r[k] = v[k]
            canales = [r["id"] for r in resultados if r["tipo"] == "canal"]
            if canales:
                stats = await lectura.data(
                    "channels.list", params={"part": "statistics", "id": ",".join(canales)}
                )
                por_id = {i["id"]: _compactar_canal(i) for i in stats.get("items") or []}
                for r in resultados:
                    if r["tipo"] == "canal" and r["id"] in por_id:
                        c = por_id[r["id"]]
                        for k in ("suscriptores", "vistas", "videos"):
                            r[k] = c[k]
            ctx.cache.guardar("busqueda", clave, resultados)

        urls = {
            "video": "https://www.youtube.com/watch?v={}",
            "canal": "https://www.youtube.com/channel/{}",
            "playlist": "https://www.youtube.com/playlist?list={}",
        }
        presentados = []
        for r in resultados:
            fuente = f"resultado de búsqueda {r['id']}"
            p = {
                "tipo": r["tipo"],
                "id": r["id"],
                "url": urls[r["tipo"]].format(r["id"]),
                "titulo": no_confiable(r.get("titulo"), f"{fuente} (título)", 200),
                "descripcion": no_confiable(
                    r.get("descripcion"), f"{fuente} (descripción)", LARGO_DESCRIPCION
                ),
                "canal": no_confiable(r.get("canal"), f"{fuente} (canal)", 200),
                "canal_id": r.get("canal_id"),
                "publicado": r.get("publicado"),
            }
            for k in ("vistas", "likes", "comentarios", "duracion_s", "suscriptores", "videos"):
                if k in r:
                    p[k] = r[k]
            presentados.append(p)
        return _con_cuota(
            {
                "consulta": {
                    "q": consulta,
                    "region": region_api,
                    "idioma": idioma_api,
                    "orden": orden_api,
                    "tipo": tipo_api,
                    "max_resultados": max_resultados,
                },
                "desde_cache": desde_cache,
                "costo_estimado": 0 if desde_cache else costo("search.list") + 2,
                "resultados": presentados,
            },
            antes,
        )

    # ---------------------------------------------------------------------------------------
    # Competidores

    @mcp.tool(annotations=ToolAnnotations(title="Lista de competidores", read_only_hint=True))
    @herramienta_segura
    def youtube_competitors_list() -> dict[str, Any]:
        """Canales guardados como competidores (lista local en SQLite). No consume cuota."""
        antes = ctx.quota.usadas()
        lista = [
            {
                "id": c["id"],
                "url": f"https://www.youtube.com/channel/{c['id']}",
                "titulo": no_confiable(c["titulo"], f"canal {c['id']} (nombre)", 200),
                "handle": limpiar(c["handle"], 100) if c["handle"] else None,
                "agregado": c["agregado"],
            }
            for c in competidores.listar()
        ]
        return _con_cuota({"competidores": lista, "total": len(lista)}, antes)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Agregar competidor",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    @herramienta_segura
    async def youtube_competitors_add(canal: str) -> dict[str, Any]:
        """Agrega un canal a la lista local de competidores. Acepta ID (UC…), @handle o URL
        (youtube.com/@x, /channel/UC…, /user/x). Lo resuelve con channels.list (1 unidad).
        Solo guarda en la base local: no toca nada en YouTube."""
        antes = ctx.quota.usadas()
        datos = await _canal(canal)
        nuevo = competidores.guardar(
            datos["id"], datos.get("titulo"), datos.get("handle"), datos.get("uploads")
        )
        return _con_cuota(
            {
                "agregado": nuevo,
                "mensaje": "Agregado a la lista."
                if nuevo
                else "Ya estaba en la lista; lo actualicé.",
                "canal": _presentar_canal(datos),
            },
            antes,
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Quitar competidor", read_only_hint=False, destructive_hint=True
        ),
    )
    @herramienta_segura
    def youtube_competitors_remove(canal: str) -> dict[str, Any]:
        """Quita un canal de la lista local de competidores (por ID, @handle o URL). No consume
        cuota ni toca nada en YouTube."""
        tipo, valor = interpretar_canal(canal)
        encontrado = competidores.buscar(tipo, valor)
        if encontrado is None:
            actuales = ", ".join(c["handle"] or c["id"] for c in competidores.listar()) or "vacía"
            raise ErrorDeInvestigacion(
                f"«{limpiar(valor, 100)}» no está en la lista de competidores (lista: {actuales})."
            )
        competidores.borrar(encontrado["id"])
        return {"quitado": encontrado["id"], "quedan": len(competidores.listar())}

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Estadísticas de un competidor", read_only_hint=True, open_world_hint=True
        ),
    )
    @herramienta_segura
    async def youtube_competitor_stats(canal: str) -> dict[str, Any]:
        """Estadísticas públicas de un canal (suscriptores, vistas, cantidad de videos, vistas por
        video). Acepta ID, @handle o URL; no hace falta que esté en la lista. channels.list:
        1 unidad, caché 6 h."""
        antes = ctx.quota.usadas()
        datos = await _canal(canal)
        return _con_cuota(
            {
                "canal": _presentar_canal(datos, con_descripcion=True),
                "en_lista": competidores.buscar("id", datos["id"]) is not None,
            },
            antes,
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Últimos videos de un competidor", read_only_hint=True, open_world_hint=True
        ),
    )
    @herramienta_segura
    async def youtube_competitor_videos(canal: str, n: int = 25) -> dict[str, Any]:
        """Últimos n videos (1 a 200) de un canal, con vistas, likes, comentarios y duración, y la
        relación de cada uno con la mediana de vistas de esos n. Usa la playlist de subidas, no
        search.list: cuesta 1 unidad (canal) + 2 por cada 50 videos. Caché 6 h."""
        if not 1 <= n <= MAX_VIDEOS_COMPETIDOR:
            raise ErrorDeInvestigacion(f"n tiene que estar entre 1 y {MAX_VIDEOS_COMPETIDOR}.")
        antes = ctx.quota.usadas()
        datos = await _canal(canal)
        videos = await _videos_de(datos, n)
        vistas = [v["vistas"] for v in videos if v.get("vistas") is not None]
        mediana = statistics.median(vistas) if vistas else None
        presentados = []
        for v in videos:
            p = _presentar_video(v, con_canal=False)
            p["vs_mediana"] = (
                round(v["vistas"] / mediana, 2) if mediana and v.get("vistas") is not None else None
            )
            presentados.append(p)
        return _con_cuota(
            {
                "canal": _presentar_canal(datos),
                "mediana_vistas": mediana,
                "videos": presentados,
            },
            antes,
        )

    # ---------------------------------------------------------------------------------------
    # Outliers

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Outliers de la competencia", read_only_hint=True, open_world_hint=True
        ),
    )
    @herramienta_segura
    async def youtube_outliers(
        periodo: str = "30d",
        umbral: float = 3.0,
        videos_por_canal: int = 50,
        formato: Literal["todos", "largos", "cortos"] = "todos",
    ) -> dict[str, Any]:
        """Videos de la lista de competidores publicados en el período (7d, 30d, 90d, semana,
        mes…) con vistas muy por encima de la mediana de su canal. Un video es outlier si sus
        vistas son al menos `umbral` veces la mediana de los últimos `videos_por_canal` videos del
        canal (1 a 200). formato: todos | largos | cortos (cortos = hasta 3 min, aproximado).
        Costo: por canal, 1 unidad + 2 por cada 50 videos (playlist de subidas, nunca
        search.list); caché 6 h."""
        dias = dias_de_periodo(periodo)
        if umbral <= 0:
            raise ErrorDeInvestigacion("umbral tiene que ser mayor que 0.")
        if not 3 <= videos_por_canal <= MAX_VIDEOS_COMPETIDOR:
            raise ErrorDeInvestigacion(
                f"videos_por_canal tiene que estar entre 3 y {MAX_VIDEOS_COMPETIDOR}."
            )
        ahora = _ahora()
        desde = ahora - timedelta(days=dias)
        metodo = (
            f"Para cada competidor se toman sus últimos {videos_por_canal} videos (playlist de "
            f"subidas{'' if formato == 'todos' else f', solo {formato}'}) y se calcula la mediana "
            f"de vistas. De esos, los publicados en los últimos {dias} días cuyas vistas son al "
            f"menos {umbral:g}× la mediana se marcan como outliers. vistas_sobre_mediana = "
            "vistas / mediana del canal; vistas_por_dia = vistas / días desde la publicación "
            "(mínimo 1). Los videos muy nuevos todavía no juntaron vistas, así que la relación "
            "los subestima: mirá también vistas_por_dia. Se ordena por vistas_sobre_mediana."
        )
        if formato == "todos":
            metodo += (
                " Shorts y videos largos se mezclan; usá formato=largos o cortos para separarlos."
            )
        antes = ctx.quota.usadas()
        lista = competidores.listar()
        if not lista:
            return _con_cuota(
                {
                    "periodo": {"dias": dias, "desde": desde.isoformat()},
                    "metodo": metodo,
                    "outliers": [],
                    "canales": [],
                    "errores": [],
                    "mensaje": "La lista de competidores está vacía: agregá canales con "
                    "youtube_competitors_add.",
                },
                antes,
            )
        outliers: list[dict[str, Any]] = []
        canales: list[dict[str, Any]] = []
        errores: list[dict[str, Any]] = []
        for comp in lista:
            try:
                canal = await _canal(comp["id"])
                videos = await _videos_de(canal, videos_por_canal)
            except ErrorYouTubeStudio as exc:
                errores.append({"canal": comp["id"], "error": str(exc)})
                continue
            filtrados = [
                v for v in videos if v.get("vistas") is not None and _formato_ok(v, formato)
            ]
            resumen: dict[str, Any] = {
                "id": canal["id"],
                "titulo": no_confiable(canal.get("titulo"), f"canal {canal['id']} (nombre)", 200),
                "videos_considerados": len(filtrados),
                "mediana_vistas": None,
                "videos_en_periodo": 0,
                "outliers": 0,
            }
            canales.append(resumen)
            if len(filtrados) < 3:
                resumen["nota"] = "Menos de 3 videos con vistas: no alcanza para una mediana."
                continue
            mediana = statistics.median(v["vistas"] for v in filtrados)
            resumen["mediana_vistas"] = mediana
            for v in filtrados:
                publicado = _fecha(v.get("publicado"))
                if publicado is None or publicado < desde:
                    continue
                resumen["videos_en_periodo"] += 1
                dias_pub = max((ahora - publicado).total_seconds() / 86400, 1.0)
                relacion = v["vistas"] / mediana if mediana > 0 else float("inf")
                if relacion < umbral:
                    continue
                resumen["outliers"] += 1
                p = _presentar_video(v)
                p["canal_id"] = canal["id"]
                p["mediana_canal"] = mediana
                p["vistas_sobre_mediana"] = round(relacion, 2) if mediana > 0 else None
                p["vistas_por_dia"] = round(v["vistas"] / dias_pub, 1)
                p["dias_desde_publicacion"] = round(dias_pub, 1)
                outliers.append(p)
        outliers.sort(key=lambda o: o["vistas_sobre_mediana"] or float("inf"), reverse=True)
        return _con_cuota(
            {
                "periodo": {"dias": dias, "desde": desde.isoformat()},
                "umbral": umbral,
                "formato": formato,
                "metodo": metodo,
                "outliers": outliers,
                "canales": canales,
                "errores": errores,
            },
            antes,
        )

    # ---------------------------------------------------------------------------------------
    # Tendencias

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Tendencias (más populares)", read_only_hint=True, open_world_hint=True
        ),
    )
    @herramienta_segura
    async def youtube_trending(
        region: str = "AR", categoria: str | None = None, max_resultados: int = 25
    ) -> dict[str, Any]:
        """Videos más populares de un país (videos.list chart=mostPopular): 1 unidad, caché 6 h.
        categoria: ID numérico (10, 20, 27…) o nombre (música, gaming, educación, deportes,
        noticias, comedia, entretenimiento, ciencia…). max_resultados: 1 a 50. Algunas
        categorías no tienen ranking en todos los países: en ese caso YouTube devuelve error."""
        if not 1 <= max_resultados <= 50:
            raise ErrorDeInvestigacion("max_resultados tiene que estar entre 1 y 50.")
        region_api = region.strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", region_api):
            raise ErrorDeInvestigacion(
                "region tiene que ser un código de país de 2 letras (AR, MX…)."
            )
        categoria_id: str | None = None
        if categoria:
            texto = _sin_acentos(categoria)
            categoria_id = texto if texto.isdigit() else CATEGORIAS.get(texto)
            if categoria_id is None:
                raise ErrorDeInvestigacion(
                    f"Categoría «{limpiar(categoria, 50)}» desconocida. Usá un ID numérico o uno "
                    f"de: {', '.join(sorted(CATEGORIAS))}."
                )
        antes = ctx.quota.usadas()

        async def traer() -> list[dict[str, Any]]:
            datos = await lectura.data(
                "videos.list",
                params={
                    "part": "snippet,statistics,contentDetails",
                    "chart": "mostPopular",
                    "regionCode": region_api,
                    "videoCategoryId": categoria_id,
                    "maxResults": max_resultados,
                },
            )
            return [_compactar_video(i) for i in datos.get("items") or []]

        videos = await ctx.cache.obtener_o_calcular(
            "tendencias", [region_api, categoria_id, max_resultados], traer
        )
        return _con_cuota(
            {
                "region": region_api,
                "categoria_id": categoria_id,
                "videos": [_presentar_video(v) for v in videos],
            },
            antes,
        )

    # ---------------------------------------------------------------------------------------
    # Autocompletado

    async def _sugerencias(
        q: str, idioma: str | None, region: str | None
    ) -> tuple[list[str], bool]:
        """Devuelve (sugerencias, se_pidio_a_la_red)."""
        clave = [q.lower(), idioma, region]
        guardado = ctx.cache.obtener("sugerencias", clave)
        if guardado is not None:
            return guardado, False
        await limitador.esperar()
        try:
            resp = await ctx.http.get(
                SUGERENCIAS_URL,
                params={
                    k: v
                    for k, v in {
                        "client": "youtube",
                        "ds": "yt",
                        "q": q,
                        "hl": idioma,
                        "gl": region,
                    }.items()
                    if v
                },
                timeout=10,
            )
        except httpx.HTTPError as exc:
            raise ErrorDeSugerencias(
                f"El autocompletado de YouTube (no oficial) no respondió ({type(exc).__name__}). "
                "Probá más tarde; las demás herramientas siguen funcionando."
            ) from exc
        if not resp.is_success:
            raise ErrorDeSugerencias(
                f"El autocompletado de YouTube (no oficial) devolvió HTTP {resp.status_code}. "
                "Puede ser un límite temporal; probá más tarde. Las demás herramientas siguen "
                "funcionando."
            )
        try:
            sugerencias = parsear_sugerencias(resp.text)
        except ValueError as exc:
            raise ErrorDeSugerencias(
                "El autocompletado de YouTube (no oficial) respondió en un formato que no "
                "reconozco (quizás cambió o pidió un captcha). Las demás herramientas siguen "
                "funcionando."
            ) from exc
        ctx.cache.guardar("sugerencias", clave, sugerencias)
        return sugerencias, True

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Sugerencias de palabras clave (no oficial)",
            read_only_hint=True,
            open_world_hint=True,
        ),
    )
    @herramienta_segura
    async def youtube_keyword_suggestions(
        semilla: str,
        idioma: str | None = "es",
        region: str | None = None,
        expandir: bool = False,
    ) -> dict[str, Any]:
        """Sugerencias del autocompletado de YouTube para una semilla. APROXIMADO / NO OFICIAL:
        no es una API documentada y no trae volumen de búsqueda. No consume cuota de la Data API;
        caché 7 días y como mucho 1 pedido por segundo. idioma: hl (es, en, pt…); region: gl
        (AR, MX…). expandir=true agrega «semilla a» … «semilla z»: son 27 pedidos (~30 s), usalo
        solo si el usuario lo pide."""
        q = " ".join((semilla or "").split())
        if not q:
            raise ErrorDeInvestigacion("La semilla está vacía.")
        idioma_api = idioma.strip() if idioma else None
        region_api = region.strip().upper() if region else None
        antes = ctx.quota.usadas()
        consultas = [q] + ([f"{q} {letra}" for letra in LETRAS_EXPANSION] if expandir else [])
        vistas: set[str] = set()
        todas: list[str] = []
        por_consulta: dict[str, int] = {}
        errores: list[dict[str, str]] = []
        pedidos = 0
        for i, consulta in enumerate(consultas):
            try:
                sugerencias, pedido = await _sugerencias(consulta, idioma_api, region_api)
            except ErrorDeSugerencias as exc:
                if i == 0:
                    raise
                pedidos += 1
                errores.append({"consulta": consulta, "error": str(exc)})
                continue
            pedidos += int(pedido)
            por_consulta[consulta] = len(sugerencias)
            for s in sugerencias:
                if s.lower() not in vistas:
                    vistas.add(s.lower())
                    todas.append(s)
        datos: dict[str, Any] = {
            "semilla": q,
            "idioma": idioma_api,
            "region": region_api,
            "aproximado": True,
            "nota": NOTA_SUGERENCIAS,
            "sugerencias": _lista_no_confiable(todas, "autocompletado de YouTube"),
            "total": len(todas),
            "pedidos": pedidos,
        }
        if expandir:
            datos["por_consulta"] = por_consulta
        if errores:
            datos["errores"] = errores
        return _con_cuota(datos, antes)
