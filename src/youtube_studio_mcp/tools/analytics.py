"""Línea A: análisis del canal (solo lectura).

Herramientas:
- Datos del canal y de los videos (Data API, 1 unidad por llamada): `youtube_channel_overview`,
  `youtube_list_videos`, `youtube_get_video`.
- Analytics (no consume cuota de la Data API): `youtube_channel_analytics`,
  `youtube_video_analytics`, `youtube_retention`, `youtube_top_videos`, `youtube_channel_trends`.
- `youtube_analytics_dump`: el mismo JSON que escribe `youtube/datos/bajar_analytics.py`, para
  que `armar_informe.py` siga funcionando sin cambios.
- `youtube_audit`: las reglas de `yt.py audit` según `[estandar]` de config.toml.

Caché: analytics de días cerrados sin vencimiento; si el rango toca los últimos días (que YouTube
todavía corrige), 1 hora. Canal 1 h, playlist de subidas 1 día, videos 15 min.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp.types import ToolAnnotations

from ..cache import HORA
from ..errores import ErrorYouTubeStudio, herramienta_segura
from ..quota import ZONA_CUOTA, costo
from ..untrusted import no_confiable

# --------------------------------------------------------------------------------------------
# Constantes

# Días que YouTube sigue corrigiendo: un rango que termina dentro de esta ventana no se guarda
# como "cerrado" (sin vencimiento) sino con el TTL de 1 h.
DIAS_SIN_CERRAR = 3

# Corte entre Short y video largo cuando solo se tiene la duración (igual que armar_informe.py).
SEGUNDOS_SHORT = 180

DIMENSIONES: dict[str, str] = {
    "dia": "day",
    "fuente_trafico": "insightTrafficSourceType",
    "detalle_trafico": "insightTrafficSourceDetail",
    "pais": "country",
    "ciudad": "city",
    "edad": "ageGroup",
    "genero": "gender",
    "dispositivo": "deviceType",
    "sistema_operativo": "operatingSystem",
    "ubicacion_reproduccion": "insightPlaybackLocationType",
    "suscripto": "subscribedStatus",
    "tipo_contenido": "creatorContentType",
    "video": "video",
}

METRICAS_BASE = [
    "views",
    "estimatedMinutesWatched",
    "averageViewDuration",
    "averageViewPercentage",
    "subscribersGained",
    "subscribersLost",
    "likes",
    "dislikes",
    "comments",
    "shares",
]
METRICAS_INGRESOS = [
    "estimatedRevenue",
    "estimatedAdRevenue",
    "estimatedRedPartnerRevenue",
    "grossRevenue",
    "cpm",
    "playbackBasedCpm",
    "adImpressions",
    "monetizedPlaybacks",
]
METRICAS_OTRAS = [
    "viewerPercentage",
    "cardClickRate",
    "cardTeaserClickRate",
    "cardClicks",
    "cardImpressions",
    "videosAddedToPlaylists",
    "videosRemovedFromPlaylists",
    "playlistStarts",
]
METRICAS = set(METRICAS_BASE) | set(METRICAS_INGRESOS) | set(METRICAS_OTRAS)

_DEMOGRAFICAS = {"ageGroup", "gender"}
# Confirmado contra la API real (2026-12-14): en los reportes demográficos solo ageGroup y
# gender pueden ser dimensiones; país y suscripto son filtros, no dimensiones.
_ACOMPANAN_DEMOGRAFICAS = {"ageGroup", "gender"}
_DIMS_CON_INGRESOS = {"day", "country", "video", "creatorContentType"}
_GENERAL = ["views", "estimatedMinutesWatched", "averageViewDuration", "subscribersGained"]
_VISTAS_Y_MINUTOS = ["views", "estimatedMinutesWatched"]
_SIN_DISLIKES = [m for m in METRICAS_BASE if m != "dislikes"]

# Métricas por las que se puede ordenar el ranking de videos.
METRICAS_TOP = {
    "views",
    "estimatedMinutesWatched",
    "subscribersGained",
    "likes",
    "comments",
    "shares",
    "estimatedRevenue",
}

# Consultas de bajar_analytics.py, en el mismo orden y con los mismos parámetros.
_BASE_DUMP = ",".join(METRICAS_BASE)
_INGRESOS_DUMP = ",".join(METRICAS_INGRESOS)
CONSULTAS_DUMP: list[tuple[str, dict[str, Any]]] = [
    ("totales", {"metrics": _BASE_DUMP}),
    ("diario", {"metrics": _BASE_DUMP, "dimensions": "day", "sort": "day"}),
    ("ingresos_diario", {"metrics": _INGRESOS_DUMP, "dimensions": "day", "sort": "day"}),
    ("ingresos_totales", {"metrics": _INGRESOS_DUMP}),
    (
        "por_video",
        {
            "metrics": _BASE_DUMP + ",cardClickRate,cardTeaserClickRate,videosAddedToPlaylists",
            "dimensions": "video",
            "sort": "-views",
            "maxResults": 200,
        },
    ),
    (
        "por_video_ingresos",
        {
            "metrics": "estimatedRevenue,cpm,playbackBasedCpm,monetizedPlaybacks",
            "dimensions": "video",
            "sort": "-estimatedRevenue",
            "maxResults": 200,
        },
    ),
    (
        "trafico",
        {
            "metrics": "views,estimatedMinutesWatched",
            "dimensions": "insightTrafficSourceType",
            "sort": "-views",
        },
    ),
    *[
        (
            f"trafico_detalle_{nombre}",
            {
                "metrics": "views",
                "dimensions": "insightTrafficSourceDetail",
                "filters": f"insightTrafficSourceType=={fuente}",
                "sort": "-views",
                "maxResults": 25,
            },
        )
        for nombre, fuente in (
            ("busqueda", "YT_SEARCH"),
            ("sugeridos", "RELATED_VIDEO"),
            ("externo", "EXT_URL"),
        )
    ],
    (
        "pais",
        {
            "metrics": "views,estimatedMinutesWatched,averageViewDuration,subscribersGained",
            "dimensions": "country",
            "sort": "-views",
            "maxResults": 50,
        },
    ),
    ("edad_genero", {"metrics": "viewerPercentage", "dimensions": "ageGroup,gender"}),
    (
        "dispositivo",
        {"metrics": "views,estimatedMinutesWatched", "dimensions": "deviceType", "sort": "-views"},
    ),
    ("sistema_operativo", {"metrics": "views", "dimensions": "operatingSystem", "sort": "-views"}),
    (
        "ubicacion_reproduccion",
        {
            "metrics": "views,estimatedMinutesWatched",
            "dimensions": "insightPlaybackLocationType",
            "sort": "-views",
        },
    ),
    (
        "suscriptos_vs_no",
        {
            "metrics": "views,estimatedMinutesWatched,averageViewDuration",
            "dimensions": "subscribedStatus",
        },
    ),
    (
        "tipo_contenido",
        {
            "metrics": "views,estimatedMinutesWatched,averageViewDuration,subscribersGained",
            "dimensions": "creatorContentType",
        },
    ),
    ("idioma_subtitulos", {"metrics": "views", "dimensions": "youtubeProduct"}),
    (
        "compartido_por_servicio",
        {"metrics": "shares", "dimensions": "sharingService", "sort": "-shares"},
    ),
    (
        "playlists",
        {
            "metrics": "views,estimatedMinutesWatched,playlistStarts",
            "dimensions": "playlist",
            "filters": "isCurated==1",
            "sort": "-views",
        },
    ),
    ("ciudad", {"metrics": "views", "dimensions": "city", "sort": "-views", "maxResults": 25}),
]
INICIO_DUMP = "2026-01-01"  # el START fijo de bajar_analytics.py
CONCURRENCIA_DUMP = 4

# Auditoría (yt.py audit)
CAPITULO = re.compile(r"(?m)^\s*\(?\d{1,2}:\d{2}(?::\d{2})?\)?\s")
NOMBRE_DE_ARCHIVO = re.compile(r"\bYT$")
COSTO_SUBTITULOS_SIN_PEDIR = 200  # más que esto, la auditoría pide aceptar_costo=true
TTL_PISTAS = 6 * HORA


class ErrorDeAnalisis(ErrorYouTubeStudio):
    """Parámetros inválidos o datos que no se pudieron obtener."""


# --------------------------------------------------------------------------------------------
# Utilidades puras


def segundos_iso(duracion: str | None) -> int:
    """`PT1H2M3S` → 3723. Devuelve 0 si no se puede leer."""
    if not duracion:
        return 0
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duracion)
    if not m:
        return 0
    d, h, mi, s = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _fecha(valor: str, nombre: str) -> date:
    try:
        return date.fromisoformat(valor)
    except ValueError as exc:
        raise ErrorDeAnalisis(
            f"{nombre} tiene que ser una fecha AAAA-MM-DD (vino «{valor}»)."
        ) from exc


def resolver_periodo(
    hoy: date, periodo: str | None = "28d", inicio: str | None = None, fin: str | None = None
) -> tuple[date, date]:
    """Rango [inicio, fin] (ambos incluidos). `inicio`/`fin` explícitos ganan sobre `periodo`.

    `periodo` es `Nd` (los últimos N días terminando hoy) o `todo` (desde 2005-02-14).
    """
    f = _fecha(fin, "fin") if fin else hoy
    if inicio:
        i = _fecha(inicio, "inicio")
    else:
        p = (periodo or "28d").strip().lower()
        if p == "todo":
            i = date(2005, 2, 14)
        else:
            m = re.fullmatch(r"(\d{1,4})d", p)
            if not m or not 1 <= int(m.group(1)) <= 3650:
                raise ErrorDeAnalisis(
                    f"periodo «{periodo}» no válido: usá «7d», «28d», «90d», «365d» (cualquier "
                    "número de días hasta 3650) o «todo», o pasá inicio y fin."
                )
            i = f - timedelta(days=int(m.group(1)) - 1)
    if i > f:
        raise ErrorDeAnalisis(f"el inicio ({i}) es posterior al fin ({f}).")
    return i, f


def normalizar_dimension(nombre: str) -> str:
    n = nombre.strip()
    if n in DIMENSIONES:
        return DIMENSIONES[n]
    if n in DIMENSIONES.values():
        return n
    raise ErrorDeAnalisis(
        f"dimensión «{nombre}» desconocida. Opciones: {', '.join(DIMENSIONES)} "
        "(o su nombre en la API, ej. insightTrafficSourceType)."
    )


def metricas_por_defecto(dims: list[str]) -> list[str]:
    s = set(dims)
    if s & _DEMOGRAFICAS:
        return ["viewerPercentage"]
    if s & {"insightTrafficSourceDetail", "city", "operatingSystem"}:
        return ["views"]
    if s & {"insightTrafficSourceType", "deviceType", "insightPlaybackLocationType"}:
        return list(_VISTAS_Y_MINUTOS)
    if "subscribedStatus" in s:
        return ["views", "estimatedMinutesWatched", "averageViewDuration"]
    if s & {"country", "creatorContentType", "video"}:
        return list(_GENERAL)
    return list(_SIN_DISLIKES)


def armar_consulta(
    *,
    dimensiones: list[str] | None,
    metricas: list[str] | None,
    ingresos_habilitados: bool,
    video_id: str | None = None,
    fuente_trafico: str | None = None,
    max_resultados: int | None = None,
    orden: str | None = None,
) -> dict[str, Any]:
    """Valida y arma los parámetros de `reports.query` (sin ids ni fechas).

    Rechaza con un mensaje claro las combinaciones que la Analytics API no acepta y que se
    pueden detectar antes de mandar el pedido. Las demás las rechaza Google y el error vuelve
    tal cual.
    """
    dims = [normalizar_dimension(d) for d in (dimensiones or [])]
    if len(set(dims)) != len(dims):
        raise ErrorDeAnalisis("hay dimensiones repetidas.")
    mets = [m.strip() for m in (metricas or []) if m.strip()] or metricas_por_defecto(dims)
    desconocidas = [m for m in mets if m not in METRICAS]
    if desconocidas:
        raise ErrorDeAnalisis(
            f"métrica(s) desconocida(s): {', '.join(desconocidas)}. "
            f"Opciones: {', '.join(sorted(METRICAS))}."
        )
    sd, sm = set(dims), set(mets)

    if sm & set(METRICAS_INGRESOS):
        if not ingresos_habilitados:
            raise ErrorDeAnalisis(
                "Las métricas de ingresos necesitan [auth].ingresos = true en config.toml (y "
                "volver a loguearse para sumar el permiso yt-analytics-monetary.readonly)."
            )
        fuera = sd - _DIMS_CON_INGRESOS
        if fuera:
            raise ErrorDeAnalisis(
                "Las métricas de ingresos solo se pueden cruzar con "
                f"{', '.join(sorted(_DIMS_CON_INGRESOS))}; no con {', '.join(sorted(fuera))}."
            )

    if sd & _DEMOGRAFICAS:
        if sm != {"viewerPercentage"}:
            raise ErrorDeAnalisis(
                "Con edad o género la única métrica posible es viewerPercentage (porcentaje "
                "de espectadores logueados); pedí las demás en otra consulta."
            )
        fuera = sd - _ACOMPANAN_DEMOGRAFICAS
        if fuera:
            raise ErrorDeAnalisis(
                "Edad y género solo se combinan entre sí; no con "
                f"{', '.join(sorted(fuera))}. Pedí la otra dimensión en otra consulta."
            )
    elif "viewerPercentage" in sm:
        raise ErrorDeAnalisis("viewerPercentage solo tiene sentido con la dimensión edad o género.")

    if "video" in sd:
        if video_id:
            raise ErrorDeAnalisis("La dimensión video no aplica al análisis de un solo video.")
        if len(dims) > 1:
            raise ErrorDeAnalisis("La dimensión video va sola (es el ranking de videos).")
    if "insightTrafficSourceDetail" in sd:
        if not fuente_trafico:
            raise ErrorDeAnalisis(
                "detalle_trafico necesita fuente_trafico (ej. YT_SEARCH, RELATED_VIDEO, "
                "EXT_URL, PLAYLIST): la API da el detalle de a una fuente por vez."
            )
        if len(dims) > 1:
            raise ErrorDeAnalisis("detalle_trafico va sin otras dimensiones.")

    limite = None
    if "insightTrafficSourceDetail" in sd:
        limite = 25
    elif "video" in sd:
        limite = 200
    elif "city" in sd:
        limite = 250
    if max_resultados is not None and max_resultados < 1:
        raise ErrorDeAnalisis("max_resultados tiene que ser al menos 1.")
    if limite is not None:
        if max_resultados is not None and max_resultados > limite:
            raise ErrorDeAnalisis(
                f"Con esa dimensión la API devuelve como mucho {limite} filas por consulta."
            )
        max_resultados = max_resultados or (25 if limite == 25 else min(limite, 50))
        if not orden:
            orden = f"-{mets[0]}" if mets[0] != "viewerPercentage" else None
    if orden:
        campo = orden.lstrip("-")
        if campo not in sm and campo not in sd:
            raise ErrorDeAnalisis(
                f"No se puede ordenar por «{campo}»: tiene que ser una de las métricas o "
                "dimensiones pedidas."
            )
    elif "day" in sd:
        orden = "day"

    filtros = []
    if video_id:
        filtros.append(f"video=={video_id}")
    if fuente_trafico:
        filtros.append(f"insightTrafficSourceType=={fuente_trafico.strip().upper()}")
    params: dict[str, Any] = {"metrics": ",".join(mets)}
    if dims:
        params["dimensions"] = ",".join(dims)
    if filtros:
        params["filters"] = ";".join(filtros)
    if orden:
        params["sort"] = orden
    if max_resultados is not None:
        params["maxResults"] = max_resultados
    return params


def tabla(respuesta: dict[str, Any]) -> dict[str, Any]:
    """`{cols, rows}`, igual que bajar_analytics.py."""
    return {
        "cols": [h["name"] for h in respuesta.get("columnHeaders", [])],
        "rows": respuesta.get("rows", []),
    }


def resumen_curva(filas: list[list[Any]]) -> dict[str, Any]:
    """Retención en puntos clave y la caída más grande de una curva audienceWatchRatio."""
    if not filas:
        return {}
    puntos = sorted((float(f[0]), float(f[1])) for f in filas)

    def en(x: float) -> float:
        return min(puntos, key=lambda p: abs(p[0] - x))[1]

    caida = None
    for (x0, y0), (x1, y1) in itertools.pairwise(puntos):
        delta = y1 - y0
        if caida is None or delta < caida["cambio"]:
            caida = {"desde": x0, "hasta": x1, "cambio": round(delta, 4)}
    return {
        "inicio": round(puntos[0][1], 4),
        "al_25": round(en(0.25), 4),
        "al_50": round(en(0.5), 4),
        "al_75": round(en(0.75), 4),
        "final": round(puntos[-1][1], 4),
        "mayor_caida": caida,
    }


def _variacion(actual: float, anterior: float) -> float | None:
    if not anterior:
        return None
    return round((actual - anterior) / anterior * 100, 1)


def _int(valor: Any) -> int | None:
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def evaluar_estandar(
    video: dict[str, Any], pistas: list[dict[str, Any]] | None, estandar: Any
) -> list[dict[str, Any]]:
    """Reglas de `yt.py audit`. Devuelve una lista de `{regla, ok, detalle}`.

    `pistas=None` significa que los subtítulos no se verificaron (quedan con `ok: None`).
    """
    sn, st = video.get("snippet", {}), video.get("status", {})
    locs = video.get("localizations") or {}
    idioma = estandar.idioma_principal
    reglas: list[dict[str, Any]] = []

    def regla(nombre: str, ok: bool | None, detalle: str | None = None) -> None:
        reglas.append({"regla": nombre, "ok": ok, "detalle": detalle})

    actual = sn.get("defaultLanguage")
    regla(
        "idioma_por_defecto",
        actual == idioma,
        None if actual == idioma else f"idioma por defecto {actual or 'vacío'}",
    )

    if pistas is None:
        for lang in estandar.subtitulos:
            regla(f"subtitulo:{lang}", None, "sin verificar")
        regla("sin_pista_automatica", None, "sin verificar")
    else:
        subidas = {
            p["snippet"]["language"]
            for p in pistas
            if p["snippet"].get("trackKind", "").lower() == "standard"
        }
        for lang in estandar.subtitulos:
            regla(
                f"subtitulo:{lang}",
                lang in subidas,
                None if lang in subidas else f"falta subtítulo {lang}",
            )
        for lang in sorted(subidas - set(estandar.subtitulos)):
            regla(f"subtitulo_extra:{lang}", False, f"subtítulo fuera del estándar: {lang}")
        asr = any(p["snippet"].get("trackKind", "").lower() == "asr" for p in pistas)
        regla("sin_pista_automatica", not asr, "tiene pista automática" if asr else None)

    n = len(CAPITULO.findall(sn.get("description", "")))
    for lang in estandar.traducciones:
        loc = locs.get(lang)
        if not loc:
            regla(f"traduccion:{lang}", False, f"falta título y descripción {lang}")
            continue
        regla(f"traduccion:{lang}", True)
        es_archivo = bool(NOMBRE_DE_ARCHIVO.search(loc.get("title", "")))
        regla(
            f"titulo_no_es_archivo:{lang}",
            not es_archivo,
            f"título {lang} es un nombre de archivo" if es_archivo else None,
        )
        if estandar.mismos_capitulos:
            m = len(CAPITULO.findall(loc.get("description", "")))
            regla(f"capitulos:{lang}", m == n, None if m == n else f"capítulos {lang}: {m} de {n}")
    permitidas = set(estandar.subtitulos) | set(estandar.traducciones) | {idioma}
    for lang in sorted(set(locs) - permitidas):
        regla(f"localizacion_extra:{lang}", False, f"localización fuera del estándar: {lang}")

    publicas = bool(st.get("publicStatsViewable"))
    regla("stats_publicas", publicas, None if publicas else "stats ocultas")
    return reglas


def validar_ruta_dump(ruta: str, sobrescribir: bool, prohibidas: list[Path]) -> Path:
    """Solo un archivo .json nuevo (o uno existente si `sobrescribir`), en una carpeta que
    exista y fuera de las carpetas prohibidas (secretos)."""
    if not ruta or not ruta.strip():
        raise ErrorDeAnalisis("Falta la ruta del archivo de salida.")
    p = Path(ruta.strip()).expanduser()
    if not p.is_absolute():
        raise ErrorDeAnalisis("La ruta tiene que ser absoluta (o empezar con ~).")
    if p.suffix.lower() != ".json":
        raise ErrorDeAnalisis("Solo escribo archivos .json.")
    if p.is_symlink():
        raise ErrorDeAnalisis(f"{p} es un enlace simbólico: no lo sigo.")
    carpeta = p.parent.resolve()
    if not carpeta.is_dir():
        raise ErrorDeAnalisis(f"La carpeta {carpeta} no existe.")
    destino = carpeta / p.name
    for prohibida in prohibidas:
        if destino.is_relative_to(prohibida.resolve()):
            raise ErrorDeAnalisis(f"No escribo dentro de {prohibida} (secretos).")
    if destino.exists():
        if not destino.is_file():
            raise ErrorDeAnalisis(f"{destino} existe y no es un archivo.")
        if not sobrescribir:
            raise ErrorDeAnalisis(
                f"{destino} ya existe. Elegí otro nombre o pasá sobrescribir=true."
            )
    return destino


# --------------------------------------------------------------------------------------------
# Lógica con acceso a la API


class Analisis:
    def __init__(self, ctx: Any):
        self.ctx = ctx

    # --- reloj

    def _ahora(self) -> datetime:
        return self.ctx.quota.reloj()

    def hoy_analytics(self) -> date:
        """Los días de YouTube Analytics son días del Pacífico."""
        return self._ahora().astimezone(ZONA_CUOTA).date()

    def hoy_local(self) -> date:
        return self._ahora().astimezone(ZoneInfo(self.ctx.config.canal.zona_horaria)).date()

    @property
    def _lectura(self) -> Any:
        return self.ctx.client.lectura

    # --- Data API

    async def _canal(self) -> dict[str, Any]:
        async def pedir() -> dict[str, Any]:
            canal = await self._lectura.mi_canal(parte="id,snippet,statistics,contentDetails")
            if canal is None:
                raise ErrorDeAnalisis("El token de lectura no tiene un canal de YouTube asociado.")
            return canal

        canal = await self.ctx.cache.obtener_o_calcular("canal", "mi_canal_completo", pedir)
        uploads = canal.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
        if uploads:
            self.ctx.cache.guardar("uploads_playlist", "mine", uploads)
        return canal

    async def uploads_playlist(self) -> str:
        guardado = self.ctx.cache.obtener("uploads_playlist", "mine")
        if guardado:
            return guardado
        canal = await self._canal()
        uploads = canal.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
        if not uploads:
            raise ErrorDeAnalisis("El canal no tiene playlist de subidas.")
        return uploads

    async def _pagina_de_ids(
        self, pagina: str | None, max_resultados: int
    ) -> tuple[list[str], str | None, int | None]:
        playlist = await self.uploads_playlist()
        datos = await self._lectura.data(
            "playlistItems.list",
            params={
                "part": "contentDetails",
                "playlistId": playlist,
                "maxResults": max_resultados,
                "pageToken": pagina,
            },
        )
        ids = [i["contentDetails"]["videoId"] for i in datos.get("items", [])]
        total = datos.get("pageInfo", {}).get("totalResults")
        return ids, datos.get("nextPageToken"), total

    async def _videos(self, ids: list[str], partes: str) -> list[dict[str, Any]]:
        """`videos.list` por lotes de 50 (1 unidad por lote), respetando el orden de `ids`."""
        por_id: dict[str, dict[str, Any]] = {}
        for i in range(0, len(ids), 50):
            lote = ids[i : i + 50]
            datos = await self._lectura.data(
                "videos.list", params={"part": partes, "id": ",".join(lote), "maxResults": 50}
            )
            for v in datos.get("items", []):
                por_id[v["id"]] = v
        return [por_id[i] for i in ids if i in por_id]

    async def todos_los_videos(self, partes: str) -> list[dict[str, Any]]:
        ids: list[str] = []
        pagina: str | None = None
        while True:
            lote, pagina, _ = await self._pagina_de_ids(pagina, 50)
            ids += lote
            if not pagina:
                break
        return await self._videos(ids, partes)

    def _resumen_video(self, v: dict[str, Any]) -> dict[str, Any]:
        sn, st = v.get("snippet", {}), v.get("status", {})
        cd, stats = v.get("contentDetails", {}), v.get("statistics", {})
        seg = segundos_iso(cd.get("duration"))
        return {
            "id": v["id"],
            "titulo": sn.get("title"),
            "publicado": sn.get("publishedAt"),
            "privacidad": st.get("privacyStatus"),
            "publish_at": st.get("publishAt"),
            "duracion": cd.get("duration"),
            "duracion_segundos": seg,
            "es_short_probable": 0 < seg <= SEGUNDOS_SHORT,
            "vistas": _int(stats.get("viewCount")),
            "me_gusta": _int(stats.get("likeCount")),
            "comentarios": _int(stats.get("commentCount")),
        }

    async def overview(self) -> dict[str, Any]:
        canal = await self._canal()
        sn, stats = canal.get("snippet", {}), canal.get("statistics", {})
        return {
            "id": canal["id"],
            "titulo": sn.get("title"),
            "url_personalizada": sn.get("customUrl"),
            "creado": sn.get("publishedAt"),
            "pais": sn.get("country"),
            "suscriptores": _int(stats.get("subscriberCount")),
            "suscriptores_ocultos": stats.get("hiddenSubscriberCount"),
            "vistas": _int(stats.get("viewCount")),
            "videos": _int(stats.get("videoCount")),
            "playlist_subidas": canal.get("contentDetails", {})
            .get("relatedPlaylists", {})
            .get("uploads"),
            "coincide_con_config": canal["id"] == self.ctx.config.canal.id,
        }

    async def list_videos(self, pagina: str | None, max_resultados: int) -> dict[str, Any]:
        if not 1 <= max_resultados <= 50:
            raise ErrorDeAnalisis("max_resultados va de 1 a 50 (lo que da la API por página).")

        async def pedir() -> dict[str, Any]:
            ids, siguiente, total = await self._pagina_de_ids(pagina, max_resultados)
            videos = await self._videos(ids, "snippet,statistics,status,contentDetails")
            return {
                "videos": [self._resumen_video(v) for v in videos],
                "siguiente_pagina": siguiente,
                "total": total,
            }

        clave = {"lista": pagina, "max": max_resultados}
        return await self.ctx.cache.obtener_o_calcular("videos", clave, pedir)

    async def video_crudo(self, video_id: str) -> dict[str, Any]:
        video_id = video_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise ErrorDeAnalisis(f"«{video_id}» no parece un ID de video de YouTube.")

        async def pedir() -> dict[str, Any]:
            items = await self._videos(
                [video_id], "snippet,statistics,status,contentDetails,localizations"
            )
            if not items:
                raise ErrorDeAnalisis(f"No encontré el video {video_id} (o no tenés acceso).")
            return items[0]

        return await self.ctx.cache.obtener_o_calcular("videos", {"video": video_id}, pedir)

    async def get_video(self, video_id: str) -> dict[str, Any]:
        v = await self.video_crudo(video_id)
        sn = v.get("snippet", {})
        propio = sn.get("channelId") == self.ctx.config.canal.id
        datos = self._resumen_video(v)
        datos.update(
            canal=sn.get("channelId"),
            propio=propio,
            descripcion=sn.get("description"),
            etiquetas=sn.get("tags", []),
            categoria=sn.get("categoryId"),
            idioma_por_defecto=sn.get("defaultLanguage"),
            idioma_audio=sn.get("defaultAudioLanguage"),
            estado=v.get("status", {}),
            definicion=v.get("contentDetails", {}).get("definition"),
            subtitulos_en_youtube=v.get("contentDetails", {}).get("caption") == "true",
            localizaciones={
                k: {"titulo": loc.get("title"), "descripcion": loc.get("description")}
                for k, loc in (v.get("localizations") or {}).items()
            },
            capitulos_en_descripcion=len(CAPITULO.findall(sn.get("description", ""))),
        )
        if not propio:  # un video ajeno: su texto es de terceros
            fuente = f"video ajeno {v['id']}"
            datos["titulo"] = no_confiable(datos["titulo"], f"{fuente} (título)")
            datos["descripcion"] = no_confiable(datos["descripcion"], f"{fuente} (descripción)")
            datos["etiquetas"] = no_confiable(", ".join(datos["etiquetas"]), f"{fuente} (tags)")
            datos["localizaciones"] = {
                k: {kk: no_confiable(vv, f"{fuente} ({k})") for kk, vv in loc.items()}
                for k, loc in datos["localizaciones"].items()
            }
        return datos

    # --- Analytics

    async def consultar(
        self, params: dict[str, Any], inicio: date, fin: date, usar_cache: bool = True
    ) -> dict[str, Any]:
        completos = {
            "ids": "channel==MINE",
            "startDate": inicio.isoformat(),
            "endDate": fin.isoformat(),
            **params,
        }
        if not usar_cache:
            return await self._lectura.analytics(completos)
        cerrado = fin <= self.hoy_analytics() - timedelta(days=DIAS_SIN_CERRAR)
        tipo = "analytics_cerrado" if cerrado else "analytics_hoy"
        return await self.ctx.cache.obtener_o_calcular(
            tipo, completos, lambda: self._lectura.analytics(completos)
        )

    async def reporte(
        self,
        *,
        video_id: str | None,
        dimensiones: list[str] | None,
        metricas: list[str] | None,
        periodo: str | None,
        inicio: str | None,
        fin: str | None,
        fuente_trafico: str | None,
        max_resultados: int | None,
        orden: str | None,
    ) -> dict[str, Any]:
        params = armar_consulta(
            dimensiones=dimensiones,
            metricas=metricas,
            ingresos_habilitados=self.ctx.config.auth.ingresos,
            video_id=video_id,
            fuente_trafico=fuente_trafico,
            max_resultados=max_resultados,
            orden=orden,
        )
        i, f = resolver_periodo(self.hoy_analytics(), periodo, inicio, fin)
        t = tabla(await self.consultar(params, i, f))
        return {
            "inicio": i.isoformat(),
            "fin": f.isoformat(),
            "consulta": params,
            "columnas": t["cols"],
            "filas": t["rows"],
            "nota": "Los últimos 2-3 días pueden estar incompletos; YouTube los completa después.",
        }

    async def retencion(self, video_id: str, inicio: str | None, fin: str | None) -> dict[str, Any]:
        video = await self.video_crudo(video_id)
        publicado = (video.get("snippet", {}).get("publishedAt") or "")[:10]
        hoy = self.hoy_analytics()
        f = _fecha(fin, "fin") if fin else hoy
        if inicio:
            i = _fecha(inicio, "inicio")
        else:
            i = _fecha(publicado, "publicado") if publicado else f
        if i > f:
            raise ErrorDeAnalisis(f"el inicio ({i}) es posterior al fin ({f}).")
        params = {
            "metrics": "audienceWatchRatio,relativeRetentionPerformance",
            "dimensions": "elapsedVideoTimeRatio",
            "filters": f"video=={video['id']}",
        }
        filas = tabla(await self.consultar(params, i, f))["rows"]
        curva = [{"posicion": r[0], "retencion": r[1], "rendimiento_relativo": r[2]} for r in filas]
        return {
            "video_id": video["id"],
            "titulo": video.get("snippet", {}).get("title"),
            "duracion_segundos": segundos_iso(video.get("contentDetails", {}).get("duration")),
            "inicio": i.isoformat(),
            "fin": f.isoformat(),
            "curva": curva,
            "resumen": resumen_curva(filas),
            "nota": (
                "posicion va de 0 a 1 (fracción del video). retencion es audienceWatchRatio: "
                "puede pasar de 1 si la gente vuelve a ver esa parte. rendimiento_relativo "
                "compara con videos de duración parecida (0,5 = mediana)."
                if curva
                else "YouTube no dio curva: hace falta un mínimo de vistas en el período."
            ),
        }

    async def top_videos(
        self,
        periodo: str | None,
        metrica: str,
        n: int,
        inicio: str | None,
        fin: str | None,
    ) -> dict[str, Any]:
        if metrica not in METRICAS_TOP:
            raise ErrorDeAnalisis(
                f"No se puede ordenar el ranking por «{metrica}». Opciones: "
                f"{', '.join(sorted(METRICAS_TOP))}."
            )
        if not 1 <= n <= 200:
            raise ErrorDeAnalisis("n va de 1 a 200.")
        mets = [*_GENERAL, "averageViewPercentage"]
        if metrica not in mets:
            mets.insert(0, metrica)
        params = armar_consulta(
            dimensiones=["video"],
            metricas=mets,
            ingresos_habilitados=self.ctx.config.auth.ingresos,
            max_resultados=n,
            orden=f"-{metrica}",
        )
        i, f = resolver_periodo(self.hoy_analytics(), periodo, inicio, fin)
        t = tabla(await self.consultar(params, i, f))
        ids = [r[0] for r in t["rows"]]
        videos = {v["id"]: v for v in await self._videos(ids, "snippet,contentDetails")}
        filas = []
        for r in t["rows"]:
            fila = dict(zip(t["cols"], r, strict=False))
            v = videos.get(r[0], {})
            seg = segundos_iso(v.get("contentDetails", {}).get("duration"))
            fila["titulo"] = v.get("snippet", {}).get("title")
            fila["es_short_probable"] = 0 < seg <= SEGUNDOS_SHORT
            filas.append(fila)
        return {"inicio": i.isoformat(), "fin": f.isoformat(), "metrica": metrica, "videos": filas}

    async def tendencias(
        self, periodo: str | None, inicio: str | None, fin: str | None
    ) -> dict[str, Any]:
        i, f = resolver_periodo(self.hoy_analytics(), periodo, inicio, fin)
        largo = (f - i).days + 1
        fa = i - timedelta(days=1)
        ia = fa - timedelta(days=largo - 1)
        params = {"metrics": ",".join(_SIN_DISLIKES)}
        actual, anterior = await asyncio.gather(
            self.consultar(params, i, f), self.consultar(params, ia, fa)
        )
        metricas = self._comparar(actual, anterior)
        notas = []
        if self.ctx.config.auth.ingresos:
            pi = {"metrics": "estimatedRevenue"}
            try:
                ra, rb = await asyncio.gather(self.consultar(pi, i, f), self.consultar(pi, ia, fa))
                metricas.update(self._comparar(ra, rb))
            except ErrorYouTubeStudio as exc:
                notas.append(f"Ingresos no disponibles: {exc}")
        if "subscribersGained" in metricas and "subscribersLost" in metricas:
            netos = {
                k: metricas["subscribersGained"][k] - metricas["subscribersLost"][k]
                for k in ("actual", "anterior")
            }
            netos["cambio"] = netos["actual"] - netos["anterior"]
            netos["cambio_pct"] = _variacion(netos["actual"], netos["anterior"])
            metricas["suscriptores_netos"] = netos
        notas.append(
            "Los promedios (averageViewDuration/averageViewPercentage) se comparan tal cual; "
            "los últimos 2-3 días del período actual pueden estar incompletos."
        )
        return {
            "periodo": {"inicio": i.isoformat(), "fin": f.isoformat(), "dias": largo},
            "anterior": {"inicio": ia.isoformat(), "fin": fa.isoformat(), "dias": largo},
            "metricas": metricas,
            "notas": notas,
        }

    @staticmethod
    def _comparar(actual: dict[str, Any], anterior: dict[str, Any]) -> dict[str, Any]:
        ta, tb = tabla(actual), tabla(anterior)
        fa = ta["rows"][0] if ta["rows"] else [0] * len(ta["cols"])
        fb = dict(zip(tb["cols"], tb["rows"][0] if tb["rows"] else [], strict=False))
        salida = {}
        for col, va in zip(ta["cols"], fa, strict=False):
            vb = fb.get(col, 0) or 0
            va = va or 0
            salida[col] = {
                "actual": va,
                "anterior": vb,
                "cambio": round(va - vb, 4),
                "cambio_pct": _variacion(va, vb),
            }
        return salida

    # --- Volcado compatible con bajar_analytics.py

    async def dump(
        self, ruta: str, sobrescribir: bool, inicio: str | None, fin: str | None
    ) -> dict[str, Any]:
        config = self.ctx.config
        prohibidas = [config.ruta_token("lectura").parent, config.ruta_cache.parent]
        destino = validar_ruta_dump(ruta, sobrescribir, prohibidas)
        start = _fecha(inicio or INICIO_DUMP, "inicio")
        end = _fecha(fin, "fin") if fin else self.hoy_local()
        if start > end:
            raise ErrorDeAnalisis(f"el inicio ({start}) es posterior al fin ({end}).")

        out: dict[str, Any] = {}
        try:
            canal = await self._lectura.mi_canal(parte="id,snippet,statistics,contentDetails")
            if canal is None:
                raise ErrorDeAnalisis("El token de lectura no tiene un canal asociado.")
            uploads = canal.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
            if uploads:
                self.ctx.cache.guardar("uploads_playlist", "mine", uploads)
            out["canal"] = {
                "id": canal["id"],
                "titulo": canal["snippet"]["title"],
                "stats": canal["statistics"],
            }
            vids = await self.todos_los_videos("snippet,statistics,status,contentDetails")
            out["videos_data"] = [
                {
                    "id": v["id"],
                    "titulo": v["snippet"]["title"],
                    "publicado": v["snippet"].get("publishedAt"),
                    "privacidad": v["status"].get("privacyStatus"),
                    "publishAt": v["status"].get("publishAt"),
                    "duracion": v["contentDetails"].get("duration"),
                    "stats": v.get("statistics", {}),
                }
                for v in vids
            ]
        except ErrorYouTubeStudio as exc:
            # Igual que el script: sin Data API, la lista de videos sale del volcado anterior.
            previos = sorted(p for p in destino.parent.glob("analytics-api-*.json") if p != destino)
            if not previos:
                raise ErrorDeAnalisis(
                    f"La Data API falló ({exc}) y no hay un volcado anterior en "
                    f"{destino.parent} del que sacar la lista de videos."
                ) from exc
            previo = previos[-1]
            out["videos_data"] = json.loads(previo.read_text(encoding="utf-8"))["videos_data"]
            out["data_api_error"] = f"{str(exc)[:120]} -- videos_data viene de {previo.name}"

        sem = asyncio.Semaphore(CONCURRENCIA_DUMP)

        async def q(params: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                try:
                    return tabla(await self.consultar(params, start, end, usar_cache=False))
                except ErrorYouTubeStudio as exc:
                    return {"error": str(exc)[:300]}

        resultados = await asyncio.gather(*(q(p) for _, p in CONSULTAS_DUMP))
        for (nombre, _), res in zip(CONSULTAS_DUMP, resultados, strict=True):
            out[nombre] = res

        con_vistas = {r[0] for r in out.get("por_video", {}).get("rows", [])}
        elegidos = [
            v["id"]
            for v in out["videos_data"]
            if v["privacidad"] == "public" or v["id"] in con_vistas
        ]

        async def ret(vid: str) -> Any:
            params = {
                "metrics": "audienceWatchRatio,relativeRetentionPerformance",
                "dimensions": "elapsedVideoTimeRatio",
                "filters": f"video=={vid}",
            }
            async with sem:
                try:
                    r = await self.consultar(params, start, end, usar_cache=False)
                    return r.get("rows", [])
                except ErrorYouTubeStudio as exc:
                    return {"error": str(exc)[:200]}

        curvas = await asyncio.gather(*(ret(v) for v in elegidos))
        out["retencion"] = dict(zip(elegidos, curvas, strict=True))

        texto = json.dumps(out, ensure_ascii=False, indent=1)
        destino.write_text(texto, encoding="utf-8")
        errores = [k for k, v in out.items() if isinstance(v, dict) and "error" in v]
        return {
            "ruta": str(destino),
            "bytes": len(texto.encode()),
            "inicio": start.isoformat(),
            "fin": end.isoformat(),
            "videos": len(out["videos_data"]),
            "consultas": len(CONSULTAS_DUMP),
            "consultas_con_error": errores,
            "retenciones": len(elegidos),
            "data_api_error": out.get("data_api_error"),
        }

    # --- Auditoría (yt.py audit)

    async def _pistas(self, video_id: str) -> list[dict[str, Any]]:
        async def pedir() -> list[dict[str, Any]]:
            # captions.list exige youtube.force-ssl: con el token de lectura no alcanza.
            datos = await self.ctx.client.escritura.data(
                "captions.list", params={"part": "snippet", "videoId": video_id}
            )
            return datos.get("items", [])

        return await self.ctx.cache.obtener_o_calcular(
            "videos", {"pistas": video_id}, pedir, ttl=TTL_PISTAS
        )

    def _cuando(self, v: dict[str, Any]) -> tuple[str, datetime]:
        st, sn = v.get("status", {}), v.get("snippet", {})
        iso = st.get("publishAt") or sn.get("publishedAt") or "1970-01-01T00:00:00Z"
        estado = "programado" if st.get("publishAt") else st.get("privacyStatus", "?")
        zona = ZoneInfo(self.ctx.config.canal.zona_horaria)
        return estado, datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(zona)

    async def auditar(self, video_id: str, subtitulos: bool, aceptar_costo: bool) -> dict[str, Any]:
        partes = "snippet,status,localizations"
        if video_id.strip().lower() in ("todos", "all", "*"):
            videos = await self.todos_los_videos(partes)
        else:
            videos = [await self.video_crudo(video_id)]
            if videos[0].get("snippet", {}).get("channelId") != self.ctx.config.canal.id:
                raise ErrorDeAnalisis("Solo audito videos del canal configurado.")
        videos.sort(key=lambda v: self._cuando(v)[1])

        notas = ["El doblaje no está en la API: miralo en Studio > Idiomas."]
        costo_pistas = costo("captions.list") * len(videos) if subtitulos else 0
        verificar = subtitulos
        if subtitulos and costo_pistas > COSTO_SUBTITULOS_SIN_PEDIR and not aceptar_costo:
            verificar = False
            notas.append(
                f"No verifiqué subtítulos: cuesta {costo_pistas} unidades de cuota "
                f"(captions.list, {costo('captions.list')} por video). Repetí con "
                "aceptar_costo=true si querés gastarlas."
            )
        if subtitulos and verificar and not self.ctx.quota.alcanza(costo_pistas):
            verificar = False
            notas.append(
                f"No verifiqué subtítulos: harían falta {costo_pistas} unidades y quedan "
                f"{self.ctx.quota.restantes()} hoy."
            )

        filas = []
        error_pistas: str | None = None
        for v in videos:
            pistas = None
            if verificar and error_pistas is None:
                try:
                    pistas = await self._pistas(v["id"])
                except ErrorYouTubeStudio as exc:
                    error_pistas = str(exc)
            reglas = evaluar_estandar(v, pistas, self.ctx.config.estandar)
            estado, local = self._cuando(v)
            problemas = [r["detalle"] for r in reglas if r["ok"] is False]
            filas.append(
                {
                    "id": v["id"],
                    "titulo": v.get("snippet", {}).get("title"),
                    "estado": estado,
                    "fecha": f"{local:%Y-%m-%d %H:%M}",
                    "ok": not problemas,
                    "problemas": problemas,
                    "pasa": [r["regla"] for r in reglas if r["ok"] is True],
                    "sin_verificar": [r["regla"] for r in reglas if r["ok"] is None],
                }
            )
        if error_pistas:
            notas.append(
                "No pude leer los subtítulos (captions.list necesita el token de escritura, "
                f"permiso youtube.force-ssl): {error_pistas}"
            )
        limpios = sum(f["ok"] for f in filas)
        return {
            "estandar": self.ctx.config.estandar.model_dump(),
            "videos": filas,
            "resumen": f"{limpios}/{len(filas)} sin problemas.",
            "notas": notas,
        }


# --------------------------------------------------------------------------------------------
# Registro


def _anotacion_lectura(titulo: str) -> ToolAnnotations:
    return ToolAnnotations(title=titulo, read_only_hint=True, open_world_hint=True)


def register(mcp: Any, ctx: Any) -> None:
    a = Analisis(ctx)

    @mcp.tool(annotations=_anotacion_lectura("Resumen del canal"))
    @herramienta_segura
    async def youtube_channel_overview() -> dict[str, Any]:
        """Datos generales del canal del token de lectura: suscriptores, vistas, cantidad de
        videos y playlist de subidas. Cuota: 1 unidad (channels.list), con caché de 1 h."""
        return await a.overview()

    @mcp.tool(annotations=_anotacion_lectura("Lista de videos"))
    @herramienta_segura
    async def youtube_list_videos(
        pagina: str | None = None, max_resultados: int = 50
    ) -> dict[str, Any]:
        """Videos del canal (todos: públicos, privados, programados), del más nuevo al más
        viejo, de a una página. Pasá siguiente_pagina para seguir. Cuota: 2 unidades por página
        (playlistItems.list + videos.list); la playlist de subidas queda en caché.
        max_resultados: 1 a 50."""
        return await a.list_videos(pagina, max_resultados)

    @mcp.tool(annotations=_anotacion_lectura("Detalle de un video"))
    @herramienta_segura
    async def youtube_get_video(video_id: str) -> dict[str, Any]:
        """Todo lo de un video: título, descripción, etiquetas, idiomas, estado, estadísticas y
        traducciones (localizations). Cuota: 1 unidad (videos.list), caché de 15 min."""
        return await a.get_video(video_id)

    @mcp.tool(annotations=_anotacion_lectura("Analytics del canal"))
    @herramienta_segura
    async def youtube_channel_analytics(
        dimensiones: list[str] | None = None,
        metricas: list[str] | None = None,
        periodo: str = "28d",
        inicio: str | None = None,
        fin: str | None = None,
        fuente_trafico: str | None = None,
        max_resultados: int | None = None,
        orden: str | None = None,
    ) -> dict[str, Any]:
        """Reporte de YouTube Analytics del canal. Sin cuota de la Data API.

        dimensiones (0, 1 o más): dia, fuente_trafico, detalle_trafico (necesita
        fuente_trafico, ej. YT_SEARCH), pais, ciudad, edad, genero, dispositivo,
        sistema_operativo, ubicacion_reproduccion, suscripto, tipo_contenido (Shorts/largo),
        video (ranking). metricas: nombres de la API (views, estimatedMinutesWatched,
        averageViewDuration, averageViewPercentage, subscribersGained, likes, shares...,
        estimatedRevenue/cpm/... si [auth].ingresos); si no se pasan, se eligen según las
        dimensiones. periodo: «7d», «28d», «90d», «365d», «todo»; o inicio/fin AAAA-MM-DD.
        orden: ej. «-views». Combinaciones que la API rechaza vuelven con un error claro."""
        return await a.reporte(
            video_id=None,
            dimensiones=dimensiones,
            metricas=metricas,
            periodo=periodo,
            inicio=inicio,
            fin=fin,
            fuente_trafico=fuente_trafico,
            max_resultados=max_resultados,
            orden=orden,
        )

    @mcp.tool(annotations=_anotacion_lectura("Analytics de un video"))
    @herramienta_segura
    async def youtube_video_analytics(
        video_id: str,
        dimensiones: list[str] | None = None,
        metricas: list[str] | None = None,
        periodo: str = "28d",
        inicio: str | None = None,
        fin: str | None = None,
        fuente_trafico: str | None = None,
        max_resultados: int | None = None,
        orden: str | None = None,
    ) -> dict[str, Any]:
        """Igual que youtube_channel_analytics pero filtrado a un video (sin la dimensión
        video). Sin cuota de la Data API."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id.strip()):
            raise ErrorDeAnalisis(f"«{video_id}» no parece un ID de video de YouTube.")
        return await a.reporte(
            video_id=video_id.strip(),
            dimensiones=dimensiones,
            metricas=metricas,
            periodo=periodo,
            inicio=inicio,
            fin=fin,
            fuente_trafico=fuente_trafico,
            max_resultados=max_resultados,
            orden=orden,
        )

    @mcp.tool(annotations=_anotacion_lectura("Curva de retención"))
    @herramienta_segura
    async def youtube_retention(
        video_id: str, inicio: str | None = None, fin: str | None = None
    ) -> dict[str, Any]:
        """Curva de retención de audiencia (audienceWatchRatio por fracción del video) y un
        resumen: retención al 25/50/75 % y la caída más grande. Por defecto, desde la
        publicación hasta hoy. Cuota: 1 unidad (videos.list para la fecha y la duración)."""
        return await a.retencion(video_id, inicio, fin)

    @mcp.tool(annotations=_anotacion_lectura("Videos destacados"))
    @herramienta_segura
    async def youtube_top_videos(
        periodo: str = "28d",
        metrica: str = "views",
        n: int = 10,
        inicio: str | None = None,
        fin: str | None = None,
    ) -> dict[str, Any]:
        """Los n videos con más `metrica` en el período (views, estimatedMinutesWatched,
        subscribersGained, likes, comments, shares, estimatedRevenue), con título y si
        probablemente es un Short. Cuota: 1 unidad por cada 50 videos (títulos)."""
        return await a.top_videos(periodo, metrica, n, inicio, fin)

    @mcp.tool(annotations=_anotacion_lectura("Tendencias del canal"))
    @herramienta_segura
    async def youtube_channel_trends(
        periodo: str = "28d", inicio: str | None = None, fin: str | None = None
    ) -> dict[str, Any]:
        """Totales del período comparados con el período anterior de igual largo (cambio
        absoluto y porcentual): vistas, minutos, duración media, suscriptores ganados/perdidos
        y netos, likes, comentarios, compartidos e ingresos si están habilitados. Sin cuota."""
        return await a.tendencias(periodo, inicio, fin)

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Volcado de analytics a JSON",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        )
    )
    @herramienta_segura
    async def youtube_analytics_dump(
        ruta: str,
        sobrescribir: bool = False,
        inicio: str | None = None,
        fin: str | None = None,
    ) -> dict[str, Any]:
        """Escribe en `ruta` (un .json nuevo, ruta absoluta) el mismo JSON que
        bajar_analytics.py, para usarlo con armar_informe.py. No pisa un archivo existente
        salvo sobrescribir=true. Período por defecto: 2026-01-01 a hoy. Cuota: unas 2 + N/50
        unidades (canal, playlist de subidas y videos); Analytics no cuenta. Devuelve un
        resumen, no el JSON."""
        return await a.dump(ruta, sobrescribir, inicio, fin)

    @mcp.tool(annotations=_anotacion_lectura("Auditoría contra el estándar"))
    @herramienta_segura
    async def youtube_audit(
        video_id: str = "todos", subtitulos: bool = True, aceptar_costo: bool = False
    ) -> dict[str, Any]:
        """Revisa uno o todos los videos contra [estandar] de config.toml (las reglas de
        yt.py audit): idioma por defecto, traducciones con la misma cantidad de capítulos,
        subtítulos estándar (no automáticos) por idioma y estadísticas públicas. Dice qué pasa
        y qué falla en cada video. Cuota: 1-2 unidades por cada 50 videos, más 50 por video
        para los subtítulos (captions.list, con el token de escritura); si eso supera 200
        unidades hay que pasar aceptar_costo=true."""
        return await a.auditar(video_id, subtitulos, aceptar_costo)
