"""Línea D: escritura en el canal (metadatos, localizaciones, subtítulos, miniatura, comentarios).

Todas las escrituras siguen el mismo camino (ver `safety.py`):

1. Sin `confirmacion`: se lee el estado actual, se arma el diff (antes → después) y se devuelve
   la vista previa con el costo de cuota y un `token_confirmacion`. No se escribe nada.
2. Con `confirmacion`: se vuelve a leer el estado, se recalcula el diff y el token tiene que
   coincidir (si el video cambió en el medio, no se aplica). Después: cuota, presupuesto de la
   corrida, guarda de canal, respaldo del estado anterior en `secrets/respaldos/` y recién ahí
   la llamada de escritura, con el token de **escritura**. La primera `quotaExceeded` frena todo.

Cada token sirve una sola vez: sin eso, confirmar dos veces un comentario lo publicaría dos veces.

Detalles de la API que se respetan (los mismos que maneja `yt.py` del repo de Horacio):
- `videos.update` reemplaza bloques enteros (`snippet`, `status`, `localizations`): se reenvía el
  bloque actual completo cambiando solo los campos pedidos, y nunca se pierde `publishAt`.
- Título ≤ 100 caracteres, descripción ≤ 5000 bytes, sin `<` ni `>`; etiquetas ≤ 500 caracteres
  en total; miniatura JPG/PNG ≤ 2 MB.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mcp.types import ToolAnnotations

from ..client import ClienteYouTube
from ..config import Config
from ..errores import ErrorYouTubeStudio, herramienta_segura
from ..images.base import TAMANO_MAXIMO, validar_miniatura
from ..safety import ConfirmacionInvalida, Corrida
from ..untrusted import no_confiable

LARGO_TITULO = 100
BYTES_DESCRIPCION = 5000
LARGO_TAGS = 500
LARGO_COMENTARIO = 10000
MAX_COMENTARIOS = 500
PRIVACIDADES = ("private", "unlisted", "public")
ORDENES = ("time", "relevance")

# Campos que devuelve videos.list pero no se pueden escribir: no se reenvían.
SNIPPET_SOLO_LECTURA = frozenset(
    {"publishedAt", "channelId", "thumbnails", "channelTitle", "liveBroadcastContent", "localized"}
)
STATUS_SOLO_LECTURA = frozenset({"uploadStatus", "failureReason", "rejectionReason", "madeForKids"})

_IDIOMA = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_INDICE_SRT = re.compile(r"^\d+$")
_TIEMPO_SRT = re.compile(
    r"^\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}(\s.*)?$"
)
_NOMBRE_SEGURO = re.compile(r"[^A-Za-z0-9_-]")
_MIME = {"png": "image/png", "jpeg": "image/jpeg"}


# --------------------------------------------------------------------------------------------
# Errores


class ErrorDeValidacion(ErrorYouTubeStudio):
    """Un argumento no cumple los límites de YouTube o las reglas del servidor."""


class NoExiste(ErrorYouTubeStudio):
    pass


class VideoAjeno(ErrorYouTubeStudio):
    pass


# --------------------------------------------------------------------------------------------
# Validaciones


def validar_idioma(codigo: str, campo: str = "idioma") -> str:
    if not _IDIOMA.match(codigo or ""):
        raise ErrorDeValidacion(
            f"El {campo} «{codigo}» no es un código válido; usá uno como es-419, en-US, pt-BR o ar."
        )
    return codigo


def largo_tags(tags: list[str]) -> int:
    """Largo que cuenta YouTube: las etiquetas unidas por comas, y las que tienen espacios van
    entre comillas (2 caracteres más). Es más estricto que `yt.py`, que no cuenta comillas."""
    if not tags:
        return 0
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + len(tags) - 1


def _sin_angulos(campo: str, valor: str) -> None:
    if "<" in valor or ">" in valor:
        raise ErrorDeValidacion(f"El {campo} no puede tener < ni > (YouTube lo rechaza).")


def validar_titulo(titulo: str, campo: str = "título") -> None:
    if not titulo.strip():
        raise ErrorDeValidacion(f"El {campo} no puede quedar vacío.")
    if len(titulo) > LARGO_TITULO:
        raise ErrorDeValidacion(
            f"El {campo} tiene {len(titulo)} caracteres; YouTube acepta hasta {LARGO_TITULO}."
        )
    _sin_angulos(campo, titulo)


def validar_descripcion(descripcion: str, campo: str = "descripción") -> None:
    peso = len(descripcion.encode("utf-8"))
    if peso > BYTES_DESCRIPCION:
        raise ErrorDeValidacion(
            f"La {campo} pesa {peso} bytes; YouTube acepta hasta {BYTES_DESCRIPCION}."
        )
    _sin_angulos(campo, descripcion)


def validar_tags(tags: list[str]) -> None:
    for t in tags:
        if not t.strip():
            raise ErrorDeValidacion("Hay una etiqueta vacía.")
        if "," in t:
            raise ErrorDeValidacion(f"La etiqueta «{t}» tiene una coma; separalas en la lista.")
        _sin_angulos("etiqueta", t)
    largo = largo_tags(tags)
    if largo > LARGO_TAGS:
        raise ErrorDeValidacion(
            f"Las etiquetas suman {largo} caracteres; YouTube corta en {LARGO_TAGS}."
        )


def validar_texto_comentario(texto: str) -> None:
    if not texto.strip():
        raise ErrorDeValidacion("El comentario no puede quedar vacío.")
    if len(texto) > LARGO_COMENTARIO:
        raise ErrorDeValidacion(
            f"El comentario tiene {len(texto)} caracteres; YouTube acepta hasta {LARGO_COMENTARIO}."
        )


def ruta_permitida(ruta: Path | str, raiz: Path) -> Path:
    """Devuelve la ruta real (symlinks resueltos) si está debajo de `raiz`; si no, error.

    Es la misma regla que usa `images/base.py` para las miniatura (`carpeta_permitida`).
    """
    original = Path(ruta).expanduser()
    base = raiz.expanduser().resolve()
    try:
        real = original.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise ErrorDeValidacion(f"No existe el archivo {original}.") from exc
    if not real.is_relative_to(base):
        raise ErrorDeValidacion(
            f"El archivo tiene que estar debajo de {base} "
            "([miniaturas].carpeta_permitida en config.toml)."
        )
    if not real.is_file():
        raise ErrorDeValidacion(f"{original} no es un archivo.")
    return real


def validar_srt(ruta: Path) -> int:
    """Comprueba que el archivo sea UTF-8 y SRT bien formado. Devuelve la cantidad de bloques."""
    try:
        texto = ruta.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ErrorDeValidacion(
            f"{ruta.name} no está en UTF-8 (YouTube muestra mal los acentos si no). "
            "Convertilo a UTF-8 antes de subirlo."
        ) from exc
    bloques = [b for b in re.split(r"\n\s*\n", texto.replace("\r\n", "\n").strip()) if b.strip()]
    if not bloques:
        raise ErrorDeValidacion(f"{ruta.name} está vacío: no es un SRT válido.")
    for n, bloque in enumerate(bloques, start=1):
        lineas = [linea.strip() for linea in bloque.split("\n")]
        if (
            len(lineas) < 3
            or not _INDICE_SRT.match(lineas[0])
            or not _TIEMPO_SRT.match(lineas[1])
            or not any(lineas[2:])
        ):
            raise ErrorDeValidacion(
                f"{ruta.name} no es un SRT válido: el bloque {n} tiene que ser número, "
                "tiempos `00:00:01,000 --> 00:00:03,000` y al menos una línea de texto."
            )
    return len(bloques)


def huella(contenido: bytes) -> str:
    return hashlib.sha256(contenido).hexdigest()


# --------------------------------------------------------------------------------------------
# Respaldos


def guardar_respaldo(
    config: Config,
    objetivo: str,
    accion: str,
    datos: Any,
    ahora: datetime | None = None,
) -> Path:
    """Guarda el estado anterior en `secrets/respaldos/<fecha>-<ID>-<acción>.json`.

    Carpeta 700, archivo 600, nunca pisa uno existente (agrega `-2`, `-3`…).
    """
    carpeta = config.ruta("secrets/respaldos")
    carpeta.mkdir(parents=True, exist_ok=True, mode=0o700)
    carpeta.chmod(0o700)
    momento = (ahora or datetime.now(UTC)).astimezone(ZoneInfo(config.canal.zona_horaria))
    base = (
        f"{momento.date().isoformat()}-{_NOMBRE_SEGURO.sub('_', objetivo)}"
        f"-{_NOMBRE_SEGURO.sub('_', accion)}"
    )
    contenido = json.dumps(
        {
            "accion": accion,
            "objetivo": objetivo,
            "guardado": momento.isoformat(),
            "estado_anterior": datos,
        },
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    for n in range(1, 1000):
        ruta = carpeta / (f"{base}.json" if n == 1 else f"{base}-{n}.json")
        try:
            fd = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, contenido)
        finally:
            os.close(fd)
        return ruta
    raise ErrorYouTubeStudio(f"Hay demasiados respaldos de {base} hoy; revisá {carpeta}.")


# --------------------------------------------------------------------------------------------
# Lecturas auxiliares


def _escribible(bloque: dict[str, Any], solo_lectura: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in bloque.items() if k not in solo_lectura}


def _resumen_pista(item: dict[str, Any]) -> dict[str, Any]:
    s = item.get("snippet") or {}
    return {
        "id": item.get("id"),
        "idioma": s.get("language"),
        "nombre": s.get("name", ""),
        "tipo": (s.get("trackKind") or "").lower(),
        "borrador": s.get("isDraft", False),
    }


def _miniatura_actual(snippet: dict[str, Any]) -> str | None:
    miniaturas = snippet.get("thumbnails") or {}
    for calidad in ("maxres", "standard", "high", "medium", "default"):
        if calidad in miniaturas:
            return miniaturas[calidad].get("url")
    return None


# Durante este rato después de escribir localizaciones, una lectura que no las muestre se toma
# como dato viejo de YouTube (consistencia eventual, ~1 min en la prueba real) y no como cambio.
VENTANA_LECTURA_VIEJA = 600.0


def register(mcp: Any, ctx: Any) -> None:
    usados: set[str] = set()
    # video_id -> (momento, mapa completo de localizaciones que mandamos). Solo en memoria.
    locs_escritas: dict[str, tuple[float, dict[str, Any]]] = {}

    async def leer_video(
        cliente: ClienteYouTube, video_id: str, partes: str = "snippet,status"
    ) -> dict[str, Any]:
        """Un video propio. Error si no existe o si es de otro canal."""
        datos = await cliente.data("videos.list", params={"part": partes, "id": video_id})
        items = datos.get("items") or []
        if not items:
            raise NoExiste(f"No encontré el video {video_id} (o el token no lo ve).")
        video = items[0]
        canal = (video.get("snippet") or {}).get("channelId")
        if canal and canal != ctx.config.canal.id:
            raise VideoAjeno(
                f"El video {video_id} es de otro canal ({canal}); solo se escribe en "
                f"{ctx.config.canal.id}."
            )
        return video

    async def leer_pistas(video_id: str) -> list[dict[str, Any]]:
        # captions.list exige youtube.force-ssl: el token de lectura no alcanza.
        datos = await ctx.client.escritura.data(
            "captions.list", params={"part": "snippet", "videoId": video_id}
        )
        return list(datos.get("items") or [])

    async def escribir(
        *,
        confirmacion: str | None,
        accion: str,
        objetivo: str,
        antes: dict[str, Any],
        despues: dict[str, Any],
        operaciones: list[str],
        aplicar: Callable[[Corrida], Awaitable[Any]],
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if confirmacion is not None:
            if confirmacion in usados:
                raise ConfirmacionInvalida(
                    "Ese token de confirmación ya se usó. Pedí una vista previa nueva."
                )
            usados.add(confirmacion)
        resultado = await ctx.safety.ejecutar(
            confirmacion=confirmacion,
            accion=accion,
            objetivo=objetivo,
            antes=antes,
            despues=despues,
            operaciones=operaciones,
            aplicar=aplicar,
            cliente=ctx.client.escritura,
        )
        datos = resultado.model_dump()
        if extra:
            datos.update(extra)
        return datos

    def respaldar(objetivo: str, accion: str, datos: Any) -> str:
        return str(guardar_respaldo(ctx.config, objetivo, accion, datos))

    escritura = ToolAnnotations(
        read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
    )

    def anotacion(titulo: str, lectura: bool = False) -> ToolAnnotations:
        if lectura:
            return ToolAnnotations(title=titulo, read_only_hint=True, open_world_hint=True)
        return escritura.model_copy(update={"title": titulo})

    # ----------------------------------------------------------------------------------------
    # Metadatos del video

    @mcp.tool(annotations=anotacion("Editar título, descripción, etiquetas o estado"))
    @herramienta_segura
    async def youtube_update_video(
        video_id: str,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        category_id: str | None = None,
        default_language: str | None = None,
        privacy_status: str | None = None,
        made_for_kids: bool | None = None,
        confirmacion: str | None = None,
    ) -> dict[str, Any]:
        """Cambia solo los campos pedidos de un video propio (videos.update, 50 unidades).

        Reenvía el resto del snippet/status tal como está (YouTube reemplaza el bloque entero) y
        conserva la fecha programada (publishAt). Si no hay diferencias no escribe nada.
        Sin `confirmacion` devuelve la vista previa con el diff y un token_confirmacion; para
        aplicar, repetí la llamada con los mismos argumentos y confirmacion=token.
        """
        pedidos_snippet: dict[str, Any] = {
            k: v
            for k, v in {
                "title": title,
                "description": description,
                "tags": tags,
                "categoryId": category_id,
                "defaultLanguage": default_language,
            }.items()
            if v is not None
        }
        pedidos_status: dict[str, Any] = {
            k: v
            for k, v in {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": made_for_kids,
            }.items()
            if v is not None
        }
        if not pedidos_snippet and not pedidos_status:
            raise ErrorDeValidacion("No pediste ningún cambio: pasá al menos un campo.")
        if title is not None:
            validar_titulo(title)
        if description is not None:
            validar_descripcion(description)
        if tags is not None:
            validar_tags(tags)
        if category_id is not None and not category_id.isdigit():
            raise ErrorDeValidacion(
                f"La categoría tiene que ser el número de categoría de YouTube (ej. 27), "
                f"no «{category_id}»."
            )
        if default_language is not None:
            validar_idioma(default_language, "idioma por defecto (default_language)")
        if privacy_status is not None and privacy_status not in PRIVACIDADES:
            raise ErrorDeValidacion(
                f"privacy_status tiene que ser {', '.join(PRIVACIDADES)}; no «{privacy_status}»."
            )

        cliente = ctx.client.escritura
        video = await leer_video(cliente, video_id)
        snippet_actual = _escribible(video.get("snippet") or {}, SNIPPET_SOLO_LECTURA)
        status_actual = _escribible(video.get("status") or {}, STATUS_SOLO_LECTURA)

        def valor_actual_snippet(campo: str) -> Any:
            if campo == "tags":
                return snippet_actual.get("tags") or []
            return snippet_actual.get(campo)

        def valor_actual_status(campo: str) -> Any:
            if campo == "selfDeclaredMadeForKids":
                estado = video.get("status") or {}
                return estado.get("selfDeclaredMadeForKids", estado.get("madeForKids"))
            return status_actual.get(campo)

        antes = {
            "snippet": {k: valor_actual_snippet(k) for k in pedidos_snippet},
            "status": {k: valor_actual_status(k) for k in pedidos_status},
        }
        despues = {"snippet": pedidos_snippet, "status": pedidos_status}
        partes = [
            p for p in ("snippet", "status") if any(antes[p][k] != despues[p][k] for k in antes[p])
        ]
        snippet_nuevo = {**snippet_actual, **pedidos_snippet}
        status_nuevo = {**status_actual, **pedidos_status}
        if (
            "status" in partes
            and status_actual.get("publishAt")
            and status_nuevo.get("privacyStatus") != "private"
        ):
            raise ErrorDeValidacion(
                f"El video está programado (publishAt {status_actual['publishAt']}) y YouTube "
                "solo permite programar videos privados: cambiar la privacidad perdería la fecha. "
                "Si querés publicarlo ya, primero sacale la programación en Studio."
            )

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(video_id, "update_video", video)
            cuerpo: dict[str, Any] = {"id": video_id}
            if "snippet" in partes:
                cuerpo["snippet"] = snippet_nuevo
            if "status" in partes:
                cuerpo["status"] = status_nuevo
            r = await corrida.llamar(
                "videos.update",
                lambda: cliente.data(
                    "videos.update", params={"part": ",".join(partes)}, cuerpo=cuerpo
                ),
            )
            return {
                "respaldo": respaldo,
                "partes": partes,
                "titulo": (r.get("snippet") or {}).get("title"),
                "privacidad": (r.get("status") or {}).get("privacyStatus"),
                "publishAt": (r.get("status") or {}).get("publishAt"),
            }

        return await escribir(
            confirmacion=confirmacion,
            accion="actualizar video",
            objetivo=video_id,
            antes=antes,
            despues=despues,
            operaciones=["videos.update"],
            aplicar=aplicar,
        )

    # ----------------------------------------------------------------------------------------
    # Localizaciones

    @mcp.tool(annotations=anotacion("Ver títulos y descripciones por idioma", lectura=True))
    @herramienta_segura
    async def youtube_localizations_get(video_id: str) -> dict[str, Any]:
        """Títulos y descripciones por idioma de un video propio (videos.list, 1 unidad), y qué
        traducciones de [estandar] faltan."""
        video = await leer_video(ctx.client.lectura, video_id, "snippet,localizations")
        snippet = video.get("snippet") or {}
        locs = video.get("localizations") or {}
        return {
            "video_id": video_id,
            "idioma_por_defecto": snippet.get("defaultLanguage"),
            "titulo_original": snippet.get("title"),
            "localizaciones": locs,
            "faltan": [i for i in ctx.config.estandar.traducciones if i not in locs],
            "fuera_del_estandar": sorted(set(locs) - set(ctx.config.estandar.traducciones)),
        }

    def _frenar_si_lectura_vieja(video_id: str, idioma: str, leidas: dict[str, Any]) -> None:
        """videos.update manda el mapa entero de localizaciones: si YouTube todavía devuelve el
        mapa de antes de nuestra última escritura, mandarlo borraría lo que acabamos de poner."""
        previo = locs_escritas.get(video_id)
        if not previo:
            return
        momento, escritas = previo
        if time.monotonic() - momento > VENTANA_LECTURA_VIEJA:
            locs_escritas.pop(video_id, None)
            return
        distintos = sorted(
            k
            for k in set(leidas) | set(escritas)
            if k != idioma and leidas.get(k) != escritas.get(k)
        )
        if distintos:
            raise ErrorDeValidacion(
                f"YouTube todavía devuelve las localizaciones de {video_id} sin la escritura "
                f"anterior ({', '.join(distintos)}): si sigo, la pisaría. Esperá un minuto y "
                "volvé a pedir la vista previa. No se escribió nada."
            )

    @mcp.tool(annotations=anotacion("Poner o borrar título y descripción en un idioma"))
    @herramienta_segura
    async def youtube_localizations_set(
        video_id: str,
        idioma: str,
        titulo: str | None = None,
        descripcion: str | None = None,
        borrar: bool = False,
        confirmacion: str | None = None,
    ) -> dict[str, Any]:
        """Agrega, cambia o borra (borrar=true) el título/descripción de un idioma
        (videos.update part=localizations, 50 unidades). Las demás localizaciones se conservan.
        El video tiene que tener idioma por defecto (snippet.defaultLanguage). Si es un idioma
        nuevo y no pasás descripción, se usa la original (como yt.py). Con vista previa y
        confirmacion, igual que youtube_update_video. Si YouTube todavía devuelve datos de antes
        de la última escritura de este proceso (pasa ~1 min), frena en vez de pisarla."""
        validar_idioma(idioma)
        if borrar and (titulo is not None or descripcion is not None):
            raise ErrorDeValidacion("Con borrar=true no pases título ni descripción.")
        if not borrar and titulo is None and descripcion is None:
            raise ErrorDeValidacion("Pasá título, descripción, o borrar=true.")
        if titulo is not None:
            validar_titulo(titulo, f"título {idioma}")
        if descripcion is not None:
            validar_descripcion(descripcion, f"descripción {idioma}")

        cliente = ctx.client.escritura
        video = await leer_video(cliente, video_id, "snippet,localizations")
        snippet = video.get("snippet") or {}
        por_defecto = snippet.get("defaultLanguage")
        if not por_defecto:
            raise ErrorDeValidacion(
                f"El video {video_id} no tiene idioma por defecto (snippet.defaultLanguage) y "
                "YouTube no acepta localizaciones sin él. Ponelo primero con "
                f'youtube_update_video(default_language="{ctx.config.estandar.idioma_principal}").'
            )
        if idioma == por_defecto:
            raise ErrorDeValidacion(
                f"{idioma} es el idioma por defecto del video: el título y la descripción de ese "
                "idioma se cambian con youtube_update_video."
            )
        locs = dict(video.get("localizations") or {})
        _frenar_si_lectura_vieja(video_id, idioma, locs)
        anterior = locs.get(idioma)
        if borrar:
            locs.pop(idioma, None)
            nueva = None
        else:
            nueva = dict(anterior or {})
            if titulo is not None:
                nueva["title"] = titulo
            if descripcion is not None:
                nueva["description"] = descripcion
            if "title" not in nueva:
                raise ErrorDeValidacion(
                    f"No hay título {idioma} todavía: para un idioma nuevo pasá el título."
                )
            nueva.setdefault("description", snippet.get("description", ""))
            locs[idioma] = nueva

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(
                video_id,
                "localizations_set",
                {"snippet": snippet, "localizations": video.get("localizations") or {}},
            )
            await corrida.llamar(
                "videos.update",
                lambda: cliente.data(
                    "videos.update",
                    params={"part": "localizations"},
                    cuerpo={"id": video_id, "localizations": locs},
                ),
            )
            locs_escritas[video_id] = (time.monotonic(), dict(locs))
            return {"respaldo": respaldo, "idiomas": sorted(locs)}

        return await escribir(
            confirmacion=confirmacion,
            accion="borrar localización" if borrar else "poner localización",
            objetivo=video_id,
            antes={"localizations": {idioma: anterior}},
            despues={"localizations": {idioma: nueva}},
            operaciones=["videos.update"],
            aplicar=aplicar,
        )

    # ----------------------------------------------------------------------------------------
    # Subtítulos

    @mcp.tool(annotations=anotacion("Listar pistas de subtítulos", lectura=True))
    @herramienta_segura
    async def youtube_captions_list(video_id: str) -> dict[str, Any]:
        """Pistas de subtítulos de un video propio (captions.list, **50 unidades**). Usa el token
        de escritura porque Google exige youtube.force-ssl hasta para listar. No escribe nada."""
        pistas = [_resumen_pista(p) for p in await leer_pistas(video_id)]
        estandar = {p["idioma"] for p in pistas if p["tipo"] == "standard"}
        return {
            "video_id": video_id,
            "pistas": pistas,
            "faltan": [i for i in ctx.config.estandar.subtitulos if i not in estandar],
            "costo": 50,
        }

    def leer_srt(ruta_srt: str) -> tuple[Path, bytes, dict[str, Any]]:
        real = ruta_permitida(ruta_srt, ctx.config.ruta_carpeta_miniaturas)
        bloques = validar_srt(real)
        contenido = real.read_bytes()
        return (
            real,
            contenido,
            {"archivo": str(real), "bloques": bloques, "sha256": huella(contenido)},
        )

    @mcp.tool(annotations=anotacion("Subir subtítulos (.srt)"))
    @herramienta_segura
    async def youtube_captions_upload(
        video_id: str,
        idioma: str,
        ruta_srt: str,
        nombre: str | None = None,
        confirmacion: str | None = None,
    ) -> dict[str, Any]:
        """Sube un .srt local como pista nueva (captions.insert, 400 unidades; la vista previa
        lee las pistas con captions.list, 50). El archivo tiene que estar debajo de
        [miniaturas].carpeta_permitida, en UTF-8 y ser SRT válido. Si ya hay una pista estándar en
        ese idioma, usá youtube_captions_replace. Con vista previa y confirmacion."""
        validar_idioma(idioma)
        _, contenido, archivo = leer_srt(ruta_srt)
        await leer_video(ctx.client.escritura, video_id, "snippet")
        items = await leer_pistas(video_id)
        for p in items:
            r = _resumen_pista(p)
            if r["idioma"] == idioma and r["tipo"] == "standard":
                raise ErrorDeValidacion(
                    f"Ya hay una pista {idioma} ({r['id']}). Para cambiarla usá "
                    f'youtube_captions_replace con caption_id="{r["id"]}".'
                )
        antes = [_resumen_pista(p) for p in items]
        nueva = {
            "id": None,
            "idioma": idioma,
            "nombre": nombre or "",
            "tipo": "standard",
            "borrador": False,
            **archivo,
        }
        advertencias = []
        if idioma not in ctx.config.estandar.subtitulos:
            advertencias.append(f"{idioma} no está en [estandar].subtitulos.")

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(video_id, "captions_upload", {"pistas": items})
            metadatos = {
                "snippet": {
                    "videoId": video_id,
                    "language": idioma,
                    "name": nombre or "",
                    "isDraft": False,
                }
            }
            r = await corrida.llamar(
                "captions.insert",
                lambda: ctx.client.escritura.subir(
                    "captions.insert",
                    params={"part": "snippet"},
                    metadatos=metadatos,
                    contenido=contenido,
                    tipo="application/octet-stream",
                ),
            )
            return {"respaldo": respaldo, "pista_id": r.get("id")}

        return await escribir(
            confirmacion=confirmacion,
            accion="subir subtítulos",
            objetivo=video_id,
            antes={"pistas": antes},
            despues={"pistas": [*antes, nueva]},
            operaciones=["captions.insert"],
            aplicar=aplicar,
            extra={"advertencias": advertencias},
        )

    async def pista_existente(video_id: str, caption_id: str) -> list[dict[str, Any]]:
        items = await leer_pistas(video_id)
        if not any(p.get("id") == caption_id for p in items):
            raise NoExiste(
                f"El video {video_id} no tiene la pista {caption_id}; mirá youtube_captions_list."
            )
        return items

    @mcp.tool(annotations=anotacion("Reemplazar el archivo de una pista de subtítulos"))
    @herramienta_segura
    async def youtube_captions_replace(
        video_id: str,
        caption_id: str,
        ruta_srt: str,
        confirmacion: str | None = None,
    ) -> dict[str, Any]:
        """Reemplaza el contenido de una pista existente con un .srt local, conservando su ID
        (captions.update, 400 unidades; la vista previa lee las pistas con captions.list, 50).
        Pide video_id porque captions.list lo exige. Mismas reglas de archivo que
        youtube_captions_upload. Con vista previa y confirmacion."""
        _, contenido, archivo = leer_srt(ruta_srt)
        items = await pista_existente(video_id, caption_id)
        antes = [_resumen_pista(p) for p in items]
        despues = [
            {**r, "borrador": False, **archivo} if r["id"] == caption_id else r for r in antes
        ]

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(caption_id, "captions_replace", {"pistas": items})
            await corrida.llamar(
                "captions.update",
                lambda: ctx.client.escritura.subir(
                    "captions.update",
                    params={"part": "snippet"},
                    metadatos={"id": caption_id, "snippet": {"isDraft": False}},
                    contenido=contenido,
                    tipo="application/octet-stream",
                ),
            )
            return {"respaldo": respaldo, "pista_id": caption_id}

        return await escribir(
            confirmacion=confirmacion,
            accion="reemplazar subtítulos",
            objetivo=caption_id,
            antes={"pistas": antes},
            despues={"pistas": despues},
            operaciones=["captions.update"],
            aplicar=aplicar,
        )

    @mcp.tool(annotations=anotacion("Borrar una pista de subtítulos"))
    @herramienta_segura
    async def youtube_captions_delete(
        video_id: str, caption_id: str, confirmacion: str | None = None
    ) -> dict[str, Any]:
        """Borra una pista de subtítulos (captions.delete, 50 unidades; la vista previa lee las
        pistas con captions.list, 50). El respaldo guarda los datos de la pista, no su texto.
        Con vista previa y confirmacion."""
        items = await pista_existente(video_id, caption_id)
        antes = [_resumen_pista(p) for p in items]

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(caption_id, "captions_delete", {"pistas": items})
            await corrida.llamar(
                "captions.delete",
                lambda: ctx.client.escritura.data("captions.delete", params={"id": caption_id}),
            )
            return {"respaldo": respaldo, "pista_id": caption_id}

        return await escribir(
            confirmacion=confirmacion,
            accion="borrar subtítulos",
            objetivo=caption_id,
            antes={"pistas": antes},
            despues={"pistas": [r for r in antes if r["id"] != caption_id]},
            operaciones=["captions.delete"],
            aplicar=aplicar,
        )

    # ----------------------------------------------------------------------------------------
    # Miniatura

    @mcp.tool(annotations=anotacion("Subir miniatura"))
    @herramienta_segura
    async def youtube_upload_thumbnail(
        video_id: str, ruta: str, confirmacion: str | None = None
    ) -> dict[str, Any]:
        """Pone una miniatura JPG/PNG local (thumbnails.set, 50 unidades). Solo archivos debajo
        de [miniaturas].carpeta_permitida, hasta 2 MB; el tipo se detecta por el contenido, no
        por la extensión. Con vista previa y confirmacion."""
        validacion = validar_miniatura(ruta, ctx.config.ruta_carpeta_miniaturas)
        if not validacion.valida:
            raise ErrorDeValidacion("Miniatura inválida: " + " ".join(validacion.errores))
        real = ruta_permitida(ruta, ctx.config.ruta_carpeta_miniaturas)
        contenido = real.read_bytes()
        if len(contenido) > TAMANO_MAXIMO:
            raise ErrorDeValidacion("La miniatura pesa más de 2 MB.")
        tipo = _MIME[validacion.formato or ""]
        video = await leer_video(ctx.client.escritura, video_id, "snippet")
        snippet = video.get("snippet") or {}
        nueva = {
            "archivo": str(real),
            "formato": validacion.formato,
            "ancho": validacion.ancho,
            "alto": validacion.alto,
            "bytes": len(contenido),
            "sha256": huella(contenido),
        }

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(
                video_id, "upload_thumbnail", {"thumbnails": snippet.get("thumbnails") or {}}
            )
            await corrida.llamar(
                "thumbnails.set",
                lambda: ctx.client.escritura.subir(
                    "thumbnails.set", params={"videoId": video_id}, contenido=contenido, tipo=tipo
                ),
            )
            return {"respaldo": respaldo}

        return await escribir(
            confirmacion=confirmacion,
            accion="subir miniatura",
            objetivo=video_id,
            antes={"miniatura": _miniatura_actual(snippet)},
            despues={"miniatura": nueva},
            operaciones=["thumbnails.set"],
            aplicar=aplicar,
            extra={"advertencias": validacion.advertencias},
        )

    # ----------------------------------------------------------------------------------------
    # Comentarios

    def comentario(item: dict[str, Any]) -> dict[str, Any]:
        s = item.get("snippet") or {}
        cid = item.get("id", "?")
        autor_canal = (s.get("authorChannelId") or {}).get("value")
        return {
            "id": cid,
            "autor": no_confiable(s.get("authorDisplayName"), f"autor del comentario {cid}", 200),
            "texto": no_confiable(
                s.get("textOriginal") or s.get("textDisplay"), f"comentario {cid}"
            ),
            "es_del_canal": autor_canal == ctx.config.canal.id,
            "me_gusta": s.get("likeCount", 0),
            "publicado": s.get("publishedAt"),
        }

    @mcp.tool(annotations=anotacion("Listar comentarios", lectura=True))
    @herramienta_segura
    async def youtube_list_comments(
        video_id: str, max: int = 20, orden: str = "time"
    ) -> dict[str, Any]:
        """Comentarios principales de un video (con hasta 5 respuestas cada uno), del más nuevo
        (orden=time) o los más relevantes (orden=relevance). commentThreads.list, 1 unidad por
        página de 100. El texto y el autor salen marcados como contenido no confiable."""
        if orden not in ORDENES:
            raise ErrorDeValidacion(f"orden tiene que ser {' o '.join(ORDENES)}; no «{orden}».")
        if not 1 <= max <= MAX_COMENTARIOS:
            raise ErrorDeValidacion(f"max tiene que estar entre 1 y {MAX_COMENTARIOS}.")
        hilos: list[dict[str, Any]] = []
        pagina: str | None = None
        while len(hilos) < max:
            datos = await ctx.client.lectura.data(
                "commentThreads.list",
                params={
                    "part": "snippet,replies",
                    "videoId": video_id,
                    "order": orden,
                    "textFormat": "plainText",
                    "maxResults": min(100, max - len(hilos)),
                    "pageToken": pagina,
                },
            )
            for hilo in datos.get("items") or []:
                if len(hilos) >= max:
                    break
                s = hilo.get("snippet") or {}
                principal = comentario(s.get("topLevelComment") or {})
                hilos.append(
                    {
                        "hilo_id": hilo.get("id"),
                        "comentario_id": principal.pop("id"),
                        **principal,
                        "respuestas_totales": s.get("totalReplyCount", 0),
                        "respuestas": [
                            comentario(r) for r in (hilo.get("replies") or {}).get("comments", [])
                        ],
                    }
                )
            pagina = datos.get("nextPageToken")
            if not pagina:
                break
        return {"video_id": video_id, "orden": orden, "cantidad": len(hilos), "hilos": hilos}

    @mcp.tool(annotations=anotacion("Responder un comentario"))
    @herramienta_segura
    async def youtube_reply_comment(
        comment_id: str, texto: str, confirmacion: str | None = None
    ) -> dict[str, Any]:
        """Responde un comentario principal como el canal (comments.insert, 50 unidades; la
        vista previa lee el comentario con comments.list, 1). La vista previa muestra el texto
        que se va a publicar y el comentario original (como contenido no confiable). Cada token
        de confirmación sirve una sola vez."""
        validar_texto_comentario(texto)
        datos = await ctx.client.escritura.data(
            "comments.list",
            params={"part": "snippet", "id": comment_id, "textFormat": "plainText"},
        )
        items = datos.get("items") or []
        if not items:
            raise NoExiste(f"No encontré el comentario {comment_id}.")
        padre = items[0]
        principal = (padre.get("snippet") or {}).get("parentId")
        if principal:
            raise ErrorDeValidacion(
                f"{comment_id} es una respuesta; YouTube solo deja responder al comentario "
                f"principal ({principal})."
            )

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(comment_id, "reply_comment", {"comentario_padre": padre})
            r = await corrida.llamar(
                "comments.insert",
                lambda: ctx.client.escritura.data(
                    "comments.insert",
                    params={"part": "snippet"},
                    cuerpo={"snippet": {"parentId": comment_id, "textOriginal": texto}},
                ),
            )
            return {"respaldo": respaldo, "comentario_id": r.get("id")}

        return await escribir(
            confirmacion=confirmacion,
            accion="responder comentario",
            objetivo=comment_id,
            antes={"respuesta": None},
            despues={"respuesta": texto},
            operaciones=["comments.insert"],
            aplicar=aplicar,
            extra={"en_respuesta_a": comentario(padre)},
        )

    @mcp.tool(annotations=anotacion("Publicar un comentario en un video propio"))
    @herramienta_segura
    async def youtube_post_comment(
        video_id: str, texto: str, confirmacion: str | None = None
    ) -> dict[str, Any]:
        """Publica un comentario principal como el canal en un video propio
        (commentThreads.insert, 50 unidades; la vista previa lee el video, 1). Cada token de
        confirmación sirve una sola vez."""
        validar_texto_comentario(texto)
        video = await leer_video(ctx.client.escritura, video_id, "snippet")

        async def aplicar(corrida: Corrida) -> dict[str, Any]:
            respaldo = respaldar(
                video_id,
                "post_comment",
                {"video": {"id": video_id, "titulo": (video.get("snippet") or {}).get("title")}},
            )
            cuerpo = {
                "snippet": {
                    "channelId": ctx.config.canal.id,
                    "videoId": video_id,
                    "topLevelComment": {"snippet": {"textOriginal": texto}},
                }
            }
            r = await corrida.llamar(
                "commentThreads.insert",
                lambda: ctx.client.escritura.data(
                    "commentThreads.insert", params={"part": "snippet"}, cuerpo=cuerpo
                ),
            )
            return {"respaldo": respaldo, "hilo_id": r.get("id")}

        return await escribir(
            confirmacion=confirmacion,
            accion="publicar comentario",
            objetivo=video_id,
            antes={"comentario": None},
            despues={"comentario": texto},
            operaciones=["commentThreads.insert"],
            aplicar=aplicar,
        )
